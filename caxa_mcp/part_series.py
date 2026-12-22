"""An editable parameter table drives an all-or-nothing set of native EXB profiles."""
import json
from pathlib import Path
import re

from . import batch, design, exb_workflow as exb, native_drawing as draw, native_parts, reports, title_excel


_PREFIX = ['输出文件名（不含扩展名）', '原点 X', '原点 Y']
_TABLES = {
    '法兰': ('flange', ['外径', '内径', '分度圆直径', '螺栓孔径', '孔数', '起始角（度）'],
           ['outer_d','inner_d','pcd','bolt_d','bolt_num','start_angle'],
           ['FL-001', 100, 100, 160, 50, 120, 14, 8, 22.5]),
    '安装板': ('mounting_plate', ['长度', '宽度', '圆角半径', '安装孔径', '孔心边距', '中心孔径', '孔行数', '孔列数'],
            ['length','width','corner_radius','corner_holes_d','hole_margin','center_hole_d','rows','columns'],
            ['PL-001', 20, 20, 200, 120, 10, 11, 15, 50, 2, 3]),
    '阶梯轴': ('stepped_shaft', ['轴段（直径×长度；从左至右）', '左倒角', '右倒角'],
            ['steps','chamfer_left','chamfer_right'], ['SH-001', 20, 60, '30×40；45×60；35×40', 1, 2]),
}


def caxa_export_part_parameters(output_path: str) -> dict:
    """Create a NEW editable .xlsx with flange, mounting plate and shaft parameters (one example each).

    Keep the headers; remove unused tabs or example rows. No formulas. The first column is a bare
    filename, not a title field. Coordinates are flange center, plate lower-left and left shaft axis.
    This only creates a workbook. Preview with caxa_generate_part_series before generating EXBs.
    """
    if not Path(output_path).expanduser().is_absolute():
        raise ValueError('Use an absolute new .xlsx path.')
    output = reports._output(output_path)
    tabs = [dict(name=name, headers=_PREFIX+fields, rows=[example])
            for name, (_, fields, _, example) in _TABLES.items()]
    return dict(state='parameter_table_created', example_rows=len(tabs),
                **reports._save_excel(output, dict(tabs=tabs, drawingSeries=True), lambda: None))


def _number(value):
    if isinstance(value, str) and re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', value.strip()):
        value = float(value)
    return draw._number(value)


def _param(key, value):
    if key == 'steps':
        if not isinstance(value, str):
            raise ValueError('Use diameter × length pairs separated by semicolons.')
        steps = []
        for pair in re.split('[;；]', value):
            fields = re.split('[xX×]', pair)
            if len(fields) != 2:
                raise ValueError('Use diameter × length pairs separated by semicolons.')
            steps.append(dict(d=_number(fields[0]), l=_number(fields[1])))
        return steps
    number = _number(value)
    if key in ('rows','columns','bolt_num'):
        if not number.is_integer():
            raise ValueError('Use integer hole counts.')
        return int(number)
    return number


def _rows(tabs, blank):
    used, seen = set(), set()
    for tab in tabs:
        label, grid = tab['name'], tab['data']
        if label in seen or label not in _TABLES:
            raise ValueError('Keep only the original part sheets, once each.')
        seen.add(label)
        kind, fields, keys, _ = _TABLES[label]
        if not grid or grid[0] != _PREFIX+fields:
            raise ValueError(f'{label}: keep the exported headers in order.')
        for number, row in enumerate(grid[1:], 2):
            if all(v == '' for v in row):
                continue
            try:
                if len(row) != len(grid[0]):
                    raise ValueError('Missing or extra fields.')
                name = row[0]
                if not isinstance(name, str) or name != name.strip() or name.lower().endswith('.exb'):
                    raise ValueError('Use a bare text filename without .exb.')
                batch._validate_name(name)
                batch._validate_name(name+'.exb')
                if name.casefold() in used or len(used) >= 32:
                    raise ValueError('Use 1–32 unique filenames across the workbook.')
                used.add(name.casefold())
                origin = [_number(v) for v in row[1:3]]
                params = {key:_param(key,value) for key,value in zip(keys,row[3:])}
                items = native_parts._profile(kind, params, origin)
                payload, expected = draw._encode(items, blank)
            except ValueError as exc:
                raise ValueError(f'{label} row {number}: {exc}') from exc
            yield dict(file=f'{label}!{number}', output_name=name+'.exb', part_type=kind,
                       params=params, origin=origin, entity_count=len(items)), payload, expected
    if not used:
        raise ValueError('Supply at least one parameter row.')


def caxa_generate_part_series(workbook_path: str, output_folder: str, template_path: str | None = None,
                              preview_id: str | None = None) -> dict:
    """Preview 1–32 native profiles from caxa_export_part_parameters. Confirm with the same inputs and preview_id.

    Review every row including examples. Use absolute paths and a NEW folder. Optional single-page EXB
    base is copied for each profile, not parametrically reshaped or retitled. No formulas, macros, active
    edits or overwrites. All files must pass CRX 1.0 readback before publishing the folder. No auto-retry.
    """
    book, output = Path(workbook_path).expanduser(), Path(output_folder).expanduser()
    if not book.is_absolute() or book.suffix.lower() != '.xlsx' or not output.is_absolute():
        raise ValueError('Supply an absolute .xlsx file and new output folder.')
    book = book.resolve(strict=True)
    batch._validate_name(output.name)
    output = output.parent.resolve(strict=True) / output.name
    if output.exists() or output.is_symlink() or not output.parent.is_dir():
        raise FileExistsError('Choose a new folder in an existing directory.')
    content = title_excel._read_book(book)
    tabs = title_excel._read_tabs(content, '--read-series')
    parsed = list(_rows(tabs, template_path is None))
    try:
        path, _, revision, before = draw._base(template_path)
    except design._ReceiptError as exc:
        return exc.result
    rows, jobs = [], {}
    for row, payload, expected in parsed:
        row['source_revision'] = revision
        rows.append(row)
        jobs[row['file']] = (path, before, payload)
    plan = dict(operation='native_part_series', workbook_path=str(book), workbook_revision=exb._revision(content),
                output_folder=str(output), template_path=str(path) if path else None, template_revision=revision,
                file_count=len(rows), drawings=rows, full_drawing_verified=False)
    key = exb._revision(json.dumps(plan, sort_keys=True, allow_nan=False).encode())

    def unchanged():
        if output.parent.resolve(strict=True) != output.parent or title_excel._read_book(book) != content:
            raise ValueError('Workbook or destination changed. Preview again.')
        if path:
            batch._read_unchanged(path, revision)

    unchanged()
    if preview_id is None:
        return dict(state='preview', published=False, preview_id=key, **plan)
    if preview_id != key:
        raise ValueError('Parameter table, template or destination changed. Preview again.')
    for row, _, expected in parsed:
        row['changes'] = expected

    def create(data, base, expected, payload):
        try:
            return draw._draw_verified(data, base, expected, payload)
        except design._ReceiptError as exc:
            return exc.result, None

    failure = batch._publish_set(output, rows, jobs, unchanged, writer=create,
                                 report={'operation':plan['operation'], 'workbook_revision':plan['workbook_revision']})
    if failure:
        return failure
    for row in rows:
        del row['changes']
    return dict(state='part_series_verified', published=True, **plan)
