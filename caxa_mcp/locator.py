"""In-memory locator for direct EXB geometry, not a full CAXA rendering."""
import json

from mcp.server.fastmcp import Image as McpImage
from mcp.types import CallToolResult, TextContent
from pydantic import StrictInt

from . import exb_workflow as exb, native_drawing, review, sheets
from .preview_image import _render, _native_lines


def caxa_preview_exb(file_path: str, space_name: str | None = None, highlight_ids: list[StrictInt] | None = None,
                     file_revision: str | None = None, source: sheets.SavedSource='offline') -> CallToolResult:
    """Return a PNG locator of direct EXB lines, arcs and circles, not a production drawing.

    Default offline. For simple current-format EXBs use native_file (CRX 1.1; up to 64 direct items,
    no highlighting). Auto falls back only without offline highlight IDs. Native curves are assumed to be in the XY plane.

    To highlight up to 16 circles supply entity IDs from inspect_exb and its revision as file_revision.
    Never pass CRX indices. No block expansion, texts, layer visibility simulation or dimension rendering.
    """
    ids = highlight_ids or []
    if len(ids)>16 or len(ids)!=len(set(ids)) or (ids and not file_revision):
        raise ValueError('Use up to 16 distinct circle entity IDs with their file_revision.')
    info = {}
    if source == 'auto':
        path, data, file_revision = review.design._source(file_path, file_revision)
        try:
            doc = exb._decode(data)
        except ValueError:
            reason = 'unsupported_offline'
        else:
            reason = None if doc.spaces and doc.report.complete else 'incomplete_reader'
            if not reason:
                pages = [p for p in doc.spaces if space_name is None or p.name.value == space_name]
                if len(pages) != 1:
                    raise ValueError('Supply one exact space_name from caxa_list_exb_pages.')
                page = pages[0]
                rev = file_revision
        info = sheets._auto_result({}, reason)
        source = info['source']
    if source == 'native_file':
        if ids:
            raise ValueError('Native profile indices cannot be used as offline highlight IDs.')
        profile = native_drawing.caxa_inspect_native_profile(file_path, file_revision)
        if profile['state'] != 'profile_read':
            profile = {**profile, **info}
            return CallToolResult(content=[TextContent(type='text',text=json.dumps(profile,ensure_ascii=False))],
                                  structuredContent=profile)
        if space_name is not None and space_name != profile['space_name']:
            raise ValueError('Wrong native profile page.')
        image,stats = _native_lines(profile['entities'])
        rev, name, extra = profile['file_revision'], profile['space_name'], {}
    else:
        if not info:
            _,_,rev,doc,page = review._load(file_path,space_name,file_revision)
        image,stats = _render(doc,page,ids)
        name, extra = page.name.value, exb._summary(doc)
    meta = dict(state='locator_only',file_revision=rev,space_name=name,**(info or {'source':source}),
                scope='direct_XY_lines_arcs_circles_not_full_rendering',**stats,**extra)
    return CallToolResult(content=[TextContent(type='text',text=json.dumps(meta,ensure_ascii=False)),
                                   McpImage(data=image,format='png').to_image_content()],structuredContent=meta)
