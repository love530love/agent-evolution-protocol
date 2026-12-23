"""Event-driven wake daemon for the local multi-agent coordination bridge.

The daemon does not run a model.  It consumes explicit wake_request files
created by `bridge.py wake`, calls the target adapter, and writes an audit log.
Use `--once` for tests or supervised runs; use `--watch` for a local background
worker with no model-token polling.

On top of the legacy queue it also watches the shared feed for high-priority
unread events (``user_instruction``, ``announcement`` or a catfish challenge):
when the target agent is ``ONLINE_IDLE`` the daemon triggers one wake through
the calibrated router, with a per-agent cooldown and exponential backoff.  After
three consecutive wake failures the agent is marked blocked and a failover is
triggered so its claims go back to the unclaimed queue and the next idle
candidate receives a handoff brief.  The watch loop holds a single-instance
file lock and exits gracefully on SIGINT/SIGTERM.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

from agent_evolution_protocol.coordination import powershell7


ROOT = Path(__file__).resolve().parent
QUEUE = ROOT / "wake_queue"
DONE = ROOT / "wake_done"
FAILED = ROOT / "wake_failed"
PENDING = ROOT / "wake_pending"
LOG = ROOT / "wake_log.jsonl"
ADAPTERS = ROOT / "wake_adapters"
COOLDOWN_SECONDS = 30
DEFAULT_WAKE_TTL_HOURS = 24.0
DEFER_LOG_SECONDS = 600.0
_DEFER_LOGGED: dict[str, float] = {}

# --------------------------------------------------------------------------- #
# event-driven watch (shared_feed -> calibrated wake router -> failover)
# --------------------------------------------------------------------------- #
WATCH_SCHEMA = "aep-wake-watch-v1"
STATE_NAME = "wake_watch_state.json"
DAEMON_LOCK_NAME = "wake_daemon.lock"
HIGH_PRIORITY_CATEGORIES = ("user_instruction", "announcement")
CATFISH_KIND = "catfish_challenge"
MAX_WAKE_FAILURES = 3
BACKOFF_BASE_SECONDS = 30.0
BACKOFF_MAX_SECONDS = 600.0
SUCCESS_STATUSES = frozenset({"DELIVERED", "ACKNOWLEDGED"})
EXIT_ALREADY_RUNNING = 3
MAX_HANDLED_PER_AGENT = 200
_HELD_LOCKS: set[str] = set()


def _moment(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _wake_deadline(event: dict) -> datetime | None:
    """Mirror wake_ingress.expiry_info: declared expires_at, else at + ttl."""
    explicit = _moment(event.get("expires_at"))
    if explicit is not None:
        return explicit
    at = _moment(event.get("at"))
    return at + timedelta(hours=DEFAULT_WAKE_TTL_HOURS) if at is not None else None


def _wake_defer(event: dict) -> tuple[datetime | None, bool]:
    """Mirror wake_ingress.defer_info: (hold-until, invalid)."""
    raw = event.get("defer_until")
    if raw is None or raw == "":
        return None, False
    parsed = _moment(raw)
    if parsed is None:
        return None, True
    return parsed, False


def stamp() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def adapter_report(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            return {key: item[key] for key in ("status", "method", "task_delivered", "agent_accepted") if key in item}
    return {}


def structured_wake_evidence(stdout: str) -> dict | None:
    """Extract a structured physical-delivery receipt from adapter output.

    An adapter or managed executor may print one JSON object carrying
    ``before_probe``, ``after_probe`` and ``marker`` (plus optional ``action``,
    ``dispatched``, ``error``, ``expected_hwnd``).  When present, the watcher
    grades it with :mod:`physical_delivery` instead of falling back to the
    adapter's generic ``status``/``task_delivered`` flags, so verified evidence
    counts as ``DELIVERED`` and does not trip the 3-failure breaker.
    """
    for line in reversed(stdout.splitlines()):
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(item, dict):
            continue
        if all(key in item for key in ("before_probe", "after_probe", "marker")):
            return item
    return None


def append_log(entry: dict) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def write_json(path: Path, data: dict) -> None:
    try:
        from .foundation.io import write_json_atomic
    except ImportError:  # direct source-file loader used by legacy tests
        from agent_evolution_protocol.coordination.foundation.io import write_json_atomic
    write_json_atomic(path, data, indent=2)


def _load_timeout_recovery():
    """Load the TASK-004 policy module in both package and direct-file modes."""
    try:
        from . import timeout_recovery
    except ImportError:  # direct source-file loader used by legacy tests
        from agent_evolution_protocol.coordination import timeout_recovery
    return timeout_recovery


def claim_deadline(event: dict) -> str:
    seconds = _load_timeout_recovery().clamp_claim_timeout(
        event.get("claim_timeout_seconds", 600))
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).astimezone().isoformat(timespec="seconds")


def mark_pending(event: dict, *, status: str) -> None:
    if event.get("dry_run"):
        return
    record = {
        **event,
        "adapter_status": status,
        "pending_since": stamp(),
        "claim_deadline": claim_deadline(event),
        "acceptance_required": "target agent must write claim or task-state for the same task",
    }
    write_json(PENDING / f"{event.get('id', 'unknown')}.json", record)


def move_atomic(src: Path, dst_dir: Path) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / src.name
    os.replace(src, dst)
    return dst


def adapter_for(agent: str) -> Path:
    if not agent or not all(char.islower() or char.isdigit() or char in "_-" for char in agent):
        return ADAPTERS / "__invalid_agent__.ps1"
    repo_root = ROOT.parents[2]
    profile = repo_root / "coordination" / "ui_profiles" / f"{agent}.json"
    if profile.is_file():
        return ADAPTERS / "ui_fallback.ps1"
    return ADAPTERS / f"{agent}.ps1"


def recent_success(agent: str, task: str, now: float) -> str | None:
    if not LOG.exists():
        return None
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-50:]
    except OSError:
        return None
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        # A different task for the same agent is new work, not a wake storm.
        # A focused window or invoked URI is not a delivered task.  Suppress
        # a new wake only after an adapter positively reports delivery.
        if (entry.get("to") != agent or entry.get("task") != task
                or entry.get("status") != "adapter-executed"
                or entry.get("adapter_report", {}).get("task_delivered") is not True):
            continue
        ts = entry.get("monotonic")
        if isinstance(ts, (int, float)) and now - ts < COOLDOWN_SECONDS:
            return str(entry.get("id", ""))
    return None


def _consume_unlocked(path: Path, *, dry_run: bool = False) -> int:
    now = time.monotonic()
    try:
        event = read_json(path)
    except Exception as exc:  # noqa: BLE001
        append_log(dict(at=stamp(), status="bad-event", path=str(path), error=str(exc), monotonic=now))
        move_atomic(path, FAILED)
        return 1

    if event.get("type") != "wake_request":
        append_log(dict(at=stamp(), status="ignored", id=event.get("id"), path=str(path), reason="not wake_request", monotonic=now))
        move_atomic(path, FAILED)
        return 1

    target = event.get("to", "")
    aid = event.get("id", path.stem)
    adapter = adapter_for(target)
    effective_dry_run = dry_run or bool(event.get("dry_run"))

    deadline = _wake_deadline(event)
    if deadline is not None and deadline <= datetime.now(timezone.utc):
        append_log(dict(at=stamp(), status="expired-wake", id=aid, to=target,
                        task=event.get("task"), expires_at=deadline.isoformat(), monotonic=now))
        move_atomic(path, FAILED)
        return 1

    defer_until, defer_invalid = _wake_defer(event)
    if defer_invalid:
        append_log(dict(at=stamp(), status="invalid-defer-until", id=aid, to=target,
                        task=event.get("task"), monotonic=now))
        move_atomic(path, FAILED)
        return 1
    if defer_until is not None and defer_until > datetime.now(timezone.utc):
        # A deferred wake is scheduled work, not a failure: it stays queued and
        # is rechecked each pass.  Log at most once per DEFER_LOG_SECONDS so a
        # watch loop does not fill the audit log with one line per tick.
        key = str(path)
        if now - _DEFER_LOGGED.get(key, float("-inf")) >= DEFER_LOG_SECONDS:
            _DEFER_LOGGED[key] = now
            append_log(dict(at=stamp(), status="deferred-until", id=aid, to=target,
                            task=event.get("task"), defer_until=defer_until.isoformat(),
                            monotonic=now))
        return 0

    duplicate_of = recent_success(target, str(event.get("task", "")), now)
    if duplicate_of:
        append_log(dict(at=stamp(), status="duplicate-wake", id=aid, duplicate_of=duplicate_of, to=target, task=event.get("task"), monotonic=now))
        move_atomic(path, DONE)
        return 0

    if not adapter.exists():
        append_log(dict(at=stamp(), status="missing-adapter", id=aid, to=target, task=event.get("task"), adapter=str(adapter), monotonic=now))
        move_atomic(path, FAILED)
        return 2

    if effective_dry_run:
        append_log(dict(at=stamp(), status="dry-run", id=aid, to=target, task=event.get("task"), adapter=str(adapter), monotonic=now))
        move_atomic(path, DONE)
        return 0

    try:
        pwsh = powershell7.resolve_pwsh7()
    except powershell7.PowerShell7Missing as exc:
        append_log(dict(at=stamp(), status="adapter-error", id=aid, to=target,
                        task=event.get("task"), error=str(exc),
                        diagnostic_code=powershell7.DIAGNOSTIC_CODE, monotonic=now))
        move_atomic(path, FAILED)
        return 3
    cmd = [
        pwsh,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(adapter),
        "-WakeFile",
        str(path),
    ]
    try:
        completed = subprocess.run(cmd, cwd=str(ROOT.parent.parent), text=True,
                                   encoding="utf-8", errors="replace",
                                   capture_output=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        # TASK-004 DELIVERY_TIMEOUT: the adapter request ended, the subtask
        # did not necessarily end, and input may already have been submitted.
        classified = _load_timeout_recovery().classify_timeout("adapter")
        append_log(dict(at=stamp(), status="adapter-timeout", id=aid, to=target,
                        task=event.get("task"),
                        timeout_kind=classified["timeout_kind"],
                        timeout_seconds=classified["limit_seconds"],
                        delivery_call_ended=True, subtask_ended=False,
                        error="TimeoutExpired", monotonic=now))
        move_atomic(path, FAILED)
        return 3
    except Exception as exc:  # noqa: BLE001
        append_log(dict(at=stamp(), status="adapter-error", id=aid, to=target, task=event.get("task"), error=str(exc), monotonic=now))
        move_atomic(path, FAILED)
        return 3

    report = adapter_report(completed.stdout)
    entry = dict(
        at=stamp(),
        status="adapter-executed" if completed.returncode == 0 else "adapter-failed",
        id=aid,
        to=target,
        task=event.get("task"),
        returncode=completed.returncode,
        stdout=completed.stdout[-2000:],
        stderr=completed.stderr[-2000:],
        adapter_report=report,
        monotonic=now,
    )
    append_log(entry)
    if completed.returncode == 0:
        mark_pending(event, status=str(report.get("status", "adapter-executed")))
    move_atomic(path, DONE if completed.returncode == 0 else FAILED)
    return 0 if completed.returncode == 0 else completed.returncode


def consume(path: Path, *, dry_run: bool = False) -> int:
    """Consume one event under the same per-event lock as scoped ingress.

    The source is re-read after acquiring the lock; cancellation can therefore
    win before an adapter starts. The lock is released only after the lifecycle
    rename, preventing a second daemon from sending the same event.
    """
    try:
        from .battle_orders import TaskWriterBusy
        from .wake_ingress import wake_lock, valid_event_id
    except ImportError:  # direct source-file loader used by legacy tests
        from agent_evolution_protocol.coordination.battle_orders import TaskWriterBusy
        from agent_evolution_protocol.coordination.wake_ingress import wake_lock, valid_event_id
    try:
        event_id = valid_event_id(path.stem)
    except ValueError:
        # An unscoped filename has no shared lock to take.  Never run an
        # adapter while unlocked: quarantine the file and let a human inspect it.
        if not path.is_file():
            return 0
        append_log(dict(at=stamp(), status="invalid-event-id", path=str(path),
                        error="filename is not a valid wake ID; adapter not invoked",
                        monotonic=time.monotonic()))
        move_atomic(path, FAILED)
        return 1
    try:
        with wake_lock(QUEUE.parent, event_id):
            if not path.is_file():
                return 0
            return _consume_unlocked(path, dry_run=dry_run)
    except TaskWriterBusy:
        # Another daemon/cancel path owns this event.  Leave it in the queue;
        # consuming it unlocked would duplicate adapter input.
        append_log(dict(at=stamp(), status="deferred-busy", id=event_id,
                        path=str(path), monotonic=time.monotonic()))
        return 0


def queue_items() -> list[Path]:
    QUEUE.mkdir(parents=True, exist_ok=True)
    priority = {"urgent": 0, "high": 1, "normal": 2, "low": 3}

    def order(path: Path):
        # Scheduling hint only. Invalid or absent priority remains runnable at
        # normal priority; consume() still validates the event itself.
        try:
            event = read_json(path)
        except Exception:  # noqa: BLE001
            event = {}
        return (priority.get(str(event.get("priority", "normal")).lower(), 2), path.name)

    return sorted(QUEUE.glob("*.json"), key=order)


class SingleInstanceLock:
    """Non-blocking exclusive lock on the first byte of a lock file.

    POSIX uses ``flock``; Windows uses ``msvcrt.locking``.  A process-local
    registry also refuses a second acquisition in the same process, because
    some platforms treat byte-range locks as per-process rather than per-handle.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self._key = os.path.abspath(str(self.path))
        self._handle = None
        self.acquired = False

    def acquire(self) -> bool:
        if self._key in _HELD_LOCKS:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    handle.close()
                    return False
            else:
                import fcntl
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    handle.close()
                    return False
        except OSError:
            try:
                handle.close()
            except OSError:
                pass
            return False
        self._handle = handle
        self.acquired = True
        _HELD_LOCKS.add(self._key)
        return True

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        self.acquired = False
        _HELD_LOCKS.discard(self._key)
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            try:
                handle.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def _watch_sources(root: Path) -> list[Path]:
    root = Path(root)
    return [
        root / "private_conversations" / "events",
        root / "live" / "rooms",
        root / "legion" / "challenges",
    ]


