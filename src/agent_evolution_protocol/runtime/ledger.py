"""Append-only event ledger and derived sqlite index (runtime slice 0).

Frozen design: ``docs/coordination/RUNTIME_SLICE0_20261218.zh-CN.md``.

The ledger is the only place runtime state is written.  ``events.jsonl`` is the
source of truth; ``index.sqlite`` is a disposable projection that can be deleted
and rebuilt from the log at any time.  Every event is validated against a
closed schema *before* it is appended: unknown fields are rejected rather than
silently ignored, so a typo cannot quietly become a new event type.

The reducer turns events into four entities (Task, Attempt, Evidence, Lease)
plus the small supporting records the slice needs (messages, quota signals,
decisions).  State-machine violations found while replaying a log (for example
a hand-edited line or a stale fencing token) are reported as diagnostics and
the offending event is ignored; the same violations are rejected outright by
``append`` so a live writer never gets a bad event into the log in the first
place.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable

from ..isotime import parse_iso

__all__ = [
    "EVENT_VERSION",
    "EVENT_TYPES",
    "TASK_STATES",
    "RECEIPTS",
    "EVIDENCE_VERDICTS",
    "Ledger",
    "AppendResult",
    "Projection",
    "LedgerError",
    "SchemaError",
    "IdempotencyConflict",
    "InvariantError",
    "TransitionError",
    "FencedError",
    "new_ulid",
    "validate_envelope",
    "auto_retry_allowed",
]

EVENT_VERSION = 1
INDEX_SCHEMA_VERSION = "1"

EVENT_TYPES = (
    "task.created",
    "task.state",
    "attempt.started",
    "attempt.ended",
    "message.queued",
    "message.delivered",
    "message.acked",
    "evidence.recorded",
    "lease.acquired",
    "lease.released",
    "quota.signal",
    "decision.recorded",
)

TASK_STATES = (
    "pending",
    "ready",
    "dispatched",
    "blocked",
    "verified",
    "failed",
    "cancelled",
)

#: ``pending -> ready -> dispatched -> blocked -> verified / failed / cancelled``
#: with the pragmatic back-edges the vertical slice needs (``blocked -> ready``
#: after a human decision, ``dispatched -> ready`` when an attempt is abandoned
#: before any outcome).  Terminal states have no outgoing edges.
_TASK_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "pending": ("ready", "dispatched", "blocked", "failed", "cancelled"),
    "ready": ("dispatched", "blocked", "failed", "cancelled"),
    "dispatched": ("ready", "blocked", "verified", "failed", "cancelled"),
    "blocked": ("ready", "dispatched", "failed", "cancelled"),
    "verified": (),
    "failed": (),
    "cancelled": (),
}

TRANSPORT_KINDS = ("cli", "mcp", "acp", "desktop")
ATTEMPT_OUTCOMES = ("succeeded", "failed", "unknown")

#: Receipt states are values, not booleans.  ``UNKNOWN`` never permits an
#: automatic retry (see :func:`auto_retry_allowed`).
RECEIPTS = ("DELIVERED", "VISIBLE", "ACKED", "VERIFIED", "UNKNOWN", "FAILED")
DELIVERY_RECEIPTS = ("DELIVERED", "VISIBLE", "UNKNOWN", "FAILED")

EVIDENCE_VERDICTS = ("UNVERIFIED", "AGENT_ACK", "VERIFIED", "UNKNOWN")
_VERDICT_RANK = {"UNVERIFIED": 0, "AGENT_ACK": 1, "VERIFIED": 2}

QUOTA_STATES = ("exhausted", "warning", "ok")

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class LedgerError(Exception):
    """Base class for every ledger refusal."""


class SchemaError(LedgerError):
    """The envelope or its ``data`` failed the closed schema."""

    def __init__(self, errors: Iterable[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors) or "schema error")


class IdempotencyConflict(LedgerError):
    """An ``idem_key`` was reused with a different payload."""


class InvariantError(LedgerError):
    """A stateful invariant refused the write (unknown reference, duplicate entity)."""


class TransitionError(InvariantError):
    """A state machine refused the transition."""


class FencedError(InvariantError):
    """A stale fencing token refused the write."""


# ---------------------------------------------------------------------------
# ULID (Crockford base32, 48-bit millisecond time + 80-bit randomness)
# ---------------------------------------------------------------------------

_ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_BODY_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_EVENT_ID_RE = re.compile(r"^evt_[0-9A-HJKMNP-TV-Z]{26}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_ulid_lock = threading.Lock()
_ulid_last = (0, 0)  # (milliseconds, random bits)


def _encode_base32(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        chars.append(_ULID_ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def new_ulid(now_ms: int | None = None) -> str:
    """Return a lexicographically sortable 26-char ULID.

    Monotonic within the process: two calls in the same millisecond increment
    the random component instead of drawing a fresh one, so event ids sort in
    creation order even on a coarse clock.
    """
    global _ulid_last
    with _ulid_lock:
        millis = int(time.time() * 1000) if now_ms is None else int(now_ms)
        last_ms, last_rand = _ulid_last
        if millis <= last_ms:
            millis = last_ms
            rand = last_rand + 1
            if rand >= (1 << 80):
                millis += 1
                rand = secrets.randbits(80)
        else:
            rand = secrets.randbits(80)
        _ulid_last = (millis, rand)
    return _encode_base32(millis, 10) + _encode_base32(rand, 16)


def _new_event_id() -> str:
    return "evt_" + new_ulid()


# ---------------------------------------------------------------------------
# Validation (closed schema, no external dependency)
# ---------------------------------------------------------------------------


def _v_str(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return "must be a non-empty string"
    return None


def _v_text(value) -> str | None:
    if not isinstance(value, str):
        return "must be a string"
    return None


def _v_enum(*choices: str) -> Callable:
    joined = ", ".join(choices)

    def check(value) -> str | None:
        if not isinstance(value, str) or value not in choices:
            return f"must be one of {joined}"
        return None

    return check


def _v_int_min(minimum: int) -> Callable:
    def check(value) -> str | None:
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            return f"must be an integer >= {minimum}"
        return None

    return check


def _v_number_gt_zero(value) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return "must be a number > 0"
    return None


def _v_number_ge_zero(value) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return "must be a number >= 0"
    return None


def _v_sha256(value) -> str | None:
    if not isinstance(value, str) or not _SHA256_RE.match(value):
        return "must be 64 lowercase hex characters"
    return None


def _v_str_or_null(value) -> str | None:
    if value is None:
        return None
    return _v_str(value)


def _v_str_list(value) -> str | None:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        return "must be a list of non-empty strings"
    return None


def _v_iso(value) -> str | None:
    if not isinstance(value, str):
        return "must be an ISO-8601 string with a UTC offset"
    try:
        parsed = parse_iso(value)
    except ValueError:
        return "must be an ISO-8601 string with a UTC offset"
    if parsed.tzinfo is None:
        return "must include a UTC offset"
    return None


def _object_validator(allowed: dict[str, Callable]) -> Callable:
    def check(value) -> str | None:
        if not isinstance(value, dict):
            return "must be a JSON object"
        errors = []
        for key, item in value.items():
            if key not in allowed:
                errors.append(f"unexpected field {key!r}")
                continue
            message = allowed[key](item)
            if message:
                errors.append(f"{key!r} {message}")
        return "; ".join(errors) or None

    return check


_v_budget = _object_validator(
    {
        "wall_clock_s": _v_number_gt_zero,
        "tokens": _v_int_min(0),
        "credits": _v_number_ge_zero,
    }
)
_v_cost = _object_validator(
    {
        "wall_clock_s": _v_number_ge_zero,
        "tokens": _v_int_min(0),
        "credits": _v_number_ge_zero,
    }
)

#: field -> (required, validator)
_SCHEMAS: dict[str, dict[str, tuple[bool, Callable]]] = {
    "task.created": {
        "task_id": (True, _v_str),
        "goal": (True, _v_str),
        "acceptance": (True, _v_str),
        "budget": (True, _v_budget),
        "agents": (False, _v_str_list),
        # optional (v1 stays v1): the machine-checkable acceptance criteria,
        # so a recovering driver can rebuild the policy from the log alone.
        "criteria": (False, _v_str_list),
        # optional (v1 stays v1): the mailbox identity the task was dispatched
        # under, so a takeover driver can resume with the same inbox gate.
        "mailbox_agent": (False, _v_str),
    },
    "task.state": {
        "task_id": (True, _v_str),
        "state": (True, _v_enum(*TASK_STATES)),
        "reason": (False, _v_text),
        "attempt_id": (False, _v_str),
    },
    "attempt.started": {
        "attempt_id": (True, _v_str),
        "task_id": (True, _v_str),
        "agent": (True, _v_str),
        "transport": (True, _v_enum(*TRANSPORT_KINDS)),
        "session_id": (False, _v_str_or_null),
        "fencing_token": (False, _v_int_min(1)),
    },
    "attempt.ended": {
        "attempt_id": (True, _v_str),
        "outcome": (True, _v_enum(*ATTEMPT_OUTCOMES)),
        "cost": (False, _v_cost),
        "detail": (False, _v_text),
        "session_id": (False, _v_str),
        "fencing_token": (False, _v_int_min(1)),
    },
    "message.queued": {
        "message_id": (True, _v_str),
        "task_id": (True, _v_str),
        "attempt_id": (True, _v_str),
        "agent": (True, _v_str),
        "text": (True, _v_text),
    },
    "message.delivered": {
        "message_id": (True, _v_str),
        "receipt": (True, _v_enum(*DELIVERY_RECEIPTS)),
        "detail": (False, _v_text),
    },
    "message.acked": {
        "message_id": (True, _v_str),
        "detail": (False, _v_text),
    },
    "evidence.recorded": {
        "evidence_id": (True, _v_str),
        "attempt_id": (True, _v_str),
        "kind": (True, _v_str),
        "sha256": (True, _v_sha256),
        "producer": (True, _v_str),
        "verdict": (True, _v_enum(*EVIDENCE_VERDICTS)),
        "detail": (False, _v_text),
    },
    "lease.acquired": {
        "resource": (True, _v_str),
        "owner": (True, _v_str),
        "ttl_s": (True, _v_number_gt_zero),
        "fencing_token": (True, _v_int_min(1)),
    },
    "lease.released": {
        "resource": (True, _v_str),
        "owner": (True, _v_str),
        "fencing_token": (True, _v_int_min(1)),
        "reason": (False, _v_text),
    },
    "quota.signal": {
        "agent": (True, _v_str),
        "state": (True, _v_enum(*QUOTA_STATES)),
        "detail": (False, _v_text),
        "reset_at": (False, _v_iso),
        "source": (False, _v_str),
    },
    "decision.recorded": {
        "decision_id": (True, _v_str),
        "kind": (True, _v_str),
        "subject": (True, _v_str),
        "outcome": (True, _v_str),
        "rationale": (False, _v_text),
        "task_id": (False, _v_str),
        "attempt_id": (False, _v_str),
    },
}

_ENVELOPE_FIELDS = ("v", "id", "ts", "type", "actor", "idem_key", "data")


def _validate_data(event_type: str, data: dict) -> list[str]:
    schema = _SCHEMAS[event_type]
    errors = []
    for key in data:
        if key not in schema:
            errors.append(f"data.{key}: unexpected field")
    for key, (required, check) in schema.items():
        if key not in data:
            if required:
                errors.append(f"data.{key}: missing required field")
            continue
        message = check(data[key])
        if message:
            errors.append(f"data.{key}: {message}")
    return errors


def validate_envelope(envelope) -> list[str]:
    """Return every schema violation in *envelope*; empty list means valid."""
    if not isinstance(envelope, dict):
        return ["envelope: must be a JSON object"]
    errors: list[str] = []
    for key in envelope:
        if key not in _ENVELOPE_FIELDS:
            errors.append(f"{key}: unexpected field")
    for key in _ENVELOPE_FIELDS:
        if key not in envelope:
            errors.append(f"{key}: missing required field")

    if "v" in envelope:
        version = envelope["v"]
        if isinstance(version, bool) or not isinstance(version, int):
            errors.append("v: must be the integer 1")
        elif version != EVENT_VERSION:
            errors.append(
                f"v: unsupported event version {version} (this build understands v={EVENT_VERSION} only)"
            )
    if "id" in envelope:
        value = envelope["id"]
        if not isinstance(value, str) or not _EVENT_ID_RE.match(value):
            errors.append("id: must look like evt_<26-char Crockford ULID>")
    if "ts" in envelope:
        message = _v_iso(envelope["ts"])
        if message:
            errors.append(f"ts: {message}")
    if "type" in envelope:
        value = envelope["type"]
        if not isinstance(value, str) or value not in EVENT_TYPES:
            errors.append(f"type: must be one of {', '.join(EVENT_TYPES)}")
    if "actor" in envelope:
        value = envelope["actor"]
        if not isinstance(value, str) or not value.strip():
            errors.append("actor: must be a non-empty string")
    if "idem_key" in envelope:
        value = envelope["idem_key"]
        if not isinstance(value, str) or not value.strip():
            errors.append("idem_key: must be a non-empty string")
    if "data" in envelope:
        data = envelope["data"]
        if not isinstance(data, dict):
            errors.append("data: must be a JSON object")
        elif isinstance(envelope.get("type"), str) and envelope["type"] in EVENT_TYPES:
            errors.extend(_validate_data(envelope["type"], data))
    return [item for item in errors if item]


def _verdict_can_move(old: str, new: str) -> bool:
    """UNVERIFIED < AGENT_ACK < VERIFIED, upgrades only; UNKNOWN is off-ladder."""
    if old == new:
        return True
    if old == "UNKNOWN":
        return new in _VERDICT_RANK
    if new == "UNKNOWN":
        return False
    return _VERDICT_RANK[new] > _VERDICT_RANK[old]


def auto_retry_allowed(receipt: str | None) -> bool:
    """Only a definite ``FAILED`` receipt may be retried automatically.

    ``UNKNOWN`` means the outcome is genuinely unknown; retrying could repeat
    an external action that already happened.  It needs a changed cause or a
    recorded human decision instead.
    """
    return receipt == "FAILED"


# ---------------------------------------------------------------------------
# Projection / reducer
# ---------------------------------------------------------------------------


@dataclass
class Projection:
    """State derived by folding the event log in sequence order."""

    tasks: dict[str, dict] = field(default_factory=dict)
    attempts: dict[str, dict] = field(default_factory=dict)
    evidence: dict[str, dict] = field(default_factory=dict)
    messages: dict[str, dict] = field(default_factory=dict)
    leases: dict[str, dict] = field(default_factory=dict)
    quota: dict[str, dict] = field(default_factory=dict)
    decisions: dict[str, dict] = field(default_factory=dict)
    diagnostics: list[dict] = field(default_factory=list)
    last_seq: int = 0
    last_ts: str | None = None
    task_max_token: dict[str, int] = field(default_factory=dict, repr=False)
    lease_max_token: dict[str, int] = field(default_factory=dict, repr=False)

    def as_dict(self, at: str | datetime | None = None) -> dict:
        at_dt: datetime | None = None
        if at is not None:
            at_dt = parse_iso(at) if isinstance(at, str) else at
            if at_dt.tzinfo is None:
                raise ValueError("at must be timezone-aware")
        leases = {}
        for resource, lease in self.leases.items():
            item = dict(lease)
            if at_dt is not None and item["state"] == "acquired":
                if at_dt >= parse_iso(item["expires_at"]):
                    item["state"] = "expired"
            leases[resource] = item
        return {
            "tasks": {key: dict(value) for key, value in self.tasks.items()},
            "attempts": {key: dict(value) for key, value in self.attempts.items()},
            "evidence": {key: dict(value) for key, value in self.evidence.items()},
            "messages": {key: dict(value) for key, value in self.messages.items()},
            "leases": leases,
            "quota": {key: dict(value) for key, value in self.quota.items()},
            "decisions": {key: dict(value) for key, value in self.decisions.items()},
            "diagnostics": [dict(item) for item in self.diagnostics],
            "last_seq": self.last_seq,
            "last_ts": self.last_ts,
        }


def _expires_at(ts: str, ttl_s) -> str:
    start = parse_iso(ts)
    return (start + timedelta(seconds=float(ttl_s))).isoformat(timespec="milliseconds")


class _Reducer:
    """Folds validated envelopes into a :class:`Projection`.

    Semantic refusals become diagnostics instead of exceptions: replay must be
    able to get through a hand-edited or partially corrupted log and report
    what it could not apply.
    """

    def __init__(self) -> None:
        self.projection = Projection()

    def _diag(self, seq: int, code: str, message: str) -> None:
        self.projection.diagnostics.append({"seq": seq, "code": code, "message": message})

    def apply(self, seq: int, event: dict) -> None:
        proj = self.projection
        proj.last_seq = seq
        proj.last_ts = event["ts"]
        etype = event["type"]
        data = event["data"]
        ts = event["ts"]
        actor = event["actor"]

        if etype == "task.created":
            task_id = data["task_id"]
            if task_id in proj.tasks:
                self._diag(seq, "DUPLICATE_ENTITY", f"task {task_id!r} already exists")
                return
            proj.tasks[task_id] = {
                "id": task_id,
                "goal": data["goal"],
                "acceptance": data["acceptance"],
                "budget": dict(data["budget"]),
                "agents": list(data["agents"]) if "agents" in data else None,
                "criteria": list(data["criteria"]) if "criteria" in data else None,
                "mailbox_agent": data.get("mailbox_agent") or None,
                "state": "pending",
                "reason": None,
                "last_attempt_id": None,
                "created_ts": ts,
                "updated_ts": ts,
                "created_by": actor,
            }

        elif etype == "task.state":
            task_id = data["task_id"]
            new_state = data["state"]
            task = proj.tasks.get(task_id)
            if task is None:
                self._diag(seq, "UNKNOWN_REFERENCE", f"task {task_id!r} not found")
                return
            old_state = task["state"]
            if old_state != new_state and new_state not in _TASK_TRANSITIONS.get(old_state, ()):
                self._diag(
                    seq,
                    "INVALID_TRANSITION",
                    f"task {task_id!r}: {old_state} -> {new_state} is not an allowed transition",
                )
                return
            task["state"] = new_state
            task["updated_ts"] = ts
            if "reason" in data:
                task["reason"] = data["reason"]
            elif old_state != new_state:
                task["reason"] = None
            if "attempt_id" in data:
                task["last_attempt_id"] = data["attempt_id"]

        elif etype == "attempt.started":
            attempt_id = data["attempt_id"]
            task_id = data["task_id"]
            if attempt_id in proj.attempts:
                self._diag(seq, "DUPLICATE_ENTITY", f"attempt {attempt_id!r} already exists")
                return
            if task_id not in proj.tasks:
                self._diag(seq, "UNKNOWN_REFERENCE", f"task {task_id!r} not found")
                return
            token = data.get("fencing_token")
            current = proj.task_max_token.get(task_id, 0)
            if token is None:
                if current > 0:
                    self._diag(
                        seq,
                        "MISSING_FENCING_TOKEN",
                        f"task {task_id!r} is fenced at token {current}; attempt {attempt_id!r} has no fencing_token",
                    )
                    return
            else:
                if token <= current:
                    self._diag(
                        seq,
                        "STALE_FENCING_TOKEN",
                        f"attempt {attempt_id!r} token {token} <= task {task_id!r} token {current}",
                    )
                    return
                proj.task_max_token[task_id] = token
                for other in proj.attempts.values():
                    if other["task_id"] == task_id and (other["fencing_token"] or 0) < token:
                        other["fenced"] = True
            proj.attempts[attempt_id] = {
                "id": attempt_id,
                "task_id": task_id,
                "agent": data["agent"],
                "transport": data["transport"],
                "session_id": data.get("session_id"),
                "fencing_token": token,
                "fenced": False,
                "outcome": None,
                "cost": None,
                "detail": None,
                "started_ts": ts,
                "ended_ts": None,
                "started_by": actor,
            }

        elif etype == "attempt.ended":
            attempt_id = data["attempt_id"]
            attempt = proj.attempts.get(attempt_id)
            if attempt is None:
                self._diag(seq, "UNKNOWN_REFERENCE", f"attempt {attempt_id!r} not found")
                return
            if attempt["fenced"]:
                self._diag(seq, "FENCED_WRITE", f"attempt {attempt_id!r} is fenced by a newer token")
                return
            if "fencing_token" in data and data["fencing_token"] != attempt["fencing_token"]:
                self._diag(
                    seq,
                    "FENCING_TOKEN_MISMATCH",
                    f"attempt {attempt_id!r} token {data['fencing_token']} != {attempt['fencing_token']}",
                )
                return
            if attempt["outcome"] is not None:
                self._diag(
                    seq,
                    "ALREADY_ENDED",
                    f"attempt {attempt_id!r} already ended with {attempt['outcome']}",
                )
                return
            attempt["outcome"] = data["outcome"]
            attempt["ended_ts"] = ts
            if "cost" in data:
                attempt["cost"] = dict(data["cost"])
            if "detail" in data:
                attempt["detail"] = data["detail"]
            if "session_id" in data:
                attempt["session_id"] = data["session_id"]

        elif etype == "message.queued":
            message_id = data["message_id"]
            if message_id in proj.messages:
                self._diag(seq, "DUPLICATE_ENTITY", f"message {message_id!r} already exists")
                return
            if data["task_id"] not in proj.tasks:
                self._diag(seq, "UNKNOWN_REFERENCE", f"task {data['task_id']!r} not found")
                return
            if data["attempt_id"] not in proj.attempts:
                self._diag(seq, "UNKNOWN_REFERENCE", f"attempt {data['attempt_id']!r} not found")
                return
            proj.messages[message_id] = {
                "id": message_id,
                "task_id": data["task_id"],
                "attempt_id": data["attempt_id"],
                "agent": data["agent"],
                "text": data["text"],
                "receipt": None,
                "detail": None,
                "queued_ts": ts,
                "delivered_ts": None,
                "acked_ts": None,
            }

        elif etype == "message.delivered":
            message_id = data["message_id"]
            message = proj.messages.get(message_id)
            if message is None:
                self._diag(seq, "UNKNOWN_REFERENCE", f"message {message_id!r} not found")
                return
            if message["receipt"] in ("ACKED", "VERIFIED"):
                self._diag(
                    seq,
                    "RECEIPT_DOWNGRADE",
                    f"message {message_id!r} is already {message['receipt']}; cannot move to {data['receipt']}",
                )
                return
            message["receipt"] = data["receipt"]
            message["delivered_ts"] = ts
            message["detail"] = data.get("detail")

        elif etype == "message.acked":
            message_id = data["message_id"]
            message = proj.messages.get(message_id)
            if message is None:
                self._diag(seq, "UNKNOWN_REFERENCE", f"message {message_id!r} not found")
                return
            if message["receipt"] == "VERIFIED":
                self._diag(seq, "RECEIPT_DOWNGRADE", f"message {message_id!r} is already VERIFIED")
                return
            message["receipt"] = "ACKED"
            message["acked_ts"] = ts
            if "detail" in data:
                message["detail"] = data["detail"]

        elif etype == "evidence.recorded":
            evidence_id = data["evidence_id"]
            attempt_id = data["attempt_id"]
            attempt = proj.attempts.get(attempt_id)
            if attempt is None:
                self._diag(seq, "UNKNOWN_REFERENCE", f"attempt {attempt_id!r} not found")
                return
            if attempt["fenced"]:
                self._diag(seq, "FENCED_WRITE", f"attempt {attempt_id!r} is fenced by a newer token")
                return
            existing = proj.evidence.get(evidence_id)
            if existing is None:
                proj.evidence[evidence_id] = {
                    "id": evidence_id,
                    "attempt_id": attempt_id,
                    "kind": data["kind"],
                    "sha256": data["sha256"],
                    "producer": data["producer"],
                    "verdict": data["verdict"],
                    "detail": data.get("detail"),
                    "recorded_ts": ts,
                    "updated_ts": ts,
                }
            else:
                if existing["attempt_id"] != attempt_id:
                    self._diag(
                        seq,
                        "EVIDENCE_MISMATCH",
                        f"evidence {evidence_id!r} already belongs to attempt {existing['attempt_id']!r}",
                    )
                    return
                if any(existing[name] != data[name] for name in ("kind", "sha256", "producer")):
                    self._diag(
                        seq,
                        "EVIDENCE_MISMATCH",
                        f"evidence {evidence_id!r} was already recorded with different kind/sha256/producer",
                    )
                    return
                if not _verdict_can_move(existing["verdict"], data["verdict"]):
                    self._diag(
                        seq,
                        "VERDICT_DOWNGRADE",
                        f"evidence {evidence_id!r}: verdict {existing['verdict']} -> {data['verdict']} is not allowed",
                    )
                    return
                existing["verdict"] = data["verdict"]
                existing["updated_ts"] = ts
                if "detail" in data:
                    existing["detail"] = data["detail"]

        elif etype == "lease.acquired":
            resource = data["resource"]
            token = data["fencing_token"]
            current = proj.lease_max_token.get(resource, 0)
            if token <= current:
                self._diag(
                    seq,
                    "STALE_FENCING_TOKEN",
                    f"lease {resource!r} token {token} <= current token {current}",
                )
                return
            proj.lease_max_token[resource] = token
            proj.leases[resource] = {
                "resource": resource,
                "owner": data["owner"],
                "ttl_s": data["ttl_s"],
                "fencing_token": token,
                "state": "acquired",
                "acquired_ts": ts,
                "released_ts": None,
                "reason": None,
                "expires_at": _expires_at(ts, data["ttl_s"]),
            }

        elif etype == "lease.released":
            resource = data["resource"]
            lease = proj.leases.get(resource)
            if lease is None:
                self._diag(seq, "UNKNOWN_REFERENCE", f"lease {resource!r} not found")
                return
            if lease["state"] != "acquired":
                self._diag(
                    seq,
                    "LEASE_NOT_ACQUIRED",
                    f"lease {resource!r} is {lease['state']}, not acquired",
                )
                return
            if data["fencing_token"] != lease["fencing_token"]:
                self._diag(
                    seq,
                    "STALE_FENCING_TOKEN",
                    f"lease {resource!r} release token {data['fencing_token']} != current token {lease['fencing_token']}",
                )
                return
            if data["owner"] != lease["owner"]:
                self._diag(
                    seq,
                    "LEASE_OWNER_MISMATCH",
                    f"lease {resource!r} owner {data['owner']!r} != {lease['owner']!r}",
                )
                return
            lease["state"] = "released"
            lease["released_ts"] = ts
            lease["reason"] = data.get("reason")

        elif etype == "quota.signal":
            proj.quota[data["agent"]] = {
                "agent": data["agent"],
                "state": data["state"],
                "detail": data.get("detail"),
                "reset_at": data.get("reset_at"),
                "source": data.get("source"),
                "ts": ts,
                "seq": seq,
            }

        elif etype == "decision.recorded":
            decision_id = data["decision_id"]
            if decision_id in proj.decisions:
                self._diag(seq, "DUPLICATE_ENTITY", f"decision {decision_id!r} already exists")
                return
            task_id = data.get("task_id")
            if task_id is not None and task_id not in proj.tasks:
                self._diag(seq, "UNKNOWN_REFERENCE", f"task {task_id!r} not found")
                return
            attempt_id = data.get("attempt_id")
            if attempt_id is not None and attempt_id not in proj.attempts:
                self._diag(seq, "UNKNOWN_REFERENCE", f"attempt {attempt_id!r} not found")
                return
            proj.decisions[decision_id] = {
                "id": decision_id,
                "kind": data["kind"],
                "subject": data["subject"],
                "outcome": data["outcome"],
                "rationale": data.get("rationale"),
                "task_id": task_id,
                "attempt_id": attempt_id,
                "ts": ts,
                "actor": actor,
            }


def reduce_events(
    events: Iterable[tuple[int, dict]],
    diagnostics: Iterable[dict] = (),
) -> Projection:
    """Fold ``(seq, envelope)`` pairs into a projection.

    ``diagnostics`` are the parse-level findings from scanning the log (invalid
    JSON, schema violations, torn tail); reducer-level findings are appended
    and the whole list is ordered by sequence number.
    """
    reducer = _Reducer()
    for seq, event in events:
        reducer.apply(seq, event)
    projection = reducer.projection
    projection.diagnostics = sorted(
        list(diagnostics) + projection.diagnostics,
        key=lambda item: item["seq"],
    )
    return projection


# ---------------------------------------------------------------------------
# Log scanning
# ---------------------------------------------------------------------------


def _scan_log(
    path: Path,
    offset: int = 0,
    start_line: int = 0,
    seen_ids: set[str] | None = None,
    seen_idem: set[str] | None = None,
) -> tuple[list[tuple[int, dict]], list[dict], int, int]:
    """Scan *path* from *offset*, returning events, diagnostics, offset, lines.

    Only newline-terminated lines are consumed.  A trailing fragment without a
    newline is reported as ``TRUNCATED_LINE`` but not consumed, so a later
    append (which first writes a separating newline) can complete or diagnose
    it without losing the offset bookkeeping.
    """
    events: list[tuple[int, dict]] = []
    diagnostics: list[dict] = []
    seen_ids = set() if seen_ids is None else seen_ids
    seen_idem = set() if seen_idem is None else seen_idem
    end_offset = offset
    lines = start_line
    if not path.exists():
        return events, diagnostics, end_offset, lines
    with path.open("rb") as handle:
        handle.seek(offset)
        while True:
            raw = handle.readline()
            if not raw:
                break
            if not raw.endswith(b"\n"):
                text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
                diagnostics.append(
                    {
                        "seq": lines + 1,
                        "code": "TRUNCATED_LINE",
                        "message": "line is not newline-terminated (torn write?)",
                        "raw": text[:200],
                    }
                )
                break
            lines += 1
            end_offset += len(raw)
            seq = lines
            text = raw.decode("utf-8", errors="replace").lstrip("\ufeff").rstrip("\r\n")
            if not text.strip():
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError as exc:
                diagnostics.append(
                    {
                        "seq": seq,
                        "code": "INVALID_JSON",
                        "message": f"{exc.msg} (column {exc.colno})",
                        "raw": text[:200],
                    }
                )
                continue
            errors = validate_envelope(obj)
            if errors:
                diagnostics.append(
                    {
                        "seq": seq,
                        "code": "SCHEMA_INVALID",
                        "message": "; ".join(errors),
                        "raw": text[:200],
                    }
                )
                continue
            if obj["id"] in seen_ids:
                diagnostics.append(
                    {
                        "seq": seq,
                        "code": "DUPLICATE_EVENT_ID",
                        "message": f"event id {obj['id']!r} appeared earlier",
                        "raw": text[:200],
                    }
                )
                continue
            if obj["idem_key"] in seen_idem:
                diagnostics.append(
                    {
                        "seq": seq,
                        "code": "DUPLICATE_IDEM_KEY",
                        "message": f"idem_key {obj['idem_key']!r} appeared earlier; later copy ignored",
                        "raw": text[:200],
                    }
                )
                continue
            seen_ids.add(obj["id"])
            seen_idem.add(obj["idem_key"])
            events.append((seq, obj))
    return events, diagnostics, end_offset, lines


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AppendResult:
    event: dict
    duplicate: bool


class Ledger:
    """Append-only event ledger rooted at ``<workspace>/runtime/``."""

    def __init__(self, workspace: str | Path):
        self.workspace = Path(workspace)
        self.root = self.workspace / "runtime"
        self.events_path = self.root / "events.jsonl"
        self.index_path = self.root / "index.sqlite"
        self.lock_path = self.root / "ledger.lock"
        self._conn: sqlite3.Connection | None = None

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- locking -----------------------------------------------------------

    @contextmanager
    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        # Opening the lock file can briefly fail with EACCES on Windows while
        # a real-time scanner touches the freshly created file; retry instead
        # of turning a transient scan into a failed append.
        open_deadline = time.monotonic() + 30.0
        while True:
            try:
                # Unbuffered: the lock byte is written before the byte-range
                # lock is taken, and a buffered flush failing with EACCES
                # would leave data behind in the buffer to fail again on close.
                handle = self.lock_path.open("a+b", buffering=0)
                break
            except PermissionError:
                if time.monotonic() >= open_deadline:
                    raise
                time.sleep(0.02)
        with handle:
            handle.seek(0, 2)
            if handle.tell() == 0:
                try:
                    handle.write(b"0")
                except PermissionError:
                    # Another process created the file between our open and
                    # write and already holds the byte-range lock on offset 0;
                    # its lock byte is the one we need, so fall through to the
                    # lock wait below instead of failing the append.
                    pass
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                # ``LK_LOCK`` retries ten times and then raises EDEADLK/EACCES;
                # that is not a wait, it is a coin flip under load.  Poll with
                # ``LK_NBLCK`` and our own deadline instead.
                deadline = time.monotonic() + 60.0
                while True:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"timed out waiting for ledger lock {self.lock_path}")
                        time.sleep(0.01)
                try:
                    yield
                finally:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    # -- sqlite index ------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.root.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.index_path), timeout=10)
            self._conn.row_factory = sqlite3.Row
        return self._conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY,
                id TEXT NOT NULL UNIQUE,
                ts TEXT NOT NULL,
                type TEXT NOT NULL,
                actor TEXT NOT NULL,
                idem_key TEXT NOT NULL UNIQUE,
                data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);
            CREATE INDEX IF NOT EXISTS idx_events_idem ON events(idem_key);
            CREATE TABLE IF NOT EXISTS diagnostics (
                seq INTEGER PRIMARY KEY,
                code TEXT NOT NULL,
                message TEXT NOT NULL,
                raw TEXT
            );
            """
        )

    def _reset_index_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(str(self.index_path) + suffix)
            try:
                if candidate.exists():
                    candidate.unlink()
            except OSError:
                pass

    def _sync_from(self, conn: sqlite3.Connection, offset: int, lines: int) -> None:
        seen_ids = {row[0] for row in conn.execute("SELECT id FROM events")}
        seen_idem = {row[0] for row in conn.execute("SELECT idem_key FROM events")}
        events, diagnostics, new_offset, new_lines = _scan_log(
            self.events_path,
            offset=offset,
            start_line=lines,
            seen_ids=seen_ids,
            seen_idem=seen_idem,
        )
        # Every consumed line's previous diagnostic is stale now.
        for seq in range(lines + 1, new_lines + 1):
            conn.execute("DELETE FROM diagnostics WHERE seq = ?", (seq,))
        for seq, envelope in events:
            conn.execute(
                "INSERT INTO events(seq, id, ts, type, actor, idem_key, data) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    seq,
                    envelope["id"],
                    envelope["ts"],
                    envelope["type"],
                    envelope["actor"],
                    envelope["idem_key"],
                    json.dumps(envelope["data"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                ),
            )
        torn = False
        for item in diagnostics:
            if item["code"] == "TRUNCATED_LINE":
                torn = True
            conn.execute(
                "INSERT OR REPLACE INTO diagnostics(seq, code, message, raw) VALUES(?, ?, ?, ?)",
                (item["seq"], item["code"], item["message"], item.get("raw")),
            )
        if not torn:
            conn.execute(
                "DELETE FROM diagnostics WHERE seq = ? AND code = 'TRUNCATED_LINE'",
                (new_lines + 1,),
            )
        for key, value in (
            ("schema_version", INDEX_SCHEMA_VERSION),
            ("log_bytes", str(new_offset)),
            ("log_lines", str(new_lines)),
        ):
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))
        conn.commit()

    def _ensure_index_locked(self) -> None:
        """Bring the sqlite index in line with events.jsonl (rebuild if broken)."""
        try:
            conn = self._connect()
            self._ensure_schema(conn)
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
            meta = {row["key"]: row["value"] for row in rows}
            if not meta:
                offset, lines = 0, 0
            elif meta.get("schema_version") != INDEX_SCHEMA_VERSION:
                raise _IndexNeedsRebuild
            else:
                offset = int(meta.get("log_bytes", "0") or 0)
                lines = int(meta.get("log_lines", "0") or 0)
            if not self.events_path.exists():
                if offset == 0 and lines == 0:
                    return
                raise _IndexNeedsRebuild
            size = self.events_path.stat().st_size
            if size < offset:
                raise _IndexNeedsRebuild
            self._sync_from(conn, offset, lines)
        except (sqlite3.DatabaseError, _IndexNeedsRebuild):
            self._reset_index_locked()
            conn = self._connect()
            self._ensure_schema(conn)
            self._sync_from(conn, 0, 0)

    def _load_events_locked(self) -> list[tuple[int, dict]]:
        rows = self._connect().execute(
            "SELECT seq, id, ts, type, actor, idem_key, data FROM events ORDER BY seq"
        ).fetchall()
        events = []
        for row in rows:
            events.append(
                (
                    row["seq"],
                    {
                        "v": EVENT_VERSION,
                        "id": row["id"],
                        "ts": row["ts"],
                        "type": row["type"],
                        "actor": row["actor"],
                        "idem_key": row["idem_key"],
                        "data": json.loads(row["data"]),
                    },
                )
            )
        return events

    def _load_diagnostics_locked(self) -> list[dict]:
        rows = self._connect().execute(
            "SELECT seq, code, message, raw FROM diagnostics ORDER BY seq"
        ).fetchall()
        items = []
        for row in rows:
            item = {"seq": row["seq"], "code": row["code"], "message": row["message"]}
            if row["raw"] is not None:
                item["raw"] = row["raw"]
            items.append(item)
        return items

    def _project_locked(self) -> Projection:
        return reduce_events(self._load_events_locked(), self._load_diagnostics_locked())

    # -- writes ------------------------------------------------------------

    def _write_line_locked(self, line: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        prefix = b""
        if self.events_path.exists():
            size = self.events_path.stat().st_size
            if size > 0:
                with self.events_path.open("rb") as reader:
                    reader.seek(size - 1)
                    if reader.read(1) != b"\n":
                        prefix = b"\n"
        with self.events_path.open("ab") as handle:
            handle.write(prefix + line.encode("utf-8") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _check_invariants(self, projection: Projection, event_type: str, data: dict) -> None:
        tasks = projection.tasks
        if event_type == "task.created":
            task_id = data["task_id"]
            if task_id in tasks:
                raise InvariantError(f"task {task_id!r} already exists")

        elif event_type == "task.state":
            task_id = data["task_id"]
            state = data["state"]
            task = tasks.get(task_id)
            if task is None:
                raise InvariantError(f"unknown task {task_id!r}")
            old = task["state"]
            if old != state and state not in _TASK_TRANSITIONS.get(old, ()):
                raise TransitionError(f"task {task_id!r}: {old} -> {state} is not an allowed transition")

        elif event_type == "attempt.started":
            attempt_id = data["attempt_id"]
            task_id = data["task_id"]
            if task_id not in tasks:
                raise InvariantError(f"unknown task {task_id!r}")
            if attempt_id in projection.attempts:
                raise InvariantError(f"attempt {attempt_id!r} already exists")
            max_token = projection.task_max_token.get(task_id, 0)
            token = data.get("fencing_token")
            if token is None:
                if max_token > 0:
                    raise FencedError(
                        f"task {task_id!r} is fenced at token {max_token}; attempt {attempt_id!r} needs a higher fencing_token"
                    )
            elif token <= max_token:
                raise FencedError(
                    f"attempt {attempt_id!r} fencing_token {token} <= task {task_id!r} token {max_token}"
                )

        elif event_type == "attempt.ended":
            attempt = projection.attempts.get(data["attempt_id"])
            if attempt is None:
                raise InvariantError(f"unknown attempt {data['attempt_id']!r}")
            # Fencing first: a stale executor's late write must be diagnosed as
            # fenced even when the attempt already ended (a newer token took over).
            self._ensure_not_fenced(attempt, data.get("fencing_token"))
            if attempt["outcome"] is not None:
                raise TransitionError(f"attempt {attempt['id']!r} already ended with {attempt['outcome']}")

        elif event_type == "message.queued":
            if data["message_id"] in projection.messages:
                raise InvariantError(f"message {data['message_id']!r} already exists")
            if data["task_id"] not in tasks:
                raise InvariantError(f"unknown task {data['task_id']!r}")
            if data["attempt_id"] not in projection.attempts:
                raise InvariantError(f"unknown attempt {data['attempt_id']!r}")

        elif event_type == "message.delivered":
            message = projection.messages.get(data["message_id"])
            if message is None:
                raise InvariantError(f"unknown message {data['message_id']!r}")
            if message["receipt"] in ("ACKED", "VERIFIED"):
                raise TransitionError(
                    f"message {message['id']!r} is already {message['receipt']}; receipt cannot move to {data['receipt']}"
                )

        elif event_type == "message.acked":
            message = projection.messages.get(data["message_id"])
            if message is None:
                raise InvariantError(f"unknown message {data['message_id']!r}")
            if message["receipt"] == "VERIFIED":
                raise TransitionError(f"message {message['id']!r} is already VERIFIED")

        elif event_type == "evidence.recorded":
            evidence_id = data["evidence_id"]
            attempt = projection.attempts.get(data["attempt_id"])
            if attempt is None:
                raise InvariantError(f"unknown attempt {data['attempt_id']!r}")
            self._ensure_not_fenced(attempt, None)
            existing = projection.evidence.get(evidence_id)
            if existing is not None:
                if existing["attempt_id"] != data["attempt_id"]:
                    raise InvariantError(
                        f"evidence {evidence_id!r} already belongs to attempt {existing['attempt_id']!r}"
                    )
                for name in ("kind", "sha256", "producer"):
                    if existing[name] != data[name]:
                        raise InvariantError(
                            f"evidence {evidence_id!r} already recorded with different {name}"
                        )
                if not _verdict_can_move(existing["verdict"], data["verdict"]):
                    raise TransitionError(
                        f"evidence {evidence_id!r}: verdict {existing['verdict']} -> {data['verdict']} is not allowed"
                    )

        elif event_type == "lease.acquired":
            resource = data["resource"]
            token = data["fencing_token"]
            current = projection.lease_max_token.get(resource, 0)
            if token <= current:
                raise FencedError(f"lease {resource!r} fencing_token {token} <= current token {current}")

        elif event_type == "lease.released":
            resource = data["resource"]
            lease = projection.leases.get(resource)
            if lease is None:
                raise InvariantError(f"unknown lease {resource!r}")
            if lease["state"] != "acquired":
                raise TransitionError(f"lease {resource!r} is not acquired (state={lease['state']})")
            if data["fencing_token"] != lease["fencing_token"]:
                raise FencedError(
                    f"lease {resource!r} release token {data['fencing_token']} != current token {lease['fencing_token']}"
                )
            if data["owner"] != lease["owner"]:
                raise InvariantError(
                    f"lease {resource!r} owner {data['owner']!r} != current owner {lease['owner']!r}"
                )

        elif event_type == "quota.signal":
            pass

        elif event_type == "decision.recorded":
            if data["decision_id"] in projection.decisions:
                raise InvariantError(f"decision {data['decision_id']!r} already exists")
            task_id = data.get("task_id")
            if task_id is not None and task_id not in tasks:
                raise InvariantError(f"unknown task {task_id!r}")
            attempt_id = data.get("attempt_id")
            if attempt_id is not None and attempt_id not in projection.attempts:
                raise InvariantError(f"unknown attempt {attempt_id!r}")

    @staticmethod
    def _ensure_not_fenced(attempt: dict, token_from_event: int | None) -> None:
        if attempt["fenced"]:
            raise FencedError(f"attempt {attempt['id']!r} is fenced by a newer fencing token")
        if token_from_event is not None and token_from_event != attempt["fencing_token"]:
            raise FencedError(
                f"attempt {attempt['id']!r} fencing_token mismatch "
                f"({token_from_event} != {attempt['fencing_token']})"
            )

    def append(self, event_type: str, *, actor: str, idem_key: str, data: dict, ts: str | None = None) -> AppendResult:
        """Validate and append one event.

        Returns ``AppendResult(event=..., duplicate=True)`` when the same
        ``idem_key`` with an identical payload is already in the log; raises
        :class:`IdempotencyConflict` when the key is reused for a different
        payload.  Every other refusal raises before anything is written.
        """
        envelope = {
            "v": EVENT_VERSION,
            "id": _new_event_id(),
            "ts": ts if ts is not None else _now_iso(),
            "type": event_type,
            "actor": actor,
            "idem_key": idem_key,
            "data": data,
        }
        errors = validate_envelope(envelope)
        if errors:
            raise SchemaError(errors)
        try:
            line = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise SchemaError([f"envelope is not JSON-serialisable: {exc}"]) from exc

        with self._locked():
            self._ensure_index_locked()
            conn = self._connect()
            row = conn.execute(
                "SELECT id, ts, type, actor, data FROM events WHERE idem_key = ?",
                (idem_key,),
            ).fetchone()
            if row is not None:
                existing = {
                    "v": EVENT_VERSION,
                    "id": row["id"],
                    "ts": row["ts"],
                    "type": row["type"],
                    "actor": row["actor"],
                    "idem_key": idem_key,
                    "data": json.loads(row["data"]),
                }
                if existing["type"] == event_type and existing["actor"] == actor and existing["data"] == data:
                    return AppendResult(event=existing, duplicate=True)
                raise IdempotencyConflict(
                    f"idem_key {idem_key!r} already used by event {existing['id']} ({existing['type']}) with a different payload"
                )
            projection = self._project_locked()
            self._check_invariants(projection, event_type, data)
            self._write_line_locked(line)
            self._ensure_index_locked()
        return AppendResult(event=envelope, duplicate=False)

    # -- reads -------------------------------------------------------------

    def get_by_idem_key(self, idem_key: str) -> dict | None:
        with self._locked():
            self._ensure_index_locked()
            row = self._connect().execute(
                "SELECT id, ts, type, actor, data FROM events WHERE idem_key = ?",
                (idem_key,),
            ).fetchone()
        if row is None:
            return None
        return {
            "v": EVENT_VERSION,
            "id": row["id"],
            "ts": row["ts"],
            "type": row["type"],
            "actor": row["actor"],
            "idem_key": idem_key,
            "data": json.loads(row["data"]),
        }

    def events(self) -> list[dict]:
        with self._locked():
            self._ensure_index_locked()
            return [envelope for _, envelope in self._load_events_locked()]

    def snapshot(self, *, at: str | datetime | None = None) -> dict:
        """Project the indexed log into a plain dict."""
        with self._locked():
            self._ensure_index_locked()
            projection = self._project_locked()
        return projection.as_dict(at=at)

    def diagnostics(self) -> list[dict]:
        return self.snapshot()["diagnostics"]

    def replay_from_log(self, *, at: str | datetime | None = None) -> dict:
        """Project ``events.jsonl`` directly, without consulting the index."""
        with self._locked():
            events, diagnostics, _, _ = _scan_log(self.events_path)
        return reduce_events(events, diagnostics).as_dict(at=at)

    def index_matches_log(self) -> bool:
        """True when the index-backed snapshot equals a pure log replay."""
        return self.snapshot() == self.replay_from_log()

    def rebuild_index(self) -> int:
        """Drop the derived index and rebuild it from the log; returns event count."""
        with self._locked():
            self._reset_index_locked()
            conn = self._connect()
            self._ensure_schema(conn)
            self._sync_from(conn, 0, 0)
            return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]


class _IndexNeedsRebuild(Exception):
    """Internal signal: the sqlite index no longer matches the log."""
