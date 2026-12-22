"""Round-trip existing native BOM rows. Rebuild all authority from the selected saved EXBs."""
from collections import defaultdict
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from . import batch, drawing_set, exb_workflow as exb, native, reports, sheets, templates, title_excel

_EDIT, _BASE = '明细填写', '导出底稿'
_HEADERS = ['图纸文件', '图页', '原行', '序号', '代号', '名称', '材料', '数量', '单重', '备注',
            '原总重', '关联零件图', '标题栏名称', '标题栏材料', '导出时核对']
_ROLES = ['serial', 'code', 'name', 'material', 'quantity', 'unit_weight', 'remark', 'total_weight']


def _scan(root, recursive, files):
    scope = templates.scope(files, 'native_file')
    selected = batch._selection(root, recursive, scope)
    docs, versions, drawings, parts = {}, {}, [], []
    for name, (path, _) in selected.items():
        data = exb._read_bytes(path)
        raw, _ = native.sheet_copy(data, bom=True)
        if raw['state'] != 'sheet_read':
            return {**raw, 'file': name, 'phase': 'inspect', 'published': False}
        sheets._check_page(raw, raw['space_name'])
        versions[name] = exb._revision(data)
        title = raw['title'] or []
        info, ambiguous = drawing_set._title({'title': [{'fields': title}]})
        drawing = dict(file=name, flags=[], **info)
        if ambiguous:
            drawing['flags'].append('ambiguous_title')
        if not info.get('number'):
            drawing['flags'].append('missing_number')
        drawings.append(drawing)
        docs[name] = (path, raw)
        table = raw['bom']
        if table and table['rows']:
            drawing_set._read_parts({'tables': [table]}, drawing, parts)
            if drawing.get('table_flags') and any(flag == 'invalid_table' for _, flag in drawing['table_flags']):
                raise ValueError(f'{name}: incomplete native BOM.')
    if not parts:
        raise ValueError('No saved BOM rows in this selection.')
    issues = drawing_set._check(drawings, parts)
    stamp = exb._revision(json.dumps(versions, sort_keys=True).encode())
    records = {}
    for part in parts:
        name, n = part['file'], part['row']
        raw = docs[name][1]
        table = raw['bom']
        headers, original = table['headers'], table['rows'][n-1]
        cols, _ = sheets._columns(headers, table['rows'])
        weights = sheets._weight_columns(headers)
        if weights:
            cols['unit_weight'], cols['total_weight'] = weights
        row = [name, raw['space_name'], str(n)] + [(original[cols[k]] or '') if k in cols else '' for k in _ROLES]
        target = part['candidates'][0] if part['match'] == 'matched' else ''
        linked = docs[target][1]['title'] if target else []
        title, _ = drawing_set._title({'title': [{'fields': linked or []}]})
        labels = [drawing_set._LABELS[k] for k in part['flags']] or [drawing_set._LABELS[part['match']]]
        if weights and any((row[8], row[10])):
            try:
                result = sheets._weight(row[7], row[8])
                ok = sheets._DECIMAL.fullmatch(row[10]) and Decimal(result) == Decimal(row[10])
            except ValueError:
                ok = False
            if not ok:
                labels.append('重量待核对')
                issues.append(dict(file=name, row=n, issue='weight_mismatch', quantity=row[7],
                                   unit_weight=row[8], total_weight=row[10]))
        row += [target, title.get('name', ''), title.get('material', ''), '；'.join(labels)]
        editable = {j: headers[cols[k]] for j, k in enumerate(_ROLES, 3) if 5 <= j <= 9 and k in cols
                    and original[cols[k]] is not None and row[3] and 'duplicate_serial' not in part['flags']
                    and (k != 'unit_weight' or 'quantity' in cols)}
        records[name, str(n)] = (row, editable, part)

    def unchanged():
        if root.resolve(strict=True) != root or batch._selection(root, recursive, scope).keys() != selected.keys():
            raise ValueError('Drawing selection changed. Export again.')
        for name, (path, _) in docs.items():
            batch._read_unchanged(path, versions[name])

    return docs, versions, records, stamp, issues, unchanged