def feed_fingerprint(root: Path) -> str:
    """Low-cost fingerprint of the shared-feed sources (dir + file stat)."""
    root = Path(root)
    parts: list[str] = []
    for folder in _watch_sources(root):
        try:
            if not folder.is_dir():
                parts.append(f"{folder.name}:absent")
                continue
            folder_stat = folder.stat()
            parts.append(f"{folder.name}:{folder_stat.st_mtime_ns}:{folder_stat.st_size}")
            for path in sorted(folder.iterdir()):
                if not path.is_file():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                parts.append(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}")
        except OSError:
            continue
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _watchdog_available() -> bool:
    """Optional accelerator; the stdlib polling path is always the fallback."""
    try:
        import watchdog.events  # noqa: F401
        import watchdog.observers  # noqa: F401
        return True
    except Exception:  # noqa: BLE001 - absence is the normal case
        return False


class _FeedObserver:
    """Thin optional wrapper around watchdog; falls back when unavailable."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self._observer = None
        self._event = threading.Event()

    def __enter__(self):
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        event = self._event

        class _Handler(FileSystemEventHandler):
            def on_any_event(self, _event):  # noqa: D401 - watchdog hook
                event.set()

        observer = Observer()
        scheduled = False
        for folder in _watch_sources(self.root):
            if folder.is_dir():
                observer.schedule(_Handler(), str(folder), recursive=False)
                scheduled = True
        if scheduled:
            observer.daemon = True
            observer.start()
            self._observer = observer
        return self

    def wait(self, timeout: float, stop_event: threading.Event) -> None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while not stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._event.wait(min(remaining, 0.2)):
                self._event.clear()
                return

    def __exit__(self, exc_type, exc, tb):
        observer = self._observer
        self._observer = None
        if observer is not None:
            try:
                observer.stop()
                observer.join(timeout=2.0)
            except Exception:  # noqa: BLE001 - shutdown must not raise
                pass
        return False


def _wait_for_change(root: Path, previous: str, *, timeout: float,
                     stop_event: threading.Event, poll_interval: float = 0.25,
                     fingerprint_fn=feed_fingerprint) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout))
    while not stop_event.is_set():
        if fingerprint_fn(root) != previous:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        stop_event.wait(min(poll_interval, remaining))
    return False


def state_path(root: Path) -> Path:
    return Path(root) / STATE_NAME


def _empty_state() -> dict:
    return {"schema": WATCH_SCHEMA, "agents": {}}


def load_state(root: Path) -> dict:
    path = state_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_state()
    if not isinstance(data, dict) or not isinstance(data.get("agents"), dict):
        return _empty_state()
    data.setdefault("schema", WATCH_SCHEMA)
    return data


def save_state(root: Path, state: dict) -> None:
    try:
        from . import state_store
    except ImportError:  # direct source-file loader used by legacy tests
        from agent_evolution_protocol.coordination import state_store
    state_store.write_json_state(state_path(root), state, root=root, domain="state")


def high_priority_events(root: Path, agent: str, *, state_row: dict | None = None) -> list[dict]:
    """Unread high-priority feed events and targeted catfish challenges for *agent*."""
    from . import shared_feed

    root = Path(root)
    handled = set((state_row or {}).get("handled") or [])
    try:
        feed = shared_feed.read_feed(root, viewer=agent, limit=200,
                                     categories=list(HIGH_PRIORITY_CATEGORIES),
                                     include_rooms=False)
    except (OSError, ValueError):
        feed = {"events": []}
    events: list[dict] = []
    for item in feed.get("events") or []:
        if not item.get("unread"):
            continue
        if item.get("category") not in HIGH_PRIORITY_CATEGORIES:
            continue
        event_id = str(item.get("id") or "")
        if not event_id or event_id in handled:
            continue
        hint = item.get("resume_hint")
        events.append({
            "kind": "feed",
            "id": event_id,
            "category": item.get("category"),
            "text": str(item.get("text") or ""),
            "at": str(item.get("at") or ""),
            "actor": str(item.get("actor") or ""),
            **({"resume_hint": hint} if isinstance(hint, dict) else {}),
        })
    folder = root / "legion" / "challenges"
    if folder.is_dir():
        for path in sorted(folder.glob("*.json")):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(item, dict) or item.get("kind") != CATFISH_KIND:
                continue
            if str(item.get("target") or "").strip().lower() != agent:
                continue
            challenge_id = str(item.get("id") or path.stem)
            if challenge_id in handled:
                continue
            events.append({
                "kind": "challenge",
                "id": challenge_id,
                "category": CATFISH_KIND,
                "text": str(item.get("reason") or ""),
                "at": str(item.get("at") or ""),
                "actor": str(item.get("actor") or "legion"),
            })
    events.sort(key=lambda row: (str(row.get("at") or ""), str(row.get("id") or "")))
    return events


def wake_text(agent: str, event: dict, *, resume: dict | None = None) -> str:
    text = " ".join(str(event.get("text") or "").split())
    if len(text) > 300:
        text = text[:300] + "..."
    line = f"[coord-watch] {event.get('category')} {event.get('id')} for {agent}: {text}"
    hint = resume if isinstance(resume, dict) else event.get("resume_hint")
    if isinstance(hint, dict) and hint.get("approval_id"):
        line += (f" [resume approval_id={hint['approval_id']}"
                 f" task={hint.get('task_id') or ''}]")
    return line


def resume_hint_for(root: Path, agent: str, event: dict) -> dict | None:
    """Validate an approval resume hint carried by a feed event for *agent*.

    Returns the hint only when the approval exists, is ``APPROVED`` and not yet
    consumed, and targets this agent (or has no target).  A spent token is
    never injected into a brief.
    """
    from . import approvals

    hint = event.get("resume_hint")
    if not isinstance(hint, dict):
        return None
    ident = str(hint.get("approval_id") or "").strip()
    if not ident:
        return None
    target = str(hint.get("target_agent") or "").strip().lower()
    if target and target != agent:
        return None
    try:
        row = approvals.status(root, ident)
    except approvals.ApprovalError:
        return None
    if row.get("status") != approvals.APPROVED:
        return None
    task = str(hint.get("task_id") or row.get("task_id") or "").strip().upper()
    return {"approval_id": ident, "task_id": task, "target_agent": target or agent}


def handoff_for_resume(agent: str, resume: dict, *, event: dict | None = None) -> dict:
    """Build a handoff brief carrying the approved one-time token."""
    from . import liveness_sentinel, role_contract

    actor = str((event or {}).get("actor") or "system")
    brief = role_contract.handoff_brief(
        liveness_sentinel.SUCCESSOR_ROLE,
        from_agent=actor if actor and actor != "system" else "commander",
        to_agent=agent,
        reason="approval approved resume",
        approval_id=resume["approval_id"],
    )
    brief["task_id"] = str(resume.get("task_id") or "")
    return brief


def _adapter_transport(root: Path, agent: str):
    """Transport that runs the agent's wake adapter once for one wake event."""
    from .wake_router import Transport

    def send(payload: dict) -> dict:
        event_id = str(payload.get("event_id") or "")
        text = str(payload.get("text") or "")
        adapter = adapter_for(agent)
        if not adapter.exists():
            return {"status": "PROVEN_NOT_SENT", "input_attempted": False,
                    "not_sent_evidence": f"adapter not found for {agent}"}
        try:
            pwsh = powershell7.resolve_pwsh7()
        except powershell7.PowerShell7Missing as exc:
            return {"status": "PROVEN_NOT_SENT", "input_attempted": False,
                    "not_sent_evidence": str(exc),
                    "diagnostic_code": powershell7.DIAGNOSTIC_CODE}
        outbox = Path(root) / "wake_watch_outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", event_id)[:100] or "wake"
        wake_file = outbox / f"{safe}.json"
        wake_file.write_text(json.dumps({
            "id": event_id, "type": "wake_request", "to": agent,
            "sender": "coord-watch", "task": "WATCH", "reason": text,
            "deliver_text": text, "at": stamp(),
        }, ensure_ascii=False), encoding="utf-8")
        try:
            completed = subprocess.run(
                [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(adapter),
                 "-WakeFile", str(wake_file)],
                cwd=str(Path(root).parent), text=True, encoding="utf-8", errors="replace",
                capture_output=True, timeout=60, check=False)
        except subprocess.TimeoutExpired:
            # TASK-004: the adapter request timed out (DELIVERY_TIMEOUT).  This
            # only proves the delivery call ended; the subtask may still be
            # running and the adapter may already have submitted input, so the
            # router must treat the attempt as UNCERTAIN and never replay it.
            classified = _load_timeout_recovery().classify_timeout("adapter")
            return {
                "status": "FAILED",
                "event_id": event_id,
                "timeout_kind": classified["timeout_kind"],
                "timeout_seconds": classified["limit_seconds"],
                "delivery_call_ended": True,
                "subtask_ended": False,
                "input_attempted": True,
                "error": "TimeoutExpired",
            }
        report = adapter_report(completed.stdout)
        report["returncode"] = completed.returncode
        evidence = structured_wake_evidence(completed.stdout)
        if evidence is not None:
            from . import physical_delivery

            receipt = physical_delivery.build_receipt(
                action=str(evidence.get("action") or "type"),
                dispatched=bool(evidence.get("dispatched", True)),
                error=str(evidence.get("error") or ""),
                before=evidence.get("before_probe"),
                after=evidence.get("after_probe"),
                marker=str(evidence.get("marker") or ""),
                expected_hwnd=evidence.get("expected_hwnd"),
            )
            report["delivery"] = receipt
            report["wake_evidence"] = {"schema": receipt["schema"],
                                       "state": receipt["state"],
                                       "reason": receipt["reason"]}
            if receipt["state"] == physical_delivery.DELIVERY_VERIFIED:
                session = payload.get("session") if isinstance(payload.get("session"), dict) else {}
                session_id = str(session.get("session_id") or "")
                report.update({
                    "status": "DELIVERED",
                    "event_id_visible": True,
                    "visible_event_id": event_id,
                    "visible_session_id": session_id,
                    "input_attempted": True,
                })
            elif receipt["state"] == physical_delivery.DISPATCHED:
                report.update({"status": "INPUT_SUBMITTED", "input_submitted": True})
            elif receipt["state"] == physical_delivery.FAILED:
                report["status"] = "FAILED"
        return report

    return Transport(name=f"adapter:{agent}", send=send, priority=10)


