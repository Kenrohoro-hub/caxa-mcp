"""Local multi-drawing editor. All writes still go through the verified publishers."""
from collections import Counter
import csv
import io
from functools import partial
from pathlib import Path
import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QDialog,
    QLineEdit, QMessageBox, QTableWidgetItem, QVBoxLayout)

from . import batch, drawing_set, renumber, sheets, templates
from .caxa_controller import _desktop_operation
from .desktop import button, combo, label, line, table


@_desktop_operation()
def read_titles(root, recursive, selected):
    records = []
    for name, (path, _) in batch._selection(root, recursive, dict.fromkeys(selected, {})).items():
        sheet = sheets._snapshot(str(path), None, 'native_file')
        if sheet.get('state') != 'sheet_read' or sheet.get('paper_count') != 1:
            raise ValueError(f"{name}：无法读取单页标题栏（{sheet.get('state')}）。")
        sections, values = templates.describe(sheet)
        fields, keys = {}, {}
        cols = sections['title']['editable']
        for key in cols:
            role = next((r for r, aliases in drawing_set.TITLE_ALIASES.items() if key.strip() in aliases), None)
            if role and sum(k.strip() in drawing_set.TITLE_ALIASES[role] for k in cols) != 1:
                continue
            header = {'number':'新图号','name':'图名','material':'材料'}.get(role, key)
            if not role and header in ('新图号','文件','原图号'):
                header = '字段：'+key
            if header in fields:
                raise ValueError(f'{name}：字段重名 {header}')
            fields[header] = values['标题栏：'+key]
            keys[header] = key
        records.append(dict(file=name, revision=sheet['file_revision'], number=fields.get('新图号',''),
                            name=fields.get('图名',''), material=fields.get('材料',''), fields=fields, keys=keys))
    return records


@_desktop_operation()
def publish(*, folder_path, recursive, output_folder, revisions, updates, numbers, sync, naming, preview_id=None):
    common = dict(folder_path=folder_path,recursive=recursive,output_folder=output_folder,
                  naming=naming,preview_id=preview_id,resume=True)
    if numbers:
        return renumber._run_renumber(**common,number_map=numbers,title_updates=updates,
                                     revisions=revisions,sync=sync)
    files = {}
    roles = set()
    for name, rev in revisions.items():
        fields = updates.get(name,{})
        files[name] = dict(title_fields={k:v for k,v in fields.items() if v},
                           clear_title_fields=[k for k,v in fields.items() if not v])
        for role in ('name','material'):
            if any(k.strip() in drawing_set.TITLE_ALIASES[role] for k in fields):
                roles.add(role)
    for name,(path,_) in batch._selection(Path(folder_path), recursive, files).items():
        batch._read_unchanged(path,revisions[name])
    result = batch.caxa_batch_update_titleblocks(**common,files=files,
                    sync_bom_from_titles=sorted(roles) if sync and roles else None)
    if result.get('state')=='preview' and any(revisions[r['file']]!=r['source_revision'] for r in result['drawings']):
        raise ValueError('底稿已变化，请重新读取。')
    return result


