"""Read one EXB sheet, preserving the distinction between display caches and live CRX data."""
from bisect import bisect_right
from collections import Counter, OrderedDict, defaultdict
from decimal import Decimal, localcontext
import hashlib
import json
import math
import re
from threading import Lock
from typing import Literal, get_args

from pydantic import StrictBool
from typing_extensions import NotRequired, TypedDict

from . import exb_workflow as exb, native

SavedSource = Literal['offline', 'native_file', 'auto']
SAVED_SOURCES = get_args(SavedSource)
Source = Literal[SavedSource, 'native']


class _SpaceSelectionError(ValueError):
    pass


def _fallback_reason(sheet, *, require_bom=False):
    if not sheet.get('reader_complete'):
        return 'incomplete_reader'
    if not require_bom and not any(b.get('fields') and not b.get('hidden') for b in sheet['title']):
        return 'missing_title'
    if require_bom and not sheet['tables']:
        return 'missing_bom'
    for table in sheet['tables']:
        if (table.get('error') or table.get('unresolved') or not table.get('headers')
                or any(not row or len(row) != len(table['headers']) for row in table['rows'])):
            return 'unresolved_bom'
    return None


def _auto_result(result, reason):
    return dict(result, requested_source='auto', source='native_file' if reason else 'offline',
                fallback_reason=reason)


def _read_info(sheet):
    if sheet.get('requested_source') != 'auto':
        return {}
    return {k: sheet[k] for k in ('requested_source', 'source', 'fallback_reason')}


def _source_label(source):
    return {'offline': '离线显示缓存', 'native_file': '原生已保存图页', 'auto': '智能读取（逐图选择）'}[source]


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


# Successful, single-page offline scans only. Never keep raw drawings or a caller's mutable result.
_scan_cache = OrderedDict()
_cache_lock = Lock()


def _offline(file_path, space_name, scan_stats=None):
    path = exb._exb_path(file_path)
    data = exb._read_bytes(path)
    return _offline_data(path, data, space_name, scan_stats)


def _offline_data(path, data, space_name, scan_stats):
    if scan_stats is None or space_name is not None:
        return _offline_sheet(path, data, exb._decode(data), space_name)
    digest = exb._revision(data)
    with _cache_lock:
        cached = _scan_cache.get(digest)
        if cached is not None:
            _scan_cache.move_to_end(digest)
    if cached is not None:
        scan_stats['reused'] += 1
        return dict(json.loads(cached), document_path=str(path))
    scan_stats['parsed'] += 1
    sheet = _offline_sheet(path, data, exb._decode(data), None)
    payload = json.dumps({k: v for k, v in sheet.items() if k != 'document_path'}, ensure_ascii=False).encode()
    # 256 entries cover two maximum-size projects; cap the serialized payload at 32 MiB total.
    if len(payload) <= 128 * 1024:
        with _cache_lock:
            _scan_cache[digest] = payload
            if len(_scan_cache) > 256:
                _scan_cache.popitem(last=False)
    return sheet


def _offline_sheet(path, data, doc, space_name):
    if not doc.spaces:
        raise ValueError('Offline reader cannot resolve EXB sheets. Use CRX with this drawing instead.')
    spaces = [s for s in doc.spaces if space_name is None or s.name.value == space_name]
    if len(spaces) != 1:
        raise _SpaceSelectionError(f'Choose one exact EXB space_name: {[s.name.value for s in doc.spaces]}')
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


def _snapshot(file_path, space_name, source, scan_stats=None, *, require_bom=False):
    if source == 'offline':
        return _offline(file_path, space_name, scan_stats)
    if source in ('native_file', 'auto'):
        path = exb._exb_path(file_path).resolve(strict=True)
        if path.suffix.lower() != '.exb' or ':' in path.name:
            raise ValueError('Use a regular EXB file.')
        data = exb._read_bytes(path)
        if source == 'auto':
            # Both readers must see exactly the same saved bytes.
            try:
                cached = _offline_data(path, data, space_name, scan_stats)
            except _SpaceSelectionError:
                raise
            except ValueError:
                reason = 'unsupported_offline'
            else:
                reason = _fallback_reason(cached, require_bom=require_bom)
                if not reason:
                    return _auto_result(cached, None)
            return _auto_result(_saved_sheet(path, data, space_name), reason)
        return _saved_sheet(path, data, space_name)
    if source == 'native':
        return _normalize(native.read_sheet(file_path, space_name), source)
    raise ValueError('source must be auto, offline, native or native_file')


