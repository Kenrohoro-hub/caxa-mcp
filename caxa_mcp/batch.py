"""Preview a saved EXB set, then publish a new directory of verified copies."""
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any, Literal

from pydantic import StrictBool
from typing_extensions import NotRequired, TypedDict

from . import batch_resume, drawing_set, exb_workflow as exb, native, sheets
from .caxa_controller import _desktop_operation


class BomPatch(TypedDict):
    __pydantic_config__ = {'extra': 'forbid', 'strict': True}
    file_revision: str
    space_name: str
    edits: list[sheets.BomEdit]
    allow_code_change: NotRequired[StrictBool]


class FilePatch(TypedDict, total=False):
    __pydantic_config__ = {'extra': 'forbid', 'strict': True}
    title_fields: dict[str, str]
    frame_fields: dict[str, str]
    role_fields: dict[str, str]
    clear_title_fields: list[str]
    clear_frame_fields: list[str]
    bom: BomPatch


_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DEVICE = re.compile(r'(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])', re.I)


def _validate_name(name):
    if (not name or name != name.rstrip(' .') or _INVALID.search(name)
            or _DEVICE.fullmatch(name.partition('.')[0].rstrip()) or len(name.encode('utf-16-le')) > 510):
        raise ValueError(f'Invalid or reserved Windows name: {name!r}')


def _filename(original, title, ambiguous, naming):
    if naming == 'original':
        name = original
    else:
        if ambiguous:
            raise ValueError('Ambiguous title fields. Check the template before naming.')
        parts = []
        for key in (['number', 'name'] if naming == 'number_name' else ['number']):
            text = re.sub(r'\\[pP]', '-', title.get(key, ''))
            part = _INVALID.sub('-', text).strip(' .')
            if not part.strip(' -'):
                raise ValueError(f'Missing title {key}. No filename fallback.')
            parts.append(part)
        name = '-'.join(parts) + '.exb'
    _validate_name(name)
    return name


def _selection(root, recursive, files):
    paths = {p.relative_to(root).as_posix(): p for p in drawing_set._inventory(root, recursive)}
    if files is None:
        return {name: (p, {}) for name, p in paths.items()}
    selected = {}
    for key, patch in files.items():
        name = key.replace('\\', '/')
        if name not in paths or name in selected:
            raise ValueError(f'Select each exact relative EXB path once: {key!r}')
        if set(patch) - FilePatch.__annotations__.keys():
            raise ValueError('Use only title_fields, frame_fields, role_fields, clear_title_fields, clear_frame_fields or bom.')
        selected[name] = (paths[name], patch)
    if not selected:
        raise ValueError('Select at least one EXB file.')
    return dict(sorted(selected.items()))


def _folders(folder_path, output_folder):
    root, output = Path(folder_path).expanduser(), Path(output_folder).expanduser()
    if not root.is_absolute() or not output.is_absolute():
        raise ValueError('Use absolute input and output folders.')
    root = root.resolve(strict=True)
    _validate_name(output.name)
    output = output.parent.resolve(strict=True) / output.name
    if (root == root.parent or not root.is_dir() or not output.parent.is_dir() or output.is_relative_to(root)):
        raise ValueError('Use a project folder and a new output folder outside the input tree.')
    if output.exists() or output.is_symlink():
        raise FileExistsError(f'Choose a new output folder: {output}')
    return root, output


def _read_unchanged(path, revision):
    if path.resolve(strict=True) != path:
        raise ValueError(f'Redirected source: {path.name}')
    data = exb._read_bytes(path)
    if exb._revision(data) != revision:
        raise ValueError(f'Source changed: {path.name}. Preview again.')
    return data


