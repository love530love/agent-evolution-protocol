"""TASK-010: bounded proactive dispatch after a confirmed handoff.

The coordinator never blindly wakes every agent.  Dispatch is:
* triggered only from a persisted ``quota_failover`` decision (checkpoint first);
* capped per event (default 1), per candidate list (default 2) and per rolling
  time window (default 5 / 3600s);
* recorded under the existing L3 ``state`` lock, with no second lock or queue;
* inert by default -- the default sink only records the bounded plan.  A real
  wake/notification sink must be injected explicitly by an authorised caller.

Notification (TASK-010B) is optional and decoupled: failures degrade to
``{"ok": False, "degraded": True}`` and never affect core coordination.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import state_store

SCHEMA = "aep-bounded-dispatch-v1"
BASE_DIR = "bounded-dispatch"
DEFAULT_MAX_PER_EVENT = 1
DEFAULT_MAX_CANDIDATES = 2
DEFAULT_MAX_PER_WINDOW = 5
DEFAULT_WINDOW_SECONDS = 3600.0


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _epoch() -> float:
    return datetime.now(timezone.utc).timestamp()


def _base(root: Path) -> Path:
    return root / BASE_DIR


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _read_log(root: Path) -> list[dict]:
    path = _base(root) / "log.jsonl"
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def _append_log(root: Path, row: dict) -> None:
    path = _base(root) / "log.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def record_only_sink(plan: dict) -> dict:
    """Inert default sink: never wakes, types, sends or schedules anything."""
    return {"sink": "record_only", "event_id": plan["event_id"], "executed": False}


class BoundedDispatcher:
    def __init__(self, root: str | os.PathLike, *,
                 max_per_event: int = DEFAULT_MAX_PER_EVENT,
                 max_candidates: int = DEFAULT_MAX_CANDIDATES,
                 max_per_window: int = DEFAULT_MAX_PER_WINDOW,
                 window_seconds: float = DEFAULT_WINDOW_SECONDS,
                 sink: Callable[[dict], Any] | None = None,
                 tray_notify: Callable[[dict], Any] | None = None) -> None:
        for name, value in (("max_per_event", max_per_event), ("max_candidates", max_candidates),
                            ("max_per_window", max_per_window)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if isinstance(window_seconds, bool) or not isinstance(window_seconds, (int, float)) or window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.root = Path(root)
        self.max_per_event = max_per_event
        self.max_candidates = max_candidates
        self.max_per_window = max_per_window
        self.window_seconds = float(window_seconds)
        self.sink = sink or record_only_sink
        self.tray_notify = tray_notify

    def dispatch_from_decision(self, decision: dict, *, now: float | None = None) -> dict[str, Any]:
        """Produce at most one bounded dispatch plan for one checkpointed event."""
        moment = _epoch() if now is None else float(now)
        event_id = str(decision.get("event_id", ""))
        if not event_id:
            raise ValueError("decision requires event_id")
        failover = decision.get("failover") or {}
        if not failover.get("checkpoint_file"):
            raise ValueError("decision has no persisted checkpoint; dispatch refused")

        with state_store.state_lock(self.root, domain="state"):
            rows = _read_log(self.root)
            prior = [r for r in rows if r.get("event_id") == event_id]
            if len(prior) >= self.max_per_event:
                return {"schema": SCHEMA, "status": "EVENT_CAP_REACHED",
                        "event_id": event_id, "event_dispatches": len(prior),
                        "max_per_event": self.max_per_event, "fire_stopped": True}
            recent = [r for r in rows if moment - float(r.get("epoch", 0.0)) <= self.window_seconds]
            if len(recent) >= self.max_per_window:
                return {"schema": SCHEMA, "status": "WINDOW_CAP_REACHED",
                        "event_id": event_id, "window_dispatches": len(recent),
                        "max_per_window": self.max_per_window,
                        "window_seconds": self.window_seconds, "fire_stopped": True}

            # FI-09: capability filtering -- never wake an agent that merely has
            # quota but lacks the required capability tag.
            required = str(decision.get("required_capability") or "")
            capabilities = decision.get("candidate_capabilities") or {}
            skipped: list[str] = []
            eligible: list[str] = []
            for raw in (decision.get("candidates") or []):
                name = str(raw["agent"] if isinstance(raw, dict) else raw)
                if isinstance(raw, dict) and required and required not in (raw.get("capabilities") or []):
                    skipped.append(name)
                    continue
                if required and isinstance(capabilities, dict) and name in capabilities:
                    if required not in (capabilities[name] or []):
                        skipped.append(name)
                        continue
                eligible.append(name)
            candidates = eligible[:self.max_candidates]
            plan = {
                "schema": SCHEMA,
                "at": _utc(),
                "epoch": moment,
                "event_id": event_id,
                "failover_id": failover.get("failover_id", ""),
                "yield_reason": decision.get("yield_reason", ""),
                "classification": decision.get("classification", ""),
                "required_capability": required,
                "skipped_capability": skipped,
                "candidates": candidates,
                "dispatch_count": 1,
            }
            outcome = {"status": "DISPATCHED", **plan}
            record = {**plan, "sink_outcome": None, "tray": None}
            outcome["sink_outcome"] = None
            _append_log(self.root, record)
            _atomic_write(_base(self.root) / f"{event_id}.json", record)

        if candidates:
            try:
                outcome["sink_outcome"] = self.sink(plan)
                sink_failed = isinstance(outcome["sink_outcome"], dict) and (
                    outcome["sink_outcome"].get("ok") is False
                    or outcome["sink_outcome"].get("status") in ("FAILED", "TIMEOUT", "OUTCOME_UNKNOWN"))
            except Exception as exc:  # noqa: BLE001 - no infinite retry on wake failure
                outcome["sink_outcome"] = {"ok": False, "status": "OUTCOME_UNKNOWN",
                                           "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
                sink_failed = True
            if sink_failed:
                outcome["status"] = "NEEDS_HUMAN_ATTENTION"
                outcome["fire_stopped"] = True
        else:
            outcome["status"] = "NEEDS_HUMAN_ATTENTION"
            outcome["fire_stopped"] = True

        if self.tray_notify is not None:
            try:
                outcome["tray"] = self.tray_notify(plan)
            except Exception as exc:  # noqa: BLE001 - notification never blocks core
                outcome["tray"] = {"ok": False, "degraded": True,
                                   "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        with state_store.state_lock(self.root, domain="state"):
            record["sink_outcome"] = outcome["sink_outcome"]
            record["tray"] = outcome.get("tray")
            record["status"] = outcome["status"]
            record["fire_stopped"] = outcome.get("fire_stopped", False)
            _atomic_write(_base(self.root) / f"{event_id}.json", record)
        return outcome


def wake_daemon_sink(root: str | os.PathLike, *, allowed_agents: set[str] | tuple[str, ...] | None = None,
                     workspace: str | os.PathLike | None = None) -> Callable[[dict], dict]:
    """Explicit B-stage real-wake sink for isolated test environments.

    Never installed by default.  An authorised caller must construct it with
    a **non-empty** allowlist (fail-closed); ``BoundedDispatcher`` still enforces
    checkpoint, capability, quota-independent event cap and window cap.
    """
    from . import wake_daemon

    allow = set(allowed_agents or ())
    if not allow:
        raise ValueError("wake_daemon_sink requires a non-empty allowed_agents allowlist")

    def sink(plan: dict) -> dict:
        candidates = plan.get("candidates") or []
        if not candidates:
            return {"ok": False, "status": "FAILED", "reason": "no_candidates"}
        agent = str(candidates[0])
        if agent not in allow:
            return {"ok": False, "status": "DENIED", "agent": agent,
                    "reason": "agent_not_in_allowlist"}
        text = (f"AEP 交接提醒：事件 {plan.get('event_id', '')} "
                f"({plan.get('yield_reason', '')}) 已生成检查点，请复核并认领任务。")
        outcome = wake_daemon.route_wake(
            Path(root), agent=agent, text=text,
            event_id=str(plan.get("event_id", "")), workspace=workspace)
        status = str(outcome.get("status", "FAILED"))
        return {"ok": status in ("DELIVERED", "ACKNOWLEDGED"),
                "status": status, "agent": agent,
                "event_id": plan.get("event_id", "")}

    return sink
