from importlib.util import find_spec
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp import exb_workflow as exb, reports, sheets
from caxa_mcp.caxa_controller import CAXAController


def runtime_available():
    try:
        return reports._node().is_file()
    except RuntimeError:
        return False


def report(headers, rows):
    return reports._bom_report({'headers': headers, 'rows': rows}, sheets._statistics(headers, rows))


class ReportTests(TestCase):
    def test_units_invalid_amounts_and_explicit_sourcing(self):
        data = report(['序号', '数量', '材料', '单位', '来源', '备注'], [
            ['01', '0', '45', '件', '', '外购'], ['01', '2.75', '45', 'kg', '自制', ''],
            ['02', '一套', '', '件', '自制', '外购'], ['03', '4', '', '件', '', '不外购'], None])
        self.assertIsNone(data['total'])
        self.assertIn('序号重复', data['rows'][0][-1])
        self.assertIn('单元格未定位', data['rows'][-1][-1])
        totals = {(g['kind'], g['label'], g['unit']): g['total'] for g in data['groups']}
        self.assertEqual(totals['材料', '45', '件'], 0)
        self.assertEqual(totals['采购', '外购', '件'], 0)
        self.assertEqual(totals['材料', '45', 'kg'], 2.75)
        self.assertIsNone(totals['采购', '待核对', '件'])
        self.assertEqual(totals['采购', '未标明', '件'], 4)

    def test_ambiguous_units_and_large_decimals_never_produce_false_totals(self):
        headers, rows = ['单位', '计量单位', '数量'], [['件', 'kg', '4']]
        self.assertIsNone(sheets._statistics(headers, rows)['quantity_total'])
        self.assertTrue(all(g['total'] is None for g in report(headers, rows)['groups']))
        self.assertIsNone(report(['数量'], [['123456789012345.67']])['total'])
        self.assertEqual(report(['数量'], [['2.5'], ['0']])['total'], 2.5)

    def test_output_and_source_guards(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src, out = root / 'input.exb', root / 'out.xlsx'
            src.write_bytes(b'old')
            sheet = {'state': 'sheet_read', 'scope': 'stored_display_only', 'space_name': 'A',
                     'revision': exb._revision(b'old'), 'tables': []}
            def export(**args):
                return reports.caxa_export_bom_excel(str(src), str(out), **args)
            with patch.object(sheets, '_snapshot', return_value=sheet), patch.object(reports, '_node') as node:
                self.assertEqual(export()['state'], 'bom_not_found')
                with self.assertRaisesRegex(ValueError, 'revision'):
                    export(revision='stale')
                sheet['tables'] = [{'error': 'ambiguous_cached_header'}]
                self.assertEqual(export()['state'], 'bom_unresolved')
                node.assert_not_called()
                sheet['tables'] = [{'headers': ['数量'], 'rows': [['4']]}]
                def change_output(args, **kwargs):
                    Path(args[-1]).write_bytes(b'staged')
                    src.write_bytes(b'changed')
                    return reports.subprocess.CompletedProcess(args, 0)
                with patch.object(reports.subprocess, 'run', side_effect=change_output):
                    with self.assertRaisesRegex(ValueError, 'Source EXB changed'):
                        export()
                self.assertFalse(out.exists())
                out.write_bytes(b'keep')
                with self.assertRaises(FileExistsError):
                    export()
                self.assertEqual(out.read_bytes(), b'keep')
                for path in ['bad.xls', 'x.exb', 'foo:stream.xlsx']:
                    with self.assertRaises(ValueError):
                        reports._output(str(root / path))

    @skipUnless(runtime_available(), 'requires local spreadsheet runtime')
    def test_literal_text_and_unresolved_rows_survive_saved_workbook(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp).resolve() / '导出.xlsx'
            data = report(['代号', '数量', '材料', '备注'], [
                ['0007', '0', '=1+2', '@x'], ['005', '2.5', 'T*', '外购'],
                ['+5', '未定', 'Q', '待定'], None])
            reports._save_excel(target, dict(data, title='混合', scope='测试'), lambda: None)
            with ZipFile(target) as z:
                detail = ET.fromstring(z.read('xl/worksheets/sheet2.xml'))
                self.assertFalse(detail.findall('.//{*}f'))
                self.assertNotIn('xl/externalLinks/', ' '.join(z.namelist()))
                strings = [t.text for t in detail.findall('.//{*}t')]
                strings.extend(c.findtext('{*}v') for c in detail.findall('.//{*}c[@t="str"]'))
                if 'xl/sharedStrings.xml' in z.namelist():
                    strings.extend(t.text for t in ET.fromstring(z.read('xl/sharedStrings.xml')).findall('.//{*}t'))
                self.assertIn('=1+2', strings)
                self.assertIn('0007', strings)


class ReportStdioTests(IsolatedAsyncioTestCase):
    @skipUnless(runtime_available() and find_spec('ezexb'), 'requires local spreadsheet runtime and EXB')
    async def test_real_bom_export(self):
        root = Path(CAXAController().caxa_path).parent.parent / 'Samples' / 'RS250_R2'
        src = root / 'RS250.exb'
        if not src.is_file():
            self.skipTest('requires the vendor RS250 assembly')
        entry = Path(__file__).resolve().parents[1] / 'server.py'
        before = src.read_bytes()
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / 'RS250 明细.xlsx'
            server = StdioServerParameters(command=sys.executable, args=['-B', '-u', str(entry)], cwd=tmp)
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                args = {'file_path': str(src), 'output_path': str(output)}
                response = await session.call_tool('caxa_export_bom_excel', args)
                self.assertFalse(response.isError, response.content[0].text[:300])
                result = response.structuredContent or json.loads(response.content[0].text)
                self.assertEqual(result['statistics']['row_count'], 33)
                self.assertEqual(result['excel_total'], 137)
                bought = next(g for g in result['procurement'] if g['label'] == '外购')
                self.assertEqual((bought['rows'], bought['total']), (14, 106))
                self.assertTrue(result['published'])
                self.assertEqual(result['output_revision'], exb._revision(output.read_bytes()))
                with ZipFile(output) as z:
                    summary = ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
                    cell = summary.find('.//{*}c[@r="C6"]')
                    self.assertIn('SUM(', cell.findtext('{*}f'))
                    self.assertEqual(cell.findtext('{*}v'), '137')
                    detail = ET.fromstring(z.read('xl/worksheets/sheet2.xml'))
                    self.assertEqual(len(detail.findall('.//{*}row')), 34)
                    self.assertFalse(detail.findall('.//{*}f'))
        self.assertEqual(before, src.read_bytes())
