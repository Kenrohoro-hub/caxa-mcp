"""Read-only installation, dependency and actual CRX capability checks."""
import hashlib
import importlib.metadata
import os
import platform
from pathlib import Path
import sys
import winreg

from . import __version__, delivery, plot_pdf, reports


def _info_component():
    # Registration is not a licence check. Never activate COM on a status request.
    try:
        clsid = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, r'CAXAInfo.EBInfo\CLSID')
        dll = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, rf'CLSID\{clsid}\InprocServer32')
        found = Path(dll.strip('"')).is_file()
    except OSError:
        found = False
    return {'registered_server_found': found, 'open_verified': False, 'enabled': False}


def _packages():
    versions = {}
    for package in ('mcp', 'ezdxf', 'ezexb', 'pywin32', 'pillow'):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def _installation(root, tool_count):
    """Check the local module file, never infer which binary a running host loaded."""
    manifest = root / 'BUILD-INFO.txt'
    bundled = root / 'crx' / 'CaxaNativeControl.crx'
    portable = manifest.exists() or bundled.parent.exists() or (root / 'runtime' / 'python.exe').is_file()
    module = bundled if portable else root / 'build' / 'native-2027-candidate' / bundled.name
    build = {}
    digest = None
    try:
        if manifest.is_file() and manifest.stat().st_size < 4096:
            lines = manifest.read_text('ascii').splitlines()
            values = dict(line.split(': ', 1) for line in lines)
            if len(values) == len(lines):
                build = values
        if (module.is_file() and module.resolve(strict=True) == module and
                0 < module.stat().st_size <= 32 * 1024 * 1024):
            digest = hashlib.sha256(module.read_bytes()).hexdigest()
    except (OSError, ValueError, RuntimeError):
        pass
    matches = bool(digest and digest == build.get('CRX SHA256', '').lower()) if portable else None
    consistent = (matches and build.get('Service version') == __version__ and
                  build.get('MCP tools') == str(tool_count)) if portable else None
    service = {'version': __version__, 'tool_count': tool_count, 'directory': str(root),
               'executable': sys.executable, 'python': platform.python_version(),
               'build_commit': build.get('Server commit'), 'expected_crx': '1.5',
               'manifest_consistent': consistent, 'crx_sha256': digest, 'crx_manifest_matches': matches}
    return service, dict(bundled_crx=str(module) if consistent else None,
                         candidate_crx=str(module) if digest and not portable else None)


