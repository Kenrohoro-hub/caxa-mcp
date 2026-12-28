"""Single highlighted drawing, saved EXB only."""
import csv
import io
import json

from . import batch, design, exb_workflow as exb, sheets
from .caxa_controller import _desktop_operation


def _columns(table):
    headers, rows = table['headers'], table['rows']
    if (not rows or not all(headers) or len(set(headers)) != len(headers)
            or any(not r or len(r) != len(headers) for r in rows)):
        raise ValueError('需要完整的明细表和唯一列名。')
    cols, ambiguous = sheets._columns(headers, rows)
    if ambiguous or 'serial' not in cols:
        raise ValueError('列名有歧义或无法确定序号列。')
    serials = [sheets._display_serial(r[cols['serial']]) for r in rows]
    if not all(serials) or len(set(serials)) != len(rows):
        raise ValueError('序号为空或重复，不能定位明细行。')
    weights = sheets._weight_columns(headers)
    if weights and 'quantity' in cols:
        cols['weight'] = weights[0]
    return cols


@_desktop_operation()
def _edit_rows(**kwargs):
    return design.caxa_edit_bom_rows(**kwargs)


@_desktop_operation()
def _edit_cells(file_path, output_path, space_name, file_revision, edits, preview_id=None):
    source, data, revision = design._source(file_path, file_revision)
    output = exb._output_path(output_path)
    batch._validate_name(output.name)
    if not file_revision or not edits:
        raise ValueError('缺少源图版本或修改内容。')
    before = sheets._inspect_for_edit(data, edits, None, None)
    if before['state'] != 'sheet_read':
        return dict(before, published=False)
    sheets._check_page(before, space_name)
    _columns(before.get('bom') or {'headers': [], 'rows': []})
    # CRX does not accept text clears in a weight recalculation request.
    steps = []
    for clear in (False, True):
        group = [e for e in edits if bool(e.get('clear')) == clear]
        steps.extend(sheets._bom_steps(before, group, recalculate_weights=not clear))
    changes = [c for chunk, _ in steps for c in chunk]
    if not changes or len({(c['row'], c['column']) for c in changes}) != len(changes):
        raise ValueError('没有改动或存在重复目标。')
    plan = dict(source_path=str(source), source_revision=revision, space_name=space_name,
                output_path=str(output), drawings=[dict(file=source.name, output_path=str(output), changes=changes)])
    key = exb._revision(json.dumps(plan, sort_keys=True).encode())

    def unchanged():
        batch._read_unchanged(source, revision)
        if output.parent.resolve(strict=True) != output.parent:
            raise ValueError('输出目录已改变，请重新预览。')

    if preview_id is None:
        unchanged()
        return dict(plan, state='preview', published=False, preview_id=key)
    if preview_id != key:
        raise ValueError('明细或路径已改变，请重新预览。')
    after, saved = sheets._write_verified(data, before, changes, (steps, None))
    if saved is None:
        return dict(after, published=False)
    exb._publish(saved, output, unchanged)
    return dict(plan, state='bom_verified', published=True, reopened_by_crx=True,
                output_revision=exb._revision(saved), request_id=after.get('request_id'))


def _paste(grid, text):
    from PySide6.QtCore import Qt
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter='\t', strict=True))
    except csv.Error as exc:
        raise ValueError('请粘贴规则的单元格区域。') from exc
    if not rows or not rows[0] or any(len(r) != len(rows[0]) for r in rows):
        raise ValueError('请粘贴矩形区域，清空单格请用清空按钮。')
    pending = []
    for i, row in enumerate(rows, grid.currentRow()):
        for j, value in enumerate(row, grid.currentColumn()):
            cell = grid.item(i, j) if i >= 0 and j >= 0 else None
            if cell is None or not cell.flags() & Qt.ItemIsEditable:
                raise ValueError('区域越界或包含只读列，未粘贴。')
            if any(ord(c) < 32 for c in value):
                raise ValueError('不支持多行内容。')
            pending.append((cell, value))
    for cell, value in pending:
        cell.setText(value)


def open_bom(window):
    path = window.current()
    if not path:
        return window.fail('请先高亮选中一张图纸。')
    if window.ready(False, True):
        window.run('读取明细表', lambda: sheets._snapshot(str(path), None, 'native_file'),
                   lambda data: _show(window, path, data))


