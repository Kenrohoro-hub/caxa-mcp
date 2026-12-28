"""Revision-bound native edits on detached, single-page EXB copies only."""
from collections import Counter
from copy import deepcopy
import json
import math
from pathlib import Path
import re
from typing import Any, Literal

from pydantic import StrictBool
from typing_extensions import TypedDict

from . import batch, exb_workflow as exb, native, sheets

_EXTRA = ('circles', 'frame_lines', 'data_rows', 'displayed_numbers')


class _ReceiptError(Exception):
    def __init__(self, receipt, phase):
        self.result = {**receipt, 'phase': phase, 'published': False}


def _request(data, op='inspect_design_copy', fields=None, template=None):
    receipt, saved = native.sheet_copy(data, fields, design=op, template=template)
    if receipt['state'] != 'sheet_read':
        raise _ReceiptError(receipt, op)
    if op != 'audit_links_copy' and any(k not in receipt for k in _EXTRA):
        raise ValueError('Incomplete native design response. Nothing published.')
    if fields is not None and not saved:
        raise ValueError('Missing native result. Nothing published.')
    return receipt, saved


def _source(file_path, revision=None):
    path = exb._exb_path(file_path).resolve(strict=True)
    batch._validate_name(path.name)
    if path.suffix.lower() != '.exb':
        raise ValueError('Use a regular EXB file.')
    data = exb._read_bytes(path)
    actual = exb._revision(data)
    if revision is not None and revision != actual:
        raise ValueError('EXB file_revision changed. Inspect the saved design again.')
    return path, data, actual


def _frame(lines):
    if not lines:
        return None
    points = [point for line in lines for point in line]
    return dict(line_count=len(lines), bounds=[[min(p[i] for p in points) for i in (0, 1)],
                                              [max(p[i] for p in points) for i in (0, 1)]],
                line_revision=exb._revision(json.dumps(lines).encode()))


def _serials(sheet):
    bom, rows = sheet['bom'], sheet['data_rows']
    if not bom or not rows or bom['rows'] != [r['values'] for r in rows]:
        raise ValueError('Require one complete, nonempty native BOM matching the data records.')
    headers = bom['headers']
    cols, ambiguous = sheets._columns(headers, bom['rows'])
    if ('serial' not in cols or ambiguous or len(set(headers)) != len(headers)
            or any(not h or not h.strip() or any(ord(c) < 32 for c in h) for h in headers)):
        raise ValueError('BOM needs unambiguous column names and one serial column.')
    serials = {}
    for row in rows:
        key = row['id']
        if (type(key) is not int or not 0 < key <= 1000000000 or key in serials
                or len(row['values']) != len(headers) or not all(isinstance(v, str) for v in row['values'])):
            raise ValueError('Invalid or repeated native row identifier, or incomplete cells.')
        raw = row['values'][cols['serial']]
        if not re.fullmatch(r'\$?[1-9][0-9]{0,8}', raw):
            raise ValueError('Require positive numeric serials with optional native $ prefix.')
        serials[key] = sheets._display_serial(raw)
    if len(set(serials.values())) != len(rows):
        raise ValueError('Duplicate serials in this BOM.')
    return serials


