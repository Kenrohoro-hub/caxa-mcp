"""Single-view mechanical profiles in stored drawing units, written via the shared EXB workflow."""
import math
from typing import Any, Literal

from . import native_drawing as drawing
from .cad_engine import validate_flange_pattern


def _size(value, allow_zero=False):
    value = drawing._number(value)
    if value < 0 or (not allow_zero and not value):
        raise ValueError('Dimensions must be positive; only optional features can be zero.')
    return value


def _count(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'Use an integer count between {low} and {high}.')
    return value


def _line(a, b):
    return dict(type='line', start=a, end=b)


def _circle(x, y, d):
    return dict(type='circle', center=[x, y], radius=d / 2)


def _flange(x, y, outer_d, inner_d, pcd, bolt_d, bolt_num=4, start_angle=0):
    outer, bore, pitch, hole = map(_size, (outer_d, inner_d, pcd, bolt_d))
    n = _count(bolt_num, 2, 62)
    angle = drawing._number(start_angle)
    if not 0 <= angle < 360:
        raise ValueError('Use start_angle in [0, 360) degrees.')
    validate_flange_pattern(outer, bore, pitch, hole, n)
    items = [_circle(x, y, outer), _circle(x, y, bore)]
    for i in range(n):
        a = math.radians(angle + 360*i/n)
        items.append(_circle(x + pitch/2*math.cos(a), y + pitch/2*math.sin(a), hole))
    return items


def _plate(x, y, length, width, corner_holes_d, hole_margin, center_hole_d=0, corner_radius=0,
           rows=2, columns=2):
    length, width, d, margin = map(_size, (length, width, corner_holes_d, hole_margin))
    radius, bore = _size(corner_radius, True), _size(center_hole_d, True)
    rows, columns = _count(rows, 2, 30), _count(columns, 2, 30)
    short = min(length, width)
    if 2*radius >= short or bore >= short or 2*margin >= short or margin <= d/2:
        raise ValueError('Invalid corner radius, center bore or hole margin for this plate.')
    if margin < radius and math.sqrt(2)*(radius-margin) + d/2 >= radius:
        raise ValueError('Corner holes intersect the rounded contour.')
    dx, dy = (length-2*margin)/(columns-1), (width-2*margin)/(rows-1)
    if min(dx, dy) <= d or rows*columns + (8 if radius else 4) + bool(bore) > 64:
        raise ValueError('Plate holes touch each other or the pattern exceeds the 64-entity limit.')
    right, top = x+length, y+width
    items = [_line([x+radius, y], [right-radius, y]), _line([right, y+radius], [right, top-radius]),
             _line([right-radius, top], [x+radius, top]), _line([x, top-radius], [x, y+radius])]
    if radius:
        for a, cx, cy in [(0, right-radius, top-radius), (90, x+radius, top-radius),
                          (180, x+radius, y+radius), (270, right-radius, y+radius)]:
            items.append(dict(type='arc', center=[cx, cy], radius=radius, start_angle=a, end_angle=a+90))
    if bore:
        items.append(_circle(x + length/2, y + width/2, bore))
    for i in range(rows):
        for j in range(columns):
            u, v = margin + j*dx, margin + i*dy
            if bore and math.hypot(u-length/2, v-width/2) <= (bore+d)/2:
                raise ValueError('The hole pattern intersects the center bore.')
            items.append(_circle(x+u, y+v, d))
    return items


def _shaft(x, y, steps, chamfer_left=0, chamfer_right=0):
    if not isinstance(steps, list) or not 1 <= len(steps) <= 14:
        raise ValueError('Supply 1–14 shaft steps.')
    left, right = _size(chamfer_left, True), _size(chamfer_right, True)
    upper = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or step.keys() != {'d', 'l'}:
            raise ValueError('Each step needs exactly d and l.')
        r, length = _size(step['d'])/2, _size(step['l'])
        a, b = left if not i else 0, right if i == len(steps)-1 else 0
        if max(a, b) >= r or a+b >= length:
            raise ValueError('Shaft chamfer consumes the end face or entire step.')
        if upper and upper[-1][1] == y+r:
            raise ValueError('Merge adjacent equal-diameter steps.')
        if a:
            upper.append([x, y+r-a])
        upper.extend([[x+a, y+r], [x+length-b, y+r]])
        if b:
            upper.append([x+length, y+r-b])
        x += length
    outline = upper + [[u, 2*y-v] for u, v in reversed(upper)]
    return [_line(p, q) for p, q in zip(outline, outline[1:]+outline[:1])]


