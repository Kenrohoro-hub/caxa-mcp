"""Crash simulation using the public batch API, never a live EXB."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from caxa_mcp import batch, native


class ResumeTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.source = self.base/'原图'
        self.source.mkdir()
        self.dest = self.base/'交付'
        self.args = dict(folder_path=str(self.source), output_folder=str(self.dest),
                         naming='original', frame_fields={'登记':'甲'}, resume=True)
        self.session = dict(pid=12,session_id='1'*32)
        self.writes = []
        self.fail_at = 47
        self.reply = None
        self.enterContext(patch.object(native,'sheet_copy',side_effect=self.copy))
        self.enterContext(patch.object(native,'caxa_native_status',side_effect=lambda key:self.reply))

    def copy(self, data, payload=None, **kwargs):
        number = data.decode().split(':')[0]
        sheet = dict(state='sheet_read', paper_count=1, paper_scale=1, space_name='Paper1',
                     title=[dict(name='图号', value=number)], bom=None, callouts=[],
                     callouts_truncated=False, scanned_entities=1,
                     frame=[dict(name='登记',value='甲' if data.endswith(b':saved') else '')])
        if payload is None:
            return sheet, None
        key = uuid4().hex
        kwargs['before_copy'](key,self.session)
        if len(self.writes)+1 == self.fail_at:
            self.reply = dict(self.session, state='unknown_request', plugin_connected=True, request_id=key)
            raise KeyboardInterrupt
        self.writes.append(number)
        sheet.update(request_id=key)
        sheet['frame'][0]['value']='甲'
        saved = data+b':saved'
        kwargs['commit_copy'](sheet,saved)
        return sheet,saved

    def interrupt(self,count):
        for i in range(1,count+1):
            (self.source/f'{i:03}.exb').write_bytes(f'{i:03}'.encode())
        preview = batch.caxa_batch_update_titleblocks(**self.args)
        self.assertEqual(preview['state'],'preview')
        with self.assertRaises(KeyboardInterrupt):
            batch.caxa_batch_update_titleblocks(**self.args,preview_id=preview['preview_id'])
        self.assertFalse(self.dest.exists())
        checkpoint, = self.base.glob('.caxa-exb-*/job.json')
        state = json.loads(checkpoint.read_text(encoding='utf8'))
        self.assertEqual(state['pending']['request_id'],self.reply['request_id'])
        return preview['preview_id']

    def test_78_resume_only_after_proven_not_started(self):
        token = self.interrupt(78)
        self.assertEqual(len(self.writes),46)
        self.fail_at = 0
        for state,session in [('unknown_request','1'*32),('not_started','2'*32)]:
            self.reply.update(state=state,session_id=session)
            blocked=batch.caxa_batch_update_titleblocks(**self.args,preview_id=token)
            self.assertEqual(blocked['state'],'receipt_required')
            self.assertEqual(len(self.writes),46)
            self.assertFalse(self.dest.exists())
        self.reply.update(state='not_started',session_id='1'*32)
        preview=batch.caxa_batch_update_titleblocks(**self.args)
        self.assertEqual(preview['completed_files'],46)
        result=batch.caxa_batch_update_titleblocks(**self.args,preview_id=preview['preview_id'])
        self.assertTrue(result['published'], result.get('reason'))
        self.assertEqual(self.writes,[f'{i:03}' for i in range(1,79)])
        self.assertEqual(len(list(self.dest.glob('*.exb'))),78)
        self.assertFalse(list(self.base.glob('.caxa-exb-*')))

    def test_changed_source_or_checkpoint_is_not_reused(self):
        self.fail_at = 2
        token=self.interrupt(2)
        original=self.source/'001.exb'
        original.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            batch.caxa_batch_update_titleblocks(**self.args,preview_id=token)
        original.write_bytes(b'001')
        image,=self.base.glob('.caxa-exb-*/*.exb')
        image.write_bytes(b'changed')
        result=batch.caxa_batch_update_titleblocks(**self.args,preview_id=token)
        self.assertFalse(result['published'])
        self.assertEqual(self.writes,['001'])

    def test_completed_receipt_recovers_staged_bytes_without_resubmission(self):
        self.fail_at=1
        token=self.interrupt(1)
        folder=self.base/('caxa-sheet-'+self.reply['request_id'])
        (folder/'saved').mkdir(parents=True)
        (folder/'input.exb').write_bytes(b'001')
        output=folder/'saved/result.exb'
        output.write_bytes(b'001:saved')
        sheet,_=self.copy(output.read_bytes())
        self.reply.update(sheet,document_path=str(output))
        with patch.object(native.win32api,'GetTempPath',return_value=str(self.base)):
            result=batch.caxa_batch_update_titleblocks(**self.args,preview_id=token)
        self.assertTrue(result['published'],result.get('reason'))
        self.assertFalse(self.writes)
        self.assertEqual((self.dest/'001.exb').read_bytes(),output.read_bytes())
