"""A real local pipe fixture verifies transport, not CAXA or its SDK."""
import json
import os
from pathlib import Path
import sys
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


class NativeStdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_server_only_exposes_read_only_native_tools(self):
        transport = StdioServerParameters(command=sys.executable, args=['-B', '-m', 'caxa_mcp.native'],
                                          cwd=Path(__file__).resolve().parents[1])
        async with stdio_client(transport) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                self.assertEqual({tool.name for tool in (await session.list_tools()).tools},
                                 {'caxa_native_status', 'caxa_native_query'})