def caxa_export_bom_edit_excel(folder_path: str, output_path: str, files: list[str] | None = None,
                               recursive: bool = False) -> dict[str, Any]:
    """Export saved EXB assembly rows and part-title comparisons to a NEW editable .xlsx (CRX 0.8+).

    Select exact relative files including parts, or all EXBs in the folder. Edit yellow cells in 明细填写
    as literal text. Row sorting is allowed. Keep identifiers and 导出底稿 intact. Weight units are as drawn.
    Use the same selection with caxa_import_bom_excel for a native diff. This is not a statistics report.
    """
    root, output = templates.folder(folder_path), reports._output(output_path)
    scan = _scan(root, recursive, files)
    if isinstance(scan, dict):
        return scan
    docs, _, records, stamp, issues, unchanged = scan
    rows = [r for r, _, _ in records.values()]
    report = {'bomWorkbook': True, 'tabs': [
        dict(name=_EDIT, headers=_HEADERS + ['试算总重'], rows=[r + [''] for r in rows],
             editable=[list(cols) for _, cols, _ in records.values()]),
        dict(name=_BASE, headers=_HEADERS + ['图组版本'], rows=[r + [stamp] for r in rows])]}
    return {**reports._save_excel(output, report, unchanged), 'state': 'bom_workbook_exported',
            'file_count': len(docs), 'row_count': len(rows), 'issues': issues, 'set_revision': stamp}


def _index(tabs, name, last):
    grid = tabs.get(name)
    if not grid or grid[0] != _HEADERS + [last] or not 2 <= len(grid) <= 4097:
        raise ValueError(f'{name}: altered headers or missing rows.')
    result = {}
    for row in grid[1:]:
        if len(row) != len(grid[0]) or not all(isinstance(item, str) for item in row):
            raise ValueError(f'{name}: use the exported grid and literal text.')
        key = row[0], row[2]
        if key in result:
            raise ValueError(f'{name}: duplicate source row {key}.')
        result[key] = row
    return result


def _diff(records, stamp, tabs, docs, sync):
    edited = _index(tabs, _EDIT, '试算总重')
    base = _index(tabs, _BASE, '图组版本')
    if edited.keys() != base.keys() or base.keys() != records.keys():
        raise ValueError('Drawing selection or row identities changed. Do not add, remove or rename rows.')
    edits, links, references = defaultdict(list), defaultdict(dict), defaultdict(set)
    for key, (old, allowed, part) in records.items():
        name, n = key
        if base[key] != old + [stamp]:
            raise ValueError(f'{name} row {n}: original drawing set or baseline changed. Export again.')
        row = edited[key]
        if old[11]:
            for j in (5, 6):
                references[old[11], j].add(row[j])
        for j, previous in enumerate(old):
            value = row[j]
            if previous == value:
                continue
            if j not in allowed:
                raise ValueError(f'{name} row {n}: protected or unavailable field {_HEADERS[j]}.')
            edits[name].append(dict(row=int(n), serial=old[3], column=allowed[j], old=previous, new=value))
            if not sync or j not in (5, 6) or part['match'] in ('external', 'standard'):
                continue
            target = old[11]
            if not target:
                raise ValueError(f'{name} row {n}: no unique title number match. Cannot sync titles.')
            fields = docs[target][1]['title'] or []
            for role in ('number', _ROLES[j-3]):
                matches = [f for f in fields if (f['name'] or '').strip() in drawing_set.TITLE_ALIASES[role]]
                if len(matches) != 1 or matches[0]['value'] is None:
                    raise ValueError(f'{target}: missing or ambiguous title field {role}.')
            links[target][j] = (matches[0]['name'], value)
    title_updates = {}
    for target, fields in links.items():
        if any(len(references[target, j]) != 1 for j in fields):
            raise ValueError(f'{target}: conflicting references across assemblies. Reconcile before syncing.')
        title_updates[target] = dict(fields.values())
    return edits, title_updates


def _write(data, before, changes, groups):
    for chunk, payload in groups:
        before, data = sheets._fill_verified(data, before, chunk, payload)
        if data is None:
            break
    return before, data


