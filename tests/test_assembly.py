"""Do not turn unresolved routes, duplicate codes, cycles or different units into purchased totals."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import assembly, sheets
from tests.test_drawing_set import snapshot


def row(code, count, position='1', origin=''):
    return [position,code,'支架','HT200',count,origin]


class AssemblyTests(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.records={'A':snapshot('A',[row('B','2'),row('C','4','2')]),
                      'B':snapshot('B',[row('C','3')]),'C':snapshot('C')}
        mock=patch.object(sheets,'_snapshot',side_effect=lambda path,*args:self.records[Path(path).stem])
        mock.start()
        self.addCleanup(mock.stop)

    def analyze(self,**kwargs):
        for key in self.records:
            p=self.root/(key+'.exb')
            if not p.exists(): p.write_bytes(b'test')
        return assembly.caxa_analyze_assembly(str(self.root),'A',**kwargs)

    def test_converging_paths_and_multiple_machines(self):
        r=self.analyze(machines=3,where_used='C',limit=1)
        self.assertEqual(r['state'],'assembly_analyzed')
        self.assertEqual(r['known_leaf_totals']['items'][0]['known_quantity'],'30')
        self.assertEqual(r['references']['count'],2)
        page=self.analyze(machines=3,where_used='C',limit=1,offset=1,revision=r['revision'])
        self.assertEqual(page['references']['items'][0]['path'],['A.exb','B.exb'])
        with self.assertRaisesRegex(ValueError,'changed'):
            self.analyze(machines=4,where_used='C',revision=r['revision'])
        (self.root/'B.exb').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'changed'):
            self.analyze(machines=3,where_used='C',revision=r['revision'])

    def test_unresolved_branch_is_not_a_zero_or_a_leaf(self):
        self.records['B']=snapshot('B',[row('A','1'),row('C','?','2'),row('C','0','3')])
        r=self.analyze()
        self.assertEqual(r['issue_counts'],{'cycle':1,'invalid_quantity':2})
        self.assertEqual(r['state'],'assembly_partial')
        self.assertEqual(r['known_leaf_totals']['items'][0]['known_quantity'],'4')
        self.assertEqual(r['excluded_branches'],3)

    def test_no_filename_fallback_and_no_duplicate_root(self):
        self.records['B']=snapshot('')
        r=self.analyze()
        self.assertEqual(r['issue_counts'],{'filename_only':1})
        self.records['B']=snapshot('a')
        with self.assertRaisesRegex(ValueError,'root title'):
            self.analyze()

    def test_different_units_and_decimal_grouping(self):
        rows=[row('X','0.1','1','外购')+['kg'],row('X','0.2','2','外购')+['kg'],row('X','2','3','外购')+['件']]
        self.records['A']=snapshot('A',rows)
        self.records['A']['tables'][0]['headers'].append('单位')
        r=self.analyze(machines=3)
        self.assertEqual({i['unit']:i['known_quantity'] for i in r['known_leaf_totals']['items']},{'kg':'0.9','件':'6'})

    def test_unreadable_subassembly_and_hidden_table_not_counted(self):
        self.records['B']['tables'][0]['hidden']=True
        r=self.analyze()
        self.assertEqual(r['issue_counts'],{'unresolved_assembly':1})
        self.assertEqual(r['known_leaf_totals']['count'],1)
        self.records['A']['tables'][0]['rows'][0][4]='1.5'
        self.assertEqual(self.analyze()['issue_counts'],{'assembly_unit_or_fraction':1})

    def test_reject_invalid_machines_and_unknown_scope(self):
        for count in (0,False,1.5,100001):
            with self.assertRaises(ValueError): self.analyze(machines=count)
        with self.assertRaises(ValueError): self.analyze(offset=1)
        with self.assertRaises(ValueError): self.analyze(where_used=' ')

    def test_report_only_on_first_page_and_never_round_large_quantities(self):
        with self.assertRaisesRegex(ValueError, 'first page'):
            self.analyze(offset=1, revision='x', output_path=str(self.root / 'more.xlsx'))
        target = self.root / 'existing.xlsx'
        target.write_bytes(b'original')
        with self.assertRaises(FileExistsError):
            self.analyze(output_path=str(target))
        self.assertEqual(target.read_bytes(), b'original')
        self.records['A'] = snapshot('A', [row('B', '999999999999999')])
        with patch.object(assembly.reports, '_save_excel', return_value={'published': True}) as save:
            self.analyze(machines=2, output_path=str(self.root / 'totals.xlsx'))
            report = save.call_args.args[1]
            self.assertEqual(report['tabs'][1]['rows'][0][5], '5999999999999994')

    def test_large_expansion_stops_without_results(self):
        self.records={str(n):snapshot('A' if not n else str(n),[row(str(n+1),'2'),row(str(n+1),'1','2')])
                      for n in range(14)}
        self.records['14']=snapshot('14')
        with self.assertRaisesRegex(ValueError,'8192'):
            self.analyze()
