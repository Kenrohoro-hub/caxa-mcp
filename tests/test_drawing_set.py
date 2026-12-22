from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp import drawing_set, reports, sheets
from caxa_mcp.caxa_controller import CAXAController
from tests.test_reports import runtime_available


def snapshot(number, rows=None):
    fields = [{'name': '图纸编号', 'value': number}, {'name': '图纸名称', 'value': '支架'},
              {'name': '材料', 'value': 'HT200'}]
    return {'state': 'sheet_read', 'title': [{'fields': fields}], 'revision': number, 'space_name': 'A',
            'tables': [] if rows is None else [
                {'headers': ['序号', '代号', '名称', '材料', '数量', '备注'], 'rows': rows}]}


class SetTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def check(self, **kwargs):
        return drawing_set.caxa_check_drawing_set(str(self.root), **kwargs)

    def test_file_number_priority_failures_and_pagination(self):
        records = {'总图': snapshot('总图', [
            ['1', 'a', '不同名称', 'Q235', '2', ''], ['1', 'B', '', '', '1', ''],
            ['3', 'C', '', '', '1', ''], ['4', 'GB/T 123', '', '', '3', ''],
            ['5', 'D', '', '', '1', '外购'], ['6', 'E', '', '', '1', ''],
            ['7', '总图', '', '', '2', ''], ['8', '', '', '', '一件', ''], None]),
            'A': snapshot('A'), 'B': snapshot(''), 'C': snapshot('C'), '副本': snapshot('c')}
        for name in records:
            (self.root / (name+'.exb')).touch()
        with patch.object(sheets, '_snapshot', side_effect=lambda path,*args: records[Path(path).stem]):
            result = self.check(limit=2)
            self.assertEqual(result['state'], 'drawing_set_partial')
            self.assertFalse(result['published'])
            self.assertEqual(result['match_counts'], dict(matched=1, filename_only=1, multiple_matches=1,
                standard=1, external=1, unmatched=1, self_reference=1, no_code=1, row_unresolved=1))
            for key, count in [('duplicate_number', 2), ('duplicate_serial', 2), ('material_differs', 1),
                               ('name_differs', 1), ('invalid_quantity', 1), ('missing_number', 1)]:
                self.assertEqual(result['issue_counts'][key], count)
            self.assertEqual(result['issues']['next_offset'], 2)
            page = self.check(offset=2, revision=result['revision'])
            self.assertEqual(page['issues']['offset'], 2)
            with self.assertRaisesRegex(ValueError, 'revision'):
                self.check(offset=1)
            (self.root/'B.exb').write_bytes(b'new')
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.check(offset=2, revision=result['revision'])

    def test_field_checks_distinguish_exact_empty_missing_hidden_and_unreadable(self):
        sheet = snapshot('A')
        sheet['title'][0]['fields'].extend(dict(name='阶段标记'+n, value=v) for n, v in
                                            [('Ⅰ', ''), ('Ⅱ', 'S'), ('Ⅲ', 'D'), ('Ⅳ', None)])
        sheet['frame'] = [{'hidden': True, 'fields': [{'name': '登记', 'value': ''}]}]
        (self.root/'A.exb').touch()
        (self.root/'B.exb').touch()
        with patch.object(sheets, '_snapshot', side_effect=[sheet, ValueError('unreadable')]):
            result = self.check(expected_title_fields={'阶段标记Ⅰ': '', '阶段标记Ⅱ': 'S', '阶段标记Ⅲ': 'd',
                                                       '阶段标记Ⅳ': '', '登记': ''}, expected_frame_fields={'登记': ''})
        self.assertEqual(result['field_check_counts'], {'unresolved': 2})
        self.assertEqual(result['issue_counts'], {'unreadable': 1, 'field_differs': 1, 'field_unreadable': 1,
                                                  'field_missing': 2})
        wrong, = [i for i in result['issues']['items'] if i['issue'] == 'field_differs']
        self.assertEqual((wrong['field'], wrong['expected'], wrong['actual']), ('阶段标记Ⅲ', 'd', 'D'))

    def test_duplicate_fields_and_rule_change_on_next_page(self):
        (self.root/'A.exb').touch()
        sheet = snapshot('A')
        sheet['frame'] = [{'fields': [{'name': '登记', 'value': ''}]*2}]
        with patch.object(sheets, '_snapshot', return_value=sheet):
            first = self.check(expected_frame_fields={'登记': ''})
            self.assertEqual(first['issue_counts'], {'field_ambiguous': 1})
            self.assertEqual(first['state'], 'drawing_set_partial')
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.check(expected_frame_fields={'登记': 'x'}, revision=first['revision'], offset=1)
            sheet['frame'] = [{'fields': []}, {'fields': [{'name': '登记', 'value': ''}]}]
            self.assertEqual(self.check(expected_frame_fields={'登记': ''})['issue_counts'], {'field_ambiguous': 1})
            for fields in [{}, {' ': ''}, {'图号': 'a\nb'}, {str(i): '' for i in range(17)}]:
                with self.assertRaises(ValueError):
                    self.check(expected_title_fields=fields)

    def test_nonrecursive_default_ambiguous_fields_and_read_failure(self):
        path = self.root / 'part.EXB'
        path.touch()
        (self.root/'子图').mkdir()
        (self.root/'子图'/'坏图.exb').touch()
        sheet = snapshot('A')
        sheet['title'][0]['fields'].append({'name': '图号', 'value': 'B'})
        sheet['tables'] = [{'hidden': True}, {'error': 'bad_header'}]
        with patch.object(sheets, '_snapshot', return_value=sheet):
            result = self.check()
            self.assertEqual(result['file_count'], 1)
            self.assertNotIn('number', result['drawings'][0])
            self.assertEqual(result['issue_counts']['ambiguous_title'], 1)
            self.assertEqual(result['issue_counts']['hidden_table'], 1)
            self.assertEqual([i['table_index'] for i in result['issues']['items'] if 'table_index' in i], [0, 1])
        with patch.object(sheets, '_snapshot', side_effect=[snapshot('A'), ValueError('bad EXB')]):
            result = self.check(recursive=True)
            self.assertEqual(result['file_count'], 2)
            self.assertEqual(result['read_count'], 1)
            self.assertEqual(result['state'], 'drawing_set_partial')
            self.assertEqual(result['issue_counts']['unreadable'], 1)

    def test_native_unknown_stops_without_retry_or_workbook(self):
        for name in ['a.exb', 'b.exb']:
            (self.root / name).touch()
        failure = {'state': 'outcome_unknown', 'request_id': 'known'}
        with patch.object(sheets, '_snapshot', return_value=failure) as read, patch.object(reports, '_save_excel') as save:
            result = self.check(source='native_file', output_path=str(self.root / 'report.xlsx'))
            self.assertEqual(result['request_id'], 'known')
            self.assertFalse(result['scan_complete'])
            read.assert_called_once()
            save.assert_not_called()

    def test_empty_over_limit_and_linked_scope(self):
        with self.assertRaisesRegex(ValueError, 'No EXB'):
            self.check()
        with patch.object(drawing_set, '_entries', return_value=(self.root / f'{i}.exb' for i in range(129))), \
             patch.object(Path, 'lstat', return_value=Path(__file__).stat()):
            with self.assertRaisesRegex(ValueError, '128'):
                drawing_set._inventory(self.root, False)
        path = self.root / 'link.exb'
        path.touch()
        fake = os.stat_result((0o120777,) + (0,)*9)
        with patch.object(Path, 'lstat', return_value=fake):
            with self.assertRaisesRegex(ValueError, 'Linked'):
                drawing_set._inventory(self.root, False)

    def test_file_appears_during_export(self):
        (self.root/'A.exb').touch()
        def export(path, report, validate):
            (self.root/'new.exb').touch()
            validate()
        with patch.object(sheets, '_snapshot', return_value=snapshot('A')), patch.object(reports, '_save_excel', side_effect=export):
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.check(output_path=str(self.root/'out.xlsx'))
            self.assertFalse((self.root/'out.xlsx').exists())


