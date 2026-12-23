"""TASK-008B / FI-02..FI-05: quota signal normalisation and idempotent failover.

Reuses existing authoritative machinery -- never introduces a second state
machine or a second lock:

* ``relay/resources.py`` -- quota envelope classification and exhaustion records;
* ``coordination/liveness_sentinel.py`` -- liveness probe, claim release,
  hash-chained audit, checkpoint and successor brief;
* ``federation/command_handoff.py`` -- role handoff contract / neutral reason;
* ``coordination/state_store.py`` -- L3 ``state`` lock, write-once decisions,
  ``ExecutionFenceContext`` and enforced fencing on task-state writes.

Key invariants:
* ``QUOTA_EXHAUSTED`` is a provider capability failure, NOT agent death.
* ``no_heartbeat`` and ``quota_exhausted`` remain distinct yield reasons.
* Low-confidence OCR / UNKNOWN / RATE_LIMITED / AUTH_FAILED / TRANSIENT_ERROR
  are audit-only and never trigger automatic failover.
* One ``event_id`` yields at most one effective failover and at most one
  dispatch, across sequential replays, concurrent replays and crashes.
* Stale fencing tokens are rejected by the authoritative ledger fence check
  and produce an auditable ``STALE_FENCING_TOKEN`` error.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import liveness_sentinel, state_store

SCHEMA = "aep-quota-failover-v1"
DECISION_SCHEMA = "aep-quota-failover-decision-v1"
BASE_DIR = "quota-failover"

QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
RATE_LIMITED = "RATE_LIMITED"
AUTH_FAILED = "AUTH_FAILED"
TRANSIENT_ERROR = "TRANSIENT_ERROR"
NO_HEARTBEAT = "NO_HEARTBEAT"
UNKNOWN = "UNKNOWN"

CLASSIFICATIONS = (
    QUOTA_EXHAUSTED, RATE_LIMITED, AUTH_FAILED,
    TRANSIENT_ERROR, NO_HEARTBEAT, UNKNOWN,
)
AUTO_FAILOVER_CLASSIFICATIONS = frozenset({QUOTA_EXHAUSTED, NO_HEARTBEAT})
OCR_SOURCES = frozenset({"ocr", "screenshot"})
MIN_OCR_CONFIDENCE = 0.75
_AGENT = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

_SIGNAL_MAP = {
    "quota_exhausted": QUOTA_EXHAUSTED,
    "credit_exhausted": QUOTA_EXHAUSTED,
    "usage_limit": QUOTA_EXHAUSTED,
    "rate_limited": RATE_LIMITED,
    "auth_failed": AUTH_FAILED,
    "transient_error": TRANSIENT_ERROR,
    "no_heartbeat": NO_HEARTBEAT,
    "heartbeat_timeout": NO_HEARTBEAT,
    "unknown": UNKNOWN,
}


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _base(root: str | os.PathLike) -> Path:
    return Path(root) / BASE_DIR


def _key(event_id: str) -> str:
    return hashlib.sha256(event_id.encode("utf-8")).hexdigest()


def decision_path(root: str | os.PathLike, event_id: str) -> Path:
    return _base(root) / "decisions" / f"{_key(event_id)}.json"


def dispatch_path(root: str | os.PathLike, event_id: str) -> Path:
    return _base(root) / "dispatched" / f"{_key(event_id)}.json"


def _atomic_write(path: Path, payload: dict, *, once: bool = False) -> bool:
    """Write under the already-held L3 state lock; ``once`` never overwrites."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if once and path.exists():
        return False
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{hashlib.sha256(os.urandom(8)).hexdigest()[:8]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    if once:
        try:
            os.link(tmp, path)
            tmp.unlink(missing_ok=True)
            return True
        except FileExistsError:
            tmp.unlink(missing_ok=True)
            return False
    os.replace(tmp, path)
    return True


def normalize_signal(signal: str, *, source: str = "provider_api",
                     confidence: float = 1.0, raw_text: str = "") -> dict[str, Any]:
    """Classify a raw signal conservatively; ambiguous inputs never fail over."""
    source = (source or "unknown").strip().lower()
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        confidence = 0.0
    confidence = max(0.0, min(1.0, float(confidence)))
    raw = (signal or "").strip().lower()
    classification = _SIGNAL_MAP.get(raw, UNKNOWN)

    # Low-confidence OCR or screenshot text is never promoted to a confirmed
    # quota exhaustion; it is recorded for audit only.
    if source in OCR_SOURCES and confidence < MIN_OCR_CONFIDENCE:
        classification = UNKNOWN

    if classification not in CLASSIFICATIONS:
        classification = UNKNOWN
    yield_reason = (
        "no_heartbeat" if classification == NO_HEARTBEAT
        else "quota_exhausted" if classification == QUOTA_EXHAUSTED
        else ""
    )
    auto_failover = classification in AUTO_FAILOVER_CLASSIFICATIONS
    return {
        "schema": SCHEMA,
        "signal": signal,
        "source": source,
        "confidence": confidence,
        "raw_text": str(raw_text or "")[:500],
        "classification": classification,
        "yield_reason": yield_reason,
        "auto_failover": auto_failover,
        "audit_only": not auto_failover,
        "quota_equals_liveness_failure": False,
    }


def read_decision(root: str | os.PathLike, event_id: str) -> dict | None:
    path = decision_path(root, event_id)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _validated_agent(agent: str) -> str:
    who = (agent or "").strip().lower()
    if not _AGENT.fullmatch(who):
        raise ValueError(f"invalid agent name {agent!r}")
    return who


def handle_event(
    root: str | os.PathLike,
    *,
    event_id: str,
    agent: str,
    signal: str,
    source: str = "provider_api",
    confidence: float = 1.0,
    raw_text: str = "",
    workspace: str | os.PathLike | None = None,
    now: object = None,
    dispatch: Callable[[dict], Any] | None = None,
) -> dict[str, Any]:
    """Normalise, deduplicate and (only when confirmed) execute one failover."""
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("event_id must be a non-empty string")
    who = _validated_agent(agent)
    norm = normalize_signal(signal, source=source, confidence=confidence, raw_text=raw_text)
    base = Path(root)

    with state_store.state_lock(base, domain="state"):
        existing = read_decision(base, event_id)
        if existing is not None:
            return {
                "schema": SCHEMA,
                "status": "DUPLICATE_EVENT",
                "event_id": event_id,
                "agent": who,
                "classification": existing["classification"],
                "yield_reason": existing["yield_reason"],
                "failover_id": (existing.get("failover") or {}).get("failover_id", ""),
                "dispatch_count": existing.get("dispatch_count", 0),
                "decision_file": str(decision_path(base, event_id)),
            }
        decision = {
            "schema": DECISION_SCHEMA,
            "event_id": event_id,
            "agent": who,
            "at": _utc(),
            "normalization": norm,
            "classification": norm["classification"],
            "yield_reason": norm["yield_reason"],
            "auto_failover": norm["auto_failover"],
            "failover": {},
            "dispatch_state": "NOT_REQUIRED" if not norm["auto_failover"] else "PENDING",
            "dispatch_count": 0,
        }
        _atomic_write(decision_path(base, event_id), decision, once=True)

    if not norm["auto_failover"]:
        return {
            "schema": SCHEMA,
            "status": "AUDIT_ONLY",
            "event_id": event_id,
            "agent": who,
            "classification": norm["classification"],
            "yield_reason": "",
            "failover_id": "",
            "dispatch_count": 0,
            "decision_file": str(decision_path(base, event_id)),
        }

    # Preserve the distinct yield reason while calling the authoritative
    # failover with its own accepted reason vocabulary.
    liveness_reason = (
        "heartbeat_timeout" if norm["classification"] == NO_HEARTBEAT
        else "quota_exhausted"
    )
    outcome = liveness_sentinel.failover(
        base, agent=who, reason=liveness_reason, workspace=workspace, now=now,
        note=f"event_id={event_id}; yield_reason={norm['yield_reason']}")

    with state_store.state_lock(base, domain="state"):
        decision = read_decision(base, event_id) or decision
        decision["failover"] = {
            "failover_id": outcome.get("failover_id", ""),
            "checkpoint_file": outcome.get("checkpoint_file", ""),
            "brief_file": outcome.get("brief_file", ""),
            "status": outcome.get("status", ""),
            "liveness_reason": liveness_reason,
            "yield_reason": norm["yield_reason"],
        }
        decision["dispatch_state"] = "PENDING"
        _atomic_write(decision_path(base, event_id), decision)

    if dispatch is not None:
        return dispatch_once(base, event_id, dispatch=dispatch)
    return {
        "schema": SCHEMA,
        "status": "FAILOVER_CHECKPOINTED",
        "event_id": event_id,
        "agent": who,
        "classification": norm["classification"],
        "yield_reason": norm["yield_reason"],
        "failover_id": outcome.get("failover_id", ""),
        "checkpoint_file": outcome.get("checkpoint_file", ""),
        "dispatch_count": 0,
        "decision_file": str(decision_path(base, event_id)),
    }


def dispatch_once(root: str | os.PathLike, event_id: str,
                  *, dispatch: Callable[[dict], Any]) -> dict[str, Any]:
    """At-most-once dispatch after checkpoint persistence (FI-02 / FI-04)."""
    base = Path(root)
    with state_store.state_lock(base, domain="state"):
        decision = read_decision(base, event_id)
        if decision is None:
            raise ValueError(f"unknown event_id {event_id!r}")
        if decision.get("dispatch_state") == "NOT_REQUIRED":
            return {"status": "NOT_REQUIRED", "event_id": event_id, "dispatch_count": 0}
        marker = dispatch_path(base, event_id)
        if marker.exists():
            record = json.loads(marker.read_text(encoding="utf-8"))
            return {"status": "ALREADY_DISPATCHED", "event_id": event_id,
                    "dispatch_count": 1,
                    "dispatch_state": record.get("dispatch_state", "DISPATCH_RESERVED"),
                    "failover_id": (decision.get("failover") or {}).get("failover_id", "")}
        # Claim the single dispatch right *before* invoking the callback, so a
        # crash either before or after the call can never produce a second one.
        _atomic_write(marker, {"event_id": event_id, "claimed_at": _utc(),
                               "dispatch_count": 1, "dispatch_state": "DISPATCH_RESERVED",
                               "outcome": None, "outcome_state": "UNKNOWN"}, once=True)
        decision["dispatch_state"] = "DISPATCH_RESERVED"
        _atomic_write(decision_path(base, event_id), decision)

    callback_ok = False
    outcome: Any = None
    try:
        outcome = dispatch(decision)
        callback_ok = True
    except Exception as exc:  # noqa: BLE001 - ACK loss / crash must never replay
        outcome = f"{type(exc).__name__}: {str(exc)[:200]}"
        outcome_state = "OUTCOME_UNKNOWN"
    else:
        outcome_state = "ACKNOWLEDGED"
    if outcome is not None and not isinstance(outcome, (dict, list, str, int, float, bool)):
        outcome = str(outcome)

    with state_store.state_lock(base, domain="state"):
        marker = dispatch_path(base, event_id)
        record = json.loads(marker.read_text(encoding="utf-8"))
        record["outcome"] = outcome
        record["outcome_state"] = outcome_state if callback_ok else "OUTCOME_UNKNOWN"
        record["dispatch_state"] = ("CALLBACK_ATTEMPTED" if callback_ok else "OUTCOME_UNKNOWN")
        _atomic_write(marker, record)
        decision = read_decision(base, event_id) or decision
        decision["dispatch_state"] = record["dispatch_state"]
        decision["outcome_state"] = record["outcome_state"]
        decision["dispatch_count"] = 1
        _atomic_write(decision_path(base, event_id), decision)
    return {
        "schema": SCHEMA,
        "status": "DISPATCHED" if callback_ok else "OUTCOME_UNKNOWN",
        "event_id": event_id,
        "agent": decision["agent"],
        "classification": decision["classification"],
        "yield_reason": decision["yield_reason"],
        "failover_id": (decision.get("failover") or {}).get("failover_id", ""),
        "dispatch_count": 1,
        "dispatch_state": record["dispatch_state"],
        "outcome_state": record["outcome_state"],
        "dispatch_outcome": outcome,
    }


def current_fence(root: str | os.PathLike, *, task_id: str, attempt_id: str,
                  run_id: str, snapshot_provider: Callable[[Path], dict]) -> state_store.ExecutionFenceContext:
    """Build an ExecutionFenceContext from the authoritative ledger snapshot."""
    snapshot = snapshot_provider(Path(root))
    max_token = state_store._task_max_token(snapshot, snapshot.get("attempts", {}), task_id) or 0
    return state_store.ExecutionFenceContext(
        task_id=task_id, attempt_id=attempt_id,
        fencing_token=max(1, int(max_token)), run_id=run_id)


def update_task_state_fenced(root: str | os.PathLike, task: str,
                             mutator: Callable[[Any], Any], *,
                             fence: state_store.ExecutionFenceContext,
                             snapshot_provider: Callable[[Path], dict] | None = None,
                             audit_sink: Callable[[dict], Any] | None = None) -> Any:
    """Authoritative fenced task-state write; stale tokens raise StaleFencingToken."""
    return state_store.update_task_state(
        root, task, mutator, fence=fence, mode="enforced",
        snapshot_provider=snapshot_provider, audit_sink=audit_sink)


def build_parser() -> "argparse.ArgumentParser":
    import argparse

    parser = argparse.ArgumentParser(
        prog="coord-quota-failover",
        description="quota signal normalisation and idempotent failover (008B)")
    sub = parser.add_subparsers(dest="action", required=True)
    ev = sub.add_parser("event", help="normalise one quota/heartbeat signal")
    ev.add_argument("--event-id", required=True)
    ev.add_argument("--agent", required=True)
    ev.add_argument("--signal", required=True)
    ev.add_argument("--source", default="provider_api")
    ev.add_argument("--confidence", type=float, default=1.0)
    ev.add_argument("--raw-text", default="")
    show = sub.add_parser("decision", help="read a recorded decision")
    show.add_argument("--event-id", required=True)
    return parser


def handle(args: Any) -> dict[str, Any]:
    if args.action == "event":
        return handle_event(
            getattr(args, "coord_root", None) or Path("."),
            event_id=args.event_id, agent=args.agent, signal=args.signal,
            source=args.source, confidence=args.confidence, raw_text=args.raw_text)
    if args.action == "decision":
        decision = read_decision(getattr(args, "coord_root", None) or Path("."), args.event_id)
        return decision or {"status": "NOT_FOUND", "event_id": args.event_id}
    raise ValueError(f"unknown action {args.action!r}")
