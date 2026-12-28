import os
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from caxa_mcp import desktop_bom as bom

try:
    from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QLineEdit, QMainWindow,
                                   QMessageBox, QPushButton, QTableWidget)
except ImportError:
    QApplication = None


def sample():
    return dict(headers=['序号', '编号', '名称', '材料', '数量', '单重', '总重', '备注'],
                rows=[['$2', 'A', '轴', '钢', '2', '3', '6', '旧'],
                      ['$1', 'B', '盖', '铁', '1', '', '', '']])


class GuardTest(unittest.TestCase):
    def test_busy_blocks_both_operations(self):
        with patch('caxa_mcp.caxa_controller.win32event.WaitForSingleObject', return_value=258), \
                patch.object(bom.design, 'caxa_edit_bom_rows') as rows, patch.object(bom.design, '_source') as source:
            with self.assertRaises(TimeoutError):
                bom._edit_cells('a.exb', 'b.exb', '图纸', 'v', [])
            with self.assertRaises(TimeoutError):
                bom._edit_rows(action='sort')
            rows.assert_not_called()
            source.assert_not_called()

    def test_output_rejected_before_native_read(self):
        with patch.object(bom.design, '_source', return_value=(Path('a.exb'), b'a', 'v')), \
                patch.object(bom.sheets, '_inspect_for_edit') as read, patch.object(bom.design, '_request') as request:
            for fn, kw in [(bom._edit_cells, dict(edits=[{}])), (bom._edit_rows, dict(action='sort'))]:
                for name in ('wrong.txt', 'CON.exb', 'stream:bad.exb', 'existing.exb'):
                    with self.subTest(fn=fn.__name__, name=name), \
                            patch.object(Path, 'exists', return_value=name == 'existing.exb'), \
                            self.assertRaises((ValueError, FileExistsError)):
                        fn(file_path='a.exb', output_path=name, space_name='图纸', file_revision='v', **kw)
            read.assert_not_called()
            request.assert_not_called()


