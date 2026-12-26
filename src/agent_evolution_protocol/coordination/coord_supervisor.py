"""One-process watchdog for the unattended three-piece stack.

``aep coord-supervisor`` owns the lifecycle of the three long-running
coordination processes instead of leaving an operator to start and babysit
three terminals:

* ``wake``      -> ``aep coord-watch`` (event-driven wake watcher)
* ``evolution`` -> ``aep coord-evolution-loop --watch`` (read-only unless
  ``--evolution-apply``)
* ``cockpit``   -> ``aep coord-cockpit`` (loopback control tower)

Design invariants:

* **Single instance** - the supervisor holds
  :class:`wake_daemon.SingleInstanceLock` on ``supervisor/supervisor.lock``; a
  second invocation prints ``ALREADY_RUNNING`` and exits with code 3.
* **Crash self-healing** - every unexpected child exit appends an audit line
  (``supervisor/audit.jsonl``) and schedules a restart with exponential
  backoff; a component that ran at least ``healthy_seconds`` before dying
  resets the failure streak.
* **No orphan processes on Windows** - children are started in their own
  process group (``CREATE_NEW_PROCESS_GROUP`` on Windows, ``start_new_session``
  on POSIX), shutdown first calls ``terminate()``, waits the grace period and
  then kills the whole process tree (``taskkill /PID <pid> /T /F`` on Windows,
  ``killpg`` on POSIX).
* **Observable status** - ``supervisor/state.json`` is atomically rewritten
  after every change and ``status_report()`` is a read-only projection used by
  ``aep coord-supervisor status [--json]`` and the Windows tray script.

Note: ``coordination/supervisor.py`` is the older commander-tick supervisor
(``aep-supervisor.heartbeat.json``).  This module is the process watchdog
behind ``aep coord-supervisor`` and deliberately does not touch that contract.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Callable
from uuid import uuid4

from . import coord_supervisor_identity, state_store, wake_daemon

SCHEMA = "aep-coord-supervisor-v1"
STATE_SCHEMA = "aep-coord-supervisor-state-v1"
AUDIT_SCHEMA = "aep-coord-supervisor-audit-v1"
STOP_SCHEMA = "aep-coord-supervisor-stop-v1"
SUPERVISOR_DIR = "supervisor"
STATE_NAME = "state.json"
AUDIT_NAME = "audit.jsonl"
STOP_NAME = "stop.json"
STOP_REQUESTS_DIR = "stop_requests"
STOP_LOCK_NAME = "stop.lock"
LOCK_DIAG_NAME = "lock_contention_diagnostics.jsonl"
LOCK_NAME = "supervisor.lock"
LOG_DIR = "logs"
COMPONENTS = ("wake", "evolution", "cockpit")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_INTERVAL = 2.0
DEFAULT_THRESHOLD = 3
DEFAULT_BACKOFF_BASE = 1.0
DEFAULT_BACKOFF_MAX = 30.0
DEFAULT_HEALTHY_SECONDS = 60.0
DEFAULT_GRACE_SECONDS = 5.0
DEFAULT_POLL_SECONDS = 0.5
EXIT_ALREADY_RUNNING = 3
EXIT_SHUTDOWN_INCOMPLETE = 4
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3
CONSOLE_ISOLATION_NEW_PROCESS_GROUP = "new_process_group"
CONSOLE_ISOLATION_DETACHED = "detached"
CONSOLE_ISOLATION_CHOICES = (CONSOLE_ISOLATION_NEW_PROCESS_GROUP, CONSOLE_ISOLATION_DETACHED)
COMPONENT_LOCK_FILES = {"wake": wake_daemon.DAEMON_LOCK_NAME}
EXIT3_UNKNOWN_MAX_FAILURES = 6


def child_creationflags(*, os_name: str | None = None,
                        console_isolation: str = CONSOLE_ISOLATION_NEW_PROCESS_GROUP) -> int:
    """Win32 creationflags for spawned components (WP2c).

    Default ``CREATE_NEW_PROCESS_GROUP`` (0x200) blocks group-directed control
    events but NOT same-console broadcast; ``DETACHED_PROCESS`` (0x8) is the
    explicitly opt-in alternative that also blocks broadcast at the cost of
    losing console semantics.  Neither mode uses a cmd.exe wrapper shell.
    """
    if console_isolation not in CONSOLE_ISOLATION_CHOICES:
        raise ValueError(f"console_isolation must be one of {CONSOLE_ISOLATION_CHOICES}")
    if (os_name or os.name) != "nt":
        return 0
    import subprocess
    if console_isolation == CONSOLE_ISOLATION_DETACHED:
        return int(getattr(subprocess, "DETACHED_PROCESS", 0x8))
    return int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200))


# --------------------------------------------------------------------------- #
# paths / time helpers
# --------------------------------------------------------------------------- #
def _root(root: str | os.PathLike) -> Path:
    return Path(root)


def _iso(now: object = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.isoformat()
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), timezone.utc).isoformat()
    return str(now)


def supervisor_dir(root: str | os.PathLike) -> Path:
    return _root(root) / SUPERVISOR_DIR


def state_path(root: str | os.PathLike) -> Path:
    return supervisor_dir(root) / STATE_NAME


def audit_path(root: str | os.PathLike) -> Path:
    return supervisor_dir(root) / AUDIT_NAME


def stop_path(root: str | os.PathLike) -> Path:
    return supervisor_dir(root) / STOP_NAME


def lock_path(root: str | os.PathLike) -> Path:
    return supervisor_dir(root) / LOCK_NAME


def log_path(root: str | os.PathLike, component: str) -> Path:
    return supervisor_dir(root) / LOG_DIR / f"{component}.log"


def row_pid(proc: Any) -> int | None:
    v = getattr(proc, 'pid', None)
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _command_line(cmd: list[str]) -> str:
    parts = [str(part) for part in cmd]
    if os.name == "nt":
        try:
            return subprocess.list2cmdline(parts)
        except Exception:  # noqa: BLE001 - evidence must not break spawning
            pass
    return " ".join(parts)


def _process_started_token(pid: Any) -> str:
    """Capture the child creation time used as the PID-reuse guard (TASK-004)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return ""
    try:
        from . import process_identity

        value = process_identity.started_at(pid)
    except Exception:  # noqa: BLE001 - identity is best-effort evidence
        return ""
    return value.isoformat(timespec="microseconds") if value else ""


def rotate_log(path: str | os.PathLike, *, max_bytes: int = LOG_MAX_BYTES,
               backups: int = LOG_BACKUPS) -> bool:
    """Size-based log rotation using only the standard library.

    When ``path`` reaches ``max_bytes`` it is renamed to ``<stem>.1<ext>`` and
    older backups shift up (``.1`` -> ``.2`` -> ...); anything beyond
    ``backups`` copies is deleted. Returns True when a rotation happened.
    Missing or unreadable files are tolerated (returns False).
    """
    target = Path(path)
    try:
        size = target.stat().st_size
    except OSError:
        return False
    if max_bytes <= 0 or size < max_bytes:
        return False
    if backups <= 0:
        try:
            target.unlink()
        except OSError:
            return False
        return True
    base = target.name
    if "." in base:
        stem, _, ext = base.rpartition(".")
        suffix = "." + ext
    else:
        stem, suffix = base, ""

    def backup(index: int) -> Path:
        return target.with_name(f"{stem}.{index}{suffix}")

    try:
        backup(backups).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return False
    for index in range(backups - 1, 0, -1):
        source = backup(index)
        if source.exists():
            try:
                os.replace(source, backup(index + 1))
            except OSError:
                return False
    try:
        os.replace(target, backup(1))
    except OSError:
        return False
    return True


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def append_audit(root: str | os.PathLike, event: dict, *, now: object = None) -> dict:
    """Append one immutable supervisor audit line (fsync'd)."""
    record = {
        "schema": AUDIT_SCHEMA,
        "at": _iso(now),
        **event,
    }
    path = audit_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return record


def read_audit(root: str | os.PathLike, *, limit: int = 50) -> list[dict]:
    path = audit_path(root)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in lines[-max(1, int(limit)):]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _empty_state(root: Path, *, workspace: str | None = None) -> dict:
    return {
        "schema": STATE_SCHEMA,
        "coord_root": str(root),
        "workspace": str(workspace) if workspace else None,
        "supervisor": {
            "pid": None,
            "status": "stopped",
            "started_at": "",
            "updated_at": "",
            "stopped_at": "",
            "cycle": 0,
            "stop_reason": "",
        },
        "components": {
            name: {
                "name": name,
                "enabled": True,
                "status": "stopped",
                "pid": None,
                "restarts": 0,
                "failures": 0,
                "started_at": "",
                "exited_at": "",
                "last_exit_code": None,
                "last_error": "",
                "next_restart_at": "",
                "log_file": str(log_path(root, name)),
                "interpreter_pid": None,
                "interpreter_started_at": "",
                "creationflags": None,
                "console_isolation": CONSOLE_ISOLATION_NEW_PROCESS_GROUP,
                "already_running_recognized": False,
                "exit3_holder_verification": "",
            }
            for name in COMPONENTS
        },
        "console_isolation": {
            "default": CONSOLE_ISOLATION_NEW_PROCESS_GROUP,
            "effective": CONSOLE_ISOLATION_NEW_PROCESS_GROUP,
            "detached_opt_in": False,
        },
        "cockpit": {
            "enabled": True,
            "host": DEFAULT_HOST,
            "port": DEFAULT_PORT,
            "url": f"http://{DEFAULT_HOST}:{DEFAULT_PORT}/",
            "token": "",
            "token_hint": "POST requests need X-Cockpit-Token; the cockpit page embeds it.",
        },
        "updated_at": "",
    }


def read_state(root: str | os.PathLike) -> dict:
    """Read-only view of the last persisted supervisor state."""
    base = _root(root)
    data = _read_json(state_path(base))
    state = _empty_state(base)
    if isinstance(data, dict) and data.get("schema") == STATE_SCHEMA:
        supervisor = data.get("supervisor")
        if isinstance(supervisor, dict):
            state["supervisor"].update(supervisor)
        components = data.get("components")
        if isinstance(components, dict):
            for name in COMPONENTS:
                row = components.get(name)
                if isinstance(row, dict):
                    state["components"][name].update(row)
        cockpit = data.get("cockpit")
        if isinstance(cockpit, dict):
            state["cockpit"].update(cockpit)
        cockpit_row = state["cockpit"]
        if not str(cockpit_row.get("url") or "").strip():
            cockpit_row["url"] = (
                f"http://{cockpit_row.get('host') or DEFAULT_HOST}:"
                f"{cockpit_row.get('port') or DEFAULT_PORT}/")
        for key in ("workspace", "updated_at", "console_isolation"):
            if key in data:
                state[key] = data[key]
    return state


