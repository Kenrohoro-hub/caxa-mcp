"""
CAXA MCP Server
Model Context Protocol (MCP) server providing AI agents with the ability to:
1. Parse drawing requirements and generate high-precision GB-compliant CAD drawings.
2. Control local CAXA CAD (launch, open drawings, send commands, screenshot).
"""

import os
import shutil
import sys
import tempfile
from io import BytesIO
from itertools import count
from pathlib import Path
from typing import List, Dict, Any, Optional
from mcp.server.fastmcp import FastMCP, Image

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from caxa_mcp import __version__, health, assembly, batch, bom_excel, delivery, design, drawing_set, engineering, geometry, dxf_workflow, exb_workflow, native, native_drawing, native_parts, part_series, papers, plot_pdf, plot_set, project_diff, reports, requirements, renumber, review, locator, sheets, templates, title_excel, version_convert
from caxa_mcp.cad_engine import CADEngine
from caxa_mcp import connection
from caxa_mcp.caxa_controller import CAXAController, _desktop_operation

# Initialize FastMCP Server
mcp = FastMCP("caxa-cad-server")
# FastMCP otherwise advertises the SDK version instead of this service version.
mcp._mcp_server.version = __version__
mcp.add_tool(native.caxa_native_status)
mcp.add_tool(native.caxa_native_query)
mcp.add_tool(review.caxa_list_exb_pages)
mcp.add_tool(papers.caxa_inspect_papers)
mcp.add_tool(papers.caxa_search_projects)
mcp.add_tool(papers.caxa_apply_title_template)
mcp.add_tool(papers.caxa_replace_notes)
mcp.add_tool(review.caxa_review_exb)
mcp.add_tool(requirements.caxa_read_technical_requirements)
mcp.add_tool(review.caxa_compare_exb)
mcp.add_tool(locator.caxa_preview_exb)
mcp.add_tool(sheets.caxa_inspect_drawing_info)
mcp.add_tool(sheets.caxa_read_bom)
mcp.add_tool(sheets.caxa_update_bom)
mcp.add_tool(sheets.caxa_update_titleblock)
mcp.add_tool(batch.caxa_batch_update_titleblocks)
mcp.add_tool(version_convert.caxa_batch_convert_exb_version)
mcp.add_tool(templates.caxa_scan_titleblock_templates)
mcp.add_tool(title_excel.caxa_export_titleblocks_excel)
mcp.add_tool(title_excel.caxa_import_titleblocks_excel)
mcp.add_tool(reports.caxa_export_bom_excel)
mcp.add_tool(bom_excel.caxa_export_bom_edit_excel)
mcp.add_tool(bom_excel.caxa_import_bom_excel)
mcp.add_tool(drawing_set.caxa_check_drawing_set)
mcp.add_tool(renumber.caxa_renumber_drawing_set)
mcp.add_tool(delivery.caxa_prepare_delivery)
mcp.add_tool(plot_pdf.caxa_batch_print_pdf)
mcp.add_tool(plot_set.caxa_publish_plot_set)
mcp.add_tool(plot_set.caxa_review_pdf)
mcp.add_tool(project_diff.caxa_compare_drawing_sets)
mcp.add_tool(assembly.caxa_analyze_assembly)
mcp.add_tool(engineering.caxa_audit_project)
mcp.add_tool(engineering.caxa_compare_usage)
mcp.add_tool(native_drawing.caxa_create_native_exb)
mcp.add_tool(native_drawing.caxa_inspect_native_profile)
mcp.add_tool(geometry.caxa_check_profile)
mcp.add_tool(geometry.caxa_transform_profile)
mcp.add_tool(native_parts.caxa_generate_native_part)
mcp.add_tool(part_series.caxa_export_part_parameters)
mcp.add_tool(part_series.caxa_generate_part_series)
mcp.add_tool(design.caxa_inspect_native_design)
mcp.add_tool(design.caxa_resize_native_circles)
mcp.add_tool(design.caxa_replace_frame_template)
mcp.add_tool(design.caxa_edit_bom_rows)
mcp.add_tool(native.verify_current_circles, name="caxa_native_verify_circles")

