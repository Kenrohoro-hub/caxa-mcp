import copy
from importlib.util import find_spec
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp import batch, native
from caxa_mcp.caxa_controller import CAXAController


class BatchFixture(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root, self.out = self.base/'样图', self.base/'填写 副本'
        self.root.mkdir()
        for name in ['A', 'B']:
            (self.root / (name+'.exb')).write_bytes(name.encode())
        self.args = dict(folder_path=str(self.root), output_folder=str(self.out), frame_fields={'登记': '甲'})
        self.writes = []
        self.sheets = {name: dict(state='sheet_read', paper_count=1, space_name='Paper1', paper_scale=1,
            title=[{'name': '图号', 'value': name}, {'name': '图名', 'value': '端盖'}],
            frame=[{'name': '登记', 'value': ''}], callouts=[], callouts_truncated=False,
            scanned_entities=10, bom={'headers': ['数量'], 'rows': [['3']]}) for name in ['A', 'B']}
        mock = patch.object(native, 'sheet_copy', side_effect=self.crx)
        self.crx_mock = mock.start()
        self.addCleanup(mock.stop)

    def crx(self, data, fields=None, *, require_clear=False, bom=False):
        self.assertFalse(bom)
        sheet = copy.deepcopy(self.sheets[data.decode()[0]])
        if fields is None:
            return sheet, None
        self.writes.append(data)
        for line in fields.splitlines()[1:]:
            section, name, value = line.split('\t')
            if section in ('CT', 'CF'):
                section, value = section[1:], ''
            for f in sheet['title' if section == 'T' else 'frame']:
                if f['name'] == name:
                    f['value'] = value
        return sheet, data+b'-saved'


class TitleToBomTests(BatchFixture):
    def setUp(self):
        super().setUp()
        import json
        from tests.test_renumber import sheet
        self.part = sheet('B-01')
        self.part['title'][0]['name'] = '公司图号'
        self.part['title'].append(dict(name='材料', value='45'))
        self.asm = sheet('A-01', 'B-01', 'GB/T 123', 'B', 'B-01')
        self.asm['bom']['headers'].append('材料')
        for r in self.asm['bom']['rows']:
            r.extend(['旧材料'])
        self.asm['bom']['rows'][-1][4] = '外购'
        self.args.update(frame_fields=None, naming='original', aliases={'number':['公司图号']},
                         sync_bom_from_titles=['name','material'])
        self.store()
        self.identity = (self.asm['bom']['headers'], ['links'], [1,2,3,4])
        mock = patch('caxa_mcp.design.bom_identity',return_value=self.identity)
        self.links = mock.start()
        self.addCleanup(mock.stop)

        def crx(data, fields=None, **kwargs):
            doc = json.loads(data)
            if fields is None:
                return doc, None
            self.assertFalse(self.out.exists())
            lines = fields.splitlines()[1:]
            self.writes.append(len(lines))
            for line in lines:
                if kwargs.get('bom'):
                    n, key, serial, col, old, new = line.split('\t')
                    self.assertIn(col, ('名称','材料'))
                    table = doc['bom']
                    row = table['rows'][int(n)-1]
                    index = table['headers'].index(col)
                    self.assertEqual((key, serial, old), ('序号', row[0], row[index]))
                    row[index] = new
                else:
                    _, name, new = line.split('\t')
                    next(f for f in doc['title'] if f['name']==name)['value'] = new
            return doc, json.dumps(doc).encode()
        self.crx_mock.side_effect = crx

    def store(self):
        from tests.test_renumber import encode
        (self.root/'A.exb').write_bytes(encode(self.asm))
        (self.root/'B.exb').write_bytes(encode(self.part))

    def sync(self, **opts):
        return batch.caxa_batch_update_titleblocks(**{**self.args, **opts})

    def test_final_titles_propagate_without_editing_code_serial_or_external_rows(self):
        import json
        args = dict(files={'A.exb':{},'B.exb':{'role_fields':{'name':'轴套'}}})
        plan = self.sync(**args)
        self.assertFalse(self.writes or self.out.exists())
        self.assertEqual(plan['bom_sync'],dict(roles=['name','material'],matched_rows=1,
                         skipped_counts={'standard':1,'filename_only':1,'external':1},changed_cells=2))
        self.assertEqual([c['title_source'] for c in plan['drawings'][0]['changes']],['B.exb']*2)
        result = self.sync(**args, preview_id=plan['preview_id'])
        self.assertEqual(result['state'],'batch_verified',result)
        self.assertTrue(result['bom_sync']['references_verified'])
        self.assertTrue(result['drawings'][0]['links_verified'])
        out = json.loads((self.out/'A.exb').read_bytes())['bom']['rows']
        self.assertEqual(out[0],['$1','B-01','轴套','1','A-1','45'])
        self.assertEqual(out[1:],self.asm['bom']['rows'][1:])
        self.assertEqual(json.loads((self.root/'A.exb').read_bytes()),self.asm)
        self.assertEqual(json.loads((self.root/'B.exb').read_bytes()),self.part)

    def test_repeated_references_split_without_splitting_a_row(self):
        from tests.test_renumber import sheet
        self.asm = sheet('A-01', *(['B-01']*9))
        self.asm['bom']['headers'].append('材料')
        for r in self.asm['bom']['rows']:
            r[2] = '旧图名'
            r.append('')
        self.store()
        plan = self.sync()
        self.assertEqual(plan['bom_sync']['changed_cells'],18)
        self.assertEqual(self.sync(preview_id=plan['preview_id'])['state'],'batch_verified')
        self.assertEqual(self.writes,[16,2])

    def test_reject_stale_titles_and_incompatible_requests(self):
        plan = self.sync()
        self.part['title'][-1]['value'] = 'Q235'
        self.store()
        for opts in (dict(preview_id=plan['preview_id']), dict(source='offline'),
                     dict(files={'A.exb':{'bom':{}}}),dict(sync_bom_from_titles=['serial']),
                     dict(sync_bom_from_titles=['material','material'])):
            with self.assertRaises(ValueError):
                self.sync(**opts)
        self.assertIn('不能同时改号',self.sync(role_fields={'number':'B'})['reason'])
        self.assertFalse(self.writes or self.out.exists())

    def test_refuse_hidden_columns_and_ambiguous_or_empty_sources(self):
        self.links.return_value = (['编 号','序号'],[],[])
        self.assertIn('可见',self.sync()['reason'])
        self.links.return_value = self.identity
        self.part['title'].append(dict(name='材质',value='45'))
        self.store()
        self.assertIn('不唯一',self.sync()['reason'])
        self.part['title'].pop()
        self.part['title'][-1]['value']=''
        self.store()
        self.assertIn('为空',self.sync()['reason'])
        self.part['title'][-1]['value']=' 45'
        self.store()
        self.assertIn('首尾空白',self.sync()['reason'])
        self.assertFalse(self.writes or self.out.exists())

    def test_recheck_even_unchanged_part_in_staging(self):
        plan = self.sync()
        original = self.crx_mock.side_effect
        def drift(data, fields=None, **kwargs):
            sheet, saved = original(data, fields, **kwargs)
            if self.writes and sheet['title'][0]['value'] == 'B-01':
                sheet['title'][-1]['value'] = '错误材料'
            return sheet, saved
        self.crx_mock.side_effect = drift
        result = self.sync(preview_id=plan['preview_id'])
        self.assertEqual(result['state'],'batch_failed')
        self.assertIn('title',result['reason'])
        self.assertFalse(self.out.exists())

    def test_changed_leaders_stop_publication(self):
        plan = self.sync()
        self.links.side_effect = [self.identity, (self.identity[0], ['different'], [1,2,3,4])]
        result = self.sync(preview_id=plan['preview_id'])
        self.assertEqual(result['state'],'batch_failed')
        self.assertFalse(self.out.exists())


class BatchTests(BatchFixture):
    def run_batch(self, **args):
        return batch.caxa_batch_update_titleblocks(**{**self.args, **args})

    def test_roles_across_templates_keep_per_file_names_and_frame(self):
        self.sheets['B']['title'][0]['name'] = '编号'
        self.sheets['B']['title'][1]['name'] = '图纸名称'
        self.sheets['B']['frame'][0]['name'] = '登记号'
        args = dict(frame_fields=None, role_fields={'name':'支架','registration':'Q1'},
                    aliases={'number':['编号'], 'registration':['登记号']},
                    files={'A.exb':{},'B.exb':{'role_fields':{'number':'002','name':'底板'}}})
        preview = self.run_batch(**args)
        first, second = preview['drawings']
        self.assertEqual(first['resolved_roles']['name']['field'],'图名')
        self.assertEqual(second['resolved_roles']['registration']['field'],'登记号')
        self.assertEqual(second['output_name'],'002-底板.exb')
        self.assertFalse(self.writes)
        result = self.run_batch(**args,preview_id=preview['preview_id'])
        self.assertEqual(result['filled_count'],2)

    def test_roles_reject_unknown_protected_or_conflicting_fields(self):
        for alias in ['序 号','签字','材料']:
            with self.assertRaises(ValueError):
                self.run_batch(role_fields={'number':'001'},aliases={'number':[alias]})
        with self.assertRaises(ValueError):
            self.run_batch(role_fields={'unknown':'001'})
        self.assertEqual(self.run_batch(role_fields={'registration':'Q1'})['blocked_count'],2)
        self.sheets['A']['title'].append(dict(name='图纸名称',value='支架'))
        self.assertEqual(self.run_batch(role_fields={'name':'新名'})['blocked_count'],1)
        self.assertFalse(self.writes)

    def test_stage_mark_mixed_layouts_and_repeated_values(self):
        self.sheets['A']['title'].append(dict(name='阶段标记',value='SD'))
        self.sheets['B']['title'].extend(dict(name='阶段标记'+n,value='F') for n in 'ⅢⅠⅡ')
        args=dict(stage_mark='SD',frame_fields=None)
        plan=self.run_batch(**args)
        self.assertEqual(plan['drawings'][0]['action'],'byte_copy')
        self.assertEqual(plan['drawings'][1]['stage_fields'],{'阶段标记Ⅰ':'','阶段标记Ⅱ':'S','阶段标记Ⅲ':'D'})
        with self.assertRaisesRegex(ValueError,'Preview again'):
            self.run_batch(stage_mark='AB',frame_fields=None,preview_id=plan['preview_id'])
        self.assertFalse(self.writes)
        self.assertEqual(self.run_batch(**args,preview_id=plan['preview_id'])['filled_count'],1)

    def test_stage_mark_blocks_conflicts_and_extra_slots(self):
        for sheet in self.sheets.values():
            sheet['title'].extend(dict(name='阶段标记'+n,value='') for n in 'SABC')
        self.assertEqual(self.run_batch(stage_mark='SD')['drawings'][0]['stage_fields'],
                         {'阶段标记S':'','阶段标记A':'S','阶段标记B':'D'})
        self.assertEqual(self.run_batch(stage_mark='SD',clear_title_fields=['阶段标记A'])['state'],'batch_blocked')
        self.sheets['B']['title'][-1]['value']='X'
        self.assertEqual(self.run_batch(stage_mark='SD')['blocked_count'],1)
        self.sheets['A']['title'].append(dict(name='阶段标记',value=''))
        self.assertEqual(self.run_batch(stage_mark='SD')['blocked_count'],2)
        self.assertFalse(self.writes)

    def test_stage_clear_and_fill_with_per_file_clear_and_exact_preview(self):
        for key, value in [('A', 'F'), ('B', 'S')]:
            self.sheets[key]['title'].extend(dict(name='阶段标记'+n, value=v) for n, v in
                                              [('Ⅰ', value), ('Ⅱ', 'Y'), ('Ⅲ', '')])
        self.sheets['B']['frame'][0]['value'] = '旧'
        args = dict(title_fields={'阶段标记Ⅱ': 'S', '阶段标记Ⅲ': 'D'}, clear_title_fields=['阶段标记Ⅰ'],
                    frame_fields=None, files={'A.exb': {}, 'B.exb': {'clear_frame_fields': ['登记']}})
        result = self.run_batch(**args)
        self.assertEqual(result['source'], 'native_file')
        self.assertEqual([d['changes'][0]['old'] for d in result['drawings']], ['F', 'S'])
        self.assertEqual(result['drawings'][1]['changes'][-1]['new'], '')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.run_batch(**{**args, 'clear_title_fields': []}, preview_id=result['preview_id'])
        self.assertFalse(self.writes)
        self.assertEqual(self.run_batch(**args, preview_id=result['preview_id'])['filled_count'], 2)

    def test_conflicting_per_file_clear_blocks_whole_batch(self):
        result = self.run_batch(files={'A.exb': {}, 'B.exb': {'clear_frame_fields': ['登记']}})
        self.assertEqual(result['state'], 'batch_blocked')
        self.assertFalse(self.out.exists())
        self.assertFalse(self.writes)
        with self.assertRaisesRegex(ValueError, 'native_file'):
            self.run_batch(source='offline', frame_fields=None, clear_title_fields=['图号'])

    def test_combined_gb_edits_keep_intermediate_copy_private_and_fail_as_one_batch(self):
        self.sheets['A']['bom'] = {'headers': ['序号', '编 号', '名  称', '数量', '备注'],
                                 'rows': [['1', 'A1', '座', '1', '旧']]}
        bom = dict(file_revision=batch.exb._revision(b'A'), space_name='Paper1', allow_code_change=True,
                   edits=[dict(row=1, serial='1', column='编号', old='A1', new='A2'),
                          dict(row=1, serial='1', column='备注', old='旧', clear=True)])
        args = dict(files={'A.exb': dict(title_fields={'图号': '装配'}, bom=bom), 'B.exb': {}})
        calls = []
        def crx(data, fields=None, **kw):
            if fields is None or not kw.get('bom'):
                return self.crx(data, fields)
            self.assertEqual(data, b'A-saved')
            self.assertEqual(fields, 'Paper1\n1\t序号\t1\t编 号\tA1\tA2\nC\t1\t序号\t1\t备注\t旧')
            self.assertFalse(self.out.exists())
            calls.append(1)
            sheet = copy.deepcopy(self.sheets['A'])
            sheet['title'][0]['value'] = '装配'
            sheet['frame'][0]['value'] = '甲'
            sheet['bom']['rows'][0][1] = 'A2'
            if len(calls) > 1:
                sheet['bom']['rows'][0][4] = ''
            return sheet, b'final'
        self.crx_mock.side_effect = crx
        with patch('caxa_mcp.design.bom_identity', return_value=('编 号', [101])):
            plan = self.run_batch(**args)
            self.assertEqual(plan['state'], 'preview')
            self.assertFalse(self.writes)
            self.assertEqual(self.run_batch(**args, preview_id=plan['preview_id'])['state'], 'batch_failed')
            self.assertFalse(self.out.exists())
            result = self.run_batch(**args, preview_id=plan['preview_id'])
            self.assertEqual(result['state'], 'batch_verified')
            self.assertTrue(result['drawings'][0]['links_verified'])
            self.assertEqual((self.out/'装配-端盖.exb').read_bytes(), b'final')
            self.assertEqual((self.root/'A.exb').read_bytes(), b'A')

    def test_bom_in_batch_requires_revision_before_native_writes(self):
        bom = dict(file_revision='stale', space_name='Paper1', edits=[dict(row=1, serial='1', column='名称',
                                                                        old='旧', new='新')])
        result = self.run_batch(files={'A.exb': {'bom': bom}})
        self.assertEqual(result['state'], 'batch_blocked')
        self.crx_mock.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_common_and_individual_fields_use_final_name_and_keep_unchanged_bytes(self):
        files = {'A.exb': {'title_fields': {'图号': '001', '图名': '机体'}, 'frame_fields': {'登记': '乙'}},
                 'B.exb': {}}
        self.sheets['B']['frame'][0]['value'] = '甲'
        preview = self.run_batch(files=files)
        self.assertEqual(preview['state'], 'preview')
        self.assertFalse(self.out.exists())
        self.assertFalse(self.writes)
        a, b = preview['drawings']
        self.assertEqual(a['output_name'], '001-机体.exb')
        self.assertEqual(a['changes'][-1], dict(section='frame', name='登记', old='', new='乙'))
        self.assertEqual((b['action'], b['changes']), ('byte_copy', []))
        result = self.run_batch(files=files, preview_id=preview['preview_id'])
        self.assertEqual(result['state'], 'batch_verified', result)
        self.assertEqual(result['filled_count'], 1)
        self.assertEqual(self.writes, [b'A'])
        self.assertEqual((self.out/'001-机体.exb').read_bytes(), b'A-saved')
        self.assertEqual((self.out/'B-端盖.exb').read_bytes(), b'B')
        self.assertEqual((self.root/'A.exb').read_bytes(), b'A')
        with self.assertRaises(FileExistsError):
            self.run_batch(files=files, preview_id=preview['preview_id'])

    def test_collisions_and_invalid_fields_block_entire_set(self):
        self.sheets['B']['title'][0]['value'] = 'a'
        for args in ({}, {'title_fields': {'审核': '甲'}}, {'frame_fields': {'登记': 'a\nb'}},
                     {'frame_fields': {'登记': '字'*1400}}, {'title_fields': {'无此项': '123'}}):
            with self.subTest(args=list(args)):
                result = self.run_batch(**args)
                self.assertEqual((result['state'], result['blocked_count']), ('batch_blocked', 2))
                self.assertNotIn('preview_id', result)
        self.sheets['B']['paper_count'] = 2
        self.assertEqual(self.run_batch()['blocked_count'], 1)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.writes)

    def test_names_reject_devices_or_missing_fields_and_clean_caxa_breaks(self):
        for number in ['CON', 'Lpt1', 'Aux.txt', '..', '']:
            with self.assertRaises(ValueError):
                batch._filename('test.exb', {'number': number}, False, 'number')
        self.assertEqual(batch._filename('test.exb', {'number': '003', 'name': r'泵\p上盖/2. '}, False,
                                        'number_name'), '003-泵-上盖-2.exb')
        with self.assertRaises(ValueError):
            batch._filename('test.exb', {'number': '001'}, True, 'number')

    def test_selection_is_exact_restricted_and_does_not_accept_empty_or_offline_writes(self):
        for args in ({'files': {}}, {'files': {'../A.exb': {}}}, {'files': {'A.exb': {'title': {}}}},
                     {'files': {str(self.root/'A.exb'): {}}}, {'output_folder': str(self.root/'new')},
                     {'output_folder': 'relative'}, {'source': 'offline'}):
            with self.assertRaises(ValueError):
                self.run_batch(**args)
        self.crx_mock.assert_not_called()
        (self.root/'子图').mkdir()
        (self.root/'子图'/'A.exb').write_bytes(b'A')
        result = self.run_batch(recursive=True, files={'子图\\A.exb': {}}, naming='original')
        self.assertEqual(result['file_count'], 1)
        self.assertEqual(result['drawings'][0]['file'], '子图/A.exb')
        self.assertEqual(self.run_batch(recursive=True, naming='original')['blocked_count'], 2)

    def test_old_preview_refuses_changed_selection_data_destination_or_fields(self):
        key = self.run_batch()['preview_id']
        for args in ({'files': {'A.exb': {}}}, {'frame_fields': {'登记': '乙'}},
                     {'output_folder': str(self.base/'elsewhere')}, {'naming': 'number'}):
            with self.assertRaisesRegex(ValueError, 'Preview again'):
                self.run_batch(preview_id=key, **args)
        (self.root/'A.exb').write_bytes(b'A2')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.run_batch(preview_id=key)
        self.assertFalse(self.writes)
        self.assertFalse(self.out.exists())

    def test_failed_second_file_no_partial_output_no_retry_and_receipt_preserved(self):
        key = self.run_batch()['preview_id']
        for reason in ['outcome_unknown', 'queued', 'running', 'bad_bom', 'source_changed', 'collision']:
            def fail(data, fields=None):
                sheet, saved = self.crx(data, fields)
                if fields and data == b'B':
                    if reason == 'bad_bom':
                        sheet['bom'] = None
                    elif reason == 'source_changed':
                        (self.root/'A.exb').write_bytes(b'A2')
                    elif reason == 'collision':
                        self.out.mkdir()
                    else:
                        return {'state': reason, 'request_id': 'known'}, None
                return sheet, saved
            self.writes.clear()
            self.crx_mock.side_effect = fail
            result = self.run_batch(preview_id=key)
            self.assertFalse(result['published'], reason)
            self.assertEqual(self.writes, [b'A', b'B'])
            self.assertEqual(list(self.base.glob('.caxa-batch-*')), [])
            if reason == 'collision':
                self.assertEqual(list(self.out.iterdir()), [])
            else:
                self.assertFalse(self.out.exists())
            if reason == 'source_changed':
                self.assertEqual((self.root/'A.exb').read_bytes(), b'A2')
                (self.root/'A.exb').write_bytes(b'A')
            if reason in ['outcome_unknown', 'queued', 'running']:
                self.assertEqual((result['state'], result['request_id']), (reason, 'known'))

    def test_host_failure_stops_before_next_file(self):
        self.crx_mock.side_effect = lambda data: ({'state': 'host_not_running'}, None)
        result = self.run_batch()
        self.assertFalse(result['scan_complete'])
        self.assertEqual(result['state'], 'host_not_running')
        self.crx_mock.assert_called_once()


