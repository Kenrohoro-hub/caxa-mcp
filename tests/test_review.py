"""Service diagnostics, EXB review and independent comparison guards."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import __version__, design, exb_workflow as exb, health, locator, review


class HealthTests(TestCase):
    def test_source_candidate_and_bundled_crx_are_distinct(self):
        import hashlib
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            candidate = root/'build/native-2027-candidate/CaxaNativeControl.crx'
            candidate.parent.mkdir(parents=True)
            candidate.write_bytes(b'source')
            service, paths = health._installation(root, 64)
            self.assertEqual(paths, dict(bundled_crx=None, candidate_crx=str(candidate)))
            self.assertIsNone(service['manifest_consistent'])
            bundled = root/'crx'/candidate.name
            bundled.parent.mkdir()
            bundled.write_bytes(b'package')
            digest = hashlib.sha256(b'package').hexdigest().upper()
            manifest = root/'BUILD-INFO.txt'
            correct = f'Service version: {__version__}\nMCP tools: 64\nCRX SHA256: {digest}\n'
            manifest.write_text(correct, encoding='ascii')
            service, paths = health._installation(root, 64)
            self.assertTrue(service['manifest_consistent'])
            self.assertEqual(paths, dict(bundled_crx=str(bundled), candidate_crx=None))
            for data in ('', correct*2, correct.replace('64','32'), 'malformed'):
                manifest.write_text(data, encoding='ascii')
                service, paths = health._installation(root, 64)
                self.assertFalse(service['manifest_consistent'])
                self.assertFalse(any(paths.values()))
            manifest.write_text(correct, encoding='ascii')
            bundled.write_bytes(b'changed')
            with patch.object(health, '__file__', str(root/'caxa_mcp/health.py')), \
                    patch.object(health, '_packages', return_value={'ezexb':'0.3.4'}):
                result = health.status({}, {'state':'plugin_not_connected'}, list(range(64)))
            self.assertFalse(result['service']['crx_manifest_matches'])
            self.assertEqual(result['print_session']['next_action'], 'check_package')
            self.assertIsNone(result['print_session']['bundled_crx'])
            self.assertIsNone(result['print_session']['candidate_crx'])
            self.assertIn('不要加载', result['actions']['sync_bom_from_titles']['reason'])

    def test_print_work_drawing_requires_same_host_and_rechecks_window(self):
        from caxa_mcp import server
        with TemporaryDirectory() as tmp, patch.object(server,'controller') as controller, \
                patch.object(server.native,'caxa_native_status') as status, \
                patch.object(server.native,'print_blocker') as blocker, patch.object(server.native,'_submit') as submit:
            path=Path(tmp).resolve()/'工作.exb'
            path.write_bytes(b'sample')
            controller.launch.return_value=controller.get_status.return_value={'pids':[11]}
            ready=dict(pid=11,state='ready',capabilities=['open_exb'])
            status.return_value=ready
            blocker.return_value=('print_dialog_active','弹窗')
            self.assertEqual(server.caxa_launch(str(path))['reason'],'print_dialog_active')
            blocker.return_value=None
            status.side_effect=[ready,dict(ready,pid=12)]
            self.assertEqual(server.caxa_launch(str(path))['reason'],'host_changed')
            submit.assert_not_called()
            status.side_effect=None
            submit.return_value=dict(state='opened',document_path=str(path),already_open=False)
            blocker.side_effect=[('print_document_unsaved','未保存'),None]
            self.assertTrue(server.caxa_launch(str(path))['work_drawing_ready'])
            submit.assert_called_once()

    def test_offline_and_old_plugin(self):
        host = {'installed': True}
        crx = {'state':'ready','plugin_connected':True,'capabilities':['open_exb','inspect_copy']}
        with patch.object(health.reports,'_node',side_effect=RuntimeError), patch.object(health,'_packages',return_value={'ezexb':'0.3.4'}):
            result = health.status(host,crx,['a','b'])
        self.assertEqual(result['service']['version'],__version__)
        self.assertEqual(result['service']['tool_count'],2)
        for name in ('open_exb','offline_exb','read_saved_sheet'):
            self.assertTrue(result['actions'][name]['available'])
        for name in ('resize_circles','offline_bom_excel','edit_rows'):
            self.assertFalse(result['actions'][name]['available'])
            self.assertTrue(result['actions'][name]['reason'])

    def test_missing_reader_does_not_block_dxf(self):
        with patch.object(health,'_packages',return_value={'ezexb':None}):
            result=health.status({}, {'state':'host_not_running'}, [])
        self.assertTrue(result['actions']['offline_dxf']['available'])
        self.assertEqual(result['print_session']['next_action'],'launch_caxa')
        self.assertFalse(result['actions']['offline_exb']['available'])
        self.assertFalse(result['information_component']['enabled'])


class ReviewTests(TestCase):
    def setUp(self):
        self.sheet = {'space_name':'A','paper_scale':1, 'title':[{'fields':[{'name':'图号','value':'1'}]}],
                      'frame':[], 'tables':[{'headers':['序号','名称'], 'rows':[['1','A'],['2','B']]}],
                      'callouts':[['1'],['2']], 'circles':[{'center':[1,0,0],'layer':'X','diameter':d} for d in (4,6,6)]}

    def test_order_and_concentric_diameters_do_not_invent_pairings(self):
        other=deepcopy(self.sheet)
        other['circles'][1]['diameter']=9
        other['circles'][0]['diameter']=8
        other['circles'].reverse()
        other['tables'][0]['rows'].reverse()
        other['title'][0]['fields'][0]['value']='AB'
        diffs,issues=review._compare(self.sheet,other)
        self.assertFalse(issues)
        self.assertEqual([d['section'] for d in diffs],['title','bom','circle_group'])
        self.assertEqual((diffs[-1]['before'],diffs[-1]['after']),([4,6],[8,9]))

    def test_hidden_or_ambiguous_fields_are_not_matched(self):
        other=deepcopy(self.sheet)
        other['title'][0]['fields']*=2
        other['tables'][0]['rows'][1][0]='1'
        other['frame']=[{'hidden':True}]
        diffs,issues=review._compare(self.sheet,other)
        self.assertEqual(issues,['title','frame','bom'])
        self.assertEqual(diffs,[])

    def test_serial_issues_do_not_authenticate_links(self):
        self.sheet['callouts']=[['1'],['1'],['3'],[]]
        result=review._serial_review(self.sheet)
        self.assertEqual(result['state'],'display_only')
        self.assertEqual({r['issue'] for r in result['issues']},
                         {'unresolved_callout','multiple_labels','no_matching_row','no_visible_label'})

    def test_split_prefix_display_is_recognized_once_on_correct_page(self):
        g=NS(presentation_records=[NS(geometry=NS(geometry=NS(kind='Text',contents='8-%c10.5')))],
             text_fields_stored=[NS(value='%c'),NS(value='10.5'),NS(value='Ø10,5')])
        doc=NS(entities=[NS(id=i,geometry=g,block_id=i,kind='Dimension') for i in (1,2)])
        self.assertEqual(exb._annotation_hints(doc,2,10.5)['match_count'],1)
        self.assertEqual(exb._annotation_hints(doc,2,10)['match_count'],0)
        with patch.object(exb,'_decode',side_effect=ValueError):
            self.assertEqual(design._dimension_review(b'bad','A',[])['state'],'reader_unavailable')

    def test_offline_page_selection_needs_revision_and_unique_name(self):
        doc=NS(spaces=[NS(name=NS(value=n)) for n in ('A','B')])
        with patch.object(design,'_source',return_value=('p',b'data','rev')),patch.object(exb,'_decode',return_value=doc):
            with self.assertRaisesRegex(ValueError,'space_name'):
                review._load('p',None)
            self.assertEqual(review._load('p','B')[-1],doc.spaces[1])
            with self.assertRaisesRegex(ValueError,'file_revision'):
                review.caxa_list_exb_pages('p',offset=1)
            with self.assertRaisesRegex(ValueError,'file_revision'):
                locator.caxa_preview_exb('p',highlight_ids=[2])

    def test_native_compare_tracks_both_revisions_and_refuses_different_pages(self):
        with TemporaryDirectory() as tmp:
            a,b=Path(tmp)/'A.exb',Path(tmp)/'B.exb'
            a.write_bytes(b'A');b.write_bytes(b'B')
            def snapshot(data):
                return dict(paper_count=1,space_name='P',paper_scale=1,callouts_truncated=False,
                            title=[dict(name='x',value=data.decode())],frame=None,bom=None,displayed_numbers=[],
                            frame_lines=[],circles=[dict(center=[0,0,0],radius=1 if data==b'A' else 2,layer='0')]),None
            with patch.object(design,'_request',side_effect=snapshot):
                result=review.caxa_compare_exb(str(a),str(b),'native_file',limit=1)
                self.assertEqual(result['changes']['count'],2)
                self.assertEqual(result['changes']['next_offset'],1)
                with self.assertRaisesRegex(ValueError,'Wrong paper'):
                    review.caxa_compare_exb(str(a),str(b),'native_file',space_name='Other')
                b.write_bytes(b'C')
                with self.assertRaisesRegex(ValueError,'inputs changed'):
                    review.caxa_compare_exb(str(a),str(b),'native_file',revision=result['revision'])

    def test_locator_rejects_missing_hidden_and_duplicate_ids(self):
        g=NS(center=(0,0,0),x_axis=(1,0,0),y_axis=(0,1,0),radius=5)
        e=NS(kind='Circle',block_id=2,id=1,geometry=g,attributes=NS(hide_flag_raw=False))
        doc,page=NS(entities=[e]),NS(block_id=2)
        png,stats=locator._render(doc,page,[1])
        self.assertTrue(png.startswith(b'\x89PNG'))
        self.assertEqual(stats['drawn'],1)
        with self.assertRaises(ValueError): locator._render(doc,page,[3])
        e.attributes.hide_flag_raw=True
        with self.assertRaises(ValueError): locator._render(doc,page,[1])
        e.attributes.hide_flag_raw=False
        doc.entities.append(e)
        with self.assertRaises(ValueError): locator._render(doc,page,[1])
