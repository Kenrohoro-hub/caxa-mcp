"""User-invoked CRX maintenance and read-only discovery for CAXA 2027 x64."""

import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape


TARGET_VERSION = "1.6"
MODULE = "CaxaNativeControl.crx"
IDENTIFY = "CAXA_MCP_NATIVE_CONTROL"
DESCRIPTOR = "MdlCaxaMcpNativeControl.info"
RECEIPT = "caxa-mcp-crx.sha256"
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})")
SHA256 = re.compile(r"[0-9a-fA-F]{64}")
MAX_MODULE = 32 * 1024 * 1024
MAX_INFO = 64 * 1024


class MaintenanceError(ValueError):
    pass


def _entry(path: Path, *, directory: bool = False) -> bool:
    """Check every ancestor before accessing a project file or writing under it."""
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            return False
        expect_dir = directory or component != path
        expected_kind = stat.S_ISDIR if expect_dir else stat.S_ISREG
        if (not expected_kind(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or (not expect_dir and info.st_nlink != 1)):
            raise MaintenanceError(f"路径类型不符或存在文件链接，已停止维护。\n{component}")
    return True


def _read(path: Path, limit: int) -> bytes:
    if not _entry(path):
        raise FileNotFoundError(f"缺少文件。\n{path}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise MaintenanceError(f"文件为空或超出大小限制。\n{path}")
    return data


@dataclass(frozen=True)
class _Layout:
    store: Path
    modules: Path

    @property
    def descriptor(self) -> Path:
        return self.modules / DESCRIPTOR

    def module(self, version: str) -> Path:
        if not VERSION.fullmatch(version):
            raise MaintenanceError("插件版本须为主版本号.次版本号，例如 1.6。")
        return self.store / version / MODULE


def _layout() -> _Layout:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    if (os.name != "nt" or not local.is_absolute()
            or not re.fullmatch(r"[A-Za-z]:", local.drive)
            or not _entry(local, directory=True) or local.resolve(strict=True) != local
            or ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(local.anchor)) != 3):
        raise MaintenanceError("当前用户的 LOCALAPPDATA 必须是固定本机磁盘上的实际目录。")
    # New directories under AppData can be virtualized per packaged client.
    # The CAD process and independent MCP clients need the same physical file.
    home = Path.home()
    if (not home.is_absolute() or not re.fullmatch(r"[A-Za-z]:",home.drive)
            or not _entry(home,directory=True) or home.resolve(strict=True) != home
            or ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(home.anchor)) != 3):
        raise MaintenanceError("无法核实本地用户主目录。")
    return _Layout(home / ".caxa-mcp" / "2027" / "crx",
                   local / "CAXA" / "CAXA CAD 2027 (x64)" / "27.0" / "Modules")


def _descriptor(layout: _Layout, version: str) -> bytes:
    path = escape(str(layout.module(version)))
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<Informations ver="1.0"><Identify>{IDENTIFY}</Identify><FilePath>{path}</FilePath>'
        '<TemplateIDs><TemplateID>ID_DFT_TMPL</TemplateID></TemplateIDs>'
        '<Language><Lang>zh-CN</Lang></Language><PlatformVer>27.0</PlatformVer>'
        f'<ModuleVer>{version}.0.0</ModuleVer><AutoLoad>True</AutoLoad>'
        '<DisplayInfo><Default title="CAXA MCP Native Control" description="CAXA MCP managed module" />'
        '</DisplayInfo></Informations>'
    ).encode("utf-8")


def _xml(path: Path, data: bytes) -> ET.Element:
    # No DTD is needed for module records. Reject it before parsing entities.
    if b"<!DOCTYPE" in data.replace(b"\x00", b""):
        raise MaintenanceError(f"模块记录包含 DTD，无法安全核对。\n{path}")
    try:
        return ET.fromstring(data)
    except (ET.ParseError, ValueError, LookupError) as exc:
        raise MaintenanceError(f"无法解析模块记录，请在模块管理器中核对。\n{path}") from exc


def _record(layout: _Layout) -> str | None:
    path = layout.descriptor
    if not _entry(path):
        return None
    data = _read(path, MAX_INFO)
    module_ver = _xml(path, data).findtext("ModuleVer", "")
    version = module_ver.removesuffix(".0.0")
    if not VERSION.fullmatch(version) or data != _descriptor(layout, version):
        raise MaintenanceError(f"加载记录已更改或不属于本工具，请在模块管理器中核对。\n{path}")
    _receipt(layout.module(version))
    return version