def _publish_set(output, rows, jobs, unchanged, *, writer=None, report=None, attachments=None, finalize=None,
                 checkpoint=None):
    # Windows directory rename refuses even an empty destination created during verification.
    if os.name != 'nt':
        raise ValueError('Batch publication requires Windows non-replacing directory rename.')
    stage = Path(tempfile.mkdtemp(prefix='.caxa-batch-', dir=output.parent))
    directories = {stage: stage.lstat()}
    created = {}

    def owned_directory(path):
        return path.resolve(strict=True) == path and os.path.samestat(directories[path], path.lstat())

    def stage_path(name):
        relative = Path(name)
        if relative.anchor or not relative.parts or '..' in relative.parts:
            raise ValueError(f'Invalid relative output path: {name!r}')
        parent = stage
        for part in relative.parts:
            _validate_name(part)
        for part in relative.parts[:-1]:
            if not owned_directory(parent):
                raise ValueError('Redirected staging directory.')
            parent = parent / part
            if parent not in directories:
                parent.mkdir()
                directories[parent] = parent.lstat()
        if not owned_directory(parent):
            raise ValueError('Redirected staging directory.')
        return parent / relative.name

    def same_regular_file(path):
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
                not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT and
                os.path.samestat(created[path], info))

    failure = {'state': 'batch_failed', 'published': False}
    try:
        for index, row in enumerate(rows):
            failure['file'] = row['file']
            path, before, payload = jobs[row['file']]
            if path is None and row['source_revision'] is None and before is None and writer and row['changes']:
                data = b''  # A new drawing has no source file; the writer must reopen and verify it.
            else:
                data = _read_unchanged(path, row['source_revision'])
            if checkpoint is not None:
                receipt, data = checkpoint.copy(index, row, data, before, payload)
            elif row['changes']:
                receipt, data = (writer or sheets._fill_verified)(data, before, row['changes'], payload)
            if data is None:
                failure.update(receipt)
                return failure
            if row['changes']:
                row.update(reopened_by_crx=True, request_id=receipt.get('request_id'))
                if receipt.get('links_verified'):
                    row['links_verified'] = True
            target = stage_path(row['output_name'])
            with target.open('xb') as stream:
                created[target] = os.fstat(stream.fileno())
                stream.write(data)
            row['output_revision'] = exb._revision(data)
        failure.pop('file')
        extra = {}

        def attach(name, content, *, manifest=False):
            _validate_name(name)
            if not manifest and Path(name).suffix.lower() not in ('.pdf', '.dxf', '.xlsx'):
                raise ValueError('Unsupported delivery attachment.')
            target = stage_path(name)
            with target.open('xb') as stream:
                created[target] = os.fstat(stream.fileno())
                stream.write(content)
            extra[name] = (len(content), exb._revision(content))

        if finalize is not None:
            # Verify the entire staged set before making any files visible to the caller.
            if not owned_directory(stage):
                raise ValueError('Redirected staging directory.')
            problem = finalize(stage, attach)
            if problem:
                failure.update(problem, published=False)
                return failure
        for name, content in (attachments or {}).items():
            attach(name, content)
        if report is not None:
            attach('changes.json', json.dumps({**report, 'drawings': rows}, ensure_ascii=False, indent=2).encode(),
                   manifest=True)
        unchanged()
        expected = {directory: set() for directory in directories}
        for path in [*directories, *created]:
            if path != stage:
                expected[path.parent].add(path)
        for directory, entries in expected.items():
            if not owned_directory(directory) or set(directory.iterdir()) != entries:
                raise ValueError('Unexpected staging directory contents.')
        for row in rows:
            target = stage / row['output_name']
            if (not same_regular_file(target)
                    or exb._revision(exb._read_bytes(target)) != row['output_revision']):
                raise ValueError(f'Staged copy changed: {target.name}')
        for name, (size, revision) in extra.items():
            target = stage / name
            if (not same_regular_file(target)
                    or target.stat().st_size != size or exb._revision(target.read_bytes()) != revision):
                raise ValueError(f'Staged attachment changed: {name}')
        stage.rename(output)
        stage = None
        return None
    except (ValueError, OSError) as exc:
        failure['reason'] = str(exc)
        return failure
    finally:
        # Do not recursively delete unexpected files, or follow a replaced folder.
        if stage is not None:
            try:
                for directory in directories:
                    if not owned_directory(directory):
                        raise OSError('Redirected staging directory')
                for path in created:
                    if path.exists() and same_regular_file(path):
                        path.unlink()
                for directory in reversed(directories):
                    directory.rmdir()
            except OSError:
                failure['staging_cleanup_pending'] = str(stage)


