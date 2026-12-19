"""Real liveness probing and quota-exhausted failover for unattended agents.

``shared_feed.discover_agents`` / ``roster`` answer "which agents left a trace
in the coordination zone".  That is a trace inventory, not liveness: a fresh
heartbeat file with a dead PID looks identical to a live worker, and an expired
heartbeat is stale evidence rather than proof the process is gone.

This module adds the missing read-only truth layer (schema ``aep-liveness-v1``)
and the failover write path that follows from it:

* ``probe`` / ``probe_agent`` combine four independent signals -- OS process
  liveness for the heartbeat PID (``process_identity.alive``), the presence
  heartbeat timestamp (``live_channel``), active task claims
  (``claims/*/owner.json``) and quota signals (the coordination quota record
  and the runtime ledger's ``quota.signal`` events) -- into one of four
  states: ``ONLINE_IDLE``, ``BUSY_GENERATING``, ``QUOTA_EXHAUSTED`` or
  ``OFFLINE_STALE``.  A window-title probe is included as optional extra
  evidence.  The probe never wakes, never claims and never writes any file.
* ``failover`` is the only write path.  Triggered explicitly or by the wake
  daemon after three consecutive wake failures, it records the quota/blocked
  state, releases every active claim the agent holds back to the unclaimed
  queue (the same owner-checked release ``coord-release`` performs), appends an
  immutable audit event, writes a write-once checkpoint summary, and generates
  a handoff brief pointing at the next ``ONLINE_IDLE`` candidate.  The brief is
  a suggestion: the candidate still has to acknowledge and claim the task.

The probe is standard-library only.  On Windows the PID check uses
``OpenProcess``/``GetExitCodeProcess`` through ``process_identity`` and the
window-title probe uses ``EnumWindows``/``GetWindowTextW``; on other platforms
both degrade to ``None`` (unknown), never to a guessed ``True``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4

from ..federation.locking import workspace_lock
from ..isotime import parse_iso_or_none
from . import live_channel, process_identity, role_contract, roles_scaffold, shared_feed

SCHEMA = "aep-liveness-v1"
FAILOVER_SCHEMA = "aep-failover-v1"
AUDIT_SCHEMA = "aep-failover-audit-v1"
CHECKPOINT_SCHEMA = "aep-failover-checkpoint-v1"
BRIEF_SCHEMA = "aep-failover-brief-v1"
QUOTA_SCHEMA = "aep-liveness-quota-v1"
BLOCKED_SCHEMA = "aep-liveness-blocked-v1"

ONLINE_IDLE = "ONLINE_IDLE"
BUSY_GENERATING = "BUSY_GENERATING"
QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
OFFLINE_STALE = "OFFLINE_STALE"
STATES = (ONLINE_IDLE, BUSY_GENERATING, QUOTA_EXHAUSTED, OFFLINE_STALE)

#: Reasons that mean "the agent has no quota left" and are written as a quota
#: record so later probes keep reporting QUOTA_EXHAUSTED until it recovers.
QUOTA_REASONS = ("quota_exhausted", "credit_exhausted", "usage_limit")
#: Every reason accepted by ``failover``.
FAILOVER_REASONS = (
    "quota_exhausted", "credit_exhausted", "usage_limit", "time_limit",
    "heartbeat_timeout", "wake_failed_3x",
)

_AGENT = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_TASK = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,63}$")

#: Quota markers mirrored from runtime/do_runner.py::_QUOTA_MARKERS so a
#: heartbeat/attempt detail that names a quota error is recognised here too.
_QUOTA_MARKERS = (
    "quota", "rate limit", "rate-limit", "too many requests", "429",
    "usage limit", "out of credits", "insufficient credits", "credit balance",
    "额度", "配额",
)

#: A quota signal older than this is stale evidence, not an active exhaustion.
DEFAULT_QUOTA_TTL_SECONDS = 24.0 * 3600.0
#: A claim without an explicit expiry inherits this lease (same as coord-claim).
DEFAULT_CLAIM_TTL_HOURS = 48.0

LIVENESS_DIR = "liveness"
AUDIT_NAME = "audit.jsonl"
QUOTA_DIR = "quota"
BLOCKED_DIR = "blocked"
CHECKPOINT_DIR = "checkpoints"
BRIEF_DIR = "briefs"
LOCK_NAME = ".lock"
ROLES_PARTS = ("shared", "roles.json")

#: Role used for a released task when the failed agent was not the commander.
SUCCESSOR_ROLE = {
    "id": "successor",
    "display_name": "接力执行",
    "responsibility": "接手因额度耗尽或其他阻塞而被释放的在途任务，核对现有产物与证据后继续推进",
    "required_capability": ["cli"],
    "optional_signals": [],
    "handoff_hint": "先读取交接摘要与已释放任务列表，再按需认领任务，不要改动他人未交接的工作",
}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _agent(value: object) -> str:
    text = str(value or "").strip().lower()
    if not _AGENT.fullmatch(text):
        raise ValueError(f"invalid agent name: {value!r}")
    return text


def _epoch(now: object = None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, bool):
        raise TypeError("now must be a timestamp, datetime, ISO string or None")
    if isinstance(now, (int, float)):
        return float(now)
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    if isinstance(now, str):
        parsed = parse_iso_or_none(now, assume_utc=True)
        if parsed is None:
            raise ValueError("now is not an ISO-8601 timestamp")
        return parsed.timestamp()
    raise TypeError("now must be a timestamp, datetime, ISO string or None")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _parse_epoch(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    parsed = parse_iso_or_none(value, assume_utc=True)
    return parsed.timestamp() if parsed is not None else None


def _read_json(path: Path) -> object:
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


def _write_once(path: Path, payload: dict) -> None:
    """Create a file exactly once; an existing file is never overwritten."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def _liveness_root(root: Path) -> Path:
    return Path(root) / LIVENESS_DIR


