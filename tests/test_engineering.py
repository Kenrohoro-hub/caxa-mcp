import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import delivery,engineering,exb_workflow as exb,sheets
from tests.test_assembly import row
from tests.test_drawing_set import snapshot


class EngineeringTests(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.src=self.root/'旧'
        self.new=self.root/'新'
        self.rules=self.root/'规则.json'
        self.records={}
        for folder in (self.src,self.new):
            folder.mkdir()
            self.put(folder,'A',[row('B','2'),row('C','1','2')])
            self.put(folder,'B',[row('C','3' if folder==self.src else '4')])
            self.put(folder,'C')
            self.put(folder,'X')
        self.rules.write_text(json.dumps({'rules':[{'name':'零件材料','kind':'part','title':{'材料':'Q235'}},
                            {'name':'编号','kind':'main','required':['number']}]}),'utf8')
        p=patch.object(sheets,'_snapshot',side_effect=lambda path,*args:self.records[Path(path)])
        p.start(); self.addCleanup(p.stop)

    def put(self,folder,name,rows=None):
        p=folder/(name+'.exb'); data=json.dumps([name,rows]).encode();p.write_bytes(data)
        self.records[p]=dict(snapshot(name,rows),revision=exb._revision(data),frame=[])

    def test_usage_and_unresolved(self):
        res=engineering.caxa_compare_usage(str(self.src),str(self.new),'A',10)
        change=res['changes']['items'][0]
        self.assertEqual((change['before'],change['after'],change['delta']),('70','90','20'))
        self.put(self.new,'B',[row('not-here','3')])
        res=engineering.caxa_compare_usage(str(self.src),str(self.new),'A',10)
        self.assertEqual(res['excluded_branches'],1)
        self.assertEqual(res['state'],'usage_partial')

    def test_identical_quantities_with_new_size_are_not_a_zero_change(self):
        for folder,size in ((self.src,'M10'),(self.new,'M12')):
            self.put(folder,'A',[row('GB/T 41-2000','3','1','外购')+[size]])
            self.records[folder/'A.exb']['tables'][0]['headers'].append('规格型号')
        result=engineering.caxa_compare_usage(str(self.src),str(self.new),'A',2)
        self.assertEqual({dict(r['specifications'])['规格型号']:r['delta'] for r in result['changes']['items']},
                         {'M10':'-6','M12':'6'})

    def test_scope_copy_and_missing(self):
        args=dict(folder_path=str(self.src),output_folder=str(self.root/'齐套'),root_number='A',include_catalog=False)
        preview=delivery.caxa_prepare_delivery(**args)
        self.assertEqual(preview['assembly_order'],['A.exb','B.exb','C.exb'])
        result=delivery.caxa_prepare_delivery(**args,preview_id=preview['preview_id'])
        self.assertTrue(result['published'])
        self.assertFalse((self.root/'齐套'/'X.exb').exists())
        self.put(self.src,'B',[row('A','1')]);args['output_folder']=str(self.root/'错')
        self.assertEqual(delivery.caxa_prepare_delivery(**args)['reason'],'unresolved_assembly')

    def test_rules_generate_only_suggestions_and_block(self):
        result=engineering.caxa_audit_project(str(self.src),str(self.rules))
        self.assertEqual(result['hits'],{'零件材料':2,'编号':1})
        self.assertEqual(result['repairs']['C.exb']['title_fields'],{'材料':'Q235'})
        out=self.root/'拒绝'
        result=delivery.caxa_prepare_delivery(str(self.src),str(out),rules_path=str(self.rules),root_number='A')
        self.assertEqual(result['reason'],'audit_errors')
        self.assertEqual(len(result['audit']['repairs']),1)
        self.assertFalse(out.exists())

    def test_partial_notes_apply_each_rules_severity_independently(self):
        rules = [{'name': level, 'files': 'C.exb', 'severity': level, 'notes': ['已出现']}
                 for level in ('warning', 'error')]
        for ordered in (rules, rules[::-1]):
            self.rules.write_text(json.dumps({'rules': ordered}), encoding='utf8')
            with patch.object(engineering.requirements, '_extract', return_value=(
                [{'kind': 'inline', 'text': '已出现'}], {'reader_complete': False, 'transforms_complete': True}
            )) as extract:
                result = engineering.caxa_audit_project(str(self.src), str(self.rules))
            extract.assert_called_once()
            findings = result['findings']['items']
            self.assertEqual({i['severity'] for i in findings if i['issue'] == 'notes_partial'}, {'warning', 'error'})

    def test_conflicting_rules_and_missing_template(self):
        for rules in ([{'name':'a','title':{'材料':'1'}},{'name':'b','title':{'材料':'2'}}],
                      [{'name':'a','titlee':{'图号':'xxx'}}]):
            self.rules.write_text(json.dumps({'rules':rules}),'utf8')
            with self.assertRaises(ValueError):
                engineering.caxa_audit_project(str(self.src),str(self.rules))
        self.rules.write_text(json.dumps({'rules':[{'name':'a','template_id':'missing'}]}),'utf8')
        self.assertEqual(engineering.caxa_audit_project(str(self.src),str(self.rules))['state'],'audit_blocked')

    def test_native_part_with_empty_header_and_exact_exception(self):
        self.put(self.src,'C',[])
        self.put(self.src,'B',[row('C','2'),row('','1','2','装配时现制')])
        args=dict(folder_path=str(self.src),output_folder=str(self.root/'套图'),root_number='A',include_catalog=False)
        self.assertEqual([i['issue'] for i in delivery.caxa_prepare_delivery(**args)['issues']],['no_code'])
        rule=dict(rules=[dict(name='图号',required=['number'])],non_drawing_rows=[dict(owner='B',serial='2',name='支架',remark='装配时现制')])
        self.rules.write_text(json.dumps(rule),'utf8')
        result=delivery.caxa_prepare_delivery(**args,rules_path=str(self.rules))
        self.assertEqual(result['assembly_order'],['A.exb','B.exb','C.exb'])
        self.assertEqual(result['audit']['counts'],{'info':1})
        rule['non_drawing_rows'][0]['serial']='1'
        self.rules.write_text(json.dumps(rule),'utf8')
        self.assertEqual(delivery.caxa_prepare_delivery(**args,rules_path=str(self.rules))['state'],'delivery_blocked')