class TitleEditor(QDialog):
    def __init__(self, window, records):
        super().__init__(window)
        self.records=records
        self.setWindowTitle('标题栏批量编辑 · 已保存的原生字段')
        self.resize(1120,620)
        b=QVBoxLayout(self)
        self.info=label('双击编辑。选中多格后可粘贴、向下填充或按 Delete 清空。灰色格不可写，改号需勾选整套。')
        b.addWidget(self.info)
        all_fields=set().union(*(r['fields'] for r in records))
        self.fields=sorted(all_fields,key=lambda k:({'新图号':0,'图名':1,'材料':2}.get(k,3),k))
        self.grid=g=table(['文件','原图号',*self.fields])
        g.setSelectionBehavior(QAbstractItemView.SelectItems)
        g.setEditTriggers(QAbstractItemView.DoubleClicked|QAbstractItemView.EditKeyPressed)
        g.setRowCount(len(records))
        self.base={};self.values={};self.history=[];self.redo=[]
        for i,r in enumerate(records):
            for j,key in enumerate(['文件','原图号',*self.fields]):
                value=[r['file'],r['number']][j] if j<2 else r['fields'].get(key,'')
                cell=QTableWidgetItem(value)
                if j<2 or key not in r['fields']:
                    cell.setFlags(cell.flags() & ~Qt.ItemIsEditable)
                    cell.setBackground(QColor('#e4ebf0'))
                else:
                    self.base[i,j]=self.values[i,j]=value
                    cell.setToolTip(r['keys'][key]+' · 原值：'+value)
                g.setItem(i,j,cell)
        g.setColumnWidth(0,205);g.setColumnWidth(1,145)
        g.itemChanged.connect(self.changed)
        b.addWidget(g)
        b.addLayout(line(button('粘贴',self.paste),button('向下填充',self.fill),
            button('递增编号',self.sequence),button('清空选区',self.clear_cells),
            button('撤销',lambda:self.replay(False)),button('重做',lambda:self.replay(True)),
            None,button('Excel 对照匹配',self.match,True)))
        self.find=QLineEdit();self.find.setPlaceholderText('选区内查找')
        self.replace=QLineEdit();self.replace.setPlaceholderText('替换为')
        self.regex=QCheckBox('正则')
        b.addLayout(line(self.find,self.replace,self.regex,button('替换选区',self.substitute)))
        self.sync=QCheckBox('同步选区内装配明细的图名和材料（图号始终联动）')
        self.naming=combo(['保留原文件名','按图号','按图号和图名'])
        self.count=label('尚未修改')
        b.addLayout(line(self.sync,self.naming,None,self.count,button('取消',self.reject),button('预览副本',self.prepare,True)))
        for key,fn in [('Ctrl+V',self.paste),('Ctrl+Z',lambda:self.replay(False)),
                       ('Ctrl+Y',lambda:self.replay(True)),('Delete',self.clear_cells)]:
            shortcut=QShortcut(QKeySequence(key),g)
            shortcut.setContext(Qt.WidgetShortcut);shortcut.activated.connect(fn)

    def warn(self,msg):
        QMessageBox.warning(self,'未应用更改',str(msg))

    def selected(self):
        return sorted((p.row(),p.column()) for p in self.grid.selectedIndexes())

    def changed(self,item):
        key=item.row(),item.column()
        if key in self.values:self.apply({key:item.text()})

    def apply(self,edits,record=True):
        if not edits:return
        for key,v in edits.items():
            if key not in self.values:
                return self.warn(f'第 {key[0]+1} 行第 {key[1]+1} 列不可写或超出范围。')
            if not isinstance(v,str) or (v and not v.strip()) or any(ord(c)<32 for c in v):
                self.paint({key:self.values[key]})
                return self.warn('仅支持单行文本；清空请删除全部文字。')
        delta={k:(self.values[k],v) for k,v in edits.items() if v!=self.values[k]}
        if not delta:return
        if record:
            self.history.append(delta);self.redo.clear()
        self.paint(edits)

    def paint(self,edits):
        self.grid.blockSignals(True)
        try:
            for k,v in edits.items():
                item=self.grid.item(*k);item.setText(v)
                self.values[k]=v
                item.setBackground(QColor('#ffffff' if self.base[k]==v else '#ffdad3' if not v else '#bcefe2'))
        finally:self.grid.blockSignals(False)
        self.count.setText(f'已改 {sum(v!=self.base[k] for k,v in self.values.items())} 格')

    def replay(self,forward):
        src,dst=(self.redo,self.history) if forward else (self.history,self.redo)
        if src:
            step=src.pop();dst.append(step)
            self.paint({k:v[int(forward)] for k,v in step.items()})

    def paste(self):
        raw=QApplication.clipboard().text()
        if not raw:return
        try:
            rows=list(csv.reader(io.StringIO(raw),delimiter='\t',strict=True))
        except csv.Error:
            return self.warn('粘贴内容不是有效的表格。')
        if not rows or not rows[0] or len({len(r) for r in rows})!=1:return self.warn('粘贴区域必须是矩形。')
        i,j=self.grid.currentRow(),self.grid.currentColumn()
        self.apply({(i+y,j+x):v for y,row in enumerate(rows) for x,v in enumerate(row)})

    def fill(self):
        first={};edits={}
        for k in self.selected():
            if k not in self.values:return self.warn('选区包含只读字段。')
            edits[k]=first.setdefault(k[1],self.values[k])
        self.apply(edits)

    def clear_cells(self):
        self.apply(dict.fromkeys(self.selected(),''))

    def sequence(self):
        keys=self.selected()
        if not keys or any(k not in self.values or self.fields[k[1]-2]!='新图号' for k in keys):
            return self.warn('请在新图号列选中需要递增的行。')
        m=re.fullmatch(r'(.*?)([0-9]+)',self.values[keys[0]])
        if not m or len(m[2])>64:return self.warn('请先在选区首格输入以数字结尾的图号（数字不超过 64 位）。')
        self.apply({k:m[1]+str(int(m[2])+n).zfill(len(m[2])) for n,k in enumerate(keys)})

    def substitute(self):
        old,new=self.find.text(),self.replace.text()
        if not old:return self.warn('请输入查找内容。')
        keys=self.selected()
        if any(k not in self.values for k in keys):return self.warn('选区包含只读字段。')
        try:
            rx=re.compile(old) if self.regex.isChecked() else None
            self.apply({k:rx.sub(new,self.values[k]) if rx else self.values[k].replace(old,new) for k in keys})
        except (re.error,IndexError) as e:self.warn(e)

    def match(self):
        from .desktop_match import match_excel
        try:
            changes=match_excel(self,self.records,self.fields)
            if changes:
                index={r['file']:i for i,r in enumerate(self.records)}
                self.apply({(index[file],self.fields.index(key)+2):v
                            for file,patch in changes.items() for key,v in patch.items()})
        except (KeyError,ValueError,OSError) as e:self.warn(e)

    def prepare(self):
        updates={};numbers={}
        counts=Counter(r['number'].casefold() for r in self.records)
        for (i,j),value in self.values.items():
            if value==self.base[i,j]:continue
            r,key=self.records[i],self.fields[j-2]
            if key=='新图号':
                if not r['number'] or counts[r['number'].casefold()]!=1 or not value:
                    return self.warn('不允许清空图号，也不能修改缺失或重复的原图号。')
                numbers[r['number']]=value
            else:updates.setdefault(r['file'],{})[r['keys'][key]]=value
        if not updates and not numbers:return self.warn('没有改动。')
        try:
            if numbers:renumber._validate_rule(numbers,None,None)
        except ValueError as e:return self.warn(e)
        if numbers and len(self.records)!=len(self.parent().rows):
            return self.warn('改号需要扫描并勾选全部图纸。')
        self.args=dict(updates=updates,numbers=numbers,sync=self.sync.isChecked(),
                       naming=['original','number','number_name'][self.naming.currentIndex()])
        self.accept()


def open_titles(window):
    if not window.ready():return
    root,recursive,selected=window.root,window.recursive,window.checked()
    def show(records):
        editor=TitleEditor(window,records)
        try:
            while editor.exec():
                out=window.destination('批量编辑')
                if not out:continue
                window.plan('批量编辑标题栏',publish,dict(folder_path=str(root),recursive=recursive,
                    output_folder=out,revisions={r['file']:r['revision'] for r in records},**editor.args))
                break
        finally:editor.deleteLater()
    window.run('读取勾选图纸的原生标题栏',partial(read_titles,root,recursive,selected),show)
