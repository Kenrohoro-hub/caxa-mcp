"""Read one EXB sheet, preserving the distinction between display caches and live CRX data."""
from bisect import bisect_right
from collections import Counter
from decimal import Decimal
import hashlib
import json
import math
import re
from typing import Literal

from . import exb_workflow as exb, native

Source = Literal['offline', 'native']


def _primitives(item):
    for record in item.presentation_records:
        if record.geometry is not None:
            yield record.geometry.geometry


def _grid(item):
    # Split tables can move sideways mid-table. Use each row's own borders, not a global X.
    edges = set()
    texts = []
    for g in _primitives(item):
        if getattr(g, 'kind', None) == 'Line' and math.isclose(g.start[0], g.end[0], abs_tol=1e-7):
            edges.add(round(g.start[0], 6))
        elif getattr(g, 'kind', None) == 'Text':
            texts.append(g)
    return sorted(edges), texts


def _cells(edges, texts):
    if len(edges) < 2 or len(edges) > 129 or not all(map(math.isfinite, edges)):
        return None
    cells = [''] * (len(edges) - 1)
    for t in texts:
        x = t.insertion[0]
        column = bisect_right(edges, x) - 1
        if (not math.isfinite(x) or not math.isclose(t.rotation, 0, abs_tol=1e-7)
                or not 0 <= column < len(cells) or cells[column] or x == edges[column]):
            return None
        cells[column] = t.contents
    return cells


def _cached_table(g):
    headers, rows, unresolved = [], [], []
    for item in g.items:
        edges, texts = _grid(item)
        if item.item_kind == 'Header':
            labels = {t.contents.strip() for t in texts}
            # The standard merged weight heading spans two leaf columns.
            if {'重量', '单件', '总计'} <= labels and len(texts) == len(edges):
                texts = [t for t in texts if t.contents.strip() != '重量']
            cells = _cells(edges, texts)
            if not cells or not all(cells) or (headers and headers != cells):
                return {'headers': [], 'rows': [], 'error': 'ambiguous_cached_header'}
            headers = cells
        else:
            cells = _cells(edges, texts)
            if (not headers or cells is None or len(cells) != len(headers)
                    or any(r.unsupported_reason for r in item.presentation_records)):
                unresolved.append({'row': len(rows) + 1, 'texts': [t.contents for t in texts]})
                cells = None
            rows.append(cells)
    return {'headers': headers, 'rows': rows, 'unresolved': unresolved}


def _offline(file_path, space_name):
    path = exb._exb_path(file_path)
    data = exb._read_bytes(path)
    doc = exb._decode(data)
    if not doc.spaces:
        raise ValueError('Offline reader cannot resolve EXB sheets. Use CRX with this drawing instead.')
    spaces = [s for s in doc.spaces if space_name is None or s.name.value == space_name]
    if len(spaces) != 1:
        raise ValueError(f'Choose one exact EXB space_name: {[s.name.value for s in doc.spaces]}')
    space = spaces[0]
    blocks = {b.definition.id: b.definition.name.value for b in doc.blocks}
    fields = {'title': [], 'frame': []}
    tables, numbers = [], []
    for e in doc.entities:
        if e.block_id != space.block_id:
            continue
        g = e.geometry
        if e.kind == 'Insert':
            name = blocks.get(g.block_id) or ''
            match = re.fullmatch(r'\*(TITLE|FRAME)\d*', name, re.IGNORECASE)
            if not match:
                continue
            fields[match[1].lower()].append({
                'entity_id': e.id, 'block': name, 'hidden': bool(e.attributes.hide_flag_raw or g.hide_flag_raw),
                'fields': [{'index': i, 'name': a.tag.value, 'value': a.value.value}
                           for i, a in enumerate(g.attached_attributes)]})
        elif e.kind == 'BomTable':
            tables.append({'entity_id': e.id, 'hidden': bool(e.attributes.hide_flag_raw), **_cached_table(g)})
        elif e.kind == 'PartNumber':
            numbers.append([t.contents for item in g.items for t in _primitives(item.geometry)
                            if getattr(t, 'kind', None) == 'Text'])
    return {'state': 'sheet_read', 'source': 'offline', 'document_path': str(path),
            'revision': exb._revision(data), 'space_name': space.name.value, 'space_id': space.id,
            'paper_scale': space.scale, 'reader_complete': doc.report.complete,
            'diagnostics': dict(Counter(d.code for d in doc.report.diagnostics)),
            'scope': 'stored_display_only', 'callouts': numbers, 'callouts_truncated': False,
            'tables': tables, **fields}


def _snapshot(file_path, space_name, source):
    if source == 'offline':
        return _offline(file_path, space_name)
    if source != 'native':
        raise ValueError('source must be offline or native')
    sheet = native.read_sheet(file_path, space_name)
    if sheet['state'] != 'sheet_read':
        return sheet
    table = sheet.pop('bom')
    sheet['tables'] = [] if table is None else [table]
    for key in ('title', 'frame'):
        sheet[key] = [] if sheet[key] is None else [{'fields': sheet[key]}]
    sheet.update(source='native', scope='active_paper_crx')
    # Request IDs change between pages. Bind continuation to actual sheet contents instead.
    stable = {k: v for k, v in sheet.items() if k not in ('request_id', 'pid')}
    sheet['revision'] = hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()
    return sheet


