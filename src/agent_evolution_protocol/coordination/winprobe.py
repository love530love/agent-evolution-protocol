"""Read-only adapter for the optional ``aep-winprobe`` native sidecar.

Why this exists
---------------
Our ctypes command-line reader has to dereference a ``UNICODE_STRING`` pointer
returned by ``NtQueryInformationProcess``.  In-process dereferencing of a
pointer that lies outside the caller's own buffer is a memory-safety hazard
that can terminate the *host* Python interpreter.  The Rust sidecar does the
same queries inside a short-lived child process with strict bounds checks and
handshakes back JSON with schema ``aep-winprobe-v1``.

Trust & failure contract
------------------------
* Strictly read-only.  This module never terminates or signals a process and
  never writes to the target system; it only opens processes with
  ``PROCESS_QUERY_LIMITED_INFORMATION``.
* Binary trust is enforced in code, not left to deployment hygiene: the
  sidecar is NEVER executed without an expected SHA-256 (argument or
  ``AEP_WINPROBE_SHA256``) matching the executable file.  Missing hash,
  mismatched hash, or missing binary all fall back to the ctypes reader
  (``source="ctypes"``, ``fallback_reason=...``).  No ``PATH`` lookup is done.
* The sidecar is an *optimisation/isolation*, not a dependency of correctness:
  non-zero exit, timeout, garbage/truncated JSON, wrong schema/version or
  invalid process entries all fall back to a bounds-checked ctypes reader and
  record ``source="ctypes"`` plus the exact ``fallback_reason``.
* ``access_denied`` / ``exited`` command lines stay ``None`` with an explicit
  ``command_line_status``.  They are NEVER collapsed into ``""`` ("looked and
  found nothing").
* Restart Manager errors raise :class:`WinprobeError`; an RM failure is never
  reported as an empty holder list.
* No network imports, no resident daemon, no port scanning.  One short-lived
  child per call, ``CREATE_NO_WINDOW`` + hidden ``STARTUPINFO`` on Windows.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

SCHEMA = "aep-winprobe-v1"
EXPECTED_TOOL_VERSION = "0.1.0"
ENV_BINARY = "AEP_WINPROBE_PATH"
ENV_SHA256 = "AEP_WINPROBE_SHA256"
DEFAULT_TIMEOUT = 5.0

# Module-level platform flag (patched in unit tests; never patch os.name).
WIN32_PLATFORM = os.name == "nt"

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PROCESS_COMMAND_LINE_INFORMATION = 60
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_PARAMETER = 87
ERROR_NOT_FOUND = 1168
STATUS_SUCCESS = 0
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
STATUS_BUFFER_TOO_SMALL = 0xC0000023
STATUS_ACCESS_DENIED = 0xC0000022
INITIAL_CMD_BUF = 65536
MAX_CMD_BUF = 1024 * 1024

ALLOWED_PROCESS_STATUS = frozenset({"ok", "open_failed", "access_denied", "exited"})
ALLOWED_CMD_STATUS = frozenset({
    "ok", "empty", "access_denied", "query_failed", "invalid_string",
    "too_large", "exited", "open_failed",
})


class WinprobeError(RuntimeError):
    """Raised when the sidecar (or an RM query) cannot be trusted."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_binary(binary=None) -> Path | None:
    """Locate ``aep-winprobe.exe`` without PATH lookup or network probing.

    An explicit ``binary`` argument (including an empty string) is
    authoritative: if ``binary`` is not ``None`` and that exact file does not
    exist (or the string is blank) we return ``None`` rather than silently
    substituting a different executable.
    """
    if binary is not None:
        text = str(binary).strip()
        if not text:
            return None
        p = Path(text)
        return p.resolve() if p.is_file() else None
    env_path = os.environ.get(ENV_BINARY)
    if env_path:
        p = Path(env_path)
        return p.resolve() if p.is_file() else None
    repo_root = Path(__file__).resolve().parents[3]
    native_dir = repo_root / "native" / "aep-winprobe" / "target"
    candidates = [
        str(native_dir / "x86_64-pc-windows-msvc" / "release" / "aep-winprobe.exe"),
        str(native_dir / "release" / "aep-winprobe.exe"),
    ]
    for item in candidates:
        p = Path(item)
        if p.is_file():
            return p.resolve()
    return None


def _no_window_kwargs() -> dict:
    if os.name != "nt":
        return {}
    kwargs: dict = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = si
    except Exception:
        pass
    return kwargs


