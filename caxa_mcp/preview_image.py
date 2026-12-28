"""In-memory locator for direct EXB geometry, not a full CAXA rendering."""
from collections import Counter
from io import BytesIO
import math
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def _points(kind, g):
    if kind == 'Line':
        return [g.start[:2], g.end[:2]]
    sweep = math.tau if kind == 'Circle' else g.sweep_angle
    if not math.isfinite(sweep) or abs(sweep) > math.tau + 1e-6 or not g.radius > 0:
        raise ValueError('Invalid arc or circle geometry.')
    count = max(8, round(128*abs(sweep)/math.tau))
    return [tuple(g.center[k] + g.radius*(math.cos(t)*g.x_axis[k]+math.sin(t)*g.y_axis[k]) for k in (0,1))
            for t in (sweep*i/count for i in range(count+1))]


def _render(doc, page, ids):
    lines, targets, skipped = [], {}, Counter()
    for e in doc.entities:
        if e.block_id != page.block_id:
            continue
        if e.attributes.hide_flag_raw or e.kind not in ('Line','Arc','Circle'):
            skipped['hidden' if e.attributes.hide_flag_raw else e.kind] += 1
            continue
        if len(lines) >= 12000:
            raise ValueError('More than 12000 direct primitives; preview not generated.')
        points = _points(e.kind,e.geometry)
        if not all(math.isfinite(n) and abs(n) <= 1e12 for point in points for n in point):
            raise ValueError('Nonfinite or out-of-range drawing coordinates.')
        lines.append((e.kind,points))
        if e.kind == 'Circle' and e.id in ids:
            if e.id in targets:
                raise ValueError('Repeated entity ID, refusing to highlight.')
            targets[e.id] = (points,2*e.geometry.radius)
    return _paint(lines, targets, skipped, ids)


def _native_lines(entities):
    lines, skipped = [], Counter()
    for e in entities:
        kind = e['type']
        if kind in ('line','thin_line','centerline'):
            pts = [e['start'][:2], e['end'][:2]]
        elif kind in ('circle','arc'):
            radius = e['radius']
            start, sweep = math.radians(e.get('start_angle', 0)), math.radians(e.get('sweep_angle', 360))
            if not 0 < radius or not 0 < sweep <= math.tau:
                raise ValueError('Invalid native curve.')
            count = max(8,round(128*sweep/math.tau))
            pts = [(e['center'][0]+radius*math.cos(start+sweep*i/count),
                    e['center'][1]+radius*math.sin(start+sweep*i/count)) for i in range(count+1)]
        else:
            skipped[kind] += 1
            continue
        if not all(math.isfinite(n) and abs(n) <= 1e12 for point in pts for n in point):
            raise ValueError('Invalid native profile coordinates.')
        lines.append((kind.title(), pts))
    return _paint(lines, {}, skipped, [])


def _paint(lines, targets, skipped, ids):
    if set(ids)!=set(targets):
        raise ValueError('Every highlighted ID must be a visible direct circle on the selected page.')
    if not lines:
        raise ValueError('No supported direct geometry on this page. Blocks are not expanded.')
    xmin,ymin = (min(p[k] for _,pts in lines for p in pts) for k in (0,1))
    xmax,ymax = (max(p[k] for _,pts in lines for p in pts) for k in (0,1))
    if max(xmax-xmin,ymax-ymin)<1e-12:
        raise ValueError('Drawing has no usable extents.')
    scale = min(1030/max(1e-12,xmax-xmin),720/max(1e-12,ymax-ymin))
    def xy(pts):
        return [(562+scale*(x-(xmin+xmax)/2),435-scale*(y-(ymin+ymax)/2)) for x,y in pts]
    canvas = Image.new('RGB',(1400,860),'#f7f9fa')
    pen = ImageDraw.Draw(canvas)
    try:
        font_path = Path(os.environ['SystemRoot'])/'Fonts/msyh.ttc'
        regular,heading = (ImageFont.truetype(str(font_path),size) for size in (17,23))
        zh = True
    except (KeyError, OSError):
        regular,heading = ImageFont.load_default(size=17),ImageFont.load_default(size=23)
        zh = False
    pen.rectangle((1118,0,1399,859),fill='#102f43')
    pen.text((32,19),'EXB    /    图元定位预览' if zh else 'EXB    /    Direct geometry',font=heading,fill='#123b50')
    pen.text((32,817),'仅供定位   /   XY 投影   /   未展开图块，不显示文字、尺寸与填充' if zh else 'Locator only   /   XY projection   /   Blocks, text and dimensions omitted',font=regular,fill='#4a6777')
    pen.text((1145,34),'选中的独立圆' if zh else 'CIRCLE TARGETS',font=regular,fill='#a6d5da')
    for kind,pts in lines:
        color = {'Circle':'#117983','Centerline':'#bd503b','Thin_Line':'#8499a6'}.get(kind,'#405e72')
        pen.line(xy(pts),width=2 if kind=='Circle' else 1,fill=color)
    if not targets:
        pen.text((1145,85),'未选择目标' if zh else 'No selection',font=regular,fill='white')
    for i,key in enumerate(ids):
        points,diameter=targets[key]
        coords=xy(points)
        pen.line(coords,width=4,fill='#e75028',joint='curve')
        x,y=max(coords,key=lambda p:p[0])
        pen.ellipse((x-5,y-5,x+5,y+5),fill='#e75028')
        pen.text((1145,84+i*43),f'#{key}   D {diameter:.7g}',font=regular,fill='#ffb594')
    pen.text((1145,792),f'已绘制 {len(lines)} 个图元' if zh else f'{len(lines)} primitives',font=regular,fill='white')
    pen.text((1145,818),f'省略 {sum(skipped.values())} 个图元' if zh else f'{sum(skipped.values())} omitted',font=regular,fill='#a6d5da')
    out=BytesIO()
    canvas.save(out,format='PNG')
    return out.getvalue(),dict(drawn=len(lines),omitted=dict(skipped),highlighted=ids)
