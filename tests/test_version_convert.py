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
                         "conversion_api": "CRxDbDatabase.saveAs(CRxDbExbVersion)"}, b"converted")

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
