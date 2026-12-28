"""Compare saved drawing numbers with direct BOM references, never infer a drawing from a filename."""
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import re
import stat

from . import exb_workflow as exb, reports, sheets

TITLE_ALIASES = {'number': ('图纸编号', '图号', '图样代号', '图纸代号'), 'name': ('图纸名称', '图名', '零件名称'),
                 'material': ('材料名称', '材料', '材质')}
_STANDARD = re.compile(r'^(?:GB|JB|HG|DIN|ISO|JIS|EN|ANSI|BS)(?:/T)?\s*\d', re.I)
FIELD_ERRORS = {'field_missing': '未找到指定字段', 'field_ambiguous': '字段或所属块不唯一',
                'field_unreadable': '字段值无法读取', 'field_differs': '字段内容不符'}
_LABELS = {
    **FIELD_ERRORS,
    'unreadable': '未能读图', 'missing_number': '标题栏图号未识别或为空', 'ambiguous_title': '标题栏信息有歧义',
    'duplicate_number': '标题栏图号重复', 'filename_differs': '文件名与图号不同', 'table_unresolved': '明细表无法定位',
    'hidden_table': '隐藏明细表未纳入核对', 'ambiguous_columns': '明细列有歧义', 'invalid_table': '明细表列数不一致',
    'duplicate_serial': '明细序号重复', 'invalid_quantity': '数量未解析', 'row_unresolved': '无法定位明细行',
    'matched': '图号匹配', 'standard': '标准代号，另核', 'external': '外购、标准件或配套',
    'no_code': '未识别零件代号', 'self_reference': '代号指向本图', 'multiple_matches': '多个图号匹配',
    'filename_only': '仅文件名匹配，查标题栏', 'unmatched': '范围内未匹配到图号',
    'name_differs': '名称文字不同', 'material_differs': '材料文字不同',
    'origin_conflict': '采购来源有歧义',
}


def _entries(folder):
    # Path.iterdir can materialize a huge directory before the scan limit runs.
    with os.scandir(folder) as entries:
        for entry in entries:
            yield Path(entry.path)


def _inventory(root, recursive):
    folders, files, count, size = [root], {}, 0, 0
    while folders:
        for path in _entries(folders.pop()):
            count += 1
            if count > 4096:
                raise ValueError('More than 4096 directory entries. Select a smaller drawing set.')
            if not recursive and path.suffix.lower() != '.exb':
                continue
            info = path.lstat()
            is_dir = stat.S_ISDIR(info.st_mode)
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                if recursive or path.suffix.lower() == '.exb':
                    raise ValueError(f'Linked paths are outside the drawing set: {path.name}')
                continue
            if is_dir and recursive:
                folders.append(path)
            if not stat.S_ISREG(info.st_mode) or path.suffix.lower() != '.exb':
                continue
            size += info.st_size
            if len(files) >= 128 or size > 256 * 1024 * 1024:
                raise ValueError('Select at most 128 EXB files and 256 MiB. No partial scan.')
            files[path] = (info.st_ino, info.st_size, info.st_mtime_ns)
    if not files:
        raise ValueError('No EXB files in the selected scope.')
    return dict(sorted(files.items(), key=lambda pair: str(pair[0]).casefold()))


def _title(sheet, aliases=TITLE_ALIASES):
    blocks = [block for block in sheet['title'] if not block.get('hidden')]
    if len(blocks) != 1:
        return {}, bool(blocks)
    result, ambiguous = {}, False
    for key in TITLE_ALIASES:
        names = aliases[key]
        values = {(f['value'] or '').strip() for f in blocks[0]['fields'] if (f['name'] or '').strip() in names}
        values.discard('')
        if len(values) == 1:
            result[key] = values.pop()
        elif values:
            ambiguous = True
    return result, ambiguous


