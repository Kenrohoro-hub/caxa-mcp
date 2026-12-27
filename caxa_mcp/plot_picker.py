"""Accept only the CAXA owner's Save dialog for the current CRX-generated PDF name."""
import ctypes
import os
from pathlib import Path

import pywintypes
import win32api
import win32con as con
import win32gui as gui
import win32process as process


_EN_CHANGE = 0x0300


def print_blocker(pid):
    """Read-only preflight. The CRX still verifies the actual document at submission."""
    from .caxa_controller import CAXAController
    try:
        frame = CAXAController().find_main_window([pid])
        if not frame:
            return 'print_window_missing', '请显示目标图板的主窗口。'
        if not gui.IsWindowEnabled(frame) or ctypes.windll.user32.GetLastActivePopup(ctypes.c_void_p(frame)) != frame:
            return 'print_dialog_active', '图板有活动弹窗，请先处理弹窗。'
        mdi = gui.FindWindowEx(frame, 0, 'MDIClient', None)
        child = mdi and gui.SendMessageTimeout(mdi, con.WM_MDIGETACTIVE, 0, 0, con.SMTO_ABORTIFHUNG, 1500)[1]
        title = child and gui.GetWindowText(child)
        if not title:
            return 'print_document_missing', '请先打开一张已保存的工作图。'
        if '*' in title:
            return 'print_document_unsaved', '当前图有未保存标记，可切换到已保存的工作图，保留当前修改。'
    except (pywintypes.error, OSError):
        return 'print_window_unverified', '无法确认图板窗口状态，请检查图板是否响应。'


def _text(edit):
    # GetWindowText on another process can return the *initial* filename even
    # after WM_SETTEXT. Read the edit itself and bound all cross-process calls.
    buf = ctypes.create_unicode_buffer(1024)
    result = ctypes.c_size_t()
    if not ctypes.windll.user32.SendMessageTimeoutW(ctypes.c_void_p(edit), con.WM_GETTEXT, len(buf), buf,
                                                   con.SMTO_ABORTIFHUNG, 1500, ctypes.byref(result)):
        raise ValueError('Cannot verify the PDF filename.')
    return buf.value


def _safe_class(hwnd):
    try:
        return gui.GetClassName(hwnd) if hwnd else ''
    except (OSError, pywintypes.error):
        return ''


def _is_owned_by(dialog, owner, pid, *, pulse=False, max_depth=5):
    """Return True when dialog is owned by owner through same-process owners."""
    cur = dialog
    for depth in range(max_depth):
        if not cur or not gui.IsWindow(cur):
            return False
        if process.GetWindowThreadProcessId(cur)[1] != pid and not (depth == 0 and pulse):
            return False
        parent = gui.GetWindow(cur, con.GW_OWNER)
        if not parent:
            return False
        if parent == owner:
            return process.GetWindowThreadProcessId(parent)[1] == pid
        cur = parent
    return False


def _is_pulse(dialog):
    if (_safe_class(dialog) != 'PulseFolderPickerWindow' or
            gui.GetWindowText(dialog) not in ('保存', 'Save')):
        return False
    other = process.GetWindowThreadProcessId(dialog)[1]
    handle = win32api.OpenProcess(con.PROCESS_QUERY_INFORMATION | con.PROCESS_VM_READ, False, other)
    try:
        return Path(process.GetModuleFileNameEx(handle, 0)).name.casefold() == 'pulse.exe'
    finally:
        handle.Close()


def _expected_pdf_name(value, expected):
    # Windows IFileSaveDialog may display only the stem when it hides known extensions.
    return value.casefold() in (expected.casefold(), Path(expected).stem.casefold())


