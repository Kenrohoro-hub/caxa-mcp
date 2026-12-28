"""Read-only handshake evidence plus explicit startup for managed installations."""
import hashlib
from pathlib import Path
import re
import time

import pywintypes
import win32api
import win32con
import win32file
import win32gui
import win32process

from .caxa_controller import CAXAController, _desktop_operation

EXPECTED_CRX = '1.6'

_TRANSPORT = frozenset('ready host_not_running installation_not_found host_version_unverified '
                       'unsupported_host_version host_not_unique_or_unverified plugin_not_connected '
                       'pipe_busy pipe_access_denied pipe_open_failed wrong_pipe_owner receipt_timeout '
                       'receipt_unavailable'.split())


def local_digest():
    root = Path(__file__).resolve().parents[1]
    folder = 'crx' if (root/'runtime').is_dir() else 'build/native-2027-candidate'
    return _digest(root/folder/'CaxaNativeControl.crx')


def _digest(path):
    # Compare the file at the reported path, not the process memory image.
    try:
        if (path.is_absolute() and not path.drive.startswith('\\')
                and win32file.GetDriveType(path.anchor) == win32file.DRIVE_FIXED
                and path.resolve(strict=True) == path and path.is_file()
                and 0 < path.stat().st_size <= 32 * 1024 * 1024):
            return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, RuntimeError, pywintypes.error):
        pass
    return None


def _observe(pid, executable):
    handle = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ, False, pid)
    try:
        if Path(win32process.GetModuleFileNameEx(handle, 0)) != Path(executable):
            return {'inspection': 'host_changed'}
        created = win32process.GetProcessTimes(handle)['CreationTime'].timestamp()
        modules = []
        for address in win32process.EnumProcessModules(handle):
            path = Path(win32process.GetModuleFileNameEx(handle, address))
            if path.name.casefold() in ('caxanativecontrol.crx', 'caxatestonly.crx'):
                modules.append({'path': str(path), 'disk_sha256': _digest(path),
                                'test_only': path.name.casefold() == 'caxatestonly.crx'})
        frame = CAXAController().find_main_window([pid])
        blocked = bool(frame and not win32gui.IsWindowEnabled(frame))
        dialog = CAXAController._owned_dialog(frame) if blocked else None
        dialog_kind = None
        if dialog and win32process.GetWindowThreadProcessId(dialog)[1] == pid:
            dialog_kind = 'new_drawing' if win32gui.GetWindowText(dialog) == '新建' else 'other'
        if win32process.GetExitCodeProcess(handle) != 259:
            return {'inspection': 'host_changed'}
        return dict(inspection='ok', host_age_seconds=int(time.time()-created),
                    main_window=bool(frame), window_disabled=blocked, dialog_kind=dialog_kind, modules=modules)
    finally:
        handle.Close()