def _saved_sheet(path, data, space_name):
    sheet, _ = native.sheet_copy(data)
    if sheet['state'] == 'sheet_read':
        if space_name is not None and sheet['space_name'] != space_name:
            return {'state': 'not_verified', 'reason': 'drawing_space_mismatch'}
        sheet.update(document_path=str(path), file_revision=exb._revision(data))
    return _normalize(sheet, 'native_file')


def _normalize(sheet, source):
    if sheet['state'] != 'sheet_read':
        return sheet
    sheet.pop('paper_size', None)  # 0.6 could return another drawing's size.
    sheet['paper_size_status'] = 'unverified_sdk_session_value'
    table = sheet.pop('bom')
    sheet['tables'] = [] if table is None else [table]
    for key in ('title', 'frame'):
        sheet[key] = [] if sheet[key] is None else [{'fields': sheet[key]}]
    sheet.update(source=source, scope='active_paper_crx' if source == 'native' else 'saved_paper_crx')
    # Opening an unrelated document or polling another request does not change this sheet.
    stable = {k: v for k, v in sheet.items() if k not in ('request_id', 'pid', 'session_id', 'open_document_count')}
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

    Auto tries saved display data first, then native_file for incomplete or missing title data.
    Offline uses stored *TITLE/*FRAME inserts and display caches, not live links. Native requires
    CRX 0.6 and this exact active EXB (no automatic open/fallback). Supply space_name for a specific
    page. native_file uses CRX 0.7 on saved bytes without switching documents. Missing callout text
    is unresolved, not a missing part. Page callouts with offset + revision.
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


def _header_key(text):
    # Formatting spaces and CAXA paragraph breaks in labels are not part of the column role.
    return re.sub(r'\s+|\\P|[\u200b\ufeff]', '', text or '').casefold()


def _columns(headers, rows=None):
    keys = [_header_key(h) for h in headers]
    # 编号 is a drawing code, never the row selector when a separate 序号 exists.
    serial = ('序号', '项号')
    has_serial = any(k in serial for k in keys)
    codes = ('代号', '图号', '图纸编号', '零件图号', '图样代号', '图纸代号', '零件编号', '零件代号')
    # Legacy native tables (e.g. samples07) use 编号 alone for $-prefixed row numbers.
    legacy = False
    if not has_serial and keys.count('编号') == 1:
        i = keys.index('编号')
        pattern = r'\$?[1-9][0-9]*' if any(k in codes for k in keys) else r'\$[1-9][0-9]*'
        legacy = bool(rows and all(r and len(r) > i and re.fullmatch(pattern, r[i] or '') for r in rows))
    aliases = {
        'quantity': ('数量', '用量', '件数', 'qty'), 'serial': ('编号',) if legacy else serial,
        'material': ('材料', '材质', '材料名称'), 'unit': ('单位', '计量单位', 'unit'),
        'code': codes if legacy else (*codes, '编号'),
        'name': ('名称', '零件名称', '图纸名称', '零部件名称', '图样名称'),
        'origin': ('来源', '采购类型', '采购分类', '自制/外购'), 'remark': ('备注',),
    }
    matches = {key: [i for i, h in enumerate(keys) if h in names] for key, names in aliases.items()}
    return ({k: v[0] for k, v in matches.items() if len(v) == 1},
            [k for k, v in matches.items() if len(v) > 1])


def _display_serial(raw):
    return (raw or '').strip().removeprefix('$').strip()


def _statistics(headers, rows):
    columns, ambiguous = _columns(headers, rows)
    qty, serial, material, unit = (columns.get(k) for k in ('quantity', 'serial', 'material', 'unit'))
    units = {(r[unit] or '').strip() for r in rows if r is not None and unit is not None}
    mixed_units = len(units) > 1
    comparable = not mixed_units and 'unit' not in ambiguous
    total = Decimal(0)
    by_material, missing, excluded = Counter(), [], []
    numbers = Counter(_display_serial(row[serial]) for row in rows if row is not None and serial is not None)
    duplicates = {key for key, count in numbers.items() if key and count > 1}
    for n, row in enumerate(rows, 1):
        duplicate = row is not None and serial is not None and _display_serial(row[serial]) in duplicates
        if duplicate:
            excluded.append(n)
        value = (row[qty] or '').strip() if row is not None and qty is not None else ''
        if not re.fullmatch(r'[0-9]{1,15}(?:\.[0-9]{1,8})?', value):
            missing.append(n)
            continue
        if duplicate:
            continue
        quantity = Decimal(value)
        total += quantity
        if material is not None:
            by_material[(row[material] or '').strip()] += quantity
    return {'column_roles': {role: headers[i] for role, i in columns.items()},
            'row_count': len(rows), 'quantity_column': qty, 'unresolved_quantity_rows': missing,
            'units': sorted(units), 'mixed_units': mixed_units, 'ambiguous_columns': ambiguous,
            'quantity_total': str(total) if rows and not missing and not excluded and comparable else None,
            'known_quantity_subtotal': str(total) if len(rows) > len(set(missing) | set(excluded)) and comparable else None,
            'known_quantity_by_material': {} if not comparable else {m: str(q) for m, q in by_material.items()},
            'duplicate_serials': [key for key in numbers if key in duplicates], 'duplicate_serial_rows': excluded}


def caxa_read_bom(file_path: str, space_name: str | None = None, source: Source = 'offline',
                  table_index: int = 0, offset: int = 0, limit: int = 50, revision: str | None = None) -> dict:
    """Read one EXB BOM, preserving blank cells. Statistics cover the whole selected table, not just this page.

    Auto uses native_file for missing or unresolved cached tables and incomplete reads.
    Offline reconstructs cached grid text only; native reads the active paper via CRX 0.6;
    native_file reads saved bytes via CRX 0.7. Do not mix these sources. No hidden/merged part expansion
    or purchasing authority. statistics.column_roles gives the raw serial/code/name headers. With 序号,
    编号 is the drawing code. Follow next_offset with the same revision. Unresolved quantities stay null.
    """
    sheet = _snapshot(file_path, space_name, source, require_bom=True)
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


def _writable_field(name):
    return (bool(name and name.strip()) and not any(ord(c) < 32 for c in name)
            and not re.search(r'(?<![a-z])sign', name, re.I)
            and not re.search(r'签|批|审|校对|校核|标准化|盖章|signature|approv|check|review',
                              ''.join(name.split()), re.I))


def _changes(sheet, title, frame, clear_title=None, clear_frame=None):
    selected = []
    for section, patch, clear in [('title', title or {}, clear_title or []), ('frame', frame or {}, clear_frame or [])]:
        if not isinstance(clear, list) or not all(isinstance(n, str) for n in clear) or len(set(clear)) != len(clear):
            raise ValueError(f'Use a list of unique {section} field names to clear.')
        if set(clear).intersection(patch):
            raise ValueError(f'Cannot fill and clear the same {section} field.')
        for name in sorted(set(patch).union(clear)):
            clearing = name in clear
            value = '' if clearing else patch[name]
            if (not _writable_field(name) or not isinstance(value, str) or (not clearing and not value.strip())
                    or any(ord(c) < 32 for c in value)):
                raise ValueError(f'Empty, multiline or sign-off field not allowed: {name!r}')
            matches = [f for f in sheet[section] or [] if f['name'] == name]
            if len(matches) != 1 or not isinstance(matches[0]['value'], str):
                raise ValueError(f'Unknown or ambiguous {section} field: {name!r}. Use the exact template name.')
            old = matches[0]['value']
            if clearing and any(ord(c) < 32 for c in old):
                raise ValueError(f'Cannot clear a multiline field: {name!r}.')
            if old != value:
                change = {'section': section, 'name': name, 'old': old, 'new': value}
                if clearing:
                    change['clear'] = True
                selected.append(change)
    if len(selected) > 16:
        raise ValueError('At most 16 field changes per output.')
    return selected


def _check_saved(before, after, changes):
    edits = [c for c in changes if c['section'] == 'bom']
    if edits:
        # Compare the entire reopened table against the original plus only the approved edits.
        table = before['bom']
        rows = [row.copy() for row in table['rows']]
        for c in edits:
            rows[c['row'] - 1][table['headers'].index(c['column'])] = c['new']
        before = {**before, 'bom': {**table, 'rows': rows}}
    for key in ('space_name', 'paper_count', 'paper_scale', 'bom', 'callouts', 'callouts_truncated', 'scanned_entities'):
        if key not in before or key not in after or after[key] != before[key]:
            raise ValueError(f'Unexpected {key} after EXB reopen. No output published.')
    for section in ('title', 'frame'):
        values = {c['name']: c['new'] for c in changes if c['section'] == section}
        fields = before[section]
        expected = None if fields is None else [{**f, 'value': values.get(f['name'], f['value'])} for f in fields]
        if after[section] != expected:
            raise ValueError(f'Unexpected {section} after EXB reopen. No output published.')


def _check_page(before, space_name):
    if not space_name.strip() or any(ord(c) < 32 for c in space_name):
        raise ValueError('An exact single-line space_name is required.')
    if before.get('paper_count') != 1:
        raise ValueError('Filling requires a single-page EXB. No output published.')
    if before['space_name'] != space_name or before['callouts_truncated']:
        raise ValueError('Wrong paper or incomplete part scan. No output published.')


def _payload(space_name, lines):
    payload = '\n'.join([space_name, *lines])
    if len(payload.encode('utf-8')) > 4000:
        raise ValueError('Too many field bytes for one CRX request (4000 UTF-8 bytes maximum).')
    return payload


def _field_request(before, space_name, title_fields, frame_fields, clear_title=None, clear_frame=None):
    _check_page(before, space_name)
    changes = _changes(before, title_fields, frame_fields, clear_title, clear_frame)
    lines = []
    for c in changes:
        prefix = c['section'][0].upper()
        code, text = ('C' + prefix, c['old']) if c.get('clear') else (prefix, c['new'])
        lines.append('\t'.join((code, c['name'], text)))
    return changes, _payload(space_name, lines)


class BomEdit(TypedDict):
    __pydantic_config__ = {'extra': 'forbid', 'strict': True}
    row: int
    serial: str
    column: str
    old: str
    new: NotRequired[str]
    clear: NotRequired[StrictBool]


_WEIGHT_PAIRS = (('单件', '总计'), ('单重', '总重'), ('单件重量', '总重量'), ('单件质量', '总质量'),
                 ('单重(kg)', '总重(kg)'), ('单重（kg）', '总重（kg）'))
_DECIMAL = re.compile(r'[0-9]{1,15}(?:\.[0-9]{1,8})?')


def _weight_columns(headers):
    names = [(h or '').strip().casefold() for h in headers]
    unit = [i for i, h in enumerate(names) if h in {a for a, _ in _WEIGHT_PAIRS}]
    total = [i for i, h in enumerate(names) if h in {b for _, b in _WEIGHT_PAIRS}]
    if len(unit) == len(total) == 1 and (names[unit[0]], names[total[0]]) in _WEIGHT_PAIRS:
        return unit[0], total[0]
    return None


def _weight(quantity, unit):
    if not all(isinstance(v, str) and _DECIMAL.fullmatch(v) and Decimal(v) > 0 for v in (quantity, unit)):
        raise ValueError('Weight calculation requires positive decimal quantity and unit weight.')
    with localcontext() as context:
        context.prec = 48
        value = format(Decimal(quantity) * Decimal(unit), 'f')
    value = value.rstrip('0').rstrip('.') if '.' in value else value
    if not _DECIMAL.fullmatch(value):
        raise ValueError('Weight would require rounding or exceed the supported precision.')
    return value


def _bom_request(before, space_name, edits, *, recalculate_weights=False, allow_code_change=False):
    _check_page(before, space_name)
    table = before.get('bom')
    if not table or not table.get('rows'):
        raise ValueError('No native BOM rows on this paper.')
    if not isinstance(edits, list) or not 1 <= len(edits) <= 16:
        raise ValueError('Provide 1–16 existing BOM cells per copy.')
    headers, rows = table['headers'], table['rows']
    columns, _ = _columns(headers, rows)
    key = columns.get('serial')
    if key is None or any(not isinstance(r, list) or len(r) != len(headers) for r in rows):
        raise ValueError('A complete native table and one unambiguous serial column are required.')
    allowed = {headers[i]: (role, i) for role, i in columns.items()
               if role in ('quantity', 'name', 'material', 'remark')}
    if allow_code_change is True and 'code' in columns:
        allowed[headers[columns['code']]] = ('code', columns['code'])
    weights = _weight_columns(headers) if recalculate_weights and 'quantity' in columns else None
    if weights:
        allowed[headers[weights[0]]] = ('unit_weight', weights[0])
    weight_inputs = {}
    # The native table often prefixes serials with $. Require the exact raw value, but
    # do not treat two visually identical numbers as distinct targets.
    serials = Counter(_display_serial(r[key]) for r in rows)
    changes, lines, seen = [], [], set()
    for edit in edits:
        clearing = isinstance(edit, dict) and edit.get('clear') is True
        if not isinstance(edit, dict) or set(edit) != {'row', 'serial', 'column', 'old', 'clear' if clearing else 'new'}:
            raise ValueError('Each edit needs row, serial, column, old and either new or clear=true.')
        n, serial, header, old = (edit[k] for k in ('row', 'serial', 'column', 'old'))
        new = '' if clearing else edit['new']
        if type(n) is not int or not 1 <= n <= len(rows):
            raise ValueError('Row must be a 1-based native BOM row number.')
        if any(not isinstance(v, str) or any(ord(ch) < 32 for ch in v)
               for v in (headers[key], serial, header, old, new)) or (not clearing and not new.strip()):
            raise ValueError('Use exact single-line strings and a nonempty new value.')
        row = rows[n - 1]
        visible = _display_serial(serial)
        if not visible or serial != row[key] or serials[visible] != 1:
            raise ValueError(f'Wrong or ambiguous native serial at row {n}.')
        if header not in allowed:
            matches = [h for h in allowed if _header_key(h) == _header_key(header)]
            if len(matches) == 1 and not any(ord(c) < 32 for c in matches[0]):
                header = matches[0]
        if header not in allowed:
            raise ValueError(f'Protected, unknown or ambiguous BOM column: {header!r}.')
        role, col = allowed[header]
        if clearing and (role not in ('name', 'material', 'remark', 'code') or recalculate_weights):
            raise ValueError('Clear only a supported text cell through caxa_update_bom.')
        if (n, col) in seen:
            raise ValueError(f'Duplicate BOM cell at row {n}, {header!r}.')
        seen.add((n, col))
        if row[col] != old:
            raise ValueError(f'Old value mismatch at row {n}, {header!r}. Read native_file again.')
        if old == new:
            continue
        if any(v.lstrip().startswith(('=', '$', '@', '+')) or '%<' in v for v in (old, new)):
            raise ValueError('Formulas and linked BOM cells are not supported.')
        if role in ('quantity', 'unit_weight'):
            if (not _DECIMAL.fullmatch(new) or Decimal(new) <= 0
                    or (old or role == 'quantity') and not _DECIMAL.fullmatch(old)):
                raise ValueError('Quantity or unit weight requires a positive decimal string and numeric old value.')
            if any(re.search(r'总计|合计|总重|总质|总价|金额|total', h or '', re.I) and (v is None or v.strip())
                   and not (weights and i == weights[1]) for i, (h, v) in enumerate(zip(headers, row))):
                raise ValueError('Row has a dependent total. Quantity change would require recalculation.')
            if weights:
                weight_inputs.setdefault(n, row.copy())[col] = new
        changes.append({'section': 'bom', **edit, 'column': header, 'new': new})
        if role == 'code':
            changes[-1]['drawing_code'] = True
        address = (str(n), headers[key], serial, header, old)
        lines.append('\t'.join(('C', *address) if clearing else (*address, new)))
    for n, values in weight_inputs.items():
        unit, total = weights
        old = values[total]
        if values[unit] == old == '':
            continue  # No weight on this row. Never turn a missing weight into zero.
        if old is None or (old and not _DECIMAL.fullmatch(old)):
            raise ValueError('Refuse a linked or nonnumeric total weight.')
        new = _weight(values[columns['quantity']], values[unit])
        if old and Decimal(old) == Decimal(new):
            continue
        changes.append(dict(section='bom', row=n, serial=values[key], column=headers[total], old=old,
                            new=new, derived='quantity_times_unit_weight'))
        lines.append('\t'.join((str(n), headers[key], values[key], headers[total], old, new)))
    if len(changes) > 16:
        raise ValueError('At most 16 cells including calculated weights per CRX request.')
    return changes, _payload(space_name, lines)


def _bom_steps(raw, edits, *, recalculate_weights=False):
    """Split at CRX cell/byte limits without separating cells from one native row."""
    grouped = defaultdict(list)
    for edit in edits:
        grouped[edit['row']].append(edit)
    pending = []
    for group in grouped.values():
        try:
            step = _bom_request(raw, raw['space_name'], pending + group, recalculate_weights=recalculate_weights)
        except ValueError:
            if not pending:
                raise
            yield previous
            pending = []
            step = _bom_request(raw, raw['space_name'], group, recalculate_weights=recalculate_weights)
        pending.extend(group)
        previous = step
    if pending:
        yield previous


def _fill_verified(data, before, changes, payload):
    bom = bool(changes) and changes[0]['section'] == 'bom'
    after, saved = native.sheet_copy(data, payload, bom=True) if bom else native.sheet_copy(data, payload)
    if after['state'] != 'sheet_read':
        return after, None
    if not saved or saved == data:
        raise ValueError('No changed EXB was saved. No output published.')
    _check_saved(before, after, changes)
    return after, saved


def _inspect_for_edit(data, edits, clear_title, clear_frame):
    if clear_title or clear_frame or any(isinstance(e, dict) and e.get('clear') for e in edits or []):
        return native.sheet_copy(data, bom=edits is not None, require_clear=True)[0]
    return (native.sheet_copy(data, bom=True) if edits is not None else native.sheet_copy(data))[0]


def _code_identity(data, sheet, changes, *, check_table=False):
    header = next((c['column'] for c in changes if c.get('drawing_code')), None)
    if header is None and check_table and sheet['bom'] and sheet['bom']['rows']:
        # Renumbering an assembly itself must also preserve its unchanged BOM links.
        table = sheet['bom']
        columns, _ = _columns(table['headers'], table['rows'])
        header = table['headers'][columns['code']]
    if header is None:
        return None, None
    from . import design
    try:
        return design.bom_identity(data, sheet, header), None
    except design._ReceiptError as exc:
        return None, exc.result


def _write_verified(data, before, changes, job):
    # Keep intermediate saves private. Check the final file's links against the original, not the last save.
    steps, identity = job
    for chunk, payload in steps:
        if chunk:
            before, data = _fill_verified(data, before, chunk, payload)
            if data is None:
                return before, None
    if identity is not None:
        actual, error = _code_identity(data, before, changes, check_table=True)
        if error:
            return error, None
        if actual != identity:
            raise ValueError('BOM row IDs, displayed columns or part-number links changed. No output published.')
        before['links_verified'] = True
    return before, data


def caxa_update_titleblock(file_path: str, output_path: str, space_name: str,
                           title_fields: dict[str, str] | None = None, frame_fields: dict[str, str] | None = None,
                           preview_id: str | None = None, clear_title_fields: list[str] | None = None,
                           clear_frame_fields: list[str] | None = None) -> dict:
    """Preview exact EXB title/frame field changes. Repeat unchanged arguments with preview_id to create a new EXB.

    Requires CAXA 2027 and CRX 0.7. Uses a copy of the last saved single-page file, not unsaved UI edits.
    Read names with caxa_inspect_drawing_info(source='native_file'). No automatic field aliases, sign-off,
    field deletion or template replacement. CRX 1.2: clear_title_fields/clear_frame_fields list exact names
    to empty, never send blank strings. Omitted fields stay unchanged. A scale label does not rescale. The file
    uses the CAXA current EXB format. Checks reopened attributes, BOM and callouts, not full geometry/rendering.
    """
    return _update_copy(file_path, output_path, space_name, preview_id, title_fields, frame_fields,
                        clear_title=clear_title_fields, clear_frame=clear_frame_fields)


def caxa_update_bom(file_path: str, output_path: str, space_name: str, file_revision: str,
                    edits: list[BomEdit], preview_id: str | None = None, allow_code_change: StrictBool = False) -> dict:
    """Preview up to 16 existing BOM cells in a saved single-page EXB, then repeat with preview_id to publish a new EXB.

    Requires CAXA 2027 and CRX 0.8. First call caxa_read_bom(source='native_file'). Use its file_revision,
    space_name, exact serial (including $), column and exact old text. Each edit: {"row":1,"serial":"$1",
    "column":"材料","old":"HT200","new":"HT250"}. Row = offset + 1-based position. Only name, material,
    remark and positive quantity without populated totals by default. Use clear=true INSTEAD of new for text
    cells (CRX 1.2). For a drawing code (including 编号 beside 序号) also set allow_code_change=true
    (CRX 0.9+, verified leaders and displayed table). Only this BOM changes, not part files.
    No formulas, serial edits or numeric clearing. Use statistics.column_roles from caxa_read_bom.
    Reopens and checks the whole native table and sheet metadata, not all geometry, links or rendering.
    """
    if not file_revision or not edits:
        raise ValueError('Supply file_revision from native_file and at least one BOM edit.')
    return _update_copy(file_path, output_path, space_name, preview_id, edits=edits, file_revision=file_revision,
                        allow_code_change=allow_code_change)


def _update_copy(file_path, output_path, space_name, preview_id, title_fields=None, frame_fields=None,
                 *, edits=None, file_revision=None, clear_title=None, clear_frame=None, allow_code_change=False):
    source = exb._exb_path(file_path).resolve(strict=True)
    output = exb._output_path(output_path)
    if ':' in source.name or ':' in output.name:
        raise ValueError('Use regular EXB file names only.')
    if source.suffix.lower() != '.exb' or not space_name.strip() or any(ord(c) < 32 for c in space_name):
        raise ValueError('An existing EXB and an exact single-line space_name are required.')
    data = exb._read_bytes(source)
    revision = exb._revision(data)
    if edits is not None and file_revision != revision:
        raise ValueError('EXB file_revision changed. Read native_file again before previewing.')
    before = _inspect_for_edit(data, edits, clear_title, clear_frame)
    if before['state'] != 'sheet_read':
        return {**before, 'published': False}
    if edits is not None:
        changes, payload = _bom_request(before, space_name, edits, allow_code_change=allow_code_change)
    else:
        changes, payload = _field_request(before, space_name, title_fields, frame_fields, clear_title, clear_frame)
    plan = {'source_path': str(source), 'source_revision': revision, 'space_name': space_name,
            'output_path': str(output), 'changes': changes, 'input_scope': 'saved_file_only_not_unsaved_edits',
            'output_format': 'CAXA_CURRENT_EXB'}
    if not changes:
        return {'state': 'no_changes', 'published': False, **plan}
    identity, error = _code_identity(data, before, changes)
    if error:
        return error
    if identity is not None:
        plan['code_scope'] = 'this_bom_only_no_part_file_sync'
    requested = ([plan, edits, allow_code_change] if edits is not None
                 else [plan, title_fields, frame_fields, clear_title, clear_frame])
    fingerprint = exb._revision(json.dumps(requested, sort_keys=True).encode())
    if preview_id is None:
        return {'state': 'preview', 'published': False, 'preview_id': fingerprint, **plan}
    if preview_id != fingerprint:
        raise ValueError('EXB, output path or requested fields changed. Preview again. No output published.')
    after, saved = _write_verified(data, before, changes, ([(changes, payload)], identity))
    if saved is None:
        return {**after, 'published': False}
    if identity is not None:
        plan['links_verified'] = True

    def unchanged():
        if exb._read_bytes(source) != data or output.parent.resolve(strict=True) != output.parent:
            raise ValueError('Original or output directory changed. No output published.')

    exb._publish(saved, output, unchanged)
    return {**plan, 'state': 'bom_verified' if edits is not None else 'fields_verified',
            'published': True, 'reopened_by_crx': True,
            'output_revision': exb._revision(saved), 'request_id': after.get('request_id'),
            'verification_scope': 'sheet_fields_scale_bom_and_callouts_not_paper_size_geometry_or_rendering'}
