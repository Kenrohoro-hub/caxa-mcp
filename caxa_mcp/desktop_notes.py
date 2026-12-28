"""技术要求批量查找和副本预览。"""
import json
from functools import partial
from pathlib import Path

from . import papers


def _save_json(path,data):
    target=Path(path)
    if target.suffix.lower()!='.json' or ':' in target.name:
        raise ValueError('请使用新的 .json 文件名。')
    content=json.dumps(data,ensure_ascii=False,indent=2)
    try:
        with target.open('x',encoding='utf-8') as stream:
            stream.write(content)
    except FileExistsError:
        raise ValueError('文件已存在，请更换文件名。') from None


def _run(**args):
    diagnostics={}
    try:
        result=papers._replace_note_rules(**args,diagnostics=diagnostics)
    except (ValueError,OSError,RuntimeError) as exc:
        result=dict(state='notes_failed',file=diagnostics.get('file'),message=str(exc),published=False)
    if result.get('published') or result.get('state') in ('searched','preview','no_matches','notes_blocked'):
        return result
    message=result.get('message') or result.get('reason') or result.get('failure') or result.get('state')
    errors=diagnostics.get('errors',[])
    errors.append(dict(file=result.get('file') or '本批次',message=str(message)))
    return dict(result,errors=errors,skipped=diagnostics.get('skipped',[]),drawings=[])


def _report(result):
    return {'未命中':result['skipped'],'异常':[{'文件':e['file'],'原因':e['message']}
                                         for e in result.get('errors',[])]}


def _template(data):
    if not isinstance(data,dict) or data.get('version')!=1 or 'window' not in data:
        raise ValueError('不是技术要求规则模板。')
    rows,area=data.get('rules'),data['window']
    if (not isinstance(rows,list) or not all(isinstance(row,list) and len(row)==2 and
            all(isinstance(v,str) for v in row) for row in rows)):
        raise ValueError('每条规则需要查找和替换两列文字。')
    if area is not None and (not isinstance(area,list) or not all(type(v) in (int,float) for v in area)):
        raise ValueError('区域需要四个坐标。')
    papers._validate_notes(rows,area,find_only=True)
    return rows,area


def _summary(result):
    rows,miss=result['drawings'],result['skipped']
    errors=result.get('errors',[])
    lines=[f"命中 {len(rows)} 张，未命中 {len(miss)} 张，异常 {len(errors)} 项。"]
    lines.extend(f"异常  {e['file']}  {e['message']}" for e in errors)
    for row in rows:
        lines.append('\n命中  '+row['file'])
        for change in row['changes']:
            x,y=change['position'][:2]
            lines.append(f"文字 {change['index']}  插入点 ({x}, {y})")
            lines.append('原文  '+change['old'].replace(r'\P','\n'))
            if 'new' in change:
                lines.append('新文  '+change['new'].replace(r'\P','\n'))
    lines.extend('\n未命中  '+name for name in miss)
    return '\n'.join(lines)


