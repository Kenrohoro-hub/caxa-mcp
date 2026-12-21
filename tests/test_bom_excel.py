import copy
import json
from unittest.mock import patch

from caxa_mcp import bom_excel as excel, native, reports, title_excel
from tests.test_batch import BatchFixture


class BomWorkbookTests(BatchFixture):
    def setUp(self):
        super().setUp()
        self.book = self.base / '明细.xlsx'
        self.sheets['A']['bom'] = {'headers': ['序号', '代号', '名称', '数量', '材料', '单件', '总计', '备注'],
                                   'rows': [['$1', 'B', '端盖', '2', '钢', '1.25', '2.5', ''],
                                            ['$2', 'GB/T 1', '螺栓', '5', '', '', '', '外购']]}
        self.sheets['B'].update(bom=None)
        self.sheets['B']['title'].append({'name': '材料', 'value': '钢'})
        self.args = dict(folder_path=str(self.root), workbook_path=str(self.book), output_folder=str(self.out),
                         sync_titles=True)

        def capture(output, report, check):
            check()
            self.tabs = [{'name': t['name'], 'data': [t['headers'], *t['rows']]} for t in report['tabs']]
            output.write_bytes(b'original-book')
            return {'published': True}
        with patch.object(reports, '_save_excel', side_effect=capture):
            self.export = excel.caxa_export_bom_edit_excel(str(self.root), str(self.book))
        self.row = self.tabs[0]['data'][1]

    def crx(self, data, fields=None, *, bom=False):
        if not fields or not bom:
            return super().crx(data, fields)
        self.writes.append(data)
        sheet = copy.deepcopy(self.sheets[data.decode()[0]])
        for line in fields.splitlines()[1:]:
            n, _, serial, header, old, new = line.split('\t')
            table = sheet['bom']
            row = table['rows'][int(n)-1]
            col = table['headers'].index(header)
            self.assertEqual((row[0], row[col]), (serial, old))
            row[col] = new
        return sheet, data+b'-saved'

    def read(self, key=None):
        with patch.object(title_excel, '_read_tabs', return_value=self.tabs):
            return excel.caxa_import_bom_excel(**self.args, preview_id=key)

    def test_sorted_edits_recalculate_and_link_titles(self):
        self.assertEqual(self.export['row_count'], 2)
        self.assertEqual(self.row[11:14], ['B.exb', '端盖', '钢'])
        tab = self.tabs[0]['data']
        tab[1], tab[2] = tab[2], tab[1]
        self.assertEqual(self.read()['state'], 'no_changes')
        self.row[5:9] = ['端盖甲', '铝', '3', '0.1']
        preview = self.read()
        self.assertFalse(self.writes or self.out.exists())
        first, second = preview['drawings']
        self.assertEqual(first['changes'][-1]['new'], '0.3')
        self.assertEqual({c['name']: c['new'] for c in second['changes']}, {'图名': '端盖甲', '材料': '铝'})
        result = self.read(preview['preview_id'])
        self.assertEqual(result['state'], 'batch_verified', result)
        self.assertEqual(self.writes, [b'A', b'B'])
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ['A.exb', 'B.exb', 'changes.json'])
        self.assertEqual(json.loads((self.out/'changes.json').read_text('utf8'))['drawings'], result['drawings'])
        self.assertEqual((self.root / 'A.exb').read_bytes(), b'A')

    def test_changed_source_or_protected_data_block_even_with_no_edits(self):
        for j in [1, 2, 3, 4, 10, 11, 12, 13, 14]:
            original = self.row[j]
            self.row[j] = 'fake'
            with self.subTest(j=j), self.assertRaises(ValueError):
                self.read()
            self.row[j] = original
        self.tabs[1]['data'][1][5] = 'fake'
        with self.assertRaisesRegex(ValueError, 'baseline'):
            self.read()
        self.tabs[1]['data'][1][5] = '端盖'
        (self.root/'B.exb').write_bytes(b'B-modified')
        with self.assertRaisesRegex(ValueError, 'baseline'):
            self.read()
        self.assertFalse(self.writes or self.out.exists())

    def test_changed_book_and_sync_mode_cancel_preview(self):
        self.row[5] = '新名称'
        key = self.read()['preview_id']
        self.args['sync_titles'] = False
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.read(key)
        self.args['sync_titles'] = True
        self.book.write_bytes(b'new-book')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.read(key)
        self.assertFalse(self.writes)

    def test_unrequested_changes_on_second_file_prevent_all_publication(self):
        self.row[6] = '铁'
        key = self.read()['preview_id']
        def wrong(data, fields=None, **kw):
            after, saved = self.crx(data, fields, **kw)
            if fields and data == b'B':
                after['callouts'] = [['unexpected']]
            return after, saved
        with patch.object(native, 'sheet_copy', side_effect=wrong):
            self.assertEqual(self.read(key)['state'], 'batch_failed')
        self.assertFalse(self.out.exists())
        self.assertEqual(self.writes, [b'A', b'B'])

    def test_ambiguity_and_incomplete_weight_are_not_silently_overwritten(self):
        self.row[8] = '0.00000001'
        self.row[7] = '0.1'
        with self.assertRaisesRegex(ValueError, 'rounding'):
            self.read()
        self.row[8], self.row[7] = '1.25', '2'
        self.row[5] = '盖'
        self.sheets['B']['title'].append({'name': '图号', 'value': 'B'})
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.read()
        self.assertFalse(self.writes)

    def test_linked_drawings_do_not_silently_collapse_whitespace_differences(self):
        docs, _, records, stamp, *_ = excel._scan(self.root, False, None)
        old, allowed, part = records['A.exb', '1']
        other = old.copy()
        other[0] = 'C.exb'
        records['C.exb', '1'] = other, allowed, part
        tabs = {t['name']: t['data'] for t in self.tabs}
        tabs[excel._BASE].append(other + [stamp])
        tabs[excel._EDIT].append(other + [''])
        self.row[5] += ' '
        with self.assertRaisesRegex(ValueError, 'conflicting references'):
            excel._diff(records, stamp, tabs, docs, True)

    def test_real_workbook_reopens_with_literal_serial_and_total_formula(self):
        try:
            reports._node()
        except RuntimeError as exc:
            self.skipTest(str(exc))
        actual = self.base / '真实工作簿.xlsx'
        excel.caxa_export_bom_edit_excel(str(self.root), str(actual))
        args = {**self.args, 'workbook_path': str(actual)}
        result = excel.caxa_import_bom_excel(**args)
        self.assertEqual(result['state'], 'no_changes')
        self.assertFalse(self.writes or self.out.exists())
