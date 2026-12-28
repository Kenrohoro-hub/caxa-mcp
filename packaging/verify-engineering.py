"""Real CAXA acceptance; writes only temporary sample copies and a new note drawing."""
import os
os.environ['QT_QPA_PLATFORM']='offscreen'
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

import desktop
from caxa_mcp import design, native_drawing, desktop_templates as templates
from caxa_mcp.desktop import Window
from openpyxl import load_workbook
from PySide6.QtWidgets import (QApplication,QCheckBox,QComboBox,QDialog,QFileDialog,QGraphicsView,
                               QMessageBox,QPushButton,QTableWidget,QTabWidget)


def click(widget,title):
    b=next(x for x in widget.findChildren(QPushButton) if x.text()==title)
    assert b.isEnabled(),title
    b.click()


def verify(app_root,mode):
    app=QApplication([])
    w=Window()
    errors=[]
    w.fail=errors.append
    w.show()
    def drain():
        deadline=monotonic()+150
        while w.job:
            app.processEvents()
            sleep(.01)
            assert monotonic()<deadline,'task timed out'
        assert not errors,errors
    drain()
    samples=app_root/'Samples'
    gb=app_root/'Template/zh-CN/GB'
    with TemporaryDirectory(prefix='图纸工程工具 ') as temp:
        base=Path(temp)
        if mode in ('all','templates'):
            src=base/'换框原图'
            src.mkdir()
            for file in ('Mng/Pic8.exb','RS250_R2/RS250-1.exb','RS250_R2/RS250-2.exb'):
                shutil.copyfile(samples/file,src/Path(file).name)
            original={p.name:p.read_bytes() for p in src.iterdir()}
            w.mode.setCurrentIndex(2)
            w.scan(src);drain();w.mark(True)
            out=base/'模板输出'
            shown=[]
            def run(dialog):
                if dialog.windowTitle()=='图框与标题栏模板':
                    click(dialog,'添加模板库目录')
                    grid=dialog.findChild(QTableWidget)
                    for i in range(grid.rowCount()):
                        key=grid.item(i,0).text()
                        frame=key=='A1 横向'
                        box=grid.cellWidget(i,2 if frame else 3)
                        option='A1A-B-Marked(CHS).cfm' if frame else 'GB-A(CHS).chd'
                        box.setCurrentText(option)
                        assert box.currentText()==option
                        print('Template selection',key,option)
                    click(dialog,'试装并预览')
                else:
                    assert '模板试装' in dialog.windowTitle()
                    grid=dialog.findChild(QTableWidget)
                    for i in range(grid.rowCount()):
                        grid.selectRow(i)
                        shown.append(grid.item(i,2).text())
                        assert dialog.findChild(QGraphicsView).scene().items()
                    dialog.findChild(QCheckBox).setChecked(True)
                    click(dialog,'确认另存')
                return dialog.result()
            with patch.object(QFileDialog,'getExistingDirectory',return_value=str(gb)),\
                    patch.object(w,'destination',return_value=str(out)),patch.object(QDialog,'exec',run):
                click(w,'图框与标题栏模板');drain()
            assert len(shown)==3 and shown.count('替换图框')==2 and '替换标题栏' in shown,shown
            assert (out/'changes.json').is_file()
            for name,raw in original.items():
                assert (src/name).read_bytes()==raw
                old,_=design._request(raw,'inspect_title_copy')
                new,_=design._request((out/name).read_bytes(),'inspect_title_copy')
                for section in ('title','frame'):
                    values={f['name']:f['value'] for f in new[section] or []}
                    assert all(values.get(f['name'])==f['value'] for f in old[section] or [] if f['value'])
            print('Template batch: both definitions and preserved fields OK')
        if mode in ('all','notes'):
            src=base/'文字原图';src.mkdir()
            file=src/'示例.exb'
            args=dict(output_path=str(file),entities=[
                dict(type='line',start=[0,0],end=[30,0]),
                dict(type='text',insert=[0,28],height=3,text='技术要求：去毛刺，表面发黑')])
            plan=native_drawing.caxa_create_native_exb(**args)
            assert native_drawing.caxa_create_native_exb(**args,preview_id=plan['preview_id'])['published']
            raw=file.read_bytes()
            shutil.copyfile(samples/'Mng/Pic8.exb',src/'未命中.exb')
            w.scan(src);drain();w.mark(True)
            out=base/'技术要求输出'
            with patch.object(w,'destination',return_value=str(out)),patch.object(QDialog,'exec',lambda d:1):
                click(w,'技术要求批量编辑')
                d=next(d for d in w.findChildren(QDialog) if d.windowTitle()=='技术要求批量编辑')
                click(d,'添加规则')
                grid=d.findChild(QTableWidget)
                for i,pair in enumerate([('去毛刺','去除毛刺'),('发黑','磷化')]):
                    for j,v in enumerate(pair):grid.item(i,j).setText(v)
                click(d,'预览替换');drain()
            assert file.read_bytes()==raw and not (out/'未命中.exb').exists()
            after,_=design._request((out/file.name).read_bytes(),'inspect_text_copy')
            assert any(t['text']=='技术要求：去除毛刺，表面磷化' for t in after['texts'])
            print('Two note rules and unchanged input OK')
        if mode in ('all','production'):
            src=base/'生产资料';src.mkdir()
            for file in (samples/'S00-000').glob('*.exb'):shutil.copyfile(file,src/file.name)
            w.mode.setCurrentIndex(1);w.scan(src);drain()
            w.number.setText('HM-00');w.machines.setValue(2)
            out=base/'生产.xlsx'
            def export(dialog):
                table=dialog.findChild(QTabWidget).widget(0)
                assert table.rowCount()>=4
                for i,category in enumerate(('自制','外购','标准','借用')):
                    table.selectRow(i)
                    dialog.findChild(QComboBox).setCurrentText(category)
                    click(dialog,'调整选中行')
                click(dialog,'导出 Excel')
                drain()
                return dialog.result()
            with patch.object(QFileDialog,'getSaveFileName',return_value=(str(out),'')),patch.object(QDialog,'exec',export):
                click(w,'生产资料分类统计');drain()
            book=load_workbook(out,read_only=True)
            try:
                print('Production:',[(s.title,s.max_row) for s in book.worksheets])
                assert book['末级明细'].max_row>1 and book['统计范围']['B2'].value==2
                assert {'自制件','外购件','标准件','借用件','分类汇总','材料汇总','待核对'}<=set(book.sheetnames)
                for name in ('自制件','外购件','标准件','借用件'):
                    assert book[name].max_row>1 and book[name]['B2'].value==2
            finally:book.close()
    w.close()


if __name__=='__main__':
    if not __debug__:raise RuntimeError('Assertions required')
    if sys.argv[2] not in ('all','templates','notes','production'):raise ValueError('choose a workflow')
    with patch.object(QMessageBox,'warning',side_effect=AssertionError('UI warning')):
        verify(Path(sys.argv[1]).resolve(strict=True),sys.argv[2])