def _match(part, owner, by_number, by_name):
    code = part.get('code', '').casefold()
    if not part.get('row_resolved'):
        return 'row_unresolved', []
    if part['category'] == '待核对':
        return 'origin_conflict', []
    if part['category'] in ('外购', '配套', '标准件'):
        return 'external', []
    if not code:
        return 'no_code', []
    hits = by_number.get(code, [])
    if not hits:
        if _STANDARD.match(code):
            return 'standard', []
        candidates = by_name.get(code, [])
        return ('filename_only' if candidates else 'unmatched'), candidates
    if len(hits) > 1:
        return 'multiple_matches', hits
    if owner is hits[0]:
        return 'self_reference', hits
    return 'matched', hits


def _check(drawings, parts):
    numbers, filenames = defaultdict(list), defaultdict(list)
    for d in drawings:
        filenames[Path(d['file']).stem.casefold()].append(d)
        if d.get('number'):
            numbers[d['number'].casefold()].append(d)
    for number, group in numbers.items():
        for d in group:
            if len(group) > 1:
                d['flags'].append('duplicate_number')
            if Path(d['file']).stem.casefold() != number:
                d['flags'].append('filename_differs')
    issues = [{'file': d['file'], 'issue': flag, 'number': d.get('number'), 'detail': d.get('error', '')}
              for d in drawings for flag in d['flags']]
    for d in drawings:
        for index, flag in d.get('table_flags', []):
            issues.append({'file': d['file'], 'issue': flag, 'table_index': index, 'detail': ''})
    for part in parts:
        owner = part.pop('owner')
        state, hits = _match(part, owner, numbers, filenames)
        part.update(match=state, candidates=[d['file'] for d in hits])
        if state == 'matched':
            for key in ('name', 'material'):
                if part.get(key) and hits[0].get(key) and part[key] != hits[0][key]:
                    part['flags'].append(key + '_differs')
        elif state not in ('external', 'standard'):
            part['flags'].append(state)
        for flag in part['flags']:
            detail = ''
            if flag == 'invalid_quantity':
                detail = '数量：' + (part.get('quantity') or '空白或未识别')
            elif flag == 'duplicate_serial':
                detail = '序号：' + part['serial']
            elif flag in ('name_differs', 'material_differs'):
                key = flag.split('_')[0]
                detail = f"明细：{part[key]}；图纸：{hits[0][key]}"
            issues.append({'file': part['file'], 'issue': flag, 'table_index': part['table_index'],
                           'row': part['row'], 'code': part.get('code', ''), 'candidates': part['candidates'],
                           'detail': detail})
    return issues


def _read_parts(sheet, drawing, parts):
    for index, table in enumerate(sheet['tables']):
        if table.get('hidden') or table.get('error') or not table['headers']:
            flag = 'hidden_table' if table.get('hidden') else 'table_unresolved'
            drawing.setdefault('table_flags', []).append((index, flag))
            continue
        rows, headers = table['rows'], table['headers']
        if len(parts) + len(rows) > 4096:
            raise ValueError('More than 4096 BOM rows. Select a smaller drawing set.')
        if any(row is not None and len(row) != len(headers) for row in rows):
            drawing.setdefault('table_flags', []).append((index, 'invalid_table'))
            continue
        columns, ambiguous = sheets._columns(headers, rows)
        weights = sheets._weight_columns(headers)
        specs = sorted((label, i) for i,label in enumerate(map(sheets._header_key, headers))
                       if label in ('规格','型号','规格型号','型号规格','规格/型号','型号/规格'))
        stats = sheets._statistics(headers, rows)
        missing, duplicates = set(stats['unresolved_quantity_rows']), set(stats['duplicate_serial_rows'])
        if ambiguous:
            drawing.setdefault('table_flags', []).append((index, 'ambiguous_columns'))
        for i, row in enumerate(rows, 1):
            part = reports._part(row, columns, ambiguous)
            if specs and row is not None:
                # Keep each column separately: a standard code alone does not identify the size.
                part['specifications'] = [(label, (row[col] or '').strip()) for label,col in specs]
            if weights and row is not None:
                part['unit_weight'] = (row[weights[0]] or '').strip()
                part['total_weight'] = (row[weights[1]] or '').strip()
                part['weight_unit'] = 'kg' if 'kg' in headers[weights[0]].casefold() else 'unspecified'
            flags = []
            if i in duplicates:
                flags.append('duplicate_serial')
            if row is not None and i in missing:
                flags.append('invalid_quantity')
            parts.append({**part, 'file': drawing['file'], 'owner': drawing, 'table_index': index,
                          'row': i, 'row_resolved': row is not None, 'flags': flags})


