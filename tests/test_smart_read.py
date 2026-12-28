"""Saved sample bytes only. Never contact a desktop or a native host."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import (assembly, delivery, drawing_set, engineering, exb_workflow as exb,
                      locator, native, papers, project_diff, reports, review, sheets, templates, title_excel)


def sample(data):
    code = data.decode()
    fields = [{'name': '图纸编号', 'value': code}, {'name': '图纸名称', 'value': '支架'}]
    table = {'headers': ['序号', '代号', '名称', '数量'], 'rows': [['1', 'B', '支架', '3']]}
    return dict(state='sheet_read', title=fields, frame=None, space_name='A', paper_count=1,
                paper_scale=1, callouts=[], callouts_truncated=False, bom=table if code == 'A' else None)


def cached(path, data, doc, space):
    row = sample(data)
    return dict(state='sheet_read', source='offline', space_name='A', space_id=1, paper_scale=1,
                revision=exb._revision(data), reader_complete=data != b'B', title=[dict(fields=row['title'])],
                frame=[], tables=[row['bom']] if row['bom'] else [], callouts=[], scope='stored_display_only')


class SmartReadTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / '工程'
        self.root.mkdir()
        self.path = self.root / 'A.exb'
        self.path.write_bytes(b'A')
        self.file = str(self.path)
        self.folder = str(self.root)
        page = SimpleNamespace(name=SimpleNamespace(value='A'), id=1, block_id=1)
        doc = SimpleNamespace(spaces=[page], report=SimpleNamespace(complete=True), entities=[])
        self.decode = self.enterContext(patch.object(exb, '_decode', return_value=doc))
        self.cached = self.enterContext(patch.object(sheets, '_offline_sheet', side_effect=cached))
        self.enterContext(patch.object(sheets, '_scan_cache', sheets.OrderedDict()))
        self.copy = self.enterContext(patch.object(native, 'sheet_copy', side_effect=lambda data: (sample(data), None)))
        self.enterContext(patch.object(native, 'read_sheet', side_effect=AssertionError('active document')))

    def test_complete_uses_offline_and_cache_only_for_scans(self):
        info = sheets.caxa_inspect_drawing_info(self.file, source='auto')
        self.assertEqual((info['requested_source'], info['source']), ('auto', 'offline'))
        bom = sheets.caxa_read_bom(self.file, source='auto')
        self.assertEqual(bom['statistics']['quantity_total'], '3')
        for reused in (0, 1):
            scan = drawing_set.caxa_check_drawing_set(self.folder, source='auto')
            self.assertEqual(scan['offline_cache']['reused'], reused)
        self.copy.assert_not_called()

    def test_unsupported_offline_and_explicit_modes(self):
        self.decode.side_effect = ValueError('unsupported')
        with self.assertRaisesRegex(ValueError, 'unsupported'):
            sheets.caxa_read_bom(self.file, source='offline')
        self.copy.assert_not_called()
        result = sheets.caxa_read_bom(self.file, source='auto')
        self.assertEqual(result['fallback_reason'], 'unsupported_offline')
        self.assertEqual(result['file_revision'], exb._revision(b'A'))
        self.copy.assert_called_once_with(b'A')
        explicit = sheets.caxa_read_bom(self.file, source='native_file')
        self.assertEqual(explicit['revision'], result['revision'])
        self.assertNotIn('requested_source', explicit)
        self.assertEqual(self.decode.call_count, 2)

    def test_incomplete_missing_and_unresolved(self):
        for changes, reason in [({'reader_complete': False}, 'incomplete_reader'),
                                ({'tables': []}, 'missing_bom'),
                                ({'tables': [{'error': 'bad'}]}, 'unresolved_bom'),
                                ({'tables': [{'headers': ['数量'], 'rows': [None]}]}, 'unresolved_bom')]:
            with self.subTest(reason=reason):
                self.cached.side_effect = lambda *args: dict(cached(*args), **changes)
                result = sheets.caxa_read_bom(self.file, source='auto')
                self.assertEqual((result['source'], result['fallback_reason']), ('native_file', reason))
        self.cached.side_effect = lambda *args: dict(cached(*args), title=[])
        self.assertEqual(sheets.caxa_inspect_drawing_info(self.file, source='auto')['fallback_reason'], 'missing_title')

    def test_unknown_receipt_stops_scan_and_export(self):
        self.decode.side_effect = ValueError('unsupported')
        self.copy.side_effect = lambda data: ({'state': 'unknown', 'request_id': 'sample'}, None)
        (self.root / 'B.exb').write_bytes(b'B')
        with patch.object(reports, '_save_excel') as save:
            result = drawing_set.caxa_check_drawing_set(self.folder, source='auto', output_path=str(self.base/'x.xlsx'))
            self.assertFalse(result['scan_complete'])
            self.assertEqual(result['request_id'], 'sample')
            self.copy.assert_called_once()
            save.assert_not_called()

    def test_paging_and_space_guards(self):
        rev = sheets.caxa_read_bom(self.file, source='auto')['revision']
        self.decode.side_effect = ValueError('unsupported')
        with self.assertRaisesRegex(ValueError, 'revision'):
            sheets.caxa_read_bom(self.file, source='auto', revision=rev, offset=1)
        result = sheets.caxa_read_bom(self.file, space_name='wrong', source='auto')
        self.assertEqual(result['reason'], 'drawing_space_mismatch')
        self.decode.side_effect = sheets._SpaceSelectionError('choose a page')
        with self.assertRaisesRegex(ValueError, 'choose a page'):
            sheets.caxa_read_bom(self.file, source='auto')
        self.assertEqual(self.copy.call_count, 2)

    def test_mixed_project_reports_and_delivery(self):
        (self.root / 'B.exb').write_bytes(b'B')
        expected = {'A.exb': 'offline', 'B.exb': 'native_file'}
        rules = self.base / 'rules.json'
        rules.write_text('{"rules":[{"name":"check","required":["number"]}]}', encoding='utf8')
        for fn, args in [(drawing_set.caxa_check_drawing_set, ()), (assembly.caxa_analyze_assembly, ('A',)),
                         (templates.caxa_scan_titleblock_templates, ()), (engineering.caxa_audit_project, (str(rules),))]:
            with self.subTest(fn=fn.__name__):
                self.assertEqual(fn(self.folder, *args, source='auto')['file_sources'], expected)
        other = self.base / '新版'
        other.mkdir()
        for path in self.root.iterdir():
            (other/path.name).write_bytes(path.read_bytes())
        for fn, args in [(project_diff.caxa_compare_drawing_sets, ()), (engineering.caxa_compare_usage, ('A',))]:
            self.assertEqual(fn(self.folder, str(other), *args, source='auto')['file_sources'], [expected, expected])
        out = self.base / '交付'
        plan = delivery.caxa_prepare_delivery(self.folder, str(out), source='auto', include_catalog=False)
        self.assertEqual({d['file']: d['source'] for d in plan['drawings']}, expected)
        self.assertFalse(out.exists())
        result = delivery.caxa_prepare_delivery(self.folder, str(out), source='auto', include_catalog=False,
                                                preview_id=plan['preview_id'])
        self.assertTrue(result['published'])
        for name in expected:
            self.assertEqual((out/name).read_bytes(), (self.root/name).read_bytes())

    def test_excel_uses_resolved_source(self):
        self.decode.side_effect = ValueError('unsupported')
        def save(path, report, check):
            check()
            return {'published': True}
        with patch.object(reports, '_save_excel', side_effect=save) as export:
            result = reports.caxa_export_bom_excel(self.file, str(self.base/'bom.xlsx'), source='auto')
            self.assertEqual(result['source'], 'native_file')
            self.assertIn('原生', export.call_args.args[1]['scope'])
            result = title_excel.caxa_export_titleblocks_excel(self.folder, str(self.base/'title.xlsx'),
                                                               title_fields=['图纸名称'], source='auto')
            self.assertEqual(result['file_sources'], {'A.exb': 'native_file'})

    def test_search_native_all_pages_and_preview_id_guard(self):
        self.decode.side_effect = ValueError('unsupported')
        with patch.object(papers, '_pages', return_value=[sample(b'A'), dict(sample(b'B'), space_name='B')]):
            result = papers.caxa_search_projects([self.folder], '支架', source='auto')
            self.assertEqual({r['space_name'] for r in result['items']}, {'A', 'B'})
            self.assertEqual({r['source'] for r in result['items']}, {'native_file'})
        with patch.object(locator.native_drawing, 'caxa_inspect_native_profile', return_value={'state':'unknown'}) as read:
            with self.assertRaisesRegex(ValueError, 'highlight'):
                locator.caxa_preview_exb(self.file, source='auto', highlight_ids=[1], file_revision=exb._revision(b'A'))
            read.assert_not_called()
            result = locator.caxa_preview_exb(self.file, source='auto')
            self.assertEqual(result.structuredContent['source'], 'native_file')
            read.assert_called_once_with(self.file, exb._revision(b'A'))

    def test_compare_never_mixes_representations(self):
        other = self.root / 'B.exb'
        other.write_bytes(b'B')
        def read(path, data, space, source):
            return dict(cached(path, data, None, space), circles=[])
        with patch.object(review, '_snapshot', side_effect=read) as snapshot:
            result = review.caxa_compare_exb(self.file, str(other), source='auto')
            self.assertEqual(result['source'], 'native_file')
            self.assertEqual([c.args[-1] for c in snapshot.call_args_list], ['offline']*2 + ['native_file']*2)

    def test_writes_never_use_cached_snapshot(self):
        drawing_set.caxa_check_drawing_set(self.folder, source='auto')
        self.copy.side_effect = lambda *a, **kw: ({'state': 'unknown'}, None)
        with patch.object(sheets, '_snapshot', side_effect=AssertionError('cached write')):
            out = str(self.base / 'copy.exb')
            self.assertFalse(sheets.caxa_update_titleblock(self.file, out, 'A', {'图纸名称':'X'})['published'])
            self.assertFalse(sheets.caxa_update_bom(self.file, out, 'A', exb._revision(b'A'), [{'row':1}])['published'])
            self.assertEqual(self.copy.call_count, 2)
            self.assertFalse(Path(out).exists())
