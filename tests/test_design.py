"""Detached design workflow: publication guards and cross-checks, independent of the CAXA process."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import design, native, sheets


class NativeDesignTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.src, self.out, self.tpl = base/'原图.exb', base/'成品.exb', base/'横式.cfm'
        self.src.write_bytes(b'exb')
        self.tpl.write_bytes(b'cfm')
        self.args = dict(file_path=str(self.src), output_path=str(self.out), space_name='model',
                         file_revision=design.exb._revision(b'exb'))
        rows = [['1', '盖', '2', '3', '6'], ['2', '轴', '3', '', '']]
        self.sheet = dict(state='sheet_read', space_name='model', paper_count=1, paper_scale=1,
                          scanned_entities=10, title=[dict(name='图号', value='T1')],
                          frame=[dict(name='登记', value='A01')], frame_lines=[[[0, 0, 0], [4, 3, 0]]],
                          circles=[dict(center=[1, 2, 0], radius=2, layer='0', locked=False)],
                          bom=dict(headers=['序号', '名称', '数量', '单件', '总计'], rows=rows),
                          data_rows=[dict(id=101+i, values=r.copy()) for i, r in enumerate(rows)],
                          displayed_numbers=[dict(status=0, texts=['1'])], callouts=[['']], callouts_truncated=False)
        self.edit = dict(index=1, center=[1, 2, 0], old_diameter=4, new_diameter=6)
        self.links = [dict(row_ids=[101], labels=['1'], leader=[[2, 3, 0]])]
        self.after = deepcopy(self.sheet)
        self.after['circles'][0]['radius'] = 3
        mock = patch.object(native, 'sheet_copy', side_effect=self.crx)
        self.mock = mock.start()
        self.addCleanup(mock.stop)

    def crx(self, data, fields=None, *, design, template=None):
        self.assertEqual(data, b'exb')
        if design == 'inspect_design_copy':
            self.assertIsNone(fields)
            return deepcopy(self.sheet), None
        if design == 'replace_frame_copy':
            self.assertEqual(template, self.tpl.read_bytes())
            self.assertEqual(fields, 'model')
        return deepcopy(self.after), b'new'

    def resize(self, key=None):
        return design.caxa_resize_native_circles(**self.args, edits=[self.edit], preview_id=key)

    def test_read_pages_and_publish_once(self):
        r = design.caxa_inspect_native_design(str(self.src), limit=1)
        self.assertEqual(r['circles']['items'][0]['diameter'], 4)
        self.assertEqual(r['rows']['next_offset'], 1)
        with self.assertRaisesRegex(ValueError, 'file_revision'):
            design.caxa_inspect_native_design(str(self.src), offset=1)
        page = design.caxa_inspect_native_design(str(self.src), offset=1, file_revision=r['file_revision'])
        self.assertEqual(page['circles']['items'], [])
        self.assertEqual(page['rows']['items'][0]['id'], 102)
        preview = self.resize()
        self.assertFalse(self.out.exists())
        done = self.resize(preview['preview_id'])
        self.assertEqual(done['state'], 'design_verified')
        self.assertEqual(self.out.read_bytes(), b'new')
        self.assertEqual(self.src.read_bytes(), b'exb')
        with self.assertRaises(FileExistsError):
            self.resize(preview['preview_id'])

    def test_bad_selection_stale_plan_or_unexpected_change_cannot_publish(self):
        key = self.resize()['preview_id']
        for change in [dict(index=0), dict(old_diameter=6), dict(center=[1, 2, 1]),
                       dict(new_diameter=float('nan')), dict(new_diameter=0), dict(new_diameter=8)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                design.caxa_resize_native_circles(**self.args, edits=[{**self.edit, **change}], preview_id=key)
        self.sheet['circles'][0]['locked'] = True
        with self.assertRaisesRegex(ValueError, 'Protected'):
            self.resize()
        self.sheet['circles'][0]['locked'] = False
        self.after['displayed_numbers'][0]['texts'] = ['9']
        with self.assertRaisesRegex(ValueError, 'displayed_numbers'):
            self.resize(key)
        self.src.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'file_revision'):
            self.resize(key)
        self.assertFalse(self.out.exists())

    def test_unknown_receipt_never_publishes_or_retries(self):
        key = self.resize()['preview_id']
        self.mock.side_effect = [(self.sheet, None), (dict(state='outcome_unknown', request_id='q'), None)]
        reply = self.resize(key)
        self.assertEqual((reply['state'], reply['request_id'], reply['published']), ('outcome_unknown', 'q', False))
        self.assertEqual(self.mock.call_count, 3)
        self.assertFalse(self.out.exists())

    def test_source_race_is_rechecked_at_publish(self):
        key = self.resize()['preview_id']
        def race(*args, **kw):
            if kw['design'] == 'resize_circles_copy':
                self.src.write_bytes(b'changed')
            return self.crx(*args, **kw)
        self.mock.side_effect = race
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            self.resize(key)
        self.assertFalse(self.out.exists())

    def frame(self, key=None):
        return design.caxa_replace_frame_template(**self.args, template_path=str(self.tpl), preview_id=key)

    def test_exact_paper_map_requires_measured_size_and_orientation(self):
        self.after = deepcopy(self.sheet)
        self.after['frame_lines'].append([[0, 0, 0], [4, 0, 0]])
        paper = dict(state='sheet_read',paper_count=1,paper_code=6030,direction=6100,longer=0,paper_mm=[420,297])
        self.mock.side_effect = lambda *a, **kw: ((paper,None) if kw['design']=='inspect_paper_copy'
                                                  else self.crx(*a,**kw))
        options = {'A3-landscape':str(self.tpl),'A4-portrait':'unused.cfm'}
        call = design.caxa_replace_frame_template
        preview = call(**self.args,templates_by_paper=options)
        self.assertEqual(preview['change']['template_path'],str(self.tpl))
        paper.update(direction=6110,paper_mm=[297,420])
        with self.assertRaisesRegex(ValueError,'A3-portrait'):
            call(**self.args,templates_by_paper=options,preview_id=preview['preview_id'])
        self.assertFalse(self.out.exists())

    def test_template_digest_and_automatically_preserved_values(self):
        self.after = deepcopy(self.sheet)
        self.after['frame_lines'].append([[0, 0, 0], [4, 0, 0]])
        preview = self.frame()
        self.assertEqual(preview['change']['preserved'], {'登记': 'A01'})
        self.assertFalse(self.out.exists())
        self.tpl.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.frame(preview['preview_id'])
        self.assertFalse(self.out.exists())
        self.assertTrue(self.frame(self.frame()['preview_id'])['published'])

    def test_no_template_field_loss_or_signing(self):
        self.after = deepcopy(self.sheet)
        self.after['frame_lines'].append([[0, 0, 0], [4, 0, 0]])
        for name in ('签字', '校 核', 'UserSignature', '审定', '批 准'):
            self.sheet['frame'] = [dict(name=name, value='somebody')]
            self.after['frame'] = [dict(name=name, value='')]
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'signed'):
                self.frame()
        field = dict(name='登记', value='')
        for old, new in [([field, field], [field]), ([field], [field, field]),
                         ([dict(field, value='A')], []), ([field], [dict(field, value='B')])]:
            self.sheet['frame'], self.after['frame'] = old, new
            with self.subTest(old=old, new=new), self.assertRaises(ValueError):
                self.frame()
        self.after['frame_lines'][0][1][0] = 5
        with self.assertRaisesRegex(ValueError, 'bounds'):
            self.frame()
        self.assertFalse(self.out.exists())

    def test_only_missing_values_are_restored_then_design_reread(self):
        original = deepcopy(self.sheet)
        after = deepcopy(original)
        after['frame_lines'].append([[0, 0, 0], [4, 0, 0]])
        after['frame'][0]['value'] = ''
        restored = deepcopy(after)
        restored['frame'][0]['value'] = 'A01'
        self.mock.side_effect = [(after, None)]
        with patch.object(sheets, '_fill_verified', return_value=(restored, b'restored')) as fill:
            result, saved, _ = design._replace_frame(original, after, b'saved')
            self.assertEqual(fill.call_args.args[-1], 'model\nF\t登记\tA01')
            self.assertEqual(saved, b'restored')
            with self.assertRaisesRegex(ValueError, 'frame'):
                design._verify(original, result)

    def test_natural_code_sort_keeps_serial_and_link_identity(self):
        self.sheet['bom']['headers'].append('编号')
        for i, code in enumerate(('RS-10','RS-2')):
            self.sheet['bom']['rows'][i].append(code)
            self.sheet['data_rows'][i]['values'].append(code)
        args = [self.links,'sort',None,None,None,None,False]
        payload, info = design._row_edit(self.sheet,*args,sort_by='code')
        self.assertEqual(info['sort_header'],'编号')
        self.assertEqual(info['new_order'],['2','1'])
        self.assertEqual(payload,'model\nsort\n1 0')
        self.assertEqual([r['id'] for r in self.sheet['data_rows']],[102,101])
        with self.assertRaises(ValueError):
            design._row_edit(self.sheet,*args,sort_by='material')
        _, info = design._row_edit(self.sheet,*args,sort_by='serial')
        self.assertEqual(info['new_order'],['1','2'])

    def test_row_edits_preserve_ids_and_compute_total(self):
        values = {'序号': '3', '名称': '垫圈', '数量': '3', '单件': '0.1'}
        payload, info = design._row_edit(self.sheet, self.links, 'insert', 2, values, None, None, False)
        self.assertIn('insert\n1 103\n:3\n:垫圈\n:3\n:0.1\n:0.3', payload)
        self.assertFalse(info['creates_callout'])
        self.assertEqual(info['new_order'], ['1', '3', '2'])
        payload, info = design._row_edit(self.sheet, self.links, 'sort', None, None, ['2', '1', '3'], None, False)
        self.assertEqual(payload, 'model\nsort\n2 0 1')
        self.assertEqual([r['id'] for r in self.sheet['data_rows']], [102, 101, 103])
        payload, info = design._row_edit(self.sheet, self.links, 'delete', None, None, None, '3', True)
        self.assertEqual(payload, 'model\nrebuild_without\n103')
        self.assertEqual(info['old']['总计'], '0.3')
        self.assertEqual(info['new_order'], ['2', '1'])

    def test_ambiguous_linked_or_unconfirmed_rows_blocked(self):
        values = {'序号': '3', '名称': '垫圈', '数量': '2'}
        for action, args in [('insert', (1, {**values, '序号': '1'}, None, None, False)),
                             ('insert', (1, {**values, '名称': '=A1'}, None, None, False)),
                             ('insert', (1, {**values, '序号': '$3'}, None, None, False)),
                             ('sort', (None, None, ['2', '2'], None, False)),
                             ('delete', (None, None, None, '1', True)),
                             ('delete', (None, None, None, '2', False)),
                             ('delete', (None, None, None, '2', 'true'))]:
            with self.subTest(action=action, args=args), self.assertRaises(ValueError):
                design._row_edit(deepcopy(self.sheet), self.links, action, *args)
        self.sheet['data_rows'][1]['id'] = 101
        with self.assertRaisesRegex(ValueError, 'identifier'):
            design._serials(self.sheet)

    def test_column_loss_or_changed_leader_blocks_publication(self):
        self.after = deepcopy(self.sheet)
        self.after['bom']['rows'].reverse()
        self.after['data_rows'].reverse()
        args = dict(**self.args, action='sort', serial_order=['2', '1'])
        before = (['序号', '名称'], self.links)
        for changed in [(['序号'], self.links), (before[0], []), (before[0], [dict(self.links[0], leader=[])])]:
            with patch.object(design, '_links', side_effect=[before, before, changed]):
                key = design.caxa_edit_bom_rows(**args)['preview_id']
                with self.assertRaisesRegex(ValueError, 'Visible columns'):
                    design.caxa_edit_bom_rows(**args, preview_id=key)
            self.assertFalse(self.out.exists())

    def test_cache_serial_and_native_text_must_agree(self):
        ref = Obj(id_raw=20)
        item = Obj(geometry=Obj(index_raw=101))
        table = Obj(kind='BomTable', block_id=1, attributes=Obj(hide_flag_raw=False), geometry=Obj(table_reference=ref))
        part = Obj(kind='PartNumber', block_id=1, geometry=Obj(items=[item], table_reference=ref,
                                                            override_count_raw=0, leader_points=[[2, 3, 0]]))
        cached = dict(headers=['序号', '名称'], rows=[['1', '盖'], ['2', '轴']])
        self.mock.side_effect = lambda *a, **kw: (self.sheet, b'legacy')
        with (patch.object(design.exb, '_decode', return_value=Obj(entities=[table, part])),
              patch.object(sheets, '_cached_table', return_value=cached),
              patch.object(sheets, '_primitives', return_value=[Obj(kind='Text', contents='1')])):
            self.assertEqual(design._links(b'exb', self.sheet), (cached['headers'], self.links))
            cached['headers'] = ['序 号', '名　称']
            self.assertEqual(design._links(b'exb', self.sheet), (['序号', '名称'], self.links))
            self.sheet['callouts'] = [['2']]
            with self.assertRaisesRegex(ValueError, 'association'):
                design._links(b'exb', self.sheet)
            self.sheet['callouts'] = [['$1']]
            cached['rows'][0][1] = '错误'
            with self.assertRaisesRegex(ValueError, 'Displayed BOM'):
                design._links(b'exb', self.sheet)