def _project_index(drawings, parts):
    """Classify by confirmed direct links. Keep possible references out of orphan candidates."""
    parents = defaultdict(set)
    possible = set()
    for part in parts:
        if part['match'] == 'matched':
            parents[part['candidates'][0]].add(part['file'])
        else:
            possible.update(part['candidates'])
    roots, isolated, kinds = [], [], Counter()
    for drawing in drawings:
        name = drawing['file']
        drawing['parents'] = sorted(parents[name])
        if ('unreadable' in drawing['flags'] or drawing.get('table_flags') or
                {'missing_number', 'ambiguous_title', 'duplicate_number'}.intersection(drawing['flags'])):
            kind = 'unresolved'
        elif drawing['is_assembly']:
            kind = 'subassembly' if parents[name] else 'root_candidate'
            if kind == 'root_candidate':
                roots.append(dict(file=name, number=drawing['number']))
        else:
            kind = 'part'
            if not parents[name] and name not in possible:
                isolated.append(name)
        drawing['kind'] = kind
        kinds[kind] += 1
    return dict(kind_counts=dict(kinds), root_candidates=roots, unreferenced_part_candidates=isolated)


def _workbook(drawings, parts, issues, source):
    def labels(flags):
        return '；'.join(_LABELS[k] for k in flags)

    tabs = [{'name': '待核对', 'headers': ['源文件', '检查结果', '表序号', '原行', '图号或代号', '关联文件', '说明'],
             'rows': [[i['file'], _LABELS[i['issue']], i['table_index']+1 if 'table_index' in i else None,
                       i.get('row'), i.get('code', i.get('number')), '；'.join(i.get('candidates', [])), i['detail']]
                      for i in issues]},
            {'name': '图纸目录', 'headers': ['源文件', '标题栏图号', '图纸名称', '材料', '图页', '明细表数', '文件提示', '读取范围', '读取说明'],
             'rows': [[d['file'], d.get('number'), d.get('name'), d.get('material'), d.get('space_name'),
                       d.get('table_count'), labels(d['flags']), sheets._source_label(d.get('source', source)), d.get('error') or d.get('note')]
                      for d in drawings]},
            {'name': '明细关联', 'headers': ['源文件', '表序号', '原行', '序号', '零件代号', '名称', '材料', '采购判定', '图号核对', '关联文件', '核对提示'],
             'rows': [[p['file'], p['table_index']+1, p['row'], p.get('serial'), p.get('code'), p.get('name'),
                       p.get('material'), p['category'], _LABELS[p['match']], '；'.join(p['candidates']), labels(k for k in p['flags'] if k != p['match'])]
                      for p in parts]}]
    if drawings and 'kind' in drawings[0]:
        titles = {'root_candidate':'总装候选','subassembly':'部装','part':'零件','unresolved':'待核对'}
        tabs[1]['headers'].extend(['图纸类型','直接引用本图的装配'])
        for row, drawing in zip(tabs[1]['rows'], drawings):
            row.extend([titles[drawing['kind']], '；'.join(drawing['parents'])])
    return {'tabs': [t for t in tabs if t['rows']]}


def _root(folder_path):
    if not folder_path.strip() or not Path(folder_path).expanduser().is_absolute():
        raise ValueError('Choose one explicit absolute project directory.')
    root = Path(folder_path).expanduser().resolve(strict=True)
    if not root.is_dir() or root == root.parent:
        raise ValueError('Choose a project directory, not a drive root.')
    return root


def _field_rules(title, frame):
    rules = {}
    for section, fields in [('title', title), ('frame', frame)]:
        if fields is None:
            continue
        if not fields or any(not name.strip() or len(name) > 236 or len(value) > 1024
                             or any(ord(c) < 32 for c in name + value) for name, value in fields.items()):
            raise ValueError('请提供准确的字段名和单行期望文本；空字符串表示必须为空。')
        rules[section] = fields
    if sum(map(len, rules.values())) > 16:
        raise ValueError('标题栏和图框合计最多核对 16 个字段。')
    return rules