# --------------------------------------------------------------------------- #
# external stop signal
# --------------------------------------------------------------------------- #
def stop_requested(root: str | os.PathLike) -> dict | None:
    data = _read_json(stop_path(root))
    if isinstance(data, dict) and data.get("schema") == STOP_SCHEMA:
        return data
    return None


def stop_requests_dir(root: str | os.PathLike) -> Path:
    """Per-execution immutable stop request files (R8/R9 race-free ownership model)."""
    return supervisor_dir(root) / STOP_REQUESTS_DIR


def stop_lock_path(root: str | os.PathLike) -> Path:
    """Cooperative cross-process lock serializing legacy stop.json operations."""
    return supervisor_dir(root) / STOP_LOCK_NAME


_STOP_LOCK_GUARD = threading.RLock()
_STOP_LOCK_DEPTH = {"depth": 0}


@contextlib.contextmanager
def stop_file_lock(root: str | os.PathLike, *, timeout: float = 3.0):
    """Cross-process cooperative mutex for legacy shared stop.json operations (R9).

    Uses an OS byte-range lock on ``supervisor/stop.lock`` (msvcrt.locking on
    Windows, fcntl.flock on POSIX). ALL AEP writers/consumers (request_stop,
    clear_stop, main-loop legacy consumption, stale-marker archive) acquire it,
    so legacy stop.json read-validate-unlink/os.replace is mutually exclusive
    across processes. Re-entrant within the same thread. Cooperative contract:
    third-party writers that bypass this lock are outside the guarantee.
    """
    with _STOP_LOCK_GUARD:
        if _STOP_LOCK_DEPTH["depth"] > 0:
            _STOP_LOCK_DEPTH["depth"] += 1
            try:
                yield
            finally:
                _STOP_LOCK_DEPTH["depth"] -= 1
            return
        path = stop_lock_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            deadline = time.monotonic() + max(0.0, float(timeout))
            acquired = False
            if os.name == "nt":
                import msvcrt
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.02)
            else:
                import fcntl
                while True:
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.02)
            if not acquired:
                raise TimeoutError("stop.lock busy")
            _STOP_LOCK_DEPTH["depth"] = 1
            try:
                yield
            finally:
                _STOP_LOCK_DEPTH["depth"] = 0
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            handle.close()


def execution_stop_path(root: str | os.PathLike, execution_id: str) -> Path:
    """Deterministic, collision-free request-file path for one execution_id (R9).

    Always uses the full SHA-256 of the exact raw execution_id as filename, so
    mapping is strictly injective (e.g. "worker:01" and "worker_01" differ).
    """
    import hashlib
    raw = str(execution_id or "")
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return stop_requests_dir(root) / f"execution_{digest}.json"


def read_execution_stop(root: str | os.PathLike, execution_id: str) -> dict | None:
    """Read ONLY this execution_id's own request file; mismatch or missing -> None."""
    data = _read_json(execution_stop_path(root, execution_id))
    if (isinstance(data, dict) and data.get("schema") == STOP_SCHEMA
            and str(data.get("target_execution_id") or "") == str(execution_id)):
        return data
    return None