def _stage_fields(sheet, mark, fields, clears):
    slots = [f for f in sheet['title'] or [] if (f['name'] or '').startswith('阶段标记')]
    names = [f['name'] for f in slots]
    if set(names).intersection(fields) or set(names).intersection(clears):
        raise ValueError('stage_mark 与手工指定的阶段标记字段冲突。')
    if names == ['阶段标记']:
        return {'阶段标记':mark}
    for suffixes in ('ⅠⅡⅢ','123','SAB','SABC'):
        keys = ['阶段标记'+s for s in suffixes]
        if sorted(names) != sorted(keys):
            continue
        if suffixes == 'SABC' and any(f['value'] != '' for f in slots if f['name']==keys[3]):
            raise ValueError('阶段标记C 有内容或不可读，请逐格确认。')
        # The RS250 convention uses the first three slots; never touch its fourth field.
        return dict(zip(keys[:3], [''] * (3-len(mark)) + list(mark)))
    raise ValueError('阶段标记布局缺失、重复或不明确，请逐格指定。')


def _sync_titles_to_bom(rows, jobs, roles, aliases):
    """Plan from the final titles of this exact selection, before any native write."""
    drawings, parts, tables = [], [], {}
    for row in rows:
        name = row['file']
        sheet = jobs[name][1]
        fields = sheet['title'] or []
        if any(c['section'] == 'title' and c['name'].strip() in aliases['number'] for c in row['changes']):
            raise ValueError('联动名称或材料时不能同时改号，请用 caxa_renumber_drawing_set。')
        number = row['title'].get('number')
        keys = [f for f in fields if (f['name'] or '').strip() in aliases['number']]
        if not number or len(keys) != 1 or keys[0]['value'] != number:
            raise ValueError(f'{name}：图号缺失、不唯一或含首尾空白。')
        drawing = dict(file=name, flags=[], **row['title'])
        drawing['updates'] = {c['name']: c['new'] for c in row['changes'] if c['section'] == 'title'}
        drawings.append(drawing)
        table = sheet['bom']
        if not table or not table['rows']:
            if sheet['callouts']:
                raise ValueError(f'{name}：有序号引线但没有可验证的明细行。')
            continue
        drawing_set._read_parts({'tables':[table]}, drawing, parts)
        cols, _ = sheets._columns(table['headers'], table['rows'])
        if drawing.get('table_flags') or not {'code','serial',*roles} <= cols.keys():
            raise ValueError(f'{name}：明细表不完整，或序号、编号、指定列缺失或有歧义。')
        tables[name] = cols
    drawing_set._check(drawings, parts)
    by_name = {d['file']: d for d in drawings}
    if any('duplicate_number' in d['flags'] for d in drawings):
        raise ValueError('选区内存在重复图号，不能联动。')
    edits, targets, skipped = defaultdict(list), {}, defaultdict(int)
    for part in parts:
        name, n = part['file'], part['row']
        if part['match'] != 'matched':
            if part['match'] in ('self_reference','origin_conflict','row_unresolved'):
                raise ValueError(f"{name} 第 {n} 行：{drawing_set._LABELS[part['match']]}。")
            skipped[part['match']] += 1
            continue
        target, = part['candidates']
        targets[name, n] = target
        table, cols = jobs[name][1]['bom'], tables[name]
        cells = table['rows'][n-1]
        if cells[cols['code']] != part['code']:
            raise ValueError(f'{name} 第 {n} 行：明细编号含首尾空白，请先核对。')
        fields = jobs[target][1]['title']
        for role in roles:
            matches = [f for f in fields if (f['name'] or '').strip() in aliases[role]]
            value = by_name[target].get(role)
            if len(matches) != 1 or not value:
                raise ValueError(f'{target}：{role} 字段缺失、为空或不唯一，不能用空值覆盖明细。')
            source = matches[0]
            if value != by_name[target]['updates'].get(source['name'], source['value']):
                raise ValueError(f'{target}：{role} 字段含首尾空白，请先核对。')
            old = cells[cols[role]]
            if old != value:
                edits[name].append(dict(row=n, serial=cells[cols['serial']], column=table['headers'][cols[role]],
                                        old=old, new=value))
    if not targets:
        raise ValueError('选区内没有按标题栏图号唯一匹配的明细引用。')
    for row in rows:
        name = row['file']
        if name not in tables or not (edits[name] or row['changes']):
            continue
        path, sheet, (steps, _) = jobs[name]
        for changes, payload in sheets._bom_steps(sheet, edits[name]):
            for change in changes:
                change['title_source'] = targets[name, change['row']]
            row['changes'].extend(changes)
            steps.append((changes, payload))
            row['action'] = 'edit_bom_and_fields'
        data = _read_unchanged(path, row['source_revision'])
        identity, failure = sheets._code_identity(data, sheet, row['changes'], check_table=True)
        if failure:
            return None, {**failure, 'file': name, 'phase':'verify_links', 'published':False}
        if identity is None or any(e['column'] not in identity[0] for e in edits[name]):
            raise ValueError(f'{name}：无法确认待修改列在图面上可见。')
        jobs[name] = path, sheet, (steps, identity)
    return dict(roles=roles, matched_rows=len(targets), skipped_counts=dict(skipped),
                changed_cells=sum(map(len, edits.values())), parts=parts), None


