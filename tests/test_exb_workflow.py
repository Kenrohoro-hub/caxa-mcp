from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from caxa_mcp import exb_workflow as exb


def circle(x, y, *, radius=5, entity_id=1, block_id=-5, layer="孔层"):
    return NS(id=entity_id, block_id=block_id, kind="Circle", style=NS(layer_name=layer),
              attributes=NS(hide_flag_raw=0),
              geometry=NS(center=(x, y, 0), radius=radius, x_axis=(1, 0, 0),
                          y_axis=(0, 1, 0), stored_axes=None))


def stored(*entities, diagnostics=(), unsupported=0):
    return NS(entities=entities, spaces=(NS(id=-7, block_id=-5, current_ucs_id=0, name=NS(value="图纸")),),
              profile="test-only", file_info=NS(product_build=NS(value="test")), units=None,
              coordinate_system="stored_block_coordinates", styles=NS(complete=True),
              space_context=NS(complete=True),
              report=NS(complete=not diagnostics and not unsupported, unsupported_entity_count=unsupported,
                        diagnostics=[NS(code=code) for code in diagnostics]))


class ExbWorkflowTests(TestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory(prefix="caxa-exb-test-"))
        self.root = Path(scratch)
        self.source = self.root / "原图.exb"
        self.source.write_bytes(b"a simulated EXB before editing")
        self.revision = exb._revision(self.source.read_bytes())
        self.out = self.root / "新图.exb"
        self.enterContext(patch.object(exb, "_reader", return_value=NS(DEFAULT_MAX_FILE_BYTES=4096)))
        self.decode = self.enterContext(patch.object(exb, "_decode"))

    def prepare(self, document, revision=None):
        self.decode.return_value = document
        return exb.prepare_hole_resize(str(self.source), str(self.out), [(0, 0)], 10, 12,
                                       self.revision if revision is None else revision, layer="孔层")

    def test_known_partial_is_reported_but_unknown_entity_refuses_plan(self):
        known = stored(circle(0, 0), circle(30, 0), circle(0, 0, block_id=99),
                       diagnostics=("unsupported_dimension_semantics",))
        plan, result = self.prepare(known)
        self.assertFalse(result["reader_complete"])
        self.assertTrue(result["circle_edit_coverage"])
        self.assertEqual(result["targets"][0]["perimeter_points"][0], (5, 0))
        self.assertEqual(plan.working.read_bytes(), self.source.read_bytes())
        self.assertFalse(self.out.exists())
        with self.assertRaisesRegex(ValueError, "unreadable entities"):
            self.prepare(stored(circle(0, 0), unsupported=1))

    def test_layer_cannot_hide_coincident_targets_or_destination_circle(self):
        with self.assertRaisesRegex(ValueError, "one distinct circle"):
            self.prepare(stored(circle(0, 0), circle(0, 0, entity_id=2, layer="干扰层")))
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.prepare(stored(circle(0, 0), circle(0, 0, entity_id=2, radius=6)))
        self.assertEqual(set(self.root.iterdir()), {self.source})

    def test_revision_from_inspection_is_required_before_creating_copy(self):
        with self.assertRaisesRegex(ValueError, "since inspection"):
            self.prepare(stored(circle(0, 0)), revision="outdated")
        self.decode.assert_not_called()
        self.assertEqual(set(self.root.iterdir()), {self.source})

    def test_redirected_working_copy_cannot_be_saved_or_published(self):
        plan, _ = self.prepare(stored(circle(0, 0)))
        plan.working.unlink()
        plan.working.hardlink_to(self.source)
        with self.assertRaisesRegex(ValueError, "redirected"):
            exb.checked_working_copy(plan)
        with self.assertRaisesRegex(ValueError, "redirected"):
            exb.verify_hole_resize(plan)
        self.assertEqual(exb._revision(self.source.read_bytes()), self.revision)
        self.assertFalse(self.out.exists())
