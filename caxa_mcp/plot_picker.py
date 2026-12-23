"""Accept only the CAXA owner's Save dialog for the current CRX-generated PDF name."""
import ctypes
import os
from pathlib import Path

import pywintypes
import win32api
import win32con as con
import win32gui as gui
import win32process as process


def _text(edit):
    # GetWindowText on another process can return the *initial* filename even
    # after WM_SETTEXT. Read the edit itself and bound all cross-process calls.
    buf = ctypes.create_unicode_buffer(1024)
    result = ctypes.c_size_t()
    if not ctypes.windll.user32.SendMessageTimeoutW(ctypes.c_void_p(edit), con.WM_GETTEXT, len(buf), buf,
                                                   con.SMTO_ABORTIFHUNG, 1500, ctypes.byref(result)):
        raise ValueError('Cannot verify the PDF filename.')
    return buf.value


def _filename(dialog, pid):
    cls, title = gui.GetClassName(dialog), gui.GetWindowText(dialog)
    other = process.GetWindowThreadProcessId(dialog)[1]
    if cls == 'PulseFolderPickerWindow' and title in ('保存', 'Save'):
        handle = win32api.OpenProcess(con.PROCESS_QUERY_INFORMATION | con.PROCESS_VM_READ, False, other)
        try:
            if Path(process.GetModuleFileNameEx(handle, 0)).name.lower() != 'pulse.exe':
                return None
        finally:
            handle.Close()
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
        # The native filename selector may wrap its Edit in ComboBox + ComboBoxEx32.
        if (gui.GetDlgCtrlID(child) in ids or gui.GetDlgCtrlID(parent) in ids or
                (cls == '#32770' and gui.GetClassName(parent) == 'ComboBox'
                 and gui.GetClassName(gui.GetParent(parent)) == 'ComboBoxEx32'
                 and gui.GetDlgCtrlID(gui.GetParent(parent)) in ids)):
            matches.append(child)
        return True

    gui.EnumChildWindows(dialog, collect, None)
    return matches[0] if len(matches) == 1 else None


def _active_mdi_child(owner):
    try:
        mdi = gui.FindWindowEx(owner, 0, 'MDIClient', None)
        if not mdi:
            return None, None
        child = ctypes.windll.user32.SendMessageW(ctypes.c_void_p(mdi), con.WM_MDIGETACTIVE, 0, 0)
        return mdi, child or None
    except (OSError, pywintypes.error):
        return None, None


def accept(pid: int, owner: int, staged: Path, result: Path) -> bool:
    """False while waiting. Send IDOK only once and only to the verified picker."""
    dialog = ctypes.windll.user32.GetLastActivePopup(ctypes.c_void_p(owner))

    def matches():
        mdi, child = _active_mdi_child(owner)
        return (dialog and dialog != owner and gui.IsWindow(dialog) and gui.IsWindowVisible(dialog)
                and gui.IsWindowEnabled(dialog) and not gui.IsWindowEnabled(owner)
                and gui.GetWindow(dialog, con.GW_OWNER) == owner
                and process.GetWindowThreadProcessId(owner)[1] == pid
                and mdi and child and gui.IsWindow(child) and gui.GetParent(child) == mdi
                and ctypes.windll.user32.GetLastActivePopup(ctypes.c_void_p(owner)) == dialog)

    if not matches():
        return False
    edit = _filename(dialog, pid)
    if not edit or _text(edit).casefold() != staged.with_suffix('.pdf').name.casefold():
        return False
    if (result != staged.parent / 'saved' / 'result.pdf' or result.parent.resolve(strict=True) != result.parent
            or os.path.lexists(result) or not matches()):
        raise ValueError('Unexpected PDF staging destination.')
    gui.SendMessageTimeout(edit, con.WM_SETTEXT, 0, str(result), con.SMTO_ABORTIFHUNG, 1500)
    if (_text(edit) != str(result) or not matches() or not gui.IsChild(dialog, edit)
            or result.parent.resolve(strict=True) != result.parent or os.path.lexists(result)):
        raise ValueError('PDF save target changed. No confirmation sent.')
    gui.PostMessage(dialog, con.WM_COMMAND, con.IDOK, 0)
    return True