def _field_issues(sheet, drawing, rules):
    for section, fields in rules.items():
        label = '标题栏' if section == 'title' else '图框'
        blocks = [b for b in sheet.get(section, []) if not b.get('hidden')]
        for name, expected in sorted(fields.items()):
            values = [f.get('value') for b in blocks for f in b['fields'] if f.get('name') == name]
            actual = None
            if len(blocks) > 1 or len(values) > 1:
                issue = 'field_ambiguous'
            elif not values:
                issue = 'field_missing'
            elif not isinstance(values[0], str):
                issue = 'field_unreadable'
            elif values[0] != expected:
                issue, actual = 'field_differs', values[0]
            else:
                continue
            found = FIELD_ERRORS[issue] if actual is None else f'「{actual}」'
            yield dict(file=drawing['file'], number=drawing.get('number'), issue=issue, section=section,
                       field=name, expected=expected, actual=actual,
                       detail=f'{label}：{name}，期望「{expected}」，实际{found}')


def _file_sources(source, *scans):
    if source != 'auto':
        return {}
    maps = [{d['file']: d['source'] for d in scan['drawings']} for scan in scans]
    return {'file_sources': maps[0] if len(maps) == 1 else maps}


def _scan(root, recursive, source, *, keep_sheets=False, field_rules=None, title_aliases=TITLE_ALIASES):
    if source not in sheets.SAVED_SOURCES:
        raise ValueError('Use a saved EXB source.')
    inventory = _inventory(root, recursive)
    drawings, parts, snapshots = [], [], {}
    field_issues = []
    stats = dict(parsed=0, reused=0) if source in ('offline', 'auto') else None
    for path in inventory:
        d = {'file': str(path.relative_to(root)), 'flags': []}
        if field_rules:
            d['field_check'] = 'unresolved'
        drawings.append(d)
        try:
            sheet = sheets._snapshot(str(path), None, source, stats)
        except (ValueError, OSError) as exc:
            if source != 'offline':
                raise
            d.update(flags=['unreadable'], error=str(exc)[:300])
            continue
        if sheet['state'] != 'sheet_read':
            return {**sheet, 'file': d['file'], 'published': False, 'scan_complete': False}
        d.update(sheets._read_info(sheet))
        if sheet.get('source', source) == 'native_file' and sheet.get('paper_count') != 1:
            d.update(flags=['unreadable'], error='多页文件须单独核对')
            continue
        if keep_sheets:
            snapshots[d['file']] = sheet
        title, ambiguous = _title(sheet, title_aliases)
        d.update(title, space_name=sheet['space_name'], table_count=len(sheet['tables']),
                 revision=sheet.get('file_revision', sheet['revision']))
        if sheet.get('reader_complete') is False:
            d['note'] = '仅核对可读字段和明细，未完整解析图纸'
            d['diagnostics'] = sheet.get('diagnostics', {})
        if ambiguous:
            d['flags'].append('ambiguous_title')
        if not d.get('number'):
            d['flags'].append('missing_number')
        if field_rules:
            problems = list(_field_issues(sheet, d, field_rules))
            field_issues.extend(problems)
            d['field_check'] = ('unresolved' if any(i['issue'] != 'field_differs' for i in problems)
                                else 'differs' if problems else 'matched')
        _read_parts(sheet, d, parts)
        # A native part template can contain a perfectly readable, empty header.
        # Unknown/hidden tables must still be treated as unresolved subassemblies.
        d['is_assembly'] = bool(d.get('table_flags') or any(t.get('rows') for t in sheet['tables']))
    issues = field_issues + _check(drawings, parts)
    stamp = exb._revision(json.dumps([str(root), recursive, source, list(inventory.values()), drawings],
                                    sort_keys=True).encode())
    if field_rules:
        stamp = exb._revision(json.dumps([stamp, field_rules, field_issues], sort_keys=True).encode())
    return dict(scan_complete=True, offline_cache=stats, inventory=inventory, drawings=drawings,
                parts=parts, issues=issues, revision=stamp, snapshots=snapshots)


