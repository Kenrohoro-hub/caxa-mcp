"""Read-only CAXA 2027 CRX service. No DXF or desktop automation fallback."""
import json
from pathlib import Path
import sys
import time
from uuid import UUID, uuid4

import pywintypes
import win32api
import win32file
import win32pipe
from mcp.server.fastmcp import FastMCP

from .caxa_controller import CAXAController

mcp = FastMCP("caxa-native")
_ZERO = "0" * 32


def _key(value):
    key = UUID(value)
    if key.version != 4:
        raise ValueError("request_id must be a UUIDv4")
    return key.hex


def _host():
    controller = CAXAController()
    path = Path(controller.caxa_path)
    installed = path.is_file() and path.name.lower() == 'cdraft_m.exe'
    base = dict(installed=installed, host_running=False, plugin_connected=False, executable=str(path))
    if not installed:
        return {**base, 'state': 'installation_not_found'}
    try:
        major = win32api.GetFileVersionInfo(str(path), '\\')['FileVersionMS'] >> 16
    except pywintypes.error:
        return {**base, 'state': 'host_version_unverified'}
    if major != 27:
        return {**base, 'state': 'unsupported_host_version', 'file_major_version': major}
    pids, unverified = controller.matching_processes()
    if unverified or len(pids) > 1:
        return {**base, 'state': 'host_not_unique_or_unverified', 'host_running': bool(pids) or None}
    return {**base, 'host_running': bool(pids), 'pid': pids[0] if pids else None,
            'state': 'host_found' if pids else 'host_not_running'}


class PipeFailure(Exception):
    def __init__(self, state, attempted=False):
        self.state, self.attempted = state, attempted
        super().__init__(state)


def _exchange(pid, op, key, timeout=1.0):
    name = rf'\\.\pipe\caxa-mcp-crx-v2-{pid}'
    deadline = time.monotonic() + timeout
    while True:
        try:
            # Explicit data rights; identification-only SQOS. Do not grant pipe-instance creation.
            h = win32file.CreateFile(name, 0x100083, 0, None, 3, 0x110000, None)
            break
        except pywintypes.error as e:
            if e.winerror == 231 and time.monotonic() < deadline:
                time.sleep(.025)
                continue
            raise PipeFailure({2:'plugin_not_connected', 231:'pipe_busy', 5:'pipe_access_denied'}.get(e.winerror, 'pipe_open_failed')) from e
    attempted = False
    try:
        if win32pipe.GetNamedPipeServerProcessId(h) != pid:
            raise PipeFailure('wrong_pipe_owner')
        data = json.dumps([op, key], separators=(',', ':')).encode('ascii')
        attempted = True
        win32file.WriteFile(h, data)
        while time.monotonic() < deadline:
            _, available, _ = win32pipe.PeekNamedPipe(h, 0)
            if available:
                if available > 16384:
                    raise ValueError('reply too large')
                _, raw = win32file.ReadFile(h, available)
                reply = json.loads(raw)
                if not isinstance(reply, dict) or reply.get('protocol') != 2 or reply.get('pid') != pid or reply.get('request_id') != key or not isinstance(reply.get('state'), str):
                    raise ValueError('invalid receipt')
                return reply
            time.sleep(.015)
        raise PipeFailure('receipt_timeout', attempted)
    except (pywintypes.error, ValueError, UnicodeError) as e:
        raise PipeFailure('receipt_unavailable', attempted) from e
    finally:
        h.Close()


@mcp.tool()
def caxa_native_status(request_id: str | None = None) -> dict:
    """Check the real CAXA process, CRX connection, or the receipt for a specific query."""
    key = _key(request_id) if request_id else _ZERO
    host = _host()
    if host['state'] != 'host_found':
        return host
    try:
        receipt = _exchange(host['pid'], 'status', key)
    except PipeFailure as e:
        return {**host, 'state': e.state, 'request_id': key if request_id else None}
    return {**host, **receipt, 'plugin_connected': True}


@mcp.tool()
def caxa_native_query(request_id: str | None = None) -> dict:
    """Read up to 64 circles in the active CAXA drawing space via CRX. No edits, saves, or document switches.

    Results include drawing coordinates and whether the scan was limited. To retrieve a pending
    receipt, use caxa_native_status with the returned request_id.
    """
    key = _key(request_id) if request_id is not None else uuid4().hex
    host = _host()
    if host['state'] != 'host_found':
        return {**host, 'request_id': key, 'execution': 'not_started'}
    pid = host['pid']
    try:
        receipt = _exchange(pid, 'query', key)
    except PipeFailure as e:
        return {'state': 'outcome_unknown' if e.attempted else 'not_started', 'reason': e.state, 'request_id': key, 'pid': pid}
    deadline = time.monotonic() + 12
    while receipt['state'] in ('queued', 'running') and time.monotonic() < deadline:
        time.sleep(.12)
        try:
            receipt = _exchange(pid, 'status', key)
        except PipeFailure:
            continue  # Poll the same request; never enqueue a duplicate.
    if receipt['state'] in ('queued', 'running'):
        try:
            receipt = _exchange(pid, 'cancel_queued', key)
        except PipeFailure:
            return {'state':'outcome_unknown', 'request_id':key, 'pid':pid}
    if receipt['state'] == 'unknown_request':
        return {**receipt, 'state': 'outcome_unknown'}
    return receipt


def main():
    if sys.argv[1:] == ['--check']:
        result = caxa_native_status()
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0 if result.get('plugin_connected') else 1
    if sys.argv[1:]:
        raise SystemExit('Usage: python -m caxa_mcp.native [--check]')
    mcp.run(transport='stdio')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
