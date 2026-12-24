"""Preview and print saved EXBs through the guarded CAXA 2027 PDF driver."""
from collections import Counter
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Literal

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


def _verify(folder, rows, books, python):
    cmd = [str(python), '-I', '-B', '-X', 'utf8', str(Path(__file__).with_name('plot_verify.py'))]
    pages = [b['pages'] for b in books]
    payload = json.dumps({'sizes': [r['paper_mm'] for r in rows], 'books': pages,
                          'titles': [Path(r['file']).stem for r in rows]}).encode()
    try:
        process = subprocess.run(cmd, input=payload, cwd=folder, capture_output=True, timeout=30+len(rows)*6+sum(map(len, pages))*3,
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if process.returncode:
            raise ValueError('请检查 CAXA_REPORT_PYTHON：需要 pypdf、pypdfium2 和 Pillow。')
        result = json.loads(process.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        raise ValueError('未取得 PDF 校验结果。') from exc
    if result.get('missing'):
        raise ValueError('缺少 PDF 组件：' + '、'.join(result['missing']) + '。请检查 CAXA_REPORT_PYTHON。')
    if result.get('verified') != len(rows) or result.get('books') != len(books):
        source = rows[result['index']]['file'] if 'index' in result else '合订本'
        raise ValueError(f"{source}：{result.get('error', 'PDF 校验失败。')}")

    for row, check in zip(rows, result.get('quality', [])):
        row['quality'] = check


def runtime_status():
    candidates = []
    try:
        candidates.append(delivery._pdf_python())
    except ValueError:
        if os.environ.get('CAXA_REPORT_PYTHON'):
            return dict(available=False, reason='请将 CAXA_REPORT_PYTHON 指向已有的 Python 解释器绝对路径。')
    if not os.environ.get('CAXA_REPORT_PYTHON') and Path(sys.executable) not in candidates:
        candidates.append(Path(sys.executable))
    failures = []
    for python in candidates:
        try:
            _verify(None, [], [], python)
            return dict(available=True, executable=str(python))
        except (OSError, ValueError) as exc:
            failures.append(f'{python}：{exc}')
    return dict(available=False, reason='；'.join(failures))


def _selection(root, recursive, files):
    if files is not None:
        files = [name.replace('\\', '/') for name in files]
        if not files or len(set(files)) != len(files):
            raise ValueError('所选 EXB 不能为空或重复。')
    paths = batch._selection(_folder(root), recursive, None if files is None else dict.fromkeys(files, {}))
    return {name: paths[name][0] for name in (files or paths)}


def _plan(root, output, recursive, files, group, book_name, paper_sizes, book_by_paper, *, checkpointed=False):
    if paper_sizes is not None and (not paper_sizes or len(set(paper_sizes)) != len(paper_sizes)
                                    or set(paper_sizes) - {size[0] for size in _PAPERS.values()}):
        raise ValueError('请选择不重复的标准图幅 A0–A4，或省略 paper_sizes 以打印全部。')
    if book_name is not None:
        batch._validate_name(book_name)
        if Path(book_name).suffix.lower() != '.pdf':
            raise ValueError('合订文件名须以 .pdf 结尾，不要包含目录。')
    selected = _selection(root, recursive, files)
    rows, skipped, targets = [], [], set()

    def reserve(target):
        if target in targets:
            raise ValueError(f'单张 PDF 或合订本的输出路径重名：{target}')
        _available(target)
        targets.add(target)
        return str(target)

    recoveries = {}
    if not checkpointed:
        # Check the whole selection before issuing any new CRX reads.
        for name, path in selected.items():
            data = exb._read_bytes(path)
            pending = native.pending_print(data)
            if pending and not pending['recoverable']:
                return dict(pending, file=name), None
            if pending:
                native.read_plot_result(pending['receipt'], data)
                recoveries[name] = (exb._revision(data), pending['receipt'])
    for name, path in selected.items():
        data = exb._read_bytes(path)
        if name in recoveries:
            revision, receipt = recoveries[name]
            if exb._revision(data) != revision:
                raise ValueError('恢复原打印回执期间图纸发生变化。')
        else:
            receipt, _ = native.sheet_copy(data, design='inspect_paper_copy')
        if receipt['state'] != 'sheet_read':
            return {'state': 'batch_blocked', 'file': name, 'receipt': receipt, 'published': False}, None
        try:
            paper = _paper(receipt)
        except ValueError as exc:
            raise ValueError(f'{name}：{exc}') from exc
        row = dict(file=name, source_revision=exb._revision(data), **paper)
        if paper_sizes is not None and paper['paper'] not in paper_sizes:
            skipped.append(dict(row, reason='paper_not_selected'))
            continue
        filename = path.with_suffix('.pdf').name
        batch._validate_name(filename)
        target = (output / paper['paper'] if group else output) / filename
        rows.append(dict(row, output_path=reserve(target)))
    if not rows:
        return dict(state='batch_blocked', published=False, reason='no_matching_paper', scanned_count=len(selected),
                    file_count=0, paper_sizes=paper_sizes, skipped=skipped), None
    counts = dict(Counter(r['paper'] for r in rows))
    books = []
    book = reserve(output / book_name) if book_name else None
    if book:
        books.append(dict(paper=None, output_path=book, pages=list(range(1, len(rows)+1))))
    if book_by_paper:
        for size in counts:
            target = (output / size if group else output) / f'{size}合订.pdf'
            books.append(dict(paper=size, output_path=reserve(target),
                              pages=[i for i, r in enumerate(rows, 1) if r['paper'] == size]))
    plan = dict(folder_path=str(root), output_folder=str(output), recursive=recursive, group_by_paper=group,
                scanned_count=len(selected), file_count=len(rows), paper_sizes=paper_sizes, skipped=skipped,
                paper_counts=counts, drawings=rows, book_by_paper=book_by_paper, books=books,
                book_path=book, driver='EXB To PDF.drv', output_graphics='极限图形',
                mapping='自动填满', source='saved_exb_only', published=False)
    return plan, selected


def _stage_page(data, row, path, *, request_key='request_id', before_plot=None, retained=None):
    opts = {'before_plot': before_plot} if before_plot else {}
    pending = native.pending_print(data) if retained is not None else None
    if pending and pending['recoverable']:
        receipt = dict(pending['receipt'], retained_plot=True)
        pdf = native.read_plot_result(receipt, data)
    elif pending:
        receipt, pdf = pending, None
    else:
        if retained is not None:
            opts['retain_plot'] = True
        receipt, pdf = native.sheet_copy(data, design='plot_pdf_copy', **opts)
    if receipt['state'] != 'sheet_read' or not pdf:
        return dict(state='batch_failed', phase='print', file=row['file'], receipt=receipt)
    if any(row[key] != value for key, value in _paper(receipt).items()):
        raise ValueError(f"{row['file']}：实际打印图幅与预览不符。")
    row[request_key] = receipt['request_id']
    row['pdf_revision'] = exb._revision(pdf)
    with path.open('xb') as stream:
        stream.write(pdf)
    if retained is not None and receipt.get('retained_plot'):
        retained[receipt['request_id']] = (row['file'], path)


def _print(plan, selected, unchanged, python):
    rows, books = plan['drawings'], plan['books']
    published, staged, retained = [], [], {}
    with TemporaryDirectory(prefix='caxa-plots-') as temp:
        folder = Path(temp).resolve(strict=True)
        for i, row in enumerate(rows):
            name = row['file']
            data = batch._read_unchanged(selected[name], row['source_revision'])
            path = folder / f'{i}.pdf'
            failure = _stage_page(data, row, path, retained=retained)
            if failure:
                return {**plan, **failure}
            staged.append((path, Path(row['output_path']), row['pdf_revision']))
        _verify(folder, rows, books, python)
        for i, book in enumerate(books):
            path = folder / f'book-{i}.pdf'
            book['pdf_revision'] = exb._revision(path.read_bytes())
            staged.append((path, Path(book['output_path']), book['pdf_revision']))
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
        pending_cleanup = []
        for key, (name, path) in retained.items():
            row = next(item for item in rows if item['file'] == name)
            try:
                native.release_plot_result(key, batch._read_unchanged(selected[name], row['source_revision']), path.read_bytes())
            except (OSError, ValueError):
                pending_cleanup.append(key)
    return {**plan, 'state': 'batch_verified', 'published': True, 'published_files': published,
            'pending_cleanup_request_ids': pending_cleanup,
            'verification': 'native_driver_page_size_orientation_nonblank_and_book_render_match'}


def caxa_batch_print_pdf(folder_path: str, output_folder: str | None = None, recursive: StrictBool = False,
                         files: list[str] | None = None, group_by_paper: StrictBool = True,
                         book_name: str | None = None, preview_id: str | None = None,
                         paper_sizes: list[Literal['A0', 'A1', 'A2', 'A3', 'A4']] | None = None,
                         book_by_paper: StrictBool = False) -> dict:
    """Preview full EXB plots, then repeat identical arguments with preview_id to print via CAXA 2027 CN + CRX 1.5.

    单页标准 A0–A4，自动横竖版，极限图形、自动填满，保留图板线宽颜色。默认源目录/PDF/A3、PDF/A4，
    output_folder 可指定绝对根目录；group_by_paper=false 平放。files 是按顺序的相对路径，子目录需 recursive。
    paper_sizes 可筛选如 ["A3","A4"]，book_by_paper=true 按幅面各合订一本，book_name 另存总册（文件名.pdf）。
    books.pages 从 1 起对应筛选后的 drawings 顺序。只印已保存副本，不覆盖。图板需空闲，期间勿操作。
    先核对路径、图幅、文件列表再确认。结果不明时只查原回执，不要自动重发；原打印已结束时可复用核验过的 PDF。
    """
    root = _folder(Path(folder_path).expanduser())
    output = _folder(root / 'PDF' if output_folder is None else Path(output_folder).expanduser())
    with _desktop_operation():
        plan, selected = _plan(root, output, recursive, files, group_by_paper, book_name, paper_sizes, book_by_paper)
        if selected is None:
            return plan
        key = exb._revision(json.dumps([plan, files], sort_keys=True).encode())
        if preview_id is not None and preview_id != key:
            raise ValueError('图纸、选项或保存路径发生变化，请重新预览。未打印。')

        def unchanged():
            if _selection(root, recursive, files) != selected:
                raise ValueError('图纸列表变化，请重新预览。')
            for row in plan['drawings'] + plan['skipped']:
                batch._read_unchanged(selected[row['file']], row['source_revision'])

        runtime = runtime_status()
        if not runtime['available']:
            return {**plan, 'state': 'batch_blocked', 'reason': runtime['reason']}
        unchanged()
        if preview_id is None:
            return {**plan, 'state': 'preview', 'preview_id': key}
        return _print(plan, selected, unchanged, runtime['executable'])
