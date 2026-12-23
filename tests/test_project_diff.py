from importlib.util import find_spec
import json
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
from caxa_mcp import exb_workflow as exb, project_diff, sheets
from caxa_mcp.caxa_controller import CAXAController
from tests.test_assembly import row
from tests.test_drawing_set import snapshot
from tests.test_reports import runtime_available


class ProjectDiffTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.old, self.new = [Path(tmp.name).resolve() / d for d in ('旧', '新')]
        self.records = {}
        for root in (self.old, self.new):
            root.mkdir()
            self.put(root, 'A', 'A', [row('B', '2')])
            self.put(root, 'B', 'B', [row('C', '1')])
            self.put(root, 'C', 'C')
        mock = patch.object(sheets, '_snapshot', side_effect=lambda path, *args: self.records[Path(path)])
        mock.start()
        self.addCleanup(mock.stop)

    def put(self, root, name, number, rows=None):
        path = root / (name + '.exb')
        data = json.dumps([number, rows]).encode()
        path.write_bytes(data)
        self.records[path] = dict(snapshot(number, rows), frame=[], revision=exb._revision(data))
        return self.records[path]

    def compare(self, **kw):
        return project_diff.caxa_compare_drawing_sets(str(self.old), str(self.new), **kw)

    def test_title_bom_and_ancestor_paths(self):
        self.put(self.new, 'B', 'B', [row('C', '3')])
        self.put(self.new, 'C', 'C')['title'][0]['fields'][2]['value'] = 'Q235'
        result = self.compare()
        self.assertEqual(result['counts'], {'title': 1, 'bom_row': 1})
        self.assertEqual(result['changes']['items'][0]['changed_columns'], ['数量'])
        self.assertEqual(result['impacts']['count'], 6)
        path = next(i for i in result['impacts']['items'] if len(i['path']) == 3)
        self.assertEqual(path['path'], ['A.exb', 'B.exb', 'C.exb'])
        self.assertEqual([r['row'] for r in path['links']], [1, 1])
        self.assertFalse(result['full_drawing_verified'])

    def test_no_rename_by_filename_or_duplicate_title(self):
        self.put(self.new, 'C', '')
        self.put(self.new, 'alias', 'B')
        r = self.compare()
        self.assertEqual(r['changed_numbers'], 0)
        self.assertEqual(r['impacts']['count'], 0)
        self.assertEqual(r['state'], 'comparison_partial')
        self.assertIn('filename_only', {i['issue'] for i in r['issues']['items']})
        self.assertIn('duplicate_number', {i['issue'] for i in r['issues']['items']})

    def test_unknown_table_changes_are_not_a_clean_comparison(self):
        self.put(self.new, 'B', 'B', [row('C', '2'), row('C', '3')])
        r = self.compare()
        self.assertEqual(r['counts'], {'other_bytes_changed': 1})
        self.assertIn('unresolved_bom', {i['issue'] for i in r['issues']['items']})
        self.assertFalse(any(i['side'] == 'after' and i['number'] == 'C' for i in r['impacts']['items']))

    def test_renumber_history_separates_link_and_later_quantity(self):
        self.put(self.new, 'B', 'B', [row('D','1')])
        (self.new/'C.exb').unlink()
        self.put(self.new, 'D', 'D')
        manifest = self.new/'changes.json'
        def entry(a,b):
            old, new = self.old/(a+'.exb'), self.new/(b+'.exb')
            return dict(file=old.name, output_name=new.name, old_number=a, number=b,
                        source_revision=self.records[old]['revision'], output_revision=self.records[new]['revision'])
        plan = dict(operation='renumber_drawing_set', number_map={'C':'D'}, drawings=[entry('C','D'),entry('B','B')])
        manifest.write_text(json.dumps(plan),'utf8')
        result = self.compare(renumber_manifest=str(manifest))
        self.assertEqual(result['counts'], {'renumbered':1, 'reference_updated':1})
        self.assertEqual(result['changed_numbers'],2)
        self.assertEqual(result['impacts']['count'],6)
        self.put(self.new, 'B', 'B', [row('D','5')])
        result = self.compare(renumber_manifest=str(manifest))
        self.assertEqual(result['counts']['bom_row'],1)
        item = next(c for c in result['changes']['items'] if c.get('changed_columns') == ['数量'])
        self.assertEqual(item['after']['数量'],'5')
        self.assertIn('changed_since_renumber',[i['issue'] for i in result['issues']['items']])
        for bad in (dict(plan,drawings=plan['drawings']*2),dict(plan,number_map={'C':'X'})):
            manifest.write_text(json.dumps(bad),'utf8')
            with self.assertRaises(ValueError):
                self.compare(renumber_manifest=str(manifest))
        manifest.write_text(json.dumps(plan),'utf8')
        self.put(self.old,'B','B',[row('C','7')])
        with self.assertRaises(ValueError):
            self.compare(renumber_manifest=str(manifest))

    def test_cycle_is_bounded_and_reported(self):
        self.put(self.new, 'C', 'C', [row('A', '1')])
        r = self.compare()
        self.assertIn('cycle', {i['issue'] for i in r['issues']['items']})
        self.assertEqual(r['impacts']['count'], 4)

    def test_revision_scope_and_stale_export(self):
        self.assertEqual(self.compare()['state'], 'projects_compared')
        self.put(self.old, 'D', 'D')
        self.put(self.new, 'E', 'E')
        first = self.compare(limit=1)
        self.assertEqual(first['counts'], {'added': 1, 'removed': 1})
        self.assertEqual(self.compare(revision=first['revision'], offset=1)['changes']['items'][0]['number'], 'E')
        for kw in ({'offset': 1}, {'limit': 0}, {'revision': first['revision'], 'recursive': True},
                   {'offset': 1, 'revision': first['revision'], 'output_path': 'x.xlsx'}):
            with self.assertRaises(ValueError):
                self.compare(**kw)
        self.put(self.old, 'C', 'G')
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.compare(revision=first['revision'])
        with self.assertRaisesRegex(ValueError, 'distinct'):
            project_diff.caxa_compare_drawing_sets(str(self.old), str(self.old))
        def save(path, report, check):
            self.put(self.new, 'F', 'F')
            check()
        with patch.object(project_diff.reports, '_save_excel', side_effect=save):
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.compare(output_path=str(self.old.parent / 'diff.xlsx'))

    def test_native_unknown_is_not_retried_or_exported(self):
        with patch.object(sheets, '_snapshot', return_value={'state': 'outcome_unknown', 'request_id': 'abc'}) as read:
            r = self.compare(source='native_file', output_path=str(self.old.parent / 'report.xlsx'))
            self.assertEqual((r['side'], r['request_id'], r['published']), ('before', 'abc', False))
            read.assert_called_once()


