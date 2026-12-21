import copy
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp import reports, title_excel as excel
from caxa_mcp.caxa_controller import CAXAController
from tests.test_batch import BatchFixture
from tests.test_reports import runtime_available


class TitleWorkbookTests(BatchFixture):
    def setUp(self):
        super().setUp()
        self.book = self.base/'填写表.xlsx'
        self.args = dict(folder_path=str(self.root), output_folder=str(self.out), workbook_path=str(self.book))

        def capture(output, report, check):
            check()
            self.tables = [[tab['headers'], *tab['rows']] for tab in report['tabs']]
            output.write_bytes(b'book')
            return {'published': True}

        with patch.object(reports, '_save_excel', side_effect=capture):
            exported = excel.caxa_export_titleblocks_excel(str(self.root), str(self.book), source='native_file')
        self.assertEqual(exported['fields'], ['标题栏：图号', '标题栏：图名', '图框：登记'])
        self.crx_mock.reset_mock()

    def read(self, preview_id=None):
        with patch.object(excel, '_tables', return_value=self.tables):
            return excel.caxa_import_titleblocks_excel(**self.args, preview_id=preview_id)

    def test_sorted_rows_match_files_and_only_changed_copies_are_published(self):
        edit, _ = self.tables
        edit[1], edit[2] = edit[2], edit[1]
        self.assertEqual(self.read()['state'], 'no_changes')
        self.crx_mock.assert_not_called()
        edit[1][2], edit[1][-1] = '0008', '001'
        plan = self.read()
        self.assertEqual((plan['workbook_file_count'], plan['unchanged_count']), (2, 1))
        self.assertEqual([row['file'] for row in plan['drawings']], ['B.exb'])
        self.assertFalse(self.out.exists())
        self.assertFalse(self.writes)
        result = self.read(plan['preview_id'])
        self.assertEqual(result['state'], 'batch_verified', result)
        self.assertEqual(self.writes, [b'B'])
        self.assertEqual(result['drawings'][0]['changes'][1]['new'], '001')
        self.assertEqual([p.name for p in self.out.iterdir()], ['0008-端盖.exb'])
        self.assertEqual((self.root/'B.exb').read_bytes(), b'B')

    def test_bad_rows_or_stale_source_fail_before_native_access(self):
        tables = copy.deepcopy(self.tables)
        for tab, row, col, value in [(0, 1, 0, 'B.exb'), (0, 2, 1, 'Paper2'), (1, 2, 2, '底稿'),
                                     (0, 0, 3, '标题栏：审核'), (0, 1, 3, ''), (0, 1, 3, '=B3'),
                                     (0, 1, 2, '01\n02'), (0, 2, 0, '../B.exb')]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.tables = copy.deepcopy(tables)
                self.tables[tab][row][col] = value
                self.read()
        self.tables = copy.deepcopy(tables)
        self.tables[0].pop()
        with self.assertRaisesRegex(ValueError, 'Files differ'):
            self.read()
        self.tables[1].pop()
        with self.assertRaisesRegex(ValueError, 'baseline'):
            self.read()
        self.tables = tables
        self.tables[0][1][2] = '003'
        (self.root/'A.exb').write_bytes(b'new')
        with self.assertRaisesRegex(ValueError, 'baseline'):
            self.read()
        self.crx_mock.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_native_cache_discrepancy_blocks_even_if_new_value_already_matches(self):
        self.tables[0][1][2] = '001'
        for value in ('原生不同', '001'):
            self.sheets['A']['title'][0]['value'] = value
            plan = self.read()
            self.assertEqual(plan['state'], 'batch_blocked')
            self.assertNotIn('preview_id', plan)
        self.assertFalse(self.writes)

    def test_workbook_revision_is_checked_on_confirmation_and_before_publication(self):
        self.tables[0][1][2] = '001'
        plan = self.read()
        self.book.write_bytes(b'resaved')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.read(plan['preview_id'])
        self.assertFalse(self.writes)
        plan = self.read()

        def edit_during_save(data, fields=None):
            if fields:
                self.book.write_bytes(b'changed during save')
            return self.crx(data, fields)

        self.crx_mock.side_effect = edit_during_save
        failed = self.read(plan['preview_id'])
        self.assertEqual(failed['state'], 'batch_failed')
        self.assertIn('Workbook changed', failed['reason'])
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.base.glob('.caxa-batch-*')))

    def test_protected_unshared_and_ambiguous_fields_are_not_exported(self):
        export = excel.caxa_export_titleblocks_excel
        out = str(self.base/'new.xlsx')
        self.sheets['A']['frame'].append({'name': '登记', 'value': '其他'})
        for args in [dict(title_fields=['审核']), dict(frame_fields=['登记']), dict(title_fields=['图号','图号']),
                     dict(title_fields=['缺少']), dict(files=['A.exb', 'A.exb']), dict(files=[])]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                export(str(self.root), out, source='native_file', **args)
        with patch.object(reports, '_save_excel', return_value={}):
            auto = export(str(self.root), out, source='native_file')
        self.assertEqual(auto['fields'], ['标题栏：图号', '标题栏：图名'])
        self.sheets['B']['paper_count'] = 2
        with self.assertRaisesRegex(ValueError, 'single-page'):
            export(str(self.root), out, source='native_file')
        self.assertFalse(Path(out).exists())

    def test_rejects_non_workbooks_and_embedded_content_before_parser(self):
        with patch.object(reports, '_excel') as reader:
            with self.assertRaisesRegex(ValueError, 'readable'):
                excel._tables(b'not a spreadsheet')
            for name in ('xl/externalLinks/externalLink1.xml', 'xl/vbaProject.bin', 'xl/embeddings/item.bin'):
                buf = BytesIO()
                with ZipFile(buf, 'w') as archive:
                    archive.writestr(name, b'not allowed')
                with self.assertRaisesRegex(ValueError, 'external links'):
                    excel._tables(buf.getvalue())
            reader.assert_not_called()


