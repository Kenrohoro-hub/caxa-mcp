"""Assembly browser for the desktop drawing list."""
from decimal import localcontext

from . import assembly, drawing_set


_LABELS = {**drawing_set._LABELS, 'cycle': '循环引用', 'missing_code': '缺少代号',
           'depth_limit': '超出层级限制', 'assembly_unit_or_fraction': '部装单位或数量异常',
           'unresolved_assembly': '部装明细不完整', 'weight_differs': '总重不符'}


def _load(root, recursive, source, rows):
    # The desktop list does not retain BOM rows. Read all links once, without paging.
    scan = drawing_set._scan(root, recursive, source)
    if not scan.get('scan_complete'):
        raise ValueError(scan.get('message') or '工程明细读取失败，请重新扫描。')
    def versions(records):
        return {r['file']: (r.get('revision'), r.get('number')) for r in records}
    if versions(rows) != versions(scan['drawings']):
        raise ValueError('工程图纸已变化，请重新扫描后再查看装配树。')
    drawing_set._unchanged(root, recursive, scan)
    return scan


def _expand(scan, number, machines):
    nodes = []
    with localcontext() as ctx:
        ctx.prec = 768
        root, *_ = assembly._expand(scan['drawings'], scan['parts'], number, machines, None, nodes)
    nodes.sort(key=lambda n: n['branch'])
    return [dict(branch=(), target=root, code=number, kind='root',
                 expanded_quantity=str(machines), unit='台'), *nodes]


def _files(nodes, branch):
    return {n['target'] for n in nodes if n['branch'][:len(branch)] == branch
            and n['target'] and n['kind'] != 'excluded'}


def open_tree(window):
    if not window.root or not window.rows:
        return window.fail('请先扫描工程。')
    args = window.root, window.recursive, window.source, window.rows
    window.run('读取装配关系', lambda: _load(*args), lambda scan: _show(window, scan))


