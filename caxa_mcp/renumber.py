"""Renumber one saved EXB set and its direct native BOM references on verified copies."""
from collections import defaultdict
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import StrictBool

from . import batch, batch_resume, drawing_set, exb_workflow as exb, native, plot_pdf, reports, sheets
from .caxa_controller import _desktop_operation


def _native_sheet(snapshot):
    # _snapshot wraps the native singleton collections for the shared drawing-set scanner.
    fields = {key: snapshot[key][0]['fields'] if snapshot[key] else None for key in ('title', 'frame')}
    return dict(snapshot, **fields, bom=snapshot['tables'][0] if snapshot['tables'] else None)


def _number(value):
    if (not isinstance(value, str) or not value or value != value.strip() or any(ord(c) < 32 for c in value)
            or value.startswith(('=', '$', '+', '@')) or '%<' in value):
        raise ValueError('图号和前缀须为非空单行原文，不能有首尾空白、公式或链接。')
    return value


def _validate_rule(number_map, old_prefix, new_prefix):
    if number_map is not None:
        if old_prefix is not None or new_prefix is not None or not 1 <= len(number_map) <= 128:
            raise ValueError('请提供 1–128 个图号映射，或一对前缀，不要同时指定。')
        for old, new in number_map.items():
            _number(old)
            _number(new)
    elif _number(old_prefix).casefold() == _number(new_prefix).casefold():
        raise ValueError('新旧前缀不能相同或仅大小写不同。')


def _mapping(drawings, number_map, old_prefix, new_prefix):
    existing = {d['number'] for d in drawings if d.get('number')}
    mapping = number_map if number_map is not None else {
        _number(n): _number(new_prefix + n[len(old_prefix):]) for n in sorted(existing) if n.startswith(old_prefix)}
    problems = []
    taken = {n.casefold() for n in existing}
    if not mapping:
        problems.append('没有标题栏图号匹配给定前缀。')
    for old, new in mapping.items():
        if old not in existing:
            problems.append(f'找不到准确的标题栏图号：{old}')
        if new.casefold() in taken:
            problems.append(f'目标图号已占用或重复：{new}')
        taken.add(new.casefold())
    return mapping, problems


def _references(scan, mapping, prefix):
    edits, problems = defaultdict(list), defaultdict(list)
    targets = {k.casefold() for k in mapping.values()}
    originals = {k.casefold() for k in mapping}
    by_table = {}
    for part in scan['parts']:
        name, n, code = part['file'], part['row'], part.get('code', '')
        if code.casefold() in targets:
            problems[name].append(f'第 {n} 行已使用目标编号 {code}，改号会改变原有引用。')
        elif (code.casefold() in originals or prefix and code.startswith(prefix)):
            if code not in mapping or part['match'] != 'matched':
                reason = ('编号与标题栏原文不完全相同' if part['match'] == 'matched'
                          else drawing_set._LABELS[part['match']])
                problems[name].append(f'第 {n} 行编号 {code} 不能联动：{reason}。')
                continue
            table = scan['snapshots'][name]['tables'][0]
            if name not in by_table:
                by_table[name] = sheets._columns(table['headers'], table['rows'])[0]
            columns = by_table[name]
            if 'serial' not in columns or 'code' not in columns:
                problems[name].append(f'第 {n} 行缺少明确的序号或编号列。')
                continue
            row = table['rows'][n-1]
            col = columns['code']
            if row[col] != code:
                problems[name].append(f'第 {n} 行编号含首尾空白，不能按去空白后的值自动匹配。')
                continue
            edits[name].append(dict(row=n, serial=row[columns['serial']], column=table['headers'][col],
                                    old=row[col], new=mapping[code]))
    return edits, problems


