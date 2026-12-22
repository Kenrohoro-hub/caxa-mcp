"""Reproduce the detached-database timeout race with only test-owned working copies."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from caxa_mcp import native


class DetachedReceiptTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.key = uuid4()
        self.stage = self.base / ('caxa-sheet-' + self.key.hex)
        self.ready = dict(state='ready',pid=456,capabilities=['fill_copy','inspect_copy'])

    def submit(self, state):
        def handle(host,key,op,fields):
            self.assertEqual((host['pid'],key,op,fields),(456,self.key.hex,'fill_copy','payload'))
            self.assertEqual((self.stage/'input.exb').read_bytes(),b'original')
            if state != 'not_started':
                (self.stage/'saved').mkdir()
                (self.stage/'saved/result.exb').write_bytes(b'unverified')
            if state == 'interrupted':
                raise KeyboardInterrupt()
            return dict(state=state,pid=456,request_id=key)
        with (patch.object(native.win32api,'GetTempPath',return_value=str(self.base)),
              patch.object(native,'uuid4',return_value=self.key),
              patch.object(native,'caxa_native_status',return_value=self.ready),
              patch.object(native,'_submit',side_effect=handle) as request):
            result=native.sheet_copy(b'original','payload')
            request.assert_called_once()
            return result

    def test_running_or_lost_receipt_retains_unpublished_scratch(self):
        for state in ('running','outcome_unknown','queued','future_state'):
            with self.subTest(state=state):
                self.key=uuid4()
                self.stage=self.base/('caxa-sheet-'+self.key.hex)
                receipt, data = self.submit(state)
                self.assertIsNone(data)
                self.assertTrue((self.stage/'input.exb').is_file())
                self.assertEqual((self.stage/'saved/result.exb').read_bytes(),b'unverified')
                self.assertEqual(receipt['request_id'],self.key.hex)
                self.assertFalse(receipt['published'])
                self.assertEqual(receipt['next_action'],'query_original_receipt_only')
                self.assertEqual(Path(receipt['cleanup_pending']),self.stage)

    def test_known_terminal_states_allow_cleanup(self):
        for state in ('not_started','failed','bad_request'):
            with self.subTest(state=state):
                receipt, data=self.submit(state)
                self.assertIsNone(data)
                self.assertFalse(self.stage.exists())
                self.assertNotIn('cleanup_pending',receipt)

    def test_interruption_during_submission_does_not_delete_input(self):
        with self.assertRaises(KeyboardInterrupt):
            self.submit('interrupted')
        self.assertTrue((self.stage/'input.exb').is_file())

    def test_status_only_queries_once_and_does_not_prove_publication(self):
        with (patch.object(native,'_host',return_value={'state':'host_found','pid':456}),
              patch.object(native,'_exchange',return_value={'state':'sheet_read','request_id':self.key.hex}) as send):
            result=native.caxa_native_status(self.key.hex)
            send.assert_called_once_with(456,'status',self.key.hex)
            self.assertFalse(result['publication_verified_by_status'])