def _links(data, sheet):
    # The current-format parser cannot read every part object. CAXA makes a disposable
    # compatibility copy for these records only; neither input nor output uses that format.
    serials = _serials(sheet)
    audit, legacy = _request(data, 'audit_links_copy', sheet['space_name'])
    if any(audit.get(k) != sheet[k] for k in ('space_name', 'paper_count', 'bom', 'callouts', 'callouts_truncated')):
        raise ValueError('Compatibility copy changed the native table or callouts.')
    doc = exb._decode(legacy)
    tables = [e for e in doc.entities if e.kind == 'BomTable']
    numbers = [e for e in doc.entities if e.kind == 'PartNumber']
    display = sheet['displayed_numbers']
    if (len(tables) != 1 or tables[0].attributes.hide_flag_raw or len(numbers) != len(display)
            or len(display) != len(sheet['callouts'])):
        raise ValueError('Cannot verify one visible table and all part callouts.')
    table = tables[0]
    cached = sheets._cached_table(table.geometry)
    headers = sheet['bom']['headers']
    visible_keys = [sheets._header_key(h) for h in cached.get('headers') or []]
    native_keys = [sheets._header_key(h) for h in headers]
    if (cached.get('error') or cached.get('unresolved') or not visible_keys or not all(visible_keys)
            or any(native_keys.count(h) != 1 for h in visible_keys) or len(set(visible_keys)) != len(visible_keys)):
        raise ValueError('Cannot resolve the displayed BOM columns or rows.')
    indices = [native_keys.index(h) for h in visible_keys]
    col = sheets._columns(headers, sheet['bom']['rows'])[0]['serial']
    if col not in indices:
        raise ValueError('The serial column is not displayed.')
    expected = [[sheets._display_serial(v[i]) if i == col else v[i] for i in indices] for v in sheet['bom']['rows']]
    if cached['rows'] != expected:
        raise ValueError('Displayed BOM does not match native rows. No output published.')
    links = []
    for entity, visible, raw in zip(numbers, display, sheet['callouts']):
        g = entity.geometry
        ids = [item.geometry.index_raw for item in g.items]
        labels = [t.contents for item in g.items for t in sheets._primitives(item.geometry)
                  if getattr(t, 'kind', None) == 'Text']
        if (entity.block_id != table.block_id or g.table_reference.id_raw != table.geometry.table_reference.id_raw
                or g.override_count_raw or not ids or len(ids) != len(raw) or any(k not in serials for k in ids)
                or visible['status'] != 0 or visible['texts'] != labels or labels != [serials[k] for k in ids]
                or any(t not in ('', label, '$'+label) for t, label in zip(raw, labels))):
            raise ValueError('Unresolved or stale part-number association. No output published.')
        links.append(dict(row_ids=ids, labels=labels, leader=g.leader_points))
    return [headers[i] for i in indices], links


def bom_identity(data, sheet, code_header):
    """Bind a code edit to the visible table, native row IDs and all leader associations."""
    design, _ = _request(data)
    sheets._check_saved(sheet, design, [])
    headers, links = _links(data, design)
    if code_header not in headers:
        raise ValueError('The drawing code column is not displayed. No output published.')
    return headers, links, [r['id'] for r in design['data_rows']]


def caxa_inspect_native_design(file_path: str, include_links: bool = False, offset: int = 0,
                               limit: int = 100, file_revision: str | None = None) -> dict[str, Any]:
    """Read saved single-page EXB circles, frame line bounds and native BOM row IDs (CAXA 2027 + CRX 0.9).

    For complete callout IDs and displayed table checks request include_links=True on an assembly. Results
    are paged separately with the same offset. Pass file_revision on subsequent pages. Does not activate a file.
    """
    if offset and not file_revision:
        raise ValueError('Supply file_revision for subsequent pages.')
    path, data, revision = _source(file_path, file_revision)
    try:
        sheet, _ = _request(data)
        sheets._check_page(sheet, sheet['space_name'])
        circles = [dict(index=i, diameter=2*c['radius'], **c) for i, c in enumerate(sheet['circles'], 1)]
        result = dict(state='design_read', file_path=str(path), file_revision=revision,
                      space_name=sheet['space_name'], frame=_frame(sheet['frame_lines']), frame_fields=sheet['frame'],
                      circles=sheets._page(circles, offset, limit), headers=(sheet['bom'] or {}).get('headers', []),
                      rows=sheets._page(sheet['data_rows'], offset, limit), callout_count=len(sheet['callouts']),
                      scope='saved_single_page_direct_circles_frame_lines_native_bom')
        if include_links:
            result['visible_headers'], links = _links(data, sheet)
            result['links'] = sheets._page(links, offset, limit)
            counts = Counter(key for link in links for key in link['row_ids'])
            result['link_review'] = sheets._page([
                {'row_id': key, 'serial': serial, 'leader_count': counts[key]}
                for key, serial in _serials(sheet).items() if counts[key] != 1], offset, limit)
        batch._read_unchanged(path, revision)
        return result
    except _ReceiptError as exc:
        return exc.result


