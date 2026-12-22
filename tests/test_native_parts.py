import math
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import native, native_drawing, native_parts as parts


FLANGE = dict(outer_d=160, inner_d=50, pcd=120, bolt_d=14, bolt_num=8, start_angle=22.5)
PLATE = dict(length=200, width=120, corner_radius=10, corner_holes_d=11, center_hole_d=50,
             hole_margin=15, rows=2, columns=3)
SHAFT = dict(steps=[dict(d=30, l=40), dict(d=45, l=60), dict(d=35, l=40)], chamfer_left=1, chamfer_right=2)


class PartTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dest = str(Path(directory.name).resolve() / '零件.exb')

    def preview(self, kind, params, **kw):
        return parts.caxa_generate_native_part(self.dest, kind, params, **kw)

    def test_flange_angle_and_clearance(self):
        r = self.preview('flange', FLANGE, origin=[100, 90])
        holes = r['entities'][2:]
        self.assertEqual(r['counts'], {'circle': 10})
        for i, e in enumerate(holes):
            x, y = e['center']
            self.assertAlmostEqual(math.hypot(x-100, y-90), 60)
            self.assertAlmostEqual(math.degrees(math.atan2(y-90, x-100))%360, 22.5+45*i)
        for bad in [dict(bolt_num=True), dict(bolt_num=1), dict(bolt_num=62), dict(outer_d=134),
                    dict(inner_d=106), dict(bolt_d=0), dict(pcd=math.inf), dict(start_angle=-2)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.preview('flange', {**FLANGE, **bad})

    def test_plate_real_corner_arcs_and_bore(self):
        r = self.preview('mounting_plate', PLATE, origin=[-100, -60])
        self.assertEqual(r['counts'], {'line': 4, 'arc': 4, 'circle': 7})
        self.assertEqual(r['entities'][7]['end_angle'], 360)
        self.assertEqual(r['entities'][8]['center'], [0, 0])
        self.assertEqual([e['center'] for e in r['entities'][9:]],
                         [[-85, -45], [0, -45], [85, -45], [-85, 45], [0, 45], [85, 45]])
        for bad in [dict(hole_margin=5.5), dict(corner_radius=50), dict(corner_radius=60),
                    dict(center_hole_d=79), dict(rows=3), dict(columns=17), dict(columns=30, rows=10),
                    dict(hole_margin=60), dict(corner_holes_d=False), dict(rows=2.5)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.preview('mounting_plate', {**PLATE, **bad})
        square = self.preview('mounting_plate', dict(PLATE, corner_radius=0, center_hole_d=0))
        self.assertEqual(square['counts'], {'line': 4, 'circle': 6})

    def test_closed_shaft_and_chamfers(self):
        profile = self.preview('stepped_shaft', SHAFT, origin=[10, 20])['entities']
        self.assertEqual(len(profile), 16)
        self.assertEqual(profile[0], dict(type='line', start=[10, 34], end=[11, 35]))
        self.assertEqual(profile[7], dict(type='line', start=[150, 35.5], end=[150, 4.5]))
        for a, b in zip(profile, profile[1:]+profile[:1]):
            self.assertEqual(a['end'], b['start'])
        for bad in [dict(chamfer_left=15), dict(steps=[]), dict(steps=[{'d':2,'l':3}]*2),
                    dict(steps=[{'d':10,'l':3}]), dict(steps=[{'d':1,'len':5}])]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.preview('stepped_shaft', {**SHAFT, **bad})

    def test_bad_parameters_and_unverified_preview_never_write(self):
        with patch.object(native, 'sheet_copy') as write:
            r = self.preview('flange', FLANGE)
            self.assertFalse(Path(self.dest).exists())
            for bad in [dict(thickness=8), dict(bolt_d='14'), dict(bolt_num=9)]:
                with self.assertRaises(ValueError):
                    self.preview('flange', {**FLANGE, **bad}, preview_id=r['preview_id'])
            with self.assertRaises(ValueError):
                self.preview('flange', FLANGE, origin=[999999,1])
            with self.assertRaises(ValueError):
                native_drawing.caxa_create_native_exb(self.dest, r['entities'], preview_id=r['preview_id'])
            write.assert_not_called()

    def test_no_reissue_when_crx_outcome_unknown(self):
        r = self.preview('mounting_plate', PLATE)
        with patch.object(native, 'sheet_copy', return_value=({'state':'outcome_unknown','request_id':'x'}, None)) as send:
            result = self.preview('mounting_plate', PLATE, preview_id=r['preview_id'])
            self.assertFalse(result['published'])
            self.assertEqual(result['request_id'], 'x')
            send.assert_called_once()
        self.assertFalse(Path(self.dest).exists())
