"""Read native drawings and verify EXB copies written by CAXA, not by ezexb."""

import hashlib
import math
import os
import re
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

Point = tuple[float, float]
Window = tuple[Point, Point]
_TOLERANCE = 1e-6
# These diagnostics concern already decoded annotation entities, not missing circle records.
_ANNOTATION_DIAGNOSTICS = {
    "unsupported_dimension_semantics", "unsupported_symbol_semantics",
    "unsupported_part_number_semantics", "unsupported_bom_table_semantics",
}
_BASIC_GEOMETRY = {
    "Point": ("point",), "Line": ("start", "end"), "Xline": ("point", "direction"),
    "Arc": ("center", "radius", "x_axis", "y_axis", "sweep_angle", "stored_axes"),
    "Ellipse": ("center", "x_axis", "y_axis", "major_radius", "minor_radius", "start_angle", "end_angle", "rotation"),
    "Nurbs": ("plane", "degree", "type_raw", "planar_type_raw", "control_points", "knots"),
    "Polyline": ("closed", "normal"),
}
_DIAMETER_TEXT = re.compile(r"(?:[ØøΦφ⌀]|%%?c)\s*([0-9]+(?:[.,][0-9]+)?)", re.IGNORECASE)


def _reader():
    try:
        import ezexb
    except ModuleNotFoundError as exc:
        if exc.name != "ezexb":
            raise
        raise RuntimeError("EXB reading requires the optional caxa-mcp[exb] dependency.") from exc
    return ezexb


def _exb_path(value: str) -> Path:
    path = Path(value).expanduser().absolute()
    if path.suffix.lower() != ".exb":
        raise ValueError("Choose a native .exb file.")
    return path


def _read_bytes(path: Path) -> bytes:
    if not path.is_file():
        raise FileNotFoundError(f"EXB file not found: {path}")
    limit = _reader().DEFAULT_MAX_FILE_BYTES
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"EXB file exceeds the reader limit: {path}")
    return data


def _decode(data: bytes):
    reader = _reader()
    try:
        return reader.read_bytes(data, strict=False)
    except reader.UnsupportedFeatureError as exc:
        raise ValueError(f"This EXB layout is not supported by ezexb. In CAXA, try a supported native EXB "
                         f"save format on a separate copy, not DXF or the original: {exc}") from exc
    except reader.ExbError as exc:
        raise ValueError(f"ezexb could not read this native drawing: {exc}") from exc