# Keep writable drawing and CAXA preview files separate for this server session.
_session_dir = tempfile.TemporaryDirectory(prefix="caxa-mcp-", ignore_cleanup_errors=True)
_preview_number = count(1)
DEFAULT_DRAWING_PATH = os.path.join(_session_dir.name, "caxa_active_drawing.dxf")
current_engine: Optional[CADEngine] = None
active_dxf_path: str = DEFAULT_DRAWING_PATH
controller = CAXAController()
_pending_hole_edit: dxf_workflow.HoleEdit | None = None
_pending_exb_edit: exb_workflow.HoleEdit | None = None


def _open_generated_file(source_path: str) -> Dict[str, Any]:
    source = Path(source_path)
    if not source.is_file():
        raise FileNotFoundError(f"Drawing file not found: {source}")
    preview = Path(_session_dir.name) / f"{source.stem}_preview_{next(_preview_number):03}{source.suffix}"
    shutil.copyfile(source, preview)
    return {**controller.open_drawing(str(preview)), "source_file": str(source)}


def _get_or_create_engine() -> CADEngine:
    global current_engine
    if current_engine is None:
        current_engine = CADEngine()
        current_engine.add_gb_frame_and_titleblock(paper_size="A3", title="零件图")
        current_engine.save(active_dxf_path)
    return current_engine


@mcp.tool()
async def caxa_status(plot_output_folder: Optional[str] = None) -> dict[str, Any]:
    """
    Check CAXA CAD installation and process status on the host machine.
    Reports this service version, tool count, paths, dependencies and actual CRX capabilities. No launch.
    连接异常先看 connection 的诊断与 next_action。plugin_not_connected 只表示管道未找到，不代表必须重载插件。
    仅查增量任务进度时传 plot_output_folder（目标目录绝对路径），只读断点及清单，
    不等待打印锁，不验证 PDF。pending 仅表示存在未完成记录，不可据此重发。
    可将当前页 request_id 作为 caxa_publish_plot_set 的 pause_after_request_id 请求页后暂停。
    """
    if plot_output_folder is not None:
        return {'plot_progress': plot_set.plot_progress(plot_output_folder)}
    return health.status(controller.get_status(), native.caxa_native_status(), await mcp.list_tools())


@mcp.tool()
def caxa_launch(print_work_drawing: Optional[str] = None) -> Dict[str, Any]:
    """
    Launch CAXA CAD if not running, or reuse the single verified host.
    不指定工作图时等待启动中的 CRX，检查 native_ready 和 connection，窗口出现不等于插件就绪。
    可传已保存的 EXB 工作图绝对路径供打印前切换。仅通过已连接的 CRX 打开，不保存或关闭当前图。
    未连接时不重发；用 caxa_status 查看 print_session。不会更改自动加载设置。
    """
    if print_work_drawing is None:
        return connection.launch(controller, native.caxa_native_status)
    path = Path(print_work_drawing)
    if not path.is_absolute() or path.suffix.lower() != '.exb' or not path.is_file():
        raise ValueError('请指定已保存的 EXB 工作图绝对路径。')
    with _desktop_operation():
        host = controller.get_status()
        if not host.get('pids'):
            host = connection.launch(controller, native.caxa_native_status)
            if not host['native_ready']:
                return dict(host,work_drawing_ready=False,reason=host['connection']['state'])
        crx = native.ensure_native_ready()
        pid = crx.get('pid')
        if crx['state'] != 'ready' or not pid or host.get('pids') != [pid]:
            return dict(host,work_drawing_ready=False,crx=crx,
                        reason=crx['state'] if crx['state']!='ready' else 'host_changed')
        blocker = native.print_blocker(pid)
        if blocker and blocker[0] not in ('print_document_missing','print_document_unsaved'):
            return dict(host,work_drawing_ready=False,reason=blocker[0],message=blocker[1])
        opened = native.open_exb(str(path),expected_pid=pid)
        result = dict(controller.get_status(),work_drawing=opened,work_drawing_ready=False)
        if not opened['success']:
            return dict(result,reason=opened.get('reason',opened['state']))
        if result['pids'] != [pid]:
            return dict(result,reason='host_changed')
        blocker = native.print_blocker(pid)
        if blocker:
            return dict(result,reason=blocker[0],message=blocker[1])
        return dict(result,work_drawing_ready=True)


