"""Preview and verify a bounded set of native 2D objects in a new detached EXB."""
from collections import Counter
import json
import math
from pathlib import Path
from typing import Any

from . import batch, design, exb_workflow as exb, sheets


def _number(x):
    if type(x) not in (float, int) or not -1e6 <= x <= 1e6:
        raise ValueError('Use finite drawing numbers within ±1,000,000.')
    return float(x)


def _point(p):
    if not isinstance(p, list) or len(p) != 2:
        raise ValueError('Use two coordinates [x, y] per point.')
    return [_number(p[0]), _number(p[1]), 0.0]


def _section(item):
    if item.keys() != {'type', 'lower_left', 'upper_right', 'pitch', 'angle'}:
        raise ValueError('Specify the two rectangular section corners, pitch and angle.')
    x, y, _ = _point(item['lower_left'])
    right, top, _ = _point(item['upper_right'])
    w, h = right-x, top-y
    step = _number(item['pitch'])*math.sqrt(2)
    angle = _number(item['angle'])
    if min(w, h, step) < 1e-6 or angle not in (-45, 45):
        raise ValueError('Use a positive rectangle, positive pitch and +45 or -45 degree section lines.')
    count = math.ceil((w+h)/step)
    if count > 64:
        raise ValueError('Too many section lines. Increase the pitch.')
    for i in range(count):
        # Clip y = x + k to the box, with a symmetric margin at both extreme corners.
        k = (h-w)/2 + (i-(count-1)/2)*step
        a, b = max(0., -k), min(w, h-k)
        p, q = [x+a, y+a+k], [x+b, y+b+k]
        if angle < 0:
            p[1], q[1] = y+top-p[1], y+top-q[1]
        yield dict(type='thin_line', start=p, end=q)


def _expand(item):
    kind=item.get('type')
    if kind=='section_lines':
        return _section(item)
    if kind=='rectangle' and item.keys()=={'type','p1','p2'}:
        x,y,_=_point(item['p1']); u,v,_=_point(item['p2'])
        return _expand(dict(type='polyline',points=[[x,y],[u,y],[u,v],[x,v]],closed=True))
    if kind=='polyline' and not item.keys()-{'type','points','closed'}:
        pts=item.get('points'); closed=item.get('closed',False)
        if type(closed)!=bool or not isinstance(pts,list) or not (3 if closed else 2)<=len(pts)<=65:
            raise ValueError('折线请指定顶点列表及布尔值 closed。')
        return [dict(type='line',start=a,end=b) for a,b in zip(pts,pts[1:]+(pts[:1] if closed else []))]
    if kind=='hole_array' and item.keys()=={'type','center','pitch_radius','radius','count','angle'}:
        x,y,_=_point(item['center']); r=_number(item['radius']); pitch=_number(item['pitch_radius'])
        n=item['count']; angle=math.radians(_number(item['angle']))
        if type(n)!=int or not 2<=n<=64 or not 0<r<pitch*math.sin(math.pi/n):
            raise ValueError('孔阵列数量或孔间距不正确。')
        return [dict(type='circle',center=[x+pitch*math.cos(a),y+pitch*math.sin(a)],radius=r)
                for a in (angle+math.tau*i/n for i in range(n))]
    if kind=='slot' and item.keys()=={'type','center','length','width'}:
        x,y,_=_point(item['center']); length=_number(item['length']); r=_number(item['width'])/2
        if not length>2*r>0:
            raise ValueError('水平长圆孔总长须大于宽度。')
        a,b=x-length/2+r,x+length/2-r
        return [dict(type='line',start=[a,y+s*r],end=[b,y+s*r]) for s in (-1,1)]+[
            dict(type='arc',center=[u,y],radius=r,start_angle=l,end_angle=h) for u,l,h in
            ((a,90,270),(b,0,90),(b,270,360))]
    return [item]


