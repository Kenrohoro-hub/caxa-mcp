"""Read-only diagnosis and bounded startup polling; no live CAD process required."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import pywintypes
import win32api
import win32process

from caxa_mcp import connection, health, native, plugin_manager


class ConnectionTests(TestCase):
    def setUp(self):
        self.raw = dict(state='plugin_not_connected', pid=31, executable='CDRAFT_M.exe')
        self.seen = dict(inspection='ok', host_age_seconds=40, main_window=True,
                         window_disabled=False, modules=[])
        self.module = dict(path='private/CaxaNativeControl.crx', disk_sha256='abcd')
        self.ready = dict(self.raw, state='ready', plugin_version='1.6', plugin_connected=True,
                          session_id='a'*32, module_path=self.module['path'], capabilities=['session_guard'])

    def test_observe_real_local_process_and_close_handle(self):
        pid = win32api.GetCurrentProcessId()
        path = win32process.GetModuleFileNameEx(win32api.GetCurrentProcess(), 0)
        self.assertEqual(connection._observe(pid, path)['inspection'], 'ok')
        self.assertEqual(connection._observe(pid, 'other.exe')['inspection'], 'host_changed')
        self.assertIsNone(connection._digest(Path(r'\\server\share\test.crx')))

    def test_missing_pipe_not_proof_of_missing_plugin(self):
        for changes, expected in [
            ({}, 'plugin_not_detected'),
            ({'host_age_seconds': 1}, 'host_starting_possible'),
            ({'host_age_seconds': 1, 'modules': [self.module]}, 'plugin_starting_possible'),
            ({'modules': [self.module]}, 'loaded_without_pipe'),
            ({'modules': [self.module]*2}, 'module_conflict'),
            ({'modules': [dict(self.module,test_only=True)]*2}, 'test_modules_only'),
            ({'window_disabled': True}, 'host_blocked'),
            ({'main_window': False}, 'unknown'),
            ({'inspection': 'host_changed'}, 'host_changed'),
        ]:
            with self.subTest(expected), patch.object(connection, '_observe', return_value={**self.seen, **changes}):
                result = connection.diagnose(self.raw)
                self.assertEqual(result['state'], expected)
                self.assertEqual(result['transport'], 'plugin_not_connected')
                self.assertNotEqual(result['next_action'], 'load_crx')

    def test_transport_failures_and_ambiguous_hosts(self):
        for raw, expected in [('pipe_busy','pipe_busy'), ('receipt_timeout','plugin_unresponsive'),
                              ('wrong_pipe_owner','host_changed'), ('pipe_access_denied','access_denied'),
                              ('receipt_unavailable','unknown'), ('host_not_unique_or_unverified','multiple_hosts')]:
            self.assertEqual(connection.diagnose(dict(state=raw, matching_count=2))['state'], expected)
        with patch.object(connection, '_observe', side_effect=pywintypes.error(5,'OpenProcess','denied')):
            self.assertEqual(connection.diagnose(self.raw)['state'], 'inspection_denied')
            self.assertEqual(connection.diagnose(self.ready)['state'], 'inspection_denied')

    def test_new_drawing_dialog_does_not_imply_plugin_failure(self):
        observation = dict(self.seen, window_disabled=True, dialog_kind='new_drawing')
        with patch.object(connection, '_observe', return_value=observation):
            for status in (self.ready, self.raw):
                info = connection.diagnose(status)
                self.assertEqual(info['state'], 'host_blocked')
                self.assertIn('新建', info['message'])

    def test_connected_version_and_disk_evidence(self):
        with patch.object(connection, '_observe', return_value=dict(self.seen, modules=[self.module])):
            self.assertEqual(connection.diagnose(self.ready, digest='abcd')['state'], 'ready')
            self.assertEqual(connection.diagnose(self.ready, digest='ef')['state'], 'module_differs')
            self.assertEqual(connection.diagnose(dict(self.ready, plugin_version='1.5'))['state'], 'plugin_version_mismatch')

    def test_health_and_redaction(self):
        with patch.object(connection, '_observe', return_value=dict(self.seen, modules=[self.module])), \
             patch.object(health,'_packages',return_value={'ezexb':'present'}):
            status = health.status({'window_title':'private.exb'}, self.raw, list(range(64)))
        self.assertEqual(status['print_session']['next_action'], 'check_initialization')
        self.assertIn('勿重复加载',status['actions']['edit_bom']['reason'])
        public = connection.redacted(status)
        self.assertEqual(public['module_count'], 1)
        for value in ('private', 'abcd', 'CDRAFT_M', 'pid', 'path'):
            self.assertNotIn(value, json.dumps(public))

    def test_poll_only_status_until_ready(self):
        probe = Mock(side_effect=[self.raw, self.ready])
        with patch.object(connection, '_observe', return_value=dict(self.seen,host_age_seconds=2,modules=[self.module])), \
             patch.object(connection, 'local_digest', return_value='abcd'), \
             patch.object(connection.time, 'sleep'):
            result = connection.after_launch({'pids':[31]}, probe)
        self.assertTrue(result['native_ready'])
        self.assertEqual(probe.call_count,2)

    def test_ready_transport_does_not_override_window_or_module_conflict(self):
        for evidence, action in [({'window_disabled':True},'resolve_dialog'),
                                 ({'modules':[self.module]*2},'check_modules'),
                                 ({'modules':[self.module]},'check_modules')]:
            with patch.object(connection, '_observe', return_value={**self.seen, **evidence}), \
                 patch.object(health, '_installation', return_value=(
                     dict(expected_crx='1.6',crx_sha256='other',manifest_consistent=True),{})), \
                 patch.object(health, '_packages', return_value={'ezexb':'present'}):
                status = health.status({},dict(self.ready,capabilities=['inspect_copy']),[])
            self.assertFalse(status['actions']['read_saved_sheet']['available'])
            self.assertEqual(status['print_session']['next_action'], action)
            self.assertEqual(status['crx']['state'],'ready')

    def test_wait_deadline_and_transient_startup_dialog(self):
        probe = Mock(return_value=self.ready)
        busy = dict(self.seen,window_disabled=True,host_age_seconds=1)
        with patch.object(connection,'_observe',return_value=busy), \
             patch.object(connection.time,'monotonic',side_effect=[0,0,1]), \
             patch.object(connection.time,'sleep'):
            result = connection.after_launch({'pids':[31]},probe,timeout=1)
        self.assertTrue(result['connection']['wait_expired'])
        self.assertFalse(result['native_ready'])
        probe.assert_called_once_with()

    def test_redacted_rejects_arbitrary_protocol_strings(self):
        bad = dict(state='sensitive/path',plugin_version='name@example.com')
        report = connection.redacted(dict(connection=connection.diagnose(bad),crx=bad,
            service=dict(version='2', expected_crx='1.5',manifest_consistent=None)))
        self.assertIsNone(report['plugin_version'])
        self.assertEqual(report['transport'],'unknown')

    def test_never_switch_pid_or_retry_unknown(self):
        for status, expected in [(dict(self.ready,pid=41),'host_changed'),
                                 (dict(state='receipt_timeout',pid=31),'plugin_unresponsive'),
                                 (dict(state='pipe_busy',pid=31),'pipe_busy')]:
            probe = Mock(return_value=status)
            result = connection.after_launch({'pids':[31]},probe,timeout=0)
            self.assertFalse(result['native_ready'])
            self.assertEqual(result['connection']['state'],expected)
            probe.assert_called_once_with()

    def test_interrupted_status_never_becomes_a_second_write(self):
        host = dict(self.ready,state='host_found')
        with patch.object(native,'_exchange',side_effect=[
                {'state':'queued'}, {'state':'not_started','reason':'session_changed'}]) as send, \
                patch.object(native.time,'sleep'):
            receipt = native._submit(host,'key','fill_copy',fields='payload')
        self.assertEqual(receipt['state'],'outcome_unknown')
        self.assertEqual([x.args[1] for x in send.call_args_list],
                         [op+'@'+host['session_id'] for op in ('fill_copy','status')])

    def test_unconfigured_or_damaged_profile_does_not_start_implicitly(self):
        control = Mock()
        probe = Mock(return_value=dict(state='host_not_running',executable='CDRAFT_M.exe'))
        with patch.object(plugin_manager,'managed_module',return_value=None) as managed:
            result=connection.launch(control,probe,explicit=False)
            self.assertEqual(result['connection']['state'],'setup_required')
            managed.assert_called_once_with(strict=True)
        with patch.object(plugin_manager,'managed_module',side_effect=ValueError('bad manifest')):
            with self.assertRaisesRegex(ValueError,'bad manifest'):
                connection.launch(control,probe)
        control.launch.assert_not_called()

    def test_no_ready_on_foreign_or_missing_session(self):
        with patch.object(connection,'_observe',return_value=dict(self.seen,modules=[self.module])):
            for change in ({'module_path':'elsewhere.crx'},{'session_id':''},{'capabilities':[]}):
                self.assertEqual(connection.diagnose({**self.ready,**change})['state'],'module_unverified')