def _lock_path(root: Path) -> Path:
    return _liveness_root(root) / LOCK_NAME


def _rel(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return str(path)


# --------------------------------------------------------------------------- #
# read-only OS probes
# --------------------------------------------------------------------------- #
def _default_process_alive(pid: int) -> bool | None:
    return process_identity.alive(pid)


def _default_window_title(pid: int) -> str | None:
    """Title of the first visible top-level window owned by *pid* (Windows only).

    Read-only: enumerates windows and reads titles; never activates, focuses or
    modifies a window.  Returns ``None`` off Windows or on any failure.
    """
    if os.name != "nt" or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        found: list[str] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _callback(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                owner = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value != pid:
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                if buffer.value.strip():
                    found.append(buffer.value.strip())
                    return False
            except Exception:  # noqa: BLE001 - enumeration must never crash a probe
                return True
            return True

        user32.EnumWindows(_callback, 0)
        return found[0] if found else None
    except Exception:  # noqa: BLE001 - unknown is honest, a guess is not
        return None


# --------------------------------------------------------------------------- #
# signal readers (read-only)
# --------------------------------------------------------------------------- #
def _read_claims(root: Path, now_epoch: float) -> list[dict]:
    folder = Path(root) / "claims"
    if not folder.is_dir():
        return []
    rows: list[dict] = []
    for owner in sorted(folder.glob("*/owner.json")):
        data = _read_json(owner)
        if not isinstance(data, dict):
            continue
        agent = str(data.get("agent") or "").strip().lower()
        if not _AGENT.fullmatch(agent):
            continue
        expires = _parse_epoch(data.get("expires_at"))
        at = _parse_epoch(data.get("at"))
        if expires is None and at is not None:
            expires = at + DEFAULT_CLAIM_TTL_HOURS * 3600.0
        active = expires is None or expires > now_epoch
        paths = data.get("paths")
        rows.append({
            "task": str(data.get("task") or owner.parent.name),
            "agent": agent,
            "at": data.get("at") or "",
            "expires_at": _iso(expires) if expires is not None else "",
            "paths": [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else [],
            "active": bool(active),
        })
    return rows


def _read_quota_record(root: Path, agent: str) -> dict | None:
    data = _read_json(_liveness_root(root) / QUOTA_DIR / f"{agent}.json")
    return data if isinstance(data, dict) else None


def _read_blocked_record(root: Path, agent: str) -> dict | None:
    data = _read_json(_liveness_root(root) / BLOCKED_DIR / f"{agent}.json")
    return data if isinstance(data, dict) and data.get("blocked") else None


def _read_ledger_signals(workspace: Path | None, now_epoch: float) -> dict:
    """Read ``runtime/events.jsonl`` directly (no Ledger object, no lock file).

    Opening the runtime ``Ledger`` creates a lock file, which a read-only probe
    must not do.  Parsing the append-only log line by line keeps the probe
    write-free; corrupt or partial lines are skipped, never guessed at.
    """
    result: dict = {"quota": {}, "open_attempts": {}, "present": False}
    if workspace is None:
        return result
    events_path = Path(workspace) / "runtime" / "events.jsonl"
    if not events_path.is_file():
        return result
    result["present"] = True
    started: dict[str, dict] = {}
    ended: set[str] = set()
    quota: dict[str, dict] = {}
    try:
        lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return result
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            envelope = json.loads(line)
        except ValueError:
            continue
        if not isinstance(envelope, dict):
            continue
        etype = envelope.get("type")
        data = envelope.get("data")
        if not isinstance(data, dict):
            continue
        if etype == "quota.signal":
            agent = str(data.get("agent") or "").strip().lower()
            if not _AGENT.fullmatch(agent):
                continue
            ts = _parse_epoch(envelope.get("ts"))
            if ts is None:
                continue
            quota[agent] = {
                "agent": agent,
                "state": str(data.get("state") or ""),
                "detail": str(data.get("detail") or ""),
                "reset_at": data.get("reset_at") or "",
                "source": str(data.get("source") or "ledger"),
                "at": envelope.get("ts"),
                "epoch": ts,
            }
        elif etype == "attempt.started":
            attempt_id = str(data.get("attempt_id") or "")
            agent = str(data.get("agent") or "").strip().lower()
            if not attempt_id or not _AGENT.fullmatch(agent):
                continue
            started[attempt_id] = {
                "attempt_id": attempt_id,
                "task": str(data.get("task_id") or ""),
                "agent": agent,
                "at": envelope.get("ts") or "",
            }
        elif etype == "attempt.ended":
            attempt_id = str(data.get("attempt_id") or "")
            if attempt_id:
                ended.add(attempt_id)
    open_attempts: dict[str, list[dict]] = {}
    for attempt_id, row in started.items():
        if attempt_id not in ended:
            open_attempts.setdefault(row["agent"], []).append(row)
    result["quota"] = quota
    result["open_attempts"] = open_attempts
    return result


def commander_pool(root: str | os.PathLike) -> list[str]:
    """Ordered commander candidates declared in ``shared/roles.json``.

    Sources: ``pools.commander`` first, then any agent mapped to
    ``commander`` in ``roles`` / ``agents``.  Invalid names are dropped.
    """
    base = Path(root)
    ordered: list[str] = []
    for name in roles_scaffold.pool(base, "commander"):
        if name not in ordered:
            ordered.append(name)
    data = _read_json(base.joinpath(*ROLES_PARTS))
    if isinstance(data, dict):
        roles = data.get("roles")
        if isinstance(roles, dict):
            for agent, role in roles.items():
                who = str(agent or "").strip().lower()
                if str(role or "").strip().lower() == "commander" and _AGENT.fullmatch(who) and who not in ordered:
                    ordered.append(who)
        agents = data.get("agents")
        if isinstance(agents, dict):
            for agent, row in agents.items():
                who = str(agent or "").strip().lower()
                role = row.get("role") if isinstance(row, dict) else row
                if str(role or "").strip().lower() == "commander" and _AGENT.fullmatch(who) and who not in ordered:
                    ordered.append(who)
        elif isinstance(agents, list):
            for row in agents:
                if not isinstance(row, dict):
                    continue
                who = str(row.get("agent") or "").strip().lower()
                if (str(row.get("role") or "").strip().lower() == "commander"
                        and _AGENT.fullmatch(who) and who not in ordered):
                    ordered.append(who)
    return ordered


def is_commander(root: str | os.PathLike, agent: str) -> bool:
    """True when ``shared/roles.json`` assigns *agent* the commander role.

    Accepted shapes: ``{"roles": {"<agent>": "commander"}}``,
    ``{"pools": {"commander": ["<agent>", ...]}}``,
    ``{"agents": {"<agent>": {"role": "commander"}}}`` or
    ``{"agents": [{"agent": "<agent>", "role": "commander"}]}``.
    """
    who = _agent(agent)
    return who in commander_pool(root)


def _active_quota(root: Path, agent: str, ledger_quota: dict | None,
                  presence: dict | None, now_epoch: float) -> dict | None:
    """Latest non-expired exhausted quota signal for *agent*, or ``None``."""
    candidates: list[dict] = []
    record = _read_quota_record(root, agent)
    if isinstance(record, dict):
        epoch = _parse_epoch(record.get("at"))
        if epoch is not None:
            candidates.append({
                "agent": agent,
                "state": str(record.get("state") or "exhausted"),
                "reason": str(record.get("reason") or ""),
                "reset_at": record.get("reset_at") or "",
                "source": str(record.get("source") or "liveness"),
                "at": record.get("at"),
                "epoch": epoch,
                "failover_id": str(record.get("failover_id") or ""),
            })
    if isinstance(ledger_quota, dict):
        candidates.append({
            "agent": agent,
            "state": str(ledger_quota.get("state") or ""),
            "reason": str(ledger_quota.get("detail") or ""),
            "reset_at": ledger_quota.get("reset_at") or "",
            "source": str(ledger_quota.get("source") or "ledger"),
            "at": ledger_quota.get("at"),
            "epoch": float(ledger_quota.get("epoch") or 0.0),
            "failover_id": "",
        })
    if not candidates:
        return None
    latest = max(candidates, key=lambda row: row["epoch"])
    if latest["state"] != "exhausted":
        return None
    if now_epoch - latest["epoch"] > DEFAULT_QUOTA_TTL_SECONDS:
        return None
    reset = _parse_epoch(latest.get("reset_at"))
    if reset is not None and reset <= now_epoch:
        return None
    # A fresh, alive heartbeat after the quota signal proves the agent resumed.
    if presence and presence.get("alive"):
        presence_epoch = presence.get("epoch")
        if isinstance(presence_epoch, (int, float)) and presence_epoch > latest["epoch"]:
            return None
    return latest


# --------------------------------------------------------------------------- #
# probe
# --------------------------------------------------------------------------- #
def _presence_view(row: dict | None) -> dict | None:
    if not row:
        return None
    keys = ("agent", "state", "at", "epoch", "ttl_s", "pid", "adapter", "task",
            "attempt_id", "age_s", "fresh", "serving", "working", "alive")
    return {key: row.get(key) for key in keys if key in row}


def probe_agent(root: str | os.PathLike, agent: str, *, workspace: str | os.PathLike | None = None,
                now: object = None, process_alive=None, window_title=None,
                presence: dict | None = None, claims: list[dict] | None = None,
                ledger: dict | None = None) -> dict:
    """Classify one agent from process, heartbeat, claim and quota signals."""
    root = Path(root)
    who = _agent(agent)
    epoch = _epoch(now)
    if presence is None:
        rows = {row["agent"]: row for row in live_channel.presence_rows(root, now=epoch)}
        presence = rows.get(who)
    if claims is None:
        claims = [row for row in _read_claims(root, epoch) if row["agent"] == who]
    if ledger is None:
        ledger = _read_ledger_signals(Path(workspace) if workspace else None, epoch)
    alive_fn = _default_process_alive if process_alive is None else process_alive
    title_fn = _default_window_title if window_title is None else window_title

    pid = presence.get("pid") if presence else None
    pid_valid = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
    process_alive_result: bool | None = None
    title: str | None = None
    if pid_valid:
        try:
            process_alive_result = alive_fn(pid)
        except Exception:  # noqa: BLE001 - unknown is honest
            process_alive_result = None
        if process_alive_result is not False:
            try:
                title = title_fn(pid)
            except Exception:  # noqa: BLE001
                title = None

    ledger_quota = (ledger.get("quota") or {}).get(who)
    quota = _active_quota(root, who, ledger_quota, presence, epoch)
    open_attempts = list((ledger.get("open_attempts") or {}).get(who) or [])
    active_claims = [row for row in claims if row.get("active")]
    blocked = _read_blocked_record(root, who)

    if quota is not None:
        state = QUOTA_EXHAUSTED
        reason = f"quota_exhausted:{quota.get('source') or 'signal'}"
        if quota.get("reason"):
            reason = f"quota_exhausted:{quota['reason'][:80]}"
    elif presence and presence.get("alive"):
        if process_alive_result is False:
            state, reason = OFFLINE_STALE, "process_gone"
        elif presence.get("working"):
            state, reason = BUSY_GENERATING, "working_heartbeat"
        elif open_attempts:
            state, reason = BUSY_GENERATING, "open_attempt"
        else:
            state, reason = ONLINE_IDLE, "serving_heartbeat"
    elif presence:
        state = OFFLINE_STALE
        if presence.get("state") == "offline":
            reason = "presence_offline"
        else:
            reason = "heartbeat_expired"
    else:
        state = OFFLINE_STALE
        reason = "no_live_presence"

    return {
        "agent": who,
        "state": state,
        "reason": reason,
        "online": state == ONLINE_IDLE,
        "available": state == ONLINE_IDLE and not active_claims and not blocked,
        "blocked": bool(blocked),
        "blocked_info": blocked if blocked else None,
        "commander": is_commander(root, who),
        "presence": _presence_view(presence),
        "process": {"pid": pid if pid_valid else None, "alive": process_alive_result,
                    "window_title": title},
        "claims": claims,
        "active_claims": [row["task"] for row in active_claims],
        "open_attempts": open_attempts,
        "quota": quota,
    }


def _candidate_order(row: dict) -> tuple:
    return (len(row.get("active_claims") or []), 1 if row.get("blocked") else 0, row["agent"])


def candidates(probe_result: dict, *, exclude: tuple[str, ...] | list[str] = ()) -> list[dict]:
    """``ONLINE_IDLE`` agents in deterministic order (least loaded, then name)."""
    skip = {str(name).strip().lower() for name in exclude}
    rows = [
        row for row in probe_result.get("agents", [])
        if row.get("state") == ONLINE_IDLE and row["agent"] not in skip and not row.get("blocked")
    ]
    rows.sort(key=_candidate_order)
    return [
        {
            "agent": row["agent"],
            "state": row["state"],
            "active_claims": list(row.get("active_claims") or []),
            "has_presence": bool(row.get("presence")),
        }
        for row in rows
    ]


def probe(root: str | os.PathLike, *, workspace: str | os.PathLike | None = None,
          now: object = None, process_alive=None, window_title=None,
          agents: list[str] | None = None) -> dict:
    """Read-only liveness report for every known agent (or only *agents*).

    Never wakes an agent, never claims and never creates a file.
    """
    root = Path(root)
    epoch = _epoch(now)
    presence_rows = {row["agent"]: row for row in live_channel.presence_rows(root, now=epoch)}
    claims = _read_claims(root, epoch)
    claims_by_agent: dict[str, list[dict]] = {}
    for row in claims:
        claims_by_agent.setdefault(row["agent"], []).append(row)
    ledger = _read_ledger_signals(Path(workspace) if workspace else None, epoch)
    discovered = shared_feed.discover_agents(root)
    names: set[str] = set(discovered)
    names.update(presence_rows)
    names.update(claims_by_agent)
    names.update((ledger.get("quota") or {}).keys())
    names.update((ledger.get("open_attempts") or {}).keys())
    if agents is not None:
        wanted = {_agent(name) for name in agents}
        names = wanted
    rows = [
        probe_agent(root, name, workspace=workspace, now=epoch, process_alive=process_alive,
                    window_title=window_title, presence=presence_rows.get(name),
                    claims=claims_by_agent.get(name, []), ledger=ledger)
        for name in sorted(names)
    ]
    summary = {state: 0 for state in STATES}
    for row in rows:
        summary[row["state"]] = summary.get(row["state"], 0) + 1
    summary["total"] = len(rows)
    summary["blocked"] = sum(1 for row in rows if row.get("blocked"))
    result = {
        "schema": SCHEMA,
        "at": _iso(epoch),
        "coord_root": str(root),
        "workspace": str(workspace) if workspace else None,
        "read_only": True,
        "states": list(STATES),
        "agents": rows,
        "summary": summary,
    }
    result["candidates"] = candidates(result)
    return result


# --------------------------------------------------------------------------- #
# failover (write path)
# --------------------------------------------------------------------------- #
def _release_claim_locked(root: Path, *, task: str, agent: str) -> dict:
    folder = Path(root) / "claims" / task
    owner = folder / "owner.json"
    if not owner.is_file():
        return {"released": False, "task": task, "reason": "not_claimed"}
    data = _read_json(owner)
    if not isinstance(data, dict):
        return {"released": False, "task": task, "reason": "unreadable_owner"}
    if str(data.get("agent") or "").strip().lower() != agent:
        return {"released": False, "task": task, "reason": "owner_mismatch",
                "owner": data.get("agent")}
    owner.unlink()
    try:
        folder.rmdir()
    except OSError:
        pass
    return {"released": True, "task": task, "agent": agent,
            "previous": {
                "at": data.get("at") or "",
                "expires_at": data.get("expires_at") or "",
                "paths": [p for p in (data.get("paths") or []) if isinstance(p, str)],
            }}


def release_claim(root: str | os.PathLike, *, task: str, agent: str) -> dict:
    """Owner-checked claim release under the liveness lock (same rule as coord-release)."""
    root = Path(root)
    who = _agent(agent)
    task_name = str(task).strip()
    if not _TASK.fullmatch(task_name):
        raise ValueError(f"invalid task id: {task!r}")
    with workspace_lock(_lock_path(root), timeout=30.0):
        return _release_claim_locked(root, task=task_name, agent=who)


def _audit_path(root: Path) -> Path:
    return _liveness_root(root) / AUDIT_NAME


def _last_audit_hash(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return "UNREADABLE"
        if isinstance(row, dict) and isinstance(row.get("event_sha256"), str):
            return row["event_sha256"]
        return "UNREADABLE"
    return ""


def _append_audit(root: Path, event: dict) -> dict:
    """Append one tamper-evident audit event; existing lines are never rewritten."""
    path = _audit_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = _last_audit_hash(path)
    record = {**event, "prev_sha256": previous}
    digest_source = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    record["event_sha256"] = hashlib.sha256(digest_source.encode("utf-8")).hexdigest()
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return record


def read_audit(root: str | os.PathLike, *, limit: int = 50) -> list[dict]:
    path = _audit_path(Path(root))
    if not path.is_file():
        return []
    rows: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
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


def record_quota(root: str | os.PathLike, agent: str, *, reason: str = "usage_limit",
                 detail: str = "", source: str = "ocr", reset_at: str = "",
                 failover_id: str = "", now: object = None) -> dict:
    """Write an active quota-exhausted record so probes report ``QUOTA_EXHAUSTED``.

    Used by the optional OCR observer when it sees a rate/usage limit banner on
    screen.  The record obeys the same expiry rules as a failover quota record
    (``reset_at``, 24h staleness, a later alive heartbeat, a later ledger
    signal).
    """
    base = Path(root)
    who = _agent(agent)
    epoch = _epoch(now)
    record = {
        "schema": QUOTA_SCHEMA,
        "agent": who,
        "state": "exhausted",
        "reason": str(reason or "usage_limit"),
        "detail": str(detail or "")[:200],
        "reset_at": str(reset_at or ""),
        "source": str(source or "ocr"),
        "failover_id": str(failover_id or ""),
        "at": _iso(epoch),
    }
    _atomic_write(_liveness_root(base) / QUOTA_DIR / f"{who}.json", record)
    return record


def mark_blocked(root: str | os.PathLike, agent: str, *, reason: str,
                 failover_id: str = "", now: object = None) -> dict:
    """Record that an agent is blocked (e.g. 3 consecutive wake failures)."""
    root = Path(root)
    who = _agent(agent)
    epoch = _epoch(now)
    record = {
        "schema": BLOCKED_SCHEMA,
        "agent": who,
        "blocked": True,
        "reason": str(reason or "blocked"),
        "failover_id": str(failover_id or ""),
        "at": _iso(epoch),
    }
    _atomic_write(_liveness_root(root) / BLOCKED_DIR / f"{who}.json", record)
    return record


def _neutral_reason(reason: str) -> str:
    """Handoff brief reasons must be neutral prose without shell/path markers."""
    text = reason.replace("_", " ").strip().lower()
    for marker in (";", "|", "&", ">", "<", "`", "$", "\\", "/", ":"):
        text = text.replace(marker, " ")
    return " ".join(text.split()) or "failover"


def failover(root: str | os.PathLike, *, agent: str, reason: str = "quota_exhausted",
             workspace: str | os.PathLike | None = None, now: object = None,
             role: str | None = None, process_alive=None, window_title=None,
             reset_at: str | None = None, note: str = "") -> dict:
    """Fail one agent over: audit + checkpoint + release claims + successor brief.

    The audit event is append-only and hash-chained; the checkpoint and brief
    are write-once files keyed by a fresh failover id.  Claims are released
    only after re-reading them under the liveness lock and confirming the owner
    still matches the failed agent.  Nothing is sent to the candidate: the
    brief is a suggestion that still needs acknowledgement and a claim.
    """
    root = Path(root)
    who = _agent(agent)
    if reason not in FAILOVER_REASONS:
        raise ValueError(f"unknown failover reason {reason!r}; known: {', '.join(FAILOVER_REASONS)}")
    epoch = _epoch(now)
    moment = datetime.fromtimestamp(epoch, timezone.utc)
    failover_id = moment.strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8]

    snapshot = probe(root, workspace=workspace, now=epoch, process_alive=process_alive,
                     window_title=window_title, agents=[who])
    row = snapshot["agents"][0]
    commander = bool(row.get("commander")) or str(role or "").strip().lower() == "commander"

    with workspace_lock(_lock_path(root), timeout=30.0):
        released: list[dict] = []
        # Re-read claims under the lock: a renewal that landed while we waited
        # must not be released on the strength of a stale observation.
        current_claims = [
            claim for claim in _read_claims(root, epoch)
            if claim["agent"] == who and claim["active"]
        ]
        for claim in current_claims:
            outcome = _release_claim_locked(root, task=claim["task"], agent=who)
            if outcome.get("released"):
                released.append({
                    "task": claim["task"],
                    "paths": claim["paths"],
                    "expires_at": claim["expires_at"],
                })

        quota_record = None
        if reason in QUOTA_REASONS:
            quota_record = {
                "schema": QUOTA_SCHEMA,
                "agent": who,
                "state": "exhausted",
                "reason": reason,
                "reset_at": reset_at or "",
                "source": "failover",
                "failover_id": failover_id,
                "at": _iso(epoch),
            }
            _atomic_write(_liveness_root(root) / QUOTA_DIR / f"{who}.json", quota_record)

        released_tasks = [item["task"] for item in released]
        checkpoint = {
            "schema": CHECKPOINT_SCHEMA,
            "failover_id": failover_id,
            "at": _iso(epoch),
            "agent": who,
            "reason": reason,
            "note": str(note or ""),
            "state_before": row["state"],
            "reason_before": row["reason"],
            "commander": commander,
            "presence": row.get("presence"),
            "process": row.get("process"),
            "quota": row.get("quota"),
            "claims": current_claims,
            "released_tasks": released_tasks,
            "summary": (
                f"agent {who} failed over ({reason}) while {row['state']}; "
                f"released {len(released_tasks)} claim(s)"
            ),
            "resume_hint": (
                "Read this checkpoint and the released task records, then claim the "
                "tasks before acting; do not modify work that was not handed over."
            ),
        }
        checkpoint_path = _liveness_root(root) / CHECKPOINT_DIR / f"{failover_id}.json"
        _write_once(checkpoint_path, checkpoint)

        # Candidate selection is read-only; the failed agent and blocked nodes
        # are excluded and the order is deterministic (least loaded, then name).
        after_snapshot = probe(root, workspace=workspace, now=epoch,
                               process_alive=process_alive, window_title=window_title)
        ordered = candidates(after_snapshot, exclude=[who])
        pool = commander_pool(root) if commander else []
        if commander and pool:
            def _successor_order(row: dict) -> tuple:
                try:
                    rank = pool.index(row["agent"])
                except ValueError:
                    rank = len(pool)
                return (rank, len(row.get("active_claims") or []), row["agent"])
            ordered = sorted(ordered, key=_successor_order)
        candidate = ordered[0] if ordered else None
        brief = None
        brief_path = None
        if candidate is not None:
            handoff = role_contract.handoff_brief(
                "commander" if commander else SUCCESSOR_ROLE,
                from_agent=who, to_agent=candidate["agent"],
                reason=_neutral_reason(reason),
            )
            next_commands = [
                f"aep --coord-root {root} coord-claim --agent {candidate['agent']} --task {task}"
                for task in released_tasks
            ]
            brief = {
                "schema": BRIEF_SCHEMA,
                "failover_id": failover_id,
                "at": _iso(epoch),
                "from_agent": who,
                "to_agent": candidate["agent"],
                "role": "commander" if commander else "successor",
                "reason": reason,
                "released_tasks": released_tasks,
                "checkpoint_ref": _rel(root, checkpoint_path),
                "handoff": handoff,
                "next_commands": next_commands,
                "note": (
                    "Brief only: the candidate must acknowledge and claim the tasks; "
                    "nothing was sent, claimed or approved on its behalf."
                ),
            }
            brief_path = _liveness_root(root) / BRIEF_DIR / f"{failover_id}.json"
            _write_once(brief_path, brief)

        if released or commander:
            status = "FAILED_OVER" if (released or brief) else "NO_CANDIDATE"
        elif brief is not None:
            status = "BRIEFED"
        else:
            status = "NO_LEASE"

        audit_event = _append_audit(root, {
            "schema": AUDIT_SCHEMA,
            "id": failover_id,
            "at": _iso(epoch),
            "agent": who,
            "reason": reason,
            "role": "commander" if commander else ("claim_holder" if current_claims else ""),
            "state_before": row["state"],
            "reason_before": row["reason"],
            "released_tasks": released_tasks,
            "checkpoint": _rel(root, checkpoint_path),
            "brief": _rel(root, brief_path) if brief_path else None,
            "candidate": candidate["agent"] if candidate else None,
            "status": status,
            "note": str(note or ""),
        })

    return {
        "schema": FAILOVER_SCHEMA,
        "failover_id": failover_id,
        "at": _iso(epoch),
        "agent": who,
        "reason": reason,
        "status": status,
        "state_before": row["state"],
        "reason_before": row["reason"],
        "commander": commander,
        "released_tasks": released_tasks,
        "released": released,
        "checkpoint": checkpoint,
        "checkpoint_file": _rel(root, checkpoint_path),
        "brief": brief,
        "brief_file": _rel(root, brief_path) if brief_path else None,
        "candidate": candidate,
        "candidates": ordered,
        "quota_recorded": quota_record is not None,
        "audit": audit_event,
        "note": (
            "claims were released back to the unclaimed queue; the brief is a "
            "suggestion and does not claim or wake the candidate"
        ),
    }


__all__ = [
    "SCHEMA", "FAILOVER_SCHEMA", "AUDIT_SCHEMA", "CHECKPOINT_SCHEMA",
    "BRIEF_SCHEMA", "QUOTA_SCHEMA", "BLOCKED_SCHEMA", "STATES",
    "ONLINE_IDLE", "BUSY_GENERATING", "QUOTA_EXHAUSTED", "OFFLINE_STALE",
    "QUOTA_REASONS", "FAILOVER_REASONS", "DEFAULT_QUOTA_TTL_SECONDS",
    "SUCCESSOR_ROLE", "is_commander", "commander_pool", "probe", "probe_agent", "candidates",
    "release_claim", "mark_blocked", "record_quota", "failover", "read_audit",
]
