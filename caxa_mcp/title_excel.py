"""Editable title/frame workbooks for saved EXBs. A workbook is input, never a write authority."""
from collections import Counter
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from zipfile import BadZipFile, ZipFile

from . import batch, exb_workflow as exb, reports, sheets

_EDIT, _BASE = '图纸填写', '导出底稿'
_IDS = ['图纸文件', '图页']
_CHECK = '原图与底稿校验码'
_SECTIONS = {'标题栏': 'title', '图框': 'frame'}
_DEFAULTS = {'title': ('图纸编号', '图号', '图样代号', '图纸代号', '图纸名称', '图名', '零件名称',
                       '材料名称', '材料', '材质', '单位名称'), 'frame': ('登记',)}


def _folder(folder_path):
    root = Path(folder_path).expanduser()
    if not root.is_absolute() or root == root.parent:
        raise ValueError('Choose an absolute drawing folder, not a drive root.')
    root = root.resolve(strict=True)
    if root == root.parent or not root.is_dir():
        raise ValueError('Choose an existing drawing folder.')
    return root


def _fields(sheet):
    result = {}
    for label, section in _SECTIONS.items():
        blocks = [b for b in sheet[section] if not b.get('hidden')]
        if len(blocks) != 1:
            continue
        names = Counter(f['name'] for f in blocks[0]['fields'])
        for f in blocks[0]['fields']:
            name = f['name']
            if names[name] == 1 and sheets._writable_field(name) and isinstance(f['value'], str):
                result[f'{label}：{name}'] = f['value']
    return result


def _columns(headers):
    if (not 3 <= len(headers) <= 18 or headers[:2] != _IDS or
            len({h.casefold() for h in headers}) != len(headers)):
        raise ValueError('Keep both identifier columns and 1–16 distinct title/frame fields.')
    result = []
    for h in headers[2:]:
        label, _, name = h.partition('：')
        if label not in _SECTIONS or not sheets._writable_field(name) or len(h) > 240:
            raise ValueError(f'Unknown or protected field: {h!r}')
        result.append((_SECTIONS[label], name))
    return result


def _stamp(headers, names, row, revision):
    # Independent of row order. This detects accidental changes, not authorship or approval.
    return exb._revision(json.dumps([headers, sorted(names), row, revision]).encode())


def caxa_export_titleblocks_excel(folder_path: str, output_path: str, title_fields: list[str] | None = None,
                                  frame_fields: list[str] | None = None, files: list[str] | None = None,
                                  recursive: bool = False, source: Literal['offline', 'native_file'] = 'offline') -> dict[str, Any]:
    """Export one editable row per saved single-page EXB to a NEW .xlsx. No CAD changes.

    Both field lists omitted: use common drawing number, name, material, company and registration fields.
    Otherwise provide 1–16 exact, shared title_fields/frame_fields. files selects exact relative EXB paths.
    Edit only field cells in 图纸填写 as literal text. Do not clear cells, add/delete rows or edit 导出底稿.
    Prefer native_file for new EXBs or inconsistent display caches. See caxa_import_titleblocks_excel.
    """
    root, output = _folder(folder_path), reports._output(output_path)
    if source not in ('offline', 'native_file'):
        raise ValueError('Use only saved EXBs.')
    if files is not None and len(set(files)) != len(files):
        raise ValueError('Select each file only once.')
    scope = None if files is None else {name: {} for name in files}
    selected = batch._selection(root, recursive, scope)
    automatic = title_fields is None and frame_fields is None
    chosen = _DEFAULTS if automatic else {'title': title_fields or [], 'frame': frame_fields or []}
    fields = [f'{label}：{key}' for label, section in _SECTIONS.items() for key in chosen[section]]
    _columns(_IDS + fields)
    versions, data, partial = {}, {}, []
    for name, (path, _) in selected.items():
        sheet = sheets._snapshot(str(path), None, source)
        if sheet['state'] != 'sheet_read':
            return {**sheet, 'file': name, 'published': False}
        if source == 'native_file' and sheet.get('paper_count') != 1:
            raise ValueError(f'{name}: select single-page EXB files only.')
        values = _fields(sheet)
        if automatic:
            fields = [key for key in fields if key in values]
        else:
            missing = [key for key in fields if key not in values]
            if missing:
                raise ValueError(f'{name}: missing, hidden or ambiguous fields: {missing}')
        if sheet.get('reader_complete') is False:
            partial.append(name)
        versions[name] = sheet.get('file_revision', sheet['revision'])
        data[name] = sheet['space_name'], values
    if not fields:
        raise ValueError('No common editable fields. Choose exact names or group drawings by template.')
    headers = _IDS + fields
    rows = [[name, space] + [values[k] for k in fields] for name, (space, values) in data.items()]
    originals = [r + [_stamp(headers, data, r, versions[r[0]])] for r in rows]
    report = {'titleWorkbook': True, 'tabs': [dict(name=_EDIT, headers=headers, rows=rows),
              dict(name=_BASE, headers=headers + [_CHECK], rows=originals)]}

    def unchanged():
        if root.resolve(strict=True) != root or batch._selection(root, recursive, scope).keys() != selected.keys():
            raise ValueError('Drawing set changed. Export again.')
        for name, (path, _) in selected.items():
            batch._read_unchanged(path, versions[name])

    return {**reports._save_excel(output, report, unchanged), 'state': 'titleblocks_exported',
            'source': source, 'file_count': len(rows), 'fields': fields, 'partial_offline_reads': partial}


