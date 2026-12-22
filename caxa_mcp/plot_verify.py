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
    return hashes


def run(sizes, books):
    hashes = []
    for i, size in enumerate(sizes):
        try:
            hashes.extend(inspect(Path(f'{i}.pdf'), [size]))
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
            with target.open('xb') as out:
                writer.write(out)
        finally:
            writer.close()
        rendered = inspect(target, [sizes[p-1] for p in pages], native=False)
        if rendered != [hashes[p-1] for p in pages]:
            raise ValueError(f'Book {index+1} differs from the individual plots.')
    return {'verified': len(hashes), 'books': len(books)}


if __name__ == '__main__':
    try:
        print(json.dumps(run(**json.load(sys.stdin))))
    except Exception as exc:
        print(json.dumps({'error': str(exc)[:300]}))