def _show(window, path, data):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QShortcut, QKeySequence
    from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QDialogButtonBox,
                                   QFileDialog, QFormLayout, QLineEdit, QMessageBox, QSpinBox, QVBoxLayout)
    from . import desktop as ui

    if data.get('state') != 'sheet_read':
        return window.result(data)
    sheets._check_page(data, data['space_name'])
    if len(data['tables']) != 1 or data['tables'][0].get('error'):
        raise ValueError('需要一张可读取的原生明细表。')
    table = data['tables'][0]
    cols = _columns(table)
    headers, rows = table['headers'], table['rows']
    texts = {cols[k] for k in ('name', 'material', 'remark') if k in cols}
    editable = texts | {cols[k] for k in ('quantity', 'weight') if k in cols}
    dialog = QDialog(window)
    dialog.setWindowTitle('明细表管理器 · ' + path.name)
    dialog.resize(980, 580)
    box = QVBoxLayout(dialog)
    box.addWidget(ui.label('双击黄色格修改，Ctrl+V 从当前格粘贴，空格位将清空文本。数量、单重须为正数，总重在预览时重算。'))
    grid = ui.table(headers)
    grid.setSelectionBehavior(QAbstractItemView.SelectItems)
    grid.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
    grid.verticalHeader().show()
    entries = []
    for i, row in enumerate(rows, 1):
        ui.addrow(grid, row)
        for j in sorted(editable):
            if isinstance(row[j], str):
                cell = grid.item(i-1, j)
                cell.setFlags(cell.flags() | Qt.ItemIsEditable)
                cell.setBackground(QColor('#fff0be'))
                entries.append(('bom', (i, row[cols['serial']], headers[j]), row[j], cell))
    grid.resizeColumnsToContents()
    box.addWidget(grid)
    sort = ui.combo([])
    for k in ('serial', 'code', 'name', 'material'):
        if k in cols:
            sort.addItem(headers[cols[k]], k)
    request = {}

    def insert():
        form = QDialog(dialog)
        form.setWindowTitle('插入明细 · 新序号沿用原前缀，不创建引线')
        layout = QFormLayout(form)
        pos = QSpinBox()
        pos.setRange(1, len(rows)+1)
        pos.setValue(grid.currentRow()+1 if grid.currentRow() >= 0 else len(rows)+1)
        layout.addRow('插入后行号', pos)
        fields = {}
        for role in ('serial', 'code', 'name', 'material', 'quantity', 'weight', 'remark'):
            if role in cols:
                h = headers[cols[role]]
                fields[h] = QLineEdit()
                layout.addRow(h + (' *' if role in ('serial', 'name', 'quantity') else ''), fields[h])
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(form.accept)
        buttons.rejected.connect(form.reject)
        layout.addRow(buttons)
        if form.exec():
            return dict(action='insert', insert_at=pos.value(),
                        values={h: w.text() for h, w in fields.items() if w.text()})

    def act(action):
        try:
            if action == 'paste':
                return _paste(grid, QApplication.clipboard().text())
            if action == 'clear':
                cells = grid.selectedItems()
                if not cells or any(c.column() not in texts or not c.flags() & Qt.ItemIsEditable for c in cells):
                    raise ValueError('仅可清空名称、材料和备注。')
                for cell in cells:
                    cell.setText('')
                return
            if action == 'edit':
                args = ui.sheet_patch(data, entries)['bom']
            elif any(cell.text() != old for _, _, old, cell in entries):
                raise ValueError('增删排序与单元格修改须分开另存，请先处理已编辑内容。')
            elif action == 'sort':
                args = dict(action='sort', sort_by=sort.currentData())
            elif action in ('up', 'down'):
                indexes = {c.row() for c in grid.selectedItems()}
                if len(indexes) != 1:
                    raise ValueError('请选择一行。')
                i = indexes.pop()
                j = i + (-1 if action == 'up' else 1)
                if not 0 <= j < len(rows):
                    raise ValueError('已到表格边界。')
                order = [r[cols['serial']] for r in rows]
                order[i], order[j] = order[j], order[i]
                args = dict(action='sort', serial_order=order)
            elif action == 'insert':
                args = insert()
                if not args:
                    return
            else:
                indexes = {c.row() for c in grid.selectedItems()}
                if len(indexes) != 1 or len(rows) < 2:
                    raise ValueError('请选择一行，且至少保留一行。')
                serial = rows[indexes.pop()][cols['serial']]
                if QMessageBox.question(dialog, '确认普通二维表',
                        f'删除序号 {serial} 将重建表格，丢失合并和三维导入信息。仅允许无引线行。\n确认是普通二维表且可以重建？',
                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                    return
                args = dict(action='delete', delete_serial=serial, plain_2d=True)
            out, _ = QFileDialog.getSaveFileName(dialog, '另存为新图纸', str(path.with_name(path.stem+'-明细.exb')), 'EXB (*.exb)')
            if out:
                request.update(args, file_path=str(path), output_path=out, space_name=data['space_name'],
                               file_revision=data['file_revision'])
                dialog.accept()
        except ValueError as exc:
            QMessageBox.warning(dialog, '请检查明细', str(exc))

    def button(title, action, primary=False):
        b = ui.button(title, lambda: act(action), primary)
        b.setAutoDefault(False)
        return b

    QShortcut(QKeySequence.Paste, grid, lambda: act('paste'), context=Qt.WidgetShortcut)
    box.addLayout(ui.line(button('粘贴', 'paste'), button('清空选区', 'clear'), None, button('预览编辑', 'edit', True)))
    box.addWidget(ui.label('结构操作单独预览另存，保留原序号。删除仅限普通二维表。'))
    box.addLayout(ui.line(button('插入行…', 'insert'), button('删除选中行…', 'delete'),
                          button('上移', 'up'), button('下移', 'down'), None, sort, button('预览升序', 'sort')))
    try:
        if dialog.exec() and request:
            window.plan('明细表', _edit_cells if 'edits' in request else _edit_rows, request)
    finally:
        dialog.deleteLater()