def _linked_fields(scan, name, sheet, updates):
    """Use the original reference graph, before any code changes."""
    edits = []
    active = {d['number'].casefold() for d in scan['drawings'] if d.get('number')
              and any(k.strip() in drawing_set.TITLE_ALIASES[role] for k in updates.get(d['file'], {})
                      for role in ('name','material'))}
    for part in scan['parts']:
        if part['file'] != name:
            continue
        if part['match'] != 'matched':
            if ((part.get('code') or '').strip().casefold() in active
                    or active and part['match'] in ('origin_conflict','row_unresolved','self_reference')):
                raise ValueError(f"第 {part['row']} 行引用无法唯一核实，不能联动。")
            continue
        target, = part['candidates']
        fields = updates.get(target, {})
        if not fields:
            continue
        table = sheet['bom']
        cols, ambiguous = sheets._columns(table['headers'], table['rows'])
        row = table['rows'][part['row']-1]
        source = scan['snapshots'][target]['title'][0]['fields']
        for role in ('name', 'material'):
            aliases = drawing_set.TITLE_ALIASES[role]
            keys = [k for k in fields if k.strip() in aliases]
            if not keys:
                continue
            if (ambiguous or not {'serial','code',role} <= cols.keys()
                    or sum((f['name'] or '').strip() in aliases for f in source) != 1
                    or row[cols['code']] != part['code']):
                raise ValueError(f"第 {part['row']} 行字段不明确，不能联动。")
            value = fields[keys[0]]
            if not value or value != value.strip():
                raise ValueError('不能用空值或带首尾空格的值联动明细。')
            if row[cols[role]] != value:
                edits.append(dict(row=part['row'], serial=row[cols['serial']],
                                  column=table['headers'][cols[role]], old=row[cols[role]], new=value))
    return edits


def _steps(sheet, old, mapping, edits, fields=None):
    space = sheet['space_name']
    sheets._check_page(sheet, space)
    aliases = drawing_set.TITLE_ALIASES['number']
    title = [f for f in sheet['title'] or [] if (f['name'] or '').strip() in aliases]
    frame = [f for f in sheet['frame'] or [] if (f['name'] or '').strip() in aliases]
    if len(title) != 1 or not old or title[0]['value'] != old:
        raise ValueError('标题栏图号缺失、不唯一或含首尾空白，不能按文件名推断。')
    if len(frame) > 1 or frame and frame[0]['value'] not in ('', old):
        raise ValueError('图框图号不唯一或与标题栏不一致。')
    table = sheet['bom']
    if table and table['rows']:
        columns, ambiguous = sheets._columns(table['headers'], table['rows'])
        if (not {'serial', 'code'} <= columns.keys() or ambiguous
                or any(not r or not isinstance(r[columns['code']], str) for r in table['rows'])):
            raise ValueError('明细序号或编号列缺失、列有歧义或内容无法核实。')
    elif sheet['callouts']:
        raise ValueError('存在序号对象，但没有可核对的明细表。')
    steps = []
    if old in mapping or fields:
        patch = dict(fields or {})
        if any(k.strip() in aliases for k in patch):
            raise ValueError('图号只能通过整套映射修改。')
        clear = [key for key, value in patch.items() if value == '']
        for key in clear:
            del patch[key]
        mirror = {}
        if old in mapping:
            patch[title[0]['name']] = mapping[old]
            if frame and frame[0]['value'] == old:
                mirror[frame[0]['name']] = mapping[old]
        steps.append(sheets._field_request(sheet, space, patch, mirror, clear))
    # Independent cells, original row order. Each CRX save is private until the entire set passes.
    for start in range(0, len(edits), 16):
        steps.append(sheets._bom_request(sheet, space, edits[start:start+16], allow_code_change=True))
    return steps


def _verify_set(stage, rows, jobs, scan, *, title_aliases=drawing_set.TITLE_ALIASES):
    actual = drawing_set._scan(stage, False, 'native_file', keep_sheets=True, title_aliases=title_aliases)
    if not actual['scan_complete']:
        return {**actual, 'phase': 'verify_set'}
    outputs = {r['file']: r['output_name'] for r in rows}
    if set(actual['snapshots']) != set(outputs.values()):
        raise ValueError('暂存图集不完整或含未预览图纸。')
    for row in rows:
        after = actual['snapshots'][row['output_name']]
        if after['file_revision'] != row['output_revision']:
            raise ValueError(f"{row['file']}：暂存文件已变化。")
        sheets._check_saved(jobs[row['file']][1], _native_sheet(after), row['changes'])
    # Compare attachment targets by file identity, not merely by the count of matched codes.
    expected = {(outputs[p['file']], p['row']): outputs[p['candidates'][0]]
                for p in scan['parts'] if p['match'] == 'matched'}
    observed = {(p['file'], p['row']): p['candidates'][0] for p in actual['parts'] if p['match'] == 'matched'}
    if observed != expected:
        raise ValueError('整套重读后的装配明细引用对象发生变化。')


