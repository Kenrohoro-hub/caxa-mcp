from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from caxa_mcp import desktop_production as production, drawing_set


class ProductionTests(TestCase):
    def setUp(self):
        drawings = [dict(file=c+'.exb', number=c, revision=c, flags=[], is_assembly=c != 'C')
                    for c in 'ABC']
        parts = []
        headers = ['代号', '名称', '规格', '材料', '数量', '单位', '备注', '单重(kg)', '总重(kg)']
        for owner, rows in zip(drawings, [
            [['B', '部装', '', '', '2', '套', '', '', ''],
             ['C', '轴', '', '钢', '1', '件', '自制', '2', '2'],
             ['004', '=采购', '', '钢', '2', '件', '外购', '2', '3'],
             ['D', '借件', '', '铜', '1', '件', '借用', '', ''],
             ['E', '无数量', '', '钢', '', '件', '外购', '1', '1']],
            [['C', '轴', '', '钢', '3', '件', '自制', '2', '6'],
             ['GB1', '螺栓', 'M8', '钢', '1', '件', '标准件', '', ''],
             ['GB1', '螺栓', 'M6', '钢', '1', '件', '', '', ''],
             ['A', '循环', '', '', '1', '件', '', '', '']]
        ]):
            drawing_set._read_parts(dict(tables=[dict(headers=headers, rows=rows)]), owner, parts)
        drawing_set._check(drawings, parts)
        self.scan = dict(drawings=drawings, parts=parts, scan_complete=True)
        self.items, self.checks = production._prepare(self.scan, 'A', 3)

    def report(self, rules='', manual=None):
        return production._report(self.items, self.checks, production._rules(rules), manual or {}, 'A', 3)

    def test_expansion_and_exclusions(self):
        details, groups, materials, review, _ = [t['rows'] for t in self.report()['tabs']]
        self.assertEqual(next(r for r in groups if r[1]=='C')[-4:-1], [21, 42, 0])
        self.assertEqual(next(r for r in groups if r[1]=='004')[-4:-1], [6, None, 1])
        self.assertEqual(next(r for r in groups if r[1]=='D')[0], '借用')
        self.assertEqual(next(r for r in materials if r[0]=='钢')[-3:], [39, 42, 3])
        self.assertEqual({r[5] for r in review if r[0]=='未计入'}, {'A', 'E'})
        self.assertIn('总重不符', str(review))
        self.assertEqual([r[0] for r in details if r[1]=='GB1'], ['标准', '待核对'])

    def test_deeper_assembly_and_empty_categories(self):
        drawings = [dict(file=c+'.exb', number=c, flags=[], is_assembly=c!='D') for c in 'ABCD']
        parts = [dict(file=d['file'], owner=d, code=code, quantity=q, row=1, row_resolved=True,
                      table_index=0, category='自制', unit='件', flags=[], material='钢',
                      unit_weight='0.25', weight_unit='kg')
                 for d, code, q in zip(drawings, 'BCD', '234')]
        drawing_set._check(drawings, parts)
        scan = dict(drawings=drawings, parts=parts)
        items, checks = production._prepare(scan, 'A', 5)
        report = production._report(items, checks, [], {}, 'A', 5)
        sheets = production._workbook(report)['tabs']
        self.assertEqual([len(t['rows']) for t in sheets[:4]], [1, 0, 0, 0])
        self.assertEqual(sheets[0]['rows'][0][8:10], [5*2*3*4, 30])
        self.assertEqual(sheets[6]['rows'][0][-3:], [120, 30, 0])
        parts[1]['quantity'] = ''
        items, checks = production._prepare(scan, 'A', 5)
        self.assertEqual(items, [])
        self.assertIn('数量未解析', str(checks))

    def test_rule_priority_and_manual_override(self):
        with self.assertRaises(ValueError):
            production._rules('名称||材料')
        rules = '代号|gb|标准\n材料|钢|材料'
        rows = self.report(rules, {0:'外购'})['tabs'][0]['rows']
        self.assertEqual(rows[0][0], '外购')
        self.assertEqual(rows[-3][0], '材料')
        groups = self.report(rules)['tabs'][1]['rows']
        self.assertEqual(len([r for r in groups if r[0]=='标准']), 2)

    @skipUnless(find_spec('openpyxl'), 'requires local Excel runtime')
    def test_four_production_sheets_and_shared_part(self):
        from openpyxl import load_workbook
        with TemporaryDirectory() as folder, patch.dict('os.environ', CAXA_DESKTOP_XLSX='local'):
            dest = Path(folder)/'生产.xlsx'
            with patch.object(drawing_set, '_unchanged'):
                production._export(dest, self.report(), dest.parent, False, self.scan)
            book = load_workbook(dest)
            self.assertEqual(book.sheetnames[:4], ['自制件', '外购件', '标准件', '借用件'])
            for name, code, quantity, weight in [('自制件','C',3*(2*3+1),42), ('外购件','004',6,None),
                                                 ('标准件','GB1',6,None), ('借用件','D',3,None)]:
                header, row = book[name].values
                data = dict(zip(header, row))
                self.assertEqual(row[:3], ('A', 3, code))
                self.assertEqual(data['已知数量'], quantity)
                self.assertEqual(data['已知重量'], weight)
                self.assertEqual(data['全表待核对行数'], book['待核对'].max_row-1)
            self.assertIn('总重不符', book['外购件']['L2'].value)
            self.assertEqual(book['标准件']['E2'].value, '规格：M8')
            book.close()

    @skipUnless(find_spec('openpyxl'), 'requires local Excel runtime')
    def test_publish_guard(self):
        with TemporaryDirectory() as folder, patch.dict('os.environ', CAXA_DESKTOP_XLSX='local'):
            dest = Path(folder)/'生产.xlsx'
            with patch.object(drawing_set, '_unchanged', side_effect=ValueError('changed')) as guard:
                with self.assertRaisesRegex(ValueError, 'changed'):
                    production._export(dest, self.report(), dest.parent, False, self.scan)
                guard.assert_called_once_with(dest.parent, False, self.scan, verify_content=True)
            self.assertFalse(dest.exists())

    @skipUnless(find_spec('PySide6') and find_spec('openpyxl'), 'requires desktop runtime')
    def test_offscreen_export(self):
        from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QLineEdit,
                                       QMainWindow, QPlainTextEdit, QPushButton, QSpinBox, QTabWidget)
        from openpyxl import load_workbook
        with patch.dict('os.environ', QT_QPA_PLATFORM='offscreen'):
            app = QApplication.instance() or QApplication([])
        window = QMainWindow()
        self.addCleanup(window.deleteLater)
        window.number, window.machines, window.note = QLineEdit('A'), QSpinBox(), QLineEdit()
        window.machines.setValue(3)
        window.recursive, window.source, window.rows = False, 'offline', self.scan['drawings']
        window.run = lambda title, fn, done: done(fn())
        window.fail = self.fail

        def exercise(dialog):
            buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
            dialog.findChild(QPlainTextEdit).setPlainText('代号|GB|标准')
            self.assertFalse(buttons['导出 Excel'].isEnabled())
            buttons['应用规则'].click()
            dialog.findChild(QTabWidget).widget(0).selectRow(0)
            dialog.findChild(QComboBox).setCurrentText('材料')
            buttons['调整选中行'].click()
            buttons['导出 Excel'].click()

        with TemporaryDirectory() as folder, patch.dict('os.environ', CAXA_DESKTOP_XLSX='local'):
            window.root = Path(folder)
            dest = window.root/'统计.xlsx'
            with patch.object(drawing_set, '_scan', return_value=self.scan), \
                    patch.object(drawing_set, '_unchanged'), patch.object(QDialog, 'exec', exercise), \
                    patch.object(QFileDialog, 'getSaveFileName', return_value=(str(dest), '')):
                production.open_production(window)
            book = load_workbook(dest)
            self.assertEqual(book['标准件'].max_row, 3)
            self.assertEqual(book['自制件']['I2'].value, 3)
            self.assertEqual(book['末级明细']['A2'].value, '材料')
            self.assertEqual(book['末级明细']['C6'].data_type, 's')
            self.assertEqual(book['末级明细']['B6'].value, '004')
            self.assertEqual(book['统计范围']['B2'].value, 3)
            book.close()