class SetStdioTests(IsolatedAsyncioTestCase):
    @skipUnless(find_spec('ezexb'), 'requires EXB reader')
    async def test_check_and_guard_delivery_through_stdio(self):
        sample = Path(CAXAController().caxa_path).parent.parent/'Samples/RS250_R2/RS250-1.exb'
        if not sample.is_file():
            self.skipTest('requires vendor RS250 drawing')
        entry = Path(__file__).resolve().parents[1] / 'server.py'
        with TemporaryDirectory() as tmp:
            root, dest = Path(tmp)/'样图', Path(tmp)/'交付'
            root.mkdir()
            shutil.copyfile(sample, root/sample.name)
            server = StdioServerParameters(command=sys.executable, args=['-B', '-u', str(entry)], cwd=tmp)
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                async def call(tool, **options):
                    result = await session.call_tool(tool, {'folder_path': str(root), **options})
                    self.assertFalse(result.isError, result.content[0].text[:300])
                    return result.structuredContent or json.loads(result.content[0].text)
                options = dict(expected_title_fields={'阶段标记S': '', '阶段标记A': 'S', '阶段标记B': 'D'},
                               expected_frame_fields={'登记': ''})
                checked = await call('caxa_check_drawing_set', **options)
                self.assertEqual(checked['field_check_counts'], {'differs': 1})
                self.assertEqual(checked['issue_counts']['field_differs'], 2)
                options.update(output_folder=str(dest), include_catalog=False)
                blocked = await call('caxa_prepare_delivery', **options)
                self.assertEqual(blocked['state'], 'delivery_blocked')
                self.assertFalse(dest.exists())
                options['expected_title_fields'] = {'图纸编号': 'RS250-1', '阶段标记S': ''}
                plan = await call('caxa_prepare_delivery', **options)
                result = await call('caxa_prepare_delivery', preview_id=plan['preview_id'], **options)
                self.assertEqual(result['state'], 'delivery_verified')
                self.assertEqual((dest/sample.name).read_bytes(), sample.read_bytes())
                self.assertEqual((root/sample.name).read_bytes(), sample.read_bytes())

    @skipUnless(runtime_available() and find_spec('ezexb'), 'requires spreadsheet runtime and EXB')
    async def test_real_drawing_set_and_report(self):
        root = Path(CAXAController().caxa_path).parent.parent / 'Samples' / 'RS250_R2'
        if not (root/'RS250-5.exb').is_file():
            self.skipTest('requires vendor RS250 drawings')
        entry = Path(__file__).resolve().parents[1] / 'server.py'
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / '检查.xlsx'
            for name in ['RS250.exb', 'RS250-1.exb', 'RS250-5.exb']:
                shutil.copyfile(root / name, Path(tmp) / name)
            before = {p: p.read_bytes() for p in Path(tmp).glob('*.exb')}
            server = StdioServerParameters(command=sys.executable, args=['-B', '-u', str(entry)], cwd=tmp)
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                response = await session.call_tool('caxa_check_drawing_set', {'folder_path': tmp, 'limit': 1, 'output_path': str(out)})
                self.assertFalse(response.isError, response.content[0].text[:300])
                result = response.structuredContent or json.loads(response.content[0].text)
                self.assertEqual(result['match_counts']['matched'], 1)
                self.assertEqual(result['match_counts']['filename_only'], 1)
                self.assertEqual(result['match_counts']['unmatched'], 15)
                self.assertEqual(result['issues']['next_offset'], 1)
                self.assertTrue(result['published'])
                self.assertEqual(result['offline_cache'], {'parsed': 3, 'reused': 0})
                more = await session.call_tool('caxa_check_drawing_set',
                    {'folder_path': tmp, 'limit': 1, 'offset': 1, 'revision': result['revision']})
                self.assertFalse(more.isError, more.content[0].text[:300])
                page = more.structuredContent or json.loads(more.content[0].text)
                self.assertEqual(page['offline_cache'], {'parsed': 0, 'reused': 3})
                self.assertEqual(page['issues']['offset'], 1)
                with ZipFile(out) as z:
                    for idx, count in enumerate([result['issues']['count'], 3, 33], 1):
                        data = ET.fromstring(z.read(f'xl/worksheets/sheet{idx}.xml'))
                        self.assertEqual(len(data.findall('.//{*}row')), count+1)
                        self.assertFalse(data.findall('.//{*}f'))
            self.assertEqual(before, {p: p.read_bytes() for p in Path(tmp).glob('*.exb')})