@mcp.tool()
def caxa_create_drawing(
    paper_size: str = "A3",
    title: str = "零件图",
    part_no: str = "PART-001",
    material: str = "45",
    scale: str = "1:1",
    designer: str = "AI Designer",
    checker: str = "",
    weight: str = "",
    tech_notes: Optional[List[str]] = None,
    save_path: Optional[str] = None,
    auto_open: bool = True,
) -> Dict[str, Any]:
    """
    Initialize a brand new engineering drawing with Chinese National Standard (GB/T 14665)
    frame, layers (粗实线/细实线/中心线/虚线/尺寸标注/文字), and standard title block.

    Parameters:
    - paper_size: "A4", "A4_V", "A3", "A2", "A1", "A0"
    - title: Part name displayed in title block (e.g. "阶梯轴", "法兰盘", "箱体盖")
    - part_no: Drawing number (e.g. "PART-001")
    - material: Part material (e.g. "45", "HT200", "Q235", "6061-T6")
    - scale: Drawing scale (e.g. "1:1", "1:2", "2:1")
    - tech_notes: List of technical requirements (技术要求) lines
    - save_path: Custom file path for the .dxf file
    - auto_open: If True, opens/updates this drawing immediately in CAXA CAD
    """
    global current_engine, active_dxf_path

    current_engine = CADEngine()
    frame_info = current_engine.add_gb_frame_and_titleblock(
        paper_size=paper_size,
        title=title,
        part_no=part_no,
        material=material,
        scale_text=scale,
        designer=designer,
        checker=checker,
        weight=weight,
        tech_notes=tech_notes,
    )

    if save_path:
        active_dxf_path = os.path.abspath(save_path)
    else:
        active_dxf_path = DEFAULT_DRAWING_PATH

    saved_file = current_engine.save(active_dxf_path)

    open_result = _open_generated_file(saved_file) if auto_open else None

    return {
        "status": "success",
        "file_path": saved_file,
        "paper_size": paper_size,
        "drawing_area": frame_info["drawing_area"],
        "opened_in_caxa": bool(open_result and open_result["success"]),
        "open_result": open_result,
    }


