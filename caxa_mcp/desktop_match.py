"""Read a local comparison sheet and return reviewed edits only."""
from collections import Counter, defaultdict
from pathlib import PureWindowsPath

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter


ALIASES = {
    '图号': ('旧图号', '原图号', '图纸编号', '图样代号', '图纸代号', '零件代号', '编号', '代号', 'number'),
    '文件名': ('文件', '图纸文件', '文件路径', 'file', 'filename'),
    '图名': ('图纸名称', '零件名称', '名称', 'name'),
    '材料': ('材料名称', '材质', '用料', 'material'),
    '新图号': ('新编号', '新代号', '新图纸编号', 'new number'),
}
CURRENT = {'新图号': 'number', '图号': 'number', '图名': 'name', '材料': 'material'}
KEYS = {'图号': 'number', '文件名': 'file', '图名': 'name'}


def _value(cell):
    value = cell.value
    if cell.data_type in ('f', 'e'):
        return None
    if value is None:
        return ''
    if isinstance(value, str):
        value = value.strip()
        if value.startswith(('=', '+', '-', '@', '$')) or '%<' in value or any(ord(c) < 32 for c in value):
            return None
        return value
    # Never recover identifiers by rounding a float or trusting cached formulas.
    if type(value) is int and abs(value) < 10**15:
        fmt = cell.number_format
        if fmt in ('General', '@'):
            return str(value)
        if value >= 0 and set(fmt) == {'0'}:
            return str(value).zfill(len(fmt))
    return None


def _grid(sheet):
    sheet.reset_dimensions()
    rows = []
    for num, row in enumerate(sheet.iter_rows(), 1):
        if num > 10000 or len(row) > 256:
            raise ValueError('请将对照表整理至 10000 行、256 列以内。')
        rows.append([_value(c) for c in row])
    if len(rows) < 2:
        raise ValueError('该工作表缺少表头或数据行。')
    return rows


def _infer(headers, fields):
    result = {}
    for field in dict.fromkeys([*KEYS, *fields]):
        names = {s.casefold() for s in (field, *ALIASES.get(field, ()))}
        hits = [i for i, h in enumerate(headers) if h and h.casefold() in names]
        if len(hits) == 1:
            result[field] = hits[0]
    return result


def _key(value, kind):
    value = str(value or '').strip()
    if kind == '文件名':
        path = PureWindowsPath(value)
        value = path.stem if path.suffix.lower() == '.exb' else path.name
    return value.casefold()


def _candidates(rows, header, kind, column, mapping, records):
    index = defaultdict(list)
    skipped = []
    for n, row in enumerate(rows[header:], header + 1):
        cells = {i: row[i] if i < len(row) else '' for i in {column, *mapping.values()}}
        skipped.extend(f'{get_column_letter(i+1)}{n}' for i, v in cells.items() if v is None)
        key = _key(cells[column], kind)
        if key:
            index[key].append((n, cells))
    keys = [_key(r.get(KEYS[kind]), kind) for r in records]
    counts = Counter(keys)
    groups = []
    for record, key in zip(records, keys):
        choices = []
        existing = record.get('fields')
        for n, cells in index[key]:
            changes = {f: cells[i] for f, i in mapping.items()
                       if cells[i] and (existing is None or f in existing)
                       and cells[i] != str((existing or {}).get(f, record.get(CURRENT.get(f, f), '')))}
            choices.append((n, changes))
        auto = len(choices) == counts[key] == 1 and kind != '图名'
        groups.append((choices, auto))
    return groups, skipped


def _review(parent, records, groups, skipped):
    from PySide6.QtWidgets import QDialog, QVBoxLayout
    from .desktop import addrow, button, combo, label, line, table

    dialog = QDialog(parent)
    dialog.setWindowTitle('核对 Excel 匹配结果')
    dialog.resize(1000, 560)
    layout = QVBoxLayout(dialog)
    automatic = sum(bool(auto) for _, auto in groups)
    missing = sum(not choices for choices, _ in groups)
    manual = len(groups) - automatic - missing
    layout.addWidget(label(f'已预选 {automatic} 张 · 待手选 {manual} 张 · 未匹配 {missing} 张。'
                           '图名匹配、重复匹配需手选。确认后仅带回所选行的非空变化。'))
    if skipped:
        layout.addWidget(label(f'已跳过 {len(skipped)} 个公式、错误或不安全格式的单元格（建议改为文本）：'
                               + '、'.join(skipped[:12])))
    view = table(['图纸', '当前图号', '当前图名', '当前材料', 'Excel 行及待填值'])
    layout.addWidget(view)
    selectors = []
    for i, (record, (choices, auto)) in enumerate(zip(records, groups)):
        addrow(view, [record.get(k) for k in ('file', 'number', 'name', 'material')])
        box = combo(['跳过' if choices else '未匹配'])
        for n, changes in choices:
            summary = '，'.join(f'{f} → {v}' for f, v in changes.items()) or '无变化'
            box.addItem(f'第 {n} 行  {summary}', (n, changes))
        box.setCurrentIndex(int(auto))
        box.setEnabled(bool(choices))
        box.currentTextChanged.connect(box.setToolTip)
        box.setToolTip(box.currentText())
        view.setCellWidget(i, 4, box)
        selectors.append(box)
    view.setColumnWidth(0, 200)
    status = label('')
    result = {}

    def confirm():
        used = set()
        result.clear()
        for record, box in zip(records, selectors):
            if box.currentIndex():
                n, changes = box.currentData()
                if not changes:
                    continue
                if n in used or record['file'] in result:
                    status.setText(f'第 {n} 行或图纸重复选择，请核对后只保留一项。')
                    return
                used.add(n)
                result[record['file']] = changes
        dialog.accept()

    layout.addLayout(line(status, None, button('返回映射', dialog.reject),
                          button('取消', lambda: dialog.done(2)), button('确认填入', confirm, True)))
    code = dialog.exec()
    return result if code == 1 else None if code == 2 else False