def caxa_batch_update_titleblocks(folder_path: str, output_folder: str,
                                  title_fields: dict[str, str] | None = None,
                                  frame_fields: dict[str, str] | None = None,
                                  files: dict[str, FilePatch] | None = None,
                                  naming: Literal['number_name', 'number', 'original'] = 'number_name',
                                  recursive: bool = False, source: Literal['auto', 'offline', 'native_file'] = 'auto',
                                  preview_id: str | None = None, clear_title_fields: list[str] | None = None,
                                  clear_frame_fields: list[str] | None = None,
                                  stage_mark: str | None = None, role_fields: dict[str, str] | None = None,
                                  aliases: dict[str, list[str]] | None = None,
                                  sync_bom_from_titles: list[Literal['name','material']] | None = None,
                                  resume: StrictBool = False) -> dict[str, Any]:
    """Preview a saved EXB set. Only repeat identical arguments with preview_id after reviewing every row.

    Use absolute paths and a NEW sibling or separate output folder. Default: all EXBs in one folder.
    files, if given, selects ONLY exact relative paths, e.g. {"A.exb":{},"B.exb":{"title_fields":{"图号":"002"}}}.
    Per-file title_fields/frame_fields override common fields. Default naming is number-name from the final title.
    role_fields 跨模板填写 name、number、material、company、registration（图框登记）。
    可在 files 下逐图指定，aliases 与模板扫描使用相同的精确别名。检查每张图的 resolved_roles。
    批量联动修改图号和明细引用请使用 caxa_renumber_drawing_set。
    sync_bom_from_titles=["name","material"] 用选区内最终标题栏联动装配明细。仅按唯一图号匹配，
    不改编号或序号，不与手工 bom 混用。核对 bom_sync.skipped_counts 和每格 title_source。
    CRX 1.2: list exact names under clear_title_fields/clear_frame_fields globally or per file. Never assign
    blank strings or both fill and clear a field. Unspecified fields are not changed.
    stage_mark accepts 1–3 ASCII uppercase letters/digits. SD fills a single 阶段标记 or writes
    empty/S/D to ⅠⅡⅢ, 123 or SAB slots (optional C must be empty). Review stage_fields before execution.
    For one assembly add files[path].bom with file_revision, space_name and edits from caxa_read_bom
    (native_file). Use allow_code_change=true inside bom for 编号/代号; 序号 stays fixed. No inferred sync.
    All title/frame/BOM edits go into the SAME verified output copy per file. No UI or Excel required.
    auto reads offline for naming only; any field request needs CAXA 2027 + CRX 0.7. No unsaved UI edits,
    sign-off, template replacement, overwrite or partial publication. Unchanged files keep their original bytes.
    resume=true 在确认后保存 EXB 断点。中断后用原参数重新预览和确认，复用已核验副本。
    结果不明时只核对原请求，确认未提交才允许续发。源图或参数改变时须重新预览并另选输出目录。
    """
    return _run_batch(folder_path, output_folder, title_fields, frame_fields, files, naming, recursive, source,
                      preview_id, clear_title=clear_title_fields, clear_frame=clear_frame_fields, stage_mark=stage_mark,
                      role_fields=role_fields, aliases=aliases, sync_bom_from_titles=sync_bom_from_titles, resume=resume)


