"""Exercise real native desktop workflows on temporary copies of official drawings."""
import os
os.environ['QT_QPA_PLATFORM']='offscreen'
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch
import shutil
import sys
import desktop
from openpyxl import Workbook,load_workbook
from PySide6.QtWidgets import (QApplication,QDialog,QFileDialog,QMessageBox,QPushButton,
                               QTableWidget,QTreeWidget)
from caxa_mcp import desktop_titles,desktop_bom,desktop_tree,sheets
from caxa_mcp.desktop import Window


def verify(samples):
    app=QApplication([])
    window=Window()
    errors=[]
    window.fail=errors.append
    window.show()

    def drain():
        until=monotonic()+120
        while window.job:
            app.processEvents()
            sleep(.01)
            assert monotonic()<until
        assert not errors,errors

    def click(dialog,text):
        next(b for b in dialog.findChildren(QPushButton) if b.text()==text).click()
        return dialog.result()

    drain()
    with TemporaryDirectory(prefix='桌面联动验证 ') as folder:
        root=Path(folder)
        src=root/'工程';src.mkdir()
        for file in ('HM-00.exb','HM-00-0003.exb'):
            shutil.copyfile(samples/'S00-000'/file,src/file)
        originals={f.name:f.read_bytes() for f in src.iterdir()}
        window.mode.setCurrentIndex(2)
        window.scan(src);drain()
        window.mark(True)
        print('Native scan',window.checked())
        def tree(dialog):
            widget=dialog.findChild(QTreeWidget)
            assert widget.topLevelItem(0).childCount()==8
            return 0
        with patch.object(QDialog,'exec',tree):
            desktop_tree.open_tree(window);drain()
        print('Assembly tree OK')
        book=Workbook();ws=book.active
        ws.append(['原图号','新图号','图名'])
        ws.append(['HM-00-0003','DESK-003','试验零件'])
        xlsx=root/'对照表.xlsx'
        book.save(xlsx);book.close()
        out=root/'联动'
        def edit(dialog):
            name=dialog.windowTitle()
            if name=='Excel 对照匹配':return click(dialog,'核对候选')
            if name=='核对 Excel 匹配结果':return click(dialog,'确认填入')
            if isinstance(dialog,desktop_titles.TitleEditor):
                dialog.match()
                assert len(dialog.history)==1 and len(dialog.history[0])==2,dialog.history
                dialog.replay(False);assert dialog.values==dialog.base
                dialog.replay(True);dialog.sync.setChecked(True)
                return click(dialog,'预览副本')
            grid=dialog.findChild(QTableWidget)
            assert grid and grid.rowCount()>=4,name
            return 1
        def warning(*args):
            errors.append(str(args[2]))
            return QMessageBox.Ok
        with patch.object(QDialog,'exec',edit),patch.object(QMessageBox,'warning',warning),\
                patch.object(QFileDialog,'getOpenFileName',return_value=(str(xlsx),'')),\
                patch.object(window,'destination',return_value=str(out)):
            desktop_titles.open_titles(window);drain()
        assert out.is_dir() and (out/'changes.json').is_file()
        book=load_workbook(out/'图纸目录.xlsx',read_only=True)
        changes=list(book['改号明细'].values)[1:];book.close()
        for value in ('试验零件','DESK-003'):
            assert any(r[1]=='标题栏' and r[6]==value for r in changes)
            assert any(r[1]=='明细表' and str(r[4])=='3' and r[6]==value for r in changes)
        print('Excel, undo/redo, title and BOM link OK',len(changes))
        window.grid.selectRow(next(i for i,r in enumerate(window.rows) if r['file']=='HM-00.exb'))
        dest=root/'单表.exb'
        def bom(dialog):
            if dialog.windowTitle().startswith('明细表管理器'):
                g=dialog.findChild(QTableWidget)
                col=next(i for i in range(g.columnCount()) if '名称' in g.horizontalHeaderItem(i).text().replace(' ',''))
                g.item(2,col).setText('明细试验')
                return click(dialog,'预览编辑')
            return 1
        with patch.object(QDialog,'exec',bom),patch.object(QMessageBox,'warning',warning),\
                patch.object(QFileDialog,'getSaveFileName',return_value=(str(dest),'')):
            desktop_bom.open_bom(window);drain()
        table=sheets._snapshot(str(dest),None,'native_file')['tables'][0]
        cols,_=sheets._columns(table['headers'],table['rows'])
        row=table['rows'][2]
        assert row[cols['name']]=='明细试验' and row[cols['code']]=='HM-00-0003' and sheets._display_serial(row[cols['serial']])=='3'
        print('BOM edit OK')
        moved=root/'上移.exb'
        def move(dialog):
            g=dialog.findChild(QTableWidget)
            if dialog.windowTitle().startswith('明细表管理器'):
                g.selectRow(2)
                return click(dialog,'上移')
            assert g.rowCount()==8 and sheets._display_serial(g.item(1,2).text())=='3'
            return 1
        with patch.object(QDialog,'exec',move),patch.object(QMessageBox,'warning',warning),\
                patch.object(QFileDialog,'getSaveFileName',return_value=(str(moved),'')):
            desktop_bom.open_bom(window);drain()
        reordered=sheets._snapshot(str(moved),None,'native_file')['tables'][0]['rows']
        assert reordered[1][cols['code']]=='HM-00-0003' and sheets._display_serial(reordered[1][cols['serial']])=='3'
        print('BOM move OK')
        records=desktop_titles.read_titles(src,False,['HM-00-0003.exb'])
        args=dict(folder_path=str(src),recursive=False,output_folder=str(root/'标题'),
                  revisions={r['file']:r['revision'] for r in records},numbers={},sync=False,naming='original',
                  updates={r['file']:{r['keys']['图名']:'标题试验'} for r in records})
        plan=desktop_titles.publish(**args)
        assert plan['state']=='preview',plan.get('reason')
        result=desktop_titles.publish(**args,preview_id=plan['preview_id'])
        assert result['published']
        assert originals=={f.name:f.read_bytes() for f in src.iterdir()}
        print('Title-only and source protection OK')
    window.close()


if __name__=='__main__':
    if not __debug__:raise RuntimeError('Assertions required')
    verify(Path(sys.argv[1]).resolve(strict=True))