class ProjectStdioTests(IsolatedAsyncioTestCase):
    @skipUnless(find_spec('ezexb'), 'requires EXB reader')
    async def test_real_projects_rename_add_remove_and_report(self):
        source = Path(CAXAController().caxa_path).parent.parent / 'Samples' / 'S00-000'
        if not (source / 'HM-00-02-0201.exb').is_file():
            self.skipTest('requires vendor S00-000 drawings')
        with TemporaryDirectory() as tmp:
            before, after = Path(tmp) / '旧版本', Path(tmp) / '新版本'
            for root in (before, after):
                root.mkdir()
                for name in ('HM-00', 'HM-00-02', 'HM-00-02-0201', 'HM-00-0001' if root == before else 'HM-00-0004'):
                    filename = '改名.exb' if root == after and name == 'HM-00-02-0201' else name + '.exb'
                    shutil.copyfile(source / (name + '.exb'), root / filename)
            def hashes():
                return {p: exb._revision(p.read_bytes()) for p in Path(tmp).glob('*/*.exb')}
            originals = hashes()
            entry = Path(__file__).resolve().parents[1] / 'server.py'
            server = StdioServerParameters(command=sys.executable, args=['-B', '-u', str(entry)], cwd=tmp)
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                params = dict(before_folder=str(before), after_folder=str(after), limit=1)
                output = Path(tmp) / '变更报告.xlsx'
                extra = dict(output_path=str(output)) if runtime_available() else {}
                reply = await session.call_tool('caxa_compare_drawing_sets', {**params, **extra})
                self.assertFalse(reply.isError, reply.content[0].text[:400])
                r = reply.structuredContent or json.loads(reply.content[0].text)
                self.assertEqual(r['counts'], dict(renamed=1, added=1, removed=1))
                self.assertEqual(r['impacts']['count'], 6)
                self.assertEqual(r['file_counts'], [4, 4])
                self.assertEqual(r['offline_cache'][1]['reused'], 3)
                reply = await session.call_tool('caxa_compare_drawing_sets', dict(params, revision=r['revision'], offset=2, limit=50))
                self.assertFalse(reply.isError, reply.content[0].text[:400])
                page = reply.structuredContent or json.loads(reply.content[0].text)
                self.assertEqual([i['reused'] for i in page['offline_cache']], [4, 4])
                self.assertIn(['HM-00.exb', 'HM-00-02.exb', '改名.exb'], [i['path'] for i in page['impacts']['items']])
                if extra:
                    self.assertTrue(r['published'])
                    with ZipFile(output) as z:
                        self.assertIsNone(z.testzip())
                        for idx, count in enumerate([1, 3, 6, r['issues']['count']], 1):
                            xml = ET.fromstring(z.read(f'xl/worksheets/sheet{idx}.xml'))
                            self.assertEqual(len(xml.findall('.//{*}row')), count + 1)
                            self.assertFalse(xml.findall('.//{*}f'))
                if extra:
                    totals = Path(tmp) / '整机明细.xlsx'
                    reply = await session.call_tool('caxa_analyze_assembly', dict(folder_path=str(after),
                        root_number='HM-00', machines=2, where_used='HM-00-02-0201', limit=1, output_path=str(totals)))
                    self.assertFalse(reply.isError, reply.content[0].text[:400])
                    tree = reply.structuredContent or json.loads(reply.content[0].text)
                    self.assertTrue(tree['published'])
                    self.assertGreater(tree['known_leaf_totals']['count'], 1)
                    with ZipFile(totals) as z:
                        for index, count in enumerate([1, tree['known_leaf_totals']['count'],
                                tree['issues']['count'] + len(tree['incomplete_reader_files']), 1], 1):
                            xml = ET.fromstring(z.read(f'xl/worksheets/sheet{index}.xml'))
                            self.assertEqual(len(xml.findall('.//{*}row')), count + 1)
                            self.assertFalse(xml.findall('.//{*}f'))
                self.assertEqual(hashes(), originals)