def _read_book(path):
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError('Workbook path changed.')
    with path.open('rb') as stream:
        data = stream.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError('Use a title workbook up to 8 MiB.')
    return data


def _tables(data):
    try:
        with ZipFile(BytesIO(data)) as archive:
            items = archive.infolist()
            if len(items) > 256 or sum(i.file_size for i in items) > 32 * 1024 * 1024:
                raise ValueError('Workbook exceeds the title template limits.')
            if any(i.filename.lower().startswith(('xl/externallinks/', 'xl/vbaproject', 'xl/embeddings/')) for i in items):
                raise ValueError('Use the exported .xlsx without external links, macros or embedded files.')
    except BadZipFile as exc:
        raise ValueError('Not a readable .xlsx title workbook.') from exc
    with TemporaryDirectory(prefix='caxa-title-') as tmp:
        tabs = json.loads(reports._excel(data, '--read-title', tmp))
    if len(tabs) != 2 or {t['name'] for t in tabs} != {_EDIT, _BASE}:
        raise ValueError('Keep the two exported sheets: 图纸填写 and 导出底稿.')
    tables = {t['name']: t['data'] for t in tabs}
    return tables[_EDIT], tables[_BASE]


def _index(table, headers, label):
    if not 2 <= len(table) <= 129 or table[0] != headers:
        raise ValueError(f'{label}: missing rows or altered headers.')
    result = {}
    for i, row in enumerate(table[1:], 2):
        if (len(row) != len(headers) or not row[0] or not row[1] or '\\' in row[0] or row[0] in result):
            raise ValueError(f'{label} row {i}: missing or duplicate file, invalid page or columns.')
        result[row[0]] = row
    return result


@dataclass
class _Workbook:
    path: Path
    revision: str
    expected: dict

    def check_row(self, name, revision, space, changes):
        old = {(c['section'], c['name']): c['old'] for c in changes}
        if self.expected[name] != (revision, space, old):
            raise ValueError('Native page or old text differs from the workbook. Export again with native_file.')

    def check_unchanged(self):
        if exb._revision(_read_book(self.path)) != self.revision:
            raise ValueError('Workbook changed. Preview again.')


def caxa_import_titleblocks_excel(folder_path: str, workbook_path: str, output_folder: str,
                                  naming: Literal['number_name', 'number', 'original'] = 'number_name',
                                  recursive: bool = False, preview_id: str | None = None) -> dict[str, Any]:
    """Preview edits from caxa_export_titleblocks_excel. Only changed drawings go to a NEW output folder.

    Specify the original absolute folder and the saved workbook. Match rows by exact relative path, not order.
    A blank is not a deletion. Literal text only. Changes require CAXA 2027 + CRX 0.7 and exact native old values.
    Review drawings[].changes and output_name. Repeat identical arguments with preview_id only after confirmation.
    No edits to source files, workbook, active drawing or sign-off fields. Never retry an uncertain CRX receipt.
    """
    root, path = _folder(folder_path), Path(workbook_path).expanduser()
    if not path.is_absolute() or path.suffix.lower() != '.xlsx' or ':' in path.name:
        raise ValueError('Use the absolute path to an exported .xlsx.')
    path = path.resolve(strict=True)
    data = _read_book(path)
    edited, base = _tables(data)
    if not edited:
        raise ValueError('Missing editable sheet.')
    headers = edited[0]
    columns = _columns(headers)
    new = _index(edited, headers, _EDIT)
    old = _index(base, headers + [_CHECK], _BASE)
    if new.keys() != old.keys():
        raise ValueError('Files differ from the export. Do not add, rename or remove rows.')
    selected = batch._selection(root, recursive, {name: {} for name in old})
    book = _Workbook(path, exb._revision(data), {})
    files = {}
    for name, (file, _) in selected.items():
        row = old[name][:-1]
        revision = exb._revision(exb._read_bytes(file))
        if old[name][-1] != _stamp(headers, old, row, revision) or new[name][1] != row[1]:
            raise ValueError(f'{name}: EXB, page or export baseline changed. Export again.')
        expected, patch = {}, {}
        for (section, key), previous, value in zip(columns, row[2:], new[name][2:]):
            if previous == value:
                continue
            if not value.strip() or value.lstrip().startswith('=') or any(ord(c) < 32 for c in value):
                raise ValueError(f'{name} / {key}: enter nonempty, single-line text, not a formula.')
            patch.setdefault(section + '_fields', {})[key] = value
            expected[section, key] = previous
        if patch:
            files[name] = patch
            book.expected[name] = (revision, row[1], expected)
    book.check_unchanged()
    if not files:
        if preview_id is not None:
            raise ValueError('Workbook has no pending edits. Previous preview no longer applies.')
        return {'state': 'no_changes', 'published': False, 'workbook_revision': book.revision,
                'workbook_file_count': len(old), 'file_count': 0}
    result = batch._run_batch(str(root), output_folder, None, None, files, naming, recursive,
                              'native_file', preview_id, workbook=book)
    return {**result, 'workbook_file_count': len(old), 'unchanged_count': len(old)-len(files)}