def _washer(x,y,outer_d,inner_d):
    if _size(outer_d)<=_size(inner_d):
        raise ValueError('外径须大于内径。')
    return [_circle(x,y,outer_d),_circle(x,y,inner_d)]


def _hex_nut(x,y,across_flats,bore_d,angle=0):
    if _size(across_flats)<=_size(bore_d):
        raise ValueError('对边尺寸须大于孔径。')
    a=math.radians(drawing._number(angle)); r=across_flats/math.sqrt(3)
    points=[[x+r*math.cos(a+i*math.pi/3),y+r*math.sin(a+i*math.pi/3)] for i in range(6)]
    return [_line(u,v) for u,v in zip(points,points[1:]+points[:1])]+[_circle(x,y,bore_d)]


def _key(x,y,length,width):
    return drawing._expand(dict(type='slot',center=[x,y],length=length,width=width))


def _bearing(x,y,outer_d,inner_d,outer_race_d,inner_race_d,ball_d,balls):
    ds=[_size(d) for d in (inner_d,inner_race_d,outer_race_d,outer_d)]
    if any(a>=b for a,b in zip(ds,ds[1:])) or _size(ball_d)>(outer_race_d-inner_race_d)/2:
        raise ValueError('套圈或滚珠尺寸不合理。')
    return [_circle(x,y,d) for d in ds]+drawing._expand(dict(type='hole_array',center=[x,y],
        radius=ball_d/2,pitch_radius=(inner_race_d+outer_race_d)/4,count=_count(balls,3,60),angle=0))


def _bracket(x,y,length,height,thickness):
    l,h,t=map(_size,(length,height,thickness))
    if t>=min(l,h):
        raise ValueError('角支架厚度须小于两边长度。')
    pts=[[x,y],[x+l,y],[x+l,y+t],[x+t,y+t],[x+t,y+h],[x,y+h]]
    return [_line(a,b) for a,b in zip(pts,pts[1:]+pts[:1])]


def caxa_generate_native_part(output_path: str, part_type: Literal['flange', 'mounting_plate', 'stepped_shaft', 'washer', 'hex_nut', 'parallel_key', 'bearing', 'angle_bracket'],
                              params: dict[str, Any], origin: list[Any] | None = None,
                              template_path: str | None = None, preview_id: str | None = None) -> dict:
    """Preview a 2D profile in a new EXB. Confirm identical input with preview_id (2027 + CRX 1.0).

    origin [x,y] defaults to [0,0]. Stored drawing units. No dimensions, hidden lines or side views.
    flange (center): outer_d, inner_d, pcd, bolt_d, optional bolt_num=4, start_angle=0 degrees CCW.
    mounting_plate (lower left): length, width, corner_holes_d, hole_margin; optional corner_radius=0,
    center_hole_d=0, rows=2, columns=2. Equal pitch. stepped_shaft (left axis): steps=[{d:30,l:40},...],
    optional chamfer_left=0, chamfer_right=0. 另有二维示意轮廓（非标准查表）：washer(outer_d,inner_d),
    hex_nut(across_flats,bore_d,angle=0), parallel_key(length,width), bearing(outer_d,inner_d,outer_race_d,
    inner_race_d,ball_d,balls) 均以中心定位；angle_bracket(length,height,thickness) 以左下角定位。
    Single-page EXB base optional. Never overwrites or edits UI.
    """
    origin = [0, 0] if origin is None else origin
    entities = _profile(part_type, params, origin)
    part = dict(part_type=part_type, params=params, origin=origin, view='profile')
    return drawing._create(output_path, entities, template_path, preview_id, part=part)


def _profile(part_type, params, origin):
    x, y, _ = drawing._point(origin)
    builder = {'flange': _flange, 'mounting_plate': _plate, 'stepped_shaft': _shaft, 'washer': _washer,
               'hex_nut':_hex_nut,'parallel_key':_key,'bearing':_bearing,'angle_bracket':_bracket}.get(part_type)
    if builder is None:
        raise ValueError('Unknown native part type.')
    try:
        return builder(x, y, **params)
    except TypeError as exc:
        raise ValueError(f'Check required and optional {part_type} parameters: {exc}') from exc
