from importlib.util import find_spec
import io
import json
import math
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import ezdxf
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp import batch, delivery, exb_workflow as exb, native, native_drawing, part_series, sheets
from caxa_mcp.caxa_controller import CAXAController
from tests.test_drawing_set import snapshot
from tests.test_native_drawing import reopened
from tests.test_part_series import examples
from tests.test_reports import runtime_available


class DeliveryTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source, self.dest = self.root / '源图', self.root / '整理'
        self.source.mkdir()
        self.part = self.source / '样图.exb'
        self.part.write_bytes(b'EXB1')
        self.sheet = snapshot('ABC-1')
        self.sheet.update(frame=[], paper_count=1)

        def read(path, *args):
            return dict(self.sheet, revision=exb._revision(Path(path).read_bytes()))

        mock = patch.object(sheets, '_snapshot', side_effect=read)
        self.read = mock.start()
        self.addCleanup(mock.stop)

    def run_tool(self, key=None, **options):
        defaults = dict(folder_path=str(self.source), output_folder=str(self.dest), include_catalog=False)
        return delivery.caxa_prepare_delivery(**{**defaults, **options}, preview_id=key)

    def test_project_folder_layout_is_bound_to_preview_and_preserves_bytes(self):
        other = self.source/'总成二'/self.part.name
        other.parent.mkdir()
        other.write_bytes(b'EXB2')
        self.assertEqual(self.run_tool(recursive=True)['state'],'delivery_blocked')
        args = dict(recursive=True,organize='source')
        preview = self.run_tool(**args)
        self.assertFalse(self.dest.exists())
        result = self.run_tool(preview['preview_id'],**args)
        self.assertTrue(result['published'])
        self.assertEqual((self.dest/'总成二'/self.part.name).read_bytes(),b'EXB2')
        self.assertEqual((self.dest/self.part.name).read_bytes(),b'EXB1')

    def test_organize_by_kind(self):
        preview = self.run_tool(organize='kind')
        with self.assertRaisesRegex(ValueError,'Preview again'):
            self.run_tool(preview['preview_id'],organize='flat')
        self.run_tool(preview['preview_id'],organize='kind')
        self.assertEqual((self.dest/'零件'/self.part.name).read_bytes(),b'EXB1')

    def test_copy_schema_and_title_policy(self):
        options = dict(naming='number_name', required_fields=['number', 'name', 'material'])
        preview = self.run_tool(**options)
        self.assertEqual(preview['state'], 'preview')
        self.assertFalse(self.dest.exists())
        wrong = self.run_tool(**options, expected_template_id='wrong')
        self.assertIn('template_mismatch', wrong['drawings'][0]['blocked'])
        options['expected_template_id'] = preview['drawings'][0]['template_id']
        key = self.run_tool(**options)['preview_id']
        done = self.run_tool(key, **options)
        self.assertTrue(done['published'])
        self.assertEqual({p.name for p in self.dest.iterdir()}, {'ABC-1-支架.exb', 'changes.json'})
        self.assertEqual((self.dest/'ABC-1-支架.exb').read_bytes(), self.part.read_bytes())
        report = json.loads((self.dest/'changes.json').read_text('utf8'))
        self.assertEqual(report['drawings'][0]['output_revision'], exb._revision(b'EXB1'))
        self.assertEqual(report['naming'], 'number_name')
        with self.assertRaises(FileExistsError):
            self.run_tool(key, **options)

    def test_expected_values_block_or_bind_delivery_without_editing(self):
        opts = dict(expected_title_fields={'图纸编号': 'ABC-1'})
        key = self.run_tool(**opts)['preview_id']
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.run_tool(key, expected_title_fields={'材料': 'HT200'})
        with self.assertRaises(ValueError):
            self.run_tool(block_issues=['field_missing'])
        with self.assertRaises(ValueError):
            self.run_tool(source='series', profile_formats=['pdf'], profile_units='mm', **opts)
        blocked = self.run_tool(expected_title_fields={'材料': 'HT250'}, expected_frame_fields={'登记': ''})
        self.assertNotIn('preview_id', blocked)
        self.assertEqual(blocked['drawings'][0]['blocked'], ['field_differs', 'field_missing'])
        self.assertIn('HT200', blocked['drawings'][0]['field_problems'][0])
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.run_tool(key, **opts)['drawings'][0]['field_check'], 'matched')
        self.assertEqual(json.loads((self.dest/'changes.json').read_text('utf8'))['expected_fields'],
                         {'title': {'图纸编号': 'ABC-1'}})

    def test_duplicate_names_and_numbers_missing_fields_and_bad_read(self):
        extra = self.source / '另图.exb'
        extra.write_bytes(b'EXB2')
        bad = self.run_tool(naming='number', required_fields=['number'])
        self.assertEqual(bad['state'], 'delivery_blocked')
        for row in bad['drawings']:
            self.assertEqual(set(row['blocked']), {'duplicate_number', 'duplicate_output'})
        self.sheet['title'][0]['fields'][2]['value'] = '  '
        self.assertIn('missing_material', self.run_tool(required_fields=['material'])['drawings'][0]['blocked'])
        self.sheet['paper_count'] = 2
        self.assertEqual(self.run_tool(source='native_file')['state'], 'delivery_blocked')
        self.read.side_effect = ValueError('bad file')
        self.assertNotIn('preview_id', self.run_tool())
        self.assertFalse(self.dest.exists())

    def test_bom_policy_counts_and_unknown_rules(self):
        self.sheet.update(tables=snapshot('ABC-1', [['1', 'P11', '', '', '1', ''],
                                                   ['2', 'P12', '', '', '2', '']])['tables'])
        self.assertEqual(self.run_tool()['drawings'][0]['issue_counts']['unmatched'], 2)
        blocked = self.run_tool(block_issues=['unmatched'])
        self.assertEqual(blocked['drawings'][0]['blocked'], ['unmatched'])
        with self.assertRaisesRegex(ValueError, 'issue codes'):
            self.run_tool(block_issues=['not_a_rule'])

    def test_preview_binds_policy_output_and_source(self):
        key = self.run_tool()['preview_id']
        for changes in [dict(output_folder=str(self.root/'elsewhere')), dict(naming='number'),
                        dict(block_issues=['unmatched']), dict(include_catalog=True)]:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, 'Preview again'):
                self.run_tool(key, **changes)
        self.part.write_bytes(b'EXB2')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.run_tool(key)
        with self.assertRaisesRegex(ValueError, 'outside'):
            self.run_tool(output_folder=str(self.source/'out'))
        self.assertFalse(self.dest.exists())

    def test_staged_attachment_change_aborts_entire_set(self):
        def alter():
            path, = self.root.glob('.caxa-batch-*/index.xlsx')
            path.write_bytes(b'invalid')
        rows = [dict(file='a', source_revision=exb._revision(b'EXB1'), changes=[], output_name='part.exb')]
        result = batch._publish_set(self.dest, rows, {'a': (self.part, None, None)}, alter,
                                    attachments={'index.xlsx': b'original'}, report={})
        self.assertFalse(result['published'])
        self.assertIn('Staged attachment changed', result['reason'])
        self.assertFalse(list(self.root.glob('.caxa-batch-*')))
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.part.read_bytes(), b'EXB1')

    def test_invalid_attachment_path_not_written(self):
        for name in ['../file.pdf', 'NUL.xlsx', 'x.exe', 'changes.json']:
            rows = [dict(file='a', source_revision=exb._revision(b'EXB1'), changes=[], output_name='a.exb')]
            result = batch._publish_set(self.dest, rows, {'a': (self.part, None, None)}, lambda: None,
                                        attachments={name: b'not allowed'})
            self.assertFalse(result['published'])
            self.assertFalse(self.dest.exists())
        self.assertFalse((self.root/'file.pdf').exists())

    def make_series(self):
        row, _, expected = next(part_series._rows(examples()[:1], True))
        row.update(output_name=self.part.name, output_revision=exb._revision(self.part.read_bytes()),
                   changes=expected, source_revision=None, reopened_by_crx=True)
        self.manifest = self.source / 'changes.json'
        self.manifest.write_text(json.dumps(dict(operation='native_part_series', drawings=[row])), encoding='utf8')
        return [native_drawing._profile_entity(e) for e in expected]

    def test_offline_series_without_exb_decoding_or_host(self):
        self.make_series()
        args = dict(source='series', profile_formats=['dxf'], profile_units='mm')
        with patch.object(native, 'sheet_copy') as host:
            plan = self.run_tool(**args)
            result = self.run_tool(plan['preview_id'], **args)
            self.assertTrue(result['published'])
            self.read.assert_not_called()
            host.assert_not_called()
        self.assertEqual(len(ezdxf.readfile(self.dest/'样图.dxf').modelspace()), 10)
        self.assertEqual(result['attachments']['样图.dxf'], exb._revision((self.dest/'样图.dxf').read_bytes()))
        self.assertEqual(result['series_revision'], exb._revision(self.manifest.read_bytes()))

    def test_book_page_mapping_and_blocked_name_collision(self):
        self.make_series()
        args = dict(source='series', profile_formats=['pdf', 'pdf_book'], profile_units='mm')
        row = self.run_tool(**args)['drawings'][0]
        self.assertEqual(row['book_page'], 1)
        self.assertEqual(row['proofs'], ['样图.pdf', '轮廓合订.pdf'])
        new = self.source / '轮廓合订.exb'
        self.part.rename(new)
        self.part = new
        self.make_series()
        self.assertEqual(self.run_tool(**args)['state'], 'delivery_blocked')
        self.assertFalse(self.dest.exists())

    def test_unavailable_pdf_does_not_publish_partial_dxf_or_originals(self):
        self.make_series()
        args = dict(source='series', profile_formats=['dxf', 'pdf_book'], profile_units='mm')
        with patch.dict(os.environ, CAXA_REPORT_PYTHON='wrong/path'):
            plan = self.run_tool(**args)
            with self.assertRaisesRegex(ValueError, 'CAXA_REPORT_PYTHON'):
                self.run_tool(plan['preview_id'], **args)
        self.assertFalse(self.dest.exists())

    def test_pdf_readback_mixed_sheet_sizes_and_bookmarks(self):
        try:
            delivery._pdf_python()
        except ValueError:
            self.skipTest('optional local PDF runtime is missing')
        profiles = []
        for name, radius in [('小件一', 20), ('大件二', 115)]:
            profile = delivery._profile([dict(type='circle', center=[15, 20, 0], radius=radius)], True)
            profiles.append(dict(profile, name=name))
        self.assertEqual([p['page_mm'] for p in profiles], [[297, 210], [420, 297]])
        results = delivery._pdfs(profiles, ['pdf', 'pdf_book'])
        self.assertEqual(set(results), {'小件一.pdf', '大件二.pdf', '轮廓合订.pdf'})
        self.assertTrue(all(data.startswith(b'%PDF-') for data in results.values()))

    def test_bad_series_or_changed_manifest_never_publishes(self):
        args = dict(source='series', profile_formats=['dxf'], profile_units='mm')
        self.assertEqual(self.run_tool(**args)['state'], 'delivery_blocked')
        self.make_series()
        for update in [dict(source_revision='base'), dict(output_name='../other.exb'), dict(changes=[]),
                       dict(reopened_by_crx=False), dict(output_revision='wrong')]:
            self.make_series()
            data = json.loads(self.manifest.read_text('utf8'))
            data['drawings'][0].update(update)
            self.manifest.write_text(json.dumps(data), encoding='utf8')
            with self.subTest(update=update):
                self.assertEqual(self.run_tool(**args)['state'], 'delivery_blocked')
        self.make_series()
        key = self.run_tool(**args)['preview_id']
        self.manifest.write_bytes(self.manifest.read_bytes()+b' ')
        with self.assertRaisesRegex(ValueError, 'Preview again'):
            self.run_tool(key, **args)
        key = self.run_tool(**args)['preview_id']
        def change_during_export(entities):
            self.manifest.write_bytes(b'{}')
            return b'dxf'
        with patch.object(delivery, '_dxf', side_effect=change_during_export):
            result = self.run_tool(key, **args)
            self.assertFalse(result['published'])
            self.assertIn('manifest changed', result['reason'])
        self.assertFalse(self.dest.exists())

    def test_native_mismatch_and_unknown_receipt(self):
        entities = self.make_series()
        args = dict(source='native_file', profile_formats=['dxf'], profile_units='mm')
        with patch.object(native_drawing, 'caxa_inspect_native_profile') as read:
            read.return_value = dict(state='outcome_unknown', request_id='once')
            self.assertEqual(self.run_tool(**args)['request_id'], 'once')
            read.assert_called_once()
            read.return_value = dict(state='profile_read', entities=entities, has_sheet_content=True)
            self.assertEqual(self.run_tool(**args)['state'], 'delivery_blocked')
            read.return_value['has_sheet_content'] = False
            key = self.run_tool(**args)['preview_id']
            entities[0]['radius'] += 0.5
            self.assertEqual(self.run_tool(key, **args)['state'], 'delivery_blocked')
        self.assertFalse(self.dest.exists())

    def test_native_blank_header_not_an_assembly(self):
        sheet = dict(reopened(), title=[], frame=[], bom={'headers': ['序号'], 'rows': []})
        with patch.object(native, 'sheet_copy', return_value=(sheet, b'')):
            self.assertFalse(native_drawing.caxa_inspect_native_profile(str(self.part))['has_sheet_content'])
            sheet['bom']['rows'].append(['1'])
            self.assertTrue(native_drawing.caxa_inspect_native_profile(str(self.part))['has_sheet_content'])

    def test_xy_bounds_and_arc_crossing_zero(self):
        arc = dict(type='arc', center=[0., 0., 0.], radius=10., start_angle=315., sweep_angle=90.)
        profile = delivery._profile([arc], True)
        self.assertEqual(profile['page_mm'], [297, 210])
        self.assertAlmostEqual(profile['bounds'][2], 10.)
        self.assertAlmostEqual(profile['bounds'][0], math.sqrt(50.))
        doc = ezdxf.read(io.StringIO(delivery._dxf([arc]).decode('utf8')))
        self.assertEqual(doc.units, ezdxf.units.MM)
        self.assertAlmostEqual(doc.modelspace()[0].dxf.end_angle, 45.)
        for item in [dict(arc, sweep_angle=360), dict(arc, start_angle=None), dict(arc, radius=float('nan')),
                     dict(arc, center=[0, 0, 0.01]), dict(type='text'), dict(type='centerline'),
                     dict(type='line', start=[0, 0, 0], end=[0, 0, 0])]:
            with self.subTest(item=item), self.assertRaises(ValueError):
                delivery._profile([item], False)
        with self.assertRaisesRegex(ValueError, '1:1'):
            delivery._profile([dict(type='circle', center=[0, 0, 0], radius=200)], True)
        for options in [dict(source='offline', profile_units='mm'), dict(source='native_file'),
                        dict(source='series', profile_units='mm', required_fields=['number'])]:
            with self.assertRaises(ValueError):
                self.run_tool(profile_formats=['pdf'], **options)