def _unchanged(root, recursive, scan, *, verify_content=False):
    if root.resolve(strict=True) != root or _inventory(root, recursive) != scan['inventory']:
        raise ValueError('Drawing set changed during inspection. Restart the check.')
    if verify_content:
        for path, d in zip(scan['inventory'], scan['drawings']):
            if d.get('revision') and exb._revision(exb._read_bytes(path)) != d['revision']:
                raise ValueError('Drawing changed during Excel export. No report published.')


def caxa_check_drawing_set(folder_path: str, recursive: bool = False, output_path: str | None = None,
                           source: sheets.SavedSource = 'offline', offset: int = 0,
                           limit: int = 50, revision: str | None = None,
                           expected_title_fields: dict[str, str] | None = None,
                           expected_frame_fields: dict[str, str] | None = None) -> dict:
    """Check saved EXB title numbers and direct BOM references in one folder. No edits or renames.

    project_index 列出总装候选、部装、零件和当前范围内未发现引用的零件候选。parents 为直接上级。
    direct_links 按原表和行分页，保留编号、序号、匹配结果和候选文件。
    expected_title_fields / expected_frame_fields 按模板原名逐格核对，空字符串要求字段存在且为空。
    field_check_counts 按图统计，不将缺失、重名或读不到的字段当作空白。校验的是所选来源，不核实图面排版。
    Default is offline and non-recursive. native_file requires CRX 0.7. Up to 128 single-page files,
    256 MiB and 4096 BOM rows. Optional new .xlsx for all results on the first page only. Continue issues
    with the same revision, no output_path. Unmatched codes are review candidates, not proof of missing parts.
    """
    if source not in sheets.SAVED_SOURCES or (output_path is not None and offset):
        raise ValueError('Use saved files and specify output_path only on the first page.')
    if offset < 0 or not 1 <= limit <= 200 or (offset and not revision):
        raise ValueError('Use offset >= 0, limit 1–200 and the initial revision for subsequent pages.')
    root = _root(folder_path)
    output = reports._output(output_path) if output_path is not None else None
    rules = _field_rules(expected_title_fields, expected_frame_fields)
    scan = _scan(root, recursive, source, field_rules=rules)
    if not scan['scan_complete']:
        return scan
    drawings, parts = scan['drawings'], scan['parts']
    index = _project_index(drawings, parts)
    issues, stamp = scan['issues'], scan['revision']
    if revision is not None and revision != stamp:
        raise ValueError('Drawing set changed. Restart with a new revision.')

    def unchanged():
        _unchanged(root, recursive, scan, verify_content=bool(output))

    if output:
        receipt = reports._save_excel(output, _workbook(drawings, parts, issues, source), unchanged)
    else:
        unchanged()
        receipt = {'published': False}
    for issue in issues:
        issue['message'] = _LABELS[issue['issue']]
    flags = Counter(i['issue'] for i in issues)
    partial = any(flags[k] for k in ('unreadable', 'hidden_table', 'table_unresolved', 'row_unresolved', 'ambiguous_columns', 'invalid_table'))
    audit = {}
    if rules:
        counts = Counter(d['field_check'] for d in drawings)
        partial = partial or bool(counts['unresolved'])
        audit = dict(field_check_counts=dict(counts), expected_fields=rules)
    return {'state': 'drawing_set_partial' if partial else 'drawing_set_checked', 'folder_path': str(root), **audit,
            'source': source, 'recursive': recursive, 'scope': 'saved_direct_references_only',
            'revision': stamp, 'file_count': len(drawings), 'read_count': len(drawings)-flags['unreadable'],
            'project_index': index, 'direct_links': sheets._page(parts, offset, limit),
            'bom_row_count': len(parts), 'match_counts': dict(Counter(p['match'] for p in parts)),
            'issue_counts': dict(flags), 'issues': sheets._page(issues, offset, limit), 'drawings': drawings,
            'scan_complete': True, **_file_sources(source, scan), 'offline_cache': scan['offline_cache'], 'review_required': bool(issues), **receipt}