def _show(window, scan):
    from PySide6.QtCore import Qt, QSignalBlocker
    from PySide6.QtWidgets import (QComboBox, QDialog, QLabel, QLineEdit, QSpinBox,
                                   QTreeWidget, QTreeWidgetItem, QVBoxLayout)
    from .desktop import button, line

    drawings = {r['file']: r for r in window.rows}
    roots = [r for r in window.rows if r['kind'] in ('root_candidate', 'subassembly')]
    if not roots:
        return window.fail('没有可展开的装配图，请检查标题栏图号、重号和明细表。')
    roots.sort(key=lambda r: r['kind'] != 'root_candidate')
    dialog = QDialog(window)
    dialog.setWindowTitle('装配关系树')
    dialog.resize(1080, 640)
    layout = QVBoxLayout(dialog)
    root = QComboBox()
    for r in roots:
        root.addItem(f"{r['number']}  ·  {r['file']}", r['number'])
    preferred = root.findData(window.number.text().strip())
    root.setCurrentIndex(max(0, preferred))
    machines = QSpinBox()
    machines.setRange(1, 100000)
    machines.setValue(window.machines.value())
    search = QLineEdit()
    search.setPlaceholderText('输入完整图号或代号')
    hits = QComboBox()
    hits.setMinimumContentsLength(28)
    hits.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    tree = QTreeWidget()
    tree.setHeaderLabels(['图号 / 代号', '名称', '单套', '展开', '单位', '类型', '异常 / 提示', '关联图纸'])
    for i, width in enumerate([210, 130, 65, 75, 55, 90, 215]):
        tree.setColumnWidth(i, width)
    detail = QLabel()
    detail.setTextFormat(Qt.PlainText)
    detail.setWordWrap(True)
    nodes, items = [], {}

    def selected():
        item = tree.currentItem()
        return nodes[item.data(0, Qt.UserRole)] if item else None

    def describe():
        n = selected()
        if not n:
            return
        path = ' → '.join(n.get('path', []) + [n['target'] or n['code'] or '无代号'])
        origin = f"上级表 {n['table_index'] + 1} 第 {n['row']} 行    " if n['branch'] else ''
        detail.setText(origin + path)
        locate.setEnabled(bool(n['target']))
        preview.setEnabled(bool(n['target']))
        count = len(_files(nodes, n['branch']))
        apply.setText(f'替换打印勾选（分支 {count} 张）')
        apply.setEnabled(bool(count))

    def jump(index):
        item = hits.itemData(index)
        parent = item.parent()
        while parent:
            parent.setExpanded(True)
            parent = parent.parent()
        tree.setCurrentItem(item)
        tree.scrollToItem(item)

    def find(issues=False):
        hits.clear()
        code = search.text().strip().casefold()
        for n in nodes[1:]:
            item = items[n['branch']]
            match = item.text(6) if issues else code and n['code'].casefold() == code
            if match:
                path = ' → '.join(n['path'])
                hits.addItem(f"{path} · 表{n['table_index']+1} 行{n['row']} → {n['code']}", item)
        if hits.count():
            jump(0)
        else:
            hits.setPlaceholderText('当前装配下未找到')
            hits.setCurrentIndex(-1)

    def refresh():
        tree.clear()
        items.clear()
        hits.clear()
        detail.clear()
        for control in (apply, locate, preview):
            control.setEnabled(False)
        try:
            nodes[:] = _expand(scan, root.currentData(), machines.value())
        except ValueError as exc:
            detail.setText('无法展开装配关系：' + str(exc))
            return
        for index, n in enumerate(nodes):
            branch = n['branch']
            drawing = drawings.get(n['target'], {})
            flags = [*n.get('flags', []), n.get('issue'), *drawing.get('flags', [])]
            notes = [_LABELS.get(f, f) for f in flags if f]
            if drawing.get('note'):
                notes.append('部分解析')
            kind = {'root': '起始装配', 'assembly': '部装', 'excluded': '未计入',
                    'leaf': '零件' if n['target'] else _LABELS.get(n.get('match'), '末级')}
            item = QTreeWidgetItem(items[branch[:-1]] if branch else tree, [
                n['code'] or '—', n.get('name') or drawing.get('name', ''), n.get('quantity') or '—',
                n.get('expanded_quantity', '—'), n['unit'], kind[n['kind']],
                '；'.join(dict.fromkeys(notes)), n['target'] or '—'])
            item.setData(0, Qt.UserRole, index)
            item.setToolTip(6, item.text(6))
            items[branch] = item
        tree.expandToDepth(1)
        tree.setCurrentItem(items[()])

    def finish(action):
        n = selected()
        files = _files(nodes, n['branch'])
        window.search.clear()
        if action == 'print':
            with QSignalBlocker(window.grid):
                for i, r in enumerate(window.rows):
                    state = Qt.Checked if r['file'] in files else Qt.Unchecked
                    window.grid.item(i, 0).setCheckState(state)
            window.count_rows()
            for i in range(window.tabs.count()):
                if '打印' in window.tabs.tabText(i):
                    window.tabs.setCurrentIndex(i)
                    break
        row = list(drawings).index(n['target'])
        window.grid.selectRow(row)
        window.grid.scrollToItem(window.grid.item(row, 0))
        dialog.accept()
        if action == 'preview':
            window.preview_image()

    locate = button('主表定位', lambda: finish('locate'))
    preview = button('定位并预览', lambda: finish('preview'))
    apply = button('替换打印勾选', lambda: finish('print'), True)
    layout.addLayout(line(QLabel('起始装配'), root, QLabel('台数'), machines, None,
                          button('全部展开', tree.expandAll), button('全部折叠', tree.collapseAll)))
    layout.addLayout(line(search, button('反查引用', find), button('查看异常', lambda: find(True)), hits))
    layout.addWidget(tree, 1)
    layout.addWidget(detail)
    layout.addLayout(line(QLabel('按关联图纸去重，跳过未计入和无图行。仅勾选，不打印。'), None,
                          locate, preview, apply))
    for btn in dialog.findChildren(type(apply)):
        btn.setAutoDefault(False)
    tree.currentItemChanged.connect(describe)
    hits.activated.connect(jump)
    search.returnPressed.connect(find)
    root.currentIndexChanged.connect(refresh)
    machines.valueChanged.connect(refresh)
    refresh()
    dialog.exec()
    dialog.deleteLater()
