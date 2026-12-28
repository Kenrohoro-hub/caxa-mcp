from importlib.util import find_spec
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from caxa_mcp import desktop_tree, drawing_set


class DesktopTreeTests(TestCase):
    def setUp(self):
        self.rows = [dict(file=c+'.exb', number=c, flags=[], is_assembly=c != 'C', revision=c)
                     for c in 'ABC']
        parts = [dict(file=a+'.exb', owner=self.rows['ABC'.index(a)], code=b, quantity=q,
                      row=i, row_resolved=True, table_index=0, category='自制', flags=[])
                 for i, (a, b, q) in enumerate(['AB2', 'AC4', 'BC3', 'BA1', 'BX1'], 1)]
        drawing_set._check(self.rows, parts)
        self.index = drawing_set._project_index(self.rows, parts)
        self.scan = dict(drawings=self.rows, parts=parts, scan_complete=True)

    def test_multiple_paths_cycle_and_missing(self):
        nodes = desktop_tree._expand(self.scan, 'A', 3)
        self.assertEqual([n['expanded_quantity'] for n in nodes if n['code'] == 'C'], ['18', '12'])
        self.assertEqual([n['issue'] for n in nodes if 'issue' in n], ['cycle', 'unmatched'])
        self.assertEqual(desktop_tree._files(nodes, (1,)), {'B.exb', 'C.exb'})
        self.assertEqual(desktop_tree._files(nodes, (1, 2)), set())

    def test_changed_revision(self):
        with patch.object(drawing_set, '_scan', return_value=self.scan):
            with self.assertRaisesRegex(ValueError, '重新扫描'):
                desktop_tree._load(Path.cwd(), False, 'offline', [dict(r, revision='old') for r in self.rows])

    @skipUnless(find_spec('PySide6'), 'requires desktop runtime')
    def test_offscreen_actions(self):
        with patch.dict('os.environ', QT_QPA_PLATFORM='offscreen'):
            from caxa_mcp import desktop
            from PySide6.QtWidgets import QApplication, QDialog, QTreeWidget, QComboBox, QPushButton, QLineEdit
            app = QApplication.instance() or QApplication([])
        with patch.object(desktop.Window, 'detect'):
            window = desktop.Window()
        self.addCleanup(window.deleteLater)
        window.loaded(dict(self.scan, folder_path=str(Path.cwd()), project_index=self.index,
                           issues=dict(count=0, items=[]), bom_row_count=5))
        window.run = lambda title, fn, done: done(fn())
        window.mark(True)
        window.search.setText('A.exb')

        def exercise(dialog):
            tree = dialog.findChild(QTreeWidget)
            buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
            search = dialog.findChild(QLineEdit)
            tree.collapseAll()
            search.setText('c')
            buttons['反查引用'].click()
            self.assertTrue(tree.currentItem().parent().isExpanded())
            self.assertEqual(tree.currentItem().text(3), '6')
            hits = dialog.findChildren(QComboBox)[-1]
            self.assertEqual(hits.count(), 2)
            hits.activated.emit(1)
            self.assertEqual(tree.currentItem().text(3), '4')
            buttons['查看异常'].click()
            self.assertEqual(hits.count(), 2)
            tree.setCurrentItem(tree.topLevelItem(0).child(0))
            if action == 'print':
                next(b for b in buttons.values() if b.text().startswith('替换打印')).click()
            else:
                buttons['定位并预览'].click()

        with patch.object(drawing_set, '_scan', return_value=self.scan) as read, \
                patch.object(drawing_set, '_unchanged'), patch.object(QDialog, 'exec', exercise), \
                patch.object(window, 'preview_image') as preview:
            action = 'print'
            desktop_tree.open_tree(window)
            read.assert_called_once_with(window.root, window.recursive, window.source)
            self.assertEqual(window.checked(), ['B.exb', 'C.exb'])
            self.assertIn('打印', window.tabs.tabText(window.tabs.currentIndex()))
            action = 'preview'
            desktop_tree.open_tree(window)
            preview.assert_called_once_with()
            self.assertEqual(window.current().name, 'B.exb')
