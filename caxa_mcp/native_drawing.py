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


def _encode(entities, blank):
    if not 1 <= len(entities) <= 64:
        raise ValueError('Supply 1–64 drawing entities.')
    lines, expected = [], []
    for item in entities:
        kind = item.get('type')
        suffix = ''
        if kind == 'line' and item.keys() == {'type', 'start', 'end'}:
            p, q = _point(item['start']), _point(item['end'])
            if math.dist(p, q) < 1e-6:
                raise ValueError('Line endpoints must differ.')
            data, row = [*p[:2], *q[:2]], ['L', p, q]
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
            raise ValueError('Invalid or extra fields. Use line, circle, arc or text in XY; no layer or 3D overrides.')
        expected.append(row)
        lines.append(row[0] + ' ' + ' '.join(format(v, '.17g') for v in data) + suffix)
    return sheets._payload('NEW' if blank else 'COPY', lines), expected


def _equal(x, y):
    if isinstance(x, list):
        return isinstance(y, list) and len(x) == len(y) and all(_equal(a, b) for a, b in zip(x, y))
    if isinstance(x, float):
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
    No dimension or constraint updates. Publish only after native reopen and per-entity readback.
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
                    counts=dict(Counter(i['type'] for i in entities)), output_format='CAXA_CURRENT_EXB')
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
