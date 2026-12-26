"""Read-only process identity evidence for supervisor exit-3 attribution and interpreter PIDs.

Evidence sources are strictly read-only: toolhelp32 snapshots, ``NtQueryInformationProcess(60)``
command lines, ``GetProcessTimes``/``GetExitCodeProcess`` via :mod:`process_identity`, and an
optional Windows Restart Manager query for lock-file holders.  Attribution requires an exact
command-line match plus an observable creation time plus confirmed liveness -- never a name
similarity guess.  Insufficient evidence returns ``UNKNOWN`` / ``None``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from typing import Any, Callable

from . import process_census, process_identity

INTERPRETER_CHILD_WINDOW = timedelta(seconds=10)
INTERPRETER_CHAIN_DEPTH = 3


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse_iso(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _norm_command_line(value: Any) -> str:
    return str(value or "").strip()


def _alive(pid: int) -> bool | None:
    try:
        value = process_identity.alive(pid)
    except Exception:  # noqa: BLE001 - evidence must never raise
        return None
    return value if isinstance(value, bool) else None


def _started(pid: int) -> datetime | None:
    try:
        return process_identity.started_at(pid)
    except Exception:  # noqa: BLE001 - evidence must never raise
        return None


def _command_line(pid: int) -> str | None:
    try:
        return process_census.command_line(pid)
    except Exception:  # noqa: BLE001 - evidence must never raise
        return None


def process_snapshot() -> list[dict] | None:
    """Toolhelp32 ``[{pid, parent_pid, exe}]`` or ``None`` when unavailable."""
    if os.name != "nt":
        return None
    try:
        rows = process_census.processes()
    except Exception:  # noqa: BLE001
        return None
    return rows if isinstance(rows, list) else None


def resolve_interpreter_child(
    launcher_pid: Any,
    *,
    expected_command_line: str,
    launcher_started_at: Any = None,
    listing: list[dict] | None = None,
    now: datetime | None = None,
) -> dict | None:
    """Find the real interpreter descendant spawned by a venv launcher.

    Matches toolhelp parent chain + exact command line + creation time + liveness.
    Returns ``None`` when the evidence is incomplete; never guesses by exe name.
    """
    if not isinstance(launcher_pid, int) or isinstance(launcher_pid, bool) or launcher_pid <= 0:
        return None
    rows = process_snapshot() if listing is None else listing
    if not rows:
        return None
    expected = _norm_command_line(expected_command_line)
    if not expected:
        return None
    launcher_start = _parse_iso(launcher_started_at) if launcher_started_at is not None else None
    moment = now or datetime.now(timezone.utc)

    children: dict[int, list[dict]] = {}
    for row in rows:
        parent = row.get("parent_pid")
        if isinstance(parent, int) and not isinstance(parent, bool):
            children.setdefault(parent, []).append(row)

    frontier = [(launcher_pid, 0)]
    seen = {launcher_pid}
    while frontier:
        parent_pid, depth = frontier.pop(0)
        if depth >= INTERPRETER_CHAIN_DEPTH:
            continue
        for row in children.get(parent_pid, []):
            pid = row.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid in seen:
                continue
            seen.add(pid)
            if _norm_command_line(_command_line(pid)) != expected:
                frontier.append((pid, depth + 1))
                continue
            started = _started(pid)
            if started is None or started > moment + timedelta(seconds=2):
                frontier.append((pid, depth + 1))
                continue
            if launcher_start is not None:
                if started < launcher_start - timedelta(milliseconds=2):
                    frontier.append((pid, depth + 1))
                    continue
                if started > launcher_start + INTERPRETER_CHILD_WINDOW:
                    frontier.append((pid, depth + 1))
                    continue
            if _alive(pid) is not True:
                frontier.append((pid, depth + 1))
                continue
            return {
                "interpreter_pid": pid,
                "interpreter_started_at": _iso(started),
                "parent_pid": parent_pid,
                "chain_depth": depth + 1,
                "match_basis": "toolhelp_parent_chain+creation_time+command_line",
            }
    return None


def restart_manager_lock_holders(lock_file: str | os.PathLike) -> list[int] | None:
    """Read-only Restart Manager query for processes holding *lock_file* open.

    Returns a non-empty PID list only when the query succeeded and each PID's
    ``ProcessStartTime`` agreed with ``process_identity.started_at`` (PID reuse guard).
    ``None`` means unavailable/unverified, never "no holder".
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class RM_UNIQUE_PROCESS(ctypes.Structure):
            _fields_ = [("dwProcessId", wintypes.DWORD),
                        ("ProcessStartTime", wintypes.FILETIME)]

        class RM_PROCESS_INFO(ctypes.Structure):
            _fields_ = [("Process", RM_UNIQUE_PROCESS),
                        ("strAppName", wintypes.WCHAR * 256),
                        ("strServiceShortName", wintypes.WCHAR * 64),
                        ("ApplicationType", wintypes.DWORD),
                        ("AppStatus", wintypes.ULONG),
                        ("TSSessionId", wintypes.ULONG),
                        ("bRestartable", wintypes.BOOL)]

        rstrtmgr = ctypes.WinDLL("rstrtmgr", use_last_error=True)
        rstrtmgr.RmStartSession.argtypes = [
            ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.LPWSTR]
        rstrtmgr.RmStartSession.restype = wintypes.DWORD
        rstrtmgr.RmRegisterResources.argtypes = [
            wintypes.DWORD, wintypes.UINT, ctypes.POINTER(wintypes.LPCWSTR),
            wintypes.UINT, ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p]
        rstrtmgr.RmRegisterResources.restype = wintypes.DWORD
        rstrtmgr.RmGetList.argtypes = [
            wintypes.DWORD, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(RM_PROCESS_INFO), ctypes.POINTER(wintypes.DWORD)]
        rstrtmgr.RmGetList.restype = wintypes.DWORD
        rstrtmgr.RmEndSession.argtypes = [wintypes.DWORD]
        rstrtmgr.RmEndSession.restype = wintypes.DWORD

        handle = wintypes.DWORD(0)
        key = ctypes.create_unicode_buffer(33)
        if rstrtmgr.RmStartSession(ctypes.byref(handle), 0, key) != 0:
            return None
        try:
            path = str(Path(lock_file).resolve())
            resources = (wintypes.LPCWSTR * 1)(path)
            if rstrtmgr.RmRegisterResources(handle.value, 1, resources, 0, None, 0, None) != 0:
                return None
            needed = wintypes.UINT(0)
            count = wintypes.UINT(0)
            reasons = wintypes.DWORD(0)
            rc = rstrtmgr.RmGetList(handle.value, ctypes.byref(needed),
                                    ctypes.byref(count), None, ctypes.byref(reasons))
            if rc != 234:  # ERROR_MORE_DATA
                return None
            if needed.value == 0 or needed.value > 64:
                return None
            infos = (RM_PROCESS_INFO * needed.value)()
            count = wintypes.UINT(needed.value)
            if rstrtmgr.RmGetList(handle.value, ctypes.byref(needed),
                                  ctypes.byref(count), infos, ctypes.byref(reasons)) != 0:
                return None
            pids: list[int] = []
            for index in range(int(count.value)):
                proc = infos[index].Process
                pid = int(proc.dwProcessId)
                started = _started(pid)
                ft = proc.ProcessStartTime
                ticks = (ft.dwHighDateTime << 32) | ft.dwLowDateTime
                rm_start = process_identity._filetime_to_datetime(ticks) if ticks else None
                if started is None or rm_start is None:
                    continue
                if abs(started - rm_start) <= timedelta(seconds=2):
                    pids.append(pid)
            return pids or None
        finally:
            rstrtmgr.RmEndSession(handle.value)
    except Exception:  # noqa: BLE001 - optional read-only evidence
        return None