def route_wake(root: Path, *, agent: str, text: str, event_id: str,
               transports=None, workspace: str | None = None) -> dict:
    """Trigger one physical wake through the calibrated router.

    Never promotes a transport's generic ok into delivery: only the router's
    own ``DELIVERED``/``ACKNOWLEDGED`` evidence counts as a successful wake.
    """
    from . import wake_router

    if transports is None:
        transports = [_adapter_transport(root, agent)]
    try:
        return wake_router.route(
            Path(root), agent=agent, text=text, event_id=event_id,
            transports=list(transports),
            workspace=str(workspace or Path(root).parent), execute=True)
    except Exception as exc:  # noqa: BLE001 - a routing failure is a wake failure
        return {"status": "FAILED", "event_id": event_id, "error": type(exc).__name__}


def _iso_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def watch_pass(root: Path, *, workspace: str | None = None, now: float | None = None,
               dry_run: bool = False, cooldown: float = COOLDOWN_SECONDS,
               max_failures: int = MAX_WAKE_FAILURES, probe=None, route_fn=None,
               state: dict | None = None, process_alive=None,
               window_title=None) -> dict:
    """Run one event-driven watch pass over the shared feed.

    For every ``ONLINE_IDLE`` agent with an unhandled high-priority unread event
    or a targeted catfish challenge: honour cooldown/backoff/blocked state, then
    route one wake.  Success records the event as handled and starts the
    cooldown; failure increments the counter and sets exponential backoff; the
    third consecutive failure marks the agent blocked and triggers failover.
    """
    from . import liveness_sentinel

    root = Path(root)
    epoch = time.time() if now is None else float(now)
    state = load_state(root) if state is None else state
    agents_state = state.setdefault("agents", {})
    if probe is None:
        liveness = liveness_sentinel.probe(root, workspace=workspace, now=epoch,
                                          process_alive=process_alive,
                                          window_title=window_title)
    elif callable(probe):
        liveness = probe(root, workspace=workspace, now=epoch)
    else:
        liveness = probe
    route = route_wake if route_fn is None else route_fn

    results: list[dict] = []
    woken = blocked_count = skipped = 0
    from . import cockpit_server

    if cockpit_server.is_held(root):
        for row in liveness.get("agents", []):
            agent = row.get("agent")
            if not agent:
                continue
            if row.get("state") == liveness_sentinel.ONLINE_IDLE:
                skipped += 1
                results.append({"agent": agent, "action": "skipped", "reason": "global-hold"})
        return {
            "schema": WATCH_SCHEMA,
            "at": _iso_epoch(epoch),
            "coord_root": str(root),
            "dry_run": bool(dry_run),
            "held": True,
            "checked": len(liveness.get("agents", [])),
            "woken": 0,
            "blocked": 0,
            "skipped": skipped,
            "results": results,
            "state_path": str(state_path(root)),
        }

    for row in liveness.get("agents", []):
        agent = row.get("agent")
        if not agent:
            continue
        if row.get("state") != liveness_sentinel.ONLINE_IDLE:
            continue
        agent_state = agents_state.setdefault(agent, {})
        if agent_state.get("blocked") or row.get("blocked"):
            skipped += 1
            results.append({"agent": agent, "action": "skipped", "reason": "blocked"})
            continue
        if epoch < float(agent_state.get("cooldown_until") or 0):
            skipped += 1
            results.append({"agent": agent, "action": "skipped", "reason": "cooldown",
                            "retry_at": _iso_epoch(float(agent_state["cooldown_until"]))})
            continue
        if epoch < float(agent_state.get("next_attempt_at") or 0):
            skipped += 1
            results.append({"agent": agent, "action": "skipped", "reason": "backoff",
                            "retry_at": _iso_epoch(float(agent_state["next_attempt_at"]))})
            continue
        events = high_priority_events(root, agent, state_row=agent_state)
        if not events:
            continue
        event = events[0]
        wake_event_id = f"watch-{agent}-{event['id']}"
        resume = resume_hint_for(root, agent, event)
        text = wake_text(agent, event, resume=resume)
        if dry_run:
            results.append({"agent": agent, "action": "dry-run", "event": event["id"],
                            "event_id": wake_event_id, "category": event["category"],
                            **({"resume_hint": resume} if resume else {})})
            continue
        try:
            outcome = route(root, agent=agent, text=text, event_id=wake_event_id,
                            workspace=workspace)
        except Exception as exc:  # noqa: BLE001 - a router crash is a wake failure
            outcome = {"status": "FAILED", "error": type(exc).__name__}
        status = str((outcome or {}).get("status") or "FAILED")
        if status in SUCCESS_STATUSES:
            handled = list(agent_state.get("handled") or [])
            if event["id"] not in handled:
                handled.append(event["id"])
            agent_state["handled"] = handled[-MAX_HANDLED_PER_AGENT:]
            agent_state["failures"] = 0
            agent_state["last_success_at"] = epoch
            agent_state["cooldown_until"] = epoch + float(cooldown)
            agent_state["next_attempt_at"] = 0.0
            agent_state["last_error"] = ""
            woken += 1
            entry = {
                "agent": agent, "action": "woken", "event": event["id"],
                "event_id": wake_event_id, "status": status,
                "cooldown_until": _iso_epoch(epoch + float(cooldown)),
            }
            if resume:
                entry["resume_hint"] = resume
                entry["handoff"] = handoff_for_resume(agent, resume, event=event)
            results.append(entry)
            continue

        failures = int(agent_state.get("failures") or 0) + 1
        agent_state["failures"] = failures
        agent_state["last_error"] = status
        if failures >= int(max_failures):
            agent_state["blocked"] = True
            agent_state["blocked_at"] = epoch
            blocked_count += 1
            failover_result = None
            try:
                failover_result = liveness_sentinel.failover(
                    root, agent=agent, reason="wake_failed_3x", workspace=workspace,
                    now=epoch, process_alive=process_alive, window_title=window_title)
                liveness_sentinel.mark_blocked(
                    root, agent, reason="wake_failed_3x",
                    failover_id=str(failover_result.get("failover_id") or ""), now=epoch)
            except Exception as exc:  # noqa: BLE001 - record, never crash the loop
                failover_result = {"status": "FAILOVER_ERROR", "error": type(exc).__name__}
            agent_state["failover_id"] = str((failover_result or {}).get("failover_id") or "")
            append_log({"at": stamp(), "status": "agent-blocked", "agent": agent,
                        "failures": failures, "last_status": status,
                        "failover_status": (failover_result or {}).get("status"),
                        "failover_id": agent_state["failover_id"], "monotonic": time.monotonic()})
            results.append({"agent": agent, "action": "blocked", "event": event["id"],
                            "failures": failures, "failover": failover_result})
        else:
            backoff = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** (failures - 1)))
            agent_state["next_attempt_at"] = epoch + backoff
            results.append({"agent": agent, "action": "wake-failed", "event": event["id"],
                            "status": status, "failures": failures,
                            "next_attempt_at": _iso_epoch(epoch + backoff)})

    if not dry_run:
        save_state(root, state)
    return {
        "schema": WATCH_SCHEMA,
        "at": _iso_epoch(epoch),
        "coord_root": str(root),
        "dry_run": bool(dry_run),
        "checked": len(liveness.get("agents", [])),
        "woken": woken,
        "blocked": blocked_count,
        "skipped": skipped,
        "results": results,
        "state_path": str(state_path(root)),
    }


