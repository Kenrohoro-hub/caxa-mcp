"""Read-only CAXA 2027 CRX service. No DXF or desktop automation fallback."""
import json
import math
from pathlib import Path
import sys
import time
from uuid import UUID, uuid4

import pywintypes
import win32api
import win32file
import win32pipe
from mcp.server.fastmcp import FastMCP

from . import exb_workflow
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

    Results include the drawing path, space name, circle geometry and whether the scan was limited.
    To retrieve a pending receipt, use caxa_native_status with the returned request_id.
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


def verify_current_circles(file_path: str, space_id: int) -> dict:
    """Compare a complete CRX read with the independently decoded disk snapshot."""
    def fail(reason, **fields):
        return {'state': 'not_verified', **fields, 'reason': reason}

    try:
        path = Path(file_path).expanduser().resolve(strict=True)
        baseline = exb_workflow.inspect_exb(str(path), space_id=space_id, limit=64)
    except (OSError, RuntimeError, ValueError) as exc:
        return fail('exb_baseline_unavailable', detail=str(exc))
    space = next(space['name'] for space in baseline['spaces'] if space['space_id'] == space_id)
    expected = baseline['circles']
    report = {'expected_path': str(path), 'expected_space': space, 'space_id': space_id,
              'disk_revision': baseline['revision'], 'expected_circle_count': expected['match_count']}
    if not baseline['circle_edit_coverage']:
        return fail('exb_baseline_incomplete', **report)
    if not expected['items'] or expected['next_offset'] is not None:
        return fail('baseline_requires_1_to_64_circles', **report)

    receipt = caxa_native_query()
    if receipt['state'] != 'queried':
        return fail(receipt.get('reason', receipt['state']), **report,
                    query_state=receipt['state'], request_id=receipt.get('request_id'))
    if 'document_path' not in receipt or 'space_name' not in receipt:
        return fail('plugin_update_required', **report)
    actual_path = receipt['document_path']
    report.update(document_path=actual_path, space_name=receipt['space_name'], request_id=receipt.get('request_id'))
    try:
        active_path = Path(actual_path or '')
        is_expected = active_path.is_absolute() and active_path.resolve(strict=True) == path
    except (OSError, RuntimeError, TypeError, ValueError):
        is_expected = False
    if not is_expected:
        return fail('different_or_unsaved_document', **report)
    if receipt['space_name'] != space:
        return fail('drawing_space_mismatch', **report)
    if receipt.get('truncated') is not False:
        return fail('native_query_incomplete', **report)

    actual = receipt.get('circles')
    if not isinstance(actual, list):
        return fail('invalid_circle_receipt', **report)
    report['circle_count'] = len(actual)
    if len(actual) != expected['match_count']:
        return fail('circle_count_mismatch', **report)
    try:
        unmatched = [(*circle['center'], circle['radius']) for circle in actual]
        if not all(len(c) == 4 and all(type(v) in (int, float) and math.isfinite(v) for v in c)
                   and c[3] > 0 for c in unmatched):
            return fail('invalid_circle_receipt', **report)
    except (KeyError, TypeError, OverflowError):
        return fail('invalid_circle_receipt', **report)

    # Pair each circle once; CRX and the disk reader need not use the same iteration order.
    for circle in expected['items']:
        target = (*circle['center'], circle['diameter'] / 2)
        for index, candidate in enumerate(unmatched):
            if all(exb_workflow._close(a, b) for a, b in zip(target, candidate)):
                unmatched.pop(index)
                break
        else:
            return fail('circle_geometry_mismatch', **report, unmatched_disk_circle=circle)
    try:
        unchanged = exb_workflow._revision(exb_workflow._read_bytes(path)) == baseline['revision']
    except (OSError, ValueError):
        unchanged = False
    if not unchanged:
        return fail('exb_baseline_changed', **report)
    return {'state': 'circles_verified', **report}


def main():
    if sys.argv[1:] == ['--check']:
        result = caxa_native_status()
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0 if result.get('plugin_connected') else 1
    if len(sys.argv) == 4 and sys.argv[1] == '--verify-circles':
        try:
            space_id = int(sys.argv[3])
        except ValueError:
            raise SystemExit('SPACE_ID must be an integer from caxa_inspect_exb.') from None
        result = verify_current_circles(sys.argv[2], space_id)
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0 if result['state'] == 'circles_verified' else 1
    if sys.argv[1:]:
        raise SystemExit('Usage: run-native.cmd [--check | --verify-circles EXB_PATH SPACE_ID]')
    mcp.run(transport='stdio')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