def match_excel(parent, records: list[dict], fields: list[str]) -> dict[str, dict[str, str]] | None:
    """Return edits keyed by original file, or None on cancellation/read failure."""
    from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox, QSpinBox, QVBoxLayout
    from .desktop import addrow, button, combo, label, line, table

    if not records or not fields:
        return None
    path, _ = QFileDialog.getOpenFileName(parent, '选择 Excel 对照表', '', 'Excel (*.xlsx)')
    if not path:
        return None
    try:
        book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    except Exception as exc:
        QMessageBox.warning(parent, '无法打开对照表', str(exc))
        return None
    try:
        dialog = QDialog(parent)
        dialog.setWindowTitle('Excel 对照匹配')
        dialog.resize(720, 500)
        layout = QVBoxLayout(dialog)
        sheet = combo([s.title for s in book.worksheets])
        header = QSpinBox()
        kind, source = combo(list(KEYS)), combo([])
        layout.addLayout(line(label('工作表'), sheet, label('表头行'), header, None))
        layout.addLayout(line(label('按图纸的'), kind, label('匹配 Excel 列'), source))
        layout.addWidget(label('文件名忽略目录和 .exb。长编号、小数及特殊格式请在源表中使用文本。'))
        view = table(['目标字段', 'Excel 来源列'])
        layout.addWidget(view)
        status = label('')
        fields = list(dict.fromkeys(fields))
        boxes = {}
        for i, field in enumerate(fields):
            addrow(view, [field])
            boxes[field] = combo([])
            view.setCellWidget(i, 1, boxes[field])
        view.setColumnWidth(0, 230)
        rows, inferred = [], {}

        def select_key():
            source.setCurrentIndex(inferred.get(kind.currentText(), -1) + 1)

        def refresh():
            if not rows:
                return
            headers = rows[header.value() - 1].copy()
            headers.extend([''] * (max(map(len, rows)) - len(headers)))
            inferred.clear()
            inferred.update(_infer(headers, fields))
            options = ['不使用'] + [f'{get_column_letter(i+1)}  {h or "（无标题）"}'
                                   for i, h in enumerate(headers)]
            for box in [source, *boxes.values()]:
                box.clear()
                box.addItems(options)
            for field, box in boxes.items():
                box.setCurrentIndex(inferred.get(field, -1) + 1)
            kind.setCurrentText(next((k for k in KEYS if k in inferred), '图号'))
            select_key()

        def load():
            rows.clear()
            try:
                rows.extend(_grid(book[sheet.currentText()]))
            except Exception as exc:
                status.setText(str(exc))
                for box in [source, *boxes.values()]:
                    box.clear()
                return
            status.clear()
            header.setRange(1, len(rows) - 1)
            header.setValue(1 + max(range(min(50, len(rows)-1)),
                                    key=lambda i: len(_infer(rows[i], fields))))
            refresh()

        def preview():
            mapping = {f: box.currentIndex()-1 for f, box in boxes.items() if box.currentIndex() > 0}
            if not rows or source.currentIndex() < 1 or not mapping:
                status.setText('请选择匹配列和至少一个目标字段的来源列。')
                return
            groups, skipped = _candidates(rows, header.value(), kind.currentText(),
                                          source.currentIndex()-1, mapping, records)
            nonlocal result
            result = _review(dialog, records, groups, skipped)
            if result is not False:
                dialog.accept()

        result = None
        sheet.currentIndexChanged.connect(load)
        header.valueChanged.connect(refresh)
        kind.currentIndexChanged.connect(select_key)
        layout.addLayout(line(status, None, button('取消', dialog.reject), button('核对候选', preview, True)))
        load()
        return result if dialog.exec() else None
    finally:
        book.close()
