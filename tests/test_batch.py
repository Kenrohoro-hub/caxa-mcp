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

    def crx(self, data, fields=None):
        sheet = copy.deepcopy(self.sheets[data.decode()[0]])
        if fields is None:
            return sheet, None
        self.writes.append(data)
        for line in fields.splitlines()[1:]:
            section, name, value = line.split('\t')
            for f in sheet['title' if section == 'T' else 'frame']:
                if f['name'] == name:
                    f['value'] = value
        return sheet, data+b'-saved'


class BatchTests(BatchFixture):
    def run_batch(self, **args):
        return batch.caxa_batch_update_titleblocks(**{**self.args, **args})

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