def open_notes(window):
    from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QFileDialog,
        QHeaderView, QLineEdit, QMessageBox, QPlainTextEdit, QTableWidget, QTableWidgetItem,
        QVBoxLayout)
    from .desktop import button, label, line

    if not window.ready(crx=True):
        return
    files=window.checked()
    root,recursive=str(window.root),window.recursive
    d=QDialog(window)
    d.setWindowTitle('技术要求批量编辑')
    d.resize(860,560)
    box=QVBoxLayout(d)
    box.addWidget(label(f'已勾选 {len(files)} 张 · 默认仅查找以“技术要求：”等开头的直接文字。','heading'))
    region=QCheckBox('限定区域内所有直接文字')
    coords=[QLineEdit() for _ in range(4)]
    for field,name in zip(coords,'左下右上'):
        field.setPlaceholderText(name)
        field.setEnabled(False)
        region.toggled.connect(field.setEnabled)
    box.addLayout(line(region,*coords))
    box.addWidget(label('按插入点判断区域，依次输入左、下、右、上坐标。逐字匹配原文，同一位置优先上方规则，不连续替换。'))
    grid=QTableWidget(0,2)
    grid.setHorizontalHeaderLabels(['查找文字','替换为（仅查找可留空）'])
    grid.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
    grid.setSelectionMode(QAbstractItemView.SingleSelection)
    grid.setEditTriggers(QAbstractItemView.AllEditTriggers)
    box.addWidget(grid)

    def add(values=('','')):
        i=grid.rowCount()
        grid.insertRow(i)
        for j,value in enumerate(values):
            grid.setItem(i,j,QTableWidgetItem(value))

    def fill(rows,area):
        grid.setRowCount(0)
        for row in rows:
            add(row)
        region.setChecked(area is not None)
        for field,value in zip(coords,area or ['']*4):
            field.setText(str(value))

    def read(find_only):
        rows=[[grid.item(i,j).text() for j in range(2)] for i in range(grid.rowCount())]
        rows=[row for row in rows if any(row)]
        try:
            area=[float(w.text()) for w in coords] if region.isChecked() else None
        except ValueError:
            raise ValueError('请输入左、下、右、上四个数字坐标。') from None
        papers._validate_notes(rows,area,find_only)
        return rows,area

    def template(save):
        choose=QFileDialog.getSaveFileName if save else QFileDialog.getOpenFileName
        path,_=choose(d,'保存规则模板' if save else '加载规则模板','','规则模板 (*.json)')
        if not path:
            return
        try:
            if save:
                rows,area=read(True)
                _save_json(path,dict(version=1,rules=rows,window=area))
            else:
                fill(*_template(json.loads(Path(path).read_text(encoding='utf-8-sig'))))
        except (ValueError,OSError) as exc:
            QMessageBox.warning(d,'规则模板处理失败',str(exc))

    def show_result(args,result):
        if result.get('published'):
            return window.result(result)
        failed=result.get('state') not in ('preview','searched','no_matches','notes_blocked')
        if failed:
            window.result(result)
        preview=result.get('state')=='preview' and result.get('preview_id')
        view=QDialog(window)
        view.setWindowTitle('核对副本' if preview else '查找结果')
        view.resize(880,600)
        layout=QVBoxLayout(view)
        if result.get('errors'):
            layout.addWidget(label('存在异常，禁止确认。任务中断时仅列已知结果，回执不明请勿重复提交。'))
        elif preview:
            layout.addWidget(label('仅另存命中图纸，需自行核对排版。新目录为 '+args['output_folder']))
        else:
            layout.addWidget(label('未写入图纸。查找命中不代表文字可写。'))
        text=QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(_summary(result))
        layout.addWidget(text)
        def export():
            path,_=QFileDialog.getSaveFileName(view,'导出未命中及异常','','核对清单 (*.json)')
            if path:
                try:
                    _save_json(path,_report(result))
                except (ValueError,OSError) as exc:
                    QMessageBox.warning(view,'清单导出失败',str(exc))
        actions=line(button('导出未命中及异常',export),None,button('关闭' if failed else '返回编辑',view.reject))
        if preview:
            actions.addWidget(button('确认另存副本',view.accept,True))
        layout.addLayout(actions)
        ok=view.exec()
        view.deleteLater()
        if ok and preview:
            window.run('另存技术要求副本',partial(_run,**args,preview_id=preview),partial(show_result,args))
        elif not failed:
            open_notes(window)

    def start(find_only):
        try:
            rules,area=read(find_only)
        except ValueError as exc:
            QMessageBox.warning(d,'请检查规则',str(exc))
            return
        out=None if find_only else window.destination('技术要求')
        if not find_only and not out:
            return
        args=dict(folder_path=root,output_folder=out,files=files,recursive=recursive,
                  rules=rules,window=area,find_only=find_only)
        window._notes_draft=(rules,area)
        d.accept()
        window.run('查找技术要求' if find_only else '预览技术要求',partial(_run,**args),
                   partial(show_result,args))

    fill(*getattr(window,'_notes_draft',([['','']],None)))
    box.addLayout(line(button('添加规则',add),button('删除当前行',lambda:grid.removeRow(grid.currentRow())),
                       None,button('加载模板',lambda:template(False)),button('保存模板',lambda:template(True))))
    box.addLayout(line(label('仅处理单页图纸。预览时请选择工程目录外的新目录。'),None,
                       button('关闭',d.reject),button('查找',lambda:start(True)),
                       button('预览替换',lambda:start(False),True)))
    d.finished.connect(d.deleteLater)
    d.open()