def status(host, crx, names):
    service, paths = _installation(Path(__file__).resolve().parents[1], len(names))
    load_step, load_reason = 'load_crx', '请加载随包 CRX。'
    if service['manifest_consistent'] is False:
        load_step, load_reason = 'check_package', '便携包清单或 CRX 文件不匹配，请核对完整解压目录，不要加载该文件。'
    elif paths['candidate_crx']:
        load_reason = '源码版未连接 CRX，可核对 candidate_crx 指向的本地候选模块。'
    elif not paths['bundled_crx']:
        load_step, load_reason = 'locate_crx', '未找到配套 CRX，请检查候选构建或完整便携包。'
    packages = _packages()
    try:
        excel = {'runtime_found': True, 'executable': str(reports._node())}
    except RuntimeError:
        excel = {'runtime_found': False, 'reason': '缺少工作簿组件，请检查 CAXA_REPORT_NODE。'}
    pdf = dict(font_found=(Path(os.environ.get('SystemRoot', '')) / 'Fonts/msyh.ttc').is_file(),
               runtime_found=False, export_verified=False)
    try:
        pdf.update(executable=str(delivery._pdf_python()), runtime_found=True)
    except ValueError:
        pdf['reason'] = '请检查 CAXA_REPORT_PYTHON 和本机 PDF 组件。'
    actions = {}
    def add(action, *requirements, reader=True):
        reason = None
        if reader and not packages['ezexb']:
            reason = '缺少 ezexb 读取组件。'
        elif requirements:
            if not crx.get('plugin_connected') or crx.get('state') != 'ready':
                reason = {'host_not_running':'请先启动电子图板 2027。', 'plugin_not_connected':load_reason,
                          'installation_not_found':'未找到电子图板，请检查 CAXA_PATH。',
                          'host_not_unique_or_unverified':'未能唯一确认目标图板。',
                          'unsupported_host_version':'原生功能需要电子图板 2027 x64。'}.get(crx['state'],crx['state'])
            elif not set(requirements).issubset(crx.get('capabilities', [])):
                reason = '当前插件未声明所需能力，请检查 CRX 版本。'
        actions[action] = {'available': reason is None, 'reason': reason}
    add('offline_dxf', reader=False)
    add('offline_exb')
    add('search_projects')
    add('audit_project')
    add('compare_usage')
    add('inspect_papers','inspect_pages_copy')
    add('apply_title_template','replace_title_copy','inspect_title_copy','fill_copy')
    add('convert_exb_version','convert_version_copy','conversion_page_inventory',reader=False)
    add('replace_notes','inspect_text_copy','edit_text_copy')
    add('check_profile','inspect_profile_copy')
    add('transform_profile','inspect_profile_copy','transform_copy','profile_xy_guard')
    add('open_exb', 'open_exb', reader=False)
    add('read_saved_sheet', 'inspect_copy')
    add('fill_title', 'inspect_copy', 'fill_copy')
    add('edit_bom', 'inspect_copy', 'edit_bom_copy')
    add('clear_fields', 'inspect_copy', 'fill_copy', 'explicit_clear')
    add('clear_bom', 'inspect_copy', 'edit_bom_copy', 'explicit_clear')
    add('edit_bom_code', 'inspect_copy', 'edit_bom_copy', 'inspect_design_copy', 'audit_links_copy')
    add('sync_bom_from_titles', 'inspect_copy', 'fill_copy', 'edit_bom_copy', 'inspect_design_copy', 'audit_links_copy')
    add('renumber_drawing_set', 'inspect_copy', 'fill_copy', 'edit_bom_copy', 'inspect_design_copy', 'audit_links_copy')
    add('edit_rows', 'inspect_design_copy', 'audit_links_copy', 'edit_rows_copy')
    add('create_native_exb', 'draw_copy')
    add('draft_annotations', 'draw_copy', 'draft_annotations')
    add('read_native_profile', 'inspect_profile_copy')
    add('resize_circles', 'inspect_design_copy', 'resize_circles_copy')
    add('batch_print_pdf', 'inspect_paper_copy', 'plot_pdf_copy', 'plot_original_guard', 'plot_recovery_v2')
    plot = plot_pdf.runtime_status()
    if actions['batch_print_pdf']['available'] and not plot['available']:
        actions['batch_print_pdf'] = plot
    actions['review_pdf'] = dict(plot)
    add('publish_plot_set','plot_original_guard','inspect_paper_copy','plot_pdf_copy','plot_recovery_v2')
    if actions['publish_plot_set']['available'] and not plot['available']:
        actions['publish_plot_set']=plot
    if crx.get('pid') and actions['batch_print_pdf']['available']:
        blocker = plot_pdf.native.print_blocker(crx['pid'])
        if blocker:
            for action in ('batch_print_pdf', 'publish_plot_set'):
                actions[action] = dict(available=False, reason=blocker[1], code=blocker[0])
    add('replace_frame', 'inspect_design_copy', 'replace_frame_copy')
    actions['offline_bom_excel'] = {'available': excel['runtime_found'] and actions['offline_exb']['available'],
                                    'reason': excel.get('reason') or actions['offline_exb']['reason']}
    printing = actions['batch_print_pdf']
    step = 'ready' if printing['available'] else {
        'host_not_running':'launch_caxa', 'plugin_not_connected':load_step,
        'print_document_missing':'open_saved_work_drawing',
        'print_document_unsaved':'switch_to_saved_work_drawing',
        'print_dialog_active':'resolve_dialog',
        'host_not_unique_or_unverified':'verify_host',
    }.get(printing.get('code',crx['state']),'check_requirements')
    session = dict(next_action=step, reason=printing['reason'], **paths,
                   version_matches=crx.get('plugin_version')==service['expected_crx'] if crx.get('plugin_connected') else None)
    return {**host, 'service': service, 'crx': crx, 'print_session':session, 'packages': packages, 'excel': excel, 'profile_pdf': pdf, 'plot_pdf': plot,
            'information_component': _info_component(), 'actions': actions,
            'scope': '仅检查运行环境及已连接插件声明的能力，不代表图纸通过校验或 Excel、PDF 已实际导出。'}
