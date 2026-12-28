"""Run with the desktop bundle's python.exe -I -B. No connection or native writes required."""
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

os.environ['QT_QPA_PLATFORM']='offscreen'
import desktop
from caxa_mcp import plot_pdf, title_excel, local_excel, review, preview_image
from caxa_mcp.desktop import QApplication, Window, QDialog, QTabWidget, QFileDialog, Qt, STYLE, number_pairs, QTableWidget
from openpyxl import load_workbook


def check():
    assert __debug__ and importlib.util.find_spec('mcp') is None
    root = Path(sys.executable).resolve().parents[1]
    assert Path(desktop.__file__).resolve().parent == root
    samples = Path(sys.argv[1]).resolve(strict=True)
    app=QApplication([])
    app.setStyleSheet(STYLE)
    failures=[]
    window=Window()
    window.fail=failures.append
    window.show()

    def drain():
        until=monotonic()+90
        while window.job is not None:
            app.processEvents()
            sleep(.01)
            assert monotonic()<until, 'Desktop task timed out'
        assert not failures, failures

    drain()
    window.maintain('check','检查配置');drain()
    assert '随包 CRX 1.6 已通过摘要校验' in window.maintenance_log.toPlainText()
    assert number_pairs('001\t002\n03\t04\n')=={'001':'002','03':'04'}
    for invalid in ('','1','1\t','1\t2\t3','1\t2\n1\t3','1\tX\n2\tx','1\t=2','A\ta'):
        try:number_pairs(invalid)
        except ValueError:continue
        raise AssertionError(invalid)
    if sys.argv[2:]==['--live']:
        window.maintain('verify','启动并验证样图');drain()
        result=window.maintenance_log.toPlainText()
        assert '样图验证通过' in result and 'Pic8.exb' in result and '原图未改变' in result
        print(result)
        with TemporaryDirectory(prefix='整套改号 ') as tmp:
            src=Path(tmp)/'输入';src.mkdir()
            out=Path(tmp)/'输出'
            for name in ('HM-00.exb','HM-00-0003.exb'):
                shutil.copyfile(samples/'S00-000'/name,src/name)
            before={p.name:p.read_bytes() for p in src.iterdir()}
            window.scan(src);drain()
            window.pairs.setPlainText('HM-00-0003\tTEST-003')
            window.number_naming.setCurrentIndex(1)
            previews=[]
            def confirm(dialog):
                grid=dialog.findChild(QTableWidget)
                previews.append([[grid.item(i,j).text() for j in range(grid.columnCount())] for i in range(grid.rowCount())])
                return int(len(previews)==2)
            with patch.object(window,'destination',return_value=str(out)),patch.object(QDialog,'exec',confirm),\
                    patch.dict(os.environ,CAXA_REPORT_NODE='missing'):
                window.renumber_job();drain()
                assert len(previews)==1 and not out.exists()
                assert any('序号 3' in row[1] and row[2:4]==['HM-00-0003','TEST-003'] for row in previews[0])
                assert any('标题栏' in row[1] for row in previews[0])
                window.renumber_job();drain()
            assert previews[0]==previews[1] and (out/'TEST-003.exb').is_file()
            assert (out/'changes.json').is_file() and '已核验 2 张' in window.note.text()
            book=load_workbook(out/'图纸目录.xlsx',read_only=True)
            try:
                assert any(str(r[4])=='3' and r[5:7]==('HM-00-0003','TEST-003') for r in book['改号明细'].values)
            finally:book.close()
            assert before=={p.name:p.read_bytes() for p in src.iterdir()}
            print('PASS: native desktop renumber, cancel, title, BOM serial 3, local Excel, source unchanged')
    with TemporaryDirectory(prefix='图纸助手 离线 ') as tmp:
        parent=Path(tmp).resolve()
        src=parent/'样图'
        src.mkdir()
        originals={}
        for f in (samples/'RS250_R2').glob('*.exb'):
            shutil.copyfile(f,src/f.name)
            originals[f.name]=hashlib.sha256(f.read_bytes()).hexdigest()
        assert len(originals)==18
        assert window.mode.currentText()=='智能读取'
        window.mode.setCurrentIndex(1)
        assert not window.pairs.toPlainText()
        window.scan(src);drain()
        assert window.grid.rowCount()==18 and window.number.text()=='RS250'
        window.search.setText('RS250-10.exb');window.mark(True)
        assert window.checked()==['RS250-10.exb']
        window.search.clear();window.mark(True);assert len(window.checked())==18
        window.search.setText('RS250-10.exb')
        assert '隐藏的 17 张' in window.count.text()
        window.search.clear()
        window.result(dict(published=True,drawings=[dict(file='example.exb',quality=dict(warnings=['possible_clipping']))]))
        assert '1 张 PDF 待核对' in window.note.text() and '图形贴边' in window.log.toPlainText()
        index=next(i for i,r in enumerate(window.rows) if r['file']=='RS250.exb')
        window.grid.selectRow(index);window.machines.setValue(2)
        for name in ('检查','用量','标题','统计'):
            path=parent/(name+'.xlsx')
            with patch.object(QFileDialog,'getSaveFileName',return_value=(str(path),'')):
                window.xlsx(name);drain()
            book=load_workbook(path,read_only=True)
            if name=='用量':assert book['标准件核对'].max_row==13
            if name=='统计':assert book['原始明细'].max_row==34
            book.close()
        args=(str(src),str(parent/'标题.xlsx'),str(parent/'回写'))
        assert title_excel.caxa_import_titleblocks_excel(*args)['state']=='no_changes'
        book=load_workbook(parent/'标题.xlsx');book.worksheets[0]['C2']='=1+1';book.save(parent/'公式.xlsx');book.close()
        try: title_excel._read_tabs((parent/'公式.xlsx').read_bytes(),'--read-title')
        except ValueError: pass
        else: raise AssertionError('Formula accepted')
        sheet={'state':'sheet_read','title':[{'fields':[{'name':'图名','value':'旧值'},{'name':'审核','value':'锁定'}]}],
               'frame':[],'tables':[{'headers':['序号','编号','名称','材料','数量'],'rows':[['$1','001','轴','45','1']]}]}
        def edit(dialog):
            tabs=dialog.findChild(QTabWidget)
            for page,editable in ((0,[True,False]),(2,[False,False,True,True,True])):
                grid=tabs.widget(page)
                for k,allowed in enumerate(editable):
                    cell=grid.item(k,1) if page==0 else grid.item(0,k)
                    assert bool(cell.flags() & Qt.ItemIsEditable)==allowed
            return 0
        with patch.object(QDialog,'exec',edit):window.show_sheet(src/'RS250.exb',sheet,editable=True)
        path=parent/'交付'
        window.grouping.setCurrentIndex(2)
        with patch.object(window,'destination',return_value=str(path)),patch.object(QDialog,'exec',return_value=0):
            window.deliver();drain();assert not path.exists()
        with patch.object(window,'destination',return_value=str(path)),patch.object(QDialog,'exec',return_value=1):
            window.deliver();drain()
        for folder in (src,path):
            assert {f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in folder.rglob('*.exb')}==originals
        assert (path/'图纸目录.xlsx').is_file()
        _,_,_,doc,page=review._load(str(samples/'Mng/Pic8.exb'),None)
        assert preview_image._render(doc,page,[])[0].startswith(b'\x89PNG')
        assert plot_pdf.runtime_status()['available'] and 'mcp' not in sys.modules
        print('PASS: desktop workflow, 18 EXB, 4 workbooks, formula rejection, protected fields, preview cancellation, delivery, PNG and PDF runtime')
    window.close()

if __name__=='__main__':
    if not __debug__:raise RuntimeError('Do not disable checks')
    check()
