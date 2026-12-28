"""Read saved title/frame attribute layouts. Never infer shape or authorship from field names."""
from collections import defaultdict
import json
from pathlib import Path
from typing import Any

from . import batch, drawing_set, exb_workflow as exb, reports, sheets

SECTIONS = {'标题栏': 'title', '图框': 'frame'}
_ROLES = {**drawing_set.TITLE_ALIASES, 'company': ('单位名称',), 'registration': ('登记',)}
_ROLE_LABELS = {'number': '图号', 'name': '图名', 'material': '材料', 'company': '单位', 'registration': '图框登记'}
_REASONS = {'multiple_blocks': '多个可见块', 'duplicate': '同名重复', 'protected': '签批保护',
            'invalid_name': '字段名无效', 'unreadable': '原值不可读', 'long_header': '表头过长'}


def _section(role):
    return 'frame' if role == 'registration' else 'title'


DEFAULT_FIELDS = {s: [n for role, names in _ROLES.items() if _section(role) == s for n in names]
                  for s in SECTIONS.values()}


def folder(folder_path):
    root = Path(folder_path).expanduser()
    if not root.is_absolute() or root == root.parent:
        raise ValueError('Choose an absolute drawing folder, not a drive root.')
    root = root.resolve(strict=True)
    if root == root.parent or not root.is_dir():
        raise ValueError('Choose an existing drawing folder.')
    return root


def scope(files, source):
    if source not in sheets.SAVED_SOURCES:
        raise ValueError('Use only saved EXBs.')
    if files is not None and len(set(files)) != len(files):
        raise ValueError('Select each file only once.')
    return None if files is None else {name: {} for name in files}


def describe(sheet):
    """Use the same eligibility rules for the report and the actual Excel columns."""
    sections, values = {}, {}
    for label, section in SECTIONS.items():
        blocks = [b for b in sheet[section] if not b.get('hidden')]
        by_name = defaultdict(list)
        for block in blocks:
            for f in block['fields']:
                by_name[f['name'] or ''].append(f['value'])
        editable, blocked = [], []
        for name, field_values in sorted(by_name.items()):
            reasons = []
            header = f'{label}：{name}'
            if len(blocks) > 1:
                reasons.append('multiple_blocks')
            if len(field_values) > 1:
                reasons.append('duplicate')
            if not name.strip() or any(ord(c) < 32 for c in name):
                reasons.append('invalid_name')
            elif not sheets._writable_field(name):
                reasons.append('protected')
            if len(header) > 240:
                reasons.append('long_header')
            if not all(isinstance(v, str) for v in field_values):
                reasons.append('unreadable')
            if reasons:
                blocked.append(dict(name=name, count=len(field_values), reasons=reasons))
            else:
                editable.append(name)
                values[header] = field_values[0]
        sections[section] = dict(visible_blocks=len(blocks), hidden_blocks=len(sheet[section])-len(blocks),
                                 editable=editable, blocked=blocked)
    return sections, values


def template_id(sections):
    # Values, attribute order, internal entity IDs and sheet names are not part of the schema.
    return exb._revision(json.dumps(sections, sort_keys=True).encode())


def _aliases(extra):
    aliases = {role: list(names) for role, names in _ROLES.items()}
    for role, names in (extra or {}).items():
        if role not in aliases or not names or len(names) > 16:
            raise ValueError(f'Use 1–16 additional exact names for a known role: {list(_ROLES)}.')
        for name in names:
            if (not sheets._writable_field(name) or len(name) > 236
                    or sheets._header_key(name) in ('序号', '项号')):
                raise ValueError(f'Invalid or protected field alias: {name!r}')
            if name not in aliases[role]:
                aliases[role].append(name)
    owners = {}
    for role, names in aliases.items():
        for name in names:
            key = _section(role), name.casefold()
            if owners.setdefault(key, role) != role:
                raise ValueError(f'Field alias belongs to multiple roles: {name!r}')
    return aliases


def _mapping(sections, aliases):
    roles = {}
    for role, names in aliases.items():
        section = _section(role)
        info = sections[section]
        present = set(info['editable']) | {b['name'] for b in info['blocked']}
        candidates = [n for n in names if n in present]
        if not candidates:
            state = 'missing' if info['visible_blocks'] == 1 else 'unresolved_section'
        elif len(candidates) > 1:
            state = 'ambiguous'
        else:
            state = 'matched' if candidates[0] in info['editable'] else 'blocked'
        roles[role] = dict(section=section, state=state, candidates=candidates)
    return roles


