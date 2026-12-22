"""Preview and print saved EXBs through the guarded CAXA 2027 PDF driver."""
from collections import Counter
import json
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory

from pydantic import StrictBool

from . import batch, delivery, exb_workflow as exb, native
from .caxa_controller import _desktop_operation


_PAPERS = {6000: ('A0', 1189, 841), 6010: ('A1', 841, 594), 6020: ('A2', 594, 420),
           6030: ('A3', 420, 297), 6040: ('A4', 297, 210)}


def _paper(receipt):
    code, direction, mm = (receipt.get(k) for k in ('paper_code', 'direction', 'paper_mm'))
    if (receipt.get('paper_count') != 1 or receipt.get('longer') != 0 or code not in _PAPERS
            or direction not in (6100, 6110) or not isinstance(mm, list) or len(mm) != 2):
        raise ValueError('需要单页、未加长的标准 A0–A4 图纸。')
    name, w, h = _PAPERS[code]
    size = [w, h] if direction == 6100 else [h, w]
    if not all(type(a) in (int, float) and abs(a-b) <= .5 for a, b in zip(mm, size)):
        raise ValueError('图幅、横竖方向与图纸尺寸不一致。')
    return dict(paper=name, orientation='landscape' if direction == 6100 else 'portrait', paper_mm=size)


def _folder(path):
    if not path.is_absolute() or path == path.parent or str(path).startswith(('\\\\?\\', '\\\\.\\')):
        raise ValueError('请指定完整的项目目录或保存目录，不要使用盘符根目录。')
    for item in reversed((path, *path.parents)):
        if item != item.parent:
            batch._validate_name(item.name)
        try:
            meta = item.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(meta.st_mode) or getattr(meta, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f'目录不能是文件、符号链接或重定向目录：{item}')
    return path


def _available(target):
    _folder(target.parent)
    if os.path.lexists(target):
        raise FileExistsError(f'已有同名文件，不会覆盖：{target}')


