import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

import ezdxf
from ezdxf import units
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from caxa_mcp import dxf_workflow as workflow

WINDOW = ((25, 25), (375, 175))
TARGET = (100, 100)
PCD = 120


def make_fixture(path: Path, drawing_units=units.MM, locked=False):
    doc = ezdxf.new("R2010", units=drawing_units)
    layer = doc.layers.new("HOLES")
    if locked:
        layer.lock()
    msp = doc.modelspace()
    selected = []
    for cx, cy in (TARGET, (300, 100)):
        for dx, dy in ((60, 0), (0, 60), (-60, 0), (0, -60)):
            hole = msp.add_circle((cx + dx, cy + dy), 5, dxfattribs={"layer": "HOLES"})
            if (cx, cy) == TARGET:
                selected.append(hole.dxf.handle)
    msp.add_circle((100, 137), 5)
    msp.add_circle((60, 60, 3), 5)
    msp.add_line((4, 6), (20, 9))
    msp.add_text("4×%%c10").set_placement((120, 180))
    doc.saveas(path)
    return selected


class DxfWorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="caxa-dxf-test-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.source = self.directory / "样图.dxf"
        self.output = self.directory / "修改稿.dxf"

    def test_stale_preview_refuses_changed_source(self):
        make_fixture(self.source)
        plan, _ = workflow.preview_hole_resize(str(self.source), WINDOW, 10, 12, TARGET, PCD)
        self.assertIsNotNone(plan)
        changed = ezdxf.readfile(self.source)
        changed.modelspace().add_text("New revision")
        changed.saveas(self.source)
        with self.assertRaisesRegex(ValueError, "Source DXF changed"):
            workflow.apply_hole_resize(plan, str(self.output))
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.directory.glob(".caxa-*.dxf")))

    def test_locked_and_unitless_drawings_cannot_be_edited(self):
        make_fixture(self.source, locked=True)
        plan, report = workflow.preview_hole_resize(str(self.source), WINDOW, 10, 12, TARGET, PCD)
        self.assertIsNone(plan)
        self.assertEqual(report["reason"], "locked_or_undefined_layer")
        make_fixture(self.source, drawing_units=0)
        with self.assertRaisesRegex(ValueError, "explicit millimeter DXF"):
            workflow.preview_hole_resize(str(self.source), WINDOW, 10, 12, TARGET, PCD)

    def test_oversize_generation_does_not_publish_or_scale(self):
        with self.assertRaisesRegex(ValueError, "do not fit the A3 template"):
            workflow.generate_flange_dxf(str(self.output), "FLG-001", "45", 240, 65, 190, 10, 20, "法兰盘")
        self.assertFalse(self.output.exists())

    def test_publish_does_not_replace_file_created_during_readback(self):
        doc = ezdxf.new()
        with self.assertRaises(FileExistsError):
            workflow._save_verified(doc, self.output, lambda _: {},
                                    lambda: self.output.write_bytes(b"already saved"))
        self.assertEqual(self.output.read_bytes(), b"already saved")
        self.assertFalse(list(self.directory.glob(".caxa-*.dxf")))


class DxfMcpWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_stdio_generation_inspection_and_copy_edit(self):
        temporary = TemporaryDirectory(prefix="caxa-dxf-mcp-")
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        generated = directory / "法兰新图.dxf"
        source = directory / "已有样图.dxf"
        output = directory / "四孔改径.dxf"
        occupied = directory / "已有输出.dxf"
        occupied.write_bytes(b"do not replace")
        handles = make_fixture(source)
        original = source.read_bytes()
        launcher = Path(__file__).resolve().parents[1] / "server.py"
        endpoint = StdioServerParameters(command=sys.executable, args=["-B", str(launcher)], cwd=str(directory))

        with TemporaryFile(mode="w+", encoding="utf-8") as logs:
            async with stdio_client(endpoint, errlog=logs) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    names = {tool.name for tool in (await client.list_tools()).tools}
                    self.assertEqual(names, {
                        "caxa_analyze_assembly", "caxa_read_technical_requirements", "caxa_list_exb_pages", "caxa_review_exb", "caxa_compare_exb", "caxa_preview_exb",
                        "caxa_status", "caxa_launch", "caxa_create_drawing", "caxa_draw_primitives",
                        "caxa_draw_dimension", "caxa_draw_parametric_part", "caxa_open_drawing",
                        "caxa_send_command", "caxa_capture_screen", "caxa_capture_view", "caxa_export_drawing",
                        "caxa_generate_flange_dxf", "caxa_inspect_dxf", "caxa_preview_hole_resize",
                        "caxa_apply_hole_resize", "caxa_inspect_exb", "caxa_prepare_exb_hole_resize",
                        "caxa_save_exb_working_copy", "caxa_verify_exb_hole_resize",
                        "caxa_native_status", "caxa_native_query", "caxa_native_verify_circles",
                        "caxa_inspect_drawing_info", "caxa_read_bom", "caxa_update_bom", "caxa_update_titleblock", "caxa_export_bom_excel",
                        "caxa_renumber_drawing_set", "caxa_check_drawing_set", "caxa_compare_drawing_sets", "caxa_batch_update_titleblocks", "caxa_prepare_delivery", "caxa_batch_print_pdf",
                        "caxa_export_bom_edit_excel", "caxa_import_bom_excel",
                        "caxa_inspect_native_design", "caxa_edit_bom_rows", "caxa_create_native_exb", "caxa_inspect_native_profile",
                        "caxa_generate_native_part", "caxa_export_part_parameters", "caxa_generate_part_series",
                        "caxa_replace_frame_template", "caxa_resize_native_circles",
                        "caxa_scan_titleblock_templates", "caxa_export_titleblocks_excel", "caxa_import_titleblocks_excel",
                        "caxa_inspect_papers", "caxa_search_projects", "caxa_apply_title_template", "caxa_replace_notes",
                        "caxa_publish_plot_set", "caxa_review_pdf", "caxa_audit_project", "caxa_compare_usage",
                        "caxa_check_profile", "caxa_transform_profile", "caxa_batch_convert_exb_version",
                    })

                    async def call(tool, **arguments):
                        response = await client.call_tool(tool, arguments)
                        self.assertFalse(response.isError, response.content)
                        self.assertIsInstance(response.structuredContent, dict, response.content)
                        return response.structuredContent

                    result = await call("caxa_generate_flange_dxf", output_path=str(generated),
                                        part_no="FLG-001", material="45钢", outer_d=160.125, thickness=20.25)
                    self.assertEqual(result["status"], "saved_and_verified")
                    self.assertEqual(result["title_block"]["material"], "45钢")
                    self.assertEqual(result["hole_note"], "4×Ø10 均布于 Ø120 分度圆")
                    checked = await call("caxa_inspect_dxf", file_path=str(generated), diameter=10, limit=2)
                    page = checked["circles"]
                    self.assertEqual((page["match_count"], page["returned_count"], page["next_offset"]), (4, 2, 2))
                    self.assertAlmostEqual(checked["four_hole_pattern"]["pcd"], PCD)
                    self.assertIn("Φ160.125", {item["text"] for item in checked["annotations"]["items"]})
                    next_page = await call("caxa_inspect_dxf", file_path=str(generated), diameter=10, limit=2, offset=2)
                    self.assertIsNone(next_page["circles"]["next_offset"])
                    self.assertNotEqual(page["items"], next_page["circles"]["items"])

                    args = {"file_path": str(source), "window": WINDOW, "old_diameter": 10, "new_diameter": 12}
                    ambiguous = await call("caxa_preview_hole_resize", **args)
                    self.assertEqual(ambiguous["status"], "not_ready")
                    self.assertEqual(ambiguous["candidates"]["match_count"], 9)
                    self.assertNotIn("preview_id", ambiguous)
                    self.assertFalse(output.exists())
                    self.assertEqual(source.read_bytes(), original)
                    preview = await call("caxa_preview_hole_resize", **args, pattern_center=TARGET, pcd=PCD)
                    self.assertEqual(preview["status"], "preview_ready")
                    self.assertCountEqual([row["handle"] for row in preview["candidates"]["items"]], handles)
                    self.assertEqual(preview["possible_old_diameter_annotations"]["match_count"], 1)
                    preview_id = preview["preview_id"]
                    for destination in (source, occupied):
                        failed = await client.call_tool("caxa_apply_hole_resize", {
                            "preview_id": preview_id, "output_path": str(destination),
                        })
                        self.assertTrue(failed.isError)
                    self.assertEqual(occupied.read_bytes(), b"do not replace")
                    edited = await call("caxa_apply_hole_resize", preview_id=preview_id, output_path=str(output))
                    self.assertEqual(edited["status"], "geometry_verified")
                    self.assertEqual(edited["annotation_status"], "needs_review")
                    self.assertEqual(edited["related_views_status"], "not_checked")
                    self.assertEqual(edited["possible_old_diameter_annotations"]["items"][0]["text"], "4×Ø10")
                    self.assertEqual(edited["unchanged_other_model_circles"], 6)
                    reread = await call("caxa_inspect_dxf", file_path=str(output), diameter=12)
                    self.assertEqual(reread["circles"]["match_count"], 4)
                    self.assertAlmostEqual(reread["four_hole_pattern"]["pcd"], PCD)
                    self.assertEqual(reread["four_hole_pattern"]["center"], list(TARGET))
                    invalid = await client.call_tool("caxa_apply_hole_resize", {
                        "preview_id": preview_id, "output_path": str(directory / "duplicate.dxf"),
                    })
                    self.assertTrue(invalid.isError)
                    self.assertFalse((directory / "duplicate.dxf").exists())

        self.assertEqual(source.read_bytes(), original)
        untouched = ezdxf.readfile(source)
        saved = ezdxf.readfile(output)
        for circle in untouched.modelspace().query("CIRCLE"):
            after = saved.entitydb[circle.dxf.handle]
            self.assertEqual(after.dxf.center, circle.dxf.center)
            self.assertEqual(after.dxf.radius, 6 if circle.dxf.handle in handles else 5)