def _groups(raw, edits, fields):
    # Keep the quantity, unit and derived total of one row in the same native transaction.
    pending = []
    grouped = defaultdict(list)
    for edit in edits:
        grouped[edit['row']].append(edit)
    space = raw['space_name']
    for group in grouped.values():
        try:
            sheets._bom_request(raw, space, pending + group, recalculate_weights=True)
        except ValueError:
            if not pending:
                raise
            yield sheets._bom_request(raw, space, pending, recalculate_weights=True)
            pending = []
        pending += group
    if pending:
        yield sheets._bom_request(raw, space, pending, recalculate_weights=True)
    if fields:
        changes, payload = sheets._field_request(raw, space, fields, None)
        if changes:
            yield changes, payload


def caxa_import_bom_excel(folder_path: str, workbook_path: str, output_folder: str,
                          files: list[str] | None = None, recursive: bool = False,
                          sync_titles: bool = False, preview_id: str | None = None) -> dict[str, Any]:
    """Preview changed native BOM cells and derived weights; confirm with identical arguments and preview_id.

    Use the same folder and selection as caxa_export_bom_edit_excel. sync_titles also sends edited names
    and materials to uniquely matched part titles by drawing number, never by filename. Conflicts stop the set.
    Review drawings[].changes and source_issues. Only changed copies go to a NEW folder outside the source.
    Original EXBs and workbook are not modified. Does not change serials or add/delete rows.
    """
    root, output = batch._folders(folder_path, output_folder)
    path = Path(workbook_path).expanduser()
    if not path.is_absolute() or path.suffix.lower() != '.xlsx' or ':' in path.name:
        raise ValueError('Choose the absolute path of the exported .xlsx.')
    path = path.resolve(strict=True)
    data = title_excel._read_book(path)
    revision = exb._revision(data)
    tabs = {t['name']: t['data'] for t in title_excel._read_tabs(data, '--read-bom')}
    scan = _scan(root, recursive, files)
    if isinstance(scan, dict):
        return scan
    docs, versions, records, stamp, issues, check = scan
    edits, titles = _diff(records, stamp, tabs, docs, sync_titles)
    jobs, rows, names = {}, [], set()
    for name in sorted(edits.keys() | titles.keys()):
        file, raw = docs[name]
        groups = list(_groups(raw, edits[name], titles.get(name)))
        changes = [c for chunk, _ in groups for c in chunk]
        if not changes:
            continue
        batch._validate_name(file.name)
        if file.name.casefold() in names:
            raise ValueError(f'Duplicate output name: {file.name}. Select a smaller set.')
        names.add(file.name.casefold())
        rows.append(dict(file=name, space_name=raw['space_name'], source_revision=versions[name],
                         output_name=file.name, changes=changes))
        jobs[name] = file, raw, groups

    def unchanged():
        check()
        if output.parent.resolve(strict=True) != output.parent or exb._revision(title_excel._read_book(path)) != revision:
            raise ValueError('Workbook or output folder changed. Preview again.')

    unchanged()
    plan = dict(folder_path=str(root), workbook_path=str(path), workbook_revision=revision, set_revision=stamp,
                output_folder=str(output), sync_titles=sync_titles, recursive=recursive, drawings=rows,
                file_count=len(rows), source_issues=issues, published=False)
    if not rows and preview_id is None:
        return {**plan, 'state': 'no_changes'}
    key = exb._revision(json.dumps(plan, sort_keys=True).encode())
    if preview_id is None:
        return {**plan, 'state': 'preview', 'preview_id': key}
    if not rows or key != preview_id:
        raise ValueError('Workbook, selection, output or synchronization changed. Preview again.')
    report = dict(workbook_revision=revision, set_revision=stamp, sync_titles=sync_titles,
                  source_issues=issues, verification='reopened_native_fields_bom_and_callouts_not_rendering')
    failure = batch._publish_set(output, rows, jobs, unchanged, writer=_write, report=report)
    if failure:
        return {**failure, 'published': False, 'phase': 'publish'}
    return {**plan, 'state': 'batch_verified', 'published': True, 'report_path': str(output / 'changes.json')}