def _check_conflicts(layout: _Layout) -> None:
    if not _entry(layout.modules, directory=True):
        return
    for path in layout.modules.iterdir():
        if path == layout.descriptor or path.suffix.casefold() != ".info":
            continue
        xml = _xml(path, _read(path, MAX_INFO))
        ids = [entry.text or "" for entry in xml.iter("Identify")]
        files = [Path((entry.text or "").strip(' \t\r\n"')) for entry in xml.iter("FilePath")]
        if (any(value.strip().casefold() == IDENTIFY.casefold() for value in ids)
                or any(file.name.casefold() == MODULE.casefold() or layout.store in file.parents
                       for file in files)):
            raise MaintenanceError(f"发现另一条 CRX 加载记录，请先在模块管理器中核对。\n{path}")


def _receipt(module: Path) -> str:
    path = module.with_name(RECEIPT)
    data = _read(path, 160)
    prefix = f"CAXA-MCP CRX {module.parent.name}\n".encode("ascii")
    match = re.fullmatch(rb"([0-9a-f]{64})\n", data[len(prefix):])
    if not data.startswith(prefix) or match is None:
        raise MaintenanceError(f"版本目录缺少有效的项目记录。\n{path}")
    return match[1].decode("ascii")


def _verify(module: Path) -> Path:
    expected = _receipt(module)
    data = _read(module, MAX_MODULE)
    if module.resolve(strict=True) != module:
        raise MaintenanceError("插件被重定向到其他实际目录，不能登记自动加载。")
    if hashlib.sha256(data).hexdigest() != expected:
        raise MaintenanceError(f"已配置的 CRX 摘要不符，请使用对应版本的可信包执行修复。\n{module}")
    _check_version(data, module.parent.name)
    return module


def managed_module(*, strict=False) -> Path | None:
    """Discovery can tolerate missing files. Startup must instead fail closed."""
    try:
        layout = _layout()
        version = _record(layout)
        _check_conflicts(layout)
        module = _verify(layout.module(version)) if version else None
        if _record(layout) != version:
            raise MaintenanceError("检查期间自动加载配置发生变化。")
        return module
    except (OSError, ValueError, RuntimeError):
        if strict:
            raise
    return None


def _check_version(data: bytes, version: str) -> None:
    versions = set(re.findall(rb'"plugin_version":"([^"]{1,20})"', data))
    if versions != {version.encode("ascii")}:
        raise MaintenanceError(f"CRX 未声明预期版本 {version}。")


def _package(root: Path) -> tuple[str, bytes]:
    module = root / "crx" / MODULE
    manifest = root / "BUILD-INFO.txt"
    if _entry(manifest):
        lines = _read(manifest, MAX_INFO).decode("ascii").splitlines()
        fields = [line.partition(":")[2].strip() for line in lines if line.startswith("CRX SHA256:")]
        if len(fields) != 1:
            raise MaintenanceError("BUILD-INFO.txt 必须包含唯一的 CRX SHA256 字段。")
        expected = fields[0]
    else:
        expected = _read(module.with_suffix(".crx.sha256"), 128).decode("ascii").strip()
    if not SHA256.fullmatch(expected):
        raise MaintenanceError("随包 CRX 的 SHA256 必须为 64 位 ASCII 十六进制。")
    data = _read(module, MAX_MODULE)
    if hashlib.sha256(data).hexdigest() != expected.lower():
        raise MaintenanceError("随包 CRX 摘要不符，请重新解压并核对原包。")
    _check_version(data, TARGET_VERSION)
    return expected.lower(), data


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _host_running() -> bool:
    # The snapshot exposes image names without opening or inspecting individual processes.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = kernel.CreateToolhelp32Snapshot
    snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    snapshot.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    first, next_entry = kernel.Process32FirstW, kernel.Process32NextW
    for function in (first, next_entry):
        function.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
        function.restype = wintypes.BOOL

    handle = snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _ProcessEntry(dwSize=ctypes.sizeof(_ProcessEntry))
        if not first(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            if info.szExeFile.casefold() == "cdraft_m.exe":
                return True
            if not next_entry(handle, ctypes.byref(info)):
                error = ctypes.get_last_error()
                if error != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(error)
                return False
    finally:
        close(handle)


def _require_closed() -> None:
    try:
        running = _host_running()
    except OSError as exc:
        raise MaintenanceError("无法确认图板是否已退出，本次维护已停止。") from exc
    if running:
        raise MaintenanceError("检测到正在运行的 CAXA 图板。请保存图纸并正常退出，再执行维护。")


@contextmanager
def _maintenance_lock(layout: _Layout):
    import win32event

    key = hashlib.sha256(os.fsencode(os.path.normcase(str(layout.store)))).hexdigest()
    handle = win32event.CreateMutex(None, False, rf"Global\CAXA-MCP-CRX-{key}")
    try:
        state = win32event.WaitForSingleObject(handle, 0)
        if state not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED):
            raise MaintenanceError("同一用户的另一项 CRX 维护正在进行，请稍后重试。")
        try:
            yield
        finally:
            win32event.ReleaseMutex(handle)
    finally:
        handle.Close()


