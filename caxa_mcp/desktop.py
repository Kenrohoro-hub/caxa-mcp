"""Desktop workflows use the same preview tokens and non-overwriting publishers as MCP."""
from functools import partial
from pathlib import Path
import json
import subprocess
import sys
from PySide6.QtCore import Qt, QThread, QUrl, Slot
from PySide6.QtGui import QDesktopServices, QPixmap, QColor
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QLabel, QPushButton, QLineEdit,
    QCheckBox, QComboBox, QVBoxLayout, QHBoxLayout, QTableWidget, QTableWidgetItem,
    QAbstractItemView, QFileDialog, QDialog, QMessageBox, QPlainTextEdit, QSpinBox,
    QSplitter, QProgressBar, QTabWidget)
from . import (__version__, connection, drawing_set, assembly, batch, reports, review, preview_image, native,
               version_convert, plot_pdf, plot_set, delivery, sheets, title_excel, bom_excel, renumber)

STYLE='''
QWidget {font: 10pt "Microsoft YaHei UI"; color:#1c3449; background:#f1f5f8;}
QLabel#brand {background:#122e43;color:#ffffff;font-size:17pt;font-weight:600;padding:15px 20px;}
QLabel#status {background:#122e43;color:#95e4cf;padding:10px 18px;}
QLabel#heading {font-size:12pt;font-weight:600; padding:4px 0px;}
QLabel#hint {color:#50677a; padding:4px 0px;}
QPushButton,QLineEdit,QComboBox,QSpinBox {background:white;border:1px solid #c6d4de;border-radius:5px;padding:7px 10px;}
QPushButton:hover {background:#e1f3f0;border-color:#309781;}
QPushButton#primary {background:#087b70;color:white;border:1px solid #087b70;font-weight:600;}
QPushButton#primary:hover {background:#075f57;}
QPushButton:disabled {color:#99acbb;}
QTableWidget,QPlainTextEdit {background:white;alternate-background-color:#f7fafb;border:1px solid #d3dfe6;gridline-color:#e5edf2;selection-background-color:#d2eee9;selection-color:#133449;}
QHeaderView::section {background:#e3edf3;padding:7px;border:none;border-right:1px solid #d5e3ed;font-weight:600;}
QTabWidget::pane {border:0;} QTabBar::tab {padding:9px 14px;background:#e2ebf0;}
QTabBar::tab:selected {background:white;color:#00786c;border-bottom:3px solid #087b70;font-weight:600;}
QProgressBar {border:0;background:#dbe6ed;height:4px;} QProgressBar::chunk {background:#138b79;}
'''


def button(text,fn,primary=False):
    w=QPushButton(text)
    if primary: w.setObjectName('primary')
    w.clicked.connect(lambda:fn())
    return w


def line(*widgets):
    box=QHBoxLayout()
    for w in widgets:
        if w is None: box.addStretch()
        else: box.addWidget(w)
    return box


def combo(values):
    box=QComboBox();box.addItems(values);return box


def label(text,kind='hint'):
    w=QLabel(text);w.setTextFormat(Qt.PlainText);w.setObjectName(kind);w.setWordWrap(True);return w


def table(headers):
    w=QTableWidget(0,len(headers));w.setHorizontalHeaderLabels(headers)
    w.verticalHeader().hide();w.setAlternatingRowColors(True)
    w.setSelectionBehavior(QAbstractItemView.SelectRows);w.setEditTriggers(QAbstractItemView.NoEditTriggers)
    w.horizontalHeader().setStretchLastSection(True);w.verticalHeader().setDefaultSectionSize(34)
    return w


def addrow(w,values):
    i=w.rowCount();w.insertRow(i)
    for j,v in enumerate(values):
        item=QTableWidgetItem('' if v is None else str(v));item.setToolTip(item.text())
        item.setFlags(item.flags() & ~Qt.ItemIsEditable);w.setItem(i,j,item)


def sheet_patch(data, entries):
    patch={}
    edits=[]
    for section,field,old,cell in entries:
        new=cell.text()
        if new==old:continue
        if new and not new.strip():raise ValueError('清空请删除全部内容，不要填空格。')
        if section=='bom':
            row,serial,col=field
            edits.append(dict(row=row,serial=serial,column=col,old=old,**({'new':new} if new else {'clear':True})))
        elif new:
            patch.setdefault(section+'_fields',{})[field]=new
        else:
            patch.setdefault('clear_'+section+'_fields',[]).append(field)
    if edits:
        patch['bom']=dict(file_revision=data['file_revision'],space_name=data['space_name'],edits=edits)
    if not patch:raise ValueError('没有待保存的更改。')
    return patch


def number_pairs(text):
    mapping={}
    targets=set()
    for i,row in enumerate(text.split('\n'),1):
        if not row:continue
        cells=row.split('\t')
        if len(cells)!=2:
            raise ValueError(f'第 {i} 行需两列，请从 Excel 复制旧图号和新图号，不含表头。')
        old,new=cells
        try:
            renumber._validate_rule({old:new},None,None)
        except ValueError as exc:
            raise ValueError(f'第 {i} 行：{exc}') from exc
        if old in mapping:raise ValueError(f'第 {i} 行旧图号重复：{old}')
        if new.casefold() in targets:raise ValueError(f'第 {i} 行新图号重复：{new}')
        if old.casefold()==new.casefold():raise ValueError(f'第 {i} 行图号未变或仅大小写不同。')
        mapping[old]=new
        targets.add(new.casefold())
    if not 1<=len(mapping)<=128:raise ValueError('请输入 1 至 128 组图号。')
    return mapping


