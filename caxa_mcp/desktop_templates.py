"""Desktop template library. Trial EXBs stay in memory until explicit approval."""
from copy import deepcopy
from functools import partial
from pathlib import Path

from . import batch, design, exb_workflow as exb, papers, sheets
from .caxa_controller import _desktop_operation


def _pairs(text):
    result = {}
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        parts = line.split('\t') if '\t' in line else line.split('=>')
        if len(parts) != 2 or any(not k.strip() for k in parts):
            raise ValueError(f'映射第 {i} 行：请填写旧字段=>新字段。')
        old, new = parts
        if old in result or new in result.values():
            raise ValueError(f'第 {i} 行重复映射。')
        result[old] = new
    return result


def _paper(data):
    pages = papers._pages(data)
    if len(pages)!=1 or not pages[0]['standard_batch_eligible']:
        raise ValueError('请选择标准单页、未加长的 A0–A4 图纸。')
    page=pages[0]
    return page['base_paper']+'-'+page['orientation'], page['space_name']


@_desktop_operation()
def inventory(root, recursive, files):
    entries = {}
    for name, (path, _) in batch._selection(root,recursive,dict.fromkeys(files,{})).items():
        data = exb._read_bytes(path)
        try:
            key, space = _paper(data)
        except design._ReceiptError as e:
            raise ValueError(f"{name}：读取图幅失败 {e.result.get('state')}") from e
        except ValueError as e:
            raise ValueError(f'{name}：{e}') from e
        entries[name] = dict(key=key, space=space, revision=exb._revision(data))
    return entries


def _frame(data, space, raw):
    before, _ = design._request(data)
    sheets._check_page(before,space)
    expected = deepcopy(before)
    after, saved = design._request(data,'replace_frame_copy',space,raw)
    after, saved, change = design._replace_frame(expected,after,saved)
    design._verify(expected,after)
    if not saved or saved == data:
        raise ValueError('图框未发生可验证的变化。')
    return saved, change, after['frame_lines']


def _check(plan):
    root, output = batch._folders(plan['root'],plan['output_folder'])
    if str(root)!=plan['root'] or str(output)!=plan['output_folder']:
        raise ValueError('目录已变化。')
    for item in plan['drawings']:
        batch._read_unchanged(root/item['file'],item['source_revision'])
    for template, revision in plan['templates'].items():
        path = Path(template)
        if exb._revision(design._template(path,extension=path.suffix.lower()))!=revision:
            raise ValueError(f'{path.name} 已变化，请重新试装。')
    return root, output


@_desktop_operation()
def prepare(root, output, entries, rules, mapping):
    root, output = batch._folders(str(root),str(output))
    rows, templates, copies, outlines = [], {}, {}, {}
    plan = dict(root=str(root),output_folder=str(output),drawings=rows,templates=templates,
                field_map=mapping,operation='desktop_templates',layout_verified=False)
    size = 0
    for name, meta in entries.items():
        key, space = meta['key'],meta['space']
        frame,title = rules[key]
        if not frame and not title:
            raise ValueError(f'{key} 没有选择模板。')
        source = root/name
        data = batch._read_unchanged(source,meta['revision'])
        row = dict(file=name,output_name=name,source_revision=meta['revision'],paper=key,changes=[])
        outlines[name] = {}
        try:
            for path,ext in ((frame,'.cfm'),(title,'.chd')):
                if not path:
                    continue
                path = Path(path)
                raw = design._template(path,extension=ext)
                stamp = exb._revision(raw)
                if templates.setdefault(str(path),stamp)!=stamp:
                    raise ValueError('试装期间模板已变化。')
                if ext=='.cfm':
                    data, change, lines = _frame(data,space,raw)
                    outlines[name]['图框'] = lines
                    action = '替换图框'
                else:
                    trial = {}
                    change = papers._apply_title(source,data,exb._revision(data),output/name,path,
                                raw,space,mapping,None,None,trial=trial)
                    if change.get('state') != 'preview':
                        return dict(change,file=name,published=False)
                    data = trial['saved']
                    outlines[name]['标题栏'] = [g[1:3] for g in trial['layout']['geometry'] if g[0]=='line']
                    action = '新增标题栏' if change['operation']=='add_title' else '替换标题栏'
                row['changes'].append(dict(action=action,template=str(path),preserved=change['preserved'],
                    defaults=change.get('template_defaults',{}),old_fields=change['old_fields'],
                    new_fields=change['new_fields']))
            if _paper(data)!=(key,space):
                raise ValueError('更换后图幅、方向或图页发生变化。')
        except design._ReceiptError as e:
            return dict(e.result,file=name,published=False)
        except ValueError as e:
            raise ValueError(f'{name}：{e}') from e
        size += len(data)
        if size>256*1024*1024:
            raise ValueError('试装结果超出 256 MiB，请分批处理。')
        copies[name]=data
        row['trial_revision']=exb._revision(data)
        rows.append(row)
    _check(plan)
    return dict(state='preview',plan=plan,preview_id=papers._stamp(plan),copies=copies,outlines=outlines)