def _reject_json_constant(value: str):
    raise ValueError(f"non-finite JSON constant forbidden: {value}")


def _validate_process_entry(item) -> None:
    if not isinstance(item, dict):
        raise WinprobeError("invalid_process_entry", "entry is not an object")
    pid, ppid = item.get("pid"), item.get("ppid")
    if not _is_int(pid) or not (0 <= pid < 2 ** 32):
        raise WinprobeError("invalid_process_entry", f"bad pid {pid!r}")
    if not _is_int(ppid) or not (0 <= ppid < 2 ** 32):
        raise WinprobeError("invalid_process_entry", f"bad ppid {ppid!r}")
    status = item.get("status")
    if not isinstance(status, str) or status not in ALLOWED_PROCESS_STATUS:
        raise WinprobeError("invalid_process_entry", f"bad status {status!r}")
    ct = item.get("creation_time_filetime")
    if ct is not None and (not _is_int(ct) or ct <= 0):
        raise WinprobeError("invalid_process_entry", f"bad creation_time {ct!r}")
    cmd = item.get("command_line")
    cmd_status = item.get("command_line_status")
    if cmd is not None and not isinstance(cmd, str):
        raise WinprobeError("invalid_process_entry", "command_line not string/null")
    if not isinstance(cmd_status, str) or cmd_status not in ALLOWED_CMD_STATUS:
        raise WinprobeError("invalid_process_entry", f"bad command_line_status {cmd_status!r}")
    if cmd_status == "ok" and not cmd:
        raise WinprobeError("invalid_process_entry", "status ok but command_line empty")
    if cmd is not None and cmd_status != "ok":
        raise WinprobeError("invalid_process_entry", "command_line present with non-ok status")
    ip = item.get("image_path")
    if ip is not None and not isinstance(ip, str):
        raise WinprobeError("invalid_process_entry", "image_path not string/null")


def _validate_snapshot(data: dict) -> None:
    if data.get("command") != "process-snapshot":
        raise WinprobeError("schema_mismatch", "command field mismatch")
    if data.get("status") != "ok":
        raise WinprobeError("snapshot_not_ok", str(data.get("status")))
    procs = data.get("processes")
    if not isinstance(procs, list):
        raise WinprobeError("invalid_process_entry", "processes is not a list")
    if not _is_int(data.get("process_count")) or data["process_count"] != len(procs):
        raise WinprobeError("process_count_mismatch", "process_count != len(processes)")
    seen: set[int] = set()
    for item in procs:
        _validate_process_entry(item)
        if item["pid"] in seen:
            raise WinprobeError("duplicate_pid", str(item["pid"]))
        seen.add(item["pid"])


def _expected_sha256(sha256: str | None) -> str:
    value = sha256 or os.environ.get(ENV_SHA256) or ""
    text = str(value).strip()
    if len(text) != 64 or any(c not in "0123456789abcdefABCDEF" for c in text):
        raise WinprobeError("sha256_required", "a 64-hex SHA-256 is required before executing sidecar")
    return text.lower()


