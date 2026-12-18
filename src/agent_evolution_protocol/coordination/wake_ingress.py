"""Scoped wake queue -> commander handoff, with durable identity and no replay.

Both the legacy daemon and the CLI use this entrypoint. A queue entry means
pending work, never delivery or acceptance. Desktop actions remain in commander.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re

from . import commander
from . import inbox_gate
from .battle_orders import _task_writer_lock

EVENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
FOLDERS = ("wake_queue", "wake_processing", "wake_pending", "wake_done", "wake_failed")
DEFAULT_WAKE_TTL_HOURS = 24.0


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def expiry_info(event: dict, *, ttl_hours: float = DEFAULT_WAKE_TTL_HOURS) -> dict:
    """Report the effective deadline of a wake request and who declared it.

    An explicit ``expires_at`` is honoured as written.  A legacy request with
    only ``at`` inherits ``at + ttl_hours`` and is flagged ``assumed`` so a
    computed deadline is never presented as a declared one.  A request with
    neither stamp has no deadline; it stays dispatchable but is reported as
    undated instead of pending forever without notice.
    """
    explicit = _moment(event.get("expires_at"))
    if explicit is not None:
        return {"expires_at": explicit, "assumed": False, "undated": False}
    at = _moment(event.get("at"))
    if at is not None:
        return {"expires_at": at + timedelta(hours=ttl_hours), "assumed": True, "undated": False}
    return {"expires_at": None, "assumed": False, "undated": True}


def expired(event: dict, *, now: datetime | None = None,
            ttl_hours: float = DEFAULT_WAKE_TTL_HOURS) -> bool:
    deadline = expiry_info(event, ttl_hours=ttl_hours)["expires_at"]
    return bool(deadline is not None and deadline <= (now or datetime.now(timezone.utc)))


def defer_info(event: dict, *, now: datetime | None = None) -> dict:
    """Report whether a wake asked to wait for a named moment.

    ``defer_until`` holds dispatch until that instant; a value that cannot be
    read is *not* treated as absent, because running early is exactly the
    mistake the field exists to prevent.  An absent field leaves dispatch
    unchanged.
    """
    raw = event.get("defer_until")
    if raw is None or raw == "":
        return {"until": None, "invalid": False, "deferred": False, "raw": None}
    moment = _moment(raw)
    if moment is None:
        return {"until": None, "invalid": True, "deferred": False, "raw": raw}
    at = now or datetime.now(timezone.utc)
    return {"until": moment, "invalid": False, "deferred": moment > at, "raw": raw}


def valid_event_id(value: str) -> str:
    if not isinstance(value, str) or not EVENT_ID.fullmatch(value):
        raise ValueError("invalid wake ID")
    return value


def wake_lock(root: Path, event_id: str):
    return _task_writer_lock(Path(root), "wake-" + valid_event_id(event_id))


def _read(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("wake request must be a JSON object")
    return data


def _source(root: Path, event_id: str) -> tuple[Path, dict]:
    paths = [root / folder / f"{event_id}.json" for folder in FOLDERS]
    found = [path for path in paths if path.is_file()]
    if len(found) != 1:
        raise ValueError("wake request missing or has multiple lifecycle copies; inspect before dispatch")
    event = _read(found[0])
    if event.get("id") != event_id or event.get("type") != "wake_request":
        raise ValueError("wake identity/type mismatch")
    return found[0], event


def _fingerprint(event: dict) -> str:
    return hashlib.sha256(json.dumps(event, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _order(root: Path, event: dict) -> dict | None:
    expected_id = "WAKE-" + event["id"]
    orders = [row for row in commander._orders(root) if row.get("event_id") == expected_id]
    if len(orders) > 1:
        raise ValueError("multiple orders for wake event; inspect before dispatch")
    if orders:
        source = orders[0].get("source_wake", {})
        if source != {"id": event["id"], "sha256": _fingerprint(event), "coord_root": str(root)}:
            raise ValueError("wake source changed or event ID collision; no input attempted")
        return orders[0]
    return None


def _preview(root: Path, event: dict, order: dict | None) -> dict:
    # Reject non-boolean flags instead of treating strings such as 'false' as consent.
    for key in ("dry_run", "requires_user_auth", "allow_new_session"):
        if key in event and type(event[key]) is not bool:
            raise ValueError(f"{key} must be boolean")
    for key in ("sender", "to"):
        if not isinstance(event.get(key), str) or not commander.SAFE_AGENT.fullmatch(event[key]):
            raise ValueError(f"invalid wake {key}")
    if not isinstance(event.get("task"), str) or not event["task"].strip():
        raise ValueError("wake task is required")
    text = event.get("deliver_text") or event.get("reason")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("wake delivery text/reason is required")
    state = (order or {}).get("state", "QUEUED")
    if event.get("cancelled"):
        state = "CANCELLED_BEFORE_CONSUMPTION"
    elif event.get("dry_run"):
        state = "DRY_RUN"
    elif event.get("requires_user_auth"):
        state = "AUTHORIZATION_REQUIRED"
    elif event.get("allow_new_session"):
        state = "NEW_SESSION_UNSUPPORTED"
    deadline = expiry_info(event)
    defer = defer_info(event)
    return {"id": event["id"], "event_id": "WAKE-" + event["id"],
            "coord_root": str(root), "target": event["to"], "task": event["task"],
            "order_id": (order or {}).get("id"), "state": state,
            "expires_at": deadline["expires_at"].isoformat() if deadline["expires_at"] else "",
            "expiry_assumed": deadline["assumed"], "undated_expiry": deadline["undated"],
            "expired": expired(event),
            "defer_until": defer["until"].isoformat() if defer["until"] else "",
            "deferred": defer["deferred"], "defer_until_invalid": defer["invalid"],
            "dispatch_attempted": False,
            "task_delivered": state in {"MESSAGE_VISIBLE", "AGENT_ACK"},
            "agent_accepted": state == "AGENT_ACK"}


def dispatch_wake(root: Path, event_id: str, *, apply: bool = False,
                  retry_deferred: bool = False) -> dict:
    """Preview by default; execute only this event with an explicit apply.

    A crashed consumer can recover the original source and unique order. Unknown
    input outcomes are never replayed; a proven pre-input DEFERRED requires an
    explicit retry. No other orders, clients or reinforcement jobs are ticked.
    """
    root = Path(root).resolve()
    valid_event_id(event_id)
    if not apply:
        _, event = _source(root, event_id)
        return _preview(root, event, _order(root, event))
    with wake_lock(root, event_id):
        path, event = _source(root, event_id)
        order = _order(root, event)
        result = _preview(root, event, order)
        if result["state"] in {"DRY_RUN", "AUTHORIZATION_REQUIRED", "NEW_SESSION_UNSUPPORTED",
                                "CANCELLED_BEFORE_CONSUMPTION"}:
            return result
        if order is None and path.parent.name in {"wake_queue", "wake_processing"} and result["expired"]:
            result.update(state="EXPIRED_BEFORE_CONSUMPTION", dispatch_attempted=False,
                          task_delivered=False, agent_accepted=False)
            return result
        if order is None and path.parent.name in {"wake_queue", "wake_processing"}:
            defer = defer_info(event)
            if defer["invalid"]:
                result.update(state="DEFER_UNTIL_INVALID", dispatch_attempted=False,
                              task_delivered=False, agent_accepted=False)
                return result
            if defer["deferred"]:
                result.update(state="DEFERRED_UNTIL_RESET", dispatch_attempted=False,
                              task_delivered=False, agent_accepted=False)
                return result
        if path.parent.name in {"wake_done", "wake_failed", "wake_pending"} and order is None:
            raise ValueError("legacy wake already consumed; delivery unknown, no automatic replay")
        processing = root / "wake_processing" / path.name
        if path.parent.name == "wake_queue":
            processing.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, processing)
            path = processing
        inbox_injected: list[str] = []
        if order is None:
            text = event.get("deliver_text") or event["reason"]
            # Unread mail rides with the wake: the receiver sees its mailbox in
            # the very message that asks it to work (desktop rendering keeps
            # raw ids out so dispatch_gate still counts one event id).
            text, inbox_items = inbox_gate.inject_into_text(
                text, roots=[root], agent=event["to"], mode="desktop",
                exclude_ids={str(event.get("id") or "")})
            inbox_injected = [item["id"] for item in inbox_items]
            token = f"[{commander.ACK_TOKEN}:{result['event_id']}]"
            if token not in text:
                text = f"{text.rstrip()}\n\n请在本会话回复 {token}，并给出结果与证据。"
            order = commander.submit_order(
                root, target=event["to"], sender=event["sender"], task=event["task"],
                text=text, event_id=result["event_id"], allow_launch=False,
                priority=event.get("priority", "normal"),
                source_wake={"id": event_id, "sha256": _fingerprint(event), "coord_root": str(root)})
        result["inbox_injected"] = inbox_injected
        result["order_id"] = order["id"]
        if order["state"] == "DEPOSITED":
            result["dispatch_attempted"] = True
            order = commander.dispatch(root, order=order)
        elif order["state"] == "DEFERRED" and retry_deferred:
            result["dispatch_attempted"] = True
            order = commander.resume_deferred(root, order_id=order["id"])
        result.update(state=order["state"], task_delivered=order["state"] in {"MESSAGE_VISIBLE", "AGENT_ACK"},
                      agent_accepted=order["state"] == "AGENT_ACK")
        commander._atomic(root / "wake_receipts" / f"{event_id}.json", result)
        destination = root / ("wake_done" if result["task_delivered"] else "wake_pending") / path.name
        if path != destination:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, destination)
        return result


def cancel(root: Path, event_id: str, *, actor: str, reason: str) -> dict:
    """Cancel before handoff, sharing the consumer's lock (not just a rename)."""
    root = Path(root).resolve()
    if not reason.strip() or not commander.SAFE_AGENT.fullmatch(actor):
        raise ValueError("cancel needs a valid actor and reason")
    with wake_lock(root, event_id):
        queued = root / "wake_queue" / f"{event_id}.json"
        if not queued.is_file():
            raise ValueError("wake already consumed or missing; inspect its order before cancelling")
        event = _read(queued)
        if event.get("id") != event_id:
            raise ValueError("wake identity mismatch")
        if _order(root, event):
            raise ValueError("wake already handed to commander; cannot cancel as unconsumed")
        # Persist the cancellation flag before rename: a crash cannot restore a runnable item.
        commander._atomic(queued, {**event, "cancelled": True, "cancelled_by": actor,
                                  "cancel_reason": reason.strip(), "cancelled_at": commander.now()})
        failed = root / "wake_failed" / queued.name
        failed.parent.mkdir(parents=True, exist_ok=True)
        os.replace(queued, failed)
        return {"id": event_id, "state": "CANCELLED_BEFORE_CONSUMPTION",
                "adapter_executed": False, "execution_cancelled": False, "reason": reason.strip()}
