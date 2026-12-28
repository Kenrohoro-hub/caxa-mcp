"""Production breakdown of the selected saved assembly, with session-only overrides."""
from decimal import Decimal, localcontext

from . import assembly, desktop_tree, drawing_set, reports


_CATEGORIES = ('自制', '外购', '标准', '借用', '材料', '待核对')
_FIELDS = {'代号': 'code', '名称': 'name', '材料': 'material', '来源': 'origin', '备注': 'remark'}


def _initial(part):
    category = part['category']
    if any(part.get(k) in ('借用', '借用件', '借用图') for k in ('origin', 'remark')):
        return '借用' if category in ('未标明', '借用') else '待核对'
    if category == '标准件':
        return '标准'
    return category if category in _CATEGORIES else '待核对'


def _prepare(scan, number, machines):
    parts = []
    for part in scan['parts']:
        # Explicit borrowed parts can refer outside the project. Never bypass ambiguous matches.
        if part['match'] == 'unmatched' and _initial(part) == '借用':
            part = dict(part, match='external', flags=[f for f in part['flags'] if f != 'unmatched'])
        parts.append(part)
    lookup = {(p['file'], p['table_index'], p['row']): p for p in parts}
    nodes = desktop_tree._expand(dict(scan, parts=parts), number, machines)
    root = nodes[0]['target']
    items, checks = [], []
    for node in nodes[1:]:
        part = lookup[node['parent_file'], node['table_index'], node['row']]
        path = ' → '.join(node['path'])
        position = [path, node['table_index'] + 1, node['row'], node['code'], node['quantity']]
        problems = list(node['flags'])
        if node.get('issue'):
            problems.append(node['issue'])
        reasons = [desktop_tree._LABELS.get(k, k) for k in dict.fromkeys(problems)]
        if node['kind'] != 'leaf':
            if reasons:
                checks.append(['未计入' if node['kind'] == 'excluded' else '部装', '；'.join(reasons), *position])
            continue
        if 'expanded_weight' not in node and node.get('issue') != 'weight_differs':
            reasons.append('缺有效单重')
        if node.get('weight_unit') != 'kg' and 'expanded_weight' in node:
            reasons.append('重量单位未注明')
        if not node['material']:
            reasons.append('缺材料')
        if node['match'] == 'standard':
            reasons.append('仅标准代号，需确认')
        items.append(dict(node, origin=part.get('origin', ''), remark=part.get('remark', ''),
                          category=_initial(part), position=position, reasons=reasons))
    for d in scan['drawings']:
        reason = '无法读取' if 'unreadable' in d['flags'] else d.get('note')
        if d['file'] == root and d.get('table_flags'):
            reason = '总装明细不完整，未展开'
        if reason:
            checks.append(['工程', reason, d['file'], None, None, None, None])
    return items, checks


def _rules(text):
    rules = []
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        fields = [s.strip() for s in line.split('|')]
        if (len(fields) != 3 or fields[0] not in _FIELDS or not fields[1]
                or fields[2] not in _CATEGORIES):
            raise ValueError(f'第 {i} 行规则无效，请按「字段|关键词|分类」填写。')
        rules.append(fields)
    return rules


def _value(n):
    if n is None:
        return None
    d = Decimal(n)
    return float(d) if len(d.as_tuple().digits) <= 15 and -307 <= d.adjusted() <= 307 else format(d, 'f')


def _report(items, checks, rules, manual, number, machines):
    details, review = [], checks.copy()
    groups, materials, warnings = {}, {}, {}
    with localcontext() as ctx:
        ctx.prec = 768
        for i, item in enumerate(items):
            category, basis = item['category'], '原始标记'
            if i in manual:
                category, basis = manual[i], '手动'
            else:
                for field, word, result in rules:
                    if word.casefold() in item[_FIELDS[field]].casefold():
                        category, basis = result, f'{field}含「{word}」'
                        break
            reasons = item['reasons'].copy()
            if category == '待核对':
                reasons.append('分类待定')
            if reasons:
                review.append(['已计数量', '；'.join(reasons), *item['position']])
            weight = item.get('expanded_weight')
            wu = 'kg' if item.get('weight_unit') == 'kg' else '未注明'
            qty = item['expanded_quantity']
            spec = assembly._spec_text(item)
            details.append([category, item['code'], item['name'], spec, item['material'], _value(qty),
                            item['unit'], _value(weight), wu, basis, item['origin'], item['remark'],
                            item['unit_weight'], item['total_weight'], *item['position'][:3], item['quantity']])
            key = (category, item['code'], item['name'], tuple(item['specifications']), item['material'],
                   item['unit'], wu)
            warnings.setdefault(key, set()).update(reasons)
            for target, group in ((groups, key), (materials, (item['material'], item['unit'], wu))):
                totals = target.setdefault(group, [Decimal(0), None, 0])
                totals[0] += Decimal(qty)
                if weight is None:
                    totals[2] += 1
                else:
                    totals[1] = (totals[1] or Decimal(0)) + Decimal(weight)

    def summary(data):
        for key, (qty, weight, missing) in sorted(data.items()):
            row = list(key)
            if data is groups:
                row[3] = assembly._spec_text(dict(specifications=row[3]))
            result = [*row, _value(qty), _value(weight), missing]
            if data is groups:
                result.append('；'.join(sorted(warnings[key])))
            yield result

    totals = ['数量单位', '重量单位', '已知数量', '已知重量', '未计重量行次']
    return dict(tabs=[
        dict(name='末级明细', headers=['分类', '代号', '名称', '规格型号', '材料', '展开数量', '单位',
             '已知重量', '重量单位', '分类依据', '来源', '备注', '原单重', '原总重', '装配路径', '表序号',
             '原行', '原数量'], rows=details),
        dict(name='分类汇总', headers=['分类', '代号', '名称', '规格型号', '材料', *totals, '核对提示'],
             rows=list(summary(groups))),
        dict(name='材料汇总', headers=['材料', *totals], rows=list(summary(materials))),
        dict(name='待核对', headers=['处理', '原因', '装配路径', '表序号', '原行', '代号', '原数量'], rows=review),
        dict(name='统计范围', headers=['总装图号', '台数', '说明', '优先规则（从上到下）'],
             rows=[[number, machines, '仅已知末级。材料与分类为同一批明细，不能相加。空白重量未计，不换算单位。',
                    '\n'.join('|'.join(rule) for rule in rules)]])
    ])


