"""Read-only EXB sheet review. Never convert display matches into native associations."""
from collections import Counter, defaultdict
import json
import math
from typing import Any

from . import batch, design, exb_workflow as exb, sheets


def _load(file_path, space_name, revision=None):
    path, data, actual = design._source(file_path, revision)
    doc = exb._decode(data)
    if not doc.spaces:
        raise ValueError('No readable offline sheet. For a current-format EXB use native_file.')
    pages = [p for p in doc.spaces if space_name is None or p.name.value == space_name]
    if len(pages) != 1:
        raise sheets._SpaceSelectionError('Supply one exact space_name from caxa_list_exb_pages.')
    return path, data, actual, doc, pages[0]


def caxa_list_exb_pages(file_path: str, offset: int = 0, limit: int = 50,
                        file_revision: str | None = None) -> dict[str, Any]:
    """List saved EXB pages offline, with sheet names, IDs and direct entity counts. No page switching.

    For subsequent pages pass file_revision. Use space_name for reviews and space_id for inspect_exb.
    Counts exclude nested blocks, are not proof of completeness, and do not enable multi-page edits.
    """
    if offset and not file_revision:
        raise ValueError('Supply file_revision for subsequent pages.')
    path, data, rev = design._source(file_path, file_revision)
    doc = exb._decode(data)
    counts = defaultdict(Counter)
    for e in doc.entities:
        counts[e.block_id][e.kind] += 1
    names = Counter(p.name.value for p in doc.spaces)
    pages = [dict(space_id=p.id, space_name=p.name.value, scale=p.scale, unique_name=names[p.name.value] == 1,
                  direct_entities=dict(counts[p.block_id])) for p in doc.spaces]
    return dict(state='pages_read' if pages else 'pages_unresolved', file_path=str(path),
                file_revision=rev, pages=sheets._page(pages, offset, limit), **exb._summary(doc))


def _serial_review(sheet):
    tables = sheet['tables']
    labels = sheet['callouts']
    if not tables and not labels:
        return {'state': 'not_applicable'}
    if len(tables) != 1 or tables[0].get('error') or tables[0].get('hidden'):
        return {'state': 'unresolved', 'reason': 'require_one_readable_visible_table'}
    table = tables[0]
    col = sheets._columns(table['headers'], table['rows'])[0].get('serial')
    if col is None:
        return {'state': 'unresolved', 'reason': 'serial_column_missing_or_ambiguous'}
    rows = defaultdict(list)
    issues = []
    for i, row in enumerate(table['rows'], 1):
        serial = sheets._display_serial(row[col]) if row and col < len(row) else ''
        if not serial:
            issues.append(dict(issue='unknown_serial', row=i))
        else:
            rows[serial].append(i)
    shown = defaultdict(list)
    for i, values in enumerate(labels, 1):
        if not values or not all(sheets._display_serial(t).isdigit() for t in values):
            issues.append(dict(issue='unresolved_callout', callout=i))
        else:
            for text in values:
                shown[sheets._display_serial(text)].append(i)
    for key in sorted(rows.keys() | shown.keys()):
        where = dict(serial=key, rows=rows[key][:20], callouts=shown[key][:20])
        for condition, issue in ((len(rows[key])>1, 'duplicate_serial'), (not rows[key], 'no_matching_row'),
                                 (not shown[key], 'no_visible_label'), (len(shown[key])>1, 'multiple_labels')):
            if condition:
                issues.append(dict(issue=issue, **where))
    return {'state': 'display_only', 'row_count': len(table['rows']), 'callout_count': len(labels),
            'issue_count': len(issues), 'issues': issues[:100], 'truncated': len(issues)>100}