def diagnose(crx, expected=EXPECTED_CRX, digest=None):
    """Keep raw protocol errors separate from inferred startup and module states."""
    state = crx['state']
    evidence = {}
    if crx.get('pid') and crx.get('executable'):
        try:
            evidence = _observe(crx['pid'], crx['executable'])
        except (OSError, pywintypes.error) as exc:
            evidence = {'inspection': 'access_denied' if getattr(exc, 'winerror', None) == 5 else 'unknown'}
    modules = evidence.get('modules', [])
    regular = [m for m in modules if not m.get('test_only')]
    if 'modules' in evidence:
        evidence['test_module_count'] = len(modules)-len(regular)
    if len(regular) == 1 and digest and regular[0]['disk_sha256']:
        evidence['disk_matches_package'] = regular[0]['disk_sha256'] == digest

    def result(code, action, text):
        return dict(state=code, next_action=action, message=text,
                    transport=state if state in _TRANSPORT else 'unknown', **evidence)

    if state == 'host_not_running':
        return result(state, 'launch_caxa', '图板未启动。')
    if state == 'installation_not_found':
        return result(state, 'check_installation', '未找到图板，请检查 CAXA_PATH。')
    if state == 'host_not_unique_or_unverified':
        return result('multiple_hosts' if crx.get('matching_count', 0) > 1 else state,
                      'verify_host', '未能唯一确认目标图板，请核对实例和权限。')
    if evidence.get('inspection') == 'host_changed' or state == 'wrong_pipe_owner':
        return result('host_changed', 'verify_host', '目标进程或管道归属已变化，不要操作当前实例。')
    if state == 'pipe_access_denied':
        return result('access_denied', 'check_permissions', '通信被拒绝，请核对图板和客户端的运行身份及权限。')
    if evidence.get('inspection') == 'access_denied':
        return result('inspection_denied', 'check_permissions', '无权核对加载模块，不能据此判定插件未加载。')
    if evidence.get('inspection') == 'unknown':
        return result('unknown', 'check_connection', '无法核实图板进程或加载模块，请重新检测。')
    if len(regular) > 1:
        return result('module_conflict', 'check_modules', '发现多个正式名称的候选模块，请核对加载路径。')
    if evidence.get('window_disabled'):
        if evidence.get('dialog_kind') == 'new_drawing':
            return result('host_blocked', 'resolve_dialog', '图板正等待“新建”对话框，不能据此判定插件加载失败。')
        return result('host_blocked', 'resolve_dialog', '图板主窗口不可用，请检查是否有阻塞弹窗。')
    if state == 'pipe_busy':
        return result(state, 'wait_and_recheck', '通信繁忙，稍后重查状态，不要重载或重发任务。')
    if modules and not regular and state in ('plugin_not_connected', 'ready'):
        if state == 'plugin_not_connected' and 0 <= evidence['host_age_seconds'] < 15:
            return result('host_starting_possible', 'wait_and_recheck', '仅看到测试模块，等待正式模块初始化。')
        return result('test_modules_only', 'check_modules', '仅发现测试模块，未确认正式 CRX。请核对正式模块路径，勿重载测试模块。')
    if crx.get('plugin_connected') and state == 'ready':
        if crx.get('plugin_version', expected) != expected or (crx.get('pid') and not crx.get('plugin_version')):
            return result('plugin_version_mismatch', 'check_version', '已连接，插件版本与当前程序不一致。')
        if evidence.get('disk_matches_package') is False:
            return result('module_differs', 'check_modules', '已连接，但加载路径上的文件与配套模块摘要不同。')
        if crx.get('executable') and crx.get('pid'):
            if (len(regular)!=1 or not isinstance(crx.get('module_path'),str)
                    or Path(crx['module_path']) != Path(regular[0]['path']) or not regular[0]['disk_sha256']
                    or not re.fullmatch('[0-9a-f]{32}', str(crx.get('session_id','')))
                    or 'session_guard' not in crx.get('capabilities',[])):
                return result('module_unverified','check_modules','不能核实当前插件的加载路径或会话。')
            if not evidence.get('main_window'):
                return result('window_missing','wait_and_recheck','等待图板主窗口就绪。')
        if crx.get('operation_busy'):
            return result('operation_busy','wait_and_recheck','图板正在执行另一项操作，等待完成。')
        return result('ready', 'ready', '插件通信正常。')
    if state == 'receipt_timeout':
        return result('plugin_unresponsive', 'check_receipt', '通信已建立但状态响应超时，请勿重复提交。')
    if state == 'plugin_not_connected':
        if evidence.get('inspection') == 'ok':
            if 0 <= evidence['host_age_seconds'] < 15:
                return result('plugin_starting_possible' if modules else 'host_starting_possible',
                              'wait_and_recheck', '图板刚启动，插件可能仍在初始化，稍后重查状态。')
            if modules:
                return result('loaded_without_pipe', 'check_initialization',
                              '已发现加载模块但未找到通信管道。请保留诊断，勿重复加载。')
            if evidence['main_window']:
                return result('plugin_not_detected', 'check_modules', '未发现已知名称的模块或通信管道，请核对模块路径。')
    return result('unknown', 'check_connection', '未能确认连接状态，请核对原始错误，不要盲目重载。')


