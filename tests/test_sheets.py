import json
from importlib.util import find_spec
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp import native, sheets
from caxa_mcp.caxa_controller import CAXAController


class SheetTests(TestCase):
    def test_grid_preserves_blanks_and_rejects_collisions_and_rotations(self):
        def text(x, value, angle=0):
            return SimpleNamespace(insertion=(x, 0), rotation=angle, contents=value)
        self.assertEqual(sheets._cells([-9, -6, -3, 0], [text(-8, '4'), text(-2, '铜')]), ['4', '', '铜'])
        for items in ([text(1, 'a'), text(2, 'b')], [text(3, 'a')], [text(1, 'a', 1)], [text(-1, 'a')]):
            self.assertIsNone(sheets._cells([0, 3, 4], items))

    def test_partial_ambiguous_and_non_numeric_quantities_do_not_become_totals(self):
        stats = sheets._statistics(['序号', '数量', '材料'], [['03', '2.5', '钢'], ['03', '一套', '钢'], None])
        self.assertEqual(stats['duplicate_serials'], ['03'])
        self.assertEqual(stats['unresolved_quantity_rows'], [2, 3])
        self.assertIsNone(stats['quantity_total'])
        self.assertEqual(stats['known_quantity_by_material'], {'钢': '2.5'})
        self.assertIsNone(sheets._statistics(['数量', '用量'], [['2', '3']])['quantity_total'])
        self.assertIsNone(sheets._statistics([], [])['quantity_total'])

    def test_native_requires_capability_and_rejects_wrong_path_or_page(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'title.exb'
            path.touch()
            status = {'state': 'ready', 'pid': 111, 'capabilities': ['open_exb']}
            with patch.object(native, 'caxa_native_status', return_value=status), patch.object(native, '_submit') as submit:
                self.assertEqual(native.read_sheet(str(path))['reason'], 'plugin_update_required')
                submit.assert_not_called()
                status['capabilities'].append('read_sheet')
                for name, space in [('other.exb', 'Paper1'), ('title.exb', 'model')]:
                    submit.return_value = {'state': 'sheet_read', 'space_name': space, 'document_path': str(path.parent / name),
                                           'title': ['other'], 'bom': {'rows': []}}
                    receipt = sheets.caxa_inspect_drawing_info(str(path), 'Paper1', 'native')
                    self.assertEqual(receipt['state'], 'not_verified')
                    self.assertNotIn('title', receipt)
                    self.assertNotIn('bom', receipt)

    def test_changed_revision_refuses_mixed_pages(self):
        with patch.object(sheets, '_snapshot', return_value={'state': 'sheet_read', 'revision': 'new'}):
            for rev in (None, 'old'):
                with self.assertRaisesRegex(ValueError, 'revision'):
                    sheets.caxa_read_bom('a.exb', offset=1, revision=rev)


class SheetStdioTests(IsolatedAsyncioTestCase):
    async def test_vendor_drawing_info_and_bom_through_main_server(self):
        root = Path(CAXAController().caxa_path).parent.parent / 'Samples'
        samples = [('RS250_R2/RS250.exb', 33, '137'), ('S00-000/HM-00.exb', 8, '8'),
                   ('samples07.exb', 31, '39'), ('Mng/Pic8.exb', 0, None)]
        if not find_spec('ezexb') or not all((root / n).is_file() for n, _, _ in samples):
            self.skipTest('Requires CAXA vendor examples and the EXB extra')
        entry = Path(__file__).resolve().parents[1] / 'server.py'
        async with stdio_client(StdioServerParameters(command=sys.executable, args=['-B', str(entry)])) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()

                async def call(tool, **args):
                    result = await session.call_tool(tool, args)
                    self.assertFalse(result.isError, result.content[0].text[:250])
                    return result.structuredContent or json.loads(result.content[0].text)

                for name, count, quantity in samples:
                    path = str(root / name)
                    before = Path(path).read_bytes()
                    sheet = await call('caxa_inspect_drawing_info', file_path=path)
                    self.assertFalse(sheet['reader_complete'])
                    self.assertEqual(sheet['source'], 'offline')
                    self.assertTrue(sheet['title'][0]['block'].startswith('*TITLE'))
                    self.assertTrue(sheet['frame'][0]['block'].startswith('*FRAME'))
                    result = await call('caxa_read_bom', file_path=path, revision=sheet['revision'], limit=2)
                    if count:
                        self.assertEqual(result['statistics']['row_count'], count)
                        self.assertEqual(result['statistics']['quantity_total'], quantity)
                        self.assertEqual(result['rows']['next_offset'], 2)
                    else:
                        self.assertEqual(result['state'], 'bom_not_found')
                    if count == 33:
                        self.assertEqual(sheet['callouts']['items'][0], ['1'])
                        self.assertEqual(len(sheet['frame'][0]['fields']), 8)
                        self.assertEqual(sheet['title'][0]['fields'][2]['value'], 'RS250')
                        tail = await call('caxa_read_bom', file_path=path, offset=31, revision=sheet['revision'])
                        self.assertEqual(tail['rows']['items'][0][1:5], ['', '圆锥滚子轴承', '4', ''])
                        self.assertIsNone(tail['rows']['next_offset'])
                    self.assertEqual(before, Path(path).read_bytes())


class SheetFillTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.source, self.output = root / '原图.exb', root / '填写 副本.exb'
        self.source.write_bytes(b'original')
        self.args = dict(file_path=str(self.source), output_path=str(self.output), space_name='Paper1',
                         title_fields={'图号': 'NEW'}, frame_fields={'登记': '甲'})
        self.sheet = dict(state='sheet_read', paper_count=1, space_name='Paper1', paper_scale=1,
                          title=[{'index': 0, 'name': '图号', 'value': 'OLD'}],
                          frame=[{'index': 0, 'name': '图号', 'value': 'OLD'},
                                 {'index': 1, 'name': '登记', 'value': ''}],
                          callouts=[['1']], callouts_truncated=False, scanned_entities=10,
                          bom={'headers': ['数量'], 'rows': [['3']]})
        self.saved = {**self.sheet, 'title': [{'index': 0, 'name': '图号', 'value': 'NEW'}],
                      'frame': [self.sheet['frame'][0], {'index': 1, 'name': '登记', 'value': '甲'}]}
        mock = patch.object(native, 'sheet_copy', return_value=(self.sheet, None))
        self.copy = mock.start()
        self.addCleanup(mock.stop)

    def preview(self):
        plan = sheets.caxa_update_titleblock(**self.args)
        self.assertEqual(plan['state'], 'preview')
        self.assertFalse(self.output.exists())
        self.assertEqual([c['old'] for c in plan['changes']], ['OLD', ''])
        return plan['preview_id']

    def test_preview_changes_only_requested_fields_and_never_overwrites(self):
        key = self.preview()
        self.copy.side_effect = [(self.sheet, None), (self.saved, b'saved')]
        result = sheets.caxa_update_titleblock(**self.args, preview_id=key)
        self.assertTrue(result['published'])
        self.assertEqual(self.output.read_bytes(), b'saved')
        self.assertEqual(self.source.read_bytes(), b'original')
        self.assertEqual(self.copy.call_args.args[1], 'Paper1\nT\t图号\tNEW\nF\t登记\t甲')
        with self.assertRaises(FileExistsError):
            sheets.caxa_update_titleblock(**self.args, preview_id=key)

    def test_old_preview_rejects_changed_file_or_input(self):
        key = self.preview()
        for args in ({'title_fields': {'图号': 'other'}}, {'output_path': str(self.output.with_name('new.exb'))}):
            with self.assertRaisesRegex(ValueError, 'Preview again'):
                sheets.caxa_update_titleblock(**{**self.args, **args}, preview_id=key)
        self.source.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            sheets.caxa_update_titleblock(**self.args, preview_id=key)
        self.assertTrue(all(len(c.args) == 1 for c in self.copy.call_args_list))
        self.assertFalse(self.output.exists())

    def test_wrong_paper_protected_missing_duplicate_and_empty_fields_fail_closed(self):
        for name, value in [('批准', '甲'), ('图号', ''), ('图号', 'x\nF\t登记\ty'), ('不存在', 'abc')]:
            with self.assertRaises(ValueError):
                sheets.caxa_update_titleblock(**{**self.args, 'title_fields': {name: value}})
        for patch_data in ({'paper_count': 2}, {'space_name': 'model'}, {'callouts_truncated': True},
                           {'title': self.sheet['title'] * 2}):
            self.copy.return_value = {**self.sheet, **patch_data}, None
            with self.assertRaises(ValueError):
                sheets.caxa_update_titleblock(**self.args)
        self.assertFalse(self.output.exists())

    def test_unrequested_frame_or_bom_changes_prevent_publication(self):
        key = self.preview()
        for changed in ({'frame': self.sheet['frame']}, {'bom': None}, {'paper_scale': 2}, {'callouts': []}):
            self.copy.side_effect = [(self.sheet, None), ({**self.saved, **changed}, b'saved')]
            with self.assertRaisesRegex(ValueError, 'after EXB reopen'):
                sheets.caxa_update_titleblock(**self.args, preview_id=key)
            self.assertFalse(self.output.exists())

    def test_late_source_change_or_destination_collision_is_not_published(self):
        key = self.preview()
        for target in (self.output, self.source):
            def changed(data, fields=None):
                if not fields:
                    return self.sheet, None
                target.write_bytes(b'concurrent edit')
                return self.saved, b'new'
            self.copy.side_effect = changed
            with self.assertRaises((ValueError, FileExistsError)):
                sheets.caxa_update_titleblock(**self.args, preview_id=key)
            self.assertEqual(target.read_bytes(), b'concurrent edit')
            if target == self.output:
                self.output.unlink()
        self.assertFalse(self.output.exists())

    def test_uncertain_crx_result_is_never_retried_or_published(self):
        key = self.preview()
        self.copy.reset_mock()
        self.copy.side_effect = [(self.sheet, None), ({'state': 'outcome_unknown', 'request_id': 'abc'}, None)]
        result = sheets.caxa_update_titleblock(**self.args, preview_id=key)
        self.assertEqual((result['state'], result['published'], self.copy.call_count), ('outcome_unknown', False, 2))
        self.assertFalse(self.output.exists())

    def test_mixed_units_do_not_produce_one_total(self):
        result = sheets._statistics(['数量', '单位'], [['2', '件'], ['3', '米']])
        self.assertTrue(result['mixed_units'])
        self.assertIsNone(result['quantity_total'])
        self.assertIsNone(result['known_quantity_subtotal'])
