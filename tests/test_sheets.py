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