def display_plan(plan):
    rows=[]
    for r in plan.get('drawings',[]):
        dest=r.get('output_path') or r.get('output_name') or r.get('output_file','')
        text=[f"{r['file']}   →   {dest}"]
        if r.get('paper'): text.append(f"   {r['paper']}  {'横向' if r['orientation']=='landscape' else '纵向'}  {r.get('action','')}")
        for c in r.get('changes',[]):
            where=f"明细第 {c['row']} 行（序号 {c.get('serial','')}）" if 'row' in c else ''
            text.append(f"   {where}{c.get('name') or c.get('column')}  {c.get('old','')}  →  {c.get('new') or '［清空］'}")
        rows.append('\n'.join(text))
    return '\n\n'.join(rows)+'\n\n完整核对清单\n'+json.dumps(plan,ensure_ascii=False,indent=2)


class Task(QThread):
    def __init__(self,fn,parent):
        super().__init__(parent); self.fn=fn;self.error=None
    def run(self):
        self.connection_info=None
        try: self.value=self.fn()
        except Exception as e: self.error=str(e) or type(e).__name__
        if self.title not in ('检测图板','启动图板并等待连接'):
            try:
                s=native.caxa_native_status()
                self.connection_info=(s,connection.diagnose(s,digest=connection.local_digest()))
            except (OSError,RuntimeError,ValueError):
                pass  # A status refresh must never replace a completed operation's receipt.