def _verify(folder, rows, book):
    cmd = [str(delivery._pdf_python()), '-I', '-B', '-X', 'utf8', str(Path(__file__).with_name('plot_verify.py'))]
    payload = json.dumps({'sizes': [r['paper_mm'] for r in rows], 'book': book}).encode()
    try:
        process = subprocess.run(cmd, input=payload, cwd=folder, capture_output=True, timeout=30+len(rows)*6,
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if process.returncode:
            raise ValueError('请检查 CAXA_REPORT_PYTHON：需要 pypdf、pypdfium2 和 Pillow。')
        result = json.loads(process.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        raise ValueError('未取得 PDF 校验结果。') from exc
    if result.get('verified') != len(rows):
        source = rows[result['index']]['file'] if 'index' in result else '合订本'
        raise ValueError(f"{source}：{result.get('error', 'PDF 校验失败。')}")


def runtime_available():
    try:
        _verify(None, [], False)
        return True
    except (OSError, ValueError):
        return False


def _selection(root, recursive, files):
    if files is not None:
        files = [name.replace('\\', '/') for name in files]
        if not files or len(set(files)) != len(files):
            raise ValueError('所选 EXB 不能为空或重复。')
    paths = batch._selection(_folder(root), recursive, None if files is None else dict.fromkeys(files, {}))
    return {name: paths[name][0] for name in (files or paths)}


def _plan(root, output, recursive, files, group, book_name):
    if book_name is not None:
        batch._validate_name(book_name)
        if Path(book_name).suffix.lower() != '.pdf':
            raise ValueError('合订文件名须以 .pdf 结尾，不要包含目录。')
    selected = _selection(root, recursive, files)
    rows, targets = [], set()
    for name, path in selected.items():
        data = exb._read_bytes(path)
        receipt, _ = native.sheet_copy(data, design='inspect_paper_copy')
        if receipt['state'] != 'sheet_read':
            return {'state': 'batch_blocked', 'file': name, 'receipt': receipt, 'published': False}, None
        try:
            paper = _paper(receipt)
        except ValueError as exc:
            raise ValueError(f'{name}：{exc}') from exc
        filename = path.with_suffix('.pdf').name
        batch._validate_name(filename)
        target = (output / paper['paper'] if group else output) / filename
        _available(target)
        if target in targets:
            raise ValueError(f'多张图纸对应同一文件，请分批输出：{target}')
        targets.add(target)
        rows.append(dict(file=name, source_revision=exb._revision(data), **paper, output_path=str(target)))
    book = output / book_name if book_name else None
    if book:
        if book in targets:
            raise ValueError('合订文件与单张 PDF 重名。')
        _available(book)
    plan = dict(folder_path=str(root), output_folder=str(output), recursive=recursive, group_by_paper=group,
                file_count=len(rows), paper_counts=dict(Counter(r['paper'] for r in rows)), drawings=rows,
                book_path=str(book) if book else None, driver='EXB To PDF.drv', output_graphics='极限图形',
                mapping='自动填满', source='saved_exb_only', published=False)
    return plan, selected


def _print(plan, selected, unchanged):
    rows, book = plan['drawings'], plan['book_path']
    published, staged = [], []
    with TemporaryDirectory(prefix='caxa-plots-') as temp:
        folder = Path(temp).resolve(strict=True)
        for i, row in enumerate(rows):
            name = row['file']
            data = batch._read_unchanged(selected[name], row['source_revision'])
            receipt, pdf = native.sheet_copy(data, design='plot_pdf_copy')
            if receipt['state'] != 'sheet_read' or not pdf:
                return {**plan, 'state': 'batch_failed', 'file': name, 'receipt': receipt, 'phase': 'print'}
            if any(row[key] != value for key, value in _paper(receipt).items()):
                raise ValueError(f'{name}：实际打印图幅与预览不符。')
            row.update(request_id=receipt['request_id'], pdf_revision=exb._revision(pdf))
            path = folder / f'{i}.pdf'
            with path.open('xb') as stream:
                stream.write(pdf)
            staged.append((path, Path(row['output_path']), row['pdf_revision']))
        _verify(folder, rows, bool(book))
        if book:
            path = folder / 'book.pdf'
            staged.append((path, Path(book), exb._revision(path.read_bytes())))
        unchanged()
        for _, target, _ in staged:
            _available(target)
        # Existing directories may hold unrelated files. Publish only new, checked files,
        # and name any already published outputs if a later destination becomes unavailable.
        for path, target, revision in staged:
            try:
                data = path.read_bytes()
                if exb._revision(data) != revision:
                    raise ValueError('临时 PDF 在校验后发生变化。')
                _available(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                _available(target)
                exb._publish(data, target, lambda: _available(target))
                published.append(str(target))
                if exb._revision(target.read_bytes()) != revision:
                    raise ValueError('输出文件读回不一致。')
            except (OSError, ValueError) as exc:
                return {**plan, 'state': 'partial_publication' if published else 'batch_failed', 'phase': 'publish',
                        'published': bool(published), 'published_files': published, 'target': str(target), 'error': str(exc)}
    return {**plan, 'state': 'batch_verified', 'published': True, 'published_files': published,
            'verification': 'native_driver_page_size_orientation_nonblank_and_book_render_match'}


def caxa_batch_print_pdf(folder_path: str, output_folder: str | None = None, recursive: StrictBool = False,
                         files: list[str] | None = None, group_by_paper: StrictBool = True,
                         book_name: str | None = None, preview_id: str | None = None) -> dict:
    """Preview full EXB plots, then repeat identical arguments with preview_id to print via CAXA 2027 CN + CRX 1.3.

    单页标准 A0–A4，自动横竖版，极限图形、自动填满，保留图板线宽颜色。默认源目录/PDF/A3、PDF/A4，
    output_folder 可指定绝对根目录；group_by_paper=false 平放。files 是按顺序的相对路径，子目录需 recursive。
    book_name 可另存混合幅面合订本（仅文件名.pdf）。只印已保存副本，不覆盖。图板需空闲，期间勿操作。
    先核对路径、图幅、文件列表再确认。结果不明时只查原回执，不要自动重发。
    """
    root = _folder(Path(folder_path).expanduser())
    output = _folder(root / 'PDF' if output_folder is None else Path(output_folder).expanduser())
    with _desktop_operation():
        plan, selected = _plan(root, output, recursive, files, group_by_paper, book_name)
        if selected is None:
            return plan
        key = exb._revision(json.dumps([plan, files], sort_keys=True).encode())
        if preview_id is not None and preview_id != key:
            raise ValueError('图纸、选项或保存路径发生变化，请重新预览。未打印。')

        def unchanged():
            if _selection(root, recursive, files) != selected:
                raise ValueError('图纸列表变化，请重新预览。')
            for row in plan['drawings']:
                batch._read_unchanged(selected[row['file']], row['source_revision'])

        if not runtime_available():
            return {**plan, 'state': 'batch_blocked', 'reason': '请检查 CAXA_REPORT_PYTHON 的 pypdf、pypdfium2 和 Pillow。'}
        unchanged()
        if preview_id is None:
            return {**plan, 'state': 'preview', 'preview_id': key}
        return _print(plan, selected, unchanged)