def _catalog(rows):
    index = dict(name='图纸目录', headers=['原相对路径', '交付图纸', '原图号', '交付图号', '图名', '材料', '明细改号数', '对应 PDF'],
                 rows=[[r['file'], r['output_name'], r['old_number'], r['number'], r.get('name'), r.get('material'),
                        r['reference_count'], r.get('pdf_name')] for r in rows])
    changes = dict(name='改号明细', headers=['交付图纸', '区域', '字段或列名', '明细行', '序号（不变）', '旧值', '新值'], rows=[])
    section = {'title': '标题栏', 'frame': '图框', 'bom': '明细表'}
    for r in rows:
        for c in r['changes']:
            changes['rows'].append([r['output_name'], section[c['section']], c.get('name', c.get('column')),
                                    c.get('row'), c.get('serial'), c['old'], c['new']])
    with TemporaryDirectory(prefix='caxa-number-index-') as temp:
        path = Path(temp)/'index.xlsx'
        reports._excel(json.dumps({'tabs': [index, changes]}, ensure_ascii=False).encode(), path, temp)
        return path.read_bytes()


def _pdfs(stage, rows, attach, python):
    with TemporaryDirectory(prefix='caxa-number-plots-') as temp:
        folder = Path(temp).resolve(strict=True)
        for i, row in enumerate(rows):
            data = batch._read_unchanged(stage/row['output_name'], row['output_revision'])
            failure = plot_pdf._stage_page(data, row, folder/f'{i}.pdf', request_key='plot_request_id')
            if failure:
                return failure
        plot_pdf._verify(folder, rows, [], python)
        for i, row in enumerate(rows):
            pdf = (folder/f'{i}.pdf').read_bytes()
            if exb._revision(pdf) != row['pdf_revision']:
                raise ValueError('校验后的 PDF 发生变化。')
            attach(row['pdf_name'], pdf)


@_desktop_operation()
def caxa_renumber_drawing_set(folder_path: str, output_folder: str,
                              number_map: dict[str, str] | None = None, old_prefix: str | None = None,
                              new_prefix: str | None = None, recursive: StrictBool = False,
                              naming: Literal['original', 'number', 'number_name'] = 'original',
                              include_catalog: StrictBool = True, include_pdf: StrictBool = False,
                              preview_id: str | None = None, resume: StrictBool = False) -> dict:
    """整套联动改图号。只读已保存的单页 EXB，预览后以相同参数和 preview_id 另存到全新目录。

    传 number_map（旧图号到新图号），或 old_prefix + new_prefix（区分大小写的字面前缀）。按标题栏唯一图号
    匹配，同值图框和各级装配明细的编号/代号同步；不改序号、名称、备注，不按文件名猜测。复核整套内部引用以及改动装配的行标识、引线。
    默认附图纸目录和改号明细 Excel，始终附 changes.json。include_pdf=true 另印同名整图 PDF，需空闲图板。
    需要 CAXA 2027 + CRX 0.9（打印需中文版 1.3）。最多 128 张、256 MiB、4096 行。未知回执不得重发。
    resume=true 在确认后保存 EXB 断点。中断后用原参数重新预览和确认，复用已核验副本。
    源图或参数改变时须重新预览并另选输出目录。可选 PDF 仍使用现有打印回执保护。
    """
    return _run_renumber(folder_path, output_folder, number_map, old_prefix, new_prefix,
                         recursive, naming, include_catalog, include_pdf, preview_id, resume)


