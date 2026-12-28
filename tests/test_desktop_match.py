import os
import unittest
from io import BytesIO
from unittest.mock import patch

try:
    import openpyxl
except ImportError:
    openpyxl = None
else:
    from caxa_mcp import desktop_match as match


@unittest.skipUnless(openpyxl, '需要单机版运行时')
class MatchTests(unittest.TestCase):
    def setUp(self):
        self.records = [dict(file='图纸/轴.exb', number='001', name='轴', material='钢')]

    def test_headers(self):
        self.assertEqual(match._infer(['序号', '代号', '材质', '材料', '零件名称', '新图号'],
                                     ['新图号', '材料']), {'图号': 1, '图名': 4, '新图号': 5})

    def test_values(self):
        sheet = openpyxl.Workbook().active
        sheet.append(['=1+2', '#REF!', 1234567890123456, '001234567890123456', 0, 1.25, 7, 2, True])
        sheet['G1'].number_format = '000'
        sheet['H1'].number_format = '0%'
        self.assertEqual([match._value(c) for c in sheet[1]],
                         [None, None, None, '001234567890123456', '0', None, '007', None, None])

    def test_ambiguity_and_empty(self):
        rows = [[], ['001', '钢', ''], ['001', None, '002'], ['', '铜']]
        groups, skipped = match._candidates(rows, 1, '图号', 0, {'材料': 1, '新图号': 2},
                                            self.records + [dict(file='空', number='')])
        self.assertEqual(groups, [([(2, {}), (3, {'新图号': '002'})], False), ([], False)])
        self.assertEqual(skipped, ['B3'])

    def test_duplicate_files_and_name_require_selection(self):
        for kind, records in [('文件名', self.records + [dict(file='其他/轴.EXB')]), ('图名', self.records)]:
            groups, _ = match._candidates([[], ['轴', '铜']], 1, kind, 0, {'材料': 1}, records)
            self.assertEqual(groups, [([(2, {'材料': '铜'})], False)] * len(records))

    def test_available_fields_only(self):
        self.records[0]['fields'] = {'备注': '已审', '图名': '轴'}
        groups, _ = match._candidates([[], ['001', '已审', '新轴', '铜']], 1, '图号', 0,
                                      {'备注': 1, '图名': 2, '材料': 3}, self.records)
        self.assertEqual(groups, [([(2, {'图名': '新轴'})], True)])

    @patch.dict(os.environ, QT_QPA_PLATFORM='offscreen')
    def test_dialog(self):
        try:
            from PySide6.QtWidgets import QApplication, QComboBox, QFileDialog, QPushButton, QTableWidget
            from PySide6.QtCore import QTimer
        except ImportError:
            self.skipTest('需要 PySide6')
        app = QApplication.instance() or QApplication([])
        book = openpyxl.Workbook()
        book.active.append(['清单'])
        book.active.append(['原图号', '新图号', '材质', '图名'])
        book.active.append(['001', '002', '铜', '=1+2'])
        book.active.append(['001', '003', '铝', '轴'])
        data = BytesIO()
        book.save(data)
        errors = []

        def click(text):
            dialog = app.activeModalWidget()
            try:
                if text == '确认填入':
                    box = dialog.findChild(QTableWidget).cellWidget(0, 4)
                    self.assertIsInstance(box, QComboBox)
                    self.assertEqual(box.currentIndex(), 0)
                    box.setCurrentIndex(1)
                if text == '核对候选':
                    QTimer.singleShot(0, lambda: click(action))
                next(b for b in dialog.findChildren(QPushButton) if b.text() == text).click()
            except Exception as exc:
                errors.append(exc)
                dialog.reject()

        with patch.object(QFileDialog, 'getOpenFileName', return_value=(data, '')):
            for action in ['取消', '确认填入']:
                QTimer.singleShot(0, lambda: click('核对候选'))
                result = match.match_excel(None, self.records, ['材料', '新图号', '图名'])
                self.assertFalse(errors, errors)
                expected = {'图纸/轴.exb': {'材料': '铜', '新图号': '002'}}
                self.assertEqual(result, None if action == '取消' else expected)
        self.assertEqual(self.records[0]['material'], '钢')
