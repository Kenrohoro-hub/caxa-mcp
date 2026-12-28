"""Build local reports from saved EXB snapshots. No drawing edits or desktop commands."""
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from . import exb_workflow as exb, sheets


# Only explicit manufacturing/procurement labels count. A standard number is not a purchase order.
_ORIGINS = {
    '外购': '外购', '外购件': '外购', '采购': '外购', '采购件': '外购',
    '自制': '自制', '自制件': '自制', '装配时现制': '自制', '外协': '外协', '外协件': '外协',
    '标准件': '标准件', '配套': '配套', '电机自带': '配套', '随件': '配套',
}


def _part(row, columns, ambiguous):
    values = {k: (row[i] or '').strip() for k, i in columns.items()} if row else {}
    labels = {_ORIGINS[values[k]] for k in ('origin', 'remark') if values.get(k) in _ORIGINS}
    if len(labels) > 1 or {'origin', 'remark'}.intersection(ambiguous):
        category = '待核对'
    elif labels:
        category = labels.pop()
    else:
        category = '未标明'
    return {**values, 'category': category}


def _output(value):
    path = Path(value).expanduser().absolute()
    reserved = os.path.isreserved(path) if hasattr(os.path, 'isreserved') else path.is_reserved()
    if path.suffix.lower() != '.xlsx' or ':' in path.name or reserved:
        raise ValueError('Choose a regular new .xlsx file.')
    output = path.parent.resolve(strict=True) / path.name
    if not output.parent.is_dir() or output.exists() or output.is_symlink():
        raise FileExistsError(f'Choose a new Excel output path in an existing folder: {output}')
    return output


def _node():
    root = Path.home() / '.cache' / 'codex-runtimes' / 'codex-primary-runtime' / 'dependencies' / 'node'
    node = Path(os.environ.get('CAXA_REPORT_NODE') or root / 'bin' / ('node.exe' if os.name == 'nt' else 'node'))
    if not node.is_absolute() or not node.is_file() or not (node.parent.parent / 'node_modules/@oai/artifact-tool').is_dir():
        raise RuntimeError('Excel operations require the local spreadsheet runtime. Set CAXA_REPORT_NODE to its absolute bin/node executable. No report written.')
    return node