@_desktop_operation()
def _run_batch(folder_path, output_folder, title_fields, frame_fields, files, naming, recursive, source, preview_id,
               *, workbook=None, clear_title=None, clear_frame=None, stage_mark=None, role_fields=None, aliases=None,
               sync_bom_from_titles=None, resume=False):
    from . import templates
    if stage_mark is not None and not re.fullmatch('[A-Z0-9]{1,3}',stage_mark):
        raise ValueError('stage_mark 仅支持 1–3 个大写英文字母或数字。')
    if naming not in ('number_name', 'number', 'original') or source not in ('auto', 'offline', 'native_file'):
        raise ValueError('Unsupported naming or source mode.')
    root, output = _folders(folder_path, output_folder)
    checkpoint = batch_resume.Checkpoint(output)
    selected = _selection(root, recursive, files)
    role_names = set(role_fields or {})
    for _, patch in selected.values():
        role_names.update(patch.get('role_fields', {}))
    sync = sync_bom_from_titles
    if sync is not None:
        if not sync or len(set(sync)) != len(sync) or not set(sync) <= {'name','material'}:
            raise ValueError('联动项仅支持不重复的 name、material。')
        if any('bom' in p for _,p in selected.values()):
            raise ValueError('自动联动不能和手工 bom 同时使用。')
    if aliases and not role_names and not sync:
        raise ValueError('aliases 需配合 role_fields 使用。')
    names_by_role = templates._aliases(aliases)
    if not role_names <= names_by_role.keys():
        raise ValueError(f'未知字段角色：{sorted(role_names - names_by_role.keys())}')
    edit = bool(sync or role_names or stage_mark or title_fields or frame_fields or clear_title or clear_frame
                or any('bom' in p or any(p.values()) for _, p in selected.values()))
    if edit and source == 'offline':
        raise ValueError('Changing EXB fields requires native_file, not offline.')
    mode = ('native_file' if edit else 'offline') if source == 'auto' else source
    rows, jobs, names = [], {}, defaultdict(list)
    for name, (path, patch) in selected.items():
        row = {'file': name, 'changes': [], 'issues': []}
        rows.append(row)
        try:
            if mode == 'offline':
                before = sheets._snapshot(str(path), None, mode)
                row.update(source_revision=before['revision'], reader_complete=before['reader_complete'])
                title, ambiguous = drawing_set._title(before)
                payload = None
            else:
                data = exb._read_bytes(path)
                ct = (clear_title or []) + patch.get('clear_title_fields', [])
                cf = (clear_frame or []) + patch.get('clear_frame_fields', [])
                row['source_revision'] = exb._revision(data)
                bom = patch.get('bom')
                if 'bom' in patch and (not isinstance(bom, dict) or not bom.get('edits') or not bom.get('space_name')
                                       or set(bom) - BomPatch.__annotations__.keys()
                                       or bom.get('file_revision') != row['source_revision']):
                    raise ValueError('Require matching file_revision, space_name and BOM edits from native_file.')
                before = sheets._inspect_for_edit(data, bom['edits'] if bom else ([] if sync else None),
                                                  ct or bool(stage_mark), cf)
                if before['state'] != 'sheet_read':
                    return {**before, 'file': name, 'phase': 'inspect', 'published': False, 'scan_complete': False}
                title_patch = {**(title_fields or {}), **patch.get('title_fields', {})}
                frame_patch = {**(frame_fields or {}), **patch.get('frame_fields', {})}
                roles = {**(role_fields or {}), **patch.get('role_fields', {})}
                if roles:
                    row['resolved_roles'] = templates.resolve_edits(before, roles, names_by_role, title_patch, frame_patch)
                if stage_mark:
                    stage = _stage_fields(before,stage_mark,title_patch,ct)
                    row['stage_fields'] = stage
                    title_patch.update({k:v for k,v in stage.items() if v})
                    ct.extend(k for k,v in stage.items() if not v)
                field_step = sheets._field_request(before, before['space_name'], title_patch, frame_patch, ct, cf)
                steps = [field_step]
                if bom:
                    steps.append(sheets._bom_request(before, bom['space_name'], bom['edits'],
                                                     allow_code_change=bom.get('allow_code_change', False)))
                changes = [c for chunk, _ in steps for c in chunk]
                identity, error = sheets._code_identity(data, before, changes)
                if error:
                    return {**error, 'file': name, 'scan_complete': False}
                payload = (steps, identity)
                if workbook is not None:
                    workbook.check_row(name, row['source_revision'], before['space_name'], changes)
                row['changes'] = changes
                updates = {c['name']: c['new'] for c in changes if c['section'] == 'title'}
                fields = [{**f, 'value': updates.get(f['name'], f['value'])} for f in before['title'] or []]
                title, ambiguous = drawing_set._title({'title': [{'fields': fields}]}, names_by_role)
            row.update(space_name=before['space_name'], title=title,
                       action=('edit_bom_and_fields' if any(c['section'] == 'bom' for c in row['changes'])
                               else 'fill_copy' if row['changes'] else 'byte_copy'))
            row['output_name'] = _filename(path.name, title, ambiguous, naming)
            names[row['output_name'].casefold()].append(row)
            jobs[name] = (path, before if row['changes'] or sync else None, payload)
        except (OSError, ValueError) as exc:
            row['issues'].append(str(exc)[:400])
    for group in names.values():
        if len(group) > 1:
            for row in group:
                row['issues'].append('Duplicate output filename in this batch.')
    plan = {'folder_path': str(root), 'output_folder': str(output), 'recursive': recursive, 'source': mode,
            'naming': naming, 'file_count': len(rows), 'drawings': rows, 'scan_complete': True,
            'input_scope': 'saved_file_only_not_unsaved_edits', 'published': False}
    if workbook is not None:
        plan.update(workbook_path=str(workbook.path), workbook_revision=workbook.revision)
    blocked = sum(bool(row['issues']) for row in rows)
    if blocked:
        return {**plan, 'state': 'batch_blocked', 'blocked_count': blocked}

    finalize = None
    if sync:
        from . import renumber
        try:
            summary, failure = _sync_titles_to_bom(rows, jobs, sync, names_by_role)
        except (OSError, ValueError) as exc:
            return {**plan, 'state': 'batch_blocked', 'phase': 'sync_bom_from_titles', 'reason': str(exc)[:400]}
        if failure:
            return failure
        parts = summary.pop('parts')
        plan['bom_sync'] = summary

        def finalize(stage, attach):
            return renumber._verify_set(stage, rows, jobs, {'parts':parts}, title_aliases=names_by_role)

    def unchanged():
        if (root.resolve(strict=True) != root or output.parent.resolve(strict=True) != output.parent
                or _selection(root, recursive, files).keys() != selected.keys()):
            raise ValueError('Drawing set or output parent changed. Preview again.')
        for row in rows:
            _read_unchanged(jobs[row['file']][0], row['source_revision'])
        if workbook is not None:
            workbook.check_unchanged()

    requested = [plan, source, title_fields, frame_fields, files, clear_title, clear_frame]
    if role_names or sync:
        requested.extend([role_fields, aliases])
    key = exb._revision(json.dumps(requested, sort_keys=True).encode())
    if preview_id is not None and preview_id != key:
        raise ValueError('Drawing set, output or requested fields changed. Preview again. No output published.')
    checkpoint.check(key)
    unchanged()
    if preview_id is None:
        return {**plan, **checkpoint.summary(), 'state': 'preview', 'preview_id': key}
    checkpoint = checkpoint if checkpoint.state is not None or resume and any(r['changes'] for r in rows) else None
    if checkpoint:
        checkpoint.begin(key)
    failure = _publish_set(output, rows, jobs, unchanged, writer=sheets._write_verified, finalize=finalize,
                           checkpoint=checkpoint)
    if failure:
        return {**failure, **(checkpoint.summary() if checkpoint else {}), 'phase': 'publish', 'published': False}
    if sync:
        plan['bom_sync']['references_verified'] = True
    return {**plan, **_finish_checkpoint(checkpoint), 'state': 'batch_verified', 'published': True,
            'filled_count': sum(bool(row['changes']) for row in rows),
            'verification_scope': 'unchanged_bytes_or_reopened_sheet_fields_scale_bom_and_callouts_not_geometry_or_rendering'}


def _finish_checkpoint(checkpoint):
    if checkpoint:
        try:
            checkpoint.finish()
        except (OSError, ValueError):
            return {'cleanup_pending': str(checkpoint.path)}
    return {}