class BatchStdioTests(IsolatedAsyncioTestCase):
    async def test_real_vendor_title_cache_rename_and_missing_number(self):
        samples = Path(CAXAController().caxa_path).parent.parent/'Samples'/'RS250_R2'
        if not find_spec('ezexb') or not (samples/'RS250-5.exb').is_file():
            self.skipTest('Requires CAXA vendor samples and EXB extra')
        entry = Path(__file__).resolve().parents[1]/'server.py'
        with TemporaryDirectory() as tmp:
            folder, out = Path(tmp)/'原图', Path(tmp)/'成品'
            folder.mkdir()
            for part in ['RS250-1.exb', 'RS250-5.exb']:
                shutil.copyfile(samples/part, folder/part)
            endpoint = StdioServerParameters(command=sys.executable, args=['-B', str(entry)])
            async with stdio_client(endpoint) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def run(**options):
                    result = await session.call_tool('caxa_batch_update_titleblocks', dict(
                        folder_path=str(folder), output_folder=str(out), **options))
                    self.assertFalse(result.isError, result.content[0].text[:400])
                    return result.structuredContent

                blocked = await run()
                self.assertEqual((blocked['state'], blocked['blocked_count']), ('batch_blocked', 1))
                self.assertNotIn('preview_id', blocked)
                args = {'files': {'RS250-1.exb': {}}}
                plan = await run(**args)
                self.assertEqual(plan['drawings'][0]['output_name'], 'RS250-1-机体.exb')
                self.assertFalse(out.exists())
                result = await run(**args, preview_id=plan['preview_id'])
                self.assertEqual(result['state'], 'batch_verified', result)
                self.assertEqual((out/'RS250-1-机体.exb').read_bytes(), (samples/'RS250-1.exb').read_bytes())