class DeliveryStdioTests(IsolatedAsyncioTestCase):
    @skipUnless(os.name == 'nt' and runtime_available() and find_spec('ezexb'), 'requires Windows and workbook runtime')
    async def test_official_exb_through_mcp_and_excel_readback(self):
        sample = Path(CAXAController().caxa_path).parent.parent / 'Samples/RS250_R2/RS250-1.exb'
        if not sample.is_file():
            self.skipTest('requires CAXA RS250 sample')
        entry = Path(__file__).resolve().parents[1] / 'server.py'
        with TemporaryDirectory() as tmp:
            source, dest = Path(tmp)/'输入', Path(tmp)/'交付'
            source.mkdir()
            shutil.copyfile(sample, source/'机体.exb')
            server = StdioServerParameters(command=sys.executable, args=['-B', '-u', str(entry)], cwd=tmp)
            args = dict(folder_path=str(source), output_folder=str(dest), naming='number_name',
                        required_fields=['number', 'name', 'material'])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                for state in ('preview', 'delivery_verified'):
                    response = await session.call_tool('caxa_prepare_delivery', args)
                    self.assertFalse(response.isError, response.content[0].text[:300])
                    result = response.structuredContent or json.loads(response.content[0].text)
                    self.assertEqual(result['state'], state, result)
                    if state == 'preview':
                        args['preview_id'] = result['preview_id']
                        self.assertFalse(dest.exists())
            self.assertEqual((dest/'RS250-1-机体.exb').read_bytes(), sample.read_bytes())
            self.assertEqual((source/'机体.exb').read_bytes(), sample.read_bytes())
            with ZipFile(dest/'图纸目录.xlsx') as book:
                xml = ET.fromstring(book.read('xl/worksheets/sheet1.xml'))
                self.assertEqual(len(xml.findall('.//{*}row')), 2)
                self.assertFalse(xml.findall('.//{*}f'))