class Window(QMainWindow):
    def __init__(self):
        super().__init__(); self.setWindowTitle('CAXA 工程图纸助手 · 单机版');self.resize(1240,800)
        self.root=None;self.rows=[];self.job=None;self.recursive=False;self.source='offline';self.connected=False
        self.setAcceptDrops(True)
        body=QWidget(); self.setCentralWidget(body);box=QVBoxLayout(body);box.setContentsMargins(16,12,16,12)
        brand=label('工程图纸助手   /   CAXA','brand');self.status=label('本地模式','status')
        top=line(brand,self.status);top.setSpacing(0);top.setStretch(0,1);box.addLayout(top)
        self.path=QLineEdit();self.path.setReadOnly(True);self.path.setPlaceholderText('打开或拖入含有 EXB 图纸的文件夹')
        self.sub=QCheckBox('含子目录');self.mode=combo(['智能读取','快速读取（不启动图板）','原生读取']);self.path.setMinimumWidth(250)
        self.mode.setToolTip('智能读取遇到不完整的图纸时会尝试启动已配置的图板。')
        tools=line(button('打开工程',self.choose,True),self.path,self.sub,self.mode,button('重新扫描',self.rescan),button('检测图板',self.detect))
        tools.setStretch(1,1);box.addLayout(tools)
        self.search=QLineEdit();self.search.setPlaceholderText('筛选文件名、图号、名称、材料或问题');self.search.textChanged.connect(self.filter)
        self.count=label('尚未打开工程');box.addLayout(line(self.search,button('勾选可见',lambda:self.mark(True)),button('清空勾选',lambda:self.mark(False)),None,self.count))
        self.grid=table(['选','文件名','图号 / 编号','图名','材料','类型','检查结果'])
        for j,size in enumerate([45,205,160,180,128,99]):self.grid.setColumnWidth(j,size)
        self.grid.itemChanged.connect(self.count_rows);self.grid.cellDoubleClicked.connect(lambda *_:self.inspect())
        self.grid.currentCellChanged.connect(lambda *_:self.focus_changed())
        self.split=QSplitter(Qt.Vertical);self.split.addWidget(self.grid);self.tabs=QTabWidget();self.split.addWidget(self.tabs)
        self.split.setSizes([400,235]);box.addWidget(self.split,1)
        self.tab('图纸详情',self.details);self.tab('标题栏',self.titles);self.tab('整套改号',self.numbering);self.tab('打印 PDF',self.printing)
        self.tab('版本转换与整理',self.convert);self.tab('统计与 Excel',self.export)
        self.tab('工程工具',self.engineering)
        self.tab('插件维护',self.maintenance);self.tab('任务记录',self.history)
        self.bar=QProgressBar();self.bar.setTextVisible(False);self.bar.setFixedHeight(4);self.bar.setRange(0,1);box.addWidget(self.bar)
        self.note=label('本地处理   ·   不覆盖原图   ·   版本 '+__version__);box.addWidget(self.note)
        self.sub.toggled.connect(self.invalidate);self.mode.currentIndexChanged.connect(self.invalidate)
        self.detect()

    def tab(self,name,build):
        page=QWidget();layout=QVBoxLayout(page);build(layout);self.tabs.addTab(page,name)

    def details(self,b):
        from .desktop_tree import open_tree
        from .desktop_bom import open_bom
        self.focus=label('选择一行查看图纸，勾选决定批量范围。','heading');b.addWidget(self.focus)
        b.addLayout(line(button('查看标题栏及明细',self.inspect,True),button('原生编辑副本',self.edit_sheet),button('几何预览',self.preview_image),button('在目录中查看',self.reveal),None,button('启动图板',self.launch),button('定位插件',self.module)))
        b.addLayout(line(button('装配关系树',partial(open_tree,self)),button('明细表管理器',partial(open_bom,self)),
                         label('关系树按工程展开；明细编辑只针对高亮图纸。几何预览不代替整图。'),None));b.addStretch()

    def titles(self,b):
        from .desktop_titles import open_titles
        self.stage=QLineEdit();self.stage.setPlaceholderText('例如 SD');self.stage.setMaxLength(3)
        self.role=combo(['不修改其他字段','图名','材料','单位名称','图框登记','图号（单张）']);self.value=QLineEdit();self.value.setPlaceholderText('新值，空白不覆盖')
        self.sync=QCheckBox('只填写当前高亮零件图，并按图号同步勾选的装配明细')
        b.addLayout(line(QLabel('阶段标记'),self.stage,QLabel('填写字段'),self.role,self.value));b.addWidget(self.sync)
        b.addLayout(line(button('批量编辑表格 / Excel 对照',partial(open_titles,self),True),
                         label('表格独立读取勾选图纸，不使用上方填写值。'),None,button('预览批量填写',self.fill)));b.addStretch()

    def numbering(self,b):
        b.addWidget(label('按标题栏图号匹配，联动图框和装配明细编号，不改序号。整个工程另存，包含未勾选的图纸。'))
        self.pairs=QPlainTextEdit()
        self.pairs.setPlaceholderText('从 Excel 粘贴两列：旧图号 → 新图号（不含表头）。手输时用 Tab 分隔，每行一组。')
        b.addWidget(self.pairs,1)
        self.number_naming=combo(['保留原文件名','按新图号','按新图号和图名'])
        b.addLayout(line(QLabel('副本命名'),self.number_naming,button('清空映射',self.pairs.clear),
                         None,button('预览整套改号',self.renumber_job,True)))

    def renumber_job(self):
        if not self.ready(selected=False):return
        try:mapping=number_pairs(self.pairs.toPlainText())
        except ValueError as exc:return self.fail(str(exc))
        out=self.destination('改号')
        if out:self.plan('整套改号',renumber.caxa_renumber_drawing_set,dict(
            folder_path=str(self.root),output_folder=out,recursive=self.recursive,
            number_map=mapping,naming=['original','number','number_name'][self.number_naming.currentIndex()],
            include_catalog=True,resume=True))

    def printing(self,b):
        self.paper=combo(['所有标准图幅','仅 A3 和 A4','仅 A3','仅 A4']);self.group=QCheckBox('按幅面分目录');self.group.setChecked(True)
        self.books=QCheckBox('按幅面合订');self.books.setChecked(True);self.allbook=QCheckBox('生成总册');self.allbook.setChecked(True)
        b.addLayout(line(self.paper,self.group,self.books,self.allbook,None));b.addWidget(label('EXB To PDF.drv   ·   极限图形   ·   自动填满   ·   自动横竖向。仅勾选的图纸参与，打印期间请保持图板空闲。'))
        b.addLayout(line(None,button('增量打印 / 续跑',self.incremental),button('预览打印到原目录 / PDF',lambda:self.print_job(True)),button('指定目录并预览',lambda:self.print_job(False),True)));b.addStretch()

    def convert(self,b):
        self.version=combo(list(reversed(version_convert.SUPPORTED_EXB_VERSIONS)))
        self.naming=combo(['保留原文件名','按图号命名','图号 - 图名']);self.grouping=combo(['平放','保留子目录','按图纸类型'])
        b.addLayout(line(QLabel('勾选图纸转为'),self.version,None,button('预览转版',self.convert_job,True)))
        b.addLayout(line(QLabel('整个工程交付'),self.naming,self.grouping,None,button('预览整套交付',self.deliver)))
        b.addWidget(label('交付包含整个已扫描目录和图纸目录.xlsx，不按勾选筛选。所有输出选择原图树以外的新文件夹。'));b.addStretch()

    def export(self,b):
        self.number=QLineEdit();self.number.setPlaceholderText('总装图号');self.machines=QSpinBox();self.machines.setRange(1,100000)
        b.addLayout(line(QLabel('整套工程'),self.number,QLabel('台数'),self.machines,button('装配树与用量',lambda:self.xlsx('用量')),button('图纸检查表',lambda:self.xlsx('检查')),None))
        b.addLayout(line(QLabel('当前图纸'),button('明细分类统计',lambda:self.xlsx('统计')),None))
        b.addLayout(line(QLabel('勾选图纸'),button('导出标题填写表',lambda:self.xlsx('标题')),button('导出明细填写表',lambda:self.xlsx('明细')),button('导入标题表',lambda:self.import_book(False)),button('导入明细表',lambda:self.import_book(True)),None))
        b.addWidget(label('明细填写表和所有写回操作需要 CRX。导入标题表以表内文件为准，导入明细表须勾选与导出时相同的图纸。'));b.addStretch()

    def engineering(self,b):
        from .desktop_notes import open_notes
        from .desktop_templates import open_templates
        from .desktop_production import open_production
        b.addLayout(line(button('技术要求批量编辑',partial(open_notes,self),True),
                         button('图框与标题栏模板',partial(open_templates,self)),
                         label('使用勾选的图纸，原生核对并另存。'),None))
        b.addLayout(line(button('生产资料分类统计',partial(open_production,self)),
                         label('按工程装配关系展开。总装图号与台数见“统计与 Excel”。'),None))
        b.addStretch()

    def maintenance(self,b):
        self.maintenance_log=QPlainTextEdit()
        self.maintenance_log.setReadOnly(True)
        self.maintenance_log.setPlaceholderText('先检查本机登记和随包文件。安装、升级、修复、回滚或卸载前请保存图纸，正常退出图板。')
        self.rollback_version=QLineEdit()
        self.rollback_version.setPlaceholderText('保留版本号')
        self.rollback_version.setMaximumWidth(116)
        def action(text,command):
            return button(text,partial(self.maintain,command,text),command=='check')
        b.addLayout(line(action('检查配置','check'),action('安装并自动加载','install'),action('修复','repair'),
                         action('升级','upgrade'),self.rollback_version,action('回滚','rollback'),
                         action('撤销自动加载','uninstall'),None))
        b.addWidget(self.maintenance_log)
        b.addLayout(line(label('仅维护当前用户的登记，保留旧版文件。检查通过不代表图板已连接。'),
                         None,action('启动并验证样图','verify'),button('复制脱敏诊断',self.copy_diagnosis)))

    def maintain(self,command,text):
        args=[command]
        if command=='rollback':
            version=self.rollback_version.text().strip()
            if not version:return self.fail('请先检查配置，填写已保留的旧版本号。')
            args.append(version)
        if command not in ('check','verify'):
            prompt=f'确认执行“{text}”？此操作会改变当前用户的插件配置。请先保存图纸并退出 CAXA。'
            if QMessageBox.question(self,'插件维护',prompt,QMessageBox.Yes|QMessageBox.No,QMessageBox.No)!=QMessageBox.Yes:
                return
        def execute():
            entry=Path(__file__).with_name('plugin_manager.py')
            python=Path(sys.executable).with_name('python.exe')
            proc=subprocess.run([str(python),'-I','-B','-X','utf8',str(entry),*args],
                capture_output=True,encoding='utf8',creationflags=subprocess.CREATE_NO_WINDOW)
            if proc.returncode:raise ValueError(proc.stderr.strip() or '未完成维护，请重新检查配置。')
            if command=='verify':
                result=json.loads(proc.stdout)
                if result.get('state')!='sample_verified' or result.get('source_unchanged') is not True:
                    raise ValueError('未收到完整的样图验证结果。')
                method='已启动图板' if result['cold_start'] else '已复用当前图板'
                return (f"样图验证通过：{method}，CRX {result['crx']}，耗时 {result['elapsed_seconds']} 秒。\n"
                        f"已读取 {result['sample']} 的 {result['entities']} 个实体，原图未改变。\n"
                        f"模块 SHA256：{result['module_sha256']}")
            return proc.stdout.strip()
        self.maintenance_log.clear()
        self.run(text,execute,self.maintenance_log.setPlainText)

    def copy_diagnosis(self):
        def check():
            s=native.caxa_native_status()
            report=connection.redacted(dict(service=dict(version=__version__,expected_crx=connection.EXPECTED_CRX,
                manifest_consistent=None),crx=s,connection=connection.diagnose(s,digest=connection.local_digest())))
            return json.dumps(report,ensure_ascii=False,indent=2)
        def copied(text):
            QApplication.clipboard().setText(text)
            self.maintenance_log.setPlainText(text)
        self.run('复制脱敏诊断',check,copied)

    def history(self,b):
        self.log=QPlainTextEdit();self.log.setReadOnly(True);self.log.setMaximumBlockCount(4000);b.addWidget(self.log)

    def run(self,title,fn,callback):
        if self.job:return
        self.note.setText(title+'…');self.bar.setRange(0,0);self.centralWidget().setEnabled(False)
        self.job=Task(fn,self);self.job.title=title;self.job.callback=callback
        self.job.finished.connect(self.finished_task,Qt.QueuedConnection);self.job.start()

    @Slot()
    def finished_task(self):
        job=self.job;self.job=None;job.deleteLater();self.centralWidget().setEnabled(True);self.bar.setRange(0,1)
        try:
            if job.connection_info:
                self.connection_result(job.connection_info)
            if job.error:raise ValueError(job.error)
            self.note.setText(job.title+'完成');job.callback(job.value)
        except Exception as e:self.fail(str(e))

    def fail(self,msg):
        self.note.setText('任务未完成，请查看任务记录。');self.log.appendPlainText(msg)
        QMessageBox.warning(self,'任务未完成',msg[:1200])

    def closeEvent(self,event):
        if self.job:event.ignore();self.note.setText('任务正在执行，完成后可关闭窗口。')
        else:super().closeEvent(event)

    def detect(self):
        self.connected=False
        def inspect_connection():
            s=native.caxa_native_status()
            return s,connection.diagnose(s,digest=connection.local_digest())
        self.run('检测图板',inspect_connection,self.connection_result)

    def connection_result(self,pair):
        s,diagnosis=pair
        self.connected=diagnosis['state']=='ready'
        self.status.setText('本地模式   /   '+('CRX '+s.get('plugin_version','')+' 已连接' if self.connected else diagnosis['message']))
        self.log.appendPlainText('连接诊断：'+diagnosis['message']+'  ['+s['state']+']')

    def launch(self):
        self.connected=False
        def start():
            result=connection.launch(native.CAXAController(),native.caxa_native_status)
            return result['crx'],result['connection']
        self.run('启动图板并等待连接',start,self.connection_result)

    def module(self):
        root=Path(__file__).resolve().parents[1]
        folder=root/'crx' if (root/'runtime').exists() else root/'build/native-2027-candidate'
        if not (folder/'CaxaNativeControl.crx').is_file():return self.fail('未找到配套 CRX 1.6。')
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
        self.note.setText('已定位配套插件目录。请先检测图板；已加载时不要重复加载。')

    def choose(self):
        path=QFileDialog.getExistingDirectory(self,'选择工程目录',self.path.text())
        if path:self.scan(path)

    def dragEnterEvent(self,e):
        urls=e.mimeData().urls()
        if not self.job and len(urls)==1 and urls[0].isLocalFile() and Path(urls[0].toLocalFile()).is_dir():e.acceptProposedAction()

    def dropEvent(self,e):
        if not self.job:self.scan(e.mimeData().urls()[0].toLocalFile())

    def invalidate(self):
        self.__dict__.pop('_notes_draft',None)
        self.pairs.clear();self.number_naming.setCurrentIndex(0)
        self.root=None;self.rows=[];self.grid.setRowCount(0);self.count_rows();self.number.clear();self.note.setText('请重新扫描工程。')
        self.stage.clear();self.role.setCurrentIndex(0);self.value.clear();self.sync.setChecked(False)

    def rescan(self):
        if self.path.text():self.scan(self.path.text())
        else:self.choose()

    def scan(self,path):
        self.invalidate();self.path.setText(str(path));self.search.clear()
        self.source=['auto','offline','native_file'][self.mode.currentIndex()];self.recursive=self.sub.isChecked()
        self.run('扫描图纸',partial(drawing_set.caxa_check_drawing_set,str(path),recursive=self.recursive,source=self.source,limit=200),self.loaded)

    def loaded(self,result):
        if not result.get('scan_complete'):raise ValueError('扫描失败：'+str(result.get('message') or result.get('state')))
        self.root=Path(result['folder_path']);self.rows=result['drawings'];self.grid.blockSignals(True)
        kinds={'root_candidate':'总装候选','part':'零件','subassembly':'部装','unresolved':'待核对'}
        problems={}
        for item in result['issues']['items']:problems.setdefault(item['file'],set()).add(item['message'])
        for i,r in enumerate(self.rows):
            flags=sorted(problems.get(r['file'],set())|{drawing_set._LABELS.get(f,f) for f in r['flags']})
            if r.get('note'):flags.append('部分解析')
            method='原生' if r.get('source',self.source)=='native_file' else '快速'
            addrow(self.grid,['',r['file'],r.get('number'),r.get('name'),r.get('material'),kinds[r['kind']],method+' · '+('；'.join(flags) or '已读取')])
            self.grid.item(i,0).setCheckState(Qt.Unchecked)
            if flags:self.grid.item(i,6).setForeground(QColor('#9c5317'))
        self.grid.blockSignals(False);self.grid.selectRow(0);self.focus_changed();self.count_rows()
        roots=result['project_index']['root_candidates']
        if len(roots)==1:self.number.setText(roots[0]['number'])
        self.note.setText(f"共 {result['bom_row_count']} 条明细，{result['issues']['count']} 条核对提示。完整问题请导出图纸检查表。")

    def focus_changed(self):
        i=self.grid.currentRow()
        if hasattr(self,'focus'):self.focus.setText(self.rows[i]['file'] if 0<=i<len(self.rows) else '请选择图纸')

    def count_rows(self):
        total=self.grid.rowCount();shown=sum(not self.grid.isRowHidden(i) for i in range(total))
        hidden=sum(self.grid.isRowHidden(i) and self.grid.item(i,0).checkState()==Qt.Checked for i in range(total))
        self.count.setText(f'显示 {shown} / {total} 张    已勾选 {len(self.checked())} 张'
                           + (f'（含筛选隐藏的 {hidden} 张）' if hidden else ''))

    def checked(self):
        return [Path(r['file']).as_posix() for i,r in enumerate(self.rows) if self.grid.item(i,0).checkState()==Qt.Checked]

    def mark(self,on):
        self.grid.blockSignals(True)
        for i in range(len(self.rows)):
            if not on or not self.grid.isRowHidden(i):self.grid.item(i,0).setCheckState(Qt.Checked if on else Qt.Unchecked)
        self.grid.blockSignals(False);self.count_rows()

    def filter(self,text):
        for i in range(len(self.rows)):
            self.grid.setRowHidden(i,not any(text.casefold() in self.grid.item(i,j).text().casefold() for j in range(1,7)))
        if self.grid.currentRow()>=0 and self.grid.isRowHidden(self.grid.currentRow()):self.grid.clearSelection();self.grid.setCurrentCell(-1,-1)
        self.count_rows()

    def current(self):
        i=self.grid.currentRow()
        if not self.root or i<0 or self.grid.isRowHidden(i):return None
        return self.root/self.rows[i]['file']

    def reveal(self):
        if self.current():QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.current().parent)))

    def inspect(self):
        p=self.current()
        if not p:return self.fail('请先选中一行图纸。')
        self.run('读取图纸',lambda:sheets._snapshot(str(p),None,self.source),partial(self.show_sheet,p))

    def edit_sheet(self):
        p=self.current()
        if not p or not self.ready(False,True):return
        self.run('读取原生字段',lambda:sheets._snapshot(str(p),None,'native_file'),partial(self.show_sheet,p,editable=True))

    def show_sheet(self,p,data,editable=False):
        if data.get('state')!='sheet_read':raise ValueError(data['state'])
        d=QDialog(self);d.setWindowTitle(p.name+'  /  已保存的图纸');d.resize(930,580);b=QVBoxLayout(d);tabs=QTabWidget();b.addWidget(tabs)
        entries=[]
        def allow(t,section,field,old,col):
            if not editable or not isinstance(old,str):return
            t.setEditTriggers(QAbstractItemView.DoubleClicked|QAbstractItemView.EditKeyPressed)
            cell=t.item(t.rowCount()-1,col)
            cell.setFlags(cell.flags()|Qt.ItemIsEditable);cell.setBackground(QColor('#fff0be'))
            entries.append((section,field,old,cell))
        for key,name in [('title','标题栏'),('frame','图框')]:
            t=table(['字段名','已保存内容']);t.setColumnWidth(0,220);tabs.addTab(t,name)
            for block in data[key]:
                for field in block['fields']:
                    addrow(t,[field['name'],field['value']])
                    if sheets._writable_field(field['name']):allow(t,key,field['name'],field['value'],1)
        for k,tab in enumerate(data['tables'],1):
            if tab.get('error'):tabs.addTab(label(str(tab['error'])),f'明细 {k}');continue
            t=table(tab['headers']);tabs.addTab(t,f'明细 {k}')
            cols,_=sheets._columns(tab['headers'],tab['rows'])
            for i,r in enumerate(tab['rows'],1):
                addrow(t,r or ['未识别'])
                if editable and r and 'serial' in cols:
                    for role in ('name','material','quantity','remark'):
                        if role in cols:
                            j=cols[role]
                            allow(t,'bom',(i,r[cols['serial']],tab['headers'][j]),r[j],j)
            t.resizeColumnsToContents()
        if editable:
            b.addLayout(line(label('双击黄色格修改，删除文本表示清空；序号、明细编号及签批受保护。'),None,button('预览副本',d.accept,True)))
        else:b.addWidget(label('只读查看。使用“原生编辑副本”可直接修改受支持字段。'))
        try:
            if d.exec() and editable:
                patch=sheet_patch(data,entries)
                out=self.destination('编辑')
                if not out:return
                args=dict(folder_path=str(self.root),recursive=self.recursive,output_folder=out,naming='original',
                          files={p.relative_to(self.root).as_posix():patch})
                def checked(**kw):
                    batch._read_unchanged(p,data['file_revision'])
                    return batch.caxa_batch_update_titleblocks(**kw)
                self.plan('编辑副本',checked,args)
        finally:d.deleteLater()

    def preview_image(self):
        p=self.current()
        if not p:return self.fail('请先选中一行图纸。')
        def render():
            _,_,_,doc,page=review._load(str(p),None)
            return preview_image._render(doc,page,[])[0]
        def show(data):
            d=QDialog(self);d.setWindowTitle(p.name+' · 几何定位（非完整图纸）');b=QVBoxLayout(d);image=QPixmap()
            if not image.loadFromData(data):raise ValueError('无法显示预览。')
            w=QLabel();w.setPixmap(image.scaled(990,650,Qt.KeepAspectRatio,Qt.SmoothTransformation));b.addWidget(w);d.exec();d.deleteLater()
        self.run('生成离线定位图',render,show)

    def destination(self,title):
        path,_=QFileDialog.getSaveFileName(self,'指定尚不存在的新目录',str(self.root.parent/(self.root.name+'-'+title)),'所有文件 (*)')
        return path

    def ready(self,selected=True,crx=False):
        if not self.root or (selected and not self.checked()):self.fail('请先扫描工程并勾选要处理的图纸。');return False
        # The native operation checks the current session, not the stale startup indicator.
        return True

    def plan(self,title,fn,args):
        def confirm(result):
            if result.get('state')!='preview' or not result.get('preview_id'):return self.result(result)
            d=QDialog(self);d.setWindowTitle(title+' · 核对后另存');d.resize(880,580);b=QVBoxLayout(d)
            target=args.get('output_folder') or result.get('output_folder') or result.get('output_path','')
            count=len(result['drawings']) if 'drawings' in result else 1
            b.addWidget(label(f"{title}   /   {count} 张    ·    {target}",'heading'))
            if result.get('operation')=='edit_rows_copy':
                change=result['change']
                action={'insert':'插入行（不创建引线）','delete':'删除行并重建普通二维表','sort':'调整行顺序'}[change['action']]
                b.addWidget(label(f"{action} · 已核对 {change['verified_callouts']} 条引线"))
                grid=table(['行位置','原序号','新序号'])
                old,new=change['old_order'],change['new_order']
                for i in range(max(len(old),len(new))):
                    addrow(grid,[i+1,old[i] if i<len(old) else '',new[i] if i<len(new) else ''])
                b.addWidget(grid)
                values=change.get('new') or change.get('old')
                if values:b.addWidget(label('  ·  '.join(f'{k}：{v}' for k,v in values.items())))
            elif result.get('operation')=='renumber_drawing_set':
                b.addWidget(label(f"整套另存（不限勾选） · 改号 {result['number_count']} 个 · 改动 {result['changed_file_count']} 张 · 联动明细 {result['reference_count']} 行 · 已完成 {result.get('completed_files',0)} 张"))
                grid=table(['原文件','位置','旧值','新值','副本文件'])
                for row in result['drawings']:
                    for c in row['changes']:
                        pos=(f"明细第 {c['row']} 行 · 序号 {c.get('serial','')}" if 'row' in c else
                             ('标题栏' if c['section']=='title' else '图框')+' · '+c['name'])
                        if 'row' in c:pos+=' · '+c['column']
                        addrow(grid,[row['file'],pos,c['old'],c['new'] or '［清空］',row['output_name']])
                    if not row['changes']:
                        addrow(grid,[row['file'],'原样复制',row['old_number'],row['number'],row['output_name']])
                grid.resizeColumnsToContents();b.addWidget(grid)
            else:
                preview=QPlainTextEdit();preview.setReadOnly(True);preview.setPlainText(display_plan(result));b.addWidget(preview)
            b.addLayout(line(label('任何原图变化均需要重新预览。'),None,button('取消',d.reject),button('确认执行',d.accept,True)))
            ok=d.exec();d.deleteLater()
            if ok:self.run(title,partial(fn,**args,preview_id=result['preview_id']),self.result)
            else:self.note.setText('已取消，未发布。')
        self.run('准备预览',partial(fn,**args),confirm)

    def result(self,r):
        self.log.appendPlainText(json.dumps(r,ensure_ascii=False,indent=2,default=str))
        if r.get('state')=='no_changes':self.note.setText('没有改动，未生成副本。');return
        if r.get('state')=='paused':
            self.note.setText(f"已暂停，剩余 {r['remaining_prints']} 张。续跑时使用相同参数和输出目录。")
            return
        if not r.get('published'):
            if r.get('problems'):return self.fail('未发布：'+'；'.join(map(str,r['problems'][:4]))+'。详见任务记录。')
            detail=r.get('message') or r.get('reason') or r.get('failure') or r.get('receipt') or [(x.get('file'),x.get('issues') or x.get('blocked')) for x in r.get('drawings',[]) if x.get('issues') or x.get('blocked')][:3]
            return self.fail(f"{r.get('state')}  {detail or ''}\n请查看任务记录。回执不明时请勿重复提交。")
        prefix='仅部分用量，请查看待核对页' if r.get('state')=='assembly_partial' else '已完成'
        if r.get('state')=='renumber_verified':
            prefix=f"已核验 {r['file_count']} 张，改号 {r['number_count']} 个，联动明细 {r['reference_count']} 行"
        warnings={'possible_clipping':'图形贴边，请核对是否裁切',
                  'small_content_or_large_margins':'图形偏小或留白较大',
                  'isolated_marks':'有孤立标记','frame_not_confirmed':'未确认图框'}
        checks=[]
        for row in r.get('drawings',[]):
            flags=(row.get('quality') or {}).get('warnings',[])
            if flags:
                checks.append(row['file']+'：'+'；'.join(warnings.get(f,f) for f in flags))
        if checks:
            self.log.appendPlainText('PDF 待核对\n'+'\n'.join(checks))
            prefix=f'已生成，{len(checks)} 张 PDF 待核对（见任务记录）'
        elif r.get('target_application_verified') is False:
            prefix='已转存并在当前图板重读，未用目标版本打开验证'
        self.note.setText(prefix+'   ·   '+str(r.get('output_path') or r.get('output_folder') or r.get('manifest') or '详见任务记录'))

    def fill(self):
        if not self.ready(crx=True):return
        keys=[None,'name','material','company','registration','number'];key=keys[self.role.currentIndex()];stage=self.stage.text().strip()
        if not stage and not key:return self.fail('请填写阶段标记或选择一个字段。')
        if key=='number' and len(self.checked())!=1:return self.fail('图号只允许单张填写，请勿批量重复编号。')
        if key and not self.value.text().strip():return self.fail('请输入新值。')
        if self.sync.isChecked() and key not in ('name','material'):return self.fail('请选择图名或材料。')
        files={n:{} for n in self.checked()}
        roles={key:self.value.text()} if key else None
        if self.sync.isChecked():
            p=self.current()
            if not p or p.relative_to(self.root).as_posix() not in files or len(files)<2 or stage:
                return self.fail('请高亮并勾选一张零件图，同时勾选装配图。联动时请留空阶段标记。')
            files[p.relative_to(self.root).as_posix()]={'role_fields':roles}
            roles=None
        out=self.destination('填写')
        if out:self.plan('填写标题栏',batch.caxa_batch_update_titleblocks,dict(folder_path=str(self.root),output_folder=out,resume=True,
            recursive=self.recursive,files=files,naming='original',stage_mark=stage or None,
            role_fields=roles,sync_bom_from_titles=[key] if self.sync.isChecked() else None))

    def incremental(self):
        if not self.ready(crx=True):return
        if self.paper.currentIndex():return self.fail('增量模式按勾选范围出图，请将图幅改为“所有标准图幅”。')
        d=QDialog(self);d.setWindowTitle('增量打印 / 断点续跑');b=QVBoxLayout(d)
        prev=QLineEdit();prev.setReadOnly(True);prev.setPlaceholderText('首次出图留空，续跑沿用原参数')
        limit=QSpinBox();limit.setRange(0,128);limit.setSpecialValueText('不限')
        b.addLayout(line(prev,button('选择上版目录',lambda:prev.setText(QFileDialog.getExistingDirectory(d,'选择含 plots.json 的目录')))))
        b.addLayout(line(QLabel('本轮最多新打印张数'),limit));b.addWidget(button('指定输出并预览',d.accept,True))
        if not d.exec():return
        out=self.destination('增量出图')
        if out:self.plan('增量打印',plot_set.caxa_publish_plot_set,dict(folder_path=str(self.root),output_folder=out,
            previous_folder=prev.text() or None,files=self.checked(),recursive=self.recursive,max_prints=limit.value() or None,
            group_by_paper=self.group.isChecked(),book_by_paper=self.books.isChecked(),book_name='全套图纸.pdf' if self.allbook.isChecked() else None))

    def print_job(self,default):
        if not self.ready(crx=True):return
        dest=None if default else QFileDialog.getExistingDirectory(self,'选择 PDF 保存目录')
        if not default and not dest:return
        self.plan('批量打印',plot_pdf.caxa_batch_print_pdf,dict(folder_path=str(self.root),files=self.checked(),recursive=self.recursive,
            output_folder=dest,group_by_paper=self.group.isChecked(),book_by_paper=self.books.isChecked(),
            paper_sizes=[None,['A3','A4'],['A3'],['A4']][self.paper.currentIndex()],book_name='全套图纸.pdf' if self.allbook.isChecked() else None))

    def convert_job(self):
        if not self.ready(crx=True):return
        out=self.destination(self.version.currentText())
        if out:self.plan('批量转版',version_convert.caxa_batch_convert_exb_version,dict(folder_path=str(self.root),output_folder=out,
            recursive=self.recursive,files=self.checked(),target_version=self.version.currentText()))

    def deliver(self):
        if not self.ready(False):return
        out=self.destination('交付')
        if out:self.plan('整套交付',delivery.caxa_prepare_delivery,dict(folder_path=str(self.root),output_folder=out,source=self.source,
            recursive=self.recursive,naming=['original','number','number_name'][self.naming.currentIndex()],organize=['flat','source','kind'][self.grouping.currentIndex()]))

    def xlsx(self,kind):
        if not self.ready(kind in ('标题','明细'),kind=='明细'):return
        p=self.current();args=dict(folder_path=str(self.root),recursive=self.recursive,source=self.source)
        if kind=='用量':
            if not self.number.text().strip():return self.fail('请填写总装图号。')
            fn=assembly.caxa_analyze_assembly;args.update(root_number=self.number.text().strip(),machines=self.machines.value())
        elif kind=='检查':fn=drawing_set.caxa_check_drawing_set
        elif kind=='统计':
            if not p:return self.fail('请选中一张装配图。')
            fn=reports.caxa_export_bom_excel;args=dict(file_path=str(p),source=self.source)
        else:
            fn=title_excel.caxa_export_titleblocks_excel if kind=='标题' else bom_excel.caxa_export_bom_edit_excel
            args['files']=self.checked()
            if kind=='明细':args.pop('source')
        path,_=QFileDialog.getSaveFileName(self,'另存为新工作簿',str(self.root.parent/(self.root.name+'-'+kind+'.xlsx')),'Excel (*.xlsx)')
        if path:self.run('导出'+kind,partial(fn,output_path=path,**args),self.result)

    def import_book(self,bom):
        if not self.ready(bom,True):return
        path,_=QFileDialog.getOpenFileName(self,'选择已填写的工作簿','','Excel (*.xlsx)')
        if not path:return
        out=self.destination('回写')
        if not out:return
        args=dict(folder_path=str(self.root),workbook_path=path,output_folder=out,recursive=self.recursive)
        if bom:args['files']=self.checked()
        else:args['naming']='original'
        self.plan('明细回写' if bom else '标题回写',bom_excel.caxa_import_bom_excel if bom else title_excel.caxa_import_titleblocks_excel,args)


def main():
    app=QApplication(sys.argv);app.setStyleSheet(STYLE);window=Window();window.show()
    return app.exec()