def _filename(dialog, pid, expected_name=None):
    cls, title = gui.GetClassName(dialog), gui.GetWindowText(dialog)
    other = process.GetWindowThreadProcessId(dialog)[1]
    if cls == 'PulseFolderPickerWindow' and _is_pulse(dialog):
        ids = {102}
    elif (other == pid and cls == '#32770' and title.casefold() in
          ('另存为', '保存', '保存为', '保存文件', '输出pdf文件', 'save', 'save as')):
        ids = {1148, 1152}
    else:
        return None
    matches = []

    def collect(child, _):
        if gui.GetClassName(child) != 'Edit' or not gui.IsWindowVisible(child) or not gui.IsWindowEnabled(child):
            return True
        parent = gui.GetParent(child)
        grandparent = gui.GetParent(parent) if parent else 0
        child_id = gui.GetDlgCtrlID(child)
        parent_id = gui.GetDlgCtrlID(parent) if parent else 0
        parent_cls = _safe_class(parent)
        grandparent_cls = _safe_class(grandparent)
        grandparent_id = gui.GetDlgCtrlID(grandparent) if grandparent else 0
        # Traditional dialogs use fixed IDs; modern IFileSaveDialog uses
        # FloatNotifySink -> ComboBox -> Edit(1001) instead.
        if (child_id in ids or parent_id in ids or
                (cls == '#32770' and parent_cls == 'ComboBox' and
                 grandparent_cls == 'ComboBoxEx32' and grandparent_id in ids) or
                (cls == '#32770' and parent_cls == 'ComboBox' and
                 (grandparent_cls == 'FloatNotifySink' or child_id == 1001))):
            matches.append(child)
        return True

    gui.EnumChildWindows(dialog, collect, None)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1 and expected_name is not None:
        exact = []
        for child in matches:
            try:
                if _expected_pdf_name(_text(child), expected_name):
                    exact.append(child)
            except (OSError, ValueError, pywintypes.error):
                continue
        if len(exact) == 1:
            return exact[0]
    return None


def _active_mdi_child(owner):
    try:
        mdi = gui.FindWindowEx(owner, 0, 'MDIClient', None)
        if not mdi:
            return None, None
        child = ctypes.windll.user32.SendMessageW(ctypes.c_void_p(mdi), con.WM_MDIGETACTIVE, 0, 0)
        return mdi, child or None
    except (OSError, pywintypes.error):
        return None, None


def accept(pid: int, owner: int, staged: Path, result: Path, *, expected_child=None) -> bool:
    """False while waiting. Send IDOK only once and only to the verified picker."""
    dialog = ctypes.windll.user32.GetLastActivePopup(ctypes.c_void_p(owner))

    def matches():
        cross_process = bool(dialog and gui.IsWindow(dialog) and process.GetWindowThreadProcessId(dialog)[1] != pid)
        pulse = cross_process and expected_child and _is_pulse(dialog)
        mdi, child = _active_mdi_child(owner)
        return (dialog and dialog != owner and gui.IsWindow(dialog) and gui.IsWindowVisible(dialog)
                and gui.IsWindowEnabled(dialog) and not gui.IsWindowEnabled(owner)
                and (not cross_process or pulse) and _is_owned_by(dialog, owner, pid, pulse=pulse)
                and process.GetWindowThreadProcessId(owner)[1] == pid
                and mdi and child and (expected_child is None or child == expected_child) and gui.IsWindow(child) and gui.GetParent(child) == mdi
                and ctypes.windll.user32.GetLastActivePopup(ctypes.c_void_p(owner)) == dialog)

    if not matches():
        return False
    expected_name = staged.with_suffix('.pdf').name
    edit = _filename(dialog, pid, expected_name)
    if not edit or not _expected_pdf_name(_text(edit), expected_name):
        return False
    if (result != staged.parent / 'saved' / 'result.pdf' or result.parent.resolve(strict=True) != result.parent
            or os.path.lexists(result) or not matches()):
        raise ValueError('Unexpected PDF staging destination.')
    gui.SendMessageTimeout(edit, con.WM_SETTEXT, 0, str(result), con.SMTO_ABORTIFHUNG, 1500)
    if (_text(edit) != str(result) or not matches() or not gui.IsChild(dialog, edit)
            or result.parent.resolve(strict=True) != result.parent or os.path.lexists(result)):
        raise ValueError('PDF save target changed. No confirmation sent.')
    parent = gui.GetParent(edit)
    if _safe_class(parent) == 'ComboBox':
        try:
            ctrl_id = gui.GetDlgCtrlID(edit) & 0xFFFF
            wparam = (_EN_CHANGE << 16) | ctrl_id
            gui.SendMessageTimeout(parent, con.WM_COMMAND, wparam, edit,
                                   con.SMTO_ABORTIFHUNG, 1500)
        except (OSError, pywintypes.error):
            pass
    if (not matches() or not gui.IsChild(dialog, edit) or _text(edit) != str(result)
            or result.parent.resolve(strict=True) != result.parent or os.path.lexists(result)):
        raise ValueError('PDF save target or window changed. No confirmation sent.')
    gui.PostMessage(dialog, con.WM_COMMAND, con.IDOK, 0)
    return True
