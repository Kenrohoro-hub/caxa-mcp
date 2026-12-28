import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from caxa_mcp import desktop_notes as notes, papers

try:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QMainWindow, QPushButton, QTableWidget
except ImportError:
    QApplication=None


def sheet(text):
    return dict(space_name='图纸',paper_count=1,callouts_truncated=False,
                texts=[dict(index=3,position=[1,2,0],text=text,protected=False)])


class NotesTest(unittest.TestCase):
    def test_busy_blocks_inspection(self):
        with patch('caxa_mcp.caxa_controller.win32event.WaitForSingleObject',return_value=258), \
                patch.object(papers.batch,'_selection') as selection:
            with self.assertRaises(TimeoutError):
                papers._replace_note_rules('root','out',[('甲','乙')],['a.exb'],None,False)
            selection.assert_not_called()

    def test_exclusive_json(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'规则.json'
            notes._save_json(path,{'甲':'乙'})
            with self.assertRaises(ValueError):
                notes._save_json(path,{})
            with self.assertRaises(ValueError):
                notes._save_json(path.with_suffix('.exb'),{})
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')),{'甲':'乙'})

    def test_literal_priority_and_area(self):
        rules=[('A.','B'),('A','X'),('B','C')]
        data=sheet(r'技术要求：A.AB\PAB')
        self.assertEqual(papers._note_changes(data,rules,None)[0]['new'],r'技术要求：BXC\PXC')
        self.assertFalse(papers._note_changes(sheet('A'),rules,None))
        self.assertTrue(papers._note_changes(sheet('A'),rules,[1,2,3,4]))
        self.assertFalse(papers._note_changes(sheet('A'),rules,[2,2,3,4]))
        data['texts'][0]['protected']=True
        with self.assertRaises(ValueError):
            papers._note_changes(data,rules,None)

    def test_protected_across_paragraphs(self):
        for text,rule in [(r'校\P核：张三',('张三','李四')),(r'校\P准',('准','核')),
                          (r'材料ABS\PSigned by 张三',('张三','李四')),
                          (r'材料ABS\P说明',('说明','Signed by 张三'))]:
            with self.assertRaisesRegex(ValueError,'签审'):
                papers._note_changes(sheet(text),[rule],[0,0,5,5])

    def test_template(self):
        data=dict(version=1,rules=[['毛刺','锐边'],['甲','乙']],window=[0,0,1,2])
        self.assertEqual(notes._template(json.loads(json.dumps(data))),(data['rules'],data['window']))
        for bad in [dict(window=[1,1,0,0]),dict(rules=[['甲','乙'],['甲','丙']]),dict(rules=['甲乙'])]:
            with self.assertRaises(ValueError):
                notes._template({**data,**bad})

    @patch.object(papers.batch,'_publish_set',return_value=None)
    @patch.object(papers.batch,'_read_unchanged')
    @patch.object(papers.design,'_request')
    @patch.object(papers.exb,'_read_bytes',side_effect=lambda p:p.name.encode())
    @patch.object(papers.batch,'_selection')
    @patch.object(papers.batch,'_folders')
    def test_search_preview_and_confirmation(self,folders,selection,read,request,verify,publish):
        root=Path.cwd().resolve()
        folders.return_value=root,root/'out'
        files=['a.exb','b.exb']
        selection.return_value={name:(root/name,{}) for name in files}
        request.side_effect=lambda data,op:(sheet('技术要求：甲乙' if data==b'a.exb' else '乙'),None)
        args=dict(folder_path=str(root),output_folder=None,rules=[('甲','')],files=files,window=None,recursive=True)
        result=papers._replace_note_rules(**args,find_only=True)
        self.assertIn('未命中  b.exb',notes._summary(result))
        self.assertIn('命中  a.exb',notes._summary(result))
        folders.assert_not_called()
        args.update(output_folder='out',rules=[('甲','乙'),('乙','丙')])
        plan=papers._replace_note_rules(**args)
        self.assertIn('新文  技术要求：乙丙',notes._summary(plan))
        with self.assertRaises(ValueError):
            papers._replace_note_rules(**dict(args,rules=args['rules'][::-1]),preview_id=plan['preview_id'])
        publish.assert_not_called()
        self.assertTrue(papers._replace_note_rules(**args,preview_id=plan['preview_id'])['published'])
        publish.assert_called_once()
        self.assertEqual(list(publish.call_args.args[2]),['a.exb'])
        old=papers.caxa_replace_notes(str(root),'out','甲','丁',files,None,True)
        self.assertEqual(old['old_text'],'甲')
        self.assertEqual(old['skipped'],['b.exb'])
        protected=sheet('技术要求：甲')
        protected['texts'][0]['protected']=True
        request.side_effect=[(protected,None),(sheet('乙'),None)]
        blocked=notes._run(**args)
        self.assertEqual(blocked['state'],'notes_blocked')
        self.assertNotIn('preview_id',blocked)
        report=notes._report(blocked)
        self.assertEqual(report['未命中'],['b.exb'])
        self.assertEqual(report['异常'][0]['文件'],'a.exb')
        publish.assert_called_once()


@unittest.skipUnless(QApplication,'需要桌面运行环境')
class DialogTest(unittest.TestCase):
    @patch.object(papers,'_replace_note_rules')
    def test_open_search_return_confirm(self,service):
        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        app=QApplication.instance() or QApplication([])
        w=QMainWindow()
        w.root=Path.cwd()
        w.recursive=True
        w.ready=Mock(return_value=True)
        w.checked=Mock(return_value=['a.exb'])
        w.destination=Mock(return_value='out')
        w.run=Mock(side_effect=lambda title,fn,callback:callback(fn()))
        w.result=Mock()
        row=dict(file='a.exb',changes=[dict(index=1,position=[1,2,0],old='甲',new='乙')])
        service.side_effect=[dict(state='searched',drawings=[row],skipped=[]),
                             dict(state='preview',preview_id='approved',drawings=[row],skipped=[]),
                             dict(published=True)]
        def click(name):
            dialog=app.activeModalWidget()
            for b in dialog.findChildren(QPushButton):
                if b.text()==name:
                    b.click()
                    return
            dialog.reject()
        notes.open_notes(w)
        grid=app.activeModalWidget().findChild(QTableWidget)
        grid.item(0,0).setText('甲')
        QTimer.singleShot(0,lambda:click('返回编辑'))
        click('查找')
        w.destination.assert_not_called()
        app.activeModalWidget().findChild(QTableWidget).item(0,1).setText('乙')
        QTimer.singleShot(0,lambda:click('确认另存副本'))
        click('预览替换')
        self.assertEqual(w.run.call_count,3)
        self.assertEqual(service.call_args.kwargs['preview_id'],'approved')
        self.assertEqual(service.call_args.kwargs['files'],['a.exb'])
        w.result.assert_called_once_with(dict(published=True))
        w.close()
