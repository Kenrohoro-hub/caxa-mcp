import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from caxa_mcp import desktop_templates as t


class TemplateTest(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name).resolve()
        self.src=self.base/'工程'
        self.src.mkdir()
        self.out=self.base/'新工程'
        self.file=self.src/'测试.exb'
        self.file.write_bytes(b'original')
        self.template=self.base/'test.cfm'
        self.template.write_bytes(b'template')
        self.rules={'A3-portrait':(str(self.template),None)}
        self.enterContext(patch.object(t,'_paper',return_value=('A3-portrait','sheet')))
        self.entries=t.inventory(self.src,False,[self.file.name])
        self.frame=self.enterContext(patch.object(t,'_frame',return_value=(
            b'new',dict(preserved={'编号':'A'},old_fields=['编号'],new_fields=['编号']),[])))

    def plan(self):
        return t.prepare(self.src,self.out,self.entries,self.rules,{})

    def test_no_publish_until_confirm(self):
        result=self.plan()
        self.assertFalse(self.out.exists())
        self.assertTrue(t.publish(result)['published'])
        self.assertEqual((self.out/self.file.name).read_bytes(),b'new')
        self.assertEqual(self.file.read_bytes(),b'original')
        self.frame.assert_called_once()
        with self.assertRaises(FileExistsError):t.publish(result)

    def test_changed_trial(self):
        plan=self.plan()
        plan['copies'][self.file.name]=b'other'
        with self.assertRaises(ValueError):t.publish(plan)
        self.assertFalse(self.out.exists())

    def test_changed_files(self):
        for path in (self.template,self.file):
            plan=self.plan()
            path.write_bytes(b'other')
            with self.assertRaises(ValueError):t.publish(plan)
            self.assertFalse(self.out.exists())

    def test_unapproved_defaults(self):
        plan=self.plan()
        plan['plan']['drawings'][0]['changes'][0]['defaults']={'比例':'1:1'}
        plan['preview_id']=t.papers._stamp(plan['plan'])
        with self.assertRaisesRegex(ValueError,'默认值'):t.publish(plan)
        self.assertFalse(self.out.exists())

    def test_default_cannot_introduce_second_code(self):
        old=dict(title=[dict(name='图号',value='A')])
        new=dict(title=[dict(name='图号',value=''),dict(name='图纸编号',value='B')],
                 title_layout={'geometry':[1]})
        with patch.object(t.sheets,'_check_page'),patch.object(t.design,'_request',
                side_effect=[(old,None),(new,b'new')]),self.assertRaisesRegex(ValueError,'同类标题'):
            t.papers._apply_title(self.file,b'original','rev',self.out/'a.exb',self.template,
                                  b'raw','sheet',{},None,{'图纸编号':'B'})

    def test_mapping_and_size(self):
        self.assertEqual(t._pairs('旧=>新\nA\tB'),{'旧':'新','A':'B'})
        for text in ['旧=>新\n其他=>新','旧=>新\n旧=>另一','旧=>','旧']:
            with self.assertRaises(ValueError):t._pairs(text)
        with patch.object(t,'_paper',return_value=('A4-landscape','sheet')):
            with self.assertRaisesRegex(ValueError,'图幅'):self.plan()