def publish(preview, accepted_defaults=False):
    plan=preview['plan']
    if papers._stamp(plan)!=preview['preview_id']:
        raise ValueError('预览已变化。')
    rows=deepcopy(plan['drawings'])
    if not accepted_defaults and any(c['defaults'] for r in rows for c in r['changes']):
        raise ValueError('请核对并明确接受模板默认值。')
    root,output=_check(plan)
    jobs={}
    for row in rows:
        name=row['file']
        data=preview['copies'][name]
        if exb._revision(data)!=row['trial_revision']:
            raise ValueError('试装副本内容已变化。')
        jobs[name]=(root/name,None,data)
    failure=batch._publish_set(output,rows,jobs,partial(_check,plan),
             writer=lambda original,before,changes,saved: ({},saved),report=plan)
    return failure or dict(plan,drawings=rows,state='templates_verified',published=True)


def _review(window, result):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QCheckBox,QDialog,QGraphicsScene,QGraphicsView,QVBoxLayout
    from .desktop import addrow,button,label,line,table
    if result['state']!='preview':
        return window.result(result)
    plan=result['plan']
    dialog=QDialog(window)
    dialog.setWindowTitle('模板试装 · 核对后另存')
    dialog.resize(1000,680)
    box=QVBoxLayout(dialog)
    box.addWidget(label(f"共 {len(plan['drawings'])} 张   →   {plan['output_folder']}",'heading'))
    grid=table(['图纸','图幅','操作','模板','保留值','模板新增值'])
    box.addWidget(grid)
    items=[]
    for row in plan['drawings']:
        for c in row['changes']:
            items.append((row['file'],c))
            fields=lambda v:'；'.join(f'{k}={s}' for k,s in v.items()) or '—'
            addrow(grid,[row['file'],row['paper'],c['action'],Path(c['template']).name,
                         fields(c['preserved']),fields(c['defaults'])])
    for j,width in enumerate((165,120,105,165,200)):
        grid.setColumnWidth(j,width)
    scene=QGraphicsScene(dialog)
    view=QGraphicsView(scene)
    box.addWidget(view)
    details=label('')
    box.addWidget(details)
    def draw(i,*_):
        if i<0:return
        name,c=items[i]
        scene.clear()
        for a,b in result['outlines'][name].get(c['action'][2:],[]):
            scene.addLine(a[0],-a[1],b[0],-b[1])
        if scene.items():
            view.fitInView(scene.itemsBoundingRect(),Qt.KeepAspectRatio)
        removed=set(c['old_fields'])-set(c['new_fields'])
        added=set(c['new_fields'])-set(c['old_fields'])
        fields='  ·  '.join(k+' → '+v for k,v in plan['field_map'].items()) if c['action']!='替换图框' else ''
        details.setText(c['template']+'\n新增字段：'+('、'.join(sorted(added)) or '无')+
                        '    旧版独有：'+('、'.join(sorted(removed)) or '无')+
                        ('\n字段映射：'+fields if fields else ''))
    grid.currentCellChanged.connect(draw)
    grid.selectRow(0)
    box.addWidget(label('仅显示试装后可读取的定义线，不代表文字排版或最终打印效果。悬停单元格可查看完整内容。'))
    accept=button('确认另存',dialog.accept,True)
    defaults=QCheckBox('已核对并接受所有模板新增值')
    required=any(c['defaults'] for _,c in items)
    defaults.setVisible(required)
    accept.setEnabled(not required)
    defaults.toggled.connect(accept.setEnabled)
    box.addLayout(line(defaults,None,button('取消',dialog.reject),accept))
    from PySide6.QtCore import QTimer
    QTimer.singleShot(0,dialog,lambda:draw(grid.currentRow()))
    try:
        if dialog.exec():
            window.run('发布模板副本',partial(publish,result,defaults.isChecked()),window.result)
        else:window.note.setText('已取消试装，未发布。')
    finally:dialog.deleteLater()