class EditTest(unittest.TestCase):
    def setUp(self):
        self.raw = dict(state='sheet_read', space_name='图纸', paper_count=1, callouts_truncated=False,
                        bom=sample(), title=None, frame=None, paper_scale=1, callouts=[], scanned_entities=2)
        self.args = dict(file_path='a.exb', output_path='b.exb', space_name='图纸', file_revision='v',
                         edits=[dict(row=1, serial='$2', column='数量', old='2', new='3'),
                                dict(row=1, serial='$2', column='单重', old='3', new='4'),
                                dict(row=1, serial='$2', column='备注', old='旧', clear=True)])
        for obj, attr, value in [(bom.design, '_source', (Path('a.exb'), b'a', 'v')),
                                 (bom.batch, '_read_unchanged', b'a'),
                                 (bom.exb, '_output_path', Path.cwd() / 'b.exb'),
                                 (bom.sheets, '_inspect_for_edit', self.raw)]:
            p = patch.object(obj, attr, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def test_spaced_weights_and_unresolved_dependent_total(self):
        self.raw['bom']['headers'][5:7]=['单 重','总 重']
        edits=self.args['edits'][:1]
        changes,_=bom.sheets._bom_request(self.raw,'图纸',edits,recalculate_weights=True)
        self.assertEqual((changes[-1]['column'],changes[-1]['new']),('总 重','9'))
        self.raw['bom']['headers'][5]='未知'
        with self.assertRaises(ValueError):
            bom.sheets._bom_request(self.raw,'图纸',edits,recalculate_weights=True)

    def test_weight_clear_and_confirmation(self):
        mid = deepcopy(self.raw)
        mid['bom']['rows'][0][4:7] = ['3', '4', '12']
        final = deepcopy(mid)
        final['bom']['rows'][0][-1] = ''
        with patch.object(bom.sheets.native, 'sheet_copy', side_effect=[(mid, b'b'), (final, b'c')]) as write, \
                patch.object(bom.exb, '_publish') as publish:
            preview = bom._edit_cells(**self.args)
            self.assertEqual(len(preview['drawings'][0]['changes']), 4)
            with self.assertRaises(ValueError):
                bom._edit_cells(**self.args, preview_id='bad')
            write.assert_not_called()
            publish.assert_not_called()
            result = bom._edit_cells(**self.args, preview_id=preview['preview_id'])
            self.assertTrue(result['published'])
            self.assertEqual(publish.call_args.args[0], b'c')
            publish.call_args.args[2]()

    def test_protected_columns(self):
        for column, old in [('序号', '$2'), ('编号', 'A'), ('总重', '6')]:
            self.args['edits'] = [dict(row=1, serial='$2', column=column, old=old, new='9')]
            with self.assertRaises(ValueError):
                bom._edit_cells(**self.args)
        table = sample()
        table['rows'][1][0] = '2'
        with self.assertRaises(ValueError):
            bom._columns(table)


@unittest.skipUnless(QApplication, 'desktop runtime required')
class DialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        cls.app = QApplication.instance() or QApplication([])

    def show(self, interact):
        w = QMainWindow()
        w.current = Mock(return_value=Path('highlight.exb'))
        w.ready = Mock(return_value=True)
        w.plan = Mock()
        w.run = lambda title, read, done: done(read())
        data = dict(state='sheet_read', space_name='图纸', paper_count=1, callouts_truncated=False,
                    tables=[sample()], file_revision='v')

        def execute(dialog):
            if not dialog.findChild(QTableWidget):
                fields = [f for f in dialog.findChildren(QLineEdit) if f.parent() is dialog]
                for field, value in zip(fields, ['$3', 'C', '座', '钢', '1', '2', '']):
                    field.setText(value)
                return QDialog.Accepted
            interact(dialog, dialog.findChild(QTableWidget))
            return dialog.result()

        with patch.object(bom.sheets, '_snapshot', return_value=data) as read, \
                patch.object(QDialog, 'exec', execute), \
                patch.object(QFileDialog, 'getSaveFileName', return_value=('new.exb', '')):
            bom.open_bom(w)
            read.assert_called_once_with('highlight.exb', None, 'native_file')
        return w.plan

    def click(self, dialog, title):
        next(b for b in dialog.findChildren(QPushButton) if b.text() == title).click()

    def test_paste_and_clear(self):
        def interact(d, grid):
            for col in (0, 1, 6, 7):
                grid.setCurrentCell(0, col)
                with self.assertRaises(ValueError):
                    bom._paste(grid, '新\t值')
            self.assertEqual(grid.item(0, 7).text(), '旧')
            grid.setCurrentCell(0, 2)
            bom._paste(grid, '新轴\t铜\r\n新盖\t铝\r\n')
            grid.setCurrentCell(0, 7)
            self.click(d, '清空选区')
            self.click(d, '预览编辑')
        _, fn, args = self.show(interact).call_args.args
        self.assertIs(fn, bom._edit_cells)
        self.assertTrue(args['edits'][2]['clear'])
        self.assertEqual(args['edits'][-1]['serial'], '$1')

    def test_insert(self):
        def insert(d, grid):
            grid.setCurrentCell(1, 0)
            self.click(d, '插入行…')
        args = self.show(insert).call_args.args[2]
        self.assertEqual(args['insert_at'], 2)
        self.assertEqual(args['values']['序号'], '$3')
        self.assertEqual(args['values']['编号'], 'C')

    def test_sort_and_delete(self):
        plan = self.show(lambda d, g: self.click(d, '预览升序'))
        self.assertIs(plan.call_args.args[1], bom._edit_rows)
        self.assertEqual(plan.call_args.args[2]['sort_by'], 'serial')

        def delete(d, grid):
            grid.setCurrentCell(0, 1)
            self.click(d, '删除选中行…')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.No):
            self.show(delete).assert_not_called()
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            args = self.show(delete).call_args.args[2]
            self.assertEqual(args['delete_serial'], '$2')
            self.assertTrue(args['plain_2d'])
