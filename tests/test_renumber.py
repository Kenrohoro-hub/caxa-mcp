"""Simulated CRX responses exercise the real scanner, preview and directory publication."""
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import design, native, plot_pdf, renumber, reports


def encode(sheet):
    return json.dumps(sheet, ensure_ascii=False).encode()


def sheet(number, *codes):
    return dict(state='sheet_read', paper_count=1, space_name='Paper1', paper_scale=1,
                title=[dict(name='图号', value=number), dict(name='图名', value='端盖')],
                frame=[dict(name='图纸编号', value=number), dict(name='登记', value='A-1')],
                scanned_entities=50, callouts=[[str(i+1)] for i in range(len(codes))], callouts_truncated=False,
                bom=dict(headers=['序号', '编 号', '名称', '数量', '备注'], rows=[
                    [f'${i}', code, '端盖', '1', 'A-1'] for i, code in enumerate(codes, 1)]) if codes else None)


class RenumberTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.src, self.out = base/'样图', base/'交付'
        self.src.mkdir()
        self.part = self.put('零件', sheet('A-1'))
        self.asm = self.put('装配', sheet('A-2', 'A-1', 'GB/T 123', ''))
        self.writes = []
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.read = stack.enter_context(patch.object(native, 'sheet_copy', side_effect=self.crx))
        self.links = stack.enter_context(patch.object(design, 'bom_identity', return_value=('headers', [1, 2, 3])))

    def put(self, name, data):
        path = self.src/(name+'.exb')
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(encode(data))
        return path

    def crx(self, data, fields=None, *, bom=False, design=None):
        doc = json.loads(data)
        if design == 'inspect_paper_copy':
            return dict(state='sheet_read', paper_count=1, paper_code=6040, direction=6100,
                        paper_mm=[297, 210], longer=0), None
        if design == 'plot_pdf_copy':
            return dict(state='outcome_unknown', request_id='print-once'), None
        if fields is None:
            return doc, None
        lines = fields.splitlines()[1:]
        self.writes.append((bom, len(lines)))
        for line in lines:
            if bom:
                n, key, serial, col, old, new = line.split('\t')
                row = doc['bom']['rows'][int(n)-1]
                self.assertEqual((key, serial, col, old), ('序号', row[0], '编 号', row[1]))
                row[1] = new
            else:
                kind, name, value = line.split('\t')
                target = doc[{'T': 'title', 'F': 'frame'}[kind]][0]
                self.assertEqual(name, target['name'])
                target['value'] = value
        return doc, encode(doc)

    def plan(self, **options):
        args = dict(folder_path=str(self.src), output_folder=str(self.out), include_catalog=False)
        if not {'old_prefix', 'new_prefix', 'number_map'} & options.keys():
            args['number_map'] = {'A-1': 'X-1'}
        return renumber.caxa_renumber_drawing_set(**{**args, **options})

    def execute(self, **options):
        preview = self.plan(**options)
        self.assertEqual(preview['state'], 'preview', preview)
        self.assertFalse(self.writes or self.out.exists())
        return self.plan(preview_id=preview['preview_id'], **options)

    def assert_blocked(self, **options):
        result = self.plan(**options)
        self.assertEqual(result['state'], 'batch_blocked', result)
        self.assertNotIn('preview_id', result)
        self.assertFalse(self.writes or self.out.exists())
        return result

    def test_multilevel_prefix_and_separate_serial(self):
        self.put('子目录/顶层', sheet('TOP', 'A-2', 'A-1'))
        before = {p: p.read_bytes() for p in self.src.rglob('*.exb')}
        result = self.execute(old_prefix='A-', new_prefix='新-', naming='number', recursive=True)
        self.assertEqual(result['state'], 'renumber_verified', result)
        self.assertEqual((result['number_count'], result['reference_count'], result['changed_file_count']), (2, 3, 3))
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        top, asm = (json.loads((self.out/file).read_bytes()) for file in ['TOP.exb', '新-2.exb'])
        self.assertEqual([r[:2] for r in top['bom']['rows']], [['$1', '新-2'], ['$2', '新-1']])
        self.assertEqual(asm, sheet('新-2', '新-1', 'GB/T 123', ''))
        self.assertTrue(result['references_verified'])
        self.assertEqual(json.loads((self.out/'changes.json').read_bytes())['drawings'], result['drawings'])

    def test_empty_frame_unchanged_and_17_references_split(self):
        part = sheet('A-1')
        part['frame'][0]['value'] = ''
        self.put('零件', part)
        self.put('装配', sheet('A-2', *(['A-1']*17)))
        extra = self.put('未涉及', sheet('B'))
        result = self.execute()
        self.assertTrue(result['published'], result)
        self.assertEqual([n for bom, n in self.writes if bom], [16, 1])
        self.assertEqual(json.loads((self.out/self.part.name).read_bytes())['frame'], part['frame'])
        self.assertEqual(extra.read_bytes(), (self.out/extra.name).read_bytes())

    def test_title_only_assembly_preserves_identity(self):
        self.links.side_effect = [([1],), ([1],), ([2],)]
        result = self.execute(number_map={'A-2': 'X'})
        self.assertIn('row IDs', result['reason'])
        self.assertFalse(self.out.exists())

    def test_bad_rule_refused_before_inspection(self):
        for opts in [dict(number_map={}), dict(old_prefix='A'), dict(new_prefix='B'),
                     dict(old_prefix='A', new_prefix='a'), dict(number_map={'A': '=1+1'}),
                     dict(number_map={'A': 'B'}, old_prefix='A', new_prefix='B')]:
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.plan(**opts)
        self.read.assert_not_called()

    def test_collisions_missing_number_and_no_filename_inference(self):
        for mapping in [{'A-1': 'a-2'}, {'A-1': 'X', 'A-2': 'x'}, {'NOT-HERE': 'X'}]:
            self.assert_blocked(number_map=mapping)
        self.assert_blocked(old_prefix='a-', new_prefix='X-')
        self.put('重号', sheet('a-1'))
        self.assert_blocked()
        self.put('重号', sheet('B'))
        self.part.rename(self.src/'A-1.exb')
        self.put('A-1', sheet(''))
        result = self.assert_blocked(old_prefix='A-', new_prefix='B-')
        self.assertTrue(any('仅文件名' in msg for d in result['drawings'] for msg in d['issues']))

    def test_external_unresolved_or_new_target_reference(self):
        for code, remark in [('A-1', '外购'), ('a-1', ''), (' A-1', ''), ('A-3', ''), ('X-1', '')]:
            doc = sheet('A-2', code)
            doc['bom']['rows'][0][-1] = remark
            self.put('装配', doc)
            with self.subTest(code=code):
                self.assert_blocked(old_prefix='A-', new_prefix='X-')

    def test_no_ambiguous_columns_missing_rows_or_wrong_frame(self):
        for index, header in [(0, '未知'), (1, '未知'), (2, '序号'), (2, '图号'), (2, '编号')]:
            doc = sheet('A-2', 'A-1')
            doc['bom']['headers'][index] = header
            self.put('装配', doc)
            with self.subTest(index=index, header=header):
                self.assert_blocked()
        doc = sheet('A-2', 'A-1')
        doc['bom']['rows'][0] = None
        self.put('装配', doc)
        self.assert_blocked()
        doc = sheet('A-2', 'A-1')
        doc['frame'][0]['value'] = '不同'
        self.put('装配', doc)
        self.assert_blocked()

    def test_preview_bound_to_source_rules_scope_and_options(self):
        key = self.plan()['preview_id']
        for opts in [dict(number_map={'A-1': 'Y'}), dict(recursive=True), dict(naming='number')]:
            with self.assertRaisesRegex(ValueError, '重新预览'):
                self.plan(preview_id=key, **opts)
        self.put('新增', sheet('MORE'))
        with self.assertRaisesRegex(ValueError, '重新预览'):
            self.plan(preview_id=key)
        key = self.plan()['preview_id']
        self.put('装配', sheet('A-2', 'A-1', 'GB/T 2'))
        with self.assertRaisesRegex(ValueError, '重新预览'):
            self.plan(preview_id=key)
        self.assertFalse(self.writes or self.out.exists())

    def test_final_scan_rejects_changed_serial_even_after_good_save_receipt(self):
        def stale(data, fields=None, **kwargs):
            result, saved = self.crx(data, fields, **kwargs)
            if fields is None and result.get('bom') and result['bom']['rows'][0][1] == 'X-1':
                result['bom']['rows'][0][0] = '$9'
            return result, saved
        self.read.side_effect = stale
        result = self.execute()
        self.assertIn('Unexpected bom', result['reason'])
        self.assertFalse(self.out.exists())

    def test_unknown_write_never_retried(self):
        def lost(data, fields=None, **kwargs):
            if fields is not None:
                self.writes.append('lost')
                return dict(state='outcome_unknown', request_id='once'), None
            return self.crx(data)
        self.read.side_effect = lost
        result = self.execute()
        self.assertEqual((result['state'], result['request_id'], self.writes), ('outcome_unknown', 'once', ['lost']))
        self.assertFalse(self.out.exists())

    def test_catalog_or_print_failure_prevents_partial_publication(self):
        with patch.object(reports, '_node'), patch.object(reports, '_excel', side_effect=RuntimeError('no workbook')):
            self.assertEqual(self.execute(include_catalog=True)['phase'], 'catalog')
        self.writes.clear()
        with patch.object(plot_pdf, 'runtime_status', return_value=dict(available=True, executable='test')):
            result = self.execute(include_pdf=True)
        self.assertEqual(result['receipt']['request_id'], 'print-once')
        self.assertEqual(sum(c.kwargs.get('design') == 'plot_pdf_copy' for c in self.read.call_args_list), 1)
        self.assertFalse(self.out.exists() or list(self.out.parent.glob('.caxa-batch-*')))
