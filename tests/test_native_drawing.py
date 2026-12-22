import math
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import native, native_drawing as draw


ENTITIES = [{'type': 'line', 'start': [0, 0], 'end': [25, 10]},
            {'type': 'circle', 'center': [5, 6], 'radius': 3},
            {'type': 'arc', 'center': [15, 16], 'radius': 2, 'start_angle': 0, 'end_angle': 90},
            {'type': 'text', 'insert': [1, 2], 'height': 3.5, 'text': '安装板 A'}]


def reopened():
    return dict(state='sheet_read', paper_count=1, space_name='Paper1', paper_scale=1,
                prior_count=0, scanned_entities=4, title=None, frame=None, bom=None, callouts=[],
                circles=[dict(center=[5, 6, 0], radius=3, locked=False)], frame_lines=None,
                displayed_numbers=[], data_rows=[], callouts_truncated=False,
                drawn=[['L', [0, 0, 0], [25, 10, 0]], ['C', [5, 6, 0], 3],
                       ['A', [15, 16, 0], 2, 0, math.pi/2], ['T', [1, 2, 0], 3.5, '安装板 A']])


class NativeDrawingTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dest = self.root / '样图.exb'

    def create(self, **kw):
        return draw.caxa_create_native_exb(str(self.dest), ENTITIES, **kw)

    def test_strict_geometry_and_channel_limits(self):
        payload, rows = draw._encode(ENTITIES, True)
        self.assertEqual(rows, reopened()['drawn'])
        self.assertTrue(payload.startswith('NEW\nL 0 0 25 10\nC 5 6 3'))
        self.assertTrue(payload.endswith('T 1 2 3.5\t安装板 A'))
        for bad in [[], ENTITIES*17, [dict(ENTITIES[0], end=[0,0])], [dict(ENTITIES[1], radius=True)],
                    [dict(ENTITIES[1], radius=math.nan)], [dict(ENTITIES[2], end_angle=360)],
                    [dict(ENTITIES[2], start_angle=110)], [dict(ENTITIES[3], text='A\nC 0 0 3')],
                    [dict(ENTITIES[3], text='abc%z')], [dict(ENTITIES[3], text='中'*120)]*15,
                    [dict(ENTITIES[0], start=[0,0,1])], [dict(ENTITIES[1], layer='bad')]]:
            with self.assertRaises(ValueError):
                draw._encode(bad, True)

    def test_preview_is_nonwriting_and_binds_geometry_and_path(self):
        with patch.object(native, 'sheet_copy') as copy:
            plan = self.create()
            self.assertFalse(plan['published'])
            for path, data in [(self.dest, ENTITIES[:-1]), (self.root / 'other.exb', ENTITIES)]:
                with self.assertRaisesRegex(ValueError, 'Preview again'):
                    draw.caxa_create_native_exb(str(path), data, preview_id=plan['preview_id'])
            copy.assert_not_called()
            copy.return_value = reopened(), b'exb'
            r = self.create(preview_id=plan['preview_id'])
            self.assertTrue(r['published'])
            self.assertEqual(self.dest.read_bytes(), b'exb')
            with self.assertRaises(FileExistsError):
                self.create(preview_id=plan['preview_id'])
            copy.assert_called_once()

    def test_no_publication_on_wrong_readback_or_uncertain_receipt(self):
        key = self.create()['preview_id']
        for i in range(4):
            result = reopened()
            result['drawn'][i][-1] = 'wrong'
            with patch.object(native, 'sheet_copy', return_value=(result, b'exb')):
                with self.assertRaisesRegex(ValueError, 'reopen'):
                    self.create(preview_id=key)
        with patch.object(native, 'sheet_copy', return_value=({'state': 'outcome_unknown', 'request_id': 'x'}, None)) as send:
            r = self.create(preview_id=key)
            self.assertFalse(r['published'])
            self.assertEqual(r['request_id'], 'x')
            send.assert_called_once()
        self.assertFalse(self.dest.exists())

    def test_template_binding_signatures_and_unchanged_metadata(self):
        base = self.root / '模板.exb'
        base.write_bytes(b'base')
        before = dict(reopened(), circles=[], scanned_entities=0, drawn=[])
        with patch.object(native, 'sheet_copy', return_value=(before, None)) as copy:
            plan = self.create(template_path=str(base))
            base.write_bytes(b'other')
            with self.assertRaisesRegex(ValueError, 'Preview again'):
                self.create(template_path=str(base), preview_id=plan['preview_id'])
            base.write_bytes(b'base')
            copy.side_effect = [(before, None), (dict(reopened(), frame_lines=[[]]), b'exb')]
            with self.assertRaisesRegex(ValueError, 'Frame'):
                self.create(template_path=str(base), preview_id=plan['preview_id'])
            copy.side_effect = None
            before['title'] = [{'name': '审核', 'value': '已签'}]
            with self.assertRaisesRegex(ValueError, 'signed'):
                self.create(template_path=str(base))
        self.assertFalse(self.dest.exists())

    def test_arc_wraparound_requires_the_same_directed_sweep(self):
        arc = ['A', [0, 0, 0], 5., 1.5*math.pi, math.tau]
        self.assertTrue(draw._same_entity(arc, [*arc[:4], -6.123233995736766e-17]))
        for a, b in [(0, 1.5*math.pi), (arc[3], arc[3]), (arc[3], math.pi), (math.nan, 0), (True, 0)]:
            self.assertFalse(draw._same_entity(arc, [*arc[:3], a, b]))
        self.assertFalse(draw._same_entity([*arc[:3], 0, 2e-8], [*arc[:3], 0, 0]))

    def test_unexpected_objects_in_blank_database_block_publication(self):
        after = dict(reopened(), prior_count=1, scanned_entities=5)
        with self.assertRaisesRegex(ValueError, 'reopen'):
            draw._verify(None, after, draw._encode(ENTITIES, True)[1])

    def test_old_module_does_not_start_a_write(self):
        with patch.object(native, 'caxa_native_status', return_value={'state':'ready','capabilities':['inspect_copy']}), \
             patch.object(native, '_submit') as submit:
            result = self.create(preview_id=self.create()['preview_id'])
            self.assertEqual(result['reason'], 'plugin_update_required')
            self.assertFalse(result['published'])
            submit.assert_not_called()