def run_winprobe(args: list[str], *, binary=None, sha256: str | None = None,
                 timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Run the sidecar once (SHA-256 mandatory) and return its validated JSON."""
    if not WIN32_PLATFORM:
        raise WinprobeError("unsupported_platform", os.name)
    expected_sha = _expected_sha256(sha256)
    exe = find_binary(binary)
    if exe is None:
        raise WinprobeError("binary_not_found", str(binary or ""))
    actual = sha256_file(exe)
    if actual.lower() != expected_sha:
        raise WinprobeError("sha256_mismatch", f"expected {expected_sha}, got {actual}")
    try:
        proc = subprocess.run(
            [str(exe), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=float(timeout),
            shell=False,
            check=False,
            **_no_window_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        raise WinprobeError("timeout", f"exceeded {timeout}s") from exc
    except OSError as exc:
        raise WinprobeError("spawn_failed", repr(exc)) from exc
    if proc.returncode != 0:
        raise WinprobeError("nonzero_exit", f"rc={proc.returncode}")
    try:
        text = proc.stdout.decode("utf-8", errors="strict")
        data = json.loads(text, parse_constant=_reject_json_constant)
    except Exception as exc:
        raise WinprobeError("invalid_json", repr(exc)) from exc
    if not isinstance(data, dict):
        raise WinprobeError("invalid_payload", "top-level JSON is not an object")
    if data.get("schema") != SCHEMA:
        raise WinprobeError("schema_mismatch", repr(data.get("schema")))
    if data.get("tool_version") != EXPECTED_TOOL_VERSION:
        raise WinprobeError("tool_version_mismatch", repr(data.get("tool_version")))
    return data


# --------------------------------------------------------------------------- #
# bounds-checked ctypes fallback (same field shape & status vocabulary)
# --------------------------------------------------------------------------- #
class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


def _classify_win32_error(err: int) -> str:
    if err == ERROR_ACCESS_DENIED:
        return "access_denied"
    if err in (ERROR_INVALID_PARAMETER, ERROR_NOT_FOUND):
        return "exited"
    return "open_failed"


def _ctypes_apis():
    if not WIN32_PLATFORM:
        raise WinprobeError("unsupported_platform", os.name)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
    ]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    return kernel32, ntdll


def _cmd_string_offset(buf_len: int, length: int, max_length: int, ptr_addr: int, base: int) -> tuple[int | None, str]:
    """Same boundary rules as Rust ``cmd_string_offset``: returns (offset, status)."""
    if length == 0:
        return None, "empty"
    if length > max_length or length % 2 != 0 or length > 65536:
        return None, "invalid_string"
    if ptr_addr == 0 or ptr_addr < base:
        return None, "invalid_string"
    offset = ptr_addr - base
    if offset < 16 or offset % 2 != 0:
        return None, "invalid_string"
    end = offset + length
    if offset >= buf_len or end > buf_len:
        return None, "invalid_string"
    return offset, "ok"


def _safe_cmdline_nt(ntdll, handle) -> tuple[str | None, str, int | None]:
    """Class-60 query with strict buffer bounds; never chases external pointers."""
    ret_len = wintypes.ULONG(0)
    buf = ctypes.create_string_buffer(INITIAL_CMD_BUF)
    st = ntdll.NtQueryInformationProcess(
        handle, PROCESS_COMMAND_LINE_INFORMATION, buf, len(buf), ctypes.byref(ret_len))
    if st != STATUS_SUCCESS and (
        (st & 0xFFFFFFFF) in (STATUS_INFO_LENGTH_MISMATCH, STATUS_BUFFER_TOO_SMALL)
        or ret_len.value > len(buf)
    ):
        needed = max(ret_len.value, INITIAL_CMD_BUF * 2)
        if needed > MAX_CMD_BUF:
            return None, "too_large", st & 0xFFFFFFFF
        buf = ctypes.create_string_buffer(needed)
        ret_len = wintypes.ULONG(0)
        st = ntdll.NtQueryInformationProcess(
            handle, PROCESS_COMMAND_LINE_INFORMATION, buf, len(buf), ctypes.byref(ret_len))
    st_u = st & 0xFFFFFFFF
    if st_u != STATUS_SUCCESS:
        if st_u == STATUS_ACCESS_DENIED:
            return None, "access_denied", st_u
        return None, "query_failed", st_u
    if len(buf) < 16:
        return None, "invalid_string", None
    raw = buf.raw[:16]
    length = int.from_bytes(raw[0:2], "little")
    max_length = int.from_bytes(raw[2:4], "little")
    ptr_addr = int.from_bytes(raw[8:16], "little")
    base = ctypes.addressof(buf)
    offset, b_status = _cmd_string_offset(len(buf), length, max_length, ptr_addr, base)
    if b_status != "ok" or offset is None:
        return None, b_status, None
    end = offset + length
    text = buf.raw[offset:end].decode("utf-16-le", errors="replace").rstrip("\x00")
    if not text:
        return None, "empty", None
    return text, "ok", None


def _snapshot_via_ctypes() -> dict:
    from datetime import datetime, timezone

    started = datetime.now(timezone.utc).isoformat()
    kernel32, ntdll = _ctypes_apis()
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (0, INVALID_HANDLE_VALUE) or not snap:
        raise WinprobeError("ctypes_snapshot_failed", "CreateToolhelp32Snapshot failed")
    pids: list[tuple[int, int]] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            pids.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID)))
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)

    procs: list[dict] = []
    for pid, ppid in pids:
        sid = wintypes.DWORD(0)
        session_id = int(sid.value) if kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid)) else None
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            reason = _classify_win32_error(ctypes.get_last_error())
            procs.append({
                "pid": pid, "ppid": ppid, "status": reason, "open_error": None,
                "creation_time_filetime": None, "session_id": session_id,
                "image_path": None, "image_path_status": reason,
                "command_line": None, "command_line_status": reason,
                "command_line_error": None,
            })
            continue
        try:
            created, exited, ktime, utime = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
            ct: int | None = None
            if kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(ktime), ctypes.byref(utime)):
                ct = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
            ip_buf = ctypes.create_unicode_buffer(4096)
            ip_size = wintypes.DWORD(len(ip_buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, ip_buf, ctypes.byref(ip_size)):
                image_path, image_status = ip_buf.value[: ip_size.value], "ok"
            else:
                image_path, image_status = None, _classify_win32_error(ctypes.get_last_error())
            cmd, cmd_status, cmd_err = _safe_cmdline_nt(ntdll, handle)
            procs.append({
                "pid": pid, "ppid": ppid, "status": "ok" if ct is not None else "open_failed",
                "open_error": None, "creation_time_filetime": ct,
                "session_id": session_id, "image_path": image_path,
                "image_path_status": image_status, "command_line": cmd,
                "command_line_status": cmd_status, "command_line_error": cmd_err,
            })
        finally:
            kernel32.CloseHandle(handle)
    ended = datetime.now(timezone.utc).isoformat()
    return {
        "schema": SCHEMA, "tool_version": EXPECTED_TOOL_VERSION,
        "command": "process-snapshot", "sample_started_at": started,
        "sample_ended_at": ended, "status": "ok",
        "process_count": len(procs), "processes": procs,
    }


def snapshot_processes(*, binary=None, sha256: str | None = None,
                       timeout: float = DEFAULT_TIMEOUT, fallback: bool = True) -> dict:
    """Return ``{source, fallback_reason, processes, process_count, ...}``.

    ``source`` is ``"winprobe"`` when the sidecar succeeded and ``"ctypes"``
    when the fallback answered (with ``fallback_reason`` set to the cause).
    """
    try:
        data = run_winprobe(["process-snapshot", "--format", "json"],
                            binary=binary, sha256=sha256, timeout=timeout)
        _validate_snapshot(data)
    except WinprobeError as exc:
        reason = exc.reason
    except Exception as exc:  # defensive: malformed payload must never escape validator
        reason = f"validation_exception:{type(exc).__name__}"
    else:
        return {
            "source": "winprobe", "fallback_reason": None,
            "process_count": data["process_count"], "processes": data["processes"],
            "sample_started_at": data.get("sample_started_at"),
            "sample_ended_at": data.get("sample_ended_at"),
        }
    if not fallback:
        raise WinprobeError(reason)
    data = _snapshot_via_ctypes()
    _validate_snapshot(data)
    return {
        "source": "ctypes", "fallback_reason": reason,
        "process_count": data["process_count"], "processes": data["processes"],
        "sample_started_at": data.get("sample_started_at"),
        "sample_ended_at": data.get("sample_ended_at"),
    }


def _validate_rm_holders(holders) -> None:
    if not isinstance(holders, list):
        raise WinprobeError("invalid_rm_payload", "holders is not a list")
    for h in holders:
        if not isinstance(h, dict):
            raise WinprobeError("invalid_rm_payload", "holder is not an object")
        pid = h.get("pid")
        if not _is_int(pid) or pid <= 0:
            raise WinprobeError("invalid_rm_payload", f"bad holder pid {pid!r}")
        ct = h.get("creation_time_filetime")
        if ct is not None and (not _is_int(ct) or ct <= 0):
            raise WinprobeError("invalid_rm_payload", f"bad holder creation_time {ct!r}")


def restart_manager_locks(path: str, *, binary=None, sha256: str | None = None,
                          timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Query Restart Manager lock holders for one file via the sidecar.

    Raises :class:`WinprobeError` on any failure (including ``status="error"``
    in an exit-0 response) so an RM outage is never mistaken for "unlocked".
    """
    if not path or not isinstance(path, str):
        raise ValueError("path must be a non-empty string")
    data = run_winprobe(["restart-manager-locks", "--path", path],
                        binary=binary, sha256=sha256, timeout=timeout)
    if data.get("command") != "restart-manager-locks":
        raise WinprobeError("schema_mismatch", "command field mismatch")
    if data.get("status") != "ok":
        raise WinprobeError(
            "restart_manager_failed",
            f"rm_status={data.get('restart_manager_status')} error={data.get('error')}",
        )
    if data.get("restart_manager_status") != 0:
        raise WinprobeError("restart_manager_failed", f"rm_status={data.get('restart_manager_status')}")
    _validate_rm_holders(data.get("holders"))
    return data


# --------------------------------------------------------------------------- #
# pure-Python tree verification (no extra subprocess calls)
# --------------------------------------------------------------------------- #
def verify_process_tree(snapshot) -> dict:
    """Verify parent links of a snapshot (dict with ``processes`` or a list).

    Guards against PID reuse (child created strictly before parent) and cycles
    (self-parenting, mutual loops).  Does zero I/O.
    """
    items = snapshot["processes"] if isinstance(snapshot, dict) else list(snapshot)
    by_pid: dict[int, dict] = {}
    for item in items:
        if _is_int(item.get("pid")):
            by_pid[item["pid"]] = item

    # Build candidate parent links (out-degree <= 1 per node) excluding self-parent
    # and creation-time inversion links, then resolve cycle membership in O(n)
    # total time using iterative chain walks with 3-color state marking.
    linkable: dict[int, int] = {}
    for pid, item in by_pid.items():
        ppid = item.get("ppid")
        if not _is_int(ppid) or ppid == 0 or ppid not in by_pid or ppid == pid:
            continue
        ct_child = item.get("creation_time_filetime")
        ct_parent = by_pid[ppid].get("creation_time_filetime")
        if _is_int(ct_child) and _is_int(ct_parent) and ct_child < ct_parent:
            continue
        linkable[pid] = ppid

    state: dict[int, int] = {}  # 1 = on current walk stack, 2 = finished
    chain_cycle: dict[int, bool] = {}
    for start in by_pid:
        if state.get(start, 0) != 0:
            continue
        path: list[int] = []
        cur = start
        while cur in linkable and state.get(cur, 0) == 0:
            state[cur] = 1
            path.append(cur)
            cur = linkable[cur]
        on_cycle_or_tail_into_cycle = cur in linkable and state.get(cur, 0) == 1
        for u in path:
            state[u] = 2
            if on_cycle_or_tail_into_cycle:
                chain_cycle[u] = True

    broken: list[dict] = []
    missing_parent: list[int] = []
    roots: list[int] = []
    children: dict[int, list[int]] = {pid: [] for pid in by_pid}
    valid_links = 0

    for pid in sorted(by_pid):
        item = by_pid[pid]
        ppid = item.get("ppid")
        if not _is_int(ppid) or ppid == 0 or ppid not in by_pid:
            roots.append(pid)
            if _is_int(ppid) and ppid != 0 and ppid not in by_pid:
                missing_parent.append(pid)
            continue
        parent = by_pid[ppid]
        reason = None
        if ppid == pid:
            reason = "self_parent"
        else:
            ct_child = item.get("creation_time_filetime")
            ct_parent = parent.get("creation_time_filetime")
            if _is_int(ct_child) and _is_int(ct_parent) and ct_child < ct_parent:
                reason = "parent_newer_than_child_pid_reuse"
        if reason is None and chain_cycle.get(pid, False):
            reason = "cycle_detected"
        if reason is not None:
            broken.append({"pid": pid, "parent_pid": ppid, "reason": reason})
        else:
            children[ppid].append(pid)
            valid_links += 1

    return {
        "process_count": len(by_pid),
        "valid_parent_links": valid_links,
        "roots": sorted(roots),
        "missing_parent_pids": missing_parent,
        "broken_parent_links": broken,
        "children": {pid: sorted(v) for pid, v in children.items()},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only aep-winprobe adapter")
    parser.add_argument("--binary", default=None)
    parser.add_argument("--sha256", default=None)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    sub = parser.add_subparsers(dest="command", required=True)
    snap_p = sub.add_parser("process-snapshot")
    snap_p.add_argument("--no-fallback", action="store_true")
    rm_p = sub.add_parser("restart-manager-locks")
    rm_p.add_argument("--path", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "process-snapshot":
            result = snapshot_processes(
                binary=args.binary, sha256=args.sha256, timeout=args.timeout,
                fallback=not args.no_fallback,
            )
        else:
            result = restart_manager_locks(
                args.path, binary=args.binary, sha256=args.sha256, timeout=args.timeout,
            )
    except WinprobeError as exc:
        json.dump({"ok": False, "reason": exc.reason, "detail": exc.detail}, sys.stdout)
        sys.stdout.write("\n")
        return 4
    json.dump({"ok": True, "result": result}, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
