"""Read back native plots in the optional PDF runtime. No CAD or user paths here."""
from hashlib import sha256
import json
from pathlib import Path
import sys

from pypdf import PdfReader, PdfWriter
import pypdfium2 as pdfium
from PIL import Image


def inspect(path, sizes, *, native=True):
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
                    if image.getextrema()[0] > 245 or image.getextrema()[1] < 10:
                        raise ValueError(f'Page {i+1} is blank.')
                    hashes.append(sha256(image.tobytes()).hexdigest())
                finally:
                    bitmap.close()
            finally:
                rendered.close()
    return reader, hashes


def run(sizes, book):
    writer = PdfWriter() if book else None
    hashes = []
    for i, size in enumerate(sizes):
        try:
            reader, rendered = inspect(Path(f'{i}.pdf'), [size])
            hashes.extend(rendered)
            if writer is not None:
                writer.add_page(reader.pages[0])
        except Exception as exc:
            return {'error': str(exc)[:300], 'index': i}
    if writer is not None:
        target = Path('book.pdf')
        with target.open('xb') as out:
            writer.write(out)
        writer.close()
        if inspect(target, sizes, native=False)[1] != hashes:
            raise ValueError('The compiled PDF differs from the individual plots.')
    return {'verified': len(hashes)}


if __name__ == '__main__':
    try:
        print(json.dumps(run(**json.load(sys.stdin))))
    except Exception as exc:
        print(json.dumps({'error': str(exc)[:300]}))
