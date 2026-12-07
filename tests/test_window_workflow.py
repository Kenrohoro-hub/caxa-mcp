"""Regression checks for the CAXA window workflow without a running editor."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from caxa_mcp import caxa_controller, server


class WindowWorkflowTests(TestCase):
    def test_failed_existing_window_does_not_start_another_instance(self):
        controller = caxa_controller.CAXAController()
        with TemporaryDirectory() as directory:
            drawing = Path(directory) / "图纸 sample.dxf"
            drawing.touch()
            with (
                patch.object(controller, "matching_processes", return_value=([321], False)),
                patch.object(controller, "find_main_window", return_value=123),
                patch.object(controller, "get_status", return_value={}),
                patch.object(controller, "_owned_dialog", return_value=None),
                patch.object(caxa_controller.win32gui, "GetWindowText", return_value="CAXA - [old.dxf]"),
                patch.object(controller, "_submit_open_dialog", return_value="Open dialog unavailable"),
                patch.object(controller, "_start") as start,
            ):
                result = controller.open_drawing(str(drawing))
            self.assertFalse(result["success"])
            self.assertIsNone(result["opened_file"])
            self.assertTrue(result["reused_instance"])
            start.assert_not_called()

    def test_process_matching_does_not_treat_another_edition_as_the_target(self):
        controller = caxa_controller.CAXAController()
        controller.caxa_path = r"C:\CAXA\2027\Bin\CDRAFT_M.exe"
        host, other = Mock(), Mock()
        output = '"CDRAFT_M.exe","321"\n"CDRAFT_M.exe","654"\n'
        with (
            patch.object(caxa_controller.subprocess, "check_output", return_value=output),
            patch.object(caxa_controller.win32api, "OpenProcess", side_effect=[host, other]),
            patch.object(caxa_controller.win32process, "GetModuleFileNameEx", side_effect=[
                controller.caxa_path, r"C:\CAXA\other\Bin\CDRAFT_M.exe",
            ]),
        ):
            self.assertEqual(controller.matching_processes(), ([321], False))
        host.Close.assert_called_once_with()
        other.Close.assert_called_once_with()

    def test_unverified_process_does_not_start_another_instance(self):
        controller = caxa_controller.CAXAController()
        with TemporaryDirectory() as directory:
            drawing = Path(directory) / "test.dxf"
            drawing.touch()
            with (
                patch.object(controller, "matching_processes", return_value=([], True)),
                patch.object(controller, "find_main_window", return_value=None),
                patch.object(controller, "get_status", return_value={}),
                patch.object(controller, "_start") as start,
            ):
                self.assertIn("Cannot verify", controller.open_drawing(str(drawing))["error"])
                with self.assertRaisesRegex(RuntimeError, "Cannot verify"):
                    controller.launch()
                start.assert_not_called()

    def test_capture_does_not_grab_desktop_when_window_is_missing(self):
        controller = caxa_controller.CAXAController()
        with (
            patch.object(controller, "find_main_window", return_value=None),
            patch.object(caxa_controller.ImageGrab, "grab") as grab,
        ):
            self.assertIsNone(controller.capture_window())
            grab.assert_not_called()

    def test_preview_open_keeps_source_editable(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "drawing.dxf"
            source.write_bytes(b"first")
            with patch.object(server.controller, "open_drawing", return_value={"success": True}) as opened:
                server._open_generated_file(str(source))
                source.write_bytes(b"second")
                server._open_generated_file(str(source))
            first, second = (Path(call.args[0]) for call in opened.call_args_list)
            self.assertNotEqual(first, second)
            self.assertNotEqual(source, first)
            self.assertEqual(first.read_bytes(), b"first")
            self.assertEqual(second.read_bytes(), b"second")

    def test_crx_open_never_falls_back_or_sends_zoom_shortcuts(self):
        path = r'C:\work\零件.exb'
        unknown = {'success': False, 'state': 'outcome_unknown', 'request_id': 'pending', 'backend': 'crx'}
        with (patch.object(server.native, 'open_exb', return_value=unknown) as crx,
              patch.object(server.controller, 'open_drawing', return_value={'success': True}) as desktop,
              patch.object(server.controller, 'zoom_extents') as zoom):
            result = server.caxa_open_drawing(path, zoom_extents=True)
            self.assertEqual(result['request_id'], 'pending')
            self.assertFalse(result['zoom_command_sent'])
            crx.assert_called_once_with(path)
            desktop.assert_not_called()
            zoom.assert_not_called()
            self.assertEqual(server.caxa_open_drawing(path, use_window=True)['backend'], 'window')
            desktop.assert_called_once_with(path)
            self.assertEqual(server.caxa_open_drawing(r'C:\work\零件.dxf')['backend'], 'window')
            crx.assert_called_once()

    def test_exb_save_targets_only_the_confirmed_active_copy(self):
        window = 123
        controller = caxa_controller.CAXAController()
        working = str(Path(r"C:\scratch\caxa-exb-unique.exb"))
        with (
            patch.object(controller, "find_main_window", return_value=window),
            patch.object(controller, "_owned_dialog", return_value=None) as dialog,
            patch.object(controller, "_activate", return_value=True),
            patch.object(caxa_controller.win32gui, "GetForegroundWindow", return_value=window),
            patch.object(caxa_controller.win32gui, "GetWindowText", return_value="CAXA - [real.exb]") as title,
            patch.object(controller, "_hotkey") as hotkey,
        ):
            with self.assertRaisesRegex(RuntimeError, "not the prepared"):
                controller.request_working_exb_save(working)
            title.side_effect = ["CAXA - [caxa-exb-unique.exb*]", "CAXA - [real.exb]"]
            with self.assertRaisesRegex(RuntimeError, "changed before Save"):
                controller.request_working_exb_save(working)
            title.side_effect = None
            title.return_value = "CAXA - [caxa-exb-unique.exb]"
            dialog.return_value = 456
            with self.assertRaisesRegex(RuntimeError, "has a dialog"):
                controller.request_working_exb_save(working)
            hotkey.assert_not_called()
            dialog.return_value = None
            receipt = controller.request_working_exb_save(working)
            hotkey.assert_called_once_with(ord("S"), (caxa_controller.win32con.VK_CONTROL,))
            self.assertEqual(receipt["status"], "save_requested")
            self.assertFalse(receipt["disk_save_verified"])
