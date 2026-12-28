import copy
from unittest.mock import patch

from caxa_mcp import native, reports, sheets, templates, title_excel
from tests.test_batch import BatchFixture


class TemplateTests(BatchFixture):
    def scan(self, **args):
        return templates.caxa_scan_titleblock_templates(str(self.root), **{'source': 'native_file', **args})

    def test_local_template_library_is_paged_and_revision_bound(self):
        title = self.root/'a.chd'
        title.write_bytes(b'title')
        (self.root/'b.cfm').write_bytes(b'frame')
        options = dict(template_folder=str(self.root),limit=1)
        first = self.scan(**options)
        self.assertEqual(first['template_library']['count'],2)
        self.assertEqual(first['template_library']['items'][0]['kind'],'title')
        second = self.scan(**options,offset=1,revision=first['revision'])
        self.assertEqual(second['template_library']['items'][0]['kind'],'frame')
        title.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'Restart'):
            self.scan(**options,offset=1,revision=first['revision'])

    def test_structure_not_text_order_or_section_overlap_drives_groups(self):
        self.sheets['B']['title'].reverse()
        for s in self.sheets.values():
            s['frame'].append({'name': '图号', 'value': '图框单独存储'})
        first = self.scan(reference_file='B.exb')
        self.assertEqual(first['groups']['count'], 1)
        group = first['groups']['items'][0]
        self.assertEqual(group['files'], ['A.exb', 'B.exb'])
        self.assertFalse(any(group['difference'].values()))
        self.assertEqual(group['export_args']['title_fields'], ['图号', '图名'])
        self.assertEqual(group['export_args']['frame_fields'], ['登记'])
        self.assertNotIn('图框单独存储', str(first))
        self.sheets['A']['title'][0]['value'] = '00086'
        self.assertEqual(self.scan()['groups']['items'][0]['template_id'], group['template_id'])
        self.sheets['A']['title'].append({'name': '改版', 'value': ''})
        with self.assertRaisesRegex(ValueError, 'template fields changed'):
            title_excel.caxa_export_titleblocks_excel(**group['export_args'], output_path=str(self.base/'x.xlsx'))
        self.assertFalse((self.base/'x.xlsx').exists())
        self.assertFalse(self.writes)

    def test_exact_aliases_reference_diff_and_ambiguity_are_scoped(self):
        b = self.sheets['B']
        b['title'][0]['name'] = '零件代号'
        b['title'] += [{'name': '图纸名称', 'value': '端盖'}, {'name': '复审', 'value': ''}]
        b['frame'].append({'name': '登记', 'value': '1'})
        options = dict(reference_file='A.exb', aliases={'number': ['零件代号']})
        result = self.scan(**options, limit=1)
        self.assertEqual(result['groups']['next_offset'], 1)
        other = self.scan(**options, offset=1, revision=result['revision'])['groups']['items'][0]
        self.assertEqual(other['difference']['missing'], ['标题栏：图号'])
        self.assertIn('标题栏：零件代号', other['difference']['extra'])
        self.assertEqual(other['difference']['changed'], ['图框：登记'])
        self.assertEqual(other['mapping']['name']['state'], 'ambiguous')
        self.assertEqual(other['mapping']['registration']['state'], 'blocked')
        self.assertEqual(other['export_args']['title_fields'], ['零件代号'])
        self.assertFalse(other['export_args']['frame_fields'])
        self.assertEqual(self.scan()['groups']['items'][1]['mapping']['number']['state'], 'missing')
        with self.assertRaisesRegex(ValueError, 'Restart'):
            self.scan(offset=1, revision=result['revision'], reference_file='B.exb')
        (self.root/'B.exb').write_bytes(b'B-2')
        with self.assertRaisesRegex(ValueError, 'Restart'):
            self.scan(**options, offset=1, revision=result['revision'])

    def test_hidden_multiple_duplicate_and_unreadable_are_not_recommended(self):
        hidden = {'hidden': True, 'fields': [{'name': '登记', 'value': '无效'}]}
        block = {'fields': [{'name': '图号', 'value': None}, {'name': '审核', 'value': ''},
                            {'name': '审核', 'value': '另一个'}, {'name': '', 'value': ''}]}
        sheet = dict(title=[block], frame=[hidden])
        sections, values = templates.describe(sheet)
        self.assertEqual(values, {})
        self.assertEqual(sections['frame']['hidden_blocks'], 1)
        reasons = {b['name']: b['reasons'] for b in sections['title']['blocked']}
        self.assertEqual(reasons['图号'], ['unreadable'])
        self.assertEqual(reasons['审核'], ['duplicate', 'protected'])
        self.assertEqual(reasons[''], ['invalid_name'])
        sheet['title'].append({'fields': [{'name': '单位名称', 'value': '甲'}]})
        other, values = templates.describe(sheet)
        self.assertFalse(values)
        self.assertEqual(templates._difference(other, sections)['block_counts_changed'], ['标题栏'])
        self.assertIn('multiple_blocks', other['title']['blocked'][0]['reasons'])

    def test_wrong_reference_invalid_aliases_and_paging_fail_before_crx(self):
        for args in [dict(reference_file='../A.exb'), dict(reference_file='A.exb', files=['B.exb']),
                     dict(offset=1), dict(limit=21), dict(source='native'), dict(files=['B.exb','B.exb']),
                     dict(aliases={'name':['图号']}), dict(aliases={'company':['审核']}),
                     dict(aliases={'typo':['甲']}), dict(aliases={'number':['ID'], 'material':['id']})]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.scan(**args)
        self.crx_mock.assert_not_called()

    def test_unreadable_is_not_a_group_and_no_reference_is_invented(self):
        snapshot = sheets._snapshot(str(self.root/'B.exb'), None, 'native_file')
        snapshot['reader_complete'] = False
        with patch.object(sheets, '_snapshot', side_effect=[ValueError('无法读取'), copy.deepcopy(snapshot)]):
            scan = self.scan(source='offline')
        self.assertEqual((scan['state'], scan['grouped_count']), ('templates_partial', 1))
        self.assertEqual(scan['errors'][0]['file'], 'A.exb')
        self.assertEqual(scan['partial_offline_reads'], ['B.exb'])
        self.assertNotIn('difference', scan['groups']['items'][0])
        self.sheets['A']['paper_count'] = 2
        with self.assertRaisesRegex(ValueError, 'single-page'):
            self.scan(reference_file='A.exb')
        self.assertEqual(self.scan()['grouped_count'], 1)
        with patch.object(native, 'sheet_copy', return_value=({'state': 'outcome_unknown', 'request_id': 'q'}, None)) as read:
            result = self.scan(output_path=str(self.base/'no.xlsx'))
        self.assertEqual(result['request_id'], 'q')
        self.assertFalse(result['scan_complete'])
        self.assertFalse(result['published'])
        read.assert_called_once()

    def test_report_includes_other_pages_and_rechecks_sources(self):
        self.sheets['B']['frame'] = None

        def save(output, report, verify):
            summary, details, index = report['tabs']
            self.assertEqual(len(summary['rows']), 2)
            self.assertEqual(summary['rows'][1][2:5], [1, 0, 0])
            self.assertIn('不同', summary['rows'][1][-1])
            self.assertEqual(len(index['rows']), 2)
            self.assertIn(['T02', '图框', '登记', 0, '未找到', '缺少'], details['rows'])
            (self.root/'B.exb').write_bytes(b'B-late')
            verify()

        with patch.object(reports, '_save_excel', side_effect=save), self.assertRaisesRegex(ValueError, 'Source changed'):
            self.scan(reference_file='A.exb', limit=1, output_path=str(self.base/'report.xlsx'))
        self.assertFalse((self.base/'report.xlsx').exists())