def caxa_review_exb(file_path: str, space_name: str | None = None, diameter: float | None = None,
                    offset: int = 0, limit: int = 50, file_revision: str | None = None) -> dict[str, Any]:
    """Review cached EXB serials and diameter annotations on one saved page without CAXA.

    Optional diameter filters note values, including a previous diameter after a change. Equal values
    are candidates only, never proof of a link or error. For native links use inspect_native_design.
    Continue with unchanged file_revision and filters. Does not edit or certify the drawing.
    """
    if offset and not file_revision:
        raise ValueError('Supply file_revision for subsequent pages.')
    if diameter is not None:
        exb._diameter(diameter)
    path, data, rev, doc, page = _load(file_path, space_name, file_revision)
    sheet = sheets._offline_sheet(path, data, doc, page.name.value)
    circles = [c for c in exb._circles(doc) if c.block_id == page.block_id and not c.hidden]
    notes = [n for n in exb._diameter_notes(doc, page.block_id)
             if diameter is None or exb._close(n['diameter'],diameter)]
    selected = sheets._page(notes,offset,limit)
    for n in selected['items']:
        ids = [c.entity_id for c in circles if exb._close(c.radius*2,n['diameter'])]
        n.update(candidate_count=len(ids), circle_ids=ids[:32], truncated=len(ids)>32)
    return dict(state='reviewed', file_path=str(path), file_revision=rev, space_name=page.name.value,
                annotations=selected, serial_review=_serial_review(sheet), association_verified=False,
                scope='display_text_and_nonhidden_direct_circles_only', **exb._summary(doc))


def _snapshot(path, data, space_name, source):
    if source == 'offline':
        doc = exb._decode(data)
        sheet = sheets._offline_sheet(path,data,doc,space_name)
        page = next(p for p in doc.spaces if p.id == sheet['space_id'])
        sheet['circles'] = [c.row(page.id) for c in exb._circles(doc) if c.block_id == page.block_id]
        return sheet
    if source != 'native_file':
        raise ValueError('Use offline or native_file.')
    s, _ = design._request(data)
    sheets._check_page(s, space_name if space_name is not None else s['space_name'])
    return dict(space_name=s['space_name'], paper_scale=s['paper_scale'], frame_shape=design._frame(s['frame_lines']),
                tables=[s['bom']] if s['bom'] else [], callouts=s['displayed_numbers'],
                circles=[dict(c,diameter=c['radius']*2) for c in s['circles']],
                **{k: [{'fields': s[k]}] if s[k] is not None else [] for k in ('title','frame')})


def _fields(blocks):
    if not blocks:
        return {}
    if len(blocks) != 1 or blocks[0].get('hidden'):
        return None
    fields = blocks[0]['fields']
    values = {x['name']: x['value'] for x in fields}
    return values if len(values)==len(fields) and all(values) else None


def _table(tables):
    if not tables:
        return [], {}
    if len(tables)!=1 or tables[0].get('hidden') or tables[0].get('error'):
        return None
    h, rows = tables[0]['headers'], tables[0]['rows']
    col = sheets._columns(h, rows)[0].get('serial')
    if col is None or len(set(h))!=len(h) or not all(h):
        return None
    mapped = {}
    for row in rows:
        if not row or len(row)!=len(h) or not row[col] or not row[col].strip() or row[col] in mapped:
            return None
        mapped[row[col]] = dict(zip(h,row))
    return h, mapped