def _workbook(report):
    tabs = {tab['name']: tab for tab in report['tabs']}
    summary = tabs['分类汇总']
    number, machines = tabs['统计范围']['rows'][0][:2]
    pending = len(tabs['待核对']['rows'])
    sheets = []
    for category in ('自制', '外购', '标准', '借用'):
        rows = [[number, machines, *row[1:], pending] for row in summary['rows'] if row[0] == category]
        sheets.append(dict(name=category+'件', headers=['总装图号', '台数', *summary['headers'][1:],
                                                       '全表待核对行数'], rows=rows))
    return dict(tabs=[*sheets, *report['tabs']])


def _export(path, report, root, recursive, scan):
    return reports._save_excel(reports._output(path), _workbook(report),
                               lambda: drawing_set._unchanged(root, recursive, scan, verify_content=True))


def open_production(window):
    if not window.root or not window.rows:
        return window.fail('请先扫描工程。')
    number, machines = window.number.text().strip(), window.machines.value()
    if not number:
        return window.fail('请先填写总装图号。')
    root, recursive, source, rows = window.root, window.recursive, window.source, window.rows

    def load():
        scan = desktop_tree._load(root, recursive, source, rows)
        return scan, *_prepare(scan, number, machines)

    window.run('统计生产资料', load, lambda result: _show(window, root, recursive, number, machines, *result))


def _show(window, root, recursive, number, machines, scan, items, checks):
    from PySide6.QtWidgets import QDialog, QFileDialog, QPlainTextEdit, QTabWidget, QVBoxLayout
    from .desktop import addrow, button, combo, label, line, table

    dialog = QDialog(window)
    dialog.setWindowTitle(f'生产资料分类统计 · {number} · {machines} 台')
    dialog.resize(1120, 700)
    layout = QVBoxLayout(dialog)
    layout.addWidget(label('规则每行一条，例如「代号|GB/T|标准」。字段可用代号、名称、材料、来源、备注。'
                           '包含关键词即匹配，首条优先。手动指定优先于规则，仅本次有效。'))
    editor = QPlainTextEdit()
    editor.setMaximumHeight(78)
    editor.setPlaceholderText('字段|关键词|分类')
    layout.addWidget(editor)
    tabs = QTabWidget()
    grids, manual = [], {}
    choice = combo([*_CATEGORIES, '恢复自动'])
    status = label('')

    def refresh():
        nonlocal report
        try:
            rules = _rules(editor.toPlainText())
        except ValueError as exc:
            window.fail(str(exc))
            return
        report = _report(items, checks, rules, manual, number, machines)
        for i, tab in enumerate(report['tabs']):
            if i == len(grids):
                grids.append(table(tab['headers']))
                tabs.addTab(grids[i], tab['name'])
            grid = grids[i]
            grid.setRowCount(0)
            for row in tab['rows']:
                addrow(grid, row)
            tabs.setTabText(i, f"{tab['name']} ({len(tab['rows'])})")
        save.setEnabled(True)
        counts = {k:0 for k in _CATEGORIES}
        for row in report['tabs'][0]['rows']:
            counts[row[0]]+=1
        status.setText('末级行次：'+'  ·  '.join(f'{k} {v}' for k,v in counts.items())+
                       '。分类不明不放入生产分表；缺失或冲突的重量不计。')

    def adjust():
        selected = grids[0].selectionModel().selectedRows()
        if tabs.currentIndex() != 0 or not selected:
            return window.fail('请在末级明细中选择要调整的行。')
        for index in selected:
            if choice.currentText() == '恢复自动':
                manual.pop(index.row(), None)
            else:
                manual[index.row()] = choice.currentText()
        refresh()

    def export():
        path, _ = QFileDialog.getSaveFileName(dialog, '另存为新工作簿', str(root.parent / '生产资料.xlsx'),
                                              'Excel (*.xlsx)')
        if not path:
            return
        snapshot = report

        def write():
            try:
                return _export(path, snapshot, root, recursive, scan), None
            except FileExistsError:
                return None, '文件已存在，请改用新文件名。'
            except Exception as exc:
                return None, str(exc) or '工作簿导出失败。'

        def finished(result):
            receipt, error = result
            dialog.setEnabled(True)
            if error:
                return window.fail(error)
            window.note.setText('已导出生产资料 ' + receipt['output_path'])
            dialog.accept()

        dialog.setEnabled(False)
        window.run('导出生产资料', write, finished)

    def dirty():
        save.setEnabled(False)
        status.setText('规则已修改，请应用规则后导出。')

    report = None
    save = button('导出 Excel', export, True)
    layout.addLayout(line(button('应用规则', refresh), choice, button('调整选中行', adjust), None, save))
    layout.addWidget(tabs)
    layout.addWidget(status)
    editor.textChanged.connect(dirty)
    refresh()
    dialog.exec()
    dialog.deleteLater()