class CircleResize(TypedDict):
    __pydantic_config__ = {'extra': 'forbid', 'strict': True}
    index: int
    center: list[float]
    old_diameter: float
    new_diameter: float


def _resize(expected, edits):
    if not 1 <= len(edits) <= 16:
        raise ValueError('Select 1–16 direct circles.')
    lines, seen = [], set()
    for edit in edits:
        i, center, old, new = (edit[k] for k in ('index', 'center', 'old_diameter', 'new_diameter'))
        if (type(i) is not int or i in seen or not 1 <= i <= len(expected['circles']) or len(center) != 3
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in [*center, old, new])
                or new <= 0 or new/2 <= 0 or old == new):
            raise ValueError('Invalid or duplicate circle, center or diameter.')
        circle = expected['circles'][i-1]
        if circle['locked'] or circle['center'] != center or circle['radius'] * 2 != old:
            raise ValueError('Protected layer, old diameter or center mismatch.')
        seen.add(i)
        lines.append(' '.join(map(str, [i, *center, circle['radius'], new/2])))
        circle['radius'] = new/2
    return sheets._payload(expected['space_name'], lines)


def _template(path, *, extension='.cfm'):
    batch._validate_name(path.name)
    if (not path.is_absolute() or path.suffix.lower() != extension or not path.is_file()
            or path.resolve(strict=True) != path):
        raise ValueError(f'Select an absolute CAXA {extension} template path.')
    with path.open('rb') as stream:
        data = stream.read(8*1024*1024+1)
    if not 0 < len(data) <= 8*1024*1024:
        raise ValueError(f'Choose a nonempty {extension} up to 8 MiB.')
    return data


def _replace_frame(expected, after, saved):
    before_frame, new_frame = _frame(expected['frame_lines']), _frame(after['frame_lines'])
    if not before_frame or not new_frame or before_frame['line_revision'] == new_frame['line_revision']:
        raise ValueError('No verifiable change in the frame definition lines.')
    if any(not math.isclose(a, b, rel_tol=0, abs_tol=1e-6) for x, y in zip(before_frame['bounds'], new_frame['bounds'])
           for a, b in zip(x, y)):
        raise ValueError('Template frame bounds differ. Use the original paper size and orientation.')
    old, new = expected['frame'] or [], after['frame'] or []
    if (any(f['value'] is None or not (f['name'] or '').strip() for f in old + new)
            or any(len(fields) != len({f['name'].strip().casefold() for f in fields}) for fields in (old, new))):
        raise ValueError('Unreadable or ambiguous frame attributes.')
    preserved = {f['name']: f['value'] for f in old if f['value']}
    if (any(not sheets._writable_field(k) for k in preserved)
            or any(f['value'] and preserved.get(f['name']) != f['value'] for f in new)):
        raise ValueError('Cannot replace a signed or ambiguous frame or introduce new template text.')
    expected['frame_lines'] = after['frame_lines']
    expected['frame'] = [{**f, 'value': preserved.get(f['name'], f['value'])} for f in new] if new else after['frame']
    if preserved:
        # CAXA may carry matching attributes forward itself. Restore only those it left empty.
        changes, payload = sheets._field_request(after, after['space_name'], None, preserved)
        if changes:
            receipt, saved = sheets._fill_verified(saved, after, changes, payload)
            if saved is None:
                raise _ReceiptError(receipt, 'restore_frame_attributes')
            after, _ = _request(saved)
    return after, saved, dict(old=before_frame, new=new_frame, preserved=preserved,
                              old_fields=[f['name'] for f in old], new_fields=[f['name'] for f in new])