def request_stop(root: str | os.PathLike, *, actor: str = "human",
                 reason: str = "", now: object = None,
                 target_execution_id: str | None = None) -> dict:
    """Write an external stop request.

    With target_execution_id: create an execution-scoped immutable request file
    ``supervisor/stop_requests/execution_<sha256(execution_id)>.json`` using
    exclusive-create (O_CREAT|O_EXCL). Existing files are NEVER overwritten
    (FileExistsError), so one instance/lifecycle can never overwrite another's.
    Without target_execution_id: legacy shared ``stop.json`` compatibility entry,
    written under the cooperative cross-process stop.lock mutex.
    """
    record = {
        "schema": STOP_SCHEMA,
        "actor": str(actor or "human")[:64],
        "reason": str(reason or "")[:300],
        "at": _iso(now),
    }
    if target_execution_id:
        record["target_execution_id"] = str(target_execution_id)
        path = execution_stop_path(root, record["target_execution_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        return record
    with stop_file_lock(root):
        _atomic_write(stop_path(root), record)
    return record


def clear_stop(root: str | os.PathLike) -> bool:
    path = stop_path(root)
    with stop_file_lock(root):
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False


def clear_execution_stop(root: str | os.PathLike, execution_id: str) -> bool:
    """Remove this execution_id's own request file after re-verifying target id (R9).

    Reads the file first and unlinks only when schema and target_execution_id
    exactly match this execution_id; collision/tamper/missing -> False, file kept.
    """
    path = execution_stop_path(root, execution_id)
    data = _read_json(path)
    if not isinstance(data, dict):
        return False
    if (data.get("schema") != STOP_SCHEMA
            or str(data.get("target_execution_id") or "") != str(execution_id)):
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# child command construction
# --------------------------------------------------------------------------- #
def _child_env(env: dict | None = None) -> dict:
    merged = dict(os.environ if env is None else env)
    package_dir = Path(__file__).resolve().parents[1]
    parent = package_dir.parent
    if (parent / "agent_evolution_protocol").is_dir():
        existing = merged.get("PYTHONPATH", "")
        parts = [item for item in existing.split(os.pathsep) if item]
        if str(parent) not in parts:
            merged["PYTHONPATH"] = os.pathsep.join([str(parent), *parts])
    return merged


def _cli_prefix(root: Path, *, python: str | None = None) -> list[str]:
    exe = python or sys.executable
    return [exe, "-m", "agent_evolution_protocol", "--coord-root", str(root)]


def build_commands(root: str | os.PathLike, *, workspace: str | os.PathLike | None = None,
                   interval: float = DEFAULT_INTERVAL, port: int = DEFAULT_PORT,
                   token: str | None = None, threshold: int = DEFAULT_THRESHOLD,
                   evolution_apply: bool = False, enable_cockpit: bool = True,
                   enable_evolution: bool = True,
                   python: str | None = None) -> dict[str, list[str]]:
    """Build the argv for each enabled component (no process is started)."""
    base = _root(root).resolve()
    workspace_path = str(Path(workspace).resolve()) if workspace else str(base.parent)
    prefix = _cli_prefix(base, python=python)
    commands: dict[str, list[str]] = {}
    commands["wake"] = [
        *prefix, "coord-watch",
        "--workspace", workspace_path,
        "--interval", str(float(interval)),
    ]
    if enable_evolution:
        evolution = [
            *prefix, "coord-evolution-loop",
            "--watch",
            "--interval", str(float(interval)),
            "--threshold", str(int(threshold)),
            "--workspace", workspace_path,
        ]
        if evolution_apply:
            evolution.append("--apply")
        commands["evolution"] = evolution
    if enable_cockpit:
        cockpit = [
            *prefix, "coord-cockpit",
            "--host", DEFAULT_HOST,
            "--port", str(int(port)),
            "--workspace", workspace_path,
        ]
        if token:
            cockpit.extend(["--token", str(token)])
        commands["cockpit"] = cockpit
    return commands


# --------------------------------------------------------------------------- #
# child process lifecycle
# --------------------------------------------------------------------------- #
def _force_kill(proc: Any) -> bool:
    """Kill the whole child process tree; returns True when a tree kill ran."""
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and pid:
        taskkill = shutil.which("taskkill")
        if taskkill:
            try:
                subprocess.run(
                    [taskkill, "/PID", str(pid), "/T", "/F"],
                    capture_output=True, text=True, timeout=10, check=False)
                return True
            except Exception:  # noqa: BLE001 - fall back to proc.kill
                pass
    elif pid:
        try:
            os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
            return True
        except Exception:  # noqa: BLE001 - fall back to proc.kill
            pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001 - already gone
        pass
    return False


# --------------------------------------------------------------------------- #
# WP0: Windows Job Object handle-bound tree management (this instance only)
# --------------------------------------------------------------------------- #
class _ChildJob:
    """Per-component Windows Job Object owned by one Supervisor, with NO kill-on-close flag.

    Design invariant (R8): JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000) is NEVER armed;
    creation explicitly sets LimitFlags=0 and verifies it by read-back. Therefore
    CloseHandle at ANY time (explicit close, GC, exception unwind, or OS reclaiming
    handles when the Supervisor process exits/is killed) can NEVER terminate Job
    members. Authorized tree termination is explicit only: terminate_tree() calls
    TerminateJobObject() solely from the identity=True + whitelist-allowed path, then
    wait_members_exit() verifies active_process_ids() becomes [] before reporting
    job_tree_cleanup_verified=True. release_without_kill() is retained as a
    defense-in-depth read-back check before closing a refused/unverified target.

    Only the outer process handle returned by this supervisor's own Popen is assigned.
    No PID lookup is used to close or terminate.
    """

    def __init__(self) -> None:
        self.handle = None
        self.assign_ok = False
        self.assign_error: int | None = None
        self._k32 = None
        self._limit_cls = None
        self._basic_limit_cls = None
        self._keep_open_on_gc = False
        self.close_error: int | None = None
        self.terminate_error: int | None = None
        self.kill_on_close_armed: bool = False
        self._pid_query_min_bytes: int = 1024
        self.inherit_disabled: bool = False
        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32 = k32
        self._wintypes = wintypes

        class BasicLimit(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                        ("WriteOperationCount", ctypes.c_ulonglong),
                        ("OtherOperationCount", ctypes.c_ulonglong),
                        ("ReadTransferCount", ctypes.c_ulonglong),
                        ("WriteTransferCount", ctypes.c_ulonglong),
                        ("OtherTransferCount", ctypes.c_ulonglong)]

        class ExtLimit(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimit),
                        ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self._limit_cls = ExtLimit
        self._basic_limit_cls = BasicLimit
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
        k32.QueryInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        k32.SetHandleInformation.restype = wintypes.BOOL

        # Anonymous Job handle: lpJobAttributes=None is non-inheritable by default,
        # and we additionally clear HANDLE_FLAG_INHERIT explicitly so no child ever
        # inherits the Job handle even when subprocess uses bInheritHandles=True.
        h = k32.CreateJobObjectW(None, None)
        if not h:
            self.assign_error = int(ctypes.get_last_error())
            return
        self.inherit_disabled = bool(k32.SetHandleInformation(h, 0x1, 0))  # HANDLE_FLAG_INHERIT -> 0
        if not self.inherit_disabled:
            self.assign_error = int(ctypes.get_last_error())
            k32.CloseHandle(h)
            return
        # R8 invariant: explicitly set LimitFlags=0 (never KILL_ON_JOB_CLOSE) and
        # prove it by read-back before exposing the handle. Fail closed on mismatch.
        info = ExtLimit()
        info.BasicLimitInformation.LimitFlags = 0
        if not k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.assign_error = int(ctypes.get_last_error())
            k32.CloseHandle(h)
            return
        verify = BasicLimit()
        needed = wintypes.DWORD(0)
        if not k32.QueryInformationJobObject(
                h, 2, ctypes.byref(verify), ctypes.sizeof(verify), ctypes.byref(needed)):
            self.assign_error = int(ctypes.get_last_error())
            k32.CloseHandle(h)
            return
        if int(verify.LimitFlags) & 0x2000:
            self.assign_error = 0x2000
            k32.CloseHandle(h)
            return
        self.handle = h
        self.kill_on_close_armed = False

    def assign(self, proc: Any) -> bool:
        import ctypes
        if not self.handle or self._k32 is None or not isinstance(proc, subprocess.Popen):
            return False
        ph = getattr(proc, "_handle", None)
        if not ph:
            return False
        if self._k32.AssignProcessToJobObject(self.handle, ctypes.c_void_p(int(ph))):
            self.assign_ok = True
            return True
        self.assign_error = int(ctypes.get_last_error())
        return False

    def active_process_ids(self) -> list[int] | None:
        """Return complete active member PID list, or None when unknown/unverified.

        Never conflates query failure with an empty Job: returns None on query
        failure, closed handle, or incomplete list. Grows buffer when the kernel
        reports more assigned processes than fit so a truncated prefix is never
        returned as the full member list.
        """
        import ctypes
        import struct
        if not self.handle or self._k32 is None:
            return None
        step = ctypes.sizeof(ctypes.c_void_p)
        fmt = "<Q" if step == 8 else "<I"
        try:
            # Default 1024 bytes holds ~127 PIDs on x64; tests may shrink the initial
            # buffer via _pid_query_min_bytes to force a real kernel resize.
            size = max(int(getattr(self, "_pid_query_min_bytes", 1024)), 8 + step)
            for _ in range(4):
                buf = (ctypes.c_ubyte * size)()
                needed = self._wintypes.DWORD(0)
                ok = self._k32.QueryInformationJobObject(
                    self.handle, 3, buf, ctypes.sizeof(buf), ctypes.byref(needed))
                if not ok:
                    # Real Win32 returns FALSE with required size in `needed` when the
                    # buffer is too small; grow and retry rather than reporting unknown.
                    need = int(needed.value)
                    if need > size:
                        size = need + step * 16
                        continue
                    return None
                raw = bytes(buf)
                num_assigned, num_in_list = struct.unpack_from("<II", raw, 0)
                cap = (size - 8) // step
                required_bytes = 8 + int(num_assigned) * step
                if (int(num_in_list) < int(num_assigned) or int(num_in_list) > cap
                        or required_bytes > size):
                    size = max(size * 2, required_bytes + step * 16)
                    continue
                return [int(struct.unpack_from(fmt, raw, 8 + i * step)[0])
                        for i in range(int(num_in_list))]
            return None
        except Exception:
            return None

    def close_job(self) -> bool:
        """Close the Job handle once; True only when handle is confirmed closed/None."""
        if not self.handle or self._k32 is None:
            self.handle = None
            return True
        import ctypes
        ok = bool(self._k32.CloseHandle(self.handle))
        if ok:
            self.handle = None
            return True
        self.close_error = int(ctypes.get_last_error())
        return False

    def _verify_no_kill_on_close(self) -> tuple[bool, int]:
        """Read-back LimitFlags and require KILL_ON_JOB_CLOSE (0x2000) to be absent.

        This is defense-in-depth only: __init__ already refuses to expose a Job whose
        read-back shows 0x2000 set, and nothing in this class ever sets it. Returns
        (True, 0) only when the flag is proven clear; unknown/unqueryable handle is
        (False, err) so callers fail closed.
        """
        import ctypes
        if not self.handle or self._k32 is None:
            return True, 0
        if self._basic_limit_cls is None:
            return False, 0
        try:
            verify = self._basic_limit_cls()
            needed = self._wintypes.DWORD(0)
            qok = self._k32.QueryInformationJobObject(
                self.handle, 2, ctypes.byref(verify), ctypes.sizeof(verify), ctypes.byref(needed))
            if not qok:
                return False, int(ctypes.get_last_error())
            if int(verify.LimitFlags) & 0x2000:
                return False, 0
            return True, 0
        except Exception:
            return False, 0

    def terminate_tree(self, exit_code: int = 1) -> bool:
        """Explicitly terminate all Job members via TerminateJobObject (authorized callers only).

        Never invoked from __del__, release_without_kill(), exception paths, or
        identity=None/False branches. Returns True only when the kernel accepted
        TerminateJobObject; caller must still verify members exited.
        """
        import ctypes
        if not self.handle or self._k32 is None:
            return False
        try:
            ok = bool(self._k32.TerminateJobObject(self.handle, int(exit_code)))
        except Exception:
            return False
        if not ok:
            try:
                self.terminate_error = int(ctypes.get_last_error())
            except Exception:
                self.terminate_error = 0
        return ok

    def wait_members_exit(self, timeout: float = 1.0, poll: float = 0.05) -> tuple[bool, list[int] | None]:
        """Poll active_process_ids() until empty. Returns (verified_empty, last_members_or_None).

        Query failure / closed handle yields (False, None): UNKNOWN is never treated
        as an empty Job.
        """
        import time as _time
        deadline = _time.monotonic() + max(0.0, float(timeout))
        while True:
            members = self.active_process_ids()
            if members is None:
                return False, None
            if members == []:
                return True, []
            if _time.monotonic() >= deadline:
                return False, members
            _time.sleep(max(0.005, float(poll)))

    def release_without_kill(self) -> bool:
        """Release a Job WITHOUT killing its members.

        R8: KILL_ON_JOB_CLOSE is never armed, so CloseHandle cannot kill members.
        As defense-in-depth we still read back LimitFlags and only close when the
        flag is proven absent; if read-back fails or raises, keep the handle OPEN
        and set _keep_open_on_gc (no CloseHandle now, none from GC), returning False
        so callers report job_safe_released=False honestly.
        Returns True iff handle was closed (or was already absent).
        """
        if not self.handle or self._k32 is None:
            self.handle = None
            return True
        try:
            for _ in range(3):
                ok, _err = self._verify_no_kill_on_close()
                if ok:
                    return self.close_job()
        except Exception:
            pass
        self._keep_open_on_gc = True
        return False

    def __del__(self):
        # Explicit lifecycle ONLY: never close_job() from __del__/GC.
        # With no kill-on-close flag ever armed, even an accidental CloseHandle could
        # not terminate Job members; keeping __del__ a no-op preserves explicit
        # lifecycle accounting and makes GC behavior trivially auditable.
        return

class Supervisor:
    """Process watchdog for ``wake`` + ``evolution`` + ``cockpit``."""

    def __init__(self, root: str | os.PathLike, *,
                 workspace: str | os.PathLike | None = None,
                 interval: float = DEFAULT_INTERVAL,
                 port: int = DEFAULT_PORT,
                 token: str | None = None,
                 enable_cockpit: bool = True,
                 enable_evolution: bool = True,
                 evolution_apply: bool = False,
                 threshold: int = DEFAULT_THRESHOLD,
                 backoff_base: float = DEFAULT_BACKOFF_BASE,
                 backoff_max: float = DEFAULT_BACKOFF_MAX,
                 healthy_seconds: float = DEFAULT_HEALTHY_SECONDS,
                 grace_seconds: float = DEFAULT_GRACE_SECONDS,
                 poll_seconds: float = DEFAULT_POLL_SECONDS,
                 max_cycles: int | None = None,
                 max_seconds: float | None = None,
                 stop_event: threading.Event | None = None,
                 stream=None,
                 popen_factory: Callable[..., Any] | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 python: str | None = None,
                 env: dict | None = None,
                 shutdown_state_write_timeout: float = 2.0,
                 enable_job_objects: bool = True,
                 console_isolation: str = CONSOLE_ISOLATION_NEW_PROCESS_GROUP):
        self.root = _root(root).resolve()
        self.workspace = str(Path(workspace).resolve()) if workspace else str(self.root.parent)
        self.interval = float(interval)
        self.port = int(port)
        self.token = str(token) if token else (secrets.token_hex(16) if enable_cockpit else "")
        self.enable_cockpit = bool(enable_cockpit)
        self.enable_evolution = bool(enable_evolution)
        self.evolution_apply = bool(evolution_apply)
        self.threshold = int(threshold)
        self.backoff_base = float(backoff_base)
        self.backoff_max = float(backoff_max)
        self.healthy_seconds = float(healthy_seconds)
        self.grace_seconds = float(grace_seconds)
        self.poll_seconds = float(poll_seconds)
        self.max_cycles = max_cycles
        self.max_seconds = max_seconds
        self._stop_event = stop_event or threading.Event()
        self._stop_reason = ""
        self._stream = stream or sys.stdout
        self._popen = popen_factory or subprocess.Popen
        self._clock = clock
        self._sleep = sleep
        self._python = python
        self._env = _child_env(env)
        self._execution_id = f"coord-supervisor:{os.getpid()}:{uuid4().hex[:12]}"
        self._procs: dict[str, Any] = {}
        self._handles: dict[str, Any] = {}
        self._jobs: dict[str, Any] = {}
        self._unclosed_safe_jobs: list[Any] = []
        self._job_member_exit_timeout = min(2.0, max(0.25, float(grace_seconds)))
        self.shutdown_state_write_timeout = float(shutdown_state_write_timeout)
        self.enable_job_objects = bool(enable_job_objects)
        self.console_isolation = str(console_isolation)
        self._creationflags = child_creationflags(console_isolation=self.console_isolation)
        self._recognized_holders: dict[str, dict] = {}
        self._prior_unclean: dict | None = None
        self._started_wall_ts = float(clock())
        self._started_epoch: dict[str, float] = {}
        self._next_restart: dict[str, float] = {}
        self._ever_started: set[str] = set()
        self._state = _empty_state(self.root, workspace=self.workspace)
        self._enabled = {
            "wake": True,
            "evolution": self.enable_evolution,
            "cockpit": self.enable_cockpit,
        }

    # ---- state helpers --------------------------------------------------- #
    def _save_state(self, *, timeout: float | None = None) -> None:
        self._state["updated_at"] = _iso(self._clock())
        state_store.write_json_state(state_path(self.root), self._state,
                                     root=self.root, domain="state",
                                     timeout=timeout)

    def _audit(self, event: str, **fields: Any) -> None:
        append_audit(self.root, {"event": event, **fields}, now=self._clock())

    def _safe_audit(self, event: str, **fields: Any) -> bool:
        """Audit that NEVER aborts caller (process cleanup) on I/O failure."""
        try:
            self._audit(event, **fields)
            return True
        except Exception as exc:  # noqa: BLE001 - audit failure must not kill cleanup
            self._record_diag_safe("audit_write_failed", error=f"{type(exc).__name__}: {exc}", audit_event=event)
            return False

    def _record_diag_safe(self, kind: str, **fields: Any) -> None:
        """WP1 diagnostic sink: independent file, no L3 lock, no fsync, never blocks shutdown."""
        try:
            row = {"schema": "aep-supervisor-lock-diagnostic-v1", "kind": kind,
                   "at": _iso(self._clock()), "pid": os.getpid(),
                   "thread_id": threading.get_ident(), "thread_name": threading.current_thread().name}
            row.update(fields)
            path = supervisor_dir(self.root) / LOCK_DIAG_NAME
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
                fh.flush()
        except Exception:
            # Diagnostics are strictly best-effort; failure must never affect cleanup.
            return

    def _record_lock_diagnostic(self, exc: BaseException, *, exit_path: str,
                                timeout_seconds: float | None = None,
                                **extra: Any) -> None:
        holder: dict[str, Any] = {}
        try:
            from agent_evolution_protocol.federation import locking as _fl
            cond = _fl._REGISTRY
            if cond.acquire(blocking=False):
                try:
                    key = os.path.abspath(str(self.root / "state" / ".lock"))
                    ent = _fl._HELD.get(key)
                    if ent is not None:
                        holder = {"present_in_process": True, "depth": ent[0],
                                  "owner_thread_id": ent[2], "acquiring": ent[3]}
                    else:
                        holder = {"present_in_process": False}
                finally:
                    cond.release()
            else:
                holder = {"registry_busy": True}
        except Exception as diag_exc:  # noqa: BLE001
            holder = {"unavailable": f"{type(diag_exc).__name__}"}
        try:
            frames = traceback.extract_stack(limit=6)[:-1]
            caller = [f"{Path(fr.filename).name}:{fr.lineno}:{fr.name}" for fr in frames[-4:]]
        except Exception:
            caller = []
        self._record_diag_safe(
            "lock_timeout", lock_path=str(self.root / "state" / ".lock"),
            domain="state", exit_path=exit_path, timeout_seconds=timeout_seconds,
            error=f"{type(exc).__name__}: {exc}", caller=caller, in_process_holder=holder,
            external_holder="UNKNOWN", holder_identity_verified=False,
            diagnostic_completeness=("IN_PROCESS_UNAVAILABLE" if holder.get("registry_busy")
                                     or "unavailable" in holder else "IN_PROCESS_ONLY"),
            **extra)

    def _save_state_cycle(self) -> bool:
        """WP2a: periodic state write tolerates L3 LockTimeout and skips this cycle.

        Uses the existing 30s default timeout / fsync policy / L3 lock granularity;
        only isolates the failure, records diagnostics and lets the watchdog continue.
        """
        try:
            self._save_state()
            return True
        except Exception as exc:  # noqa: BLE001 - L3 lock busy must not kill supervisor
            self._record_lock_diagnostic(exc, exit_path="main_loop_save", skipped_cycle=True)
            self._safe_audit("state_persist_failed", exit_path="main_loop_save",
                             skipped_cycle=True, error=f"{type(exc).__name__}: {exc}")
            return False

    def _save_state_best_effort(self, *, exit_path: str) -> bool:
        try:
            self._save_state(timeout=self.shutdown_state_write_timeout)
            return True
        except Exception as exc:  # noqa: BLE001 - state write failure never aborts shutdown
            self._record_lock_diagnostic(exc, exit_path=exit_path,
                                         timeout_seconds=self.shutdown_state_write_timeout)
            self._safe_audit("state_persist_failed", exit_path=exit_path,
                             error=f"{type(exc).__name__}: {exc}")
            try:
                print(f"coord-supervisor state persist failed ({exit_path}): "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            except Exception:
                pass
            return False

    def _prepare_state(self) -> None:
        prior = read_state(self.root)
        p_sup = prior.get("supervisor") or {}
        p_pid = p_sup.get("pid")
        p_status = str(p_sup.get("status") or "")
        if (isinstance(p_pid, int) and not isinstance(p_pid, bool) and p_pid != os.getpid()
                and p_status in ("running", "starting", "stopping", "backoff")):
            leftover = []
            for cname in COMPONENTS:
                crow = (prior.get("components") or {}).get(cname) or {}
                if crow.get("status") == "running":
                    leftover.append({"component": cname, "claimed_pid": crow.get("pid")})
            self._prior_unclean = {
                "previous_pid": p_pid, "previous_execution_id": p_sup.get("execution_id"),
                "previous_status": p_status, "previous_updated_at": p_sup.get("updated_at"),
                "running_component_rows": leftover,
            }
        else:
            self._prior_unclean = None
        self._state = _empty_state(self.root, workspace=self.workspace)
        self._state["supervisor"].update({
            "pid": os.getpid(),
            "status": "starting",
            "execution_id": self._execution_id,
            "started_at": _iso(self._clock()),
            "updated_at": _iso(self._clock()),
            "cycle": 0,
            "stop_reason": "",
        })
        self._state["cockpit"].update({
            "enabled": self.enable_cockpit,
            "host": DEFAULT_HOST,
            "port": self.port,
            "url": f"http://{DEFAULT_HOST}:{self.port}/",
            "token": self.token,
            "token_hint": (
                "POST requests need X-Cockpit-Token; the cockpit page embeds it."
                if self.token else
                "cockpit disabled or no token recorded"
            ),
        })
        self._state["console_isolation"] = {
            "default": CONSOLE_ISOLATION_NEW_PROCESS_GROUP,
            "effective": self.console_isolation,
            "detached_opt_in": self.console_isolation == CONSOLE_ISOLATION_DETACHED,
        }
        for name in COMPONENTS:
            row = self._state["components"][name]
            row["enabled"] = self._enabled[name]
            row["status"] = "pending" if self._enabled[name] else "disabled"
            row["log_file"] = str(log_path(self.root, name))
            row["console_isolation"] = self.console_isolation

    # ---- child management ------------------------------------------------ #
    def _commands(self) -> dict[str, list[str]]:
        return build_commands(
            self.root, workspace=self.workspace, interval=self.interval,
            port=self.port, token=self.token or None, threshold=self.threshold,
            evolution_apply=self.evolution_apply,
            enable_cockpit=self.enable_cockpit,
            enable_evolution=self.enable_evolution,
            python=self._python)

    def _start_component(self, name: str, cmd: list[str], now: float) -> None:
        log_file = log_path(self.root, name)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            rotate_log(log_file)
        except OSError:
            pass
        handle = log_file.open("ab")
        kwargs: dict[str, Any] = {
            "cwd": str(self.root.parent),
            "stdin": subprocess.DEVNULL,
            "stdout": handle,
            "stderr": subprocess.STDOUT,
            "env": self._env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = self._creationflags
        else:
            kwargs["start_new_session"] = True
        try:
            proc = self._popen(cmd, **kwargs)
        except Exception as exc:  # noqa: BLE001 - a failed spawn is a crash
            handle.close()
            self._record_exit(name, None, now, error=f"spawn_failed:{type(exc).__name__}",
                              uptime=0.0)
            return
        self._procs[name] = proc
        self._handles[name] = handle
        prev_job = self._jobs.pop(name, None)
        if prev_job is not None:
            # Overwritten stale Job entry: release WITHOUT killing members by default.
            self._safe_release_job(prev_job)
        if self.enable_job_objects and os.name == 'nt' and isinstance(proc, subprocess.Popen):
            job = _ChildJob()
            assigned = job.assign(proc)
            if assigned:
                self._jobs[name] = job
            else:
                # Unassigned Job is empty: close its handle immediately, never store or leak.
                job.close_job()
                self._safe_audit('job_assign_failed', component=name, pid=row_pid(proc), error_code=job.assign_error)
        self._started_epoch[name] = now
        restart = name in self._ever_started
        self._ever_started.add(name)
        row = self._state["components"][name]
        command_line = _command_line(cmd)
        started_token = _process_started_token(getattr(proc, "pid", None))
        interpreter = coord_supervisor_identity.resolve_interpreter_child(
            getattr(proc, "pid", None),
            expected_command_line=command_line,
            launcher_started_at=started_token)
        interpreter_pid = interpreter["interpreter_pid"] if interpreter else None
        interpreter_started_at = interpreter["interpreter_started_at"] if interpreter else ""
        self._recognized_holders.pop(name, None)
        row.update({
            "status": "running",
            "pid": getattr(proc, "pid", None),
            "started_at": _iso(now),
            "last_error": "",
            "command_line": command_line,
            "process_started_at": started_token,
            "interpreter_pid": interpreter_pid,
            "interpreter_started_at": interpreter_started_at,
            "creationflags": self._creationflags,
            "console_isolation": self.console_isolation,
            "already_running_recognized": False,
            "exit3_holder_verification": "",
            "handle_source": "supervisor_process_handle",
            "job_backed": bool(self._jobs.get(name) and self._jobs[name].assign_ok),
            "exit_verified": True,
        })
        if restart:
            row["restarts"] = int(row.get("restarts") or 0) + 1
        self._next_restart[name] = 0.0
        self._audit("component_started", component=name, pid=row["pid"],
                    restart=restart, command=cmd,
                    process_started_at=started_token,
                    interpreter_pid=interpreter_pid,
                    interpreter_started_at=interpreter_started_at,
                    creationflags=self._creationflags,
                    console_isolation=self.console_isolation,
                    handle_source="supervisor_process_handle")

    def _close_handle(self, name: str) -> None:
        handle = self._handles.pop(name, None)
        if handle is not None:
            try:
                handle.close()
            except Exception as exc:  # noqa: BLE001 - log handle close failure must not abort cleanup
                self._record_diag_safe("log_handle_close_failed", component=name,
                                       error=f"{type(exc).__name__}: {exc}")

    def _record_exit(self, name: str, code: int | None, now: float, *,
                     error: str = "", uptime: float = 0.0,
                     max_failures: int | None = None,
                     extra_audit: dict | None = None) -> None:
        row = self._state["components"][name]
        if uptime >= self.healthy_seconds:
            failures = 1
        else:
            failures = int(row.get("failures") or 0) + 1
        if max_failures is not None:
            failures = min(failures, int(max_failures))
        backoff = min(self.backoff_max, self.backoff_base * (2 ** (failures - 1)))
        self._next_restart[name] = now + backoff
        row.update({
            "status": "backoff",
            "pid": None,
            "exited_at": _iso(now),
            "last_exit_code": code,
            "last_error": error or f"exit_code={code}",
            "failures": failures,
            "next_restart_at": _iso(now + backoff),
        })
        self._audit("component_exited", component=name, exit_code=code,
                    uptime_seconds=round(uptime, 3), failures=failures,
                    backoff_seconds=backoff, next_restart_at=_iso(now + backoff),
                    error=error, **(extra_audit or {}))

    # ---- WP2a: exit-3 singleton lock semantics (read-only verification) ---- #
    def _component_lock_path(self, name: str) -> Path | None:
        filename = COMPONENT_LOCK_FILES.get(name)
        return self.root / filename if filename else None

    def _recognize_exit3(self, name: str, now: float, cmd: list[str]) -> bool:
        """Return True only when a healthy same-component holder is proven.

        Never terminates any process; missing or ambiguous evidence stays UNKNOWN.
        """
        row = self._state["components"][name]
        verdict = coord_supervisor_identity.inspect_exit3_holder(
            component=name,
            expected_command_line=_command_line(cmd),
            lock_path=self._component_lock_path(name),
            expected_started_at=row.get("process_started_at") or None)
        if verdict.get("verification") != "CONFIRMED":
            row["exit3_holder_verification"] = "UNKNOWN"
            self._safe_audit("exit3_holder_unknown", component=name,
                             reason_code=verdict.get("reason_code", ""),
                             lock_path=verdict.get("lock_path", ""),
                             lock_present=verdict.get("lock_present", False),
                             restart_manager_holders=verdict.get("restart_manager_holders"))
            self._record_diag_safe("exit3_holder_unknown", component=name,
                                   reason_code=verdict.get("reason_code", ""))
            return False
        self._recognized_holders[name] = dict(verdict)
        self._next_restart[name] = 0.0
        row.update({
            "status": "already_running",
            "pid": None,
            "exited_at": _iso(now),
            "last_exit_code": EXIT_ALREADY_RUNNING,
            "last_error": "",
            "next_restart_at": "",
            "already_running_recognized": True,
            "exit3_holder_verification": "CONFIRMED",
            "interpreter_pid": verdict.get("interpreter_pid"),
            "interpreter_started_at": verdict.get("interpreter_started_at") or "",
        })
        self._safe_audit(
            "already_running_recognized", component=name,
            exit_code=EXIT_ALREADY_RUNNING,
            recognition_reason=verdict.get("reason_code", "component_healthy_external_lock"),
            holder_pid=verdict.get("holder_pid"),
            holder_started_at=verdict.get("holder_started_at", ""),
            holder_command_line=verdict.get("holder_command_line", ""),
            interpreter_pid=verdict.get("interpreter_pid"),
            interpreter_started_at=verdict.get("interpreter_started_at") or "",
            lock_path=verdict.get("lock_path", ""),
            lock_present=verdict.get("lock_present", False),
            restart_manager_holders=verdict.get("restart_manager_holders"),
            match_basis=verdict.get("match_basis", ""),
            failures=row.get("failures", 0),
            restarts=row.get("restarts", 0))
        return True

    def _verify_recognized_holder(self, name: str) -> bool:
        """Cheap read-only liveness + creation-time check on a recognized holder."""
        holder = self._recognized_holders.get(name)
        if not isinstance(holder, dict):
            return False
        pid = holder.get("holder_pid")
        started = str(holder.get("holder_started_at") or "")
        try:
            from . import process_identity
            return (process_identity.alive(pid) is True
                    and process_identity.verify_precise(pid, started) is True)
        except Exception:  # noqa: BLE001 - unknown holder means re-check next cycle
            return False

    def _poll_component(self, name: str, now: float) -> None:
        proc = self._procs.get(name)
        if proc is None:
            row = self._state["components"][name]
            if name in self._recognized_holders:
                if self._verify_recognized_holder(name):
                    row["status"] = "already_running"
                    return
                holder = self._recognized_holders.pop(name)
                row["already_running_recognized"] = False
                row["exit3_holder_verification"] = ""
                row["status"] = "stopped"
                self._safe_audit("already_running_holder_gone", component=name,
                                 holder_pid=holder.get("holder_pid"))
                return  # defer spawn to the next cycle
            due = self._next_restart.get(name, 0.0)
            if now < due:
                row["status"] = "backoff"
                return
            cmd = self._commands().get(name)
            if not cmd:
                row["status"] = "disabled"
                return
            self._start_component(name, cmd, now)
            return
        code = proc.poll()
        if code is None:
            self._state["components"][name]["status"] = "running"
            return
        started = self._started_epoch.get(name, now)
        self._procs.pop(name, None)
        self._close_handle(name)
        exited_job = self._jobs.pop(name, None)
        if exited_job is not None:
            # Natural root exit: NEVER terminate residual Job members here. Report
            # residual/unknown membership honestly, then close handle (no kill-on-close
            # flag is armed, so CloseHandle cannot kill anyone).
            members = self._query_job_members(exited_job)
            if members is not None and len(members) > 0:
                self._record_diag_safe(
                    "job_residual_members_on_natural_exit", component=name,
                    member_count=len(members), members=members[:16])
                self._safe_audit("job_residual_members_on_natural_exit",
                                 component=name, member_count=len(members),
                                 members=members[:16])
            row = self._state["components"].get(name)
            if isinstance(row, dict):
                row["job_tree_cleanup_verified"] = (members == [])
                if members:
                    row["job_residual_members"] = members[:16]
            self._close_job_checked(exited_job)
        uptime = max(0.0, now - started)
        if (code == EXIT_ALREADY_RUNNING
                and self._recognize_exit3(name, now, self._commands().get(name, []))):
            return
        self._record_exit(
            name, code, now, uptime=uptime,
            max_failures=(EXIT3_UNKNOWN_MAX_FAILURES if code == EXIT_ALREADY_RUNNING else None),
            extra_audit=({"exit3_holder_verification": "UNKNOWN"}
                         if code == EXIT_ALREADY_RUNNING else None))

    def _termination_target(self, name: str, proc: Any,
                            row: dict[str, Any]) -> dict[str, Any]:
        """Describe a managed child for the TASK-004 termination whitelist."""
        from . import timeout_recovery

        pid = getattr(proc, "pid", None)
        started = str(row.get("process_started_at") or "")
        if not started and isinstance(pid, int):
            started = _process_started_token(pid)
        real_process = isinstance(proc, subprocess.Popen)
        if real_process:
            raw_identity = (timeout_recovery.verify_target_identity(pid, started)
                            if started else None)
        else:
            # Non-Popen handle-bound test double: explicit False is never bypassed;
            # an unverifiable creation token yields None (fail-closed), and only a
            # handle-bound object with no token at all is treated as self-owned True.
            if started:
                try:
                    raw_identity = timeout_recovery.verify_target_identity(pid, started)
                except Exception:
                    raw_identity = None
            else:
                raw_identity = True
        # Strict tristate normalization: non-bool truthy/falsy values never count as True.
        identity = raw_identity if isinstance(raw_identity, bool) else None
        # Provenance from actual handle ownership, never just a caller-supplied flag:
        # proc must be one of the live Popen/handle objects held in self._procs.
        held_by_this_supervisor = any(proc is p for p in self._procs.values())
        return {
            "pid": pid,
            "ppid": os.getpid(),
            "command_line": str(row.get("command_line") or ""),
            "execution_id": self._execution_id,
            "created_by_current_execution": bool(held_by_this_supervisor),
            "handle_source": str(row.get("handle_source")
                                 or "supervisor_process_handle"),
            "identity_verified": identity,
            "grace_elapsed": False,
            "process_started_at": started,
        }

    def _termination_record(self, target: dict[str, Any],
                            decision: dict[str, Any], proc: Any, *,
                            forced: bool,
                            wait_seconds: float | None = None,
                            fallback: str = "") -> dict[str, Any]:
        from . import timeout_recovery

        at = _iso(self._clock())
        exit_code = getattr(proc, "returncode", None)
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            exit_code = None
        measured = (round(float(wait_seconds), 3)
                    if isinstance(wait_seconds, (int, float))
                    and not isinstance(wait_seconds, bool) else None)
        try:
            record = timeout_recovery.build_termination_record(
                target=target, decision=decision, at=at,
                exit_code=exit_code, forced=bool(forced),
                wait_seconds=wait_seconds)
            if fallback:
                record["fallback"] = fallback
            return record
        except timeout_recovery.TimeoutRecoveryError:
            return {
                "schema": timeout_recovery.TERMINATION_SCHEMA,
                "pid": target.get("pid"),
                "ppid": target.get("ppid"),
                "command_line": target.get("command_line", ""),
                "handle_source": target.get("handle_source", ""),
                "execution_id": target.get("execution_id", ""),
                "process_started_at": target.get("process_started_at", ""),
                "at": at,
                "exit_code": exit_code,
                "forced": bool(forced),
                "wait_seconds": measured,
                "authorized": False,
                "reason_code": str(decision.get("reason_code") or ""),
                "command": None,
                "fallback": fallback,
                "error": "",
            }

    def _keep_job_reference(self, job: Any) -> None:
        """Retain strong reference + GC guard for a Job handle; never raises."""
        if job is None:
            return
        try:
            job._keep_open_on_gc = True
        except Exception:
            pass
        try:
            if not any(j is job for j in self._unclosed_safe_jobs):
                self._unclosed_safe_jobs.append(job)
        except Exception:
            pass

    def _close_job_checked(self, job: Any) -> bool:
        """Explicit close_job() with bool return honored; failures retain strong ref. Never raises."""
        if job is None:
            return True
        try:
            closed = bool(job.close_job())
        except Exception:
            closed = False
        if not closed:
            self._keep_job_reference(job)
        return closed

    def _terminate_job_tree_verified(self, job: Any, timeout: float) -> tuple[bool, bool, list[int] | None]:
        """Authorized explicit TerminateJobObject + member-exit verification.

        Returns (terminated, tree_verified, last_members_or_None). tree_verified is
        True ONLY when TerminateJobObject was accepted AND wait_members_exit proved
        active_process_ids() became []. Unknown/query failure is False, never clean.
        """
        if job is None:
            return True, True, []
        if not hasattr(job, "terminate_tree"):
            return False, False, self._query_job_members(job)
        try:
            terminated = bool(job.terminate_tree())
        except Exception:
            terminated = False
        if not terminated:
            return False, False, self._query_job_members(job)
        wait_empty = False
        members: list[int] | None = None
        if hasattr(job, "wait_members_exit"):
            try:
                wait_empty, members = job.wait_members_exit(timeout=timeout)
            except Exception:
                wait_empty, members = False, None
        else:
            members = self._query_job_members(job)
            wait_empty = members == []
        return True, bool(wait_empty and members == []), members

    def _safe_release_job(self, job: Any) -> bool:
        """Release Job WITHOUT killing members; on failure keep strong ref. Never raises."""
        if job is None:
            return True
        released = False
        try:
            released = bool(job.release_without_kill())
        except Exception:
            released = False
        if not released:
            self._keep_job_reference(job)
        return released

    @staticmethod
    def _query_job_members(job: Any) -> list[int] | None:
        """Query active Job members; None means unknown/unverified (NOT zero members)."""
        if job is None or not hasattr(job, "active_process_ids"):
            return None
        try:
            members = job.active_process_ids()
        except Exception:
            return None
        if members is None:
            return None
        return list(members)

    def _safe_release_and_verify_tree(self, job: Any) -> tuple[bool, bool, int | None]:
        """Safe-release a Job (no member kill); return (released, tree_verified, member_count_or_None).

        Members are queried BEFORE handle close because closing the handle removes
        our query capability. Tree cleanup is verified ONLY when member query
        succeeded with zero active members and handle release succeeded. Non-empty
        or unknown membership after non-killing release leaves tree_verified=False.
        """
        if job is None:
            return True, True, 0
        members = self._query_job_members(job)
        member_count = None if members is None else len(members)
        released = self._safe_release_job(job)
        tree_verified = bool(released and members is not None and len(members) == 0)
        return released, tree_verified, member_count

    def _stop_child(self, name: str, proc: Any) -> dict[str, Any]:
        """Exception-safe stop wrapper: no exception exit may kill via Job or __del__/GC."""
        row = self._state["components"].setdefault(name, {})
        job = self._jobs.pop(name, None)
        try:
            return self._stop_child_inner(name, proc, row, job)
        except Exception as exc:  # noqa: BLE001 - release Job safely, then let _shutdown isolate
            try:
                members = self._query_job_members(job)
            except Exception:
                members = None
            try:
                released = self._safe_release_job(job)
            except Exception:
                released = False
                self._keep_job_reference(job)
            row["exit_verified"] = False
            row["root_process_exit_verified"] = False
            row["job_tree_cleanup_verified"] = False
            row["verification_reason"] = "STOP_EXCEPTION"
            self._record_diag_safe(
                "stop_child_exception", component=name,
                error=f"{type(exc).__name__}: {exc}",
                job_safe_released=released,
                job_member_count=(None if members is None else len(members)))
            raise

    def _stop_child_inner(self, name: str, proc: Any, row: dict[str, Any],
                          job: Any) -> dict[str, Any]:
        from . import timeout_recovery

        pid = getattr(proc, "pid", None)
        target = self._termination_target(name, proc, row)
        identity = target.get("identity_verified")
        if not isinstance(identity, bool):
            identity = None
        held_by_this_supervisor = any(proc is p for p in self._procs.values())
        # Separate root exit fact from Job tree cleanup fact (never conflate).
        root_ok = False
        tree_ok = (job is None)  # no Job object => no Job members beyond root handle
        job_released: bool | None = None
        job_cleaned = False

        # 0) Root already exited: never signal dead/reused pid.
        pre_code = proc.poll() if hasattr(proc, "poll") else None
        if pre_code is not None:
            root_ok = True
            if job is not None:
                if identity is True:
                    members = self._query_job_members(job)
                    if members == []:
                        # Verified empty tree: close handle (no kill-on-close flag exists).
                        tree_ok = self._close_job_checked(job)
                    else:
                        # Residual/unknown members after root exit: explicit authorized
                        # TerminateJobObject only when whitelist force decision allows it.
                        fdec = timeout_recovery.authorize_termination(
                            dict(target, grace_elapsed=True),
                            execution_id=self._execution_id, force=True)
                        if fdec.get("allowed"):
                            terminated, tree_ok, after = self._terminate_job_tree_verified(
                                job, timeout=self._job_member_exit_timeout)
                            self._safe_audit(
                                "pre_exit_job_tree_terminated", component=name, pid=pid,
                                terminated=terminated, job_tree_cleanup_verified=tree_ok,
                                members_after=after)
                            closed = self._close_job_checked(job)
                            tree_ok = bool(tree_ok and closed)
                        else:
                            tree_ok = False
                            self._safe_audit(
                                "pre_exit_job_tree_denied", component=name, pid=pid,
                                reason_code=fdec.get("reason_code"),
                                job_tree_cleanup_verified=False)
                            # Close without kill (no kill-on-close flag); members may remain.
                            self._safe_release_job(job)
                else:
                    job_released, tree_ok, _ = self._safe_release_and_verify_tree(job)
            else:
                tree_ok = True
            overall_ok = bool(root_ok and tree_ok)
            self._close_handle(name)
            if root_ok:
                row["pid"] = None
            row["exit_verified"] = overall_ok
            row["root_process_exit_verified"] = root_ok
            row["job_tree_cleanup_verified"] = tree_ok
            reason = "ALREADY_EXITED" if overall_ok else "ALREADY_EXITED_TREE_UNVERIFIED"
            row["verification_reason"] = reason
            if overall_ok:
                row["status"] = "stopped" if self._enabled.get(name, True) else "disabled"
                self._safe_audit("component_stopped", component=name, pid=pid, forced=False,
                                 exit_verified=True, root_process_exit_verified=True,
                                 job_tree_cleanup_verified=True,
                                 verification_reason=reason,
                                 exit_code=pre_code if isinstance(pre_code, int) else None)
            else:
                self._safe_audit("component_stop_unverified", component=name, pid=pid,
                                 forced=False, exit_verified=False,
                                 root_process_exit_verified=root_ok,
                                 job_tree_cleanup_verified=tree_ok,
                                 job_safe_released=job_released, verification_reason=reason)
            return {"exit_verified": overall_ok, "root_process_exit_verified": root_ok,
                    "job_tree_cleanup_verified": tree_ok,
                    "verification_reason": reason, "forced": False}

        # 1a) Explicit identity MISMATCH (False): forbid ALL termination incl. handle kill.
        if identity is False:
            deny_decision = timeout_recovery.authorize_termination(
                target, execution_id=self._execution_id, force=False)
            released, tree_ok, _mcount = self._safe_release_and_verify_tree(job)
            row["exit_verified"] = False
            row["root_process_exit_verified"] = False
            row["job_tree_cleanup_verified"] = tree_ok
            row["job_safe_released"] = released
            row["verification_reason"] = "PROCESS_IDENTITY_MISMATCH"
            self._safe_audit(
                "component_stop_denied", component=name, pid=pid,
                reason_code="PROCESS_IDENTITY_MISMATCH", exit_verified=False,
                root_process_exit_verified=False, job_tree_cleanup_verified=tree_ok,
                identity_verified=False, job_safe_released=released,
                termination=self._termination_record(
                    target, deny_decision, proc, forced=False,
                    fallback="identity_mismatch_no_kill"))
            return {"exit_verified": False, "root_process_exit_verified": False,
                    "job_tree_cleanup_verified": tree_ok,
                    "verification_reason": "PROCESS_IDENTITY_MISMATCH", "forced": False}

        # 1b) UNVERIFIED identity (None): preserve repository TASK-004 two-tier contract
        # (Option A): handle-bound terminate/kill ONLY on a Popen handle held in this
        # Supervisor's own self._procs; NEVER Job close-kill or PID tree kill.
        # Additionally, root exit alone never proves Job tree cleanup: safe-release
        # the Job first and require pre-release member verification for tree_ok.
        if identity is not True:
            if not held_by_this_supervisor:
                released, tree_ok, _mcount = self._safe_release_and_verify_tree(job)
                reason = "HANDLE_NOT_HELD_BY_SUPERVISOR"
                row["exit_verified"] = False
                row["root_process_exit_verified"] = False
                row["job_tree_cleanup_verified"] = tree_ok
                row["verification_reason"] = reason
                self._safe_audit("component_stop_denied", component=name, pid=pid,
                                 reason_code=reason, exit_verified=False,
                                 identity_verified=identity, job_safe_released=released,
                                 job_tree_cleanup_verified=tree_ok)
                return {"exit_verified": False, "root_process_exit_verified": False,
                        "job_tree_cleanup_verified": tree_ok,
                        "verification_reason": reason, "forced": False}
            target = dict(target, identity_verified=None,
                          created_by_current_execution=True)
            if job is not None:
                job_released, tree_ok, _mcount = self._safe_release_and_verify_tree(job)
                job = None  # never close_job() to kill unverified inner Job tree
            else:
                tree_ok = True  # no Job object attached: nothing beyond root handle tree

        self._safe_audit("component_stopping", component=name, pid=pid,
                         identity_verified=identity)
        started_at = self._clock()
        forced = False
        decision = timeout_recovery.authorize_termination(
            target, execution_id=self._execution_id, force=False)
        fallback = "" if decision.get("allowed") else "handle_terminate"

        # 2) Handle-bound graceful terminate (never gated on audit or state writes).
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=self.grace_seconds)
        except Exception:
            pass

        # 3) Job tree handling (only when a Job object exists and identity is strictly True).
        #    NO kill-on-close flag is armed anywhere: tree termination is explicit
        #    TerminateJobObject + member-exit verification, and CloseHandle is only
        #    accounting. Members remaining/unknown after termination -> tree_ok=False.
        job_terminated = False
        job_members_after: list[int] | None = None
        if job is not None and identity is True:
            members_now = self._query_job_members(job)
            if members_now == [] and proc.poll() is not None:
                # Root exited and Job membership proven empty: just close handle.
                job_cleaned = self._close_job_checked(job)
                tree_ok = job_cleaned
            else:
                force_target = dict(target, grace_elapsed=True)
                fdec = timeout_recovery.authorize_termination(
                    force_target, execution_id=self._execution_id, force=True)
                if fdec.get("allowed"):
                    decision = fdec
                    if proc.poll() is None:
                        try:
                            forced = bool(_force_kill(proc)) or forced
                        except Exception:
                            pass
                        if forced:
                            fallback = ""
                    job_terminated, tree_ok, job_members_after = self._terminate_job_tree_verified(
                        job, timeout=self._job_member_exit_timeout)
                    if job_terminated:
                        forced = True
                        fallback = ""
                    if proc.poll() is None:
                        try:
                            proc.wait(timeout=self.grace_seconds)
                        except Exception:
                            pass
                else:
                    # Force whitelist denied: no Job tree termination; handle-bound root
                    # kill fallback only, and tree cleanup stays unverified.
                    if proc.poll() is None and not job_cleaned:
                        try:
                            proc.kill()
                            forced = True
                            fallback = "handle_kill"
                        except Exception:
                            pass
                    try:
                        proc.wait(timeout=self.grace_seconds)
                    except Exception:
                        pass
                    tree_ok = False
                closed = self._close_job_checked(job)
                tree_ok = bool(tree_ok and closed)
                job_cleaned = bool(tree_ok)
            self._safe_audit(
                "job_tree_cleanup", component=name, pid=pid,
                job_terminated=job_terminated,
                job_tree_cleanup_verified=tree_ok,
                members_after=job_members_after)
            try:
                proc.wait(timeout=min(self.grace_seconds, 1.0))
            except Exception:
                pass

        # 4) Still running WITHOUT a Job object (or identity=None after safe release):
        #    PID tree kill ONLY for identity is True and whitelist allowed; otherwise
        #    handle-bound kill on our held Popen handle only.
        if job is None and proc.poll() is None:
            force_target = dict(target, grace_elapsed=True)
            fdec = timeout_recovery.authorize_termination(
                force_target, execution_id=self._execution_id, force=True)
            if identity is True and fdec.get("allowed"):
                decision = fdec
                try:
                    forced = bool(_force_kill(proc))
                except Exception:
                    forced = False
                if forced:
                    fallback = ""
            elif not job_cleaned:
                try:
                    proc.kill()
                    forced = True
                    fallback = "handle_kill"
                except Exception:
                    pass
            try:
                proc.wait(timeout=self.grace_seconds)
            except Exception:
                pass

        elapsed = max(0.0, self._clock() - started_at)
        termination = self._termination_record(
            target, decision, proc, forced=forced, wait_seconds=elapsed,
            fallback=fallback)
        code = proc.poll()
        root_ok = code is not None
        overall_ok = bool(root_ok and tree_ok)
        if overall_ok:
            row["pid"] = None
            row["status"] = "stopped" if self._enabled.get(name, True) else "disabled"
            # Intentional shutdown does not overwrite last_exit_code (reserved for crash exits).
            row["exit_verified"] = True
            row["root_process_exit_verified"] = True
            row["job_tree_cleanup_verified"] = True
            row["verification_reason"] = "EXIT_CODE_OBSERVED"
            self._safe_audit("component_stopped", component=name, pid=pid,
                             forced=forced, exit_verified=True,
                             root_process_exit_verified=True,
                             job_tree_cleanup_verified=True,
                             verification_reason="EXIT_CODE_OBSERVED", termination=termination)
            return {"exit_verified": True, "root_process_exit_verified": True,
                    "job_tree_cleanup_verified": True,
                    "verification_reason": "EXIT_CODE_OBSERVED", "forced": forced}

        # Unverified exit or unverified remaining Job tree: never report component_stopped.
        reason = "PROCESS_STILL_RUNNING" if not root_ok else "JOB_TREE_CLEANUP_UNVERIFIED"
        if row.get("status") == "stopped":
            row["status"] = "stop_incomplete"
        row["exit_verified"] = False
        row["root_process_exit_verified"] = root_ok
        row["job_tree_cleanup_verified"] = tree_ok
        if job_released is not None:
            row["job_safe_released"] = job_released
        row["verification_reason"] = reason
        self._safe_audit("component_stop_unverified", component=name, pid=pid,
                         exit_verified=False, root_process_exit_verified=root_ok,
                         job_tree_cleanup_verified=tree_ok, verification_reason=reason,
                         forced=forced, job_safe_released=job_released,
                         termination=termination)
        return {"exit_verified": False, "root_process_exit_verified": root_ok,
                "job_tree_cleanup_verified": tree_ok, "job_safe_released": job_released,
                "verification_reason": reason, "forced": forced}

    def _archive_stale_stop_marker(self, marker: dict) -> bool:
        """Archive an older pre-start legacy stop.json into stale_stop_archive/ (R9).

        Executed INSIDE the cooperative cross-process ``stop.lock`` mutex: every
        AEP writer/consumer of legacy stop.json (request_stop, clear_stop,
        main-loop consumption) takes the same lock, so read-check-os.replace is
        mutually exclusive across cooperating processes. The byte re-read remains
        as defense-in-depth against non-cooperative writers; it is not a kernel
        CAS. PermissionError / missing dirs never crash the main loop.
        """
        import hashlib
        path = stop_path(self.root)
        archive_dir = supervisor_dir(self.root) / "stale_stop_archive"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = archive_dir / f"stop_{stamp}_{os.getpid()}_{uuid4().hex[:6]}.json"
        try:
            with stop_file_lock(self.root):
                raw_before = path.read_bytes()
                digest = hashlib.sha256(raw_before).hexdigest()
                archive_dir.mkdir(parents=True, exist_ok=True)
                # Defense-in-depth byte recheck inside the lock (not kernel CAS).
                if path.read_bytes() != raw_before:
                    return False
                os.replace(path, dest)
                archived_raw = dest.read_bytes()
        except OSError:
            return False
        self._safe_audit(
            "stale_stop_marker_archived",
            source_path=str(path), archive_path=str(dest),
            marker_sha256=digest,
            archived_sha256=hashlib.sha256(archived_raw).hexdigest(),
            unchanged=archived_raw == raw_before,
            marker_raw=raw_before.decode("utf-8", errors="replace"),
            archived_at=_iso(self._clock()), execution_id=self._execution_id,
            marker_target_execution_id=str(marker.get("target_execution_id") or ""),
            marker_at=marker.get("at"))
        return True

    def _stop_marker_for_this_instance(self, marker: dict) -> bool:
        """Return True only for a valid, fresh stop request targeting this instance."""
        target_eid = str(marker.get("target_execution_id") or "")
        if target_eid:
            if target_eid != self._execution_id:
                self._safe_audit("stop_marker_ignored", reason="target_execution_id_mismatch",
                                 marker_execution_id=target_eid)
                return False
            return True
        ts = None
        raw_epoch = marker.get("created_at_epoch")
        if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
            ts = float(raw_epoch)
        else:
            try:
                ts = datetime.fromisoformat(str(marker.get("at") or "").replace("Z", "+00:00")).timestamp()
            except Exception:
                ts = None
        # Pre-start marker (tolerance 5ms for clock resolution): archive, never self-kill.
        if ts is not None and ts < self._started_wall_ts - 0.005:
            self._archive_stale_stop_marker(marker)
            return False
        if ts is None:
            self._safe_audit("stop_marker_ignored", reason="marker_timestamp_unverifiable")
            return False
        return True

    def _consume_legacy_stop_marker(self) -> dict | None:
        """Consume legacy shared stop.json atomically under cooperative stop.lock (R9).

        Read, ownership/freshness validation and unlink all happen inside the
        cross-process stop.lock critical section, so a cooperating writer cannot
        replace stop.json between check and removal. Legacy markers are never
        cleared later during shutdown (no non-atomic read-then-delete there).
        Returns the consumed marker (with _consumed_sha256) or None.
        """
        import hashlib
        try:
            with stop_file_lock(self.root):
                path = stop_path(self.root)
                try:
                    raw = path.read_bytes()
                except OSError:
                    return None
                marker = stop_requested(self.root)
                if marker is None or not self._stop_marker_for_this_instance(marker):
                    return None
                try:
                    if path.read_bytes() != raw:
                        self._safe_audit("stop_marker_clear_skipped",
                                         reason="legacy_marker_changed_inside_lock")
                        return None
                except OSError:
                    return None
                clear_stop(self.root)  # re-entrant lock: unlink inside critical section
                digest = hashlib.sha256(raw).hexdigest()
                consumed = dict(marker)
                consumed["_consumed_sha256"] = digest
                return consumed
        except Exception as exc:  # noqa: BLE001 - stop-marker IO must not crash main loop
            self._record_diag_safe("legacy_stop_consume_failed",
                                   error=f"{type(exc).__name__}: {exc}")
            return None

    def _clear_consumed_stop_marker(self) -> None:
        """Clear THIS instance's own execution-scoped stop request file (R9).

        Legacy shared stop.json is consumed (and removed) only inside the main
        loop's ``_consume_legacy_stop_marker`` critical section; shutdown never
        touches legacy stop.json. Own request file is re-verified by target id
        inside ``clear_execution_stop`` before unlink.
        """
        try:
            if clear_execution_stop(self.root, self._execution_id):
                self._safe_audit("execution_stop_request_consumed",
                                 execution_id=self._execution_id)
        except Exception as exc:  # noqa: BLE001 - marker cleanup must never fail shutdown
            self._record_diag_safe("execution_stop_clear_failed",
                                   error=f"{type(exc).__name__}: {exc}")

    def _shutdown(self) -> bool:
        """Decouple process cleanup from state and audit persistence (WP0). Returns cleanup_complete."""
        self._state["supervisor"]["status"] = "stopping"
        results: dict[str, dict] = {}
        # 1) Clean up EVERY child first, each isolated from state/audit write errors.
        #    Keep proc in self._procs during _stop_child so _termination_target proves
        #    handle ownership from the actual tracked mapping (not a self-reported flag).
        for name in COMPONENTS:
            proc = self._procs.get(name)
            try:
                if proc is not None:
                    results[name] = self._stop_child(name, proc)
                else:
                    # Component never spawned or already reaped; leftover Job handled below.
                    results[name] = {"exit_verified": True, "root_process_exit_verified": True,
                                     "job_tree_cleanup_verified": True,
                                     "verification_reason": "NOT_SPAWNED", "forced": False}
            except Exception as exc:  # noqa: BLE001 - one component must never block the rest
                self._record_diag_safe("component_cleanup_exception", component=name,
                                       error=f"{type(exc).__name__}: {exc}")
                self._safe_audit("component_stop_unverified", component=name,
                                 exit_verified=False, verification_reason="CLEANUP_EXCEPTION",
                                 error=f"{type(exc).__name__}: {exc}")
                results[name] = {"exit_verified": False, "root_process_exit_verified": False,
                                 "job_tree_cleanup_verified": False,
                                 "verification_reason": "CLEANUP_EXCEPTION", "forced": False}
            finally:
                # R7-P0-B: shutdown outermost exception isolation. Even a raising
                # _close_handle (injected bug/OSError subclass) must never abort the
                # component loop or skip later components' cleanup.
                try:
                    self._procs.pop(name, None)
                except Exception:
                    pass
                try:
                    self._close_handle(name)
                except Exception as exc:  # noqa: BLE001 - isolate per-component close failure
                    self._record_diag_safe("close_handle_exception", component=name,
                                           error=f"{type(exc).__name__}: {exc}")
            # R8: no kill-on-close flag is ever armed; leftover Job is still released
            # via release_without_kill() (read-back verified) and strong-ref retained
            # on failure. Tree cleanup verified only if pre-release members == [].
            leftover_job = self._jobs.pop(name, None)
            if leftover_job is not None:
                try:
                    released, ltree_ok, lcount = self._safe_release_and_verify_tree(leftover_job)
                except Exception as exc:  # noqa: BLE001 - leftover cleanup must not abort loop
                    self._record_diag_safe("leftover_job_release_exception", component=name,
                                           error=f"{type(exc).__name__}: {exc}")
                    self._keep_job_reference(leftover_job)
                    released, ltree_ok, lcount = False, False, None
                cur = results.get(name) or {}
                prev_exit_ok = cur.get("exit_verified") is True
                prev_tree_ok = cur.get("job_tree_cleanup_verified", True) is True
                merged_exit = bool(prev_exit_ok and ltree_ok)
                if merged_exit:
                    vreason = cur.get("verification_reason", "NOT_SPAWNED")
                elif not prev_exit_ok:
                    vreason = cur.get("verification_reason") or "CLEANUP_UNVERIFIED"
                else:
                    vreason = ("LEFTOVER_JOB_SAFE_RELEASED" if released
                               else "LEFTOVER_JOB_SAFE_RELEASE_FAILED")
                results[name] = {
                    **cur,
                    "exit_verified": merged_exit,
                    "job_tree_cleanup_verified": bool(prev_tree_ok and ltree_ok),
                    "job_safe_released": released,
                    "leftover_job_member_count": lcount,
                    "verification_reason": vreason,
                }
            row = self._state["components"][name]
            res = results.get(name, {})
            if res.get("exit_verified") is True:
                row["pid"] = None
                row["status"] = "stopped" if self._enabled.get(name, True) else "disabled"
                row["exit_verified"] = True
            else:
                row["exit_verified"] = False
                if row.get("status") == "stopped":
                    row["status"] = "stop_incomplete"
            for k in ("root_process_exit_verified", "job_tree_cleanup_verified", "job_safe_released"):
                if k in res:
                    row[k] = res[k]

        cleanup_complete = all(r.get("exit_verified") is True for r in results.values())
        # 2) Update in-memory state & attempt bounded best-effort state write LAST.
        self._state["supervisor"].update({
            "status": "stopped" if cleanup_complete else "stop_incomplete",
            "stopped_at": _iso(self._clock()),
            "stop_reason": self._stop_reason,
            "cleanup_incomplete": not cleanup_complete,
        })
        self._save_state_best_effort(exit_path="shutdown_final_state")
        if cleanup_complete:
            self._safe_audit("supervisor_stopped", reason=self._stop_reason,
                             cleanup_incomplete=False)
            # Only clear a stop marker that provably belongs to this instance.
            self._clear_consumed_stop_marker()
        else:
            self._safe_audit("supervisor_shutdown_incomplete",
                             reason=self._stop_reason, cleanup_incomplete=True,
                             unverified=[n for n, r in results.items() if r.get("exit_verified") is not True],
                             job_tree_unverified=[n for n, r in results.items()
                                                  if r.get("job_tree_cleanup_verified", True) is not True])
        return cleanup_complete

    # ---- main loop ------------------------------------------------------- #
    def run(self) -> int:
        lock = wake_daemon.SingleInstanceLock(lock_path(self.root))
        if not lock.acquire():
            print(json.dumps({
                "schema": SCHEMA,
                "status": "ALREADY_RUNNING",
                "lock": str(lock_path(self.root)),
            }, ensure_ascii=False), file=self._stream, flush=True)
            return EXIT_ALREADY_RUNNING
        previous_handlers: dict = {}

        def _handle(signum, _frame):
            self._stop_reason = f"signal:{signum}"
            self._stop_event.set()

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle)
            except (ValueError, OSError):
                pass
        self._started_wall_ts = float(self._clock())
        started = self._clock()
        cycles = 0
        rc = 0
        cleanup_ok = False
        try:
            try:
                self._prepare_state()
                self._save_state()
            except Exception as exc:  # noqa: BLE001 - initial state write failure must not skip cleanup
                self._record_lock_diagnostic(exc, exit_path="startup_save")
            self._audit_started = self._safe_audit(
                "supervisor_started", pid=os.getpid(),
                components=[name for name in COMPONENTS if self._enabled[name]],
                workspace=self.workspace,
                prior_unclean_exit=bool(self._prior_unclean),
                prior_shutdown_incomplete=bool(self._prior_unclean))
            if self._prior_unclean:
                self._state["supervisor"]["prior_instance"] = dict(self._prior_unclean)
                self._safe_audit("prior_unclean_shutdown_detected", **self._prior_unclean)
            self._state["supervisor"]["status"] = "running"
            while True:
                now = self._clock()
                # R8: check this execution's own immutable request file first.
                own_marker = read_execution_stop(self.root, self._execution_id)
                if own_marker is not None:
                    self._stop_reason = "stop-file"
                    self._safe_audit("stop_marker_consumed",
                                     actor=own_marker.get("actor", ""),
                                     reason=own_marker.get("reason", ""),
                                     marker_source="execution_scoped",
                                     target_execution_id=self._execution_id)
                    break
                marker = self._consume_legacy_stop_marker()
                if marker is not None:
                    self._stop_reason = "stop-file"
                    self._safe_audit("stop_marker_consumed", actor=marker.get("actor", ""),
                                     reason=marker.get("reason", ""),
                                     marker_source="legacy_shared_locked",
                                     marker_sha256=marker.get("_consumed_sha256", ""))
                    break
                if self._stop_event.is_set():
                    self._stop_reason = self._stop_reason or "stop-event"
                    break
                if self.max_seconds is not None and now - started >= self.max_seconds:
                    self._stop_reason = self._stop_reason or "max-seconds"
                    break
                if self.max_cycles is not None and cycles >= self.max_cycles:
                    self._stop_reason = self._stop_reason or "max-cycles"
                    break
                cycles += 1
                for name in COMPONENTS:
                    if not self._enabled[name]:
                        continue
                    try:
                        self._poll_component(name, now)
                    except Exception as poll_exc:  # noqa: BLE001 - one component poll must not kill watchdog
                        self._record_diag_safe("component_poll_exception", component=name,
                                               error=f"{type(poll_exc).__name__}: {poll_exc}")
                self._state["supervisor"]["cycle"] = cycles
                self._state["supervisor"]["updated_at"] = _iso(now)
                self._save_state_cycle()
                if self.max_cycles is not None and cycles >= self.max_cycles:
                    self._stop_reason = self._stop_reason or "max-cycles"
                    break
                self._sleep(self.poll_seconds)
        except Exception as exc:  # noqa: BLE001 - still run full cleanup in finally
            self._record_diag_safe("main_loop_exception", error=f"{type(exc).__name__}: {exc}")
            rc = EXIT_SHUTDOWN_INCOMPLETE
        finally:
            try:
                cleanup_ok = bool(self._shutdown())
            except Exception as exc:  # noqa: BLE001 - cleanup must finish even if logic fails
                cleanup_ok = False
                self._record_diag_safe("shutdown_exception", error=f"{type(exc).__name__}: {exc}")
            finally:
                try:
                    lock.release()
                except Exception:
                    pass
                for sig, handler in previous_handlers.items():
                    try:
                        signal.signal(sig, handler)
                    except (ValueError, OSError):
                        pass
        if not cleanup_ok:
            return EXIT_SHUTDOWN_INCOMPLETE
        return rc


def run_supervisor(root: str | os.PathLike, **kwargs: Any) -> int:
    """Convenience wrapper: build a :class:`Supervisor` and run it."""
    return Supervisor(root, **kwargs).run()


# --------------------------------------------------------------------------- #
# read-only status projection
# --------------------------------------------------------------------------- #
def _pid_alive(pid: Any) -> bool | None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        from .process_identity import alive

        return alive(pid)
    except Exception:  # noqa: BLE001 - unknown is honest
        return None


def status_report(root: str | os.PathLike) -> dict:
    """Read-only aggregation for ``coord-supervisor status`` and the tray."""
    base = _root(root)
    state = read_state(base)
    supervisor = dict(state.get("supervisor") or {})
    alive = _pid_alive(supervisor.get("pid"))
    running = bool(supervisor.get("status") == "running" and alive is True)
    components: dict[str, dict] = {}
    for name in COMPONENTS:
        row = dict(state["components"][name])
        row["alive"] = _pid_alive(row.get("pid")) if row.get("pid") else None
        components[name] = row
    cockpit = dict(state.get("cockpit") or {})
    if cockpit.get("enabled") and not cockpit.get("url"):
        cockpit["url"] = f"http://{DEFAULT_HOST}:{cockpit.get('port') or DEFAULT_PORT}/"
    return {
        "schema": SCHEMA,
        "at": _iso(),
        "coord_root": str(base),
        "running": running,
        "supervisor": {
            **supervisor,
            "pid_alive": alive,
        },
        "components": components,
        "cockpit": cockpit,
        "audit_tail": read_audit(base, limit=5),
    }


def render_status(report: dict) -> str:
    """Short human-readable status text for terminals without JSON tooling."""
    lines = [
        f"AEP coordinator supervisor: {'RUNNING' if report.get('running') else 'STOPPED'} "
        f"(pid={report.get('supervisor', {}).get('pid')})",
        f"coord_root: {report.get('coord_root', '')}",
    ]
    for name in COMPONENTS:
        row = report.get("components", {}).get(name, {})
        detail = (
            f"  {name:9s} {str(row.get('status', 'unknown')):8s} "
            f"pid={row.get('pid')} restarts={row.get('restarts', 0)} "
            f"failures={row.get('failures', 0)}"
        )
        if row.get("interpreter_pid"):
            detail += f" interpreter_pid={row['interpreter_pid']}"
        if row.get("creationflags") is not None:
            detail += f" creationflags=0x{int(row['creationflags']):x}"
        if row.get("next_restart_at"):
            detail += f" next_restart_at={row['next_restart_at']}"
        if row.get("last_error"):
            detail += f" last_error={row['last_error']}"
        lines.append(detail)
    cockpit = report.get("cockpit", {})
    if cockpit.get("enabled"):
        lines.append(f"cockpit: {cockpit.get('url', '')}")
        if cockpit.get("token"):
            lines.append(f"token: {cockpit['token']}  (header X-Cockpit-Token)")
        if cockpit.get("token_hint"):
            lines.append(f"token_hint: {cockpit['token_hint']}")
    return "\n".join(lines)


__all__ = [
    "SCHEMA", "STATE_SCHEMA", "AUDIT_SCHEMA", "STOP_SCHEMA", "COMPONENTS",
    "EXIT_ALREADY_RUNNING", "EXIT_SHUTDOWN_INCOMPLETE", "LOG_MAX_BYTES", "LOG_BACKUPS", "supervisor_dir",
    "CONSOLE_ISOLATION_NEW_PROCESS_GROUP", "CONSOLE_ISOLATION_DETACHED", "child_creationflags",
    "STOP_REQUESTS_DIR", "STOP_LOCK_NAME", "stop_requests_dir", "stop_lock_path",
    "stop_file_lock", "execution_stop_path", "read_execution_stop",
    "clear_execution_stop",
    "state_path", "audit_path", "stop_path", "lock_path", "log_path",
    "rotate_log", "read_state", "append_audit",
    "read_audit", "stop_requested", "request_stop", "clear_stop",
    "build_commands", "Supervisor", "run_supervisor", "status_report",
    "render_status",
]
