import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from caxa_mcp import version_convert


class VersionConvertTests(unittest.TestCase):
    def test_preview_preserves_scope_and_reports_official_versions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "input"
            root.mkdir()
            (root / "A.exb").write_bytes(b"source-a")
            output = Path(td) / "output"
            result = version_convert.caxa_batch_convert_exb_version(
                str(root), str(output), "2024")
            self.assertEqual(result["state"], "preview")
            self.assertEqual(result["target_version"], "2024")
            self.assertEqual(result["drawings"][0]["file"], "A.exb")
            self.assertIn("CRxDbDatabase.saveAs", result["conversion_api"])
            self.assertFalse(output.exists())

    def test_publish_is_transactional_and_keeps_source(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "input"
            root.mkdir()
            source = root / "A.exb"
            original = b"source-a"
            source.write_bytes(original)
            output = Path(td) / "output"
            kwargs = dict(folder_path=str(root), output_folder=str(output), target_version="2015")
            preview = version_convert.caxa_batch_convert_exb_version(**kwargs)

            def convert(data, target):
                self.assertEqual(data, original)
                self.assertEqual(target, "2015")
                return ({"state": "sheet_read", "request_id": "abc", "conversion_target": target,
                         "conversion_api": "CRxDbDatabase.saveAs(CRxDbExbVersion)", "conversion_page_inventory_verified": True}, b"converted")

            with patch.object(version_convert.native, "convert_exb_version", side_effect=convert):
                result = version_convert.caxa_batch_convert_exb_version(
                    **kwargs, preview_id=preview["preview_id"])
            self.assertTrue(result["published"])
            self.assertEqual((output / "A.exb").read_bytes(), b"converted")
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(result["drawings"][0]["state"], "converted_and_reopened")

    def test_unknown_receipt_does_not_retry_or_publish(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "input"
            root.mkdir()
            (root / "A.exb").write_bytes(b"source-a")
            output = Path(td) / "output"
            kwargs = dict(folder_path=str(root), output_folder=str(output), target_version="2022")
            preview = version_convert.caxa_batch_convert_exb_version(**kwargs)
            with patch.object(version_convert.native, "convert_exb_version",
                              return_value=({"state": "outcome_unknown", "reason": "receipt_timeout"}, None)) as convert:
                result = version_convert.caxa_batch_convert_exb_version(
                    **kwargs, preview_id=preview["preview_id"])
            self.assertEqual(result["state"], "batch_failed")
            self.assertEqual(result["failure"]["state"], "outcome_unknown")
            self.assertFalse(output.exists())
            convert.assert_called_once()

    def test_rechecks_entire_scope_and_all_outputs_before_publication(self):
        for mode in ('changed_source', 'new_source', 'changed_output', 'foreign_output', 'success'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td) / 'input'
                root.mkdir()
                (root / 'A.exb').write_bytes(b'a')
                (root / 'sub').mkdir()
                (root / 'sub' / 'B.exb').write_bytes(b'b')
                output = Path(td) / 'output'
                args = dict(folder_path=str(root), output_folder=str(output), target_version='2024', recursive=True)
                preview = version_convert.caxa_batch_convert_exb_version(**args)
                foreign = []

                def convert(data, target):
                    if data == b'b':
                        if mode == 'changed_source':
                            (root / 'A.exb').write_bytes(b'altered')
                        elif mode == 'new_source':
                            (root / 'sub' / 'New.exb').write_bytes(b'new')
                        elif mode in ('changed_output', 'foreign_output'):
                            staged = next(p for p in Path(td).iterdir() if p not in (root, output))
                            if mode == 'changed_output':
                                (staged / 'A.exb').write_bytes(b'altered')
                            else:
                                foreign.append(staged / 'keep.txt')
                                foreign[0].write_bytes(b'keep')
                    return dict(state='sheet_read', conversion_target=target,
                                conversion_api=preview['conversion_api'], conversion_page_inventory_verified=True), b'converted:' + data

                with patch.object(version_convert.native, 'convert_exb_version', side_effect=convert):
                    result = version_convert.caxa_batch_convert_exb_version(**args, preview_id=preview['preview_id'])
                self.assertEqual(result['published'], mode == 'success')
                self.assertEqual(output.exists(), mode == 'success')
                if foreign:
                    self.assertEqual(foreign[0].read_bytes(), b'keep')
                if mode == 'success':
                    self.assertEqual((output / 'sub' / 'B.exb').read_bytes(), b'converted:b')
                    self.assertFalse(result['target_application_verified'])

    def test_incomplete_native_receipt_is_not_success(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'input'
            root.mkdir()
            (root / 'A.exb').write_bytes(b'a')
            output = Path(td) / 'output'
            args = dict(folder_path=str(root), output_folder=str(output), target_version='2018')
            preview = version_convert.caxa_batch_convert_exb_version(**args)
            for state in ('sheet_read', 'running', 'queued', 'cleanup_pending'):
                with self.subTest(state=state), patch.object(version_convert.native, 'convert_exb_version',
                        return_value=(dict(state=state, request_id='original'), b'output')) as convert:
                    result = version_convert.caxa_batch_convert_exb_version(**args, preview_id=preview['preview_id'])
                    self.assertFalse(result['published'])
                    convert.assert_called_once()
                    if state != 'sheet_read':
                        self.assertEqual(result['failure']['next_action'], 'query_original_receipt_only')
                    self.assertFalse(output.exists())

    def test_rejects_versions_not_exposed_by_crx_enum(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "input"
            root.mkdir()
            (root / "A.exb").write_bytes(b"source-a")
            with self.assertRaises(ValueError):
                version_convert.caxa_batch_convert_exb_version(
                    str(root), str(Path(td) / "output"), "2025")

    def test_rejects_empty_input_scope(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "input"
            root.mkdir()
            with self.assertRaisesRegex(ValueError, "No EXB files"):
                version_convert.caxa_batch_convert_exb_version(
                    str(root), str(Path(td) / "output"), "2024")


if __name__ == "__main__":
    unittest.main()