def _row_edit(expected, links, action, insert_at, values, serial_order, delete_serial, plain_2d, sort_by=None):
    rows = expected['data_rows']
    serials = _serials(expected)
    headers = expected['bom']['headers']
    cols, _ = sheets._columns(headers, expected['bom']['rows'])
    serial = cols['serial']
    if any(not sheets._writable_field(h) for h in headers):
        raise ValueError('Cannot restructure a table with sign-off columns.')
    old_order = [r['values'][serial] for r in rows]
    change = dict(action=action, old_order=old_order, verified_callouts=len(links))
    if sort_by is not None:
        if action != 'sort' or serial_order is not None or sort_by not in ('serial','code','name','material'):
            raise ValueError('自动排序仅用于 sort，不能同时指定 serial_order。')
        if sort_by not in cols or any(not row['values'][cols[sort_by]].strip() for row in rows):
            raise ValueError('排序列缺失、有歧义或含空值。')

        def sort_key(row):
            value = row['values'][cols[sort_by]].strip()
            if sort_by == 'serial':
                return int(sheets._display_serial(value))
            return [int(s) if i % 2 else s.casefold() for i,s in enumerate(re.split('([0-9]+)', value))]

        serial_order = [row['values'][serial] for row in sorted(rows, key=sort_key)]
        change['sort_by'] = sort_by
        change['sort_header'] = headers[cols[sort_by]]
    linked = {key for link in links for key in link['row_ids']}
    if action == 'insert':
        if (not values or serial_order is not None or delete_serial is not None or plain_2d
                or type(insert_at) is not int or not 1 <= insert_at <= len(rows)+1 or len(rows) >= 4096):
            raise ValueError('Insert requires only insert_at (1-based) and values by exact heading.')
        permitted = {headers[i] for k, i in cols.items() if k in ('serial', 'name', 'code', 'quantity', 'material', 'remark')}
        weights = sheets._weight_columns(headers)
        if weights:
            permitted.add(headers[weights[0]])
        if (set(values) - permitted or any(not v.strip() or any(ord(c) < 32 for c in v) or '%<' in v
               or v.lstrip().startswith(('=', '+', '@')) or (h != headers[serial] and v.lstrip().startswith('$'))
               for h, v in values.items())):
            raise ValueError('Unknown, protected, empty, multiline or linked cells in the new row.')
        cells = [values.get(h, '') for h in headers]
        if ('name' not in cols or 'quantity' not in cols or not cells[cols['name']]
                or not sheets._DECIMAL.fullmatch(cells[cols['quantity']]) or not cells[cols['quantity']].strip('0.')):
            raise ValueError('Supply a name, a positive quantity and a unique serial.')
        if weights and cells[weights[0]]:
            cells[weights[1]] = sheets._weight(cells[cols['quantity']], cells[weights[0]])
        if any(v.startswith('$') != cells[serial].startswith('$') for v in old_order):
            raise ValueError('Use the serial prefix of the original table.')
        key = max(serials)+1
        rows.insert(insert_at-1, dict(id=key, values=cells))
        lines = ['insert', f'{insert_at-1} {key}', *(':'+v for v in cells)]
        change.update(row_id=key, position=insert_at, new=dict(zip(headers, cells)), creates_callout=False)
    elif action == 'sort':
        if (values is not None or insert_at is not None or delete_serial is not None or plain_2d
                or not serial_order or Counter(serial_order) != Counter(old_order) or serial_order == old_order):
            raise ValueError('Provide a changed permutation of all exact serials; no other edits.')
        positions = {s: i for i, s in enumerate(old_order)}
        indices = [positions[s] for s in serial_order]
        rows[:] = [rows[i] for i in indices]
        lines = ['sort', ' '.join(map(str, indices))]
    elif action == 'delete':
        if (plain_2d is not True or insert_at is not None or values is not None or serial_order is not None
                or delete_serial not in old_order or len(rows) < 2):
            raise ValueError('Deletion requires a confirmed plain 2D table, exact delete_serial and a remaining row.')
        index = old_order.index(delete_serial)
        item = rows.pop(index)
        if item['id'] in linked:
            raise ValueError('Cannot delete a row with a part-number leader.')
        lines = ['rebuild_without', str(item['id'])]
        change.update(row_id=item['id'], position=index+1, old=dict(zip(headers, item['values'])),
                      method='rebuild_plain_table_discards_merge_and_3d_import_metadata')
    else:
        raise ValueError('Expected insert, sort or delete.')
    expected['bom']['rows'] = [r['values'] for r in rows]
    new_serials = _serials(expected)
    if any(serials[k] != new_serials.get(k) for k in linked):
        raise ValueError('An existing part-number link would change.')
    change['new_order'] = [r['values'][serial] for r in rows]
    return sheets._payload(expected['space_name'], lines), change


