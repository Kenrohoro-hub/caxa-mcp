"""Read back native plots in the optional PDF runtime. No CAD or user paths here."""
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import sys

if __name__ == '__main__':
    modules = {'pypdf': 'pypdf', 'pypdfium2': 'pypdfium2', 'PIL': 'Pillow'}
    missing = [label for name, label in modules.items() if find_spec(name) is None]
    if missing:
        print(json.dumps({'missing': missing}))
        sys.exit(0)

from pypdf import PdfReader, PdfWriter
import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps


def quality(image):
    # Raster hints only. Bounding boxes of the dense ink exclude isolated remote pixels.
    ink = image.point(lambda x: 255 if x < 232 else 0)
    w,h = image.size
    full = ink.getbbox()
    if not full:
        return dict(warnings=['blank'], ink_box=None)
    density = ink.filter(ImageFilter.BoxBlur(3)).point(lambda x: 255 if x >= 9 else 0)
    box = density.getbbox() or full
    coverage = [(box[2]-box[0])/w, (box[3]-box[1])/h]
    flags = []
    if min(coverage) < .55 or max(coverage) < .78:
        flags.append('small_content_or_large_margins')
    if min(full[0], full[1], w-full[2], h-full[3]) <= 1:
        flags.append('possible_clipping')
    if max(abs(x-y) for x,y in zip(full,box)) > max(w,h)*.06:
        flags.append('isolated_marks')
    # Look for long frame strokes on each side. Broken lines and unframed views need review.
    x,y,r,b = full
    margin = max(2, min(r-x,b-y)//10)
    def stroke(crop):
        return max((crop.crop((0,j,crop.width,j+1)).histogram()[255] for j in range(crop.height)), default=0) > .6*crop.width
    strips = [ink.crop((x,y,r,min(y+margin,b))), ink.crop((x,max(y,b-margin),r,b)),
              ink.crop((x,y,min(x+margin,r),b)).transpose(Image.Transpose.TRANSPOSE),
              ink.crop((max(x,r-margin),y,r,b)).transpose(Image.Transpose.TRANSPOSE)]
    if not all(stroke(strip) for strip in strips):
        flags.append('frame_not_confirmed')
    return dict(warnings=flags, ink_box=list(full), coverage=[round(n,3) for n in coverage], pixels=[w,h])


def inspect(path, sizes, *, native=True, checks=None):
    reader = PdfReader(path)
    if reader.is_encrypted or len(reader.pages) != len(sizes):
        raise ValueError('Unexpected page count or encrypted PDF.')
    if native and (not reader.metadata or reader.metadata.producer != 'EXB To PDF'):
        raise ValueError('Not an EXB To PDF plot.')
    hashes = []
    with pdfium.PdfDocument(path) as doc:
        if len(doc) != len(sizes):
            raise ValueError('Rendered page count differs.')
        for i, (page, expected) in enumerate(zip(reader.pages, sizes)):
            if page.rotation % 90 or page.user_unit != 1:
                raise ValueError('Invalid PDF units or rotation.')
            for box in (page.mediabox, page.cropbox):
                mm = [float(box.width)*25.4/72, float(box.height)*25.4/72]
                if page.rotation % 180:
                    mm.reverse()
                if not all(abs(a-b) <= .6 for a, b in zip(mm, expected)):
                    raise ValueError(f'Page {i+1}: expected {expected} mm, got {mm} mm.')
            rendered = doc[i]
            try:
                bitmap = rendered.render(scale=1000/max(rendered.get_size()), grayscale=True)
                try:
                    image = bitmap.to_pil().convert('L')
                    if image.getextrema()[0] >= 232 or image.getextrema()[1] < 10 or image.getextrema()[0] == image.getextrema()[1]:
                        raise ValueError(f'Page {i+1} is blank.')
                    if checks is not None:
                        checks.append(quality(image))
                    hashes.append(sha256(image.tobytes()).hexdigest())
                finally:
                    bitmap.close()
            finally:
                rendered.close()
    return hashes


def run(sizes, books, titles=None):
    hashes, checks = [], []
    for i, size in enumerate(sizes):
        try:
            hashes.extend(inspect(Path(f'{i}.pdf'), [size], checks=checks))
        except Exception as exc:
            return {'error': str(exc)[:300], 'index': i}
    # Only internal page numbers cross the process boundary, never user filenames.
    for index, pages in enumerate(books):
        if not pages or any(type(p) is not int or not 1 <= p <= len(sizes) for p in pages):
            raise ValueError('Invalid book page selection.')
        target = Path(f'book-{index}.pdf')
        writer = PdfWriter()
        try:
            for page in pages:
                writer.add_page(PdfReader(Path(f'{page-1}.pdf')).pages[0])
                if titles:
                    writer.add_outline_item(titles[page-1], len(writer.pages)-1)
            with target.open('xb') as out:
                writer.write(out)
        finally:
            writer.close()
        rendered = inspect(target, [sizes[p-1] for p in pages], native=False)
        if rendered != [hashes[p-1] for p in pages]:
            raise ValueError(f'Book {index+1} differs from the individual plots.')
    return {'verified': len(hashes), 'books': len(books), 'quality': checks}


def visual(pages, compare, ignore_regions, export):
    results = []
    for index in pages:
        colors, sizes = [], []
        for name in (['before','after'] if compare else ['before']):
            with pdfium.PdfDocument(Path(name+'.pdf')) as doc:
                if index < 1 or index > len(doc):
                    raise ValueError('Page out of range.')
                page = doc[index-1]
                try:
                    size = page.get_size()
                    if not min(size) > 0 or max(size)/min(size) > 30:
                        raise ValueError('Invalid page extent.')
                    sizes.append([round(x*25.4/72,2) for x in size])
                    bmp = page.render(scale=1800/max(size), grayscale=False)
                    try:
                        colors.append(bmp.to_pil().convert('RGB'))
                    finally:
                        bmp.close()
                finally:
                    page.close()
        images = [ImageChops.darker(ImageChops.darker(r,g),b) for r,g,b in (im.split() for im in colors)]
        checks = [quality(im) for im in images]
        item = dict(page=index, paper_mm=sizes, checks=checks, mode='audit')
        a = images[0]
        out = colors[0].copy()
        if compare:
            b = images[1]
            aligned = (a.size == b.size and all(abs(x-y) <= .5 for x,y in zip(*sizes)) and
                       all(c['ink_box'] for c in checks) and
                       max(abs(x-y) for x,y in zip(*(c['ink_box'] for c in checks))) <= 4)
            if aligned:
                for rect in ignore_regions:
                    box = tuple(round(x * a.size[i%2]) for i,x in enumerate(rect))
                    for im in images:
                        ImageDraw.Draw(im).rectangle(box,fill=255)
                ink = [im.point(lambda n: 255 if n < 218 else 0) for im in images]
                old = ImageChops.subtract(ink[0],ink[1])
                new = ImageChops.subtract(ink[1],ink[0])
                red,green,blue = ImageChops.difference(*colors).split()
                color = ImageChops.lighter(ImageChops.lighter(red,green),blue).point(lambda n: 255 if n>12 else 0)
                color = ImageChops.darker(color,ImageChops.darker(*ink))
                delta = ImageChops.lighter(color,ImageChops.lighter(old,new))
                common = ImageChops.darker(*ink).histogram()[255]
                if common >= .4 * max(1, min(i.histogram()[255] for i in ink)):
                    out = ImageOps.colorize(ImageChops.darker(a,b), '#555555', '#ffffff')
                    out.paste('#cc2432',mask=old); out.paste('#008950',mask=new)
                    out.paste('#e5880c',mask=color)
                    item.update(mode='overlay',color_changed_pixels=color.histogram()[255], removed_pixels=old.histogram()[255], added_pixels=new.histogram()[255],
                                difference_box=delta.getbbox(), pixels=list(a.size))
                else:
                    aligned=False
            if not aligned:
                out = Image.new('RGB',(a.width+b.width+12,max(a.height,b.height)),'#eeeeee')
                out.paste(colors[0],(0,0)); out.paste(colors[1],(a.width+12,0))
                item.update(mode='side_by_side',reason='alignment_unconfirmed')
        elif checks[0]['warnings'] and checks[0]['ink_box']:
            x,y,r,b = checks[0]['ink_box']
            ImageDraw.Draw(out).rectangle((x,y,r-1,b-1),outline='#d9730d',width=2)
        if export:
            out.save(f'page-{index}.png')
        results.append(item)
    return {'pages':results}


if __name__ == '__main__':
    try:
        args = json.load(sys.stdin)
        print(json.dumps(visual(**args) if 'compare' in args else run(**args)))
    except Exception as exc:
        print(json.dumps({'error': str(exc)[:300]}))