def resolve_edits(sheet, values, aliases, title, frame):
    """Use the template scanner's exact matching rules on the native edit snapshot."""
    blocks = {section: [{'fields': sheet[section]}] if sheet[section] is not None else []
              for section in SECTIONS.values()}
    sections, _ = describe(blocks)
    mapping = _mapping(sections, aliases)
    resolved = {}
    for role, value in values.items():
        match = mapping[role]
        if match['state'] != 'matched':
            raise ValueError(f"{_ROLE_LABELS[role]}字段无法唯一填写：{match['state']} {match['candidates']}")
        name = match['candidates'][0]
        target = frame if match['section'] == 'frame' else title
        if name in target:
            raise ValueError(f'字段 {name} 同时按角色和原名指定。')
        target[name] = value
        resolved[role] = dict(section=match['section'], field=name)
    return resolved


def _fields(sections):
    result = {}
    for label, section in SECTIONS.items():
        info = sections[section]
        for name in info['editable']:
            result[f'{label}：{name}'] = (1, [])
        for b in info['blocked']:
            result[f"{label}：{b['name']}"] = b['count'], b['reasons']
    return result


def _difference(current, reference):
    fields, base = _fields(current), _fields(reference)
    return dict(missing=sorted(base.keys()-fields.keys()), extra=sorted(fields.keys()-base.keys()),
                changed=sorted(k for k in fields.keys() & base.keys() if fields[k] != base[k]),
                block_counts_changed=[label for label, s in SECTIONS.items() if any(
                    current[s][key] != reference[s][key] for key in ('visible_blocks', 'hidden_blocks'))])


def _workbook(groups, files, source, reference_file):
    summary, detail = [], []
    states = {'missing': '未找到', 'ambiguous': '多个候选', 'blocked': '不可填', 'unresolved_section': '块未确定'}
    for g in groups:
        diff = g.get('difference')
        label = g['group']
        roles = [v['candidates'][0] if v['state'] == 'matched' else states[v['state']] for v in g['mapping'].values()]
        counts = [len(diff[k]) if diff else '未对比' for k in ('missing', 'extra', 'changed')]
        blocks = []
        for area, section in SECTIONS.items():
            part = g['sections'][section]
            mark = '（不同）' if diff and area in diff['block_counts_changed'] else ''
            blocks.append(f"{part['visible_blocks']} / {part['hidden_blocks']}{mark}")
        summary.append([label, len(g['files']), *counts, *roles, g['files'][0], reference_file or '未指定', *blocks])
        fields = _fields(g['sections'])
        for key in sorted(set(fields) | set(diff['missing'] if diff else [])):
            count, reasons = fields.get(key, (0, []))
            status = '、'.join(_REASONS[r] for r in reasons) if reasons else ('可选' if count else '未找到')
            comparison = '未指定参照'
            if diff:
                comparison = ('缺少' if not count else '新增' if key in diff['extra'] else
                              '数量或状态不同' if key in diff['changed'] else '一致')
            detail.append([label, *key.split('：', 1), count, status, comparison])
    if len(detail) > 4096:
        raise ValueError('More than 4096 template comparison rows. Select fewer drawings.')
    return {'tabs': [
        dict(name='模板分组', headers=['组别', '图纸数', '缺少字段', '新增字段', '数量或状态变化', *_ROLE_LABELS.values(),
                                    '示例图纸', '参照图纸', '标题栏 可见/隐藏', '图框 可见/隐藏'], rows=summary),
        dict(name='字段对比', headers=['组别', '区域', '字段原名', '出现次数', '填写条件', '与参照对比'], rows=detail),
        dict(name='图纸索引', headers=['组别', '图纸文件', '图页', '读取方式', '读取说明'], rows=[
            [f.get('group', '未分组'), f['file'], f.get('space_name', ''), '离线缓存' if f.get('source', source) == 'offline' else '原生数据库',
             f.get('error') or ('仅按可读字段分组，离线解析不完整' if f.get('partial') else '已读取字段')]
            for f in files])]}