@contextmanager
def startup_lock():
    with _maintenance_lock(_layout()):
        yield managed_module(strict=True)


def _write(stream, data: bytes) -> None:
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())


def _publish_file(path: Path, data: bytes, before_publish, *, replace: bool) -> None:
    if not _entry(path.parent, directory=True):
        raise MaintenanceError(f"目标目录已消失。\n{path.parent}")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".caxa-mcp-", suffix=".tmp",
                                     delete=False) as temp:
        staged = Path(temp.name)
        try:
            _write(temp, data)
            temp.close()
            before_publish()
            if replace:
                _entry(path)
                os.replace(staged, path)
            else:
                os.rename(staged, path)  # Windows refuses to replace an existing destination.
        finally:
            temp.close()
            staged.unlink(missing_ok=True)


def _prepare_module(module: Path, digest: str, data: bytes, *, repair: bool = False) -> None:
    if _entry(module.parent, directory=True):
        if _receipt(module) != digest:
            raise MaintenanceError(f"版本目录已有不同摘要，请保留旧文件并使用新的 CRX 版本号。\n{module.parent}")
        if repair and (not _entry(module) or hashlib.sha256(_read_for_repair(module)).hexdigest() != digest):
            def before_repair():
                if _receipt(module) != digest:
                    raise MaintenanceError("项目记录在维护期间发生变化，修复已停止。")
                _require_closed()

            _publish_file(module, data, before_repair, replace=_entry(module))
        _verify(module)
        return
    if repair:
        raise MaintenanceError("找不到对应的受管版本目录，请先执行 install。")
    _require_closed()
    module.parent.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=module.parent.parent, prefix=".caxa-mcp-") as temp:
        staging = Path(temp)
        receipt = f"CAXA-MCP CRX {module.parent.name}\n{digest}\n".encode("ascii")
        for path, contents in ((staging / MODULE, data), (staging / RECEIPT, receipt)):
            with path.open("xb") as stream:
                _write(stream, contents)
        if hashlib.sha256(_read(staging / MODULE, MAX_MODULE)).hexdigest() != digest:
            raise MaintenanceError("暂存插件摘要不符，已停止安装。")
        _require_closed()
        os.rename(staging, module.parent)


def _read_for_repair(module: Path) -> bytes:
    # A truncated or oversized owned file can be replaced by a verified package.
    with module.open("rb") as stream:
        return stream.read(MAX_MODULE + 1)


def _switch(layout: _Layout, current: str | None, target: str) -> Path:
    module = _verify(layout.module(target))
    if current == target:
        return module
    if not _entry(layout.modules, directory=True):
        if not _entry(layout.modules.parent, directory=True):
            raise MaintenanceError("未找到 CAXA 2027 当前用户配置，请先完成该用户的图板首次运行。")
        _require_closed()
        layout.modules.mkdir(exist_ok=True)

    def before_switch():
        _check_conflicts(layout)
        if _record(layout) != current:
            raise MaintenanceError("加载记录在维护期间发生变化，已停止切换。")
        _verify(module)
        _require_closed()

    _publish_file(layout.descriptor, _descriptor(layout, target), before_switch, replace=current is not None)
    if layout.descriptor.resolve(strict=True) != layout.descriptor:
        raise MaintenanceError("自动加载记录被系统重定向，请从普通 Windows 终端核对当前用户配置。")
    return module