@mcp.tool()
def caxa_draw_primitives(
    entities: List[Dict[str, Any]],
    auto_save_and_open: bool = True,
) -> Dict[str, Any]:
    """
    Batch draw precision geometric primitives into the active CAD drawing.

    Supported entity types in `entities`:
    - Line: {"type": "line", "start": [x1, y1], "end": [x2, y2], "layer": "0_粗实线"}
    - Circle: {"type": "circle", "center": [cx, cy], "radius": r, "layer": "0_粗实线", "add_centerline": true}
    - Arc: {"type": "arc", "center": [cx, cy], "radius": r, "start_angle": deg1, "end_angle": deg2}
    - Rectangle: {"type": "rectangle", "p1": [x1, y1], "p2": [x2, y2], "layer": "0_粗实线"}
    - Polyline: {"type": "polyline", "points": [[x1, y1], [x2, y2], ...], "is_closed": true}
    - Centerline: {"type": "centerline", "p1": [x1, y1], "p2": [x2, y2], "extension": 5.0}
    - Text: {"type": "text", "text": "string", "insert": [x, y], "height": 3.5, "layer": "6_文字说明"}

    Standard layers:
    "0_粗实线" (0.35/0.5mm), "1_细实线" (0.18mm), "2_中心线" (红色点划线),
    "3_虚线" (黄色虚线), "4_尺寸标注", "5_剖面线", "6_文字说明"
    """
    global current_engine, active_dxf_path
    engine = _get_or_create_engine()

    drawn_count = 0
    errors = []

    for idx, ent in enumerate(entities):
        etype = ent.get("type", "").lower()
        layer = ent.get("layer", "0_粗实线")

        try:
            if etype == "line":
                engine.add_line(tuple(ent["start"]), tuple(ent["end"]), layer=layer)
                drawn_count += 1
            elif etype == "circle":
                engine.add_circle(
                    tuple(ent["center"]),
                    float(ent["radius"]),
                    layer=layer,
                    add_centerline=ent.get("add_centerline", False),
                )
                drawn_count += 1
            elif etype == "arc":
                engine.add_arc(
                    tuple(ent["center"]),
                    float(ent["radius"]),
                    float(ent["start_angle"]),
                    float(ent["end_angle"]),
                    layer=layer,
                )
                drawn_count += 1
            elif etype == "rectangle":
                engine.add_rectangle(tuple(ent["p1"]), tuple(ent["p2"]), layer=layer)
                drawn_count += 1
            elif etype == "polyline":
                pts = [tuple(p) for p in ent["points"]]
                engine.add_polyline(pts, is_closed=ent.get("is_closed", False), layer=layer)
                drawn_count += 1
            elif etype == "centerline":
                engine.add_centerline(
                    tuple(ent["p1"]),
                    tuple(ent["p2"]),
                    extension=float(ent.get("extension", 5.0)),
                )
                drawn_count += 1
            elif etype == "text":
                engine.add_text(
                    ent["text"],
                    tuple(ent["insert"]),
                    height=float(ent.get("height", 3.5)),
                    layer=ent.get("layer", "6_文字说明"),
                )
                drawn_count += 1
            else:
                errors.append(f"Unknown entity type: '{etype}' at index {idx}")
        except Exception as e:
            errors.append(f"Error drawing entity {idx} ({etype}): {str(e)}")

    saved_file = engine.save(active_dxf_path)

    open_result = _open_generated_file(saved_file) if auto_save_and_open else None

    return {
        "status": "success",
        "entities_drawn": drawn_count,
        "errors": errors,
        "saved_path": saved_file,
        "opened_in_caxa": bool(open_result and open_result["success"]),
        "open_result": open_result,
    }


@mcp.tool()
def caxa_draw_dimension(
    p1: List[float],
    p2: List[float],
    offset: float = 10.0,
    dim_type: str = "HORIZONTAL",
    override_text: Optional[str] = None,
    auto_save_and_open: bool = True,
) -> Dict[str, Any]:
    """
    Add engineering dimension to the active CAD drawing.

    Parameters:
    - p1, p2: [x, y] coordinates of points being dimensioned
    - offset: Perpendicular distance from measurement to dimension line (positive or negative)
    - dim_type: 'HORIZONTAL', 'VERTICAL', or 'ALIGNED'
    - override_text: Custom dimension text (e.g. "%%c50H7", "60±0.02", "4xM8")
    """
    engine = _get_or_create_engine()
    engine.add_dimension_linear(
        tuple(p1),
        tuple(p2),
        offset=offset,
        dim_type=dim_type.upper(),
        override_text=override_text,
    )
    saved_file = engine.save(active_dxf_path)
    open_result = _open_generated_file(saved_file) if auto_save_and_open else None

    return {
        "status": "success",
        "dim_type": dim_type,
        "p1": p1,
        "p2": p2,
        "saved_path": saved_file,
        "opened_in_caxa": bool(open_result and open_result["success"]),
        "open_result": open_result,
    }


