"""Event-driven wake daemon for the local multi-agent coordination bridge.

The daemon does not run a model.  It only consumes explicit wake_request files
created by `bridge.py wake`, calls the target adapter, and writes an audit log.
Use `--once` for tests or supervised runs; use `--watch` for a local background
worker with no model-token polling.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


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


def claim_deadline(event: dict) -> str:
    seconds = event.get("claim_timeout_seconds", 600)
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        seconds = 600
    seconds = max(30, min(seconds, 86400))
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

    pwsh = shutil.which("pwsh.exe")
    if not pwsh:
        append_log(dict(at=stamp(), status="adapter-error", id=aid, to=target,
                        task=event.get("task"), error="PowerShell 7 (pwsh.exe) not found", monotonic=now))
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true", help="consume current queue once and exit")
    mode.add_argument("--watch", action="store_true", help="watch queue until interrupted")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--dry-run", action="store_true", help="audit without executing adapters")
    parser.add_argument("--coord-root", type=Path, help="explicit coordination root (required for unattended use)")
    args = parser.parse_args()

    if args.interval <= 0:
        parser.error("--interval must be positive")

    global ROOT, QUEUE, DONE, FAILED, PENDING, LOG, ADAPTERS
    if args.coord_root:
        ROOT = Path(args.coord_root).resolve()
        QUEUE = ROOT / "wake_queue"
        DONE = ROOT / "wake_done"
        FAILED = ROOT / "wake_failed"
        PENDING = ROOT / "wake_pending"
        LOG = ROOT / "wake_log.jsonl"
        ADAPTERS = ROOT / "wake_adapters"
    else:
        parser.error("--coord-root is required; refusing to consume the source checkout queue")

    while True:
        rc = 0
        for item in queue_items():
            rc = max(rc, consume(item, dry_run=args.dry_run))
        if args.once:
            return rc
        time.sleep(args.interval)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