@skipUnless(runtime_available(), 'requires local spreadsheet runtime')
class TitleExcelStdioTests(IsolatedAsyncioTestCase):
    async def test_real_exb_offline_export_and_unedited_import_without_host(self):
        sample = Path(CAXAController().caxa_path).parent.parent/'Samples'/'RS250_R2'/'RS250-1.exb'
        if not find_spec('ezexb') or not sample.is_file():
            self.skipTest('Requires vendor sample and EXB extra')
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()/'原图'
            folder.mkdir()
            shutil.copyfile(sample, folder/sample.name)
            book, out = folder.parent/'标题栏.xlsx', folder.parent/'副本'
            entry = Path(__file__).resolve().parents[1]/'server.py'
            endpoint = StdioServerParameters(command=sys.executable, args=['-B', '-u', str(entry)])
            async with stdio_client(endpoint) as streams, ClientSession(*streams) as session:
                await session.initialize()
                scan = await session.call_tool('caxa_scan_titleblock_templates', dict(
                    folder_path=str(folder), reference_file=sample.name))
                self.assertFalse(scan.isError, scan.content[0].text[:400])
                group = scan.structuredContent['groups']['items'][0]
                self.assertFalse(any(group['difference'].values()))
                self.assertEqual(group['files'], [sample.name])
                export = await session.call_tool('caxa_export_titleblocks_excel', dict(
                    **group['export_args'], output_path=str(book)))
                self.assertFalse(export.isError, export.content[0].text[:400])
                self.assertIn('标题栏：图纸编号', export.structuredContent['fields'])
                self.assertIn('图框：登记', export.structuredContent['fields'])
                result = await session.call_tool('caxa_import_titleblocks_excel', dict(
                    folder_path=str(folder), workbook_path=str(book), output_folder=str(out)))
                self.assertFalse(result.isError, result.content[0].text[:400])
                self.assertEqual(result.structuredContent['state'], 'no_changes')
                self.assertFalse(out.exists())
                self.assertEqual(sample.read_bytes(), (folder/sample.name).read_bytes())
