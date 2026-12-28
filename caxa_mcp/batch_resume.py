"""Durable checkpoints for confirmed batches of detached EXB copies."""
import json
import os
from pathlib import Path
import tempfile

from . import exb_workflow as exb, native, sheets


def _identity(row):
    return {k: row[k] for k in ('file', 'source_revision', 'output_name')}


def _not_started(receipt):
    return (receipt.get('execution') == 'not_started'
            or receipt.get('state') in ('not_started', 'bad_request'))


class Checkpoint:
    def __init__(self, output):
        from . import plot_set

        self.path = output.with_name('.caxa-exb-' + exb._revision(str(output).casefold().encode())[:24])
        self.record = self.path / 'job.json'
        self._read = plot_set._read
        self._write = plot_set._write
        self.state = None
        self.receipt = None
        if self.path.exists() or self.path.is_symlink():
            self._directory = self.path.lstat()
            self._check_directory()
            self._record_data = self._read(self.record, 16 * 1024 * 1024)
            self.state = json.loads(self._record_data)
            if self.state.get('format') != 'caxa-exb-batch-1':
                raise ValueError('无法识别 EXB 批处理断点，保留现场。')
            # Native receipts are bounded. Query before inspecting any other drawing.
            pending = self.state['pending']
            if pending and pending['request_id'] and type(pending['pid']) is int:
                key = native._key(pending['request_id'])
                receipt = native.caxa_native_status(key)
                if (receipt.get('plugin_connected') is True and receipt.get('request_id') == key
                        and pending.get('session_id') and receipt.get('session_id') == pending['session_id']
                        and receipt.get('pid') == pending['pid']):
                    self.receipt = receipt

    def _check_directory(self):
        if (self.path.resolve(strict=True) != self.path or not self.path.is_dir()
                or not os.path.samestat(self._directory, self.path.lstat())):
            raise ValueError('EXB 批处理断点目录发生变化，保留现场。')

    def check(self, plan):
        if self.state is not None and self.state['plan'] != plan:
            raise ValueError('源图或参数已变化。请重新预览并使用新的输出目录，保留原断点。')

    def summary(self):
        if self.state is None:
            return {}
        result = dict(checkpoint_folder=str(self.path), completed_files=len(self.state['done']))
        pending = self.state['pending']
        if pending:
            result['pending_request'] = dict(file=pending['row']['file'], request_id=pending['request_id'],
                                             state=self.receipt['state'] if self.receipt else 'outcome_unknown')
        return result

    def begin(self, plan):
        self.check(plan)
        if self.state is None:
            self.path.mkdir()
            self._directory = self.path.lstat()
            self.state = dict(format='caxa-exb-batch-1', plan=plan, done=[], steps=[], pending=None)
            self._save(initial=True)

    def _save(self, *, initial=False):
        self._check_directory()
        data = json.dumps(self.state, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
        if initial:
            self._write(self.record, data)
        else:
            fd, name = tempfile.mkstemp(prefix='.job-', dir=self.path)
            temporary = Path(name)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                self._check_directory()
                if self._read(self.record, 16 * 1024 * 1024) != self._record_data:
                    raise ValueError('EXB 批处理断点记录发生变化，保留现场。')
                os.replace(temporary, self.record)
            finally:
                temporary.unlink(missing_ok=True)
        self._record_data = data

    def _image(self, index, step):
        return self.path / f'{index}-{step}.exb'

    def _load_image(self, index, steps):
        self._check_directory()
        data = self._read(self._image(index, len(steps)))
        if exb._revision(data) != steps[-1]['revision']:
            raise ValueError('EXB 断点副本内容已变化。')
        return data

    def _commit_step(self, index, receipt, data):
        self._check_directory()
        steps = self.state['steps']
        image = self._image(index, len(steps) + 1)
        if image.exists() or image.is_symlink():
            if self._read(image) != data:
                raise ValueError('已有不同内容的 EXB 断点副本，保留现场。')
        else:
            self._write(image, data)
        steps.append(dict(revision=exb._revision(data), request_id=receipt.get('request_id')))
        self.state['pending'] = None
        self._save()

    def _check_pending(self, row, step, data):
        pending = self.state['pending']
        if pending and (pending['row'] != _identity(row) or pending['step'] != step
                        or pending['input_revision'] != exb._revision(data)):
            raise ValueError('原请求与当前图纸或步骤不符，保留现场。')
        return pending

    def _recover(self, receipt, data, before, changes):
        key = native._key(receipt['request_id'])
        folder = Path(native.win32api.GetTempPath()).resolve(strict=True) / ('caxa-sheet-' + key)
        source, target = folder / 'input.exb', folder / 'saved' / 'result.exb'
        if not native._same_path(receipt.get('document_path'), target) or self._read(source) != data:
            raise ValueError('原回执与 EXB 暂存文件不符，保留现场。')
        saved = self._read(target)
        if not saved or saved == data:
            raise ValueError('原回执没有可核对的变更副本，保留现场。')
        sheets._check_saved(before, receipt, changes)
        return saved

    def _receipt_required(self, pending):
        return dict(state='receipt_required', request_id=pending['request_id'], receipt=self.receipt,
                    next_action='query_original_receipt_only' if pending['request_id'] else 'inspect_checkpoint')

    def copy(self, index, row, data, before, job):
        done = self.state['done']
        if index < len(done):
            record = done[index]
            if record['row'] != _identity(row):
                raise ValueError('已完成断点不属于当前图纸。')
            if not row['changes']:
                if record['steps']:
                    raise ValueError('未修改的文件含写入断点。')
                return {}, data
            steps, identity = job
            if len(record['steps']) != sum(bool(chunk) for chunk, _ in steps):
                raise ValueError('已完成断点步骤数量不符。')
            saved = self._load_image(index, record['steps'])
            after, _ = native.sheet_copy(saved)
            if after['state'] != 'sheet_read':
                return after, None
            sheets._check_saved(before, after, row['changes'])
            verified, saved = sheets._write_verified(saved, after, row['changes'], ([], identity))
            if saved is None:
                return verified, None
            return record['receipt'], saved
        if index != len(done):
            raise ValueError('EXB 断点顺序不完整。')
        if not row['changes']:
            if self.state['pending'] or self.state['steps']:
                raise ValueError('原写入断点与原样复制图纸不符。')
            done.append(dict(row=_identity(row), steps=[], receipt={}))
            self._save()
            return {}, data

        steps, identity = job
        steps = [(chunk, payload) for chunk, payload in steps if chunk]
        completed = self.state['steps']
        if len(completed) > len(steps):
            raise ValueError('EXB 断点包含未预览的步骤。')
        if completed:
            data = self._load_image(index, completed)
            after, _ = native.sheet_copy(data)
            if after['state'] != 'sheet_read':
                return after, None
            sheets._check_saved(before, after, [c for chunk, _ in steps[:len(completed)] for c in chunk])
            before = after
        for step in range(len(completed), len(steps)):
            chunk, payload = steps[step]
            pending = self._check_pending(row, step, data)
            if pending:
                receipt = self.receipt
                if receipt and receipt['state'] == 'sheet_read':
                    saved = self._recover(receipt, data, before, chunk)
                    self._commit_step(index, receipt, saved)
                    before, data = receipt, saved
                    continue
                if not receipt or not _not_started(receipt):
                    return self._receipt_required(pending), None
            def intent(key, status):
                self.state['pending'] = dict(row=_identity(row), step=step, input_revision=exb._revision(data),
                                             request_id=key, pid=status['pid'], session_id=status['session_id'])
                self._save()

            def commit(receipt, saved):
                if not saved or saved == data:
                    raise ValueError('未发现已更改的副本，保留断点。')
                sheets._check_saved(before, receipt, chunk)
                self._commit_step(index, receipt, saved)

            receipt, saved = native.sheet_copy(data, payload, bom=chunk[0]['section']=='bom',
                                                before_copy=intent, commit_copy=commit)
            if saved is None:
                if _not_started(receipt):
                    self.state['pending'] = None
                self._save()
                return receipt, None
            if self.state['pending'] or len(completed) != step + 1:
                raise ValueError('未确认断点写入，保留现场。')
            before, data = receipt, saved

        verified, saved = sheets._write_verified(data, before, row['changes'], ([], identity))
        if saved is None:
            return verified, None
        result = dict(request_id=completed[-1]['request_id'], links_verified=verified.get('links_verified', False))
        done.append(dict(row=_identity(row), steps=completed, receipt=result))
        self.state['steps'] = []
        self._save()
        return result, saved

    def finish(self):
        self._check_directory()
        if self.state['pending'] or self.state['steps']:
            raise ValueError('EXB 断点仍有未完成写入，保留现场。')
        images = {self._image(index, step): record['revision']
                  for index, row in enumerate(self.state['done'])
                  for step, record in enumerate(row['steps'], 1)}
        if (set(self.path.iterdir()) != {self.record, *images}
                or self._read(self.record, 16 * 1024 * 1024) != self._record_data
                or any(exb._revision(self._read(p)) != revision for p, revision in images.items())):
            raise ValueError('EXB 断点内容发生变化，保留现场。')
        for path in images:
            path.unlink()
        self.record.unlink()
        self.path.rmdir()