def _verify(expected, after):
    sheets._check_saved(expected, after, [])
    for key in _EXTRA:
        if after[key] != expected[key]:
            raise ValueError(f'Unexpected {key} after EXB reopen. No output published.')


def _dimension_review(data, space_name, edits):
    result = {'required': True, 'association_verified': False, 'scope': 'same_page_diameter_text_only'}
    try:
        doc = exb._decode(data)
    except ValueError:
        return {**result, 'state': 'reader_unavailable'}
    spaces = [s for s in doc.spaces if s.name.value == space_name]
    if len(spaces) != 1:
        return {**result, 'state': 'page_unresolved'}
    return {**result, 'state': 'candidates_only', 'reader_complete': doc.report.complete,
            'old_diameters': [{'diameter': d, **exb._annotation_hints(doc, spaces[0].block_id, d)}
                              for d in sorted({e['old_diameter'] for e in edits})]}


def _edit_copy(file_path, output_path, space_name, file_revision, preview_id, op, *,
               edits=None, template_path=None, row_args=None):
    if not file_revision:
        raise ValueError('Supply file_revision from caxa_inspect_native_design.')
    source, data, revision = _source(file_path, file_revision)
    output = exb._output_path(output_path)
    batch._validate_name(output.name)
    template = None

    def unchanged():
        batch._read_unchanged(source, revision)
        if output.parent.resolve(strict=True) != output.parent:
            raise ValueError('Output directory changed. No output published.')
        if template is not None and _template(path) != template:
            raise ValueError('Template changed. Preview again. No output published.')

    try:
        before, _ = _request(data)
        sheets._check_page(before, space_name)
        expected = deepcopy(before)
        if op == 'resize_circles_copy':
            payload = _resize(expected, edits)
            change = dict(edits=edits, updates_dimensions=False, updates_constraints=False,
                          dimension_review=_dimension_review(data, space_name, edits))
        elif op == 'edit_rows_copy':
            visible_headers, links = _links(data, before)
            payload, change = _row_edit(expected, links, *row_args)
        elif op == 'replace_frame_copy':
            # A disposable native trial is the only reliable way to see what the CFM will install.
            path = Path(template_path).expanduser()
            template = _template(path)
            after, saved = _request(data, op, space_name, template)
            after, saved, change = _replace_frame(expected, after, saved)
            _verify(expected, after)
            change.update(template_path=str(path), template_revision=exb._revision(template))
        else:
            raise ValueError('Unknown design operation.')
        plan = dict(operation=op, source_path=str(source), file_revision=revision, space_name=space_name,
                    output_path=str(output), change=change, input_scope='saved_file_only_not_unsaved_edits',
                    output_format='CAXA_CURRENT_EXB')
        fingerprint = exb._revision(json.dumps(plan, sort_keys=True, allow_nan=False).encode())
        if preview_id is None:
            unchanged()
            return dict(state='preview', published=False, preview_id=fingerprint, **plan)
        if preview_id != fingerprint:
            raise ValueError('Drawing, template, output or edit changed. Preview again. No output published.')
        if template is None:
            after, saved = _request(data, op, payload)
            _verify(expected, after)
        if saved == data:
            raise ValueError('Native file did not change. No output published.')
        if op == 'edit_rows_copy' and _links(saved, after) != (visible_headers, links):
            raise ValueError('Visible columns, a part-number association or leader changed. No output published.')
        exb._publish(saved, output, unchanged)
        return dict(state='design_verified', published=True, reopened_by_crx=True, **plan,
                    output_revision=exb._revision(saved), request_id=after.get('request_id'),
                    links_verified=op == 'edit_rows_copy',
                    verification_scope='sheet_fields_bom_callouts_direct_circles_frame_lines_not_full_rendering')
    except _ReceiptError as exc:
        return exc.result