@mcp.tool()
def caxa_draw_parametric_part(
    part_type: str,
    params: Dict[str, Any],
    origin: List[float] = [120.0, 150.0],
    auto_open: bool = True,
) -> Dict[str, Any]:
    """
    Instantly generate standard parametric mechanical components with dimensions and centerlines.

    Supported `part_type`:
    1. "stepped_shaft" (阶梯轴):
       params: {
         "steps": [{"d": 30, "l": 40}, {"d": 45, "l": 60}, {"d": 35, "l": 40}],
         "chamfer_left": 1.0,
         "chamfer_right": 1.0,
         "add_dimensions": True
       }
    2. "flange" (法兰盘):
       params: {
         "outer_d": 160.0,
         "inner_d": 50.0,
         "pcd": 120.0,
         "bolt_d": 14.0,
         "bolt_num": 4,
         "flange_thickness": 20.0,
         "add_dimensions": True
       }
    3. "mounting_plate" (安装底板):
       params: {
         "length": 200.0,
         "width": 120.0,
         "thickness": 15.0,
         "corner_radius": 5.0,
         "corner_holes_d": 11.0,
         "hole_margin": 15.0,
         "center_hole_d": 50.0,
         "add_dimensions": True
       }
    """
    engine = _get_or_create_engine()
    ox, oy = origin[0], origin[1]

    pt = part_type.lower()
    if pt in ["shaft", "stepped_shaft", "阶梯轴"]:
        res = engine.generate_stepped_shaft(
            origin=(ox, oy),
            steps=params.get("steps", [{"d": 30, "l": 40}, {"d": 45, "l": 60}]),
            chamfer_left=float(params.get("chamfer_left", 1.0)),
            chamfer_right=float(params.get("chamfer_right", 1.0)),
            add_dimensions=params.get("add_dimensions", True),
        )
    elif pt in ["flange", "法兰", "法兰盘"]:
        res = engine.generate_flange(
            origin=(ox, oy),
            outer_d=float(params.get("outer_d", 160.0)),
            inner_d=float(params.get("inner_d", 50.0)),
            pcd=float(params.get("pcd", 120.0)),
            bolt_d=float(params.get("bolt_d", 14.0)),
            bolt_num=int(params.get("bolt_num", 4)),
            flange_thickness=float(params.get("flange_thickness", 20.0)),
            add_dimensions=params.get("add_dimensions", True),
        )
    elif pt in ["plate", "mounting_plate", "底板", "盖板"]:
        res = engine.generate_mounting_plate(
            origin=(ox, oy),
            length=float(params.get("length", 180.0)),
            width=float(params.get("width", 120.0)),
            thickness=float(params.get("thickness", 15.0)),
            corner_radius=float(params.get("corner_radius", 5.0)),
            corner_holes_d=float(params.get("corner_holes_d", 9.0)),
            hole_margin=float(params.get("hole_margin", 15.0)),
            center_hole_d=float(params.get("center_hole_d", 40.0)),
            add_dimensions=params.get("add_dimensions", True),
        )
    else:
        raise ValueError(f"Unsupported part_type: {part_type}. Supported: 'stepped_shaft', 'flange', 'mounting_plate'")

    saved_file = engine.save(active_dxf_path)
    open_result = _open_generated_file(saved_file) if auto_open else None

    return {
        "status": "success",
        "part_type": pt,
        "details": res,
        "saved_path": saved_file,
        "opened_in_caxa": bool(open_result and open_result["success"]),
        "open_result": open_result,
    }


@mcp.tool()
def caxa_open_drawing(
    file_path: Optional[str] = None,
    zoom_extents: bool = False,
    use_window: bool = False,
) -> Dict[str, Any]:
    """Open a drawing in CAXA. EXB uses CRX by default; it requires CAXA 2027 and a loaded CRX module.

    CRX verifies the active document path. It never retries through the desktop if unavailable or the result is unknown.
    Use use_window=True only to explicitly use the desktop route for EXB. DXF/DWG and generated previews use that route.
    zoom_extents sends a shortcut only on the desktop route.
    """
    if file_path and Path(file_path).suffix.lower() == ".exb" and not use_window:
        result = native.open_exb(file_path)
        if zoom_extents:
            result.update(zoom_command_sent=False, zoom_reason="not_available_via_crx")
        return result
    result = controller.open_drawing(file_path) if file_path else _open_generated_file(active_dxf_path)
    result["backend"] = "window"
    if zoom_extents:
        hwnd = result["status"]["main_hwnd"]
        result["zoom_command_sent"] = bool(
            result["success"] and hwnd and controller.zoom_extents(int(hwnd, 16))
        )
    return result

