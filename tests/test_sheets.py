import json
from importlib.util import find_spec
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp import native, sheets
from caxa_mcp.caxa_controller import CAXAController


class SheetTests(TestCase):
    def test_gb_serial_and_drawing_code_are_distinct_and_raw_labels_survive(self):
        headers = ['序号', '编 号', '名　　称', '数量', '备注', '显示']
        rows = [['1', 'FG-001', '轴', '1', '', '1']]
        stats = sheets._statistics(headers, rows)
        self.assertEqual(stats['column_roles'], dict(serial='序号', code='编 号', name='名　　称',
                                                     quantity='数量', remark='备注'))
        self.assertEqual(sheets._columns(['编 号', '名 称', '序 号'])[0], dict(serial=2, code=0, name=1))
        self.assertEqual(sheets._columns(['编号', '名称'], [['AX-1', '轴']])[0], dict(code=0, name=1))
        self.assertEqual(sheets._columns(['编号', '名称'], [['$1', '轴']])[0], dict(serial=0, name=1))
        self.assertIn('code', sheets._columns(['序号', '编号', '代号'])[1])
        self.assertNotIn('serial', sheets._columns(['编号', '代号'], [['FG-1', 'FG-2']])[0])
        self.assertIn('name', sheets._columns(['序号', '名称', '名 称'])[1])

    def test_old_crx_refuses_explicit_clear_before_submit(self):
        status = dict(state='ready', plugin_version='1.1', capabilities=['inspect_copy', 'fill_copy', 'edit_bom_copy'])
        with patch.object(native, 'caxa_native_status', return_value=status), patch.object(native, '_submit') as submit:
            for args in (dict(require_clear=True), dict(fields='model\nCT\t阶段标记Ⅰ\tF'),
                         dict(fields='model\nC\t1\t序号\t1\t备注\t旧值', bom=True)):
                receipt, saved = native.sheet_copy(b'data', **args)
                self.assertEqual((receipt['reason'], receipt['required'], saved),
                                 ('plugin_update_required', 'explicit_clear', None))
            submit.assert_not_called()

    def test_grid_preserves_blanks_and_rejects_collisions_and_rotations(self):
        def text(x, value, angle=0):
            return SimpleNamespace(insertion=(x, 0), rotation=angle, contents=value)
        self.assertEqual(sheets._cells([-9, -6, -3, 0], [text(-8, '4'), text(-2, '铜')]), ['4', '', '铜'])
        for items in ([text(1, 'a'), text(2, 'b')], [text(3, 'a')], [text(1, 'a', 1)], [text(-1, 'a')]):
            self.assertIsNone(sheets._cells([0, 3, 4], items))

    def test_partial_ambiguous_and_non_numeric_quantities_do_not_become_totals(self):
        stats = sheets._statistics(['序号', '数量', '材料'],
                                   [['$03', '2.5', '钢'], ['03', '一套', '钢'], None, ['3', '4', '钢']])
        self.assertEqual(stats['duplicate_serials'], ['03'])
        self.assertEqual(stats['duplicate_serial_rows'], [1, 2])
        self.assertEqual(stats['unresolved_quantity_rows'], [2, 3])
        self.assertIsNone(stats['quantity_total'])
        self.assertEqual(stats['known_quantity_by_material'], {'钢': '4'})
        self.assertIsNone(sheets._statistics(['数量', '用量'], [['2', '3']])['quantity_total'])
        self.assertIsNone(sheets._statistics([], [])['quantity_total'])

    def test_native_requires_capability_and_rejects_wrong_path_or_page(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'title.exb'
            path.touch()
            status = {'state': 'ready', 'pid': 111, 'capabilities': ['open_exb']}
            with patch.object(native, 'caxa_native_status', return_value=status), patch.object(native, '_submit') as submit:
                self.assertEqual(native.read_sheet(str(path))['reason'], 'plugin_update_required')
                submit.assert_not_called()
                status['capabilities'].append('read_sheet')
                for name, space in [('other.exb', 'Paper1'), ('title.exb', 'model')]:
                    submit.return_value = {'state': 'sheet_read', 'space_name': space, 'document_path': str(path.parent / name),
                                           'title': ['other'], 'bom': {'rows': []}}
                    receipt = sheets.caxa_inspect_drawing_info(str(path), 'Paper1', 'native')
                    self.assertEqual(receipt['state'], 'not_verified')
                    self.assertNotIn('title', receipt)
                    self.assertNotIn('bom', receipt)

    def test_changed_revision_refuses_mixed_pages(self):
        with patch.object(sheets, '_snapshot', return_value={'state': 'sheet_read', 'revision': 'new'}):
            for rev in (None, 'old'):
                with self.assertRaisesRegex(ValueError, 'revision'):
                    sheets.caxa_read_bom('a.exb', offset=1, revision=rev)


class SheetStdioTests(IsolatedAsyncioTestCase):
    async def test_vendor_drawing_info_and_bom_through_main_server(self):
        root = Path(CAXAController().caxa_path).parent.parent / 'Samples'
        samples = [('RS250_R2/RS250.exb', 33, '137'), ('S00-000/HM-00.exb', 8, '8'),
                   ('samples07.exb', 31, '39'), ('Mng/Pic8.exb', 0, None)]
        if not find_spec('ezexb') or not all((root / n).is_file() for n, _, _ in samples):
            self.skipTest('Requires CAXA vendor examples and the EXB extra')
        entry = Path(__file__).resolve().parents[1] / 'server.py'
        async with stdio_client(StdioServerParameters(command=sys.executable, args=['-B', str(entry)])) as streams:
            async with ClientSession(*streams) as session:
                await session.initialize()

                async def call(tool, **args):
                    result = await session.call_tool(tool, args)
                    self.assertFalse(result.isError, result.content[0].text[:250])
                    return result.structuredContent or json.loads(result.content[0].text)

                for name, count, quantity in samples:
                    path = str(root / name)
                    before = Path(path).read_bytes()
                    sheet = await call('caxa_inspect_drawing_info', file_path=path)
                    self.assertFalse(sheet['reader_complete'])
                    self.assertEqual(sheet['source'], 'offline')
                    self.assertTrue(sheet['title'][0]['block'].startswith('*TITLE'))
                    self.assertTrue(sheet['frame'][0]['block'].startswith('*FRAME'))
                    result = await call('caxa_read_bom', file_path=path, revision=sheet['revision'], limit=2)
                    if count:
                        self.assertEqual(result['statistics']['row_count'], count)
                        self.assertEqual(result['statistics']['quantity_total'], quantity)
                        self.assertEqual(result['rows']['next_offset'], 2)
                    else:
                        self.assertEqual(result['state'], 'bom_not_found')
                    if count == 33:
                        self.assertEqual(sheet['callouts']['items'][0], ['1'])
                        self.assertEqual(len(sheet['frame'][0]['fields']), 8)
                        self.assertEqual(sheet['title'][0]['fields'][2]['value'], 'RS250')
                        tail = await call('caxa_read_bom', file_path=path, offset=31, revision=sheet['revision'])
                        self.assertEqual(tail['rows']['items'][0][1:5], ['', '圆锥滚子轴承', '4', ''])
                        self.assertIsNone(tail['rows']['next_offset'])
                    self.assertEqual(before, Path(path).read_bytes())


class SheetFillTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.source, self.output = root / '原图.exb', root / '填写 副本.exb'
        self.source.write_bytes(b'original')
        self.args = dict(file_path=str(self.source), output_path=str(self.output), space_name='Paper1',
                         title_fields={'图号': 'NEW'}, frame_fields={'登记': '甲'})
        self.sheet = dict(state='sheet_read', paper_count=1, space_name='Paper1', paper_scale=1,
                          title=[{'index': 0, 'name': '图号', 'value': 'OLD'}],
                          frame=[{'index': 0, 'name': '图号', 'value': 'OLD'},
                                 {'index': 1, 'name': '登记', 'value': ''}],
                          callouts=[['1']], callouts_truncated=False, scanned_entities=10,
                          bom={'headers': ['数量'], 'rows': [['3']]})
        self.saved = {**self.sheet, 'title': [{'index': 0, 'name': '图号', 'value': 'NEW'}],
                      'frame': [self.sheet['frame'][0], {'index': 1, 'name': '登记', 'value': '甲'}]}
        mock = patch.object(native, 'sheet_copy', return_value=(self.sheet, None))
        self.copy = mock.start()
        self.addCleanup(mock.stop)

    def preview(self):
        plan = sheets.caxa_update_titleblock(**self.args)
        self.assertEqual(plan['state'], 'preview')
        self.assertFalse(self.output.exists())
        self.assertEqual([c['old'] for c in plan['changes']], ['OLD', ''])
        return plan['preview_id']

    def test_clear_and_fill_reopen_exact_values_and_keep_both_field_structures(self):
        args = {**self.args, 'title_fields': {}, 'clear_title_fields': ['图号'], 'clear_frame_fields': ['图号']}
        preview = sheets.caxa_update_titleblock(**args)
        self.assertEqual([c['old'] for c in preview['changes'] if c.get('clear')], ['OLD', 'OLD'])
        self.assertFalse(self.output.exists())
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            sheets.caxa_update_titleblock(**{**args, 'clear_frame_fields': []}, preview_id=preview['preview_id'])
        saved = {**self.saved, 'title': [{**self.sheet['title'][0], 'value': ''}], 'frame': [
            {**self.sheet['frame'][0], 'value': ''}, self.saved['frame'][1]]}
        self.copy.side_effect = [(self.sheet, None), (saved, b'cleared')]
        result = sheets.caxa_update_titleblock(**args, preview_id=preview['preview_id'])
        self.assertTrue(result['published'])
        self.copy.assert_called_with(b'original', 'Paper1\nCT\t图号\tOLD\nCF\t图号\tOLD\nF\t登记\t甲')
        self.assertEqual(self.source.read_bytes(), b'original')

    def test_clear_omitted_empty_conflicting_and_protected_fields(self):
        for names in (['审核'], ['图号', '图号'], ['图号\n'], ['不存在']):
            with self.assertRaises(ValueError):
                sheets._field_request(self.sheet, 'Paper1', None, None, names)
        with self.assertRaisesRegex(ValueError, 'fill and clear'):
            sheets.caxa_update_titleblock(**self.args, clear_title_fields=['图号'])
        self.assertEqual(sheets._field_request(self.sheet, 'Paper1', None, None, None, ['登记']), ([], 'Paper1'))
        self.sheet['title'][0]['value'] = 'x\nT\t图号\ty'
        with self.assertRaisesRegex(ValueError, 'multiline'):
            sheets._field_request(self.sheet, 'Paper1', None, None, ['图号'])

    def test_preview_changes_only_requested_fields_and_never_overwrites(self):
        key = self.preview()
        self.copy.side_effect = [(self.sheet, None), (self.saved, b'saved')]
        result = sheets.caxa_update_titleblock(**self.args, preview_id=key)
        self.assertTrue(result['published'])
        self.assertEqual(self.output.read_bytes(), b'saved')
        self.assertEqual(self.source.read_bytes(), b'original')
        self.assertEqual(self.copy.call_args.args[1], 'Paper1\nT\t图号\tNEW\nF\t登记\t甲')
        with self.assertRaises(FileExistsError):
            sheets.caxa_update_titleblock(**self.args, preview_id=key)

    def test_old_preview_rejects_changed_file_or_input(self):
        key = self.preview()
        for args in ({'title_fields': {'图号': 'other'}}, {'output_path': str(self.output.with_name('new.exb'))}):
            with self.assertRaisesRegex(ValueError, 'Preview again'):
                sheets.caxa_update_titleblock(**{**self.args, **args}, preview_id=key)
        self.source.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            sheets.caxa_update_titleblock(**self.args, preview_id=key)
        self.assertTrue(all(len(c.args) == 1 for c in self.copy.call_args_list))
        self.assertFalse(self.output.exists())

    def test_wrong_paper_protected_missing_duplicate_and_empty_fields_fail_closed(self):
        for name, value in [('批准', '甲'), ('图号', ''), ('图号', 'x\nF\t登记\ty'), ('不存在', 'abc')]:
            with self.assertRaises(ValueError):
                sheets.caxa_update_titleblock(**{**self.args, 'title_fields': {name: value}})
        for patch_data in ({'paper_count': 2}, {'space_name': 'model'}, {'callouts_truncated': True},
                           {'title': self.sheet['title'] * 2}):
            self.copy.return_value = {**self.sheet, **patch_data}, None
            with self.assertRaises(ValueError):
                sheets.caxa_update_titleblock(**self.args)
        self.assertFalse(self.output.exists())

    def test_unrequested_frame_or_bom_changes_prevent_publication(self):
        key = self.preview()
        for changed in ({'frame': self.sheet['frame']}, {'bom': None}, {'paper_scale': 2}, {'callouts': []}):
            self.copy.side_effect = [(self.sheet, None), ({**self.saved, **changed}, b'saved')]
            with self.assertRaisesRegex(ValueError, 'after EXB reopen'):
                sheets.caxa_update_titleblock(**self.args, preview_id=key)
            self.assertFalse(self.output.exists())

    def test_late_source_change_or_destination_collision_is_not_published(self):
        key = self.preview()
        for target in (self.output, self.source):
            def changed(data, fields=None):
                if not fields:
                    return self.sheet, None
                target.write_bytes(b'concurrent edit')
                return self.saved, b'new'
            self.copy.side_effect = changed
            with self.assertRaises((ValueError, FileExistsError)):
                sheets.caxa_update_titleblock(**self.args, preview_id=key)
            self.assertEqual(target.read_bytes(), b'concurrent edit')
            if target == self.output:
                self.output.unlink()
        self.assertFalse(self.output.exists())

    def test_uncertain_crx_result_is_never_retried_or_published(self):
        key = self.preview()
        self.copy.reset_mock()
        self.copy.side_effect = [(self.sheet, None), ({'state': 'outcome_unknown', 'request_id': 'abc'}, None)]
        result = sheets.caxa_update_titleblock(**self.args, preview_id=key)
        self.assertEqual((result['state'], result['published'], self.copy.call_count), ('outcome_unknown', False, 2))
        self.assertFalse(self.output.exists())

    def test_mixed_units_do_not_produce_one_total(self):
        result = sheets._statistics(['数量', '单位'], [['2', '件'], ['3', '米']])
        self.assertTrue(result['mixed_units'])
        self.assertIsNone(result['quantity_total'])
        self.assertIsNone(result['known_quantity_subtotal'])


class BomEditTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.source, self.output = root / '装配.exb', root / '更新 明细.exb'
        self.source.write_bytes(b'original')
        self.table = {'headers': ['编号', '代号', '名称', '数量', '材料', '总计', '备注'],
                      'rows': [['$1', 'A', '轴', '2', '45', '12', ''], ['2', 'B', '座', '1', '铝', '', '']]}
        self.before = dict(state='sheet_read', paper_count=1, space_name='Paper1', paper_scale=1,
                           title=[{'name': '图号', 'value': 'A-0'}], frame=None, bom=self.table,
                           callouts=[['1'], ['2']], callouts_truncated=False, scanned_entities=42)
        self.edits = [dict(row=1, serial='$1', column='材料', old='45', new='40Cr'),
                      dict(row=2, serial='2', column='数量', old='1', new='2.5'),
                      dict(row=1, serial='$1', column='备注', old='', new='试制')]
        self.args = dict(file_path=str(self.source), output_path=str(self.output), space_name='Paper1',
                         file_revision=sheets.exb._revision(b'original'), edits=self.edits)
        self.saved = {**self.before, 'bom': {**self.table, 'rows': [
            ['$1', 'A', '轴', '2', '40Cr', '12', '试制'], ['2', 'B', '座', '2.5', '铝', '', '']]}}

    def test_clear_text_only_explicit_and_only_after_matching_old(self):
        clear = dict(row=1, serial='$1', column='材料', old='45', clear=True)
        changes, payload = sheets._bom_request(self.before, 'Paper1', [clear, self.edits[2]])
        self.assertEqual(changes[0], dict(section='bom', **clear, new=''))
        self.assertEqual(payload, 'Paper1\nC\t1\t编号\t$1\t材料\t45\n1\t编号\t$1\t备注\t\t试制')
        for patch_data in (dict(clear=False), dict(clear=1), dict(new=''), dict(old='stale'),
                           dict(column='数量', old='2'), dict(column='编号', old='$1'), dict(column='总计', old='12')):
            with self.assertRaises(ValueError):
                sheets._bom_request(self.before, 'Paper1', [{**clear, **patch_data}])
        with self.assertRaisesRegex(ValueError, 'Unexpected bom'):
            with patch.object(native, 'sheet_copy', return_value=(self.before, b'not-cleared')):
                sheets._fill_verified(b'original', self.before, changes, payload)

    def test_gb_number_and_name_edits_keep_serial_and_reject_ambiguous_or_changed_links(self):
        headers = ['序号', '编 号', '名  称', '数量', '备注', '显示']
        rows = [[str(i), f'OLD-{i}', f'件{i}', '1', '', '1'] for i in range(1, 5)]
        self.before['bom'] = dict(headers=headers, rows=rows)
        edits = [dict(row=i, serial=str(i), column='编号', old=f'OLD-{i}', new=f'NEW-{i}') for i in range(1, 5)]
        edits.append(dict(row=1, serial='1', column='名称', old='件1', new='支架'))
        args = {**self.args, 'allow_code_change': True, 'edits': edits}
        changes, payload = sheets._bom_request(self.before, 'Paper1', edits, allow_code_change=True)
        self.assertEqual([c['column'] for c in changes], ['编 号'] * 4 + ['名  称'])
        self.assertIn('1\t序号\t1\t编 号\tOLD-1\tNEW-1', payload)
        for bad in ([dict(row=1, serial='1', column='序号', old='1', new='8')],
                    [dict(row=1, serial='1', column='显示', old='1', new='0')],
                    [dict(edits[0], serial='OLD-1')], [edits[0], dict(edits[0], column='编 号')]):
            with self.assertRaises(ValueError):
                sheets._bom_request(self.before, 'Paper1', bad, allow_code_change=True)
        with self.assertRaises(ValueError):
            sheets._bom_request(self.before, 'Paper1', edits)
        after = {**self.before, 'bom': dict(headers=headers, rows=[r.copy() for r in rows])}
        for i, row in enumerate(after['bom']['rows'], 1):
            row[1] = f'NEW-{i}'
        after['bom']['rows'][0][2] = '支架'
        with patch.object(native, 'sheet_copy', side_effect=[(self.before, None), (self.before, None),
                          (after, b'wrong'), (self.before, None), (after, b'new')]), \
                patch('caxa_mcp.design.bom_identity', side_effect=['same', 'same', 'changed', 'same', 'same']):
            preview = sheets.caxa_update_bom(**args)
            with self.assertRaisesRegex(ValueError, 'row IDs'):
                sheets.caxa_update_bom(**args, preview_id=preview['preview_id'])
            self.assertFalse(self.output.exists())
            verified = sheets.caxa_update_bom(**args, preview_id=preview['preview_id'])
            self.assertTrue(verified['links_verified'])
            self.assertEqual(self.output.read_bytes(), b'new')

    def test_preview_then_publish_exact_native_cells_only(self):
        with patch.object(native, 'sheet_copy', side_effect=[(self.before, None), (self.before, None),
                                                             (self.saved, b'new')]) as copy:
            plan = sheets.caxa_update_bom(**self.args)
            self.assertEqual((plan['state'], len(plan['changes'])), ('preview', 3))
            self.assertFalse(self.output.exists())
            result = sheets.caxa_update_bom(**self.args, preview_id=plan['preview_id'])
            self.assertEqual(result['state'], 'bom_verified')
            self.assertTrue(result['published'] and result['reopened_by_crx'])
            copy.assert_called_with(b'original', 'Paper1\n1\t编号\t$1\t材料\t45\t40Cr\n2\t编号\t2\t数量\t1\t2.5'
                                   '\n1\t编号\t$1\t备注\t\t试制', bom=True)
            self.assertEqual(self.source.read_bytes(), b'original')
            self.assertEqual(self.table['rows'][0][4], '45')
            self.assertEqual(self.output.read_bytes(), b'new')
            with self.assertRaises(FileExistsError):
                sheets.caxa_update_bom(**self.args, preview_id=plan['preview_id'])

    def test_no_op_and_preview_binding_include_unchanged_edits(self):
        noop = {**self.edits[0], 'new': '45'}
        with patch.object(native, 'sheet_copy', return_value=(self.before, None)) as copy:
            result = sheets.caxa_update_bom(**{**self.args, 'edits': [noop]})
            self.assertEqual(result['state'], 'no_changes')
            plan = sheets.caxa_update_bom(**self.args)
            for change in ({'edits': self.edits[1:]}, {'output_path': str(self.output.with_name('new.exb'))},
                           {'edits': [*self.edits, dict(row=2, serial='2', column='名称', old='座', new='座')]}):
                with self.assertRaisesRegex(ValueError, 'Preview again'):
                    sheets.caxa_update_bom(**{**self.args, **change}, preview_id=plan['preview_id'])
            self.source.write_bytes(b'new revision')
            with self.assertRaisesRegex(ValueError, 'file_revision'):
                sheets.caxa_update_bom(**self.args, preview_id=plan['preview_id'])
            self.assertTrue(all(len(c.args) == 1 for c in copy.call_args_list))
            self.assertFalse(self.output.exists())

    def test_bad_cell_identity_values_and_dependent_totals_are_refused(self):
        first, qty, note = self.edits
        bad = [[], [first, first], [first] * 17, [{'row': 1}], [{**first, 'extra': 2}],
               [{**first, 'row': True}], [{**first, 'row': 3}], [{**first, 'serial': '1'}],
               [{**first, 'old': 'wrong'}], [{**first, 'column': '编号', 'old': '$1'}],
               [{**first, 'column': '代号', 'old': 'A'}], [{**first, 'column': '总计', 'old': '12'}],
               [{**first, 'column': '数量', 'old': '2', 'new': '3'}]]
        bad += [[{**qty, 'new': v}] for v in ('0', '-1', '1e2', '2件', '1.0.0', '0.0000000001', 2)]
        bad += [[{**note, 'new': v}] for v in ('', ' ', '\n伪造', 'x\ty', '  =A1', '$关联', '改' * 1400)]
        for edits in bad:
            with self.subTest(edits=str(edits)[:80]), self.assertRaises(ValueError):
                sheets._bom_request(self.before, 'Paper1', edits)
        self.table['rows'][0][4] = '=计算值'
        with self.assertRaisesRegex(ValueError, 'Formulas'):
            sheets._bom_request(self.before, 'Paper1', [{**first, 'old': '=计算值'}])

    def test_missing_ambiguous_or_incomplete_table_never_targets_a_row(self):
        headers = self.table['headers']
        for table in (None, {'headers': headers, 'rows': []}, {**self.table, 'rows': [None]},
                      {**self.table, 'rows': [self.table['rows'][0], ['1', '', '', '', '', '', '']]},
                      {**self.table, 'headers': [*headers[:-1], '序号']},
                      {**self.table, 'headers': [*headers[:-1], '材质']}):
            with self.assertRaises(ValueError):
                sheets._bom_request({**self.before, 'bom': table}, 'Paper1', self.edits[:1])
        for patch_data in ({'paper_count': 2}, {'space_name': 'other'}, {'callouts_truncated': True}):
            with self.assertRaises(ValueError):
                sheets._bom_request({**self.before, **patch_data}, 'Paper1', self.edits)

    def test_any_unrequested_change_or_missing_write_prevents_publication(self):
        table = self.saved['bom']
        other = [table['rows'][0], [*table['rows'][1][:-1], '意外改动']]
        for diff in ({'bom': self.table}, {'bom': {**table, 'rows': other}},
                     {'bom': {**table, 'rows': table['rows'][::-1]}}, {'bom': {**table, 'headers': []}},
                     {'title': []}, {'frame': []}, {'callouts': []}, {'paper_scale': 2}, {'scanned_entities': 41}):
            with patch.object(native, 'sheet_copy', side_effect=[(self.before, None), (self.before, None),
                                                                 ({**self.saved, **diff}, b'new')]):
                key = sheets.caxa_update_bom(**self.args)['preview_id']
                with self.assertRaisesRegex(ValueError, 'after EXB reopen'):
                    sheets.caxa_update_bom(**self.args, preview_id=key)
                self.assertFalse(self.output.exists())

    def test_unknown_total_and_embedded_link_are_not_plain_values(self):
        self.table['rows'][1][5] = None
        with self.assertRaisesRegex(ValueError, 'dependent total'):
            sheets._bom_request(self.before, 'Paper1', self.edits[1:2])
        with self.assertRaisesRegex(ValueError, 'linked'):
            sheets._bom_request(self.before, 'Paper1', [{**self.edits[0], 'new': '材料%<LINK>%'}])

    def test_older_plugin_stops_before_any_edit_or_fallback(self):
        status = dict(state='ready', capabilities=['inspect_copy', 'fill_copy'])
        with patch.object(native, 'caxa_native_status', return_value=status), patch.object(native, '_submit') as submit:
            result = sheets.caxa_update_bom(**self.args)
            self.assertEqual((result['reason'], result['published']), ('plugin_update_required', False))
            self.assertEqual(native.sheet_copy(b'data', 'Paper1\n...', bom=True)[0]['reason'], 'plugin_update_required')
            submit.assert_not_called()
