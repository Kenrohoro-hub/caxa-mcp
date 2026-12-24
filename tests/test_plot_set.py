import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from caxa_mcp import native, plot_pdf, plot_set
from tests.test_plot_pdf import paper


class PlotSetTests(TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        self.src=self.root/'零件'
        self.src.mkdir()
        for n in ('10','2','1'):
            (self.src/f'X-{n}.exb').write_bytes(('3'+n).encode())
        self.calls=[]
        self.fail=None
        def sheet(data,*,design,before_plot=None):
            if design=='inspect_paper_copy':
                return paper(data),None
            key=uuid4().hex
            before_plot(key)
            self.calls.append(data)
            if self.fail and len(self.calls)==2:
                return dict(state=self.fail,request_id=key,submitted=False if self.fail=="failed" else True),None
            return dict(paper(data),request_id=key), b'plot'+data
        def verify(folder,rows,books,python):
            for i,book in enumerate(books):
                (folder/f'book-{i}.pdf').write_bytes(bytes(book['pages']))
            return [{'warnings':[]} for row in rows]
        for p in (patch.object(native,'sheet_copy',side_effect=sheet),patch.object(plot_pdf,'_verify',side_effect=verify),
                  patch.object(plot_pdf,'runtime_status',return_value=dict(available=True,executable='python'))):
            p.start();self.addCleanup(p.stop)

    def run_job(self,out='一',prev=None,execute=True):
        args=dict(folder_path=str(self.src),output_folder=str(self.root/out),previous_folder=str(self.root/prev) if prev else None)
        preview=plot_set.caxa_publish_plot_set(**args)
        if not execute or 'preview_id' not in preview:
            return preview
        return plot_set.caxa_publish_plot_set(**args,preview_id=preview['preview_id'])

    def test_incremental_missing_and_tampering(self):
        result=self.run_job()
        self.assertTrue(result['published'])
        self.assertEqual(self.calls,[b'31',b'32',b'310'])
        (self.root/'一'/'A3'/'X-1.pdf').unlink()
        (self.src/'X-2.exb').write_bytes(b'32new')
        result=self.run_job('二','一')
        self.assertEqual(self.calls[3:],[b'31',b'32new'])
        self.assertEqual(result['changed_pages'],[2])
        self.assertEqual((self.root/'二'/'本次变更图纸.pdf').read_bytes(),bytes([2]))
        self.assertEqual(self.run_job('三','二')['print_count'],0)
        (self.root/'二'/'A3'/'X-1.pdf').write_bytes(b'other')
        with self.assertRaises(ValueError):
            self.run_job('四','二')

    def test_rechecks_folder_scope_after_print_but_respects_explicit_selection(self):
        for explicit in (False, True):
            extra = self.src / ('extra-yes.exb' if explicit else 'extra-no.exb')
            args = dict(folder_path=str(self.src), output_folder=str(self.root / f'out-{explicit}'))
            if explicit:
                args['files'] = ['X-1.exb', 'X-2.exb', 'X-10.exb']
            preview = plot_set.caxa_publish_plot_set(**args)
            verify = plot_pdf._verify

            def add_drawing(*values):
                extra.write_bytes(b'new')
                return verify(*values)

            with patch.object(plot_pdf, '_verify', side_effect=add_drawing):
                if explicit:
                    self.assertTrue(plot_set.caxa_publish_plot_set(**args, preview_id=preview['preview_id'])['published'])
                else:
                    with self.assertRaisesRegex(ValueError, '图纸或上次清单'):
                        plot_set.caxa_publish_plot_set(**args, preview_id=preview['preview_id'])
                    self.assertFalse(Path(args['output_folder']).exists())

    def test_known_failure_can_resume(self):
        self.fail='failed'
        result=self.run_job()
        self.assertFalse(result['published'])
        self.assertFalse((self.root/'一').exists())
        self.assertEqual(result['completed_pages'],1)
        other=Path(result['checkpoint_folder'])/'9999.pdf'
        other.write_bytes(b'not-owned')
        result=self.run_job()
        self.assertTrue(result['published'])
        self.assertEqual(other.read_bytes(),b'not-owned')
        self.assertEqual(self.calls,[b'31',b'32',b'32',b'310'])

    def test_unknown_never_requeues(self):
        self.fail='outcome_unknown'
        self.run_job()
        with patch.object(native,'caxa_native_status',return_value={'state':'unknown_request'}) as status:
            result=self.run_job()
        self.assertEqual(result['state'],'receipt_required')
        status.assert_called_once_with(result['request_id'])
        self.assertEqual(len(self.calls),2)

    def test_visual_validation(self):
        for opts in ({'pages':[0]}, {'ignore_regions':[[0,0,1,1]]}, {'pages':[1,1]}):
            with self.assertRaises(ValueError):
                plot_set.caxa_review_pdf('a.pdf',**opts)

    def test_successful_original_receipt_survives_repreview_then_confirmation(self):
        self.fail='outcome_unknown'
        result=self.run_job()
        key=result['receipt']['request_id']
        scratch=self.root/('caxa-sheet-'+key)
        (scratch/'saved').mkdir(parents=True)
        src=scratch/f'plot-{key}.exb'; pdf=scratch/'saved'/'result.pdf'
        src.write_bytes(b'32');pdf.write_bytes(b'plot32')
        receipt=dict(paper(b'32'),request_id=key,document_path=str(src),pdf_path=str(pdf),driver='EXB To PDF.drv',
                     restored=True,output_mode='extents',mapping='fit')
        with patch.object(native.win32api,'GetTempPath',return_value=str(self.root)), \
                patch.object(native,'caxa_native_status',return_value=receipt) as status:
            done=self.run_job()
        self.assertEqual(status.call_count,2)
        self.assertTrue(done['published'])
        self.assertEqual(done['drawings'][1]['action'],'recover')
        self.assertEqual(self.calls,[b'31',b'32',b'310'])
        self.assertFalse(scratch.exists())

    def test_submitted_failure_is_never_retried(self):
        self.fail='outcome_unknown'
        result=self.run_job();key=result['receipt']['request_id']
        with patch.object(native,'caxa_native_status',return_value=dict(state='failed',request_id=key,submitted=True)):
            self.assertEqual(self.run_job()['state'],'receipt_required')
        self.assertEqual(len(self.calls),2)

    def test_other_file_is_not_removed(self):
        key=uuid4().hex;folder=self.root/('caxa-sheet-'+key);(folder/'saved').mkdir(parents=True)
        other=folder/'memo';other.write_bytes(b'keep')
        with patch.object(native.win32api,'GetTempPath',return_value=str(self.root)),self.assertRaises(ValueError):
            plot_set._release_native(dict(request_id=key),b'input',b'pdf')
        self.assertEqual(other.read_bytes(),b'keep')