def _page(items, offset, limit):
    if offset < 0 or not 1 <= limit <= 200:
        raise ValueError('offset must be non-negative and limit must be 1–200.')
    return {'count': len(items), 'offset': offset, 'items': items[offset:offset+limit],
            'next_offset': offset + limit if offset + limit < len(items) else None}


def _guard_revision(sheet, revision, offset):
    if (offset and not revision) or (revision is not None and sheet['revision'] != revision):
        raise ValueError('Use the unchanged revision from the first page; restart if the sheet changed.')


def caxa_inspect_drawing_info(file_path: str, space_name: str | None = None, source: Source = 'offline',
                              offset: int = 0, limit: int = 50, revision: str | None = None) -> dict:
    """Read EXB title and frame separately, sheet scale, BOM inventory and part callouts. Never edits.

    Offline uses stored *TITLE/*FRAME inserts and display caches, not live links. Native requires
    CRX 0.6 and this exact active EXB (no automatic open/fallback). Supply space_name for a specific
    page. Missing callout text is unresolved, not a missing part. Page callouts with offset + revision.
    """
    sheet = _snapshot(file_path, space_name, source)
    if sheet['state'] != 'sheet_read':
        return sheet
    _guard_revision(sheet, revision, offset)
    numbers = sheet.pop('callouts')
    sheet['callouts'] = {**_page(numbers, offset, limit),
                         'unresolved_groups': sum(not g or not all(g) for g in numbers)}
    sheet['tables'] = [{**{k: v for k, v in table.items() if k not in ('rows', 'unresolved')},
                        'table_index': i, 'row_count': len(table['rows']) if not table.get('error') else None,
                        'unresolved_rows': len(table.get('unresolved', []))}
                       for i, table in enumerate(sheet['tables'])]
    return sheet


def _statistics(headers, rows):
    def column(*names):
        indices = [i for i, h in enumerate(headers) if h and h.strip() in names]
        return indices[0] if len(indices) == 1 else None

    qty = column('数量', '用量', '件数', 'Qty', 'QTY')
    serial = column('序号', '编号')
    material = column('材料', '材质', '材料名称')
    total = Decimal(0)
    by_material, missing, numbers = Counter(), [], Counter()
    for n, row in enumerate(rows, 1):
        if row is not None and serial is not None and row[serial]:
            numbers[row[serial].strip()] += 1
        value = (row[qty] or '').strip() if row is not None and qty is not None else ''
        if not re.fullmatch(r'[0-9]{1,15}(?:\.[0-9]{1,8})?', value):
            missing.append(n)
            continue
        quantity = Decimal(value)
        total += quantity
        if material is not None:
            by_material[(row[material] or '').strip()] += quantity
    return {'row_count': len(rows), 'quantity_column': qty, 'unresolved_quantity_rows': missing,
            'quantity_total': str(total) if rows and not missing else None,
            'known_quantity_subtotal': str(total) if len(rows) > len(missing) else None,
            'known_quantity_by_material': {m: str(q) for m, q in by_material.items()},
            'duplicate_serials': [s for s, count in numbers.items() if s and count > 1]}


def caxa_read_bom(file_path: str, space_name: str | None = None, source: Source = 'offline',
                  table_index: int = 0, offset: int = 0, limit: int = 50, revision: str | None = None) -> dict:
    """Read one EXB BOM, preserving blank cells. Statistics cover the whole selected table, not just this page.

    Offline reconstructs cached grid text only; native reads the active paper via CRX 0.6. Do not mix
    these sources. No hidden/merged part expansion or purchasing authority. Follow next_offset with
    the same revision. Null rows are ambiguous. Quantities stay null when any value is unresolved.
    """
    sheet = _snapshot(file_path, space_name, source)
    if sheet['state'] != 'sheet_read':
        return sheet
    _guard_revision(sheet, revision, offset)
    tables = sheet.pop('tables')
    result = {k: v for k, v in sheet.items() if k not in ('title', 'frame', 'callouts')}
    if not tables:
        return {**result, 'state': 'bom_not_found'}
    if not 0 <= table_index < len(tables):
        raise ValueError(f'Choose table_index in 0..{len(tables)-1}.')
    table = tables[table_index]
    if table.get('error'):
        return {**result, 'state': 'bom_unresolved', 'reason': table['error']}
    rows = table['rows']
    return {**result, 'state': 'bom_read', 'table_index': table_index, 'headers': table['headers'],
            'rows': _page(rows, offset, limit), 'statistics': _statistics(table['headers'], rows),
            'unresolved': [u for u in table.get('unresolved', []) if offset < u['row'] <= offset+limit],
            **{k: table[k] for k in ('hidden', 'entity_id') if k in table}}