def inspect_exit3_holder(
    *,
    component: str,
    expected_command_line: str,
    lock_path: str | os.PathLike | None = None,
    expected_started_at: Any = None,
    listing: list[dict] | None = None,
    rm_holder_fn: Callable[[str | os.PathLike], list[int] | None] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify whether a healthy same-component instance already holds the singleton.

    Returns a structured verdict with ``verification`` in ``{"CONFIRMED", "UNKNOWN"}``.
    ``CONFIRMED`` requires exact argv + observable creation time + liveness (+ lock file
    when a lock path is known); everything else is ``UNKNOWN`` (fail-closed, no action).
    """
    moment = now or datetime.now(timezone.utc)
    expected = _norm_command_line(expected_command_line)
    lock_str = str(lock_path) if lock_path is not None else ""
    lock_present = bool(lock_str and Path(lock_str).is_file())
    result: dict[str, Any] = {
        "component": component,
        "verification": "UNKNOWN",
        "reason_code": "",
        "lock_path": lock_str,
        "lock_present": lock_present,
        "holder_pid": None,
        "holder_started_at": "",
        "holder_command_line": "",
        "restart_manager_holders": None,
        "interpreter_pid": None,
        "interpreter_started_at": "",
        "match_basis": "",
    }
    if not expected:
        result["reason_code"] = "expected_command_line_unavailable"
        return result
    if lock_path is not None and not lock_present:
        result["reason_code"] = "lock_file_absent"
        return result
    rows = process_snapshot() if listing is None else listing
    if rows is None:
        result["reason_code"] = "enumeration_unavailable"
        return result

    query_rm = rm_holder_fn if rm_holder_fn is not None else restart_manager_lock_holders
    rm_pids = None
    if lock_present:
        try:
            rm_pids = query_rm(lock_str)
        except Exception:  # noqa: BLE001 - optional evidence
            rm_pids = None
        if isinstance(rm_pids, list):
            rm_pids = [int(p) for p in rm_pids if isinstance(p, int) and not isinstance(p, bool)]
            result["restart_manager_holders"] = rm_pids or None

    expected_start = _parse_iso(expected_started_at)
    rm_set = set(rm_pids or [])
    row_by_pid = {
        row["pid"]: row for row in rows
        if isinstance(row.get("pid"), int) and not isinstance(row.get("pid"), bool)
    }

    def _candidate(pid: int, *, relax_expected_start: bool = False) -> dict[str, Any] | None:
        if pid <= 0 or pid == os.getpid() or pid not in row_by_pid:
            return None
        cmd = _command_line(pid)
        if _norm_command_line(cmd) != expected:
            return None
        started = _started(pid)
        if started is None or started > moment + timedelta(seconds=2):
            return None
        if (expected_start is not None and not relax_expected_start
                and abs(started - expected_start) > timedelta(milliseconds=2)):
            return None
        if _alive(pid) is not True:
            return None
        return {
            "pid": pid,
            "started_at": _iso(started),
            "command_line": _norm_command_line(cmd),
        }

    candidates: dict[int, dict[str, Any]] = {}
    for pid in row_by_pid:
        entry = _candidate(pid, relax_expected_start=(pid in rm_set))
        if entry is not None:
            candidates[pid] = entry
    if not candidates:
        result["reason_code"] = "no_verified_matching_holder"
        return result

    # A venv launcher and its real interpreter share the exact command line: collapse
    # them into one component instance before deciding whether the result is ambiguous.
    interpreter_by_parent: dict[int, dict[str, Any]] = {}
    embedded: set[int] = set()
    for pid in list(candidates):
        child = resolve_interpreter_child(
            pid, expected_command_line=expected, listing=rows, now=moment)
        if child is not None:
            interpreter_by_parent[pid] = child
            embedded.add(child["interpreter_pid"])
    top_level = [pid for pid in candidates if pid not in embedded]
    if len(top_level) != 1:
        result["reason_code"] = "ambiguous_multiple_instances"
        return result

    # Restart Manager reports the actual file-handle holder (usually the interpreter
    # child). Require the single surviving instance to contain that verified PID.
    if rm_pids:
        holder = top_level[0]
        interp = interpreter_by_parent.get(holder)
        holder_pids = {holder}
        if interp:
            holder_pids.add(interp["interpreter_pid"])
        if not (holder_pids & rm_set):
            result["reason_code"] = "no_verified_matching_holder"
            return result

    holder_pid = top_level[0]
    holder = candidates[holder_pid]
    interp = interpreter_by_parent.get(holder_pid)
    result.update({
        "verification": "CONFIRMED",
        "reason_code": "component_healthy_external_lock",
        "holder_pid": holder_pid,
        "holder_started_at": holder["started_at"],
        "holder_command_line": holder["command_line"],
        "interpreter_pid": interp["interpreter_pid"] if interp else None,
        "interpreter_started_at": interp["interpreter_started_at"] if interp else "",
        "match_basis": (
            "exact_command_line+creation_time+alive+lock_file"
            + ("+restart_manager" if rm_pids else "")
            + ("+toolhelp_parent_chain" if interp else "")
        ),
    })
    return result