def _run_renumber(folder_path, output_folder, number_map, old_prefix=None, new_prefix=None,
                  recursive=False, naming='original', include_catalog=True, include_pdf=False,
                  preview_id=None, resume=False, *, title_updates=None, sync=False, revisions=None):
    root, output = batch._folders(folder_path, output_folder)
    if naming not in ('original', 'number', 'number_name'):
        raise ValueError('请选择 original、number 或 number_name。')
    _validate_rule(number_map, old_prefix, new_prefix)
    checkpoint = batch_resume.Checkpoint(output)
    scan = drawing_set._scan(root, recursive, 'native_file', keep_sheets=True)
    if not scan['scan_complete']:
        return {**scan, 'phase': 'inspect'}
    if revisions is not None and revisions != {d['file']:d['revision'] for d in scan['drawings']}:
        raise ValueError('整套改号必须包含所有图纸，且源图未变化。请重新扫描并全部勾选。')
    updates = title_updates or {}
    if set(updates) - set(scan['snapshots']):
        raise ValueError('改号清单中有未知文件。')
    mapping, problems = _mapping(scan['drawings'], number_map, old_prefix, new_prefix)
    edits, issues = _references(scan, mapping, old_prefix)
    rows, jobs, names = [], {}, defaultdict(list)
    for path, drawing in zip(scan['inventory'], scan['drawings']):
        name, old = drawing['file'], drawing.get('number')
        row = dict(file=name, old_number=old, number=mapping.get(old, old), name=drawing.get('name'),
                   material=drawing.get('material'), source_revision=drawing.get('revision'),
                   space_name=drawing.get('space_name'), changes=[], issues=issues[name], reference_count=len(edits[name]))
        rows.append(row)
        row['issues'].extend(drawing_set._LABELS[f] for f in drawing['flags']
                             if f in ('duplicate_number', 'unreadable', 'ambiguous_title'))
        row['issues'].extend(drawing_set._LABELS[f] for _, f in drawing.get('table_flags', []))
        if row['issues']:
            continue
        try:
            before = _native_sheet(scan['snapshots'][name])
            fields = updates.get(name)
            steps = _steps(before, old, mapping, edits[name], fields)
            for role in ('name','material'):
                values = [v for k,v in (fields or {}).items() if k.strip() in drawing_set.TITLE_ALIASES[role]]
                if values:
                    row[role] = values[0]
            if sync:
                linked = _linked_fields(scan, name, before, updates)
                steps.extend(sheets._bom_steps(before, linked))
            row['changes'] = [c for part, _ in steps for c in part]
            row['output_name'] = batch._filename(path.name, row, False, naming)
            names[row['output_name'].casefold()].append(row)
            data = batch._read_unchanged(path, row['source_revision'])
            identity, failure = sheets._code_identity(data, before, row['changes'], check_table=bool(steps))
            if failure:
                return {**failure, 'file': name, 'published': False}
            if sync and linked and (identity is None or any(e['column'] not in identity[0] for e in linked)):
                raise ValueError('无法确认明细列在图面上可见。')
            if include_pdf:
                receipt, _ = native.sheet_copy(data, design='inspect_paper_copy')
                if receipt['state'] != 'sheet_read':
                    return dict(state='batch_blocked', phase='inspect_paper', receipt=receipt, file=name, published=False)
                row.update(plot_pdf._paper(receipt), pdf_name=Path(row['output_name']).with_suffix('.pdf').name)
            jobs[name] = (path, before, (steps, identity))
        except (OSError, ValueError) as exc:
            row['issues'].append(str(exc)[:400])
    for group in names.values():
        if len(group) > 1:
            for row in group:
                row['issues'].append('多张图纸交付文件名相同。')
    if include_catalog and os.environ.get('CAXA_DESKTOP_XLSX') != 'local':
        try:
            reports._node()
        except RuntimeError as exc:
            problems.append(str(exc))
    runtime = plot_pdf.runtime_status() if include_pdf else None
    if runtime and not runtime['available']:
        problems.append(runtime['reason'])
    policy = dict(operation='renumber_drawing_set', number_map=mapping, old_prefix=old_prefix, new_prefix=new_prefix,
                  recursive=recursive, naming=naming, include_catalog=include_catalog, include_pdf=include_pdf,
                  source_revision=scan['revision'])
    plan = dict(**policy, folder_path=str(root), output_folder=str(output), drawings=rows, file_count=len(rows),
                changed_file_count=sum(bool(r['changes']) for r in rows), reference_count=sum(map(len, edits.values())),
                number_count=len(mapping), problems=problems, published=False)
    if problems or any(r['issues'] for r in rows):
        return dict(plan, state='batch_blocked')

    def unchanged():
        if output.parent.resolve(strict=True) != output.parent:
            raise ValueError('输出目录已变化，请重新预览。')
        drawing_set._unchanged(root, recursive, scan, verify_content=True)

    def finalize(stage, attach):
        failure = _verify_set(stage, rows, jobs, scan)
        if failure:
            return failure
        if include_catalog:
            try:
                attach('图纸目录.xlsx', _catalog(rows))
            except RuntimeError as exc:
                return dict(state='batch_failed', phase='catalog', reason=str(exc))
        if include_pdf:
            return _pdfs(stage, rows, attach, runtime['executable'])

    key = exb._revision(json.dumps(plan, sort_keys=True).encode())
    if preview_id is not None and preview_id != key:
        raise ValueError('图纸、编号规则或交付选项已变化，请重新预览。未发布。')
    checkpoint.check(key)
    unchanged()
    if preview_id is None:
        return dict(plan, **checkpoint.summary(), state='preview', preview_id=key)
    checkpoint = checkpoint if checkpoint.state is not None or resume else None
    if checkpoint:
        checkpoint.begin(key)
    failure = batch._publish_set(output, rows, jobs, unchanged, writer=sheets._write_verified,
                                 report=policy, finalize=finalize, checkpoint=checkpoint)
    if failure:
        return {**failure, **(checkpoint.summary() if checkpoint else {})}
    return dict(plan, **batch._finish_checkpoint(checkpoint), state='renumber_verified', published=True,
                references_verified=True)
