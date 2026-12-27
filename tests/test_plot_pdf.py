"""Batch planning, conflict handling, guarded picker receipts and real PDF readback."""
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from caxa_mcp import delivery, health, native, plot_pdf as plot, plot_picker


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

        def sheet(data, *, design, retain_plot=False):
            if design == 'inspect_paper_copy':
                return paper(data), None
            self.assertEqual(design, 'plot_pdf_copy')
            self.printed.append(data)
            return dict(paper(data), request_id=uuid4().hex), b'plot:' + data

        def verify(folder, rows, books, python):
            for i, book in enumerate(books):
                (folder/f'book-{i}.pdf').write_bytes(b'book' + bytes(book['pages']))

        self.sheet = self.mock(native, 'sheet_copy', side_effect=sheet)
        self.mock(plot, 'runtime_status', return_value=dict(available=True, executable='python.exe'))
        self.verify = self.mock(plot, '_verify', side_effect=verify)

    def mock(self, module, name, **kwargs):
        m = patch.object(module, name, **kwargs)
        self.addCleanup(m.stop)
        return m.start()

    def call(self, key=None, **args):
        return plot.caxa_batch_print_pdf(str(self.src), preview_id=key, **args)

    def test_delayed_ordinary_receipt_is_reused_without_new_print(self):
        data = b'3v'
        key = uuid4().hex
        with patch.object(native.win32api, 'GetTempPath', return_value=str(self.parent)):
            src, result = native._print_paths(key)
            result.parent.mkdir(parents=True)
            src.write_bytes(data)
            result.write_bytes(b'original-pdf')
            marker = native._print_marker(data)
            marker.write_bytes(native._print_marker_payload(123, key, False))
            receipt = dict(paper(data), pid=123, request_id=key, document_path=str(src), pdf_path=str(result),
                           driver='EXB To PDF.drv', restored=True, output_mode='extents', mapping='fit')
            with patch.object(native, 'caxa_native_status', return_value=receipt):
                preview = self.call()
                self.assertEqual(preview['state'], 'preview')
                report = self.call(preview['preview_id'])
            self.assertTrue(report['published'])
            self.assertEqual(set(self.printed), {b'3h', b'4h'})
            self.assertIn(b'original-pdf', [Path(p).read_bytes() for p in report['published_files']])
            self.assertFalse(marker.exists())

    def test_print_marker_blocks_unknown_after_host_restart_for_both_paths(self):
        data, key = b'3v', uuid4().hex
        with patch.object(native.win32api, 'GetTempPath', return_value=str(self.parent)):
            marker = native._print_marker(data)
            marker.write_bytes(native._print_marker_payload(123, key, True))
            unknown = dict(state='unknown_request', pid=456, request_id=key)
            with patch.object(native, 'caxa_native_status', return_value=unknown):
                self.assertEqual(self.call()['state'], 'receipt_required')
                self.assertFalse(native.pending_print(data)['recoverable'])
            with patch.object(native, 'caxa_native_status', return_value=dict(unknown, state='failed', pid=123,
                                                                                 submitted=False)):
                self.assertIsNone(native.pending_print(data))
            self.assertFalse(marker.exists())
            self.assertEqual(self.printed, [])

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
        self.assertEqual((root/'总图.pdf').read_bytes(), b'book' + bytes([1, 2, 3]))
        self.assertEqual((self.src/'乙.EXB').read_bytes(), b'4h')
        with self.assertRaises(FileExistsError):
            self.call(**options)
        self.assertEqual(len(self.printed), 3)

    def test_filter_ignores_unselected_conflict_and_preserves_both_orientations(self):
        existing = self.src/'PDF/A4/乙.pdf'
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b'user')
        opts = dict(files=['丙.exb', '乙.EXB', '甲.exb'], paper_sizes=['A3'], book_by_paper=True)
        plan = self.call(**opts)
        self.assertEqual((plan['scanned_count'], plan['file_count']), (3, 2))
        self.assertEqual([r['file'] for r in plan['skipped']], ['乙.EXB'])
        self.assertEqual([r['file'] for r in plan['drawings']], ['丙.exb', '甲.exb'])
        self.assertEqual(plan['books'][0]['pages'], [1, 2])
        done = self.call(plan['preview_id'], **opts)
        self.assertEqual(done['state'], 'batch_verified')
        self.assertEqual(len(done['published_files']), 3)
        self.assertEqual(self.printed, [b'3h', b'3v'])
        self.assertEqual(existing.read_bytes(), b'user')
        self.assertTrue((self.src/'PDF/A3/A3合订.pdf').exists())

    def test_flat_interleaved_books_and_conflicts(self):
        opts = dict(files=['甲.exb', '乙.EXB', '丙.exb'], book_name='总册.pdf',
                    book_by_paper=True, group_by_paper=False)
        plan = self.call(**opts)
        self.assertEqual([b['pages'] for b in plan['books']], [[1, 2, 3], [1, 3], [2]])
        with self.assertRaises(ValueError):
            self.call(**dict(opts, book_name='A3合订.PDF'))
        (self.src/'A3合订.exb').write_bytes(b'3h')
        with self.assertRaises(ValueError):
            self.call(book_by_paper=True)
        done = self.call(plan['preview_id'], **opts)
        self.assertEqual(len(done['published_files']), 6)
        self.assertEqual((self.src/'PDF/A3合订.pdf').read_bytes(), b'book'+bytes([1, 3]))
        self.assertEqual((self.src/'PDF/A4合订.pdf').read_bytes(), b'book'+bytes([2]))

    def test_no_match_invalid_filter_and_changed_excluded_files(self):
        for invalid in [[], ['A3', 'A3'], ['A5']]:
            with self.assertRaises(ValueError):
                self.call(paper_sizes=invalid)
        result = self.call(paper_sizes=['A2'], book_by_paper=True)
        self.assertEqual(result['reason'], 'no_matching_paper')
        self.assertNotIn('preview_id', result)
        self.assertEqual(len(result['skipped']), 3)
        key = self.call(paper_sizes=['A3'])['preview_id']
        for changes in [dict(paper_sizes=['A3', 'A0']), dict(paper_sizes=['A3'], book_by_paper=True)]:
            with self.assertRaises(ValueError):
                self.call(key, **changes)
        (self.src/'乙.EXB').write_bytes(b'4changedh')
        with self.assertRaises(ValueError):
            self.call(key, paper_sizes=['A3'])
        self.assertFalse(self.printed)
        self.assertFalse((self.src/'PDF').exists())

    def test_existing_book_and_skipped_source_change_stop_publication(self):
        target = self.src/'PDF/A3/A3合订.pdf'
        target.parent.mkdir(parents=True)
        target.write_bytes(b'user')
        with self.assertRaises(FileExistsError):
            self.call(book_by_paper=True)
        self.assertFalse(self.printed)
        self.verify.side_effect = lambda *_: (self.src/'乙.EXB').write_bytes(b'3newh')
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            self.call(self.call(paper_sizes=['A3'])['preview_id'], paper_sizes=['A3'])
        self.assertEqual(list((self.src/'PDF').rglob('*.pdf')), [target])
        self.assertEqual(target.read_bytes(), b'user')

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
        def uncertain(data, *, design, retain_plot=False):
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
    def test_runtime_fallback_pin_and_diagnostic_without_caxa(self):
        with (patch.dict(os.environ, CAXA_REPORT_PYTHON=''),
              patch.object(delivery, '_pdf_python', side_effect=ValueError),
              patch.object(plot, '_verify') as verify):
            result = plot.runtime_status()
            self.assertEqual(result['executable'], plot.sys.executable)
            verify.assert_called_once()
            os.environ['CAXA_REPORT_PYTHON'] = 'missing.exe'
            status = health.status({}, {'state': 'host_not_running'}, [])
            self.assertFalse(status['plot_pdf']['available'])
            self.assertIn('CAXA_REPORT_PYTHON', status['plot_pdf']['reason'])
            self.assertFalse(status['actions']['batch_print_pdf']['available'])
            verify.assert_called_once()
        with (patch.dict(os.environ, CAXA_REPORT_PYTHON=plot.sys.executable),
              patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'{"missing":["pypdfium2"]}'))):
            self.assertIn('pypdfium2', plot.runtime_status()['reason'])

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

    def test_pulse_requires_crx_child_and_caxa_owner_chain(self):
        with TemporaryDirectory() as temp:
            work = Path(temp).resolve()
            staged, result = work / 'plot-test.exb', work / 'saved' / 'result.pdf'
            result.parent.mkdir()
            state = [staged.with_suffix('.pdf').name]
            with (patch.object(plot_picker.ctypes.windll.user32, 'GetLastActivePopup', return_value=12),
                  patch.object(plot_picker.gui, 'IsWindow', return_value=True),
                  patch.object(plot_picker.gui, 'IsWindowVisible', return_value=True),
                  patch.object(plot_picker.gui, 'IsWindowEnabled', side_effect=lambda x: x == 12),
                  patch.object(plot_picker.gui, 'IsChild', return_value=True),
                  patch.object(plot_picker.gui, 'GetWindow', return_value=42) as owner,
                  patch.object(plot_picker.gui, 'GetParent', return_value=43),
                  patch.object(plot_picker, '_active_mdi_child', return_value=(43,44)),
                  patch.object(plot_picker, '_is_pulse', return_value=True) as identity,
                  patch.object(plot_picker, '_filename', return_value=14),
                  patch.object(plot_picker, '_safe_class', return_value=''),
                  patch.object(plot_picker, '_text', side_effect=lambda _: state[0]),
                  patch.object(plot_picker.process, 'GetWindowThreadProcessId', side_effect=lambda h: (1, 3 if h != 12 else 9)),
                  patch.object(plot_picker.gui, 'SendMessageTimeout', side_effect=lambda *a: state.__setitem__(0, a[3])),
                  patch.object(plot_picker.gui, 'PostMessage') as post):
                self.assertFalse(plot_picker.accept(3, 42, staged, result))
                self.assertFalse(plot_picker.accept(3, 42, staged, result, expected_child=999))
                owner.return_value = 0
                self.assertFalse(plot_picker.accept(3, 42, staged, result, expected_child=44))
                owner.return_value = 42
                identity.return_value = False
                self.assertFalse(plot_picker.accept(3, 42, staged, result, expected_child=44))
                identity.return_value = True
                state[0] += '.exe'
                self.assertFalse(plot_picker.accept(3, 42, staged, result, expected_child=44))
                state[0] = staged.with_suffix('.pdf').name
                post.assert_not_called()
                self.assertTrue(plot_picker.accept(3, 42, staged, result, expected_child=44))
                post.assert_called_once()

    def test_picker_matches_mdi_path_when_frame_caption_is_elided(self):
        staged = Path(r'C:\very\long\temporary\plot-abc.exb')
        with (patch.object(plot_picker, '_filename', return_value=None) as filename,
              patch.object(plot_picker.ctypes.windll.user32, 'GetLastActivePopup', return_value=12),
              patch.object(plot_picker.gui, 'IsWindow', return_value=True),
              patch.object(plot_picker.gui, 'IsWindowVisible', return_value=True),
              patch.object(plot_picker.gui, 'IsWindowEnabled', side_effect=lambda h: h == 12),
              patch.object(plot_picker.gui, 'GetWindow', return_value=42),
              patch.object(plot_picker.gui, 'GetWindowText', side_effect=lambda h: str(staged) if h == 44 else '无标题...'),
              patch.object(plot_picker.gui, 'FindWindowEx', return_value=43),
              patch.object(plot_picker.ctypes.windll.user32, 'SendMessageW', return_value=44),
              patch.object(plot_picker.gui, 'GetParent', return_value=43),
              patch.object(plot_picker.process, 'GetWindowThreadProcessId', return_value=(1, 3))):
            self.assertFalse(plot_picker.accept(3, 42, staged, staged.parent / 'saved/result.pdf'))
            filename.assert_called_once()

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

    def test_native_filename_edit_inside_modern_file_save_dialog(self):
        gui = plot_picker.gui
        classes = {1: '#32770', 2: 'ComboBox', 3: 'FloatNotifySink', 4: 'Edit'}
        parents = {4: 2, 2: 3, 3: 0}
        ids = {4: 1001, 2: 0, 3: 0}
        with (patch.object(gui, 'GetClassName', side_effect=classes.__getitem__),
              patch.object(gui, 'GetWindowText', return_value='另存为'),
              patch.object(gui, 'IsWindowVisible', return_value=True),
              patch.object(gui, 'IsWindowEnabled', return_value=True),
              patch.object(gui, 'GetParent', side_effect=parents.__getitem__),
              patch.object(gui, 'GetDlgCtrlID', side_effect=ids.__getitem__),
              patch.object(gui, 'EnumChildWindows', side_effect=lambda h, fn, arg: fn(4, arg)),
              patch.object(plot_picker.process, 'GetWindowThreadProcessId', return_value=(1, 22))):
            self.assertEqual(plot_picker._filename(1, 22, 'plot-abc.pdf'), 4)

    def test_transitive_owner_chain_stays_in_same_process(self):
        with (patch.object(plot_picker.gui, 'IsWindow', return_value=True),
              patch.object(plot_picker.gui, 'GetWindow', side_effect=lambda h, _flag: {12: 13, 13: 42}[h]),
              patch.object(plot_picker.process, 'GetWindowThreadProcessId', return_value=(1, 22))):
            self.assertTrue(plot_picker._is_owned_by(12, 42, 22))
        with (patch.object(plot_picker.gui, 'IsWindow', return_value=True),
              patch.object(plot_picker.gui, 'GetWindow', return_value=42),
              patch.object(plot_picker.process, 'GetWindowThreadProcessId', side_effect=[(1, 22), (1, 23)])):
            self.assertFalse(plot_picker._is_owned_by(12, 42, 22))

    def test_modern_combobox_receives_en_change_before_confirmation(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            staged = folder / 'plot-abc.exb'
            staged.write_bytes(b'EXB')
            result = folder / 'saved' / 'result.pdf'
            result.parent.mkdir()
            expected = staged.with_suffix('.pdf').name
            with (patch.object(plot_picker.ctypes.windll.user32, 'GetLastActivePopup', return_value=12),
                  patch.object(plot_picker.gui, 'IsWindow', return_value=True),
                  patch.object(plot_picker.gui, 'IsWindowVisible', return_value=True),
                  patch.object(plot_picker.gui, 'IsWindowEnabled', side_effect=lambda h: h == 12),
                  patch.object(plot_picker, '_is_owned_by', return_value=True),
                  patch.object(plot_picker.process, 'GetWindowThreadProcessId', return_value=(1, 22)),
                  patch.object(plot_picker, '_active_mdi_child', return_value=(43, 44)),
                  patch.object(plot_picker.gui, 'GetParent', side_effect=lambda h: 43 if h == 44 else (45 if h == 46 else 0)),
                  patch.object(plot_picker.gui, 'GetClassName', return_value='ComboBox'),
                  patch.object(plot_picker.gui, 'GetDlgCtrlID', return_value=1001),
                  patch.object(plot_picker.gui, 'IsChild', return_value=True),
                  patch.object(plot_picker, '_filename', return_value=46) as filename,
                  patch.object(plot_picker, '_text', side_effect=[staged.stem, str(result), str(result)]),
                  patch.object(plot_picker.gui, 'SendMessageTimeout', return_value=1) as send,
                  patch.object(plot_picker.gui, 'PostMessage') as post):
                self.assertTrue(plot_picker.accept(22, 42, staged, result))
                filename.assert_called_once_with(12, 22, expected)
                self.assertTrue(any(call.args[1] == plot_picker.con.WM_COMMAND and
                                    call.args[2] == ((plot_picker._EN_CHANGE << 16) | 1001) and
                                    call.args[3] == 46 for call in send.call_args_list))
                post.assert_called_once_with(12, plot_picker.con.WM_COMMAND, plot_picker.con.IDOK, 0)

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
        runtime = plot.runtime_status()
        if not runtime['available']:
            self.skipTest('Optional PDF runtime unavailable')
        python = runtime['executable']
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            cmd = [python, '-I', '-B', '-c', '''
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
                plot._verify(folder, rows, [], python)
            (folder/'1.pdf').replace(folder/'0.pdf')
            with self.assertRaisesRegex(ValueError, 'EXB To PDF'):
                plot._verify(folder, rows, [], python)
            (folder/'2.pdf').replace(folder/'0.pdf')
            with self.assertRaisesRegex(ValueError, 'expected'):
                plot._verify(folder, [dict(rows[0], paper_mm=[297, 210])], [], python)
            with self.assertRaisesRegex(ValueError, 'Invalid book page'):
                plot._verify(folder, rows, [{'pages': [0]}], python)
            plot._verify(folder, rows, [{'pages': [1]}, {'pages': [1]}], python)
            self.assertTrue(all((folder/f'book-{i}.pdf').is_file() for i in range(2)))

class ReceiptTests(TestCase):
    def test_print_window_preflight(self):
        with patch('caxa_mcp.caxa_controller.CAXAController') as controller, patch.object(plot_picker,'gui') as gui, \
                patch.object(plot_picker.ctypes,'windll') as dll:
            controller.return_value.find_main_window.return_value=11
            gui.IsWindowEnabled.return_value=True
            dll.user32.GetLastActivePopup.return_value=11
            gui.SendMessageTimeout.return_value=(1,22)
            gui.GetWindowText.return_value='test.exb*'
            self.assertEqual(native.print_blocker(1)[0],'print_document_unsaved')
            gui.GetWindowText.return_value='test.exb'
            self.assertIsNone(native.print_blocker(1))
            gui.SendMessageTimeout.return_value=(1,0)
            self.assertEqual(native.print_blocker(1)[0],'print_document_missing')
            gui.IsWindowEnabled.return_value=False
            self.assertEqual(native.print_blocker(1)[0],'print_dialog_active')

    def test_unsaved_before_checkpoint(self):
        ready=dict(state='ready',pid=1,capabilities=['plot_pdf_copy','plot_original_guard','plot_recovery_v2'])
        with patch.object(native,'caxa_native_status',return_value=ready), patch.object(native,'pending_print',return_value=None), \
                patch.object(native,'print_blocker',return_value=('print_document_unsaved','未保存')), \
                patch.object(native,'_submit') as submit:
            result,_=native.sheet_copy(b'3h',design='plot_pdf_copy',before_plot=lambda key:self.fail(key))
            self.assertFalse(result['submitted'])
            self.assertEqual(result['reason'],'print_document_unsaved')
            submit.assert_not_called()

    @patch.object(native, 'print_blocker', return_value=None)
    def test_ordinary_plot_requires_guard_and_does_not_repeat_unknown(self, blocker):
        ready=dict(state='ready',pid=1,capabilities=['plot_pdf_copy'])
        with TemporaryDirectory() as tmp,patch.object(native.win32api,'GetTempPath',return_value=tmp), \
                patch.object(native,'caxa_native_status',side_effect=lambda key=None:ready if not key else dict(state='unknown_request',request_id=key)), \
                patch.object(native,'_submit',return_value=dict(state='outcome_unknown')) as submit:
            result,_=native.sheet_copy(b'sample',design='plot_pdf_copy')
            self.assertEqual(result['required'],'plot_original_guard')
            submit.assert_not_called()
            ready['capabilities'].extend(('plot_original_guard','plot_recovery_v2'))
            result,_=native.sheet_copy(b'sample',design='plot_pdf_copy')
            retry,_=native.sheet_copy(b'sample',design='plot_pdf_copy')
            self.assertEqual(retry['state'],'receipt_required')
            self.assertEqual(retry['request_id'],result['request_id'])
            submit.assert_called_once()
            blocker.assert_called_once_with(1)

    @patch.object(native, 'print_blocker', return_value=None)
    def test_native_material_survives_until_checkpoint(self, blocker):
        ready=dict(state='ready',pid=1,capabilities=['plot_pdf_copy','plot_original_guard','plot_recovery_v2'])
        def completed(host,key,*a,**kw):
            folder=Path(tmp).resolve()/('caxa-sheet-'+key)
            pdf=folder/'saved'/'result.pdf';pdf.parent.mkdir();pdf.write_bytes(b'plot')
            return dict(paper(b'3h'),request_id=key,document_path=str(folder/f'plot-{key}.exb'),pdf_path=str(pdf),
                        driver='EXB To PDF.drv',restored=True,output_mode='extents',mapping='fit')
        with TemporaryDirectory() as tmp, patch.object(native.win32api,'GetTempPath',return_value=tmp), \
                patch.object(native,'caxa_native_status',return_value=ready),patch.object(native,'_submit',side_effect=completed):
            receipt,data=native.sheet_copy(b'3h',design='plot_pdf_copy',before_plot=lambda k:None)
            self.assertEqual(data,b'plot')
            self.assertEqual((Path(tmp)/('caxa-sheet-'+receipt['request_id'])/'saved/result.pdf').read_bytes(),data)

    def test_release_native_removes_matching_ordinary_marker(self):
        from caxa_mcp import plot_set
        key = uuid4().hex
        original, pdf = b'3h', b'plot'
        row = {'request_id': key}
        with TemporaryDirectory() as tmp, patch.object(native.win32api, 'GetTempPath', return_value=tmp):
            folder = Path(tmp) / ('caxa-sheet-' + key)
            source = folder / ('plot-' + key + '.exb')
            result = folder / 'saved/result.pdf'
            result.parent.mkdir(parents=True)
            source.write_bytes(original)
            result.write_bytes(pdf)
            marker = native._print_marker(original)
            marker.write_bytes(key.encode('ascii'))
            plot_set._release_native(row, original, pdf)
            self.assertFalse(folder.exists())
            self.assertFalse(marker.exists())

    def test_real_color_change_and_blank_gray(self):
        from caxa_mcp import plot_set
        runtime=plot.runtime_status()
        if not runtime['available']:self.skipTest('Optional PDF runtime unavailable')
        with TemporaryDirectory() as tmp:
            folder=Path(tmp).resolve()
            subprocess.run([runtime['executable'],'-I','-B','-c', '''
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject,NameObject
for i,op in enumerate((b'0.95 g 0 0 595 841 re f',b'1 0 0 RG',b'0 1 0 RG')):
 w=PdfWriter();p=w.add_blank_page(width=595,height=841)
 s=DecodedStreamObject();s.set_data(op if not i else b'10 10 570 820 re S '+op+b' 5 w 30 30 200 300 re S')
 p[NameObject('/Contents')]=w._add_object(s);w.add_metadata({'/Producer':'EXB To PDF'});w.write(str(i)+'.pdf')
'''],cwd=tmp,check=True,timeout=20)
            with self.assertRaisesRegex(ValueError,'blank'):
                plot._verify(folder,[dict(file='gray',paper_mm=[210,297])],[],runtime['executable'])
            r=plot_set.caxa_review_pdf(str(folder/'1.pdf'),str(folder/'2.pdf'))['pages'][0]
            self.assertEqual(r['mode'],'overlay');self.assertGreater(r['color_changed_pixels'],0)
