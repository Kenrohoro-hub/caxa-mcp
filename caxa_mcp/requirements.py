"""Locate technical notes in placed EXB Text objects without changing or inferring native links."""
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import re

from . import design, drawing_set, exb_workflow as exb, sheets

_HEADING = re.compile(r'^技[ \t]*术[ \t]*要[ \t]*求[ \t]*(?::|：|\n|$)')


def _position(point, matrix):
    # EXB stores row vectors with the translation in the final row.
    if len(matrix) != 16 or matrix[3::4] != (0, 0, 0, 1):
        return None
    xyz = [sum(v * matrix[4 * i + j] for i, v in enumerate((*point, 1))) for j in range(3)]
    return xyz if all(math.isfinite(v) for v in xyz) else None


def _classify(records):
    groups = defaultdict(list)
    for rec in records:
        content = rec['raw_text'].replace('\\P', '\n').strip()
        heading = _HEADING.match(content)
        rec['kind'] = 'ordinary'
        rec['text'] = content
        if heading:
            rec['text'] = content[heading.end():].strip()
            rec['kind'] = 'inline_requirements' if rec['text'] else 'heading'
        if rec['insert_path']:
            groups[tuple(rec['insert_path'])].append(rec)
    for group in groups.values():
        # A separate body is only a candidate within this particular two-text insert.
        if len(group) != 2 or not group[0]['block_name'].casefold().startswith('*anony'):
            continue
        heads = [r for r in group if r['kind'] == 'heading']
        for r in group:
            if len(heads) == 1 and r['kind'] == 'ordinary' and r['text']:
                r.update(kind='block_body_candidate', heading_id=heads[0]['entity_id'])
                heads[0]['body_id'] = r['entity_id']


def _extract(data, space_name):
    reader = exb._reader()
    doc = exb._decode(data)
    pages = [p for p in doc.spaces if space_name is None or p.name.value == space_name]
    if len(pages) != 1:
        raise ValueError('Select one exact space_name from caxa_list_exb_pages.')
    page = pages[0]
    with reader.raw.open_bytes(data) as container:
        scene = container.world(page.id, strict=False)
    names = {b.definition.id: b.definition.name.value or '' for b in doc.blocks}
    records = []
    for instance in scene.instances:
        if not instance.visible:
            continue
        e = doc.entities[instance.entity_index]
        if e.kind != 'Text' or not e.geometry.contents.strip():
            continue
        if e.id != instance.entity_id:
            raise ValueError('EXB scene does not match the stored text entity.')
        if len(records) >= 8192:
            raise ValueError('More than 8192 placed text records on this sheet.')
        records.append(dict(entity_id=e.id, insert_path=list(instance.insert_path), block_id=e.block_id,
                            block_name=names.get(e.block_id, ''), layer=instance.style.layer_name,
                            position=_position(e.geometry.insertion, instance.transform.matrix),
                            raw_text=e.geometry.contents))
    _classify(records)
    return records, dict(space_name=page.name.value, space_id=page.id, reader_complete=doc.report.complete,
                         transforms_complete=scene.transforms_complete, visible_text_count=len(records),
                         diagnostics=dict(Counter(d.code for d in scene.diagnostics)))


def caxa_read_technical_requirements(path: str, space_name: str | None = None, recursive: bool = False,
                                     include_other_text: bool = False, contains: str | None = None,
                                     offset: int = 0, limit: int = 50, revision: str | None = None) -> dict:
    """Read technical note candidates in one saved EXB or a folder offline. No edits or window changes.

    Use an absolute path. Single file: specify space_name for multi-page drawings. Directory: single-page
    files only, optional recursion. Searches placed visible Text; reports inline headings and separate
    anonymous-block bodies as candidates, not constraints. include_other_text includes ordinary Text.
    Filter raw/display text by contains. Reuse revision with unchanged inputs for subsequent pages.
    """
    if offset < 0 or not 1 <= limit <= 200 or (offset and not revision) or (contains is not None and not contains.strip()):
        raise ValueError('Use a nonblank filter, offset >= 0, limit 1–200, and revision when paging.')
    root = Path(path).expanduser()
    if not root.is_absolute():
        raise ValueError('Choose an absolute EXB file or project folder.')
    directory = root.is_dir()
    if directory:
        if space_name is not None:
            raise ValueError('Use space_name only with a single EXB file.')
        root = drawing_set._root(path)
        inventory = drawing_set._inventory(root, recursive)
    else:
        if recursive:
            raise ValueError('Use recursive only with a directory.')
        root = root.resolve(strict=True)
        inventory = {root: None}
    reader = exb._reader()
    items, files = [], []
    needle = (contains or '').casefold()
    for file in inventory:
        detail = dict(file=str(file.relative_to(root)) if directory else file.name)
        files.append(detail)
        try:
            resolved, data, digest = design._source(str(file))
            if resolved != file:
                raise ValueError('Drawing path changed during review.')
            detail['file_revision'] = digest
            records, summary = _extract(data, space_name)
        except (ValueError, OSError, reader.ExbError) as exc:
            if not directory:
                raise ValueError(str(exc)) from exc
            detail.update(error=str(exc)[:300], state='unreadable')
            continue
        detail.update(summary, state='reviewed')
        for rec in records:
            if not include_other_text and rec['kind'] == 'ordinary':
                continue
            if needle and needle not in rec['raw_text'].casefold() and needle not in rec['text'].casefold():
                continue
            if len(items) >= 8192:
                raise ValueError('Over 8192 matching text records. Narrow the folder or filter.')
            items.append(dict(rec, file=detail['file']))
    if directory and (root.resolve(strict=True) != root or drawing_set._inventory(root, recursive) != inventory):
        raise ValueError('Drawing set changed during review.')
    stamp = exb._revision(json.dumps([str(root), recursive, space_name, include_other_text, contains, files], sort_keys=True).encode())
    if revision is not None and stamp != revision:
        raise ValueError('Technical review inputs changed. Restart the review.')
    partial = any(not f.get('reader_complete') or not f.get('transforms_complete') for f in files)
    return dict(state='requirements_partial' if partial else 'requirements_reviewed', revision=stamp,
                file_count=len(files), files=files, counts=dict(Counter(i['kind'] for i in items)),
                texts=sheets._page(items, offset, limit), scope='placed_visible_text_only_no_native_association',
                association_verified=False, published=False)
