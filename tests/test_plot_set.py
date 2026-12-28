import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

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

    def test_pause_resume_and_limit_confirmation(self):
        args=dict(folder_path=str(self.src),output_folder=str(self.root/'一'),max_prints=1)
        publish=plot_set.caxa_publish_plot_set
        for invalid in (0,129,True,1.5):
            with self.assertRaises(ValueError):
                publish(**dict(args,max_prints=invalid))
        preview=publish(**args)
        with self.assertRaisesRegex(ValueError,'预览已过期'):
            publish(**dict(args,max_prints=2),preview_id=preview['preview_id'])
        self.assertFalse(self.calls)
        paused=publish(**args,preview_id=preview['preview_id'])
        self.assertEqual((paused['state'],paused['printed_this_run'],paused['remaining_prints']),('paused',1,2))
        self.assertFalse(paused['published'])
        self.assertFalse((self.root/'一').exists())
        self.assertEqual(paused['next_file'],'X-2.exb')
        with patch.object(native,'caxa_native_status',side_effect=AssertionError), \
                patch.object(plot_set,'_desktop_operation',side_effect=AssertionError):
            progress=plot_set.plot_progress(args['output_folder'])
        self.assertEqual(progress['checkpoint_pages'],[1])
        self.assertFalse(progress['pending'])
        args['max_prints']=2
        preview=publish(**args)
        self.assertEqual(preview['print_count'],2)
        done=publish(**args,preview_id=preview['preview_id'])
        self.assertEqual((done['state'],done['printed_this_run'],done['completed_pages']),('batch_verified',2,3))
        self.assertEqual(self.calls,[b'31',b'32',b'310'])
        self.assertFalse(Path(paused['checkpoint_folder']).exists())
        progress=plot_set.plot_progress(args['output_folder'])
        self.assertEqual((progress['state'],progress['page_count']),('manifest_found',3))
        self.assertFalse(progress['pdfs_verified'])

    def test_second_mcp_client_requests_pause_without_waiting_for_printer(self):
        output = self.root/'一'
        args = dict(folder_path=str(self.src),output_folder=str(output))
        original = native.sheet_copy.side_effect

        async def request(key):
            server = Path(__file__).resolve().parents[1]/'server.py'
            endpoint = StdioServerParameters(command=sys.executable,args=['-B','-X','utf8',str(server)])
            async with stdio_client(endpoint) as streams, ClientSession(*streams) as client:
                await client.initialize()
                status = await client.call_tool('caxa_status',{'plot_output_folder':str(output)})
                self.assertFalse(status.isError)
                pending = status.structuredContent['plot_progress']['pending']
                self.assertEqual(pending,[dict(page=1,request_id=key)])
                for folder, state in ((self.root, 'page_not_active'), (self.src, 'pause_requested')):
                    response = await client.call_tool('caxa_publish_plot_set',
                        dict(args,folder_path=str(folder),pause_after_request_id=key))
                    self.assertFalse(response.isError, response.content[0].text[:300])
                    result = response.structuredContent or json.loads(response.content[0].text)
                    self.assertEqual(result['state'],state)

        def during_print(data, **kw):
            receipt, pdf = original(data, **kw)
            if kw['design']=='plot_pdf_copy' and len(self.calls)==1:
                asyncio.run(asyncio.wait_for(request(receipt['request_id']),timeout=25))
            return receipt, pdf

        native.sheet_copy.side_effect = during_print
        paused = self.run_job()
        self.assertEqual(paused['state'],'paused')
        self.assertEqual((paused['completed_pages'],paused['remaining_prints'],paused['next_file']),(1,2,'X-2.exb'))
        self.assertFalse(output.exists())
        self.assertEqual(plot_set.plot_progress(str(output))['checkpoint_pages'],[1])
        key = paused['pause_after_request_id']
        stale = plot_set.caxa_publish_plot_set(**args,pause_after_request_id=key)
        self.assertEqual(stale['state'],'page_not_active')
        self.assertEqual(self.run_job()['state'],'batch_verified')
        self.assertEqual(self.calls,[b'31',b'32',b'310'])

    def test_pause_never_masks_unknown_driver_result_or_signals_next_page(self):
        args=dict(folder_path=str(self.src),output_folder=str(self.root/'一'))
        with self.assertRaises(ValueError):
            plot_set.caxa_publish_plot_set(**args, pause_after_request_id=uuid4().hex, preview_id='x')
        with self.assertRaises(ValueError):
            plot_set.caxa_publish_plot_set(**args, pause_after_request_id='not-a-request')
        self.assertFalse(self.calls)
        self.fail = 'outcome_unknown'
        original = native.sheet_copy.side_effect
        def during_print(data, **kw):
            receipt, pdf = original(data, **kw)
            if receipt.get('state')=='outcome_unknown':
                res=plot_set.caxa_publish_plot_set(**args,pause_after_request_id=receipt['request_id'])
                self.assertEqual(res['state'],'pause_requested')
            return receipt,pdf
        native.sheet_copy.side_effect=during_print
        failure = self.run_job()
        self.assertEqual(failure['state'],'batch_failed')
        key = failure['receipt']['request_id']
        self.assertEqual(plot_set.plot_progress(args['output_folder'])['pending'],[dict(page=2,request_id=key)])
        self.assertEqual(plot_set.caxa_publish_plot_set(**args,pause_after_request_id=key)['state'],'page_not_active')
        self.assertEqual(self.calls,[b'31',b'32'])

    def test_pause_on_last_page_defers_publication_without_reprinting(self):
        args=dict(folder_path=str(self.src),output_folder=str(self.root/'一'))
        original = native.sheet_copy.side_effect
        def during_print(data, **kw):
            receipt, pdf = original(data, **kw)
            if kw['design']=='plot_pdf_copy' and len(self.calls)==3:
                plot_set.caxa_publish_plot_set(**args,pause_after_request_id=receipt['request_id'])
            return receipt,pdf
        native.sheet_copy.side_effect=during_print
        paused = self.run_job()
        self.assertEqual((paused['state'],paused['next_file'],paused['remaining_prints']),('paused',None,0))
        self.assertFalse((self.root/'一').exists())
        self.assertTrue(self.run_job()['published'])
        self.assertEqual(len(self.calls),3)

    def test_regroup_without_printing_both_directions(self):
        self.run_job()
        for prev, out, grouped in [('一','二',False),('二','三',True)]:
            args = dict(folder_path=str(self.src), output_folder=str(self.root/out),
                        previous_folder=str(self.root/prev),group_by_paper=grouped)
            preview = plot_set.caxa_publish_plot_set(**args)
            self.assertEqual((preview['print_count'],preview['reuse_count'],preview['changed_pages']), (0,3,[]))
            result = plot_set.caxa_publish_plot_set(**args,preview_id=preview['preview_id'])
            self.assertTrue(result['published'])
            folder = self.root/out/'A3' if grouped else self.root/out
            self.assertEqual((folder/'X-1.pdf').read_bytes(),b'plot31')
        self.assertEqual(len(self.calls),3)

    def test_partial_selection_and_full_removal(self):
        self.run_job()
        args = dict(folder_path=str(self.src), output_folder=str(self.root/'二'),
                    previous_folder=str(self.root/'一'), files=['X-1.exb'])
        preview = plot_set.caxa_publish_plot_set(**args)
        result = plot_set.caxa_publish_plot_set(**args,preview_id=preview['preview_id'])
        manifest = json.loads(Path(result['manifest']).read_text(encoding='utf-8'))
        for report in (preview,result,manifest):
            self.assertEqual(report['removed'],[])
            self.assertEqual(set(report['out_of_scope']),{'X-2.exb','X-10.exb'})
        (self.src/'X-2.exb').unlink()
        self.assertEqual(self.run_job('三','一',False)['removed'],['X-2.exb'])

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

    def test_interruption_after_checkpoint_does_not_reprint(self):
        with patch.object(native.win32api,'GetTempPath',return_value=str(self.root)):
            with patch.object(plot_set,'_release_native',side_effect=SystemExit) as release, self.assertRaises(SystemExit):
                self.run_job()
            self.assertEqual(self.calls,[b'31'])
            self.assertFalse((self.root/'一').exists())
            row, original, pdf = release.call_args.args
            marker = native._print_marker(original)
            marker.write_bytes(native._print_marker_payload(1,row['request_id'],True))
            result=self.run_job()
            self.assertFalse(marker.exists())
        self.assertEqual(result['drawings'][0]['action'],'resume')
        self.assertEqual(self.calls,[b'31',b'32',b'310'])
        self.assertTrue(result['published'])

    def test_pre_upgrade_subset_journal_matches_only_original_plan(self):
        self.run_job()
        args = dict(folder_path=str(self.src),output_folder=str(self.root/'二'),
                    files=['X-1.exb'],previous_folder=str(self.root/'一'),group_by_paper=False)
        preview = plot_set.caxa_publish_plot_set(**args)
        job = Path(preview['checkpoint_folder'])
        legacy = {k:v for k,v in preview.items() if k not in
                  ('preview_id','state','checkpoint_folder','print_count','reuse_count','out_of_scope')}
        legacy['removed'] = preview['out_of_scope']
        legacy['changed_pages'] = [1]
        legacy['drawings'][0].pop('pdf_revision')
        legacy['drawings'][0]['action'] = 'changed'
        legacy['books'].append(dict(paper=None,pages=[1],output_path=str(self.root/'二'/'本次变更图纸.pdf')))
        job.mkdir()
        (job/'job.json').write_bytes(plot_set._data({'plan':plot_set.exb._revision(plot_set._data(legacy))}))
        with self.assertRaises(ValueError):
            plot_set.caxa_publish_plot_set(**args,book_name='其他.pdf')
        key = uuid4().hex
        (job/'0.pending').write_bytes(key.encode('ascii'))
        with patch.object(native,'caxa_native_status',return_value=dict(state='failed',submitted=False,request_id=key)):
            plan = plot_set.caxa_publish_plot_set(**args)
            result = plot_set.caxa_publish_plot_set(**args,preview_id=plan['preview_id'])
        self.assertNotIn('cleanup_pending',result)
        self.assertTrue(result['published'])
        self.assertEqual(len(self.calls),3)
        self.assertFalse(job.exists())

    def test_partial_cleanup_requires_verified_resume_and_preserves_unknown_files(self):
        with patch.object(native.win32api,'GetTempPath',return_value=str(self.root)):
            key=uuid4().hex
            src,pdf=native._print_paths(key)
            pdf.parent.mkdir(parents=True)
            src.write_bytes(b'original')
            with self.assertRaises(ValueError):
                native.release_plot_result(key,b'original',b'pdf')
            other=pdf.parent/'memo'
            other.write_bytes(b'keep')
            with self.assertRaises(ValueError):
                native.release_plot_result(key,b'original',b'pdf',resume_cleanup=True)
            self.assertEqual(other.read_bytes(),b'keep')
            other.unlink()
            native.release_plot_result(key,b'original',b'pdf',resume_cleanup=True)
            self.assertFalse(src.parent.exists())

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
        failed=self.run_job()
        progress=plot_set.plot_progress(str(self.root/'一'))
        self.assertEqual(progress['pending'],[dict(page=2,request_id=failed['receipt']['request_id'])])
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
