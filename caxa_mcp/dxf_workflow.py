"""File-based DXF operations that do not talk to the CAXA window."""

import hashlib
import math
import os
import re
import tempfile
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from uuid import uuid4

import ezdxf
from ezdxf import bbox, units

from .cad_engine import CADEngine

Point = tuple[float, float]
Window = tuple[Point, Point]
TOLERANCE_MM = 0.001
ANNOTATION_TYPES = "TEXT MTEXT DIMENSION"


def _path(value: str) -> Path:
    path = Path(value).expanduser().absolute()
    if path.suffix.lower() != ".dxf":
        raise ValueError("Only .dxf files are supported by the offline workflow.")
    return path


def _output_path(value: str) -> Path:
    path = _path(value)
    if not path.parent.is_dir():
        raise ValueError(f"Output directory does not exist: {path.parent}")
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"Output already exists; choose a new path: {path}")
    return path


def _read(path: Path):
    try:
        return ezdxf.readfile(path)
    except (OSError, ezdxf.DXFError, UnicodeError) as exc:
        raise ValueError(f"Cannot read DXF {path}: {exc}") from exc


def _save_verified(doc, output: Path, verify, before_publish=None) -> dict:
    fd, name = tempfile.mkstemp(prefix=".caxa-", suffix=".dxf", dir=output.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        doc.saveas(temporary)
        result = verify(_read(temporary))
        if before_publish is not None:
            before_publish()
        # On Windows rename fails rather than replacing an existing destination.
        if os.name == "nt":
            temporary.rename(output)
        else:
            os.link(temporary, output)
        return result
    finally:
        temporary.unlink(missing_ok=True)


def _positive(value: float, name: str) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number.")


def _close(a: float, b: float) -> bool:
    return math.isclose(a, b, abs_tol=TOLERANCE_MM, rel_tol=0)


def _validate_window(window: Window | None) -> None:
    if window is not None:
        (x0, y0), (x1, y1) = window
        if not all(map(math.isfinite, (x0, y0, x1, y1))) or x0 >= x1 or y0 >= y1:
            raise ValueError("window must contain finite bottom-left and top-right corners.")


def _inside(point: Point, window: Window | None) -> bool:
    if window is None:
        return True
    x, y = point
    (x0, y0), (x1, y1) = window
    return x0 <= x <= x1 and y0 <= y <= y1


def _circle_row(entity) -> dict:
    return {"handle": entity.dxf.handle, "layer": entity.dxf.layer,
            "center": tuple(entity.dxf.center)[:2], "diameter": 2 * entity.dxf.radius}


def _model_circles(doc, window=None, diameter=None, layer=None) -> list[dict]:
    rows = []
    for entity in doc.modelspace().query("CIRCLE"):
        x, y, z = entity.dxf.center
        if z != 0 or tuple(entity.dxf.extrusion) != (0, 0, 1) or entity.dxf.thickness != 0:
            continue
        row = _circle_row(entity)
        value = row["diameter"]
        if (not all(map(math.isfinite, (x, y, value))) or value <= 0
                or not _inside((x, y), window)
                or (diameter is not None and not _close(value, diameter))
                or (layer is not None and row["layer"].casefold() != layer.casefold())):
            continue
        rows.append(row)
    return rows


def _four_hole_pattern(circles: list[dict]) -> dict | None:
    if len(circles) != 4:
        return None
    centers = [row["center"] for row in circles]
    distances = sorted(math.dist(a, b) for a, b in combinations(centers, 2))
    pcd = distances[4] / 2 + distances[5] / 2
    spacing = pcd / math.sqrt(2)
    if (not math.isfinite(pcd) or spacing <= TOLERANCE_MM
            or not all(_close(d, spacing) for d in distances[:4])
            or not all(_close(d, pcd) for d in distances[4:])):
        return None
    center = tuple(math.fsum(value / 4 for value in axis) for axis in zip(*centers))
    return {"center": center, "pcd": pcd, "hole_count": 4, "min_spacing": distances[0]}


def _annotations(doc) -> list[dict]:
    result = []
    for entity in doc.modelspace().query(ANNOTATION_TYPES):
        kind = entity.dxftype()
        text = (entity.dxf.text or "") if kind == "DIMENSION" else entity.plain_text()
        row = {"handle": entity.dxf.handle, "layer": entity.dxf.layer, "type": kind, "text": text}
        if kind == "DIMENSION" and entity.dimtype in (0, 1, 3, 4):
            try:
                measurement = entity.get_measurement()
            except (ezdxf.DXFError, AttributeError, ValueError):
                measurement = None
            if isinstance(measurement, (int, float)) and math.isfinite(measurement):
                row["measurement"] = measurement
                if entity.dimtype == 3:
                    row["diameter_measurement"] = measurement
        result.append(row)
    return result


def _page(rows: list[dict], offset: int = 0, limit: int = 100) -> dict:
    items = rows[offset:offset + limit]
    return {"match_count": len(rows), "returned_count": len(items), "offset": offset,
            "next_offset": offset + len(items) if offset + len(items) < len(rows) else None,
            "items": items}


def inspect_dxf(file_path: str, window: Window | None = None, diameter: float | None = None,
                layer: str | None = None, text_contains: str | None = None,
                offset: int = 0, limit: int = 100) -> dict:
    _validate_window(window)
    if not 1 <= limit <= 200 or offset < 0:
        raise ValueError("Use a limit between 1 and 200 and a nonnegative offset.")
    path = _path(file_path)
    doc = _read(path)
    if diameter is not None:
        _positive(diameter, "diameter")
    circles = _model_circles(doc, window, diameter, layer)
    notes = _annotations(doc)
    if text_contains is not None:
        notes = [row for row in notes if text_contains.casefold() in row["text"].casefold()]
    return {"file_path": str(path), "insunits": doc.units,
            "units": "mm" if doc.units == units.MM else "drawing_units",
            "circles": _page(circles, offset, limit), "annotations": _page(notes, offset, limit),
            "four_hole_pattern": _four_hole_pattern(circles) if doc.units == units.MM else None}


def _has_rectangle(doc, corners: Window, layer: str) -> bool:
    (x0, y0), (x1, y1) = corners
    expected = {(x0, y0), (x1, y0), (x1, y1), (x0, y1)}
    return any(e.closed and e.dxf.layer == layer and len(e) == 4
               and set(e.get_points("xy")) == expected for e in doc.modelspace().query("LWPOLYLINE"))


def generate_flange_dxf(output_path: str, part_no: str, material: str, outer_d: float, inner_d: float,
                        pcd: float, bolt_d: float, thickness: float, title: str) -> dict:
    output = _output_path(output_path)
    for name, value in {"outer_d": outer_d, "inner_d": inner_d, "pcd": pcd,
                        "bolt_d": bolt_d, "thickness": thickness}.items():
        _positive(value, name)
    fields = {"title": title, "part_no": part_no, "material": material, "scale": "1:1"}
    if any(not value.strip() or any(ord(ch) < 32 for ch in value) for value in fields.values()):
        raise ValueError("Title, drawing number and material must be nonempty single lines.")
    if (pcd + bolt_d >= outer_d or pcd - bolt_d <= inner_d or bolt_d >= pcd / math.sqrt(2)):
        raise ValueError("Bolt holes must fit between the bore and rim without touching each other.")
    sheet = CADEngine.PAPER_SIZES["A3"]
    left, bottom = sheet["margin_left"], sheet["margin_other"]
    right, top = sheet["w"] - bottom, sheet["h"] - bottom
    if thickness > outer_d + 60 or outer_d > top - bottom - 56:
        raise ValueError("The two flange views do not fit the A3 template at 1:1.")

    engine = CADEngine()
    engine.doc.units = units.MM
    ox = left + 10 + max(0, (thickness - outer_d) / 2)
    oy = bottom + 78 + outer_d / 2
    plan_center = (ox + outer_d + 40 + outer_d / 2, oy)
    engine.generate_flange((ox, oy), outer_d, inner_d, pcd, bolt_d, 4, thickness)
    note = f"4×%%c{bolt_d:.12g} 均布于 %%c{pcd:.12g} 分度圆"
    engine.add_text(note, (plan_center[0], oy + outer_d / 2 + 12), align="CENTER")
    part_box = bbox.extents(engine.msp)
    area = ((left, bottom + 56), (right, top))
    if not all(_inside((p.x, p.y), area) for p in (part_box.extmin, part_box.extmax)):
        raise ValueError("The two flange views and their notes do not fit the A3 template at 1:1.")
    frame = engine.add_gb_frame_and_titleblock("A3", title=title, part_no=part_no, material=material)
    tb = frame["title_block"]
    x, y = tb["x"], tb["y"]
    title_cells = {"title": ((x + 57, y + 47), x, x + 115),
                   "part_no": ((x + 147, y + 48), x + 115, right),
                   "material": ((x + 85, y + 16), x + 65, x + 115),
                   "scale": ((x + 135, y + 16), x + 130, right)}

    def verify(saved):
        circles = _model_circles(saved)
        hub = [c for c in circles if math.dist(c["center"], plan_center) <= TOLERANCE_MM]
        holes = [c for c in circles if c not in hub]
        diameters = sorted(c["diameter"] for c in hub if c["layer"] == "0_粗实线")
        guides = [c["diameter"] for c in hub if c["layer"] == "2_中心线"]
        pattern = _four_hole_pattern(holes)
        if (saved.units != units.MM or len(circles) != 7 or pattern is None
                or not _close(pattern["pcd"], pcd) or math.dist(pattern["center"], plan_center) > TOLERANCE_MM
                or not all(_close(c["diameter"], bolt_d) for c in holes)
                or len(diameters) != 2 or not all(_close(a, b) for a, b in zip(diameters, (inner_d, outer_d)))
                or len(guides) != 1 or not _close(guides[0], pcd)):
            raise ValueError("Generated DXF did not pass the flange geometry readback.")
        rectangles = [(((0, 0), (sheet["w"], sheet["h"])), "1_细实线"),
                      (((left, bottom), (right, top)), "7_图框标题栏"),
                      (((x, y), (right, y + tb["height"])), "7_图框标题栏")]
        if not all(_has_rectangle(saved, corners, layer) for corners, layer in rectangles):
            raise ValueError("Generated DXF is missing the A3 frame or title block.")
        texts = {tuple(e.get_placement()[1])[:2]: e for e in saved.modelspace().query("TEXT")}
        read_fields = {}
        for name, (point, x_min, x_max) in title_cells.items():
            entity = texts.get(point)
            if entity is None or entity.dxf.text != fields[name]:
                raise ValueError(f"Generated DXF is missing title-block field {name}.")
            field_box = bbox.extents([entity])
            if field_box.extmin.x < x_min or field_box.extmax.x > x_max:
                raise ValueError(f"Title-block field {name} does not fit its cell.")
            read_fields[name] = entity.dxf.text
        diam_note = texts.get((plan_center[0], oy + outer_d / 2 + 12))
        dims = sorted((row["text"], row["measurement"]) for row in _annotations(saved) if "measurement" in row)
        expected_dims = sorted(((f"Φ{inner_d:.12g}", inner_d), (f"Φ{outer_d:.12g}", outer_d),
                                (f"{thickness:.12g}", thickness)))
        if (diam_note is None or diam_note.dxf.text != note or len(dims) != len(expected_dims)
                or not all(label == wanted and _close(value, size)
                           for (label, value), (wanted, size) in zip(dims, expected_dims))):
            raise ValueError("Generated DXF did not pass the dimension and hole-note readback.")
        return {"paper_size": "A3", "units": "mm", "title_block": read_fields,
                "holes": holes, "pattern": pattern, "hole_note": diam_note.plain_text()}

    return {"status": "saved_and_verified", "output_path": str(output),
            **_save_verified(engine.doc, output, verify)}


@dataclass(frozen=True)
class HoleEdit:
    preview_id: str
    source: Path
    revision: str
    handles: tuple[str, ...]
    old_diameter: float
    new_diameter: float


def _revision(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_revision(path: Path, expected: str) -> None:
    if _revision(path) != expected:
        raise ValueError("Source DXF changed. Inspect and preview it again before writing.")


_DIAMETER_TEXT = re.compile(r"(?:%%[cC]|[Øø⌀Φφ∅])\s*(\d+(?:[.,]\d+)?)")


def _old_diameter_notes(doc, old_diameter: float) -> dict:
    matches = [row for row in _annotations(doc)
               if ("diameter_measurement" in row and _close(row["diameter_measurement"], old_diameter))
               or any(_close(float(value.replace(",", ".")), old_diameter)
                      for value in _DIAMETER_TEXT.findall(row["text"]))]
    return _page(matches)


def preview_hole_resize(file_path: str, window: Window, old_diameter: float, new_diameter: float,
                        pattern_center: Point | None = None, pcd: float | None = None,
                        layer: str | None = None) -> tuple[HoleEdit | None, dict]:
    _validate_window(window)
    _positive(old_diameter, "old_diameter")
    _positive(new_diameter, "new_diameter")
    if new_diameter / 2 == 0 or _close(old_diameter, new_diameter):
        raise ValueError("The new diameter must be representable and differ from the old one by more than 0.001 mm.")
    if (pattern_center is None) != (pcd is None):
        raise ValueError("Specify pattern_center and pcd together, or omit both.")
    if pattern_center is not None:
        _positive(pcd, "pcd")
        if not all(map(math.isfinite, pattern_center)) or not _inside(pattern_center, window):
            raise ValueError("pattern_center must be a finite point inside window.")

    source = _path(file_path)
    revision = _revision(source)
    doc = _read(source)
    _check_revision(source, revision)
    if doc.units != units.MM:
        raise ValueError("Hole editing requires an explicit millimeter DXF ($INSUNITS=4). No units were assumed.")
    circles = _model_circles(doc, window, old_diameter, layer)
    if pattern_center is not None:
        circles = [row for row in circles if _close(2 * math.dist(row["center"], pattern_center), pcd)]
    result = {"status": "not_ready", "file_path": str(source), "units": "mm",
              "candidates": _page(circles), "reason": "expected_exactly_four_candidates"}
    if len(circles) != 4:
        return None, result
    pattern = _four_hole_pattern(circles)
    if (pattern is None or (pattern_center is not None
            and (not _close(pattern["pcd"], pcd) or math.dist(pattern["center"], pattern_center) > TOLERANCE_MM))):
        return None, {**result, "reason": "not_one_evenly_spaced_hole_pattern"}
    if max(old_diameter, new_diameter) + TOLERANCE_MM >= pattern["min_spacing"]:
        return None, {**result, "reason": "overlapping_holes"}
    if any(row["layer"] not in doc.layers or doc.layers.get(row["layer"]).is_locked() for row in circles):
        return None, {**result, "reason": "locked_or_undefined_layer"}

    plan = HoleEdit(uuid4().hex, source, revision, tuple(row["handle"] for row in circles),
                    old_diameter, new_diameter)
    result.pop("reason")
    return plan, {**result, "status": "preview_ready", "preview_id": plan.preview_id, "pattern": pattern,
                  "new_diameter": new_diameter, "annotation_status": "needs_review",
                  "possible_old_diameter_annotations": _old_diameter_notes(doc, old_diameter)}


def _circle_geometry(doc) -> dict:
    return {e.dxf.handle: (e.dxf.layer, tuple(e.dxf.center), e.dxf.radius,
                           tuple(e.dxf.extrusion), e.dxf.thickness)
            for e in doc.modelspace().query("CIRCLE")}


def apply_hole_resize(plan: HoleEdit, output_path: str) -> dict:
    output = _output_path(output_path)
    if output.resolve() == plan.source.resolve():
        raise ValueError("Choose a separate output path; the source DXF is never overwritten.")
    _check_revision(plan.source, plan.revision)
    doc = _read(plan.source)
    original = _circle_geometry(doc)
    expected = original.copy()
    for handle in plan.handles:
        layer, center, radius, extrusion, thickness = original[handle]
        if not _close(2 * radius, plan.old_diameter):
            raise ValueError("The source hole does not match its preview. Preview it again before writing.")
        doc.entitydb[handle].dxf.radius = plan.new_diameter / 2
        expected[handle] = (layer, center, plan.new_diameter / 2, extrusion, thickness)

    def verify(saved):
        if saved.units != units.MM or _circle_geometry(saved) != expected:
            raise ValueError("DXF circle readback did not match the preview; no output was published.")
        holes = [_circle_row(saved.entitydb[handle]) for handle in plan.handles]
        return {"holes": holes, "pattern": _four_hole_pattern(holes),
                "unchanged_other_model_circles": len(original) - len(holes),
                "annotation_status": "needs_review", "related_views_status": "not_checked",
                "possible_old_diameter_annotations": _old_diameter_notes(saved, plan.old_diameter)}

    readback = _save_verified(doc, output, verify, lambda: _check_revision(plan.source, plan.revision))
    return {"status": "geometry_verified", "output_path": str(output), "source_path": str(plan.source),
            "units": "mm", **readback}