def _revision(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _close(left: float, right: float) -> bool:
    return math.isclose(left, right, rel_tol=0, abs_tol=_TOLERANCE)


def _diameter(value: float) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Diameter must be a positive finite number in stored drawing units.")


def _output_path(value: str) -> Path:
    path = _exb_path(value)
    path = path.parent.resolve(strict=True) / path.name
    if not path.parent.is_dir():
        raise ValueError(f"Choose an existing output directory: {path.parent}")
    if path.exists() or path.is_symlink():
        raise FileExistsError(f"Choose a new EXB output path: {path}")
    return path


@dataclass(frozen=True)
class Circle:
    ordinal: int
    entity_id: int
    block_id: int | None
    layer: str | None
    layer_id: int
    center: tuple[float, float, float]
    radius: float
    x_axis: tuple[float, float, float]
    y_axis: tuple[float, float, float]
    stored_axes: tuple | None
    hidden: int

    def placement(self) -> tuple:
        return (self.block_id, self.layer, self.layer_id, self.center,
                self.x_axis, self.y_axis, self.stored_axes, self.hidden)

    def geometry_key(self) -> tuple:
        return (*self.placement(), self.radius)

    def row(self, space_id: int) -> dict:
        return {"entity_id": self.entity_id, "space_id": space_id, "layer": self.layer,
                "center": self.center, "diameter": self.radius * 2, "hidden": bool(self.hidden)}


def _circles(document) -> list[Circle]:
    return [Circle(i, e.id, e.block_id, e.style.layer_name, e.style.layer_id, e.geometry.center, e.geometry.radius,
                   e.geometry.x_axis, e.geometry.y_axis, e.geometry.stored_axes,
                   e.attributes.hide_flag_raw)
            for i, e in enumerate(document.entities) if e.kind == "Circle"]


def _spaces(document) -> dict:
    return {s.id: s for s in document.spaces}


def _summary(document) -> dict:
    return {"reader_profile": document.profile, "product_build": document.file_info.product_build.value,
            "reader_complete": document.report.complete,
            "unsupported_entity_count": document.report.unsupported_entity_count,
            "circle_edit_coverage": _coverage_problem(document) is None,
            "diagnostics": dict(Counter(d.code for d in document.report.diagnostics)),
            "units": document.units, "coordinate_system": document.coordinate_system}


def inspect_exb(file_path: str, space_id: int | None = None, window: Window | None = None,
                diameter: float | None = None, layer: str | None = None,
                offset: int = 0, limit: int = 100) -> dict:
    if not (offset >= 0 and 1 <= limit <= 200):
        raise ValueError("offset must be non-negative and limit must be 1–200.")
    if diameter is not None:
        _diameter(diameter)
    if window is not None:
        (x0, y0), (x1, y1) = window
        if not all(map(math.isfinite, (x0, y0, x1, y1))) or x0 >= x1 or y0 >= y1:
            raise ValueError("window must contain finite bottom-left and top-right corners.")
    path = _exb_path(file_path)
    data = _read_bytes(path)
    document = _decode(data)
    spaces = _spaces(document)
    if space_id is not None and space_id not in spaces:
        raise ValueError(f"Unknown EXB space_id: {space_id}")
    selected = spaces if space_id is None else {space_id: spaces[space_id]}
    space_by_block = {s.block_id: s.id for s in selected.values()}
    rows = [circle.row(space_by_block[circle.block_id]) for circle in _circles(document)
            if circle.block_id in space_by_block
            and (layer is None or circle.layer == layer)
            and (diameter is None or _close(circle.radius * 2, diameter))
            and (window is None or x0 <= circle.center[0] <= x1 and y0 <= circle.center[1] <= y1)]
    page = rows[offset:offset + limit]
    return {"status": "inspected", "file_path": str(path), "revision": _revision(data), **_summary(document),
            "spaces": [{"space_id": s.id, "name": s.name.value} for s in spaces.values()],
            "circles": {"match_count": len(rows), "returned_count": len(page), "items": page,
                        "next_offset": offset + limit if offset + limit < len(rows) else None}}


@dataclass(frozen=True)
class HoleEdit:
    edit_id: str
    source: Path
    source_revision: str
    source_size: int
    working: Path
    output: Path
    space_id: int
    space_name: str
    targets: tuple[Circle, ...]
    other_circles: Counter
    basic_geometry: Counter
    old_diameter: float
    new_diameter: float


def _basic_geometry(document) -> Counter:
    result: Counter = Counter()
    for entity in document.entities:
        fields = _BASIC_GEOMETRY.get(entity.kind)
        if fields is None:
            continue
        g = entity.geometry
        shape = tuple(getattr(g, key) for key in fields)
        if entity.kind == "Polyline":
            shape += (tuple((v.point, v.legacy_z, v.bulge, v.start_width, v.end_width) for v in g.vertices),)
        result[(entity.block_id, entity.style.layer_id, entity.kind, shape)] += 1
    return result


def _diameter_notes(document, block_id):
    # EXB stores the prefix and numeric value separately. Prefer actual display strings.
    for entity in document.entities:
        if entity.block_id != block_id or entity.kind not in ('Text', 'Dimension'):
            continue
        g = entity.geometry
        if entity.kind == 'Text':
            texts = [g.contents]
        else:
            texts = [r.geometry.geometry.contents for r in getattr(g, 'presentation_records', ())
                     if r.geometry is not None and getattr(r.geometry.geometry, 'kind', None) == 'Text']
            texts.extend(t.value for t in g.text_fields_stored)
        seen = set()
        for text in texts:
            for raw in _DIAMETER_TEXT.findall(text):
                diameter = float(raw.replace(',', '.'))
                if math.isfinite(diameter) and diameter > 0 and diameter not in seen:
                    seen.add(diameter)
                    yield {'entity_id': entity.id, 'kind': entity.kind, 'text': text[:180], 'diameter': diameter}


def _annotation_hints(document, block_id: int, old_diameter: float) -> dict:
    hints, total = [], 0
    for note in _diameter_notes(document, block_id):
        if _close(note['diameter'], old_diameter):
            total += 1
            if len(hints) < 12:
                hints.append({k: note[k] for k in ('entity_id', 'kind', 'text')})
    return {'match_count': total, 'items': hints}


def _coverage_problem(document) -> str | None:
    if not document.space_context.complete or not document.styles.complete:
        return "drawing spaces or layers are incomplete"
    if document.report.unsupported_entity_count:
        return "the drawing contains unreadable entities"
    diagnostics = {item.code for item in document.report.diagnostics}
    if unknown := diagnostics - _ANNOTATION_DIAGNOSTICS:
        return ", ".join(sorted(unknown))
    if not document.report.complete and not diagnostics:
        return "the read was incomplete without a known annotation diagnostic"
    return None


def _check_coverage(document) -> None:
    if problem := _coverage_problem(document):
        raise ValueError(f"Cannot verify all stored circles in this EXB: {problem}.")


def _same_center(center: tuple[float, float, float], point: Point) -> bool:
    return _close(center[0], point[0]) and _close(center[1], point[1])


def _target_row(circle: Circle, space_id: int) -> dict:
    x, y, _ = circle.center
    r = circle.radius
    return {**circle.row(space_id),
            "perimeter_points": [(x + r, y), (x, y + r), (x - r, y), (x, y - r)]}


def prepare_hole_resize(file_path: str, output_path: str, centers: list[Point],
                        old_diameter: float, new_diameter: float, source_revision: str,
                        space_id: int | None = None, layer: str | None = None) -> tuple[HoleEdit, dict]:
    _diameter(old_diameter)
    _diameter(new_diameter)
    if not 1 <= len(centers) <= 4 or any(len(p) != 2 or not all(map(math.isfinite, p)) for p in centers):
        raise ValueError("Supply one to four finite [x, y] circle centers from the selected EXB space.")
    if _close(old_diameter, new_diameter):
        raise ValueError("The new diameter must differ from the old diameter.")
    source = _exb_path(file_path).resolve(strict=True)
    output = _output_path(output_path)
    data = _read_bytes(source)
    revision = _revision(data)
    if revision != source_revision:
        raise ValueError("The source EXB changed since inspection. Inspect it again before planning.")
    document = _decode(data)
    _check_coverage(document)
    spaces = _spaces(document)
    if space_id is None and len(spaces) == 1:
        space_id = next(iter(spaces))
    if space_id not in spaces:
        raise ValueError("Choose a space_id returned by caxa_inspect_exb.")
    space = spaces[space_id]
    if space.current_ucs_id != 0:
        raise ValueError("This space uses a non-default coordinate system; positional selection is not qualified.")
    circles = _circles(document)
    sheet = [circle for circle in circles if circle.block_id == space.block_id]
    targets = []
    for point in centers:
        nearby = [c for c in sheet if _same_center(c.center, point)]
        matches = [c for c in nearby if _close(c.radius * 2, old_diameter)]
        if len(matches) != 1 or matches[0] in targets or (layer is not None and matches[0].layer != layer):
            raise ValueError(f"Center {point} does not identify one distinct circle of the old diameter.")
        target = matches[0]
        if any(c != target and _close(c.radius * 2, new_diameter) for c in nearby):
            raise ValueError(f"The new diameter would overlap another circle at {point}.")
        if target.hidden or target.stored_axes is not None or not _close(target.center[2], 0):
            raise ValueError("The target is hidden or is not a standard planar circle.")
        targets.append(target)
    changed = {c.ordinal for c in targets}
    other_circles = Counter(c.geometry_key() for c in circles if c.ordinal not in changed)
    basic_geometry = _basic_geometry(document)
    hints = _annotation_hints(document, space.block_id, old_diameter)
    working_directory = Path(tempfile.mkdtemp(prefix="caxa-exb-", dir=output.parent))
    working = working_directory / f"{working_directory.name}.exb"
    try:
        with working.open("xb") as stream:
            stream.write(data)
    except OSError:
        working.unlink(missing_ok=True)
        working_directory.rmdir()
        raise
    plan = HoleEdit(uuid4().hex, source, revision, len(data), working, output, space_id, space.name.value,
                    tuple(targets), other_circles, basic_geometry, old_diameter, new_diameter)
    return plan, {"status": "working_copy_ready", "edit_id": plan.edit_id,
                  "source_path": str(source), "working_path": str(working), "output_path": str(output),
                  "space_name": space.name.value, "new_diameter": new_diameter, **_summary(document),
                  "targets": [_target_row(circle, space_id) for circle in targets],
                  "annotation_status": "needs_review", "possible_old_diameter_annotations": hints}


def _check_source(plan: HoleEdit) -> None:
    digest = hashlib.sha256()
    with plan.source.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size == plan.source_size:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    if digest.hexdigest() != plan.source_revision:
        raise ValueError("The original EXB changed after planning; the result was not published.")


def checked_working_copy(plan: HoleEdit) -> Path:
    _check_source(plan)
    path = plan.working
    if not path.is_file() or path.resolve(strict=True) != path or path.stat().st_nlink != 1:
        raise ValueError("The working EXB is missing or has been redirected. Nothing was written.")
    return path


def _publish(data: bytes, output: Path, before_publish) -> None:
    fd, name = tempfile.mkstemp(prefix=".caxa-verified-", suffix=output.suffix, dir=output.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        before_publish()
        # Windows rename and POSIX link both refuse a destination created during readback.
        if os.name == "nt":
            staged.rename(output)
        else:
            os.link(staged, output)
    finally:
        staged.unlink(missing_ok=True)


def verify_hole_resize(plan: HoleEdit) -> dict:
    _output_path(str(plan.output))
    data = _read_bytes(checked_working_copy(plan))
    if _revision(data) == plan.source_revision:
        raise ValueError("The working copy has not changed on disk. Save it in CAXA before verifying.")
    document = _decode(data)
    _check_coverage(document)
    space = _spaces(document).get(plan.space_id)
    if (space is None or space.name.value != plan.space_name
            or space.block_id != plan.targets[0].block_id or space.current_ucs_id != 0):
        raise ValueError("The saved drawing space changed. No output was published.")
    remaining = _circles(document)
    targets = []
    for target in plan.targets:
        found = [c for c in remaining if c.placement() == target.placement()
                 and _close(c.radius * 2, plan.new_diameter)]
        if len(found) != 1:
            raise ValueError(f"Circle at {target.center[:2]} did not read back as the unique expected target.")
        circle = found[0]
        remaining.remove(circle)
        targets.append({**circle.row(plan.space_id), "source_entity_id": target.entity_id})
    if Counter(circle.geometry_key() for circle in remaining) != plan.other_circles:
        raise ValueError("Another stored circle changed. No output was published.")
    if _basic_geometry(document) != plan.basic_geometry:
        raise ValueError("Other supported basic geometry changed. No output was published.")
    result = {"status": "circles_verified", "source_path": str(plan.source),
              "working_path": str(plan.working), "output_path": str(plan.output),
              "output_revision": _revision(data), "unchanged_other_circles": len(remaining), "targets": targets,
              "verified_other_geometry_types": sorted({key[2] for key in plan.basic_geometry}),
              "annotation_status": "needs_review",
              "possible_old_diameter_annotations": _annotation_hints(document, space.block_id, plan.old_diameter),
              "reopened_in_caxa": False, **_summary(document)}
    _publish(data, plan.output, lambda: _check_source(plan))
    return result
