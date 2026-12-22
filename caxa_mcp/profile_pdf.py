"""Vector proof sheets for the planar line/arc/circle subset, run by an isolated PDF runtime."""
import io
import json
import math
import os
from pathlib import Path
import sys

from pypdf import PdfReader
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas


def draw_page(c, item, index, book):
    width, height = item['page_mm']
    x0, y0, x1, y1 = item['bounds']
    title = item['name']
    c.setPageSize((width*mm, height*mm))
    if book:
        key = f'page{index}'
        c.bookmarkPage(key)
        c.addOutlineEntry(title, key)
    c.setStrokeColorRGB(.12, .27, .32)
    c.setLineWidth(.22*mm)
    c.rect(9*mm, 9*mm, (width-18)*mm, (height-18)*mm)
    c.line(9*mm, 26*mm, (width-9)*mm, 26*mm)
    c.setFillColorRGB(.08, .22, .27)
    label_size = min(13, (width-108)*mm / max(1, pdfmetrics.stringWidth(title, 'Label', 1)))
    if label_size < 8:
        raise ValueError('Name is too long for the profile proof label.')
    c.setFont('Label', label_size)
    c.drawString(14*mm, 16*mm, title)
    c.setFont('Label', 9)
    c.drawRightString((width-14)*mm, 19*mm, '轮廓核对  /  1:1  /  mm')
    c.drawRightString((width-14)*mm, 13*mm, '请按实际大小打印，不缩放')
    c.saveState()
    c.scale(mm, mm)
    c.translate(width/2-(x0+x1)/2, (height+17)/2-(y0+y1)/2)
    c.setLineWidth(.35)
    c.setStrokeColorRGB(0, 0, 0)
    for e in item['entities']:
        if e['type'] == 'line':
            c.line(*e['start'][:2], *e['end'][:2])
        elif e['type'] == 'circle':
            c.circle(*e['center'][:2], e['radius'])
        elif e['type'] == 'arc':
            x, y, _ = e['center']
            r = e['radius']
            c.arc(x-r, y-r, x+r, y+r, e['start_angle'], e['sweep_angle'])
        else:
            raise ValueError('Not a planar profile.')
    c.restoreState()
    c.showPage()


def verify_page(page, item):
    width, height = item['page_mm']
    content = page.get_contents()
    if (not math.isclose(float(page.mediabox.width), width*mm, abs_tol=.001)
            or not math.isclose(float(page.mediabox.height), height*mm, abs_tol=.001)
            or item['name'] not in page.extract_text().splitlines() or content is None or not content.get_data()
            or sum(op == b'S' for _, op in content.operations) != len(item['entities']) + 2):
        raise ValueError('PDF readback failed.')


def render(items, book=False):
    title = '轮廓合订' if book else items[0]['name']
    output = io.BytesIO()
    canvas = Canvas(output, invariant=1, pageCompression=1)
    canvas.setTitle(title)
    canvas.setAuthor('CAXA MCP')
    for i, item in enumerate(items):
        draw_page(canvas, item, i, book)
    canvas.save()
    data = output.getvalue()
    reader = PdfReader(io.BytesIO(data), strict=True)
    if len(reader.pages) != len(items) or reader.metadata.title != title:
        raise ValueError('Invalid PDF title or page count.')
    for item, page in zip(items, reader.pages):
        verify_page(page, item)
    if book:
        links = [(d.title, reader.get_destination_page_number(d)) for d in reader.outline]
        if links != [(item['name'], i) for i, item in enumerate(items)]:
            raise ValueError('Combined PDF bookmark or page order mismatch.')
    return data


if __name__ == '__main__':
    pdfmetrics.registerFont(TTFont('Label', str(Path(os.environ['SystemRoot'])/'Fonts/msyh.ttc'), subfontIndex=0))
    job = json.load(sys.stdin)
    if 'pdf' in job['formats']:
        for i, item in enumerate(job['items']):
            with Path(f'{i}.pdf').open('xb') as stream:
                stream.write(render([item]))
    if 'pdf_book' in job['formats']:
        with Path('book.pdf').open('xb') as stream:
            stream.write(render(job['items'], book=True))