def _encode(entities, blank):
    if not 1 <= len(entities) <= 64:
        raise ValueError('Supply 1–64 drawing entities.')
    lines, expected, expanded = [], [], []
    for item in entities:
        if not isinstance(item, dict):
            raise ValueError('Each drawing item must be an object.')
        expanded.extend(_expand(item))
        if len(expanded) > 64:
            raise ValueError('At most 64 entities after expanding section lines.')
    for item in expanded:
        kind = item.get('type')
        suffix = ''
        if kind in ('line', 'thin_line', 'centerline') and item.keys() == {'type', 'start', 'end'}:
            p, q = _point(item['start']), _point(item['end'])
            if math.dist(p, q) < 1e-6:
                raise ValueError('Line endpoints must differ.')
            code = {'line':'L', 'thin_line':'S', 'centerline':'X'}[kind]
            data, row = [*p[:2], *q[:2]], [code, p, q]
        elif kind == 'aligned_dimension' and item.keys() == {'type', 'start', 'end', 'offset'}:
            p, q = _point(item['start']), _point(item['end'])
            offset, length = _number(item['offset']), math.dist(p, q)
            if length < 1e-6 or abs(offset) < 1e-6:
                raise ValueError('Use distinct extension points and a nonzero signed offset.')
            mid = _point([(p[0]+q[0])/2 - offset*(q[1]-p[1])/length,
                          (p[1]+q[1])/2 + offset*(q[0]-p[0])/length])
            data, row = [*p[:2], *q[:2], *mid[:2]], ['D', p, q, mid]
        elif kind == 'diameter_dimension' and item.keys() == {'type', 'center', 'radius', 'angle'}:
            x, y, _ = _point(item['center'])
            radius, angle = _number(item['radius']), _number(item['angle'])
            if radius < 1e-6 or not 0 <= angle < 360:
                raise ValueError('Use a positive radius and diameter angle in [0, 360).')
            dx, dy = radius*math.cos(math.radians(angle)), radius*math.sin(math.radians(angle))
            p, q = _point([x+dx,y+dy]), _point([x-dx,y-dy])
            data, row = [*p[:2], *q[:2], 0], ['O', p, q, 0.]
        elif ((kind == 'circle' and item.keys() == {'type', 'center', 'radius'}) or
              (kind == 'arc' and item.keys() == {'type', 'center', 'radius', 'start_angle', 'end_angle'})):
            p, radius = _point(item['center']), _number(item['radius'])
            if radius < 1e-6:
                raise ValueError('Radius must be at least 0.000001.')
            data, row = [*p[:2], radius], ['C', p, radius]
            if kind == 'arc':
                a, b = _number(item['start_angle']), _number(item['end_angle'])
                if not (0 <= a < b <= 360 and 1e-6 <= b - a < 360):
                    raise ValueError('Use increasing arc angles in degrees between 0 and 360; use circle for a full turn.')
                angles = [math.radians(a), math.radians(b)]
                data.extend(angles)
                row = ['A', p, radius, *angles]
        elif kind == 'text' and item.keys() == {'type', 'insert', 'height', 'text'}:
            p, height, text = _point(item['insert']), _number(item['height']), item['text']
            if (not 0.01 <= height <= 10000 or not isinstance(text, str) or not text.strip()
                    or len(text.encode('utf-16-le')) > 256 or not text.isprintable()
                    or any(c in text for c in '\\%{}')):
                raise ValueError('Use plain single-line text (1–128 UTF-16 units), height 0.01–10000 and no format codes.')
            data, row, suffix = [*p[:2], height], ['T', p, height, text], '\t' + text
        else:
            raise ValueError('Invalid type or fields. Use documented XY primitives without layer or 3D overrides.')
        expected.append(row)
        lines.append(row[0] + ' ' + ' '.join(format(v, '.17g') for v in data) + suffix)
    return sheets._payload('NEW' if blank else 'COPY', lines), expected


def _equal(x, y):
    if isinstance(x, list):
        return isinstance(y, list) and len(x) == len(y) and all(_equal(a, b) for a, b in zip(x, y))
    if type(x) in (int, float):
        return type(y) in (int, float) and math.isclose(x, y, rel_tol=1e-12, abs_tol=1e-7)
    return x == y