def _show(window,entries):
    from PySide6.QtWidgets import QDialog,QFileDialog,QMessageBox,QPlainTextEdit,QVBoxLayout
    from .desktop import addrow,button,combo,label,line,table
    dialog=QDialog(window)
    dialog.setWindowTitle('图框与标题栏模板')
    dialog.resize(950,560)
    box=QVBoxLayout(dialog)
    grid=table(['图幅 / 方向','张数','图框 .cfm','标题栏 .chd'])
    grid.setColumnWidth(0,150);grid.setColumnWidth(1,65);grid.setColumnWidth(2,335)
    grid.verticalHeader().setDefaultSectionSize(46)
    selectors={}
    for i,key in enumerate(sorted({v['key'] for v in entries.values()})):
        size,orientation=key.split('-')
        addrow(grid,[size+(' 横向' if orientation=='landscape' else ' 纵向'),
                     sum(v['key']==key for v in entries.values())])
        selectors[key]=[]
        for j in (2,3):
            field=combo(['不更换'])
            field.currentTextChanged.connect(field.setToolTip)
            grid.setCellWidget(i,j,field)
            selectors[key].append(field)
    def library():
        folder=QFileDialog.getExistingDirectory(dialog,'选择模板库目录（当前层）')
        if not folder:return
        try:
            files=sorted((p for p in Path(folder).iterdir() if p.suffix.lower() in ('.cfm','.chd') and p.is_file()),
                         key=lambda p:p.name.casefold())
        except OSError as e:
            QMessageBox.warning(dialog,'模板库不可用',str(e));return
        if not files:
            QMessageBox.warning(dialog,'模板库为空','请选择直接包含 .cfm 或 .chd 文件的目录。');return
        for pair in selectors.values():
            for field,ext in zip(pair,('.cfm','.chd')):
                for p in files:
                    if p.suffix.lower()==ext and field.findData(str(p))<0:
                        field.addItem(p.name if field.findText(p.name)<0 else str(p),str(p))
                        field.setItemData(field.count()-1,str(p),Qt.ToolTipRole)
    from PySide6.QtCore import Qt
    box.addLayout(line(button('添加模板库目录',library,True),label('可多次添加。按图幅和方向分组，每组至少选择一项。'),None))
    box.addWidget(grid)
    mapping=QPlainTextEdit()
    mapping.setPlaceholderText('标题栏字段映射（可选，每行一组）：旧字段=>新字段。同名自动保留，不允许迁移签审。')
    mapping.setMaximumHeight(95);box.addWidget(mapping)
    box.addWidget(label('标准单页 A0–A4。先换图框，再套标题栏。签审、字段丢失、同版无变化或尺寸冲突会停止整批。'))
    def submit():
        try:
            rules={key:[f.currentData() for f in pair] for key,pair in selectors.items()}
            if not all(any(pair) for pair in rules.values()):
                raise ValueError('每种图幅至少选择一个模板。')
            aliases=_pairs(mapping.toPlainText())
            if aliases and not any(title for frame,title in rules.values()):
                raise ValueError('字段映射仅用于标题栏。')
        except ValueError as e:
            QMessageBox.warning(dialog,'请核对模板',str(e));return
        out=window.destination('换模板')
        if not out:return
        dialog.accept()
        window.run('逐张试装模板',partial(prepare,window.root,out,entries,rules,aliases),partial(_review,window))
    box.addLayout(line(None,button('取消',dialog.reject),button('试装并预览',submit,True)))
    dialog.exec()
    dialog.deleteLater()


def open_templates(window):
    if window.ready():
        window.run('核对图幅和方向',partial(inventory,window.root,window.recursive,window.checked()),partial(_show,window))
