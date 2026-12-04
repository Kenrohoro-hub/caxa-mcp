"""A real local pipe fixture verifies transport, not CAXA or its SDK."""
import json
import os
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import pywintypes
import win32api
import win32file
import win32pipe
import win32security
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
    def test_real_windows_pipe_restricted_logon_and_receipt(self):
        pid, key = os.getpid(), uuid4().hex
        name = rf'\\.\pipe\caxa-mcp-crx-v1-{pid}'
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
                        body = {'request_id':key, 'protocol':1, 'pid':pid, 'state':'ready'}
                        win32file.WriteFile(pipe, json.dumps(body).encode())
                        return
                    finished.wait(.01)
            except Exception as e:
                errors.append(e)

        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        try:
            self.assertEqual(native._exchange(pid, 'status', key, 2)['state'], 'ready')
            self.assertEqual(seen, [f'["status","{key}"]'.encode()])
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
                result = native.caxa_native_apply('test_circle_roundtrip', self.key)
                self.assertEqual(result['state'],state)
                self.assertEqual(result['request_id'],self.key)
                exchange.assert_called_once_with(777, 'probe', self.key)

    def test_timeout_only_cancels_if_still_queued(self):
        with patch.object(native, '_exchange', side_effect=[{'state':'queued'}, {'state':'running'}]) as x, patch.object(native.time,'monotonic',side_effect=[1,14]):
            self.assertEqual(native.caxa_native_apply('test_circle_roundtrip', self.key)['state'], 'running')
            self.assertEqual([a.args[1] for a in x.call_args_list], ['probe','cancel_queued'])

    def test_evicted_receipt_never_claims_nothing_happened(self):
        with patch.object(native, '_exchange', side_effect=[{'state':'queued'}, {'state':'unknown_request', 'request_id':self.key}]) as x, patch.object(native.time, 'sleep'):
            self.assertEqual(native.caxa_native_apply('test_circle_roundtrip', self.key)['state'], 'outcome_unknown')
            self.assertEqual([a.args[1] for a in x.call_args_list], ['probe','status'])

    def test_invalid_input_is_rejected_before_contact(self):
        with patch.object(native, '_exchange') as x:
            with self.assertRaises(ValueError):
                native.caxa_native_apply('test_circle_roundtrip', '../bad')
            with self.assertRaises(ValueError):
                native.caxa_native_apply('overwrite', self.key)
            x.assert_not_called()