def _same_entity(expected, actual):
    if expected[0] != 'A':
        return _equal(expected, actual)
    if (not isinstance(actual, list) or len(actual) != 5 or not _equal(expected[:3], actual[:3])
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in actual[3:])):
        return False
    # CAXA can reopen 360 degrees as almost zero. Compare direction and CCW sweep, not raw endpoints.
    start, end = actual[3:]
    return (abs(math.remainder(start - expected[3], math.tau)) <= 1e-9
            and abs((end - start) % math.tau - (expected[4] - expected[3])) <= 1e-9)


def _verify(before, after, expected):
    sheets._check_page(after, after['space_name'])
    prior = after.get('prior_count')
    drawn = after.get('drawn')
    if (type(prior) is not int or prior < 0 or (before is None and prior != 0)
            or after.get('scanned_entities') != prior + len(expected)
            or not isinstance(drawn, list) or len(drawn) != len(expected)
            or not all(_same_entity(e, a) for e, a in zip(expected, drawn))):
        raise ValueError('New entity count, coordinates, angles or text changed after reopen. Nothing published.')
    if before is not None:
        if prior != before['scanned_entities']:
            raise ValueError('Base geometry count changed.')
        sheets._check_saved(dict(before, scanned_entities=prior + len(expected)), after, [])
        if any(after[k] != before[k] for k in ('frame_lines', 'displayed_numbers', 'data_rows')):
            raise ValueError('Frame, callouts or table changed. Nothing published.')
    circles = before['circles'] if before is not None else []
    created = [e for e in expected if e[0] == 'C']
    if (after['circles'][:len(circles)] != circles or len(after['circles']) != len(circles) + len(created)
            or any(c.get('locked') or not _equal(e[1:], [c['center'], c['radius']])
                   for c, e in zip(after['circles'][len(circles):], created))):
        raise ValueError('Unexpected direct circles after reopening. Nothing published.')


def caxa_create_native_exb(output_path: str, entities: list[dict[str, Any]], template_path: str | None = None,
                           preview_id: str | None = None) -> dict:
    """Preview a new EXB; repeat identical inputs and preview_id to create with CAXA 2027 + CRX 1.0.

    Optional saved single-page EXB base retains its contents. No active document edits, no overwrites.
    Supply 1–64 XY items (4000 UTF-8 bytes max): {type:line,start:[x,y],end:[x,y]},
    {type:circle,center:[x,y],radius:r}, {type:arc,center:[x,y],radius:r,start_angle:0,end_angle:90}
    (increasing degrees, CCW), {type:text,insert:[x,y],height:h,text:plain string}. Stored units.
    CRX 1.1 also supports centerline/thin_line (like line), aligned_dimension(start,end,offset),
    diameter_dimension(center,radius,angle degrees), section_lines(lower_left,upper_right,pitch,angle ±45).
    rectangle(p1,p2), polyline(points,closed), slot(center,length,width) horizontal and
    hole_array(center,pitch_radius,radius,count,angle) expand to native primitives.
    64 objects after expansion. New dimensions are not associative. No existing dimension updates.
    Publish only after native reopen and per-entity readback.
    """
    return _create(output_path, entities, template_path, preview_id)


def _create(output_path, entities, template_path, preview_id, part=None):
    if not Path(output_path).expanduser().is_absolute():
        raise ValueError('Choose an absolute new EXB path.')
    output = exb._output_path(output_path)
    batch._validate_name(output.name)
    payload, expected = _encode(entities, template_path is None)
    try:
        path, data, revision, before = _base(template_path)
        plan = dict(operation='draw_copy', output_path=str(output), template_path=str(path) if path else None,
                    template_revision=revision, retains_existing_contents=bool(path), entities=entities,
                    counts=dict(Counter(i['type'] for i in entities)), expanded_count=len(expected),
                    output_format='CAXA_CURRENT_EXB')
        if part is not None:
            plan['part'] = part
        fingerprint = exb._revision(json.dumps(plan, sort_keys=True, allow_nan=False).encode())

        def unchanged():
            if output.parent.resolve(strict=True) != output.parent:
                raise ValueError('Output directory changed. Nothing published.')
            if path:
                batch._read_unchanged(path, revision)

        if preview_id is None:
            unchanged()
            return dict(state='preview', published=False, preview_id=fingerprint, **plan)
        if preview_id != fingerprint:
            raise ValueError('Base, destination or entities changed. Preview again.')
        after, saved = _draw_verified(data, before, expected, payload)
        exb._publish(saved, output, unchanged)
        return dict(state='native_drawing_verified', published=True, request_id=after.get('request_id'),
                    output_revision=exb._revision(saved), space_name=after['space_name'],
                    reopened_by_crx=True, verified_entities=len(expected), full_drawing_verified=False, **plan)
    except design._ReceiptError as exc:
        return exc.result


