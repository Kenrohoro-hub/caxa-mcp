"""Batch planning, conflict handling, guarded picker receipts and real PDF readback."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from caxa_mcp import delivery, native, plot_pdf as plot, plot_picker


def paper(data):
    code = 6030 if data.startswith(b'3') else 6040
    size = [420, 297] if code == 6030 else [297, 210]
    vertical = data.endswith(b'v')
    return dict(state='sheet_read', paper_count=1, longer=0, paper_code=code,
                direction=6110 if vertical else 6100, paper_mm=size[::-1] if vertical else size)


class BatchPlotTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name).resolve()
        self.src = self.parent / '图纸'
        self.src.mkdir()
        for name, content in [('甲.exb', b'3v'), ('乙.EXB', b'4h'), ('丙.exb', b'3h')]:
            (self.src / name).write_bytes(content)
        self.printed = []

        def sheet(data, *, design):
            if design == 'inspect_paper_copy':
                return paper(data), None
            self.assertEqual(design, 'plot_pdf_copy')
            self.printed.append(data)
            return dict(paper(data), request_id=uuid4().hex), b'plot:' + data

        def verify(folder, rows, book):
            if book:
                (folder/'book.pdf').write_bytes(b'book')

        self.sheet = self.mock(native, 'sheet_copy', side_effect=sheet)
        self.mock(plot, 'runtime_available', return_value=True)
        self.verify = self.mock(plot, '_verify', side_effect=verify)

    def mock(self, module, name, **kwargs):
        m = patch.object(module, name, **kwargs)
        self.addCleanup(m.stop)
        return m.start()

    def call(self, key=None, **args):
        return plot.caxa_batch_print_pdf(str(self.src), preview_id=key, **args)

    def test_preview_and_group_both_orientations_together(self):
        options = dict(book_name='总图.pdf')
        plan = self.call(**options)
        self.assertEqual(plan['paper_counts'], {'A3': 2, 'A4': 1})
        self.assertEqual((plan['output_graphics'], plan['mapping']), ('极限图形', '自动填满'))
        root = self.src/'PDF'
        self.assertFalse(root.exists())
        self.assertFalse(self.printed)
        result = self.call(plan['preview_id'], **options)
        self.assertEqual(result['state'], 'batch_verified')
        self.assertEqual((root/'A3/甲.pdf').read_bytes(), b'plot:3v')
        self.assertEqual((root/'A3/丙.pdf').read_bytes(), b'plot:3h')
        self.assertEqual((root/'A4/乙.pdf').read_bytes(), b'plot:4h')
        self.assertEqual((root/'总图.pdf').read_bytes(), b'book')
        self.assertEqual((self.src/'乙.EXB').read_bytes(), b'4h')
        with self.assertRaises(FileExistsError):
            self.call(**options)
        self.assertEqual(len(self.printed), 3)

    def test_flat_selection_and_user_order(self):
        dest = self.parent/'其它目录'/'PDF'
        sub = self.src/'子目录'
        sub.mkdir()
        (sub/'一.exb').write_bytes(b'4v')
        options = dict(output_folder=str(dest), recursive=True, files=['子目录/一.exb', '甲.exb'], group_by_paper=False)
        plan = self.call(**options)
        self.assertEqual([r['paper_mm'] for r in plan['drawings']], [[210, 297], [297, 420]])
        self.assertFalse(dest.parent.exists())
        self.call(plan['preview_id'], **options)
        self.assertEqual(self.printed, [b'4v', b'3v'])
        self.assertEqual(set(dest.iterdir()), {dest/'一.pdf', dest/'甲.pdf'})

    def test_preview_binds_options_order_output_and_bytes(self):
        key = self.call()['preview_id']
        for option in [dict(group_by_paper=False), dict(output_folder=str(self.parent/'other')),
                       dict(files=['甲.exb', '丙.exb', '乙.EXB']), dict(book_name='合订.pdf')]:
            with self.assertRaises(ValueError):
                self.call(key, **option)
        (self.src/'甲.exb').write_bytes(b'3changedv')
        with self.assertRaises(ValueError):
            self.call(key)
        self.assertFalse(self.printed)

    def test_conflicts_and_invalid_paths(self):
        (self.src/'sub').mkdir()
        (self.src/'sub/甲.exb').write_bytes(b'3h')
        for option in [dict(files=[]), dict(files=['甲.exb', '甲.exb']), dict(files=['../甲.exb']),
                       dict(recursive=True), dict(output_folder='relative'), dict(book_name='x/1.pdf'),
                       dict(book_name='CON.pdf'), dict(book_name='甲.PDF', group_by_paper=False)]:
            with self.assertRaises(ValueError, msg=str(option)):
                self.call(**option)
        self.assertFalse(self.printed)

    def test_unavailable_and_unconfirmed_receipts_stop(self):
        self.sheet.side_effect = lambda *a, **kw: ({'state': 'not_started', 'reason': 'plugin_update_required'}, None)
        result = self.call()
        self.assertNotIn('preview_id', result)
        self.assertFalse(result['published'])

    def test_unknown_outcome_is_not_resent_or_published(self):
        key = self.call()['preview_id']
        real = self.sheet.side_effect
        def uncertain(data, *, design):
            if design == 'plot_pdf_copy' and self.printed:
                self.printed.append(data)
                return {'state': 'outcome_unknown', 'request_id': 'pending'}, None
            return real(data, design=design)
        self.sheet.side_effect = uncertain
        result = self.call(key)
        self.assertEqual(result['receipt']['request_id'], 'pending')
        self.assertEqual(len(self.printed), 2)
        self.assertFalse((self.src/'PDF').exists())

    def test_source_or_destination_changes_during_verification(self):
        key = self.call()['preview_id']
        self.verify.side_effect = lambda *_: (self.src/'甲.exb').write_bytes(b'new')
        with self.assertRaises(ValueError):
            self.call(key)
        self.assertFalse((self.src/'PDF').exists())
        dest = self.src/'PDF/A3/丙.pdf'
        dest.parent.mkdir(parents=True)
        self.verify.side_effect = lambda *_: dest.write_bytes(b'user')
        with self.assertRaises(FileExistsError):
            self.call(self.call()['preview_id'])
        self.assertEqual(dest.read_bytes(), b'user')
        self.assertEqual(list((self.src/'PDF').rglob('*.pdf')), [dest])

    def test_reject_conflicting_dimensions_and_multi_sheet(self):
        for options in (dict(direction=6100), dict(paper_count=2), dict(longer=1), dict(paper_code=6090),
                        dict(paper_mm=[210, 297]), dict(paper_mm=[297, float('nan')])):
            with self.assertRaises(ValueError):
                plot._paper(dict(paper(b'3v'), **options))

    def test_partial_publish_lists_only_completed_new_files(self):
        publish = plot.exb._publish
        def fail_second(data, target, guard):
            if len(list((self.src/'PDF').rglob('*.pdf'))):
                raise OSError('unavailable')
            publish(data, target, guard)
        self.mock(plot.exb, '_publish', side_effect=fail_second)
        result = self.call(self.call()['preview_id'])
        self.assertEqual(result['state'], 'partial_publication')
        self.assertEqual(result['published_files'], [result['drawings'][0]['output_path']])


class DriverTests(TestCase):
    def test_owner_and_filename_must_match(self):
        with (patch.object(plot_picker, '_filename') as filename,
              patch.object(plot_picker.ctypes.windll.user32, 'GetLastActivePopup', return_value=12),
              patch.object(plot_picker.gui, 'IsWindow', return_value=True),
              patch.object(plot_picker.gui, 'IsWindowVisible', return_value=True),
              patch.object(plot_picker.gui, 'IsWindowEnabled', side_effect=lambda h: h == 12),
              patch.object(plot_picker.gui, 'GetWindow', return_value=42),
              patch.object(plot_picker.gui, 'GetWindowText', return_value='Other document'),
              patch.object(plot_picker.process, 'GetWindowThreadProcessId', return_value=(1, 3)),
              patch.object(plot_picker.gui, 'PostMessage') as post):
            self.assertFalse(plot_picker.accept(3, 42, Path('owned.exb'), Path('result.pdf')))
            filename.assert_not_called()
            post.assert_not_called()

    def test_native_filename_edit_inside_comboboxex(self):
        gui = plot_picker.gui
        with (patch.object(gui, 'GetClassName', side_effect={1: '#32770', 2: 'ComboBoxEx32', 3: 'ComboBox', 4: 'Edit'}.__getitem__),
              patch.object(gui, 'GetWindowText', return_value='另存为'),
              patch.object(gui, 'IsWindowVisible', return_value=True),
              patch.object(gui, 'IsWindowEnabled', return_value=True),
              patch.object(gui, 'GetParent', side_effect=lambda h: h-1),
              patch.object(gui, 'GetDlgCtrlID', side_effect={4: 1001, 3: 0, 2: 1148}.__getitem__),
              patch.object(gui, 'EnumChildWindows', side_effect=lambda h, fn, arg: fn(4, arg)),
              patch.object(plot_picker.process, 'GetWindowThreadProcessId', return_value=(1, 22))):
            self.assertEqual(plot_picker._filename(1, 22), 4)
            self.assertIsNone(plot_picker._filename(1, 23))

    def test_timeout_does_not_confirm_or_resubmit(self):
        with (patch.object(native, '_exchange', return_value={'state': 'running'}) as exchange,
              patch.object(native.time, 'monotonic', side_effect=[0, 56])):
            r = native._submit({'state': 'host_found', 'pid': 3}, uuid4().hex, 'plot_pdf_copy')
            self.assertEqual(r['state'], 'outcome_unknown')
            self.assertEqual([c.args[1] for c in exchange.call_args_list], ['plot_pdf_copy', 'cancel_queued'])

    def test_one_picker_confirmation_even_if_status_poll_fails(self):
        running = {'state': 'running', 'pdf_owner': 123}
        with (patch.object(native, '_exchange', side_effect=[running, native.PipeFailure('timeout'), running,
                                                            {'state': 'sheet_read'}]) as exchange,
              patch.object(native.time, 'sleep'), patch.object(plot_picker, 'accept', return_value=True) as accept):
            r = native._submit({'state': 'host_found', 'pid': 3}, uuid4().hex, 'plot_pdf_copy')
            self.assertEqual(r['state'], 'sheet_read')
            accept.assert_called_once()
            self.assertEqual([call.args[1] for call in exchange.call_args_list], ['plot_pdf_copy', 'status', 'status', 'status'])

    def test_real_pdf_readback_rejects_blank_wrong_producer_and_wrong_size(self):
        if not plot.runtime_available():
            self.skipTest('Optional PDF runtime unavailable')
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            cmd = [str(delivery._pdf_python()), '-I', '-B', '-c', '''
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject
for i in range(3):
    w = PdfWriter()
    p = w.add_blank_page(width=595, height=841)
    if i != 0:
        stream = DecodedStreamObject(); stream.set_data(b'20 20 300 500 re S')
        p[NameObject('/Contents')] = w._add_object(stream)
    w.add_metadata({'/Producer': 'EXB To PDF' if i != 1 else 'other'})
    w.write(str(i)+'.pdf')
''']
            subprocess.run(cmd, cwd=folder, check=True, timeout=15)
            rows = [dict(paper_mm=[210, 297], file='样图')]
            with self.assertRaisesRegex(ValueError, 'blank'):
                plot._verify(folder, rows, False)
            (folder/'1.pdf').replace(folder/'0.pdf')
            with self.assertRaisesRegex(ValueError, 'EXB To PDF'):
                plot._verify(folder, rows, False)
            (folder/'2.pdf').replace(folder/'0.pdf')
            with self.assertRaisesRegex(ValueError, 'expected'):
                plot._verify(folder, [dict(rows[0], paper_mm=[297, 210])], False)
            plot._verify(folder, rows, True)
            self.assertTrue((folder/'book.pdf').is_file())