def caxa_resize_native_circles(file_path: str, output_path: str, space_name: str, file_revision: str,
                               edits: list[CircleResize], preview_id: str | None = None) -> dict[str, Any]:
    """Resize 1–16 direct EXB circles on a detached single-page copy (CAXA 2027 + CRX 0.9).

    From caxa_inspect_native_design copy the 1-based index, full [x,y,z] center, old_diameter and add
    new_diameter, in stored units. No blocks, protected layers, dimension or constraint updates. Preview,
    then repeat with preview_id to save a verified new file. Does not use unsaved edits or activate a drawing.
    """
    return _edit_copy(file_path, output_path, space_name, file_revision, preview_id,
                      'resize_circles_copy', edits=edits)


def caxa_replace_frame_template(file_path: str, output_path: str, space_name: str, file_revision: str,
                                template_path: str | None = None, preview_id: str | None = None,
                                templates_by_paper: dict[str, str] | None = None) -> dict[str, Any]:
    """Preview a blank, same-size .cfm on a disposable single-page EXB copy (CAXA 2027 + CRX 0.9).

    Use the saved revision from caxa_inspect_native_design and an absolute template path. Checks frame
    definition line bounds. Preserves nonempty matching fields, refusing sign-off or missing fields.
    可改传 templates_by_paper，如 {"A3-landscape":"...cfm","A4-portrait":"...cfm"}。
    按 CRX 读取的单页标准图幅和方向选择，缺少精确匹配会停止。
    Repeat with preview_id to publish a new EXB. Does not verify rendering or replace the title block.
    """
    if (template_path is None) == (templates_by_paper is None):
        raise ValueError('请指定一个图框模板或一份按幅面映射表。')
    if templates_by_paper is not None:
        from . import plot_pdf
        if not file_revision or not templates_by_paper or any(
                not re.fullmatch(r'A[0-4]-(landscape|portrait)', key) for key in templates_by_paper):
            raise ValueError('需要源图版本和标准图幅方向键，例如 A3-landscape。')
        _, data, _ = _source(file_path, file_revision)
        receipt, _ = native.sheet_copy(data, design='inspect_paper_copy')
        if receipt['state'] != 'sheet_read':
            return dict(receipt, published=False, phase='inspect_paper_copy')
        paper = plot_pdf._paper(receipt)
        key = f"{paper['paper']}-{paper['orientation']}"
        if key not in templates_by_paper:
            raise ValueError(f'缺少 {key} 图框模板。')
        template_path = templates_by_paper[key]
    return _edit_copy(file_path, output_path, space_name, file_revision, preview_id,
                      'replace_frame_copy', template_path=template_path)


def caxa_edit_bom_rows(file_path: str, output_path: str, space_name: str, file_revision: str,
                       action: Literal['insert', 'sort', 'delete'], insert_at: int | None = None,
                       values: dict[str, str] | None = None, serial_order: list[str] | None = None,
                       delete_serial: str | None = None, plain_2d: StrictBool = False,
                       preview_id: str | None = None,
                       sort_by: Literal['serial','code','name','material'] | None = None) -> dict[str, Any]:
    """Preview a plain 2D EXB BOM edit; repeat with preview_id for a new copy (CAXA 2027 + CRX 0.9 + ezexb).

    First inspect_native_design with include_links=true. Insert at 1-based insert_at with values by exact
    headers (unique serial including any $, name, quantity; no new leader). Sort by complete serial_order.
    或用 sort_by 自动升序，serial 为序号，code 为编号，name 为名称，material 为材料。
    数字段按数值比较，同值保留原顺序，序号跟随原行，预览核对 new_order。
    For delete, supply exact delete_serial and only set plain_2d=true if confirmed ordinary 2D: rebuild
    discards merge/3D import metadata. Cannot delete linked or last rows. Checks displayed cells, row IDs
    and part-number links; does not renumber, modify unsaved edits or support hidden/merged rows.
    """
    return _edit_copy(file_path, output_path, space_name, file_revision, preview_id, 'edit_rows_copy',
                      row_args=(action, insert_at, values, serial_order, delete_serial, plain_2d, sort_by))