def _compare(left, right, *, fields_only=False):
    changes, unknown = [], []
    def add(section, key, old, new):
        if old != new:
            changes.append(dict(section=section, key=key, before=old, after=new))
    def compare_map(section, a, b):
        for key in sorted(a.keys() | b.keys()):
            if key not in a or key not in b:
                changes.append(dict(section=section, key=key, before=a.get(key), after=b.get(key),
                                    operation='add' if key in b else 'remove'))
            else:
                add(section,key,a[key],b[key])
    for key in ('space_name','paper_scale','frame_shape'):
        add('sheet',key,left.get(key),right.get(key))
    for key in ('title','frame'):
        a, b = _fields(left[key]), _fields(right[key])
        if a is None or b is None:
            unknown.append(key)
        else:
            compare_map(key,a,b)
    a,b = _table(left['tables']),_table(right['tables'])
    if a is None or b is None:
        unknown.append('bom')
    else:
        add('bom','headers',a[0],b[0])
        if set(a[1])==set(b[1]):
            add('bom','serial_order',list(a[1]),list(b[1]))
        compare_map('bom_row',a[1],b[1])
    if fields_only:
        return changes, unknown
    if left['callouts'] != right['callouts']:
        changes.append(dict(section='callouts',key='display_changed',before_count=len(left['callouts']),
                            after_count=len(right['callouts'])))
    def group(sheet):
        grouped = defaultdict(list)
        for c in sheet['circles']:
            if not all(math.isfinite(v) for v in (*c['center'],c['diameter'])) or c['diameter']<=0:
                raise ValueError('Invalid circle geometry.')
            key = (c['layer'],tuple(c['center']),c.get('hidden'),c.get('locked'))
            grouped[key].append(c['diameter'])
        return grouped
    a,b = group(left),group(right)
    for key in sorted(a.keys() | b.keys(),key=repr):
        old,new=Counter(a[key]),Counter(b[key])
        if old == new:
            continue
        # Never pair concentric circles by iteration order or an inferred nearest neighbour.
        add('circle_group',dict(layer=key[0],center=key[1],hidden=key[2],locked=key[3]),
            sorted((old-new).elements()),sorted((new-old).elements()))
    return changes, unknown


def caxa_compare_exb(before_path: str, after_path: str, source: sheets.SavedSource='offline',
                     space_name: str | None = None, offset: int = 0, limit: int = 50,
                     revision: str | None = None) -> dict[str, Any]:
    """Compare two saved EXBs on the same page. Auto uses native_file for both if either offline read is incomplete.

    Reports title, frame fields, BOM by exact serial, and diameter differences grouped by layer and exact
    center. Ambiguous blocks/tables stay unresolved. Not a full graphical or dimension comparison.
    Supply revision for subsequent pages. No writes or window activation.
    """
    if offset and not revision:
        raise ValueError('Supply the first comparison revision.')
    inputs = [design._source(p) for p in (before_path,after_path)]
    reason = None
    if source == 'auto':
        # A comparison must use the same representation on both sides.
        try:
            a,b = [_snapshot(p,data,space_name,'offline') for p,data,_ in inputs]
        except sheets._SpaceSelectionError:
            raise
        except ValueError:
            reason = 'unsupported_offline'
        else:
            reason = sheets._fallback_reason(a) or sheets._fallback_reason(b)
        source = 'native_file' if reason else 'offline'
        info = sheets._auto_result({}, reason)
    else:
        info = {'source': source}
    stamp = exb._revision(json.dumps([source,space_name,[(str(p),rev) for p,_,rev in inputs]]).encode())
    if revision is not None and stamp!=revision:
        raise ValueError('Comparison inputs changed. Restart the comparison.')
    if source != 'offline' or 'requested_source' not in info:
        try:
            a,b = [_snapshot(p,data,space_name,source) for p,data,_ in inputs]
        except design._ReceiptError as error:
            return {**error.result, **info} if reason else error.result
    if a['space_name']!=b['space_name']:
        raise ValueError('Different drawing pages; cannot infer correspondence.')
    changes, unknown = _compare(a,b)
    for p,_,rev in inputs:
        batch._read_unchanged(p,rev)
    return dict(state='compared', **info, revision=stamp, space_name=a['space_name'],
                before_revision=inputs[0][2], after_revision=inputs[1][2], unresolved=unknown,
                reader_complete=[s.get('reader_complete') for s in (a,b)], full_drawing_verified=False,
                scope='sheet_fields_table_callout_display_and_direct_circle_groups_only',
                counts=dict(Counter(c['section'] for c in changes)), changes=sheets._page(changes,offset,limit))