def _excel(data, operation, cwd):
    if os.environ.get('CAXA_DESKTOP_XLSX') == 'local':
        from .local_excel import workbook
        return workbook(data, operation)
    try:
        proc = subprocess.run([str(_node()), str(Path(__file__).with_name('report.mjs')), str(operation)],
                              input=data, capture_output=True, cwd=cwd, timeout=120,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('Excel operation timed out. Nothing published.') from exc
    if proc.returncode:
        error = proc.stderr.decode('utf-8', 'replace').strip().splitlines()
        raise RuntimeError('Excel operation failed: ' + (error[-1][:300] if error else 'no workbook'))
    return proc.stdout


def _save_excel(output, report, check_source):
    data = json.dumps(report, ensure_ascii=False, allow_nan=False).encode('utf-8')
    if len(data) > 8 * 1024 * 1024:
        raise ValueError('Report exceeds 8 MiB of input. Select a smaller set.')
    with TemporaryDirectory(prefix='caxa-report-') as tmp:
        staged = Path(tmp) / 'report.xlsx'
        _excel(data, staged, tmp)
        saved = staged.read_bytes()

    def unchanged():
        if output.parent.resolve(strict=True) != output.parent:
            raise ValueError('Output directory changed. No report published.')
        check_source()

    exb._publish(saved, output, unchanged)
    return {'published': True, 'output_path': str(output), 'output_revision': exb._revision(saved)}


def _number(value):
    # Excel keeps only 15 significant digits. Preserve longer quantities as original text.
    if value is None:
        return None
    d = Decimal(value)
    return float(d) if len(d.normalize().as_tuple().digits) <= 15 else None


def _bom_report(table, stats):
    headers, rows = table['headers'], table['rows']
    cols, ambiguous = sheets._columns(headers, rows)
    unresolved = {r['row']: r['texts'] for r in table.get('unresolved', [])}
    missing = set(stats['unresolved_quantity_rows'])
    duplicate = set(stats['duplicate_serial_rows'])
    groups, details = {}, []
    for n, row in enumerate(rows, 1):
        part = _part(row, cols, ambiguous)
        issues = []
        if row is None:
            issues.append('单元格未定位：' + ' / '.join(unresolved.get(n, [])))
        if n in duplicate:
            issues.append('序号重复')
        if part['category'] == '待核对':
            issues.append('来源有歧义')
        qty = None if n in missing or n in duplicate else _number(part['quantity'])
        if qty is None and (n not in duplicate or n in missing):
            issues.append('数量未解析' if n in missing else '数量超出 Excel 精度')
        unit = part.get('unit') or '未标明'
        ids = []
        for kind, label in [('材料', part.get('material') or '未标明'), ('采购', part['category'])]:
            key = kind, label, unit
            if key not in groups:
                groups[key] = {'id': f'G{len(groups)+1:03d}', 'kind': kind, 'label': label,
                               'unit': unit, 'rows': 0, 'total': Decimal(0)}
            group = groups[key]
            ids.append(group['id'])
            group['rows'] += 1
            if qty is None or 'unit' in ambiguous:
                group['total'] = None
            elif group['total'] is not None:
                group['total'] += Decimal(part['quantity'])
        details.append([n, *(row or [''] * len(headers)), part['category'], qty, *ids, '；'.join(issues)])
    ordered = sorted(groups.values(), key=lambda g: (g['kind'], g['unit'], g['label']))
    for group in ordered:
        group['total'] = _number(group['total'])
    return {'headers': ['原行', *headers, '采购判定', '计入数量', '材料组', '采购组', '核对提示'],
            'rows': details, 'groups': ordered,
            'total': _number(stats['quantity_total']) if all(r[-4] is not None for r in details) else None}


def caxa_export_bom_excel(file_path: str, output_path: str, space_name: str | None = None,
                          source: sheets.SavedSource = 'offline', table_index: int = 0,
                          revision: str | None = None) -> dict:
    """Export a whole saved EXB BOM to a new .xlsx, with material and sourcing groups by unit.

    Offline uses cached display text. native_file requires CAXA 2027 and CRX 0.7. Optional revision
    must match caxa_read_bom for the same source. No active document edits, overwrites or purchases.
    Missing or ambiguous quantities stay unresolved. A group is not an approved procurement list.
    """
    if source not in sheets.SAVED_SOURCES:
        raise ValueError('Choose auto, offline or native_file for a saved EXB.')
    output = _output(output_path)
    path = exb._exb_path(file_path).resolve(strict=True)
    if path.suffix.lower() != '.exb' or ':' in path.name:
        raise ValueError('Use a regular EXB file.')
    sheet = sheets._snapshot(str(path), space_name, source, require_bom=True)
    if sheet['state'] != 'sheet_read':
        return {**sheet, 'published': False}
    sheets._guard_revision(sheet, revision, 0)
    source = sheet.get('source', source)
    result = {'published': False, 'source': source, **sheets._read_info(sheet), 'document_path': str(path), 'revision': sheet['revision'],
              'space_name': sheet['space_name'], 'table_index': table_index, 'scope': sheet['scope'],
              'reader_complete': sheet.get('reader_complete'), 'diagnostics': sheet.get('diagnostics', {})}
    if not sheet['tables']:
        return {**result, 'state': 'bom_not_found'}
    if not 0 <= table_index < len(sheet['tables']):
        raise ValueError('Choose an existing zero-based table_index.')
    table = sheet['tables'][table_index]
    if table.get('error') or not table['rows'] or not table['headers']:
        return {**result, 'state': 'bom_unresolved', 'reason': table.get('error') or 'empty_table'}
    headers, rows = table['headers'], table['rows']
    if len(rows) > 4096 or len(headers) > 128 or len(rows) * len(headers) > 32768:
        raise ValueError('BOM too large for a single export. No partial workbook published.')
    if any(r is not None and len(r) != len(headers) for r in rows):
        raise ValueError('Inconsistent BOM row width. No workbook published.')
    stats = sheets._statistics(headers, rows)
    report = _bom_report(table, stats)
    scope = '离线显示缓存' if source == 'offline' else '已保存的原生数据'
    if table.get('hidden'):
        scope += '，隐藏表'
    if stats['mixed_units']:
        scope += '，多种单位分别计算'
    if stats['ambiguous_columns']:
        scope += '，有重名列，请核对'
    report.update(title=f'{path.name}   {sheet["space_name"]}   第 {table_index + 1} 张明细表', scope=scope)
    original = sheet.get('file_revision', sheet['revision'])

    def check_source():
        if exb._revision(exb._read_bytes(path)) != original:
            raise ValueError('Source EXB changed. No workbook published.')

    receipt = _save_excel(output, report, check_source)
    return {**result, **receipt, 'state': 'bom_exported', 'statistics': stats, 'hidden': table.get('hidden'),
            'excel_total': report['total'], 'rows_to_check': [r[0] for r in report['rows'] if r[-1]],
            'procurement': [g for g in report['groups'] if g['kind'] == '采购']}
