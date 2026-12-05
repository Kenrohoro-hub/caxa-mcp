"""A real local pipe fixture verifies transport, not CAXA or its SDK."""
import json
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import pywintypes
import win32api
import win32file
import win32pipe
import win32security
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp import native


class NativeHostTests(unittest.TestCase):
    def test_another_host_version_is_rejected_before_any_pipe_exchange(self):
        with (
            patch.object(native, 'CAXAController') as controller,
            patch.object(native.Path, 'is_file', return_value=True),
            patch.object(native.win32api, 'GetFileVersionInfo', return_value={'FileVersionMS': 20 << 16}),
            patch.object(native, '_exchange') as exchange,
        ):
            controller.return_value.caxa_path = r'C:\CAXA\other\Bin\CDRAFT_M.exe'
            status = native.caxa_native_status()
            self.assertEqual(status['state'], 'unsupported_host_version')
            self.assertFalse(status['plugin_connected'])
            controller.return_value.matching_processes.assert_not_called()
            exchange.assert_not_called()


class BridgeTests(unittest.TestCase):
    def test_real_windows_pipe_restricted_logon_and_query_receipt(self):
        pid, key = os.getpid(), uuid4().hex
        name = rf'\\.\pipe\caxa-mcp-crx-v2-{pid}'
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
        try:
            sid = next(sid for sid, flags in win32security.GetTokenInformation(token, win32security.TokenGroups)
                       if flags & 0xC0000000 == 0xC0000000)
        finally:
            token.Close()
        sa = pywintypes.SECURITY_ATTRIBUTES()
        sddl = 'D:P(A;;0x00100083;;;' + win32security.ConvertSidToStringSid(sid) + ')'
        sa.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(sddl, 1)
        pipe = win32pipe.CreateNamedPipe(name, 0x80003, 4 | 2 | 8 | 1, 1, 16384, 256, 100, sa)
        seen, errors = [], []
        finished = threading.Event()

        def peer():
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and not finished.is_set():
                    try:
                        win32pipe.ConnectNamedPipe(pipe, None)
                        break
                    except pywintypes.error as e:
                        if e.winerror == 535:
                            break
                        if e.winerror != 536:
                            raise
                    finished.wait(.01)
                while time.monotonic() < deadline and not finished.is_set():
                    if win32pipe.PeekNamedPipe(pipe, 0)[1]:
                        _, data = win32file.ReadFile(pipe, 128)
                        seen.append(data)
                        body = {'request_id': key, 'protocol': 2, 'pid': pid, 'state': 'queried',
                                'circles': [{'center': [20, 30, 0], 'radius': 10}], 'truncated': False}
                        win32file.WriteFile(pipe, json.dumps(body).encode())
                        return
                    finished.wait(.01)
            except Exception as e:
                errors.append(e)

        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        try:
            with patch.object(native, '_host', return_value={'pid': pid, 'state': 'host_found'}):
                result = native.caxa_native_query(key)
            self.assertEqual(result['state'], 'queried')
            self.assertEqual(result['circles'], [{'center': [20, 30, 0], 'radius': 10}])
            self.assertEqual(seen, [f'["query","{key}"]'.encode()])
        finally:
            finished.set()
            thread.join(timeout=2)
            pipe.Close()
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)

    def setUp(self):
        self.key = uuid4().hex
        self.host = patch.object(native, '_host', return_value={'pid':777, 'state':'host_found', 'host_running':True, 'plugin_connected':False})
        self.host.start()
        self.addCleanup(self.host.stop)

    def test_missing_plugin_does_not_claim_ready(self):
        with patch.object(native, '_exchange', side_effect=native.PipeFailure('plugin_not_connected')):
            result = native.caxa_native_status()
            self.assertTrue(result['host_running'])
            self.assertFalse(result['plugin_connected'])
            self.assertEqual(result['state'], 'plugin_not_connected')

    def test_lost_receipt_does_not_resubmit(self):
        for attempted, state in [(False, 'not_started'), (True, 'outcome_unknown')]:
            with patch.object(native, '_exchange', side_effect=native.PipeFailure('receipt_unavailable', attempted)) as exchange:
                result = native.caxa_native_query(self.key)
                self.assertEqual(result['state'],state)
                self.assertEqual(result['request_id'],self.key)
                exchange.assert_called_once_with(777, 'query', self.key)

    def test_timeout_only_cancels_if_still_queued(self):
        with patch.object(native, '_exchange', side_effect=[{'state':'queued'}, {'state':'running'}]) as x, patch.object(native.time,'monotonic',side_effect=[1,14]):
            self.assertEqual(native.caxa_native_query(self.key)['state'], 'running')
            self.assertEqual([a.args[1] for a in x.call_args_list], ['query','cancel_queued'])

    def test_evicted_receipt_never_claims_nothing_happened(self):
        with patch.object(native, '_exchange', side_effect=[{'state':'queued'}, {'state':'unknown_request', 'request_id':self.key}]) as x, patch.object(native.time, 'sleep'):
            self.assertEqual(native.caxa_native_query(self.key)['state'], 'outcome_unknown')
            self.assertEqual([a.args[1] for a in x.call_args_list], ['query','status'])

    def test_invalid_input_is_rejected_before_contact(self):
        with patch.object(native, '_exchange') as x:
            with self.assertRaises(ValueError):
                native.caxa_native_query('../bad')
            x.assert_not_called()


class CircleVerificationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = (Path(temp.name) / '测试图.exb').resolve()
        self.path.write_bytes(b'original snapshot')
        self.space_id = -7
        self.baseline = {
            'revision': native.exb_workflow._revision(self.path.read_bytes()),
            'circle_edit_coverage': True,
            'spaces': [{'name': 'Paper1', 'space_id': self.space_id}],
            'circles': {'match_count': 2, 'next_offset': None, 'items': [
                {'center': (20, 30, 0), 'diameter': 20}, {'center': (5, 10, 0), 'diameter': 12},
            ]},
        }
        self.receipt = {'state': 'queried', 'document_path': str(self.path), 'space_name': 'Paper1',
                        'truncated': False, 'request_id': uuid4().hex, 'circles': [
                            {'center': [5, 10, 0], 'radius': 6},
                            {'center': [20, 30, 0], 'radius': 10.00000001},
                        ]}
        self.inspect = self.start_patch(native.exb_workflow, 'inspect_exb', return_value=self.baseline)
        self.query = self.start_patch(native, 'caxa_native_query', return_value=self.receipt)
        self.start_patch(native.exb_workflow, '_read_bytes', side_effect=Path.read_bytes)

    def start_patch(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def run_verifier(self):
        return native.verify_current_circles(str(self.path), self.space_id)

    def test_matches_all_circles_in_any_order(self):
        result = self.run_verifier()
        self.assertEqual(result['state'], 'circles_verified')
        self.assertEqual(result['circle_count'], 2)
        self.inspect.assert_called_once_with(str(self.path), space_id=self.space_id, limit=64)
        self.query.assert_called_once_with()

    def test_host_does_not_verify_wrong_drawing_space_or_geometry(self):
        different_dir = self.path.parent / 'other'
        different_dir.mkdir()
        same_name = different_dir / self.path.name
        same_name.write_bytes(self.path.read_bytes())
        for delta, reason in [
            ({'document_path': str(same_name)}, 'different_or_unsaved_document'),
            ({'space_name': 'Paper2'}, 'drawing_space_mismatch'),
            ({'truncated': True}, 'native_query_incomplete'),
            ({'circles': self.receipt['circles'][:1]}, 'circle_count_mismatch'),
            ({'circles': [self.receipt['circles'][0]] * 2}, 'circle_geometry_mismatch'),
            ({'circles': [self.receipt['circles'][0], {'center': [20, 30], 'radius': 10}]}, 'invalid_circle_receipt'),
        ]:
            with self.subTest(reason=reason):
                self.query.return_value = {**self.receipt, **delta}
                result = self.run_verifier()
                self.assertEqual(result['state'], 'not_verified')
                self.assertEqual(result['reason'], reason)

    def test_disk_baseline_must_not_change_during_native_query(self):
        def changed_while_reading():
            self.path.write_bytes(b'changed snapshot')
            return self.receipt

        self.query.side_effect = changed_while_reading
        self.assertEqual(self.run_verifier()['reason'], 'exb_baseline_changed')

    def test_incomplete_disk_reader_does_not_request_native_query(self):
        self.baseline['circle_edit_coverage'] = False
        self.assertEqual(self.run_verifier()['reason'], 'exb_baseline_incomplete')
        self.query.assert_not_called()

    def test_unloaded_plugin_returns_actionable_failure(self):
        self.query.return_value = {'state': 'not_started', 'reason': 'plugin_not_connected'}
        result = self.run_verifier()
        self.assertEqual((result['state'], result['reason']), ('not_verified', 'plugin_not_connected'))


class NativeStdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_server_only_exposes_read_only_native_tools(self):
        transport = StdioServerParameters(command=sys.executable, args=['-B', '-m', 'caxa_mcp.native'],
                                          cwd=Path(__file__).resolve().parents[1])
        async with stdio_client(transport) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                self.assertEqual({tool.name for tool in (await session.list_tools()).tools},
                                 {'caxa_native_status', 'caxa_native_query'})
