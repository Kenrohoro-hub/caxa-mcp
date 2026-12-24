"""Checks around the native boundary; these tests do not require a running CAD host."""
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import geometry, native_drawing as draw, native_parts, papers
from tests.test_plot_pdf import paper


class ProfileTests(TestCase):
    def test_expansion_and_checks(self):
        items = [dict(type='rectangle',p1=[0,0],p2=[60,60]),
                 dict(type='slot',center=[20,20],length=30,width=10),
                 dict(type='hole_array',center=[30,30],pitch_radius=18,radius=3,count=4,angle=0)]
        _, rows = draw._encode(items, True)
        self.assertEqual(len(rows), 13)
        self.assertEqual(geometry._issues([draw._profile_entity(r) for r in rows], .001), [])
        with self.assertRaises(ValueError):
            draw._encode([dict(items[2],count=64,radius=.1),items[1]],True)
        with self.assertRaises(ValueError):
            draw._encode([dict(items[2],count=64)], True)
        with self.assertRaises(ValueError):
            draw._encode([dict(items[1],length=10)], True)

    def test_profile_issues(self):
        rows=[['C',[0,0,0],2],['C',[0,0,0],2],['O',[-4,0,0],[4,0,0],5],['L',[1,2,0],[4,2,0]]]
        issues=geometry._issues([draw._profile_entity(r) for r in rows],.001)
        self.assertEqual([i['issue'] for i in issues],['duplicate_geometry','open_endpoint','open_endpoint','diameter_mismatch'])

    def test_mirror_and_roundoff(self):
        original=[['C',[20,0,0],3],['A',[10,0,0],2,0,math.pi/2]]
        result,_=geometry._transformed(original,[1,2],'mirror',[0,0],90)
        self.assertTrue(geometry._compare_entity(result[0],['C',[-20,0,0],3.000000000000001]))
        self.assertTrue(geometry._compare_entity(result[1],['A',[-10,0,0],2,math.pi/2,math.pi]))
        self.assertFalse(geometry._compare_entity(result[0],['C',[-20,0,0],3.001]))
        self.assertEqual(original[0][1],[20,0,0])
        for indices in ([0],[3],[1,1],[],[True]):
            with self.assertRaises(ValueError):
                geometry._transformed(original,indices,'move',[1,2],0)

    def test_new_parts(self):
        for part,params,count in [('washer',dict(outer_d=40,inner_d=20),2),('hex_nut',dict(across_flats=15,bore_d=8),7),
              ('parallel_key',dict(length=50,width=12),5),('angle_bracket',dict(length=50,height=30,thickness=4),6),
              ('bearing',dict(outer_d=50,inner_d=20,outer_race_d=44,inner_race_d=26,ball_d=8,balls=8),12)]:
            self.assertEqual(len(draw._encode(native_parts._profile(part,params,[0,0]),True)[1]), count)
        with self.assertRaises(ValueError):
            native_parts._profile('washer',dict(outer_d=20,inner_d=20),[0,0])


class SheetTests(TestCase):
    def test_note_protection(self):
        def changes(text,old='毛刺',new='锐边',window=None,protected=False):
            return papers._text_changes(dict(texts=[dict(position=[2,3,0],text=text,protected=protected,index=1)]),old,new,window)
        self.assertFalse(changes('去毛刺'))
        self.assertFalse(changes('去毛刺',window=[10,10,20,20]))
        self.assertEqual(changes(r'技术要求：\P去毛刺')[0]['new'],r'技术要求：\P去锐边')
        self.assertEqual(changes(r'技术要求：\P去毛刺',old='P'),[])
        for text in ('审核：张三',r'\H1.3;张三','批 准：张三','签字 张三'):
            with self.assertRaises(ValueError):
                changes(text,'张三','李四',[0,0,3,3])
        with self.assertRaises(ValueError):
            changes('技术要求：去毛刺',protected=True)

    def test_page_inventory_and_custom(self):
        a=dict(paper(b'3v'),space_name='P1',current=True)
        b=dict(a,space_name='P2',current=False,longer=1,paper_mm=None)
        self.assertTrue(papers._page_label(a,1)['standard_batch_eligible'])
        self.assertEqual(papers._page_label(dict(a,paper_code=6090),1)['kind'],'nonstandard')
        with patch.object(papers.native,'sheet_copy',return_value=(dict(state='sheet_read',paper_count=2,pages=[a,b]),None)):
            pages=papers._pages(b'saved')
            self.assertEqual(pages[1]['kind'],'extended')
            self.assertFalse(any(p['standard_batch_eligible'] for p in pages))
            b['space_name']='P1'
            with self.assertRaises(ValueError):papers._pages(b'saved')

    def test_title_with_same_fields_requires_native_layout_change(self):
        fields = [dict(name='图号', value='A')]
        with TemporaryDirectory() as d:
            root = Path(d).resolve()
            source, target, template = root/'in.exb', root/'out.exb', root/'t.chd'
            source.write_bytes(b'input')
            template.write_bytes(b'chd')
            rev = papers.exb._revision(b'input')
            old = dict(title=fields, scanned_entities=5, title_layout=dict(geometry=[['line', [0,0,0], [1,0,0]]]))
            changed = dict(old, title_layout=dict(geometry=[['line', [0,0,0], [2,0,0]]]))
            args = (str(source), str(target), str(template), 'P', rev)
            with patch.object(papers.sheets, '_check_page'), patch.object(papers.design, '_verify'), \
                 patch.object(papers.design, '_request', side_effect=[(old,None),(old,b'resaved'),(old,None),(changed,b'new')]):
                with self.assertRaisesRegex(ValueError, '未产生'):
                    papers.caxa_apply_title_template(*args)
                result = papers.caxa_apply_title_template(*args)
            self.assertTrue(result['definition_changed'])
            self.assertEqual(result['old_fields'], result['new_fields'])
            self.assertFalse(target.exists())

    def test_ambiguous_title_and_number_mapping(self):
        fields=[dict(name='图号',value='A')]
        with self.assertRaises(ValueError):papers._title_fields(fields*2)
        with TemporaryDirectory() as d, patch.object(papers.design,'_source',return_value=(Path(d)/'in.exb',b'input','r')), \
                patch.object(papers.design,'_template',return_value=b'chd'),patch.object(papers.sheets,'_check_page'), \
                patch.object(papers.design,'_request',return_value=(dict(title=fields),None)) as read:
            with self.assertRaisesRegex(ValueError,'同类'):
                papers.caxa_apply_title_template('f',str(Path(d)/'out.exb'),'a.chd','p','r',{'图号':'名称'})
            read.assert_called_once()
