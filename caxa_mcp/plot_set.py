"""Checkpointed, immutable plot sets; all reuse is verified on disk and re-rendered."""
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from typing import Literal

import pywintypes
import win32con
import win32event
from pydantic import StrictBool, StrictInt

from . import batch, exb_workflow as exb, native, plot_pdf as plot
from .caxa_controller import _desktop_operation


def _data(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()


def _read(path, limit=128*1024*1024):
    if (not path.is_absolute() or path.resolve(strict=True) != path or not path.is_file()
            or path.stat().st_nlink != 1 or path.stat().st_size > limit):
        raise ValueError(f'不是可核对的独立文件或超过大小限制：{path.name}')
    with path.open('rb') as f:
        data = f.read(limit+1)
    if len(data) > limit:
        raise ValueError('文件过大。')
    return data


def _write(path, data):
    plot._folder(path.parent).mkdir(parents=True,exist_ok=True)
    exb._publish(data, path, lambda: plot._available(path))
    if _read(path, max(len(data),1)) != data:
        raise ValueError('文件写入后发生变化。')


def _previous(base):
    if base is None:
        return {},None,False
    root = plot._folder(Path(base))
    raw = _read(root/'plots.json', 4*1024*1024)
    report = json.loads(raw)
    if not isinstance(report,dict) or report.get('format') != 'caxa-plots-1' or not isinstance(report.get('drawings'),list):
        raise ValueError('需要上次完整出图目录，包含 plots.json。')
    group = report.get('settings', {}).get('group_by_paper')
    if type(group) is not bool:
        raise ValueError('上次出图清单缺少有效的分目录设置。')
    rows = {}
    for row in report['drawings']:
        if not isinstance(row,dict) or not isinstance(row.get('file'),str) or row['file'] in rows:
            raise ValueError('上次出图清单无效或文件重复。')
        rows[row['file']] = row
    return rows,exb._revision(raw),group


def _pending(job):
    if not job.exists():
        return {}
    plot._folder(job)
    pending={}
    for n in range(128):
        marker=job/f'{n}.pending'
        if not marker.exists() or (job/f'{n}.json').exists():
            continue
        key=native._key(_read(marker,64).decode('ascii'))
        receipt=native.caxa_native_status(key)
        if receipt.get('request_id')!=key or not (native.plot_not_submitted(receipt) or receipt['state']=='sheet_read'):
            return dict(state='receipt_required',page=n+1,request_id=key,receipt=receipt,
                        next_action='query_original_receipt_only',published=False)
        pending[n]=receipt
    return pending


def _release_native(row, original, pdf):
    native.release_plot_result(row['request_id'], original, pdf, resume_cleanup=row.get('action')=='resume')


def _recover(receipt, row, original):
    if any(row[k] != v for k, v in plot._paper(receipt).items()):
        raise ValueError('原回执打印图幅与预览不符。')
    return native.read_plot_result(receipt, original)


def _resume(job, plan_id, rows, pending, selected):
    if not job.exists():
        return
    if _read(job/'job.json',4096) != _data({'plan':plan_id}):
        raise ValueError('目标目录已有另一组断点。请核对原任务，禁止用新参数覆盖。')
    for n,row in enumerate(rows):
        record = job/f'{n}.json'
        if record.exists():
            result = json.loads(_read(record,4096))
            if (result['source_revision'] != row['source_revision'] or result['file'] != row['file'] or
                    _read(job/f'{n}.pending',64)!=native._key(result['request_id']).encode('ascii')):
                raise ValueError('断点记录不是当前图纸。')
            if result['pdf_revision'] != exb._revision(_read(job/f'{n}.pdf')):
                raise ValueError('断点 PDF 已发生变化。')
            row.update(action='resume',pdf_revision=result['pdf_revision'],request_id=result['request_id'])
        elif n in pending:
            receipt=pending[n]
            if native.plot_not_submitted(receipt):
                row['retry_unsubmitted']=receipt['request_id']
            else:
                data=_recover(receipt,row,batch._read_unchanged(selected[row['file']],row['source_revision']))
                row.update(action='recover',pdf_revision=exb._revision(data),request_id=receipt['request_id'])


def _checkpoint(row):
    return _data({k:row[k] for k in ('file','source_revision','request_id','pdf_revision')})


def _job_folder(output):
    return output.with_name('.caxa-plot-'+exb._revision(str(output).casefold().encode())[:24])


def _pause_name(root, output, key):
    # A new native request ID makes a delayed signal harmless on the next page or resumed run.
    identity = [str(root).casefold(), str(output).casefold(), native._key(key)]
    return 'Local\\CAXA-MCP-PlotPause-' + exb._revision(_data(identity))


def _request_pause(folder_path, output_folder, request_id):
    """Signal only a live page in this Windows session. Never wait on the desktop lock."""
    key = native._key(request_id)
    root = plot._folder(Path(folder_path).expanduser()).resolve(strict=True)
    output = plot._folder(Path(output_folder).expanduser())
    output = output.parent.resolve(strict=True) / output.name
    try:
        signal = win32event.OpenEvent(win32con.EVENT_MODIFY_STATE, False, _pause_name(root, output, key))
    except pywintypes.error as exc:
        if exc.winerror != 2:
            raise
        return dict(state='page_not_active', request_id=key, next_action='check_progress')
    try:
        win32event.SetEvent(signal)
    finally:
        signal.Close()
    return dict(state='pause_requested', request_id=key, next_action='check_publisher_result')


def _stage_active_page(root, output, marker, src, row, target):
    signal = None

    def before_plot(key):
        nonlocal signal
        signal = win32event.CreateEvent(None, True, False, _pause_name(root, output, key))
        _write(marker, key.encode('ascii'))

    try:
        failure = plot._stage_page(src, row, target, before_plot=before_plot)
        pause = signal is not None and win32event.WaitForSingleObject(signal, 0) == win32event.WAIT_OBJECT_0
        return failure, pause
    finally:
        if signal is not None:
            signal.Close()


def plot_progress(output_folder):
    """Read a snapshot without acquiring the printer mutex or contacting the driver."""
    output = plot._folder(Path(output_folder).expanduser())
    job = _job_folder(output)
    if output.exists():
        if not (output/'plots.json').exists():
            return dict(state='no_manifest')
        rows, revision, _ = _previous(output)
        return dict(state='manifest_found', page_count=len(rows), manifest_revision=revision,
                    pdfs_verified=False, checkpoint_folder_present=job.exists())
    if not job.exists():
        return dict(state='no_checkpoint')
    plot._folder(job)
    try:
        journal = _read(job/'job.json',4096)
        header = json.loads(journal)
        plan = header.get('plan') if isinstance(header,dict) else None
        if not isinstance(plan,str) or not re.fullmatch('[0-9a-f]{64}',plan):
            raise ValueError('无效的出图断点。')
        pages, pending = [], []
        for i in range(128):
            marker = job/f'{i}.pending'
            if not marker.exists():
                continue
            key = native._key(_read(marker,64).decode('ascii'))
            record = job/f'{i}.json'
            if record.exists():
                row = json.loads(_read(record,4096))
                if not isinstance(row,dict) or row.get('request_id') != key or not (job/f'{i}.pdf').is_file():
                    raise ValueError('断点材料不完整，请按原参数重新预览核验。')
                pages.append(i+1)
            else:
                pending.append(dict(page=i+1,request_id=key))
        if output.exists() or journal != _read(job/'job.json',4096):
            return dict(state='refresh_required')
    except FileNotFoundError:
        return dict(state='refresh_required')
    return dict(state='checkpoint_snapshot',checkpoint_pages=pages,checkpoint_count=len(pages),
                pending=pending,pdfs_verified=False)


def _remove_owned(path, expected):
    if _read(path,len(expected))!=expected:
        raise ValueError('断点文件已改变，保留现场。')
    path.unlink()


def _relative(row,group):
    # Never follow a path supplied by an old manifest.
    return (Path(row['paper']) if group else Path()) / Path(row['file']).with_suffix('.pdf').name


def _reuse(base, row, group):
    data = _read(Path(base)/_relative(row,group))
    if exb._revision(data) != row['pdf_revision']:
        raise ValueError('上次 PDF 内容已变化，不能复用。')
    return data


def _natural(s):
    return [int(x) if i%2 else x.casefold() for i,x in enumerate(re.split('([0-9]+)',s))]


def caxa_publish_plot_set(folder_path: str, output_folder: str, previous_folder: str | None = None,
                          files: list[str] | None = None, recursive: StrictBool = False,
                          group_by_paper: StrictBool = True, book_by_paper: StrictBool = True,
                          book_name: str | None = '全套图纸.pdf', changes_book: StrictBool = True,
                          order: Literal['natural','input','number','assembly'] = 'natural',
                          root_number: str | None = None, preview_id: str | None = None,
                          max_prints: StrictInt | None = None, pause_after_request_id: str | None = None) -> dict:
    """增量打印并发布到全新目录。previous_folder 指向本工具前次完整结果；缺页补印，旧图册不覆盖。

    默认文件名自然排序、按幅面分组分册、总册和变更册。input 沿用 files 顺序；number 按原生图号；
    assembly 需给 root_number，仅取根装配可确认的引用，缺件须先处理。预览后原参数加 preview_id。
    中断后先原参数重新预览，复用已核验断点，回执未知只查询。需空闲的中文图板与配套 CRX。
    max_prints 限制本轮新打印页数，复用页不占额度。paused 表示已保留断点且未发布；
    继续时重新预览并确认，可调整额度。仅 batch_verified 表示全套交付完成。
    另一个客户端可仅传相同的输入和输出目录及 pause_after_request_id（从状态 pending 取）。
    只向当前页请求暂停，不会取消已提交的打印。pause_requested 不等于已暂停，以原调用结果为准。
    """
    if pause_after_request_id is not None:
        if (any(v is not None for v in (previous_folder, files, root_number, preview_id, max_prints))
                or recursive or not group_by_paper or not book_by_paper or not changes_book
                or book_name != '全套图纸.pdf' or order != 'natural'):
            raise ValueError('请求暂停只传原输入目录、输出目录和 pause_after_request_id。')
        return _request_pause(folder_path, output_folder, pause_after_request_id)
    if max_prints is not None and (type(max_prints) is not int or not 1 <= max_prints <= 128):
        raise ValueError('max_prints 应为 1 到 128 的整数。')
    root, output = batch._folders(folder_path,output_folder)
    plot._folder(output)
    job = _job_folder(output)
    with _desktop_operation():
        pending = _pending(job)
        if 'state' in pending:
            return dict(pending,checkpoint_folder=str(job))
        requested_files = files
        if order in ('number','assembly'):
            from . import drawing_set, engineering
            scan = drawing_set._scan(root,recursive,'native_file')
            if not scan['scan_complete']:
                return scan
            if order == 'assembly':
                if files is not None or not root_number:
                    raise ValueError('装配顺序请指定根图号，不可同时指定 files。')
                names, issues = engineering.assembly_order(scan,root_number)
                if issues:
                    return dict(state='assembly_unresolved',issues=issues,published=False)
                files = [Path(name).as_posix() for name in names]
            else:
                numbers = {Path(d['file']).as_posix(): d['number'] for d in scan['drawings'] if d.get('number')
                           and not {'ambiguous_title','duplicate_number'}.intersection(d['flags'])}
                names = plot._selection(root,recursive,files)
                if not names.keys() <= numbers.keys():
                    raise ValueError('图号不唯一或不可读，不能按图号排序。')
                files = sorted(names,key=lambda name:_natural(numbers[name]))
            drawing_set._unchanged(root,recursive,scan,verify_content=True)
        elif order == 'natural':
            files = sorted(plot._selection(root,recursive,files),key=_natural)
        elif order != 'input':
            raise ValueError('不支持的顺序。')
        plan, selected = plot._plan(root,output,recursive,files,group_by_paper,book_name,None,book_by_paper,checkpointed=True)
        if selected is None:
            return plan
        rows, books = plan['drawings'],plan['books']
        runtime = plot.runtime_status()
        if not runtime['available']:
            return dict(state='batch_blocked',reason=runtime['reason'],published=False)
        old, prior, previous_group = _previous(previous_folder)
        settings = {k:plan[k] for k in ('driver','output_graphics','mapping','group_by_paper')}
        settings['profile'] = '2027-cn-extents-fit-v1'
        # Keep the v1 manifest format, but match the old directory layout independently.
        previous_settings = dict(settings, group_by_paper=previous_group)
        dirty = []
        for i,row in enumerate(rows):
            row['identity'] = exb._revision(_data([settings,row['source_revision'],row['paper_mm'],row['orientation']]))
            prev = old.get(row['file'])
            expected = exb._revision(_data([previous_settings,row['source_revision'],row['paper_mm'],row['orientation']]))
            if prev and prev.get('identity') == expected and prev.get('source_revision') == row['source_revision']:
                row['pdf_revision'] = prev['pdf_revision']
                try:
                    _reuse(previous_folder,row,previous_group)
                    row['action'] = 'reuse'
                except FileNotFoundError:
                    row.pop('pdf_revision')
                    row['action'] = 'replace_missing'
            else:
                row['action'] = 'changed' if prev else 'added'
                dirty.append(i+1)
        # Only a full scan can establish absence. A nonrecursive scan cannot see subfolders.
        omitted = old.keys()-selected.keys()
        removed = sorted(name for name in omitted if requested_files is None and order != 'assembly'
                         and (recursive or '/' not in name))
        if omitted.difference(removed):
            plan['out_of_scope'] = sorted(omitted.difference(removed))
        plan.update(removed=removed,previous_revision=prior,order=order,root_number=root_number,
                    changes_book=changes_book,previous_folder=previous_folder,changed_pages=dirty,
                    selection_scope='assembly' if order == 'assembly' else 'folder' if requested_files is None else 'explicit')
        if changes_book and dirty and prior:
            target = output/'本次变更图纸.pdf'
            if any(Path(r['output_path'])==target for r in rows+books):
                raise ValueError('变更册文件名冲突。')
            books.append(dict(paper=None,output_path=str(target),pages=dirty))
        plan_id = exb._revision(_data(plan))
        if job.exists() and _read(job/'job.json',4096) != _data({'plan':plan_id}):
            # Reconstruct the old plan only for an exact match with a pre-upgrade journal.
            legacy = dict(plan, removed=sorted(omitted))
            legacy.pop('out_of_scope',None)
            if prior and previous_group != group_by_paper:
                legacy['drawings'] = [dict(r) for r in rows]
                for r in legacy['drawings']:
                    r.pop('pdf_revision',None)
                    r['action'] = 'changed' if r['file'] in old else 'added'
                legacy['changed_pages'] = list(range(1,len(rows)+1))
                if changes_book:
                    legacy['books'] = books[:-1] if dirty else list(books)
                    legacy['books'].append(dict(paper=None,output_path=str(output/'本次变更图纸.pdf'),
                                                pages=legacy['changed_pages']))
            plan_id = exb._revision(_data(legacy))
        _resume(job,plan_id,rows,pending,selected)
        # The limit binds this confirmation, not the durable job across calls.
        if max_prints is not None:
            plan['max_prints'] = max_prints
        key = exb._revision(_data(plan))
        count = sum(row['action'] not in ('reuse','resume','recover') for row in rows)
        plan.update(checkpoint_folder=str(job),print_count=count,reuse_count=len(rows)-count)
        def unchanged():
            scope = files if order == 'assembly' else requested_files
            if _previous(previous_folder)[1] != prior or plot._selection(root,recursive,scope) != selected:
                raise ValueError('图纸或上次清单发生变化。')
            for row in rows:
                batch._read_unchanged(selected[row['file']],row['source_revision'])
            if order in ('number','assembly'):
                drawing_set._unchanged(root,recursive,scan,verify_content=True)
        unchanged()
        if preview_id is None:
            return dict(plan,state='preview',preview_id=key)
        if preview_id != key:
            raise ValueError('预览已过期，请重新检查任务和断点。')
        if not job.exists():
            job.mkdir()
            _write(job/'job.json',_data({'plan':plan_id}))
        with TemporaryDirectory(prefix='caxa-plots-') as tmp:
            temp = Path(tmp).resolve(strict=True)
            printed = 0
            for i,row in enumerate(rows):
                pause = False
                target = temp/f'{i}.pdf'
                if row['action']=='resume':
                    data = _read(job/target.name)
                elif row['action']=='recover':
                    data=_recover(pending[i],row,batch._read_unchanged(selected[row['file']],row['source_revision']))
                elif row['action']=='reuse':
                    data = _reuse(previous_folder,row,previous_group)
                else:
                    if max_prints is not None and printed >= max_prints:
                        unchanged()
                        return dict(plan,state='paused',published=False,completed_pages=i,
                                    printed_this_run=printed,remaining_prints=count-printed,
                                    next_file=row['file'],next_action='preview_again')
                    src = batch._read_unchanged(selected[row['file']],row['source_revision'])
                    marker = job/f'{i}.pending'
                    if 'retry_unsubmitted' in row:
                        _remove_owned(marker,row['retry_unsubmitted'].encode('ascii'))
                    failure, pause = _stage_active_page(root,output,marker,src,row,target)
                    if failure:
                        if native.plot_not_submitted(failure['receipt']) and marker.is_file() and failure['receipt'].get('request_id'):
                            _remove_owned(marker,native._key(failure['receipt']['request_id']).encode('ascii'))
                        return {**plan,**failure,'completed_pages':i,'printed_this_run':printed}
                    data = _read(target)
                    printed += 1
                if exb._revision(data) != row['pdf_revision']:
                    raise ValueError('断点或源 PDF 内容变化。')
                if not target.exists():
                    _write(target,data)
                if row['action'] not in ('reuse','resume'):
                    # Verify one immutable checkpoint before proceeding to the next driver request.
                    with TemporaryDirectory(prefix='caxa-page-') as one:
                        folder = Path(one).resolve(strict=True)
                        _write(folder/'0.pdf',data)
                        plot._verify(folder,[row],[],runtime['executable'])
                    if not (job/target.name).exists():
                        _write(job/target.name,data)
                    elif _read(job/target.name)!=data:
                        raise ValueError('断点中存在不同版本的页面。')
                    _write(job/f'{i}.json',_checkpoint(row))
                if row['action'] != 'reuse':
                    # A client can exit after committing the checkpoint but before releasing its print marker.
                    try:
                        original = batch._read_unchanged(selected[row['file']],row['source_revision'])
                        if row['action'] == 'resume':
                            marker = native._print_marker(original)
                            if not marker.exists():
                                continue
                            if marker.resolve(strict=True) != marker or marker.stat().st_nlink != 1 or marker.stat().st_size > 64:
                                raise ValueError('打印标记异常，保留现场。')
                            _, key, checkpointed = native._read_print_marker(marker)
                            if not checkpointed or key != row['request_id']:
                                continue
                        _release_native(row,original,data)
                    except (OSError,ValueError):
                        row['native_cleanup_pending']=row['request_id']
                if pause:
                    unchanged()
                    return dict(plan,state='paused',published=False,completed_pages=i+1,
                                printed_this_run=printed,remaining_prints=count-printed,
                                pause_after_request_id=row['request_id'],
                                next_file=rows[i+1]['file'] if i+1 < len(rows) else None,
                                next_action='preview_again')
            plot._verify(temp,rows,books,runtime['executable'])
            for i,book in enumerate(books):
                book['pdf_revision'] = exb._revision((temp/f'book-{i}.pdf').read_bytes())
            unchanged()
            # Publish by one non-replacing Windows rename. The journal never becomes a deliverable.
            with TemporaryDirectory(dir=output.parent,prefix='.caxa-release-') as stage:
                folder = Path(stage)/'release'
                for items, prefix in ((rows,''),(books,'book-')):
                    for i,item in enumerate(items):
                        data = (temp/f'{prefix}{i}.pdf').read_bytes()
                        if exb._revision(data)!=item['pdf_revision']:
                            raise ValueError('临时 PDF 已变化。')
                        _write(folder/Path(item['output_path']).relative_to(output),data)
                _write(folder/'plots.json',_data(dict(format='caxa-plots-1',settings=settings,drawings=rows,books=books,
                                                      removed=removed,out_of_scope=plan.get('out_of_scope',[]),
                                                      selection_scope=plan['selection_scope'],changed_pages=dirty)))
                unchanged()
                plot._available(output)
                folder.rename(output)
        # Remove only this plan's regular checkpoint files, never unrecognized contents.
        try:
            plot._folder(job)
            for i,row in enumerate(rows):
                if row['action']=='reuse':
                    if 'retry_unsubmitted' in row:
                        _remove_owned(job/f'{i}.pending',row['retry_unsubmitted'].encode('ascii'))
                    continue
                record=job/f'{i}.json'
                if _read(record,4096)!=_checkpoint(row):
                    raise ValueError('断点已变化。')
                page=job/f'{i}.pdf'
                if exb._revision(_read(page))!=row['pdf_revision']:
                    raise ValueError('断点页已变化。')
                _remove_owned(job/f'{i}.pending',row['request_id'].encode('ascii'))
                page.unlink()
                _remove_owned(record,_checkpoint(row))
            _remove_owned(job/'job.json',_data({'plan':plan_id}))
            job.rmdir()
            plan.pop('checkpoint_folder')
        except (ValueError,OSError):
            plan['cleanup_pending']=str(job)
        return dict(plan,state='batch_verified',published=True,manifest=str(output/'plots.json'),
                    completed_pages=len(rows),printed_this_run=printed,remaining_prints=0)


def caxa_review_pdf(file_path: str, compare_path: str | None = None, pages: list[int] | None = None,
                    ignore_regions: list[list[float]] | None = None, output_folder: str | None = None) -> dict:
    """离线审查 PDF 或叠图：旧红新绿，一次选 1–32 页（默认第 1 页）。比例/定位不可靠仅并排。

    ignore_regions 仅用于对比，归一化左上原点 [左,上,右,下]。可输出至全新目录 PNG；不判断工程语义。
    检查空白、缩小、裁边、孤点、图框疑点。未识别图框不代表缺失。不改 PDF。
    """
    pages = [1] if pages is None else pages
    if not 1<=len(pages)<=32 or len(set(pages))!=len(pages) or not all(type(i) is int and i>0 for i in pages):
        raise ValueError('选择 1–32 个不同的正整数页码。')
    regions = ignore_regions or []
    if (regions and not compare_path or len(regions)>16 or any(len(r)!=4 or not (0<=r[0]<r[2]<=1 and 0<=r[1]<r[3]<=1) for r in regions)):
        raise ValueError('仅叠图接受最多 16 个有效矩形。')
    output = plot._folder(Path(output_folder)) if output_folder else None
    if output:
        plot._available(output)
        if not output.parent.is_dir():
            raise ValueError('输出父目录不存在。')
    runtime=plot.runtime_status()
    if not runtime['available']:
        raise ValueError(runtime['reason'])
    paths = [Path(file_path)] + ([Path(compare_path)] if compare_path else [])
    if any(p.suffix.lower()!='.pdf' for p in paths):
        raise ValueError('请指定 PDF 文件。')
    payload = dict(pages=pages,compare=bool(compare_path),ignore_regions=regions,export=bool(output))
    with TemporaryDirectory(dir=output.parent if output else None) as tmp:
        root=Path(tmp).resolve(strict=True)
        raw = [_read(p) for p in paths]
        for name,data in zip(('before','after'),raw):
            _write(root/(name+'.pdf'),data)
        proc=subprocess.run([runtime['executable'],'-B','-I','-X','utf8',str(Path(__file__).with_name('plot_verify.py'))],
                            cwd=root,input=_data(payload),capture_output=True,timeout=30+10*len(pages),
                            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if proc.returncode:
            raise ValueError('PDF 渲染失败。')
        result=json.loads(proc.stdout)
        if 'error' in result or len(result.get('pages',[]))!=len(pages):
            raise ValueError(result.get('error','页码或页面数量不符。'))
        if any(_read(p)!=data for p,data in zip(paths,raw)):
            raise ValueError('输入 PDF 已改变。')
        if output:
            folder=root/'review'
            folder.mkdir()
            for i in pages:
                name=f'page-{i}.png'
                (root/name).rename(folder/name)
            plot._available(output)
            folder.rename(output)
        return dict(result,state='pdf_reviewed',published=bool(output),output_folder=output_folder,
                    revisions=[exb._revision(d) for d in raw],ignored_regions=regions,visual_only=True)
