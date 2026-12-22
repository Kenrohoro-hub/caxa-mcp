"""Incremental reads must not bypass content checks or turn one scan's matches into another's."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import drawing_set, exb_workflow as exb, sheets
from tests.test_drawing_set import snapshot


class IncrementalTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.a = self.root / 'A.exb'
        self.a.write_bytes(b'A')
        self.b = self.root / 'B.exb'
        self.b.write_bytes(b'B')
        sheets._scan_cache.clear()
        self.addCleanup(sheets._scan_cache.clear)
        decoder = patch.object(exb, '_decode', side_effect=lambda data: data)
        self.decode = decoder.start()
        self.addCleanup(decoder.stop)
        def read(path, data, doc, space):
            if data == b'?':
                raise ValueError('bad drawing')
            rows = [['1', 'B', '', '', '2', '']] if data == b'A' else None
            return dict(snapshot(data.decode(), rows), revision=exb._revision(data), document_path=str(path))
        sheet = patch.object(sheets, '_offline_sheet', side_effect=read)
        sheet.start()
        self.addCleanup(sheet.stop)

    def check(self, **params):
        return drawing_set.caxa_check_drawing_set(str(self.root), **params)

    def test_same_size_same_time_replacement_and_scope(self):
        first = self.check()
        self.assertEqual(first['offline_cache'], {'parsed': 2, 'reused': 0})
        self.assertEqual(self.check(revision=first['revision'])['offline_cache'], {'parsed': 0, 'reused': 2})
        st = self.b.stat()
        self.b.write_bytes(b'C')
        os.utime(self.b, ns=(st.st_atime_ns, st.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.check(revision=first['revision'])
        self.assertEqual(self.decode.call_count, 3)
        self.assertEqual(self.check()['match_counts'], {'filename_only': 1})
        nested = self.root / 'more'
        nested.mkdir()
        (nested / 'actual.exb').write_bytes(b'B')
        deep = self.check(recursive=True)
        self.assertEqual(deep['match_counts'], {'matched': 1})
        self.assertEqual(deep['offline_cache']['reused'], 3)
        self.assertEqual(self.check()['match_counts'], {'filename_only': 1})

    def test_no_failed_reads_or_mutable_data_cached(self):
        self.b.write_bytes(b'?')
        self.check()
        self.assertEqual(self.check()['offline_cache'], {'parsed': 1, 'reused': 1})
        stats = dict(parsed=0, reused=0)
        one = sheets._snapshot(str(self.a), None, 'offline', stats)
        one['tables'].clear()
        self.b.write_bytes(b'A')
        two = sheets._snapshot(str(self.b), None, 'offline', stats)
        self.assertEqual(two['document_path'], str(self.b))
        self.assertEqual(len(two['tables']), 1)
        self.assertEqual(self.check()['issue_counts']['duplicate_number'], 2)

    def test_native_receipts_and_excel_recheck_do_not_use_cache(self):
        self.check()
        with patch.object(sheets.native, 'sheet_copy', return_value=({'state': 'outcome_unknown'}, None)) as call:
            self.assertFalse(self.check(source='native_file')['scan_complete'])
            self.assertEqual(call.call_count, 1)
        def save(output, workbook, unchanged):
            st = self.a.stat()
            self.a.write_bytes(b'D')
            os.utime(self.a, ns=(st.st_atime_ns, st.st_mtime_ns))
            unchanged()
        with patch.object(drawing_set.reports, '_save_excel', side_effect=save):
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.check(output_path=str(self.root / 'report.xlsx'))