def caxa_scan_titleblock_templates(folder_path: str, reference_file: str | None = None,
                                    aliases: dict[str, list[str]] | None = None, files: list[str] | None = None,
                                    recursive: bool = False, source: sheets.SavedSource = 'offline',
                                    output_path: str | None = None, offset: int = 0, limit: int = 5,
                                    revision: str | None = None, template_folder: str | None = None) -> dict[str, Any]:
    """Group saved EXBs by readable title/frame field structure, NOT visual layout. Never edits drawings.

    Optional reference_file is an exact relative path in the selection. Compare names, counts and availability,
    not contents. aliases adds exact local names for title roles number/name/material/company or frame registration.
    Review each group's export_args, then add a fresh output_path for caxa_export_titleblocks_excel. Ambiguous
    roles are omitted. Optional new .xlsx report is NOT an editable import. Page groups with revision, no output_path.
    template_folder 可指定模板库目录，列出该目录下 .chd 标题栏与 .cfm 图框文件及内容摘要。
    文件名仅供选取，安装前由模板应用工具试装并核验。
    """
    if offset < 0 or not 1 <= limit <= 20 or (offset and (not revision or output_path is not None)):
        raise ValueError('Use limit 1–20 and the original revision without output_path for later pages.')
    root, selection, names = folder(folder_path), scope(files, source), _aliases(aliases)
    library = _library(template_folder) if template_folder is not None else None
    selected = batch._selection(root, recursive, selection)
    if reference_file is not None:
        reference_file = reference_file.replace('\\', '/')
        if reference_file not in selected:
            raise ValueError('Reference must be an exact relative path among the selected EXBs.')
    output = reports._output(output_path) if output_path is not None else None
    groups, drawings, versions = {}, [], {}
    reference = None
    for name, (path, _) in selected.items():
        row = {'file': name}
        drawings.append(row)
        try:
            sheet = sheets._snapshot(str(path), None, source)
        except (ValueError, OSError) as exc:
            if source != 'offline' or name == reference_file:
                raise
            row['error'] = str(exc)[:300]
            continue
        if sheet['state'] != 'sheet_read':
            return {**sheet, 'file': name, 'scan_complete': False, 'published': False}
        versions[name] = sheet.get('file_revision', sheet['revision'])
        row.update(sheets._read_info(sheet))
        if sheet.get('source', source) == 'native_file' and sheet.get('paper_count') != 1:
            if name == reference_file:
                raise ValueError('Reference must be a single-page EXB.')
            row['error'] = '多页图纸未分组'
            continue
        sections, _ = describe(sheet)
        key = template_id(sections)
        if name == reference_file:
            reference = sections
        group = groups.setdefault(key, dict(group=f'T{len(groups)+1:02}', template_id=key, sections=sections, files=[]))
        group['files'].append(name)
        row.update(group=group['group'], space_name=sheet['space_name'], partial=sheet.get('reader_complete') is False)

    for g in groups.values():
        if reference is not None:
            g['difference'] = _difference(g['sections'], reference)
        g['mapping'] = _mapping(g['sections'], names)
        columns = {s+'_fields': [] for s in SECTIONS.values()}
        for role in g['mapping'].values():
            if role['state'] == 'matched':
                columns[role['section']+'_fields'].append(role['candidates'][0])
        g['export_args'] = (dict(folder_path=str(root), recursive=recursive, files=g['files'], source=source,
                                 expected_template_id=g['template_id'], **columns) if any(columns.values()) else None)
    all_groups = list(groups.values())
    stamp = exb._revision(json.dumps([str(root), recursive, source, reference_file, names, versions, drawings,
                                     list(groups)], sort_keys=True).encode())
    if library is not None:
        stamp = exb._revision(json.dumps([stamp, library], sort_keys=True).encode())
    if revision is not None and revision != stamp:
        raise ValueError('Drawing set, reference or aliases changed. Restart the template scan.')

    def unchanged():
        if library is not None and _library(template_folder) != library:
            raise ValueError('模板库已变化，请重新扫描。')
        if root.resolve(strict=True) != root or batch._selection(root, recursive, selection).keys() != selected.keys():
            raise ValueError('Drawing set changed. Restart the template scan.')
        for filename, version in versions.items():
            batch._read_unchanged(selected[filename][0], version)

    if output:
        receipt = reports._save_excel(output, _workbook(all_groups, drawings, source, reference_file), unchanged)
    else:
        unchanged()
        receipt = {'published': False}
    errors = [r for r in drawings if 'error' in r]
    return dict(state='templates_partial' if errors else 'templates_scanned', scan_complete=True,
                **drawing_set._file_sources(source, {'drawings': drawings}),
                source=source, reference_file=reference_file, scope='readable_field_schema_not_visual_layout',
                revision=stamp, file_count=len(selected), grouped_count=len(selected)-len(errors), errors=errors,
                partial_offline_reads=[r['file'] for r in drawings if r.get('partial')],
                groups=sheets._page(all_groups, offset, limit),
                template_library=sheets._page(library, offset, limit) if library is not None else None, **receipt)


def _library(template_folder):
    from . import design
    root = folder(template_folder)
    results = []
    for index, path in enumerate(drawing_set._entries(root)):
        if index >= 4096:
            raise ValueError('模板目录条目超过 4096，请缩小范围。')
        suffix = path.suffix.lower()
        if suffix not in ('.chd', '.cfm'):
            continue
        if len(results) >= 256:
            raise ValueError('模板库单次最多扫描 256 个模板。')
        data = design._template(path, extension=suffix)
        results.append(dict(kind='title' if suffix == '.chd' else 'frame', path=str(path),
                            name=path.name, revision=exb._revision(data)))
    return sorted(results, key=lambda item: item['name'].casefold())
