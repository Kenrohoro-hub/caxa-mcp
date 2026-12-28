import os
import unittest
from unittest.mock import patch

from caxa_mcp import renumber

try:
    from PySide6.QtWidgets import QApplication, QWidget, QTableWidgetSelectionRange
except ImportError:
    QApplication=None
else:
    from caxa_mcp.desktop_titles import TitleEditor


class MixedChanges(unittest.TestCase):
    def test_origin_conflict_blocks_linked_material(self):
        scan=dict(drawings=[dict(file='B',number='B2')],parts=[
            dict(file='A',match='origin_conflict',row=2,code='B2')])
        with self.assertRaisesRegex(ValueError,'不能联动'):
            renumber._linked_fields(scan,'A',{}, {'B':{'材料':'45'}})


@unittest.skipUnless(QApplication,'requires desktop runtime')
class TitleEditing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        self.parent=QWidget()
        self.parent.rows=[dict(file=f'{i}.exb',number=f'A0{i}',fields={'新图号':f'A0{i}','图名':'轴'},
                          keys={'图名':'图纸名称','新图号':'图号'}) for i in (1,2)]
        self.editor=TitleEditor(self.parent,self.parent.rows)
        self.addCleanup(self.parent.deleteLater)

    def test_paste_rejects_multiline_and_protected_without_partial_changes(self):
        e=self.editor
        e.grid.setCurrentCell(0,3)
        with patch.object(e,'warn') as warn,patch.object(QApplication,'clipboard') as clip:
            clip.return_value.text.return_value='"第一行\n第二行"\r\n'
            e.paste()
            e.grid.setCurrentCell(0,1)
            clip.return_value.text.return_value='A10\tA11'
            e.paste()
            self.assertEqual(warn.call_count,2)
        self.assertEqual(e.base,e.values)
        self.assertFalse(e.history)

    def test_fill_sequence_undo_replace_and_patch(self):
        e=self.editor
        e.grid.setRangeSelected(QTableWidgetSelectionRange(0,2,1,2),True)
        e.grid.item(0,2).setText('B009')
        e.sequence()
        self.assertEqual(e.values[1,2],'B010')
        e.grid.clearSelection()
        e.grid.setRangeSelected(QTableWidgetSelectionRange(0,3,1,3),True)
        e.grid.item(0,3).setText('轴1')
        e.fill()
        e.regex.setChecked(True);e.find.setText('轴[0-9]');e.replace.setText('主动轴')
        e.substitute()
        e.clear_cells();e.replay(False)
        e.prepare()
        self.assertEqual(e.args['numbers'],{'A01':'B009','A02':'B010'})
        self.assertEqual(e.args['updates']['2.exb'],{'图纸名称':'主动轴'})