@mcp.tool()
def caxa_send_command(command: str) -> Dict[str, Any]:
    """
    Send CAD command or keyboard shortcut directly to CAXA CAD's command line.
    (e.g. 'LINE', 'CIRCLE', 'ZOOM E', 'REGEN')
    """
    success = controller.send_command(command, press_enter=True)
    return {
        "command": command,
        "success": success,
    }


@mcp.tool()
def caxa_capture_screen(output_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Save the CAXA window at native resolution and return its local file path.
    """
    if not output_path:
        out = os.path.join(tempfile.gettempdir(), "caxa_viewport.png")
    else:
        out = output_path

    cap = controller.capture_screenshot(out)
    return {
        "success": cap is not None,
        "screenshot_path": cap,
    }


@mcp.tool()
def caxa_capture_view() -> Image:
    """Return a native-resolution PNG of the CAXA window directly over MCP."""
    snapshot = controller.capture_window()
    if snapshot is None:
        raise RuntimeError("Could not capture CAXA. Check that its window is visible and no dialog is open.")
    buffer = BytesIO()
    snapshot.save(buffer, format="PNG")
    return Image(data=buffer.getvalue(), format="png")


@mcp.tool()
def caxa_export_drawing(output_path: str) -> Dict[str, Any]:
    """
    Save the MCP generation session as DXF; this does not read the CAXA window.
    """
    engine = _get_or_create_engine()
    abs_out = os.path.abspath(output_path)
    engine.save(abs_out)
    return {
        "status": "success",
        "output_path": abs_out,
    }


@mcp.tool()
def caxa_generate_flange_dxf(
    output_path: str,
    part_no: str,
    material: str,
    outer_d: float = 160.0,
    inner_d: float = 50.0,
    pcd: float = 120.0,
    bolt_d: float = 10.0,
    thickness: float = 20.0,
    title: str = "法兰盘",
) -> dict[str, Any]:
    """Generate and verify a four-hole A3 flange DXF (millimeters, 1:1) without opening CAXA.

    The output must be a new .dxf path in an existing directory. Layout failures do not scale the part.
    """
    return dxf_workflow.generate_flange_dxf(output_path, part_no, material, outer_d, inner_d,
                                            pcd, bolt_d, thickness, title)


@mcp.tool()
def caxa_inspect_dxf(
    file_path: str,
    window: dxf_workflow.Window | None = None,
    diameter: float | None = None,
    layer: str | None = None,
    text_contains: str | None = None,
    offset: int = 0,
    limit: int = 100,
) -> dict[str, Any]:
    """Read a DXF from disk without opening CAXA. Circle filters apply to model-space XY circles.

    window is [[left, bottom], [right, top]] and tests circle centers. diameter is in drawing units.
    Annotation text is searched independently in model space. Each result gives total and page counts.
    """
    return dxf_workflow.inspect_dxf(file_path, window, diameter, layer, text_contains, offset, limit)


@mcp.tool()
def caxa_preview_hole_resize(
    file_path: str,
    window: dxf_workflow.Window,
    old_diameter: float,
    new_diameter: float,
    pattern_center: dxf_workflow.Point | None = None,
    pcd: float | None = None,
    layer: str | None = None,
) -> dict[str, Any]:
    """Preview a diameter change to exactly four equally spaced, standalone model-space XY circles.

    Requires millimeters and a window [[left, bottom], [right, top]] around the circle centers.
    If needed, provide pattern_center and pcd together to narrow the candidates. A non-unique or
    locked result has no preview_id. This only reads the drawing and never updates annotations.
    """
    global _pending_hole_edit
    _pending_hole_edit = None
    _pending_hole_edit, result = dxf_workflow.preview_hole_resize(
        file_path, window, old_diameter, new_diameter, pattern_center, pcd, layer,
    )
    return result


@mcp.tool()
def caxa_apply_hole_resize(preview_id: str, output_path: str) -> dict[str, Any]:
    """Apply the latest preview in this session to a new .dxf path and verify by reading it back.

    Never overwrites the source or an existing output. Annotations and related views are not changed.
    If a reply is lost, inspect the intended output before deciding whether to try again.
    """
    global _pending_hole_edit
    plan = _pending_hole_edit
    if plan is None or plan.preview_id != preview_id:
        raise ValueError("Preview ID is unavailable. Run caxa_preview_hole_resize in this session first.")
    result = dxf_workflow.apply_hole_resize(plan, output_path)
    _pending_hole_edit = None
    return result


@mcp.tool()
def caxa_inspect_exb(
    file_path: str,
    space_id: int | None = None,
    window: exb_workflow.Window | None = None,
    diameter: float | None = None,
    layer: str | None = None,
    offset: int = 0,
    limit: int = 100,
) -> dict[str, Any]:
    """Read independent circles stored directly in EXB drawing spaces without opening CAXA.

    Inspect reader_complete and diagnostics. Coordinates are stored drawing units, not inferred mm.
    window filters circle centers. Block inserts and cached dimensions are not editable circles.
    """
    return exb_workflow.inspect_exb(file_path, space_id, window, diameter, layer, offset, limit)


def _open_exb_copy(path: str) -> dict[str, Any]:
    try:
        return native.open_exb(path)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"success": False, "backend": "crx", "requested_file": path, "error": str(exc)}


@mcp.tool()
def caxa_prepare_exb_hole_resize(
    file_path: str,
    output_path: str,
    centers: list[exb_workflow.Point],
    old_diameter: float,
    new_diameter: float,
    source_revision: str,
    space_id: int | None = None,
    layer: str | None = None,
    open_in_caxa: bool = False,
) -> dict[str, Any]:
    """Prepare a native EXB working copy for one to four explicitly identified circles.

    Pass the revision and stored [x, y] centers from caxa_inspect_exb, and a new output path.
    With open_in_caxa, open only the prepared working copy via CRX and return a separate receipt.
    Confirm the targets and edit them via CAXA's UI. This tool does not edit geometry, the original,
    or the final path.
    """
    global _pending_exb_edit
    _pending_exb_edit, result = exb_workflow.prepare_hole_resize(
        file_path, output_path, centers, old_diameter, new_diameter, source_revision, space_id, layer,
    )
    if open_in_caxa:
        result["caxa_open"] = _open_exb_copy(result["working_path"])
    return result


def _exb_edit(edit_id: str) -> exb_workflow.HoleEdit:
    plan = _pending_exb_edit
    if plan is None or plan.edit_id != edit_id:
        raise ValueError("EXB edit ID is unavailable. Prepare a working copy in this MCP session first.")
    return plan


@mcp.tool()
def caxa_save_exb_working_copy(edit_id: str) -> dict[str, Any]:
    """Request Ctrl+S only if the planned working copy is the active CAXA drawing.

    First complete the property edit in CAXA and leave the editor idle. A save request is not
    proof of a completed save. Handle a format dialog in CAXA, then verify the file from disk.
    """
    working = exb_workflow.checked_working_copy(_exb_edit(edit_id))
    return controller.request_working_exb_save(str(working))


@mcp.tool()
def caxa_verify_exb_hole_resize(edit_id: str, reopen_in_caxa: bool = False) -> dict[str, Any]:
    """Read back a CAXA-saved working EXB and publish a verified copy at the planned new path.

    Save the working copy in CAXA first. Checks stored circles and supported basic geometry. Flags
    potential old diameter text but does not validate annotations or CAXA rendering. Set
    reopen_in_caxa to request a fresh CRX open of the published output, reported separately.
    """
    global _pending_exb_edit
    result = exb_workflow.verify_hole_resize(_exb_edit(edit_id))
    _pending_exb_edit = None
    if reopen_in_caxa:
        opened = _open_exb_copy(result["output_path"])
        result["caxa_open"] = opened
        result["reopened_in_caxa"] = bool(opened.get("success") and opened.get("already_open") is False)
    return result


def main():
    """Run the standard stdio service or print local setup information."""
    from caxa_mcp.cli import run

    raise SystemExit(run(controller, lambda: mcp.run(transport="stdio"), caxa_status))


if __name__ == "__main__":
    main()