def _version_number(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def _change(layout: _Layout, root: Path, command: str, version: str | None) -> str:
    _require_closed()
    current = _record(layout)
    if command == "uninstall":
        if current is None:
            return "当前没有受管加载记录。"
        if _record(layout) != current:
            raise MaintenanceError("加载记录在维护期间发生变化，已停止卸载。")
        _require_closed()
        layout.descriptor.unlink()
        return "已移除受管加载记录。各版本 CRX 仍保存在本机。"

    _check_conflicts(layout)
    if command == "rollback":
        if current is None or version is None or not VERSION.fullmatch(version):
            raise MaintenanceError("回滚需要现有受管配置及明确的旧版本号。")
        if _version_number(version) >= _version_number(current):
            raise MaintenanceError("回滚目标必须低于当前配置版本。")
        return f"已回滚加载记录。\n{_switch(layout, current, version)}"

    target = TARGET_VERSION
    if not _entry(layout.modules.parent, directory=True):
        raise MaintenanceError("未找到 CAXA 2027 当前用户配置，请先完成该用户的图板首次运行。")
    digest, data = _package(root)
    if command in ("install", "repair") and current not in (None, target):
        raise MaintenanceError("当前配置使用其他版本，请执行 upgrade 或使用当前版本的配套包。")
    if command == "upgrade":
        if current is None:
            raise MaintenanceError("暂无受管配置，请先执行 install。")
        if _version_number(target) < _version_number(current):
            raise MaintenanceError("随包版本低于当前版本，请使用 rollback 选择已校验的旧版。")
        _verify(layout.module(current))
    _prepare_module(layout.module(target), digest, data, repair=command == "repair")
    return f"已核对并配置 CRX {target}。\n{_switch(layout, current, target)}"


def _check(layout: _Layout, root: Path) -> None:
    current = _record(layout)
    _check_conflicts(layout)
    if current is None:
        print("当前没有受管加载记录，可使用纯便携模式。")
    else:
        print(f"受管 CRX {current} 已通过磁盘完整性校验。\n{_verify(layout.module(current))}")
    if _entry(layout.store, directory=True):
        for directory in sorted(layout.store.iterdir()):
            version = directory.name
            if version == current or not VERSION.fullmatch(version):
                continue
            try:
                _verify(layout.module(version))
            except (OSError, MaintenanceError) as exc:
                print(f"保留版本 {version} 未通过校验。\n{exc}")
            else:
                print(f"保留版本 {version} 已通过校验。")
    if _entry(root / "crx", directory=True) or _entry(root / "BUILD-INFO.txt"):
        _package(root)
        print(f"随包 CRX {TARGET_VERSION} 已通过摘要校验。")


def _verify_live(root: Path) -> dict:
    """Explicit local acceptance. Never use a drawing selected by the operator."""
    if __package__ in (None, ""):
        sys.path.insert(0, str(root))
    from caxa_mcp import __version__, connection, native
    from caxa_mcp.caxa_controller import _desktop_operation

    with _desktop_operation():
        installed = managed_module(strict=True)
        if installed is None:
            raise MaintenanceError("尚未配置自动加载，请先执行 install。")
        digest = connection.local_digest()
        if not digest or digest != connection._digest(installed):
            raise MaintenanceError("本机模块与当前程序不一致，未启动图板。")
        if (root/"runtime").is_dir() and _package(root)[0] != digest:
            raise MaintenanceError("随包文件校验不一致。")
        previous = native.caxa_native_status()
        if previous['state'] not in ('host_not_running', 'ready'):
            raise MaintenanceError(connection.diagnose(previous, digest=digest)['message'])
        sample = Path(previous['executable']).parents[1]/'Samples/Mng/Pic8.exb'
        original = _read(sample, MAX_MODULE)
        started = time.monotonic()
        status = native.ensure_native_ready()
        if status['state']!='ready':
            raise MaintenanceError(status.get('message') or "无法确认图板连接。")
        if (Path(status['module_path']) != installed or status['plugin_version'] != TARGET_VERSION
                or (previous['state']=='ready' and previous.get('session_id') != status['session_id'])):
            raise MaintenanceError("当前图板并非预期的受管会话。")
        receipt, _ = native.sheet_copy(original)
        final = native.caxa_native_status()
        if (receipt['state']!='sheet_read' or receipt.get('paper_count') != 1
                or not isinstance(receipt.get('scanned_entities'), int) or receipt['scanned_entities'] <= 0
                or final['state']!='ready' or any(item.get('session_id') != status['session_id']
                    or item.get('pid') != status['pid'] for item in (receipt,final))
                or _read(sample, MAX_MODULE)!=original or managed_module(strict=True)!=installed):
            raise MaintenanceError("未完成同一会话内的样图读回校验，请检查连接诊断。")
        return dict(state='sample_verified',service_version=__version__,crx=TARGET_VERSION,
                    module_sha256=digest,cold_start=previous['state']=='host_not_running',
                    elapsed_seconds=round(time.monotonic()-started,2),
                    sample='Pic8.exb',entities=receipt['scanned_entities'],source_unchanged=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CAXA 2027 x64 原生插件维护")
    commands = parser.add_subparsers(dest="command")
    for name, help_text in (
        ("install", "安装随包 CRX 并配置自动加载"),
        ("check", "只读检查本机配置和随包文件"),
        ("verify", "按需启动受管图板，核实实际加载路径及官方样图副本读回"),
        ("repair", "使用对应版本的随包 CRX 修复已受管文件"),
        ("upgrade", "切换到随包的新版本并保留旧版"),
        ("rollback", "切换到已保留的指定旧版本"),
        ("uninstall", "撤销受管加载记录并保留版本文件"),
    ):
        command = commands.add_parser(name, help=help_text, description=help_text)
        if name == "rollback":
            command.add_argument("version", metavar="VERSION", help="要恢复的旧版本号")
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        layout = _layout()
        root = Path(__file__).resolve().parents[1]
        if args.command == "check":
            _check(layout, root)
        elif args.command == "verify":
            print(json.dumps(_verify_live(root),ensure_ascii=False,indent=2))
        else:
            with _maintenance_lock(layout):
                print(_change(layout, root, args.command, getattr(args, "version", None)))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"CRX 维护失败。\n{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