def after_launch(host, probe, timeout=15, *, first=None):
    """Bound retry starts; a final in-flight status probe has its own timeout."""
    deadline = time.monotonic() + timeout
    digest = local_digest()
    attempts = 0
    while True:
        crx = first if attempts == 0 and first is not None else probe()
        attempts += 1
        pid = crx.get('pid')
        if pid and host.get('pids') != [pid]:
            info = dict(state='host_changed', next_action='verify_host', transport=crx['state'],
                        message='启动目标和连接进程不一致，请重新核对图板。')
            break
        info = diagnose(crx, digest=digest)
        startup_dialog = info['state']=='host_blocked' and 0 <= info['host_age_seconds'] < 15
        recovering = attempts < 4 and crx['state'] in ('receipt_timeout','receipt_unavailable','plugin_not_connected') \
            and info['state'] in ('loaded_without_pipe','plugin_unresponsive','unknown')
        if not pid or not (recovering or startup_dialog or info['next_action'] == 'wait_and_recheck'):
            break
        left = deadline - time.monotonic()
        if left <= 0:
            info['wait_expired'] = True
            break
        time.sleep(min(0.6, left))
        if time.monotonic() >= deadline:
            info['wait_expired'] = True
            break
    return dict(host, connection=dict(info, attempts=attempts),
                native_ready=info['state']=='ready', crx=crx)


def _startup_copy(executable):
    """Open a dedicated copy, never the user's project or an edited previous copy."""
    sample = Path(executable).parents[1]/'Samples/Mng/Pic8.exb'
    digest = _digest(sample)
    if not digest:
        raise ValueError('缺少图板自带的 Pic8.exb 启动样图，请检查 CAXA 安装。')
    folder = Path.home()/'.caxa-mcp'/'work'
    for item in (folder.parent, folder):
        if not item.is_absolute() or item.resolve() != item:
            raise ValueError('启动工作目录被重定向。')
        item.mkdir(exist_ok=True)
    target = folder/f'工作图-{digest[:16]}.exb'
    if not target.exists():
        with target.open('xb') as stream:
            stream.write(sample.read_bytes())
    if _digest(target)!=digest or target.stat().st_nlink!=1:
        raise ValueError('工作图副本已变化，保留现有文件并停止自动启动。')
    return str(target)


def launch(controller, probe, *, explicit=True):
    """Only a verified, user-installed profile opts into automatic cold start."""
    from .plugin_manager import startup_lock
    with _desktop_operation():
        initial = probe()
        if initial['state']=='host_not_running':
            with startup_lock() as module:
                if module is not None:
                    digest = local_digest()
                    if not digest or _digest(module)!=digest:
                        raise ValueError('已安装插件与当前程序不一致，请核对版本并修复。')
                    host = controller.launch(startup_copy=_startup_copy(initial['executable']))
                elif explicit:
                    host = controller.launch()
                else:
                    return dict(crx=initial, native_ready=False, connection=dict(state='setup_required',
                                message='请先配置 CRX 自动加载，或在图板中手动加载配套插件。',next_action='configure_crx'))
            return after_launch(host, probe)
        if initial.get('pid'):
            return after_launch(controller.get_status(), probe, first=initial)
        return dict(controller.get_status(), crx=initial, native_ready=False, connection=diagnose(initial))


def redacted(status):
    """Allowlist only; never copy host titles, process paths, receipts or exceptions."""
    report = status['connection']
    service = status['service']
    version = status['crx'].get('plugin_version')
    if not isinstance(version, str) or not re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{1,3}){1,2}', version):
        version = None
    return dict(service_version=service['version'], expected_crx=service['expected_crx'],
                plugin_version=version,
                manifest_consistent=service['manifest_consistent'],
                module_count=len(report['modules']) if 'modules' in report else None,
                **{k: report[k] for k in ('state', 'next_action', 'transport', 'inspection',
                                          'main_window', 'window_disabled', 'dialog_kind', 'host_age_seconds', 'test_module_count',
                                          'disk_matches_package') if k in report})