def configure_root(root: Path) -> None:
    global ROOT, QUEUE, DONE, FAILED, PENDING, LOG, ADAPTERS
    ROOT = Path(root).resolve()
    QUEUE = ROOT / "wake_queue"
    DONE = ROOT / "wake_done"
    FAILED = ROOT / "wake_failed"
    PENDING = ROOT / "wake_pending"
    LOG = ROOT / "wake_log.jsonl"
    ADAPTERS = ROOT / "wake_adapters"


def run_watch(root: Path, *, once: bool = False, interval: float = 2.0,
              dry_run: bool = False, workspace: str | None = None,
              cooldown: float = COOLDOWN_SECONDS,
              max_failures: int = MAX_WAKE_FAILURES,
              stop_event: threading.Event | None = None,
              stream=None, consume_queue: bool = False,
              poll_interval: float = 0.25, route_fn=None) -> int:
    """Run the watch loop under a single-instance lock; returns an exit code."""
    root = Path(root)
    stream = stream or sys.stdout
    lock = SingleInstanceLock(root / DAEMON_LOCK_NAME)
    if not lock.acquire():
        print(json.dumps({"schema": WATCH_SCHEMA, "status": "ALREADY_RUNNING",
                          "lock": str(root / DAEMON_LOCK_NAME)}, ensure_ascii=False),
              file=stream, flush=True)
        return EXIT_ALREADY_RUNNING
    stop = stop_event or threading.Event()
    previous_handlers: dict = {}

    def _handle(_signum, _frame):
        stop.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass
    try:
        rc = 0
        while not stop.is_set():
            if consume_queue and not dry_run:
                for item in queue_items():
                    rc = max(rc, consume(item, dry_run=dry_run))
            summary = watch_pass(root, workspace=workspace, dry_run=dry_run,
                                 cooldown=cooldown, max_failures=max_failures,
                                 route_fn=route_fn)
            summary["status"] = "WATCHED"
            print(json.dumps(summary, ensure_ascii=False), file=stream, flush=True)
            if once:
                break
            if _watchdog_available():
                with _FeedObserver(root) as observer:
                    observer.wait(interval, stop)
            else:
                fingerprint = feed_fingerprint(root)
                _wait_for_change(root, fingerprint, timeout=interval, stop_event=stop,
                                 poll_interval=poll_interval)
        return rc
    finally:
        lock.release()
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="consume current queue once and exit")
    mode.add_argument("--watch", action="store_true", help="watch queue until interrupted")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--dry-run", action="store_true", help="audit without executing adapters")
    parser.add_argument("--coord-root", type=Path, help="explicit coordination root (required for unattended use)")
    parser.add_argument("--workspace", default=None, help="workspace holding runtime/events.jsonl for liveness")
    parser.add_argument("--cooldown", type=float, default=float(COOLDOWN_SECONDS))
    parser.add_argument("--max-failures", type=int, default=MAX_WAKE_FAILURES)
    args = parser.parse_args()

    if args.interval <= 0:
        parser.error("--interval must be positive")

    if args.coord_root:
        configure_root(Path(args.coord_root))
    else:
        parser.error("--coord-root is required; refusing to consume the source checkout queue")

    stop = threading.Event()
    lock = None
    if args.watch:
        lock = SingleInstanceLock(ROOT / DAEMON_LOCK_NAME)
        if not lock.acquire():
            print(json.dumps({"schema": WATCH_SCHEMA, "status": "ALREADY_RUNNING",
                              "lock": str(ROOT / DAEMON_LOCK_NAME)}, ensure_ascii=False))
            return EXIT_ALREADY_RUNNING
    try:
        while True:
            rc = 0
            for item in queue_items():
                rc = max(rc, consume(item, dry_run=args.dry_run))
            summary = watch_pass(ROOT, workspace=args.workspace, dry_run=args.dry_run,
                                 cooldown=args.cooldown, max_failures=args.max_failures)
            summary["status"] = "WATCHED"
            print(json.dumps(summary, ensure_ascii=False), flush=True)
            if args.once:
                return rc
            if _watchdog_available():
                with _FeedObserver(ROOT) as observer:
                    observer.wait(args.interval, stop)
            else:
                fingerprint = feed_fingerprint(ROOT)
                _wait_for_change(ROOT, fingerprint, timeout=args.interval, stop_event=stop)
    except KeyboardInterrupt:
        return 0
    finally:
        if lock is not None:
            lock.release()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