def _base(template_path):
    if template_path is None:
        return None, b'', None, None
    if not Path(template_path).expanduser().is_absolute():
        raise ValueError('Choose an absolute saved EXB base.')
    path, data, revision = design._source(template_path)
    before, _ = design._request(data)
    sheets._check_page(before, before['space_name'])
    if any(f.get('value') and not sheets._writable_field(f.get('name'))
           for key in ('title', 'frame') for f in (before[key] or [])):
        raise ValueError('Do not use a signed or protected drawing as the base.')
    return path, data, revision, before


def _draw_verified(data, before, expected, payload):
    after, saved = design._request(data, 'draw_copy', payload)
    _verify(before, after, expected)
    if not saved or saved == data:
        raise ValueError('Missing or unchanged EXB. Nothing published.')
    return after, saved


def _profile_entity(row):
    code = row[0]
    if code in ('L', 'S', 'X'):
        return dict(type={'L':'line','X':'centerline','S':'thin_line'}[code], start=row[1], end=row[2])
    if code == 'C':
        return dict(type='circle', center=row[1], radius=row[2])
    if code == 'A':
        return dict(type='arc', center=row[1], radius=row[2], start_angle=math.degrees(row[3]) % 360,
                    sweep_angle=math.degrees((row[4]-row[3]) % math.tau))
    if code == 'T':
        return dict(type='text', insert=row[1], height=row[2], text=row[3])
    if code == 'D':
        return dict(type='aligned_dimension', start=row[1], end=row[2], dimension_line_point=row[3],
                    definition_length=math.dist(row[1],row[2]))
    if code == 'O':
        return dict(type='diameter_dimension', chord=row[1], opposite_chord=row[2], leader_length=row[3],
                    definition_length=math.dist(row[1],row[2]))
    raise ValueError('Unsupported native profile entity.')


def caxa_inspect_native_profile(file_path: str, file_revision: str | None = None) -> dict:
    """Read a saved simple EXB through CAXA 2027 + CRX 1.1 without activating it.

    Single page, up to 64 direct profile items. Reject unsupported objects and protected layers.
    3D stored points; arc angles in degrees. Dimension definition lengths are not displayed text.
    No stable edit IDs, block expansion or inference of machining features. No write or fallback.
    """
    path, data, revision = design._source(file_path, file_revision)
    try:
        sheet, _ = design._request(data, 'inspect_profile_copy')
    except design._ReceiptError as exc:
        return exc.result
    sheets._check_page(sheet, sheet['space_name'])
    drawn = sheet.get('drawn')
    if not isinstance(drawn, list) or not 0 <= len(drawn) <= 64 or len(drawn) != sheet['scanned_entities']:
        raise ValueError('Incomplete native profile. No partial geometry returned.')
    entities = [_profile_entity(e) for e in drawn]
    batch._read_unchanged(path, revision)
    return dict(state='profile_read', file_revision=revision, space_name=sheet['space_name'],
                entity_count=len(entities), entities=entities, request_id=sheet.get('request_id'),
                has_sheet_content=bool(sheet['title'] or sheet['frame'] or sheet['frame_lines'] is not None
                                       or sheet['callouts'] or (sheet['bom'] and sheet['bom']['rows'])),
                scope='direct_geometry_and_dimension_definitions_only')
