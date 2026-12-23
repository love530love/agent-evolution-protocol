"""Timeout Artifact Recovery and fencing policy (TASK-004, v0.7.26).

Spec §6 state machine (strict transition table, no shortcuts)::

    RUNNING -> TIMEOUT_DETECTED -> RECONCILING
      ├─ artifacts complete -> TIMEOUT_WITH_ARTIFACTS
      ├─ no artifacts       -> TIMEOUT_NO_ARTIFACTS
      └─ execution still alive -> WAITING_FOR_TERMINATION -> FENCING_REQUIRED

Design boundaries frozen before implementation:

* **Three timeout kinds by ownership** -- ``DELIVERY_TIMEOUT`` (adapter
  subprocess request, 60s), ``AGENT_EXECUTION_TIMEOUT`` (claim deadline,
  default 600s clamped to 30..86400) and ``ARTIFACT_RECONCILIATION_TIMEOUT``
  (new harvest timer, 120s, anchored on the ledger/evidence layer, never on
  the adapter subprocess).  *No timeout kind proves the subtask or the old
  executor has stopped*; ``proves_subtask_ended`` is always ``False``.
* **Termination whitelist** -- only a process tree created by *this*
  execution and held through a supervisor process handle / process group /
  job object may be force-killed, and only after the grace period.  The
  target identity must be proven by PID **plus process creation time**
  (``process_identity.verify_precise``).  Name similarity, unheld processes
  and user desktop software are never terminated; a bridged desktop client
  only releases its lease and hands over.  Every termination records pid,
  parent pid, command line, handle source, time and exit code.
* **Fencing** -- each attempt carries a monotonically increasing
  ``fencing_token`` / ``generation``.  Cleanup writes go through
  :class:`state_store.ExecutionFenceContext` in enforced mode: stale tokens,
  ended attempts and unverifiable ledgers are rejected and audited before
  any state is written.  "The old process probably exited" is never used as
  mutual exclusion.
* **Harvest record** -- run/task/round/attempt ids, whether files are still
  changing, residual processes, workspace diff, logs and exit status, a
  SHA-256 manifest with independent re-verification, and collection time.
  ``TIMEOUT_WITH_ARTIFACTS`` means *recoverable artifacts were found*, never
  success: the recovered result must still pass the TASK-002 Evidence Gate
  (and a consistent Claim Gate verdict) before it may count as verified.
* **Replacement dispatch** -- a new attempt may only be dispatched after the
  old executor is confirmed terminated / handle judged non-writable, or after
  a strictly greater replacement fencing token has been issued
  (``FENCING_REQUIRED``).

The module is mostly pure policy (no clock reads unless ``now`` is omitted);
harvest collection and fenced persistence are explicit helpers so callers
(supervisor, wake watcher, CLI) can inject test doubles.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Mapping

from . import artifact_manifest, convergence_gate, process_identity, state_store
from .foundation.errors import AEPError

__all__ = [
    "SCHEMA_VERSION",
    "HARVEST_SCHEMA",
    "TERMINATION_SCHEMA",
    "RUNNING",
    "TIMEOUT_DETECTED",
    "RECONCILING",
    "TIMEOUT_WITH_ARTIFACTS",
    "TIMEOUT_NO_ARTIFACTS",
    "WAITING_FOR_TERMINATION",
    "FENCING_REQUIRED",
    "STATES",
    "TERMINAL_STATES",
    "ALLOWED_TRANSITIONS",
    "DELIVERY_TIMEOUT",
    "AGENT_EXECUTION_TIMEOUT",
    "ARTIFACT_RECONCILIATION_TIMEOUT",
    "TIMEOUT_KINDS",
    "DELIVERY_TIMEOUT_SECONDS",
    "AGENT_EXECUTION_TIMEOUT_SECONDS",
    "AGENT_EXECUTION_TIMEOUT_MIN_SECONDS",
    "AGENT_EXECUTION_TIMEOUT_MAX_SECONDS",
    "ARTIFACT_RECONCILIATION_TIMEOUT_SECONDS",
    "TIMEOUT_OWNERS",
    "TIMEOUT_SEMANTICS",
    "HANDLE_SOURCES",
    "TimeoutRecoveryError",
    "InvalidTimeoutKind",
    "InvalidTransition",
    "HarvestInvalid",
    "TerminationDenied",
    "ReplacementDenied",
    "clamp_claim_timeout",
    "classify_timeout",
    "timeout_semantics",
    "new_record",
    "validate_record",
    "detect_timeout",
    "begin_reconciliation",
    "conclude_reconciliation",
    "require_fencing",
    "issue_replacement_fence",
    "next_attempt_token",
    "can_dispatch_replacement",
    "termination_command",
    "authorize_termination",
    "require_termination_authorized",
    "build_termination_record",
    "validate_termination_record",
    "record_termination",
    "verify_target_identity",
    "harvest_complete",
    "harvest_incomplete_reasons",
    "validate_harvest",
    "collect_workspace_diff",
    "collect_harvest",
    "evaluate_recovered_result",
    "idempotency_key",
    "SIDE_EFFECT_SEMANTICS",
    "recovery_dir",
    "record_path",
    "audit_log_path",
    "append_audit",
    "read_audit",
    "write_record",
    "read_record",
    "list_records",
    "require_cleanup_fence",
]

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #
SCHEMA_VERSION = "aep-timeout-recovery-v1"
HARVEST_SCHEMA = "aep-timeout-harvest-v1"
TERMINATION_SCHEMA = "aep-timeout-termination-v1"

#: A timeout never proves an external side effect did not happen; replay is
#: at-most-once only when guarded by an idempotency key / action ledger (and
#: the per-event wake fence), never exactly-once by assumption.
SIDE_EFFECT_SEMANTICS = "NOT_EXACTLY_ONCE"

# ---- state machine ---------------------------------------------------------
RUNNING = "RUNNING"
TIMEOUT_DETECTED = "TIMEOUT_DETECTED"
RECONCILING = "RECONCILING"
TIMEOUT_WITH_ARTIFACTS = "TIMEOUT_WITH_ARTIFACTS"
TIMEOUT_NO_ARTIFACTS = "TIMEOUT_NO_ARTIFACTS"
WAITING_FOR_TERMINATION = "WAITING_FOR_TERMINATION"
FENCING_REQUIRED = "FENCING_REQUIRED"
STATES = frozenset({
    RUNNING, TIMEOUT_DETECTED, RECONCILING, TIMEOUT_WITH_ARTIFACTS,
    TIMEOUT_NO_ARTIFACTS, WAITING_FOR_TERMINATION, FENCING_REQUIRED,
})
TERMINAL_STATES = frozenset({
    TIMEOUT_WITH_ARTIFACTS, TIMEOUT_NO_ARTIFACTS, FENCING_REQUIRED,
})
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    RUNNING: frozenset({TIMEOUT_DETECTED}),
    TIMEOUT_DETECTED: frozenset({RECONCILING}),
    RECONCILING: frozenset({
        TIMEOUT_WITH_ARTIFACTS, TIMEOUT_NO_ARTIFACTS, WAITING_FOR_TERMINATION,
    }),
    WAITING_FOR_TERMINATION: frozenset({FENCING_REQUIRED}),
    TIMEOUT_WITH_ARTIFACTS: frozenset(),
    TIMEOUT_NO_ARTIFACTS: frozenset(),
    FENCING_REQUIRED: frozenset(),
}

# ---- timeout kinds (classified by ownership, never by elapsed time alone) --
DELIVERY_TIMEOUT = "DELIVERY_TIMEOUT"
AGENT_EXECUTION_TIMEOUT = "AGENT_EXECUTION_TIMEOUT"
ARTIFACT_RECONCILIATION_TIMEOUT = "ARTIFACT_RECONCILIATION_TIMEOUT"
TIMEOUT_KINDS = frozenset({
    DELIVERY_TIMEOUT, AGENT_EXECUTION_TIMEOUT, ARTIFACT_RECONCILIATION_TIMEOUT,
})
DELIVERY_TIMEOUT_SECONDS = 60
AGENT_EXECUTION_TIMEOUT_SECONDS = 600
AGENT_EXECUTION_TIMEOUT_MIN_SECONDS = 30
AGENT_EXECUTION_TIMEOUT_MAX_SECONDS = 86400
ARTIFACT_RECONCILIATION_TIMEOUT_SECONDS = 120

TIMEOUT_OWNERS = {
    DELIVERY_TIMEOUT: "adapter_subprocess",
    AGENT_EXECUTION_TIMEOUT: "claim_deadline",
    ARTIFACT_RECONCILIATION_TIMEOUT: "artifact_harvest",
}

#: Semantics fixed by spec §6: none of the three timeouts proves that the
#: subtask or the old executor stopped; each only bounds its own layer.
TIMEOUT_SEMANTICS = {
    DELIVERY_TIMEOUT: {
        "owner": "adapter_subprocess",
        "proves_delivery_call_ended": True,
        "proves_subtask_ended": False,
        "proves_executor_stopped": False,
        "note": "adapter request timeout ends the delivery call only; the "
                "subtask may still be running",
    },
    AGENT_EXECUTION_TIMEOUT: {
        "owner": "claim_deadline",
        "proves_delivery_call_ended": False,
        "proves_subtask_ended": False,
        "proves_executor_stopped": False,
        "note": "claim deadline expiry is a ledger observation; the executor "
                "may still be writing until terminated or fenced",
    },
    ARTIFACT_RECONCILIATION_TIMEOUT: {
        "owner": "artifact_harvest",
        "proves_delivery_call_ended": False,
        "proves_subtask_ended": False,
        "proves_executor_stopped": False,
        "note": "harvest timer is anchored on the ledger/evidence layer, not "
                "on the adapter subprocess",
    },
}

_SOURCE_TO_KIND = {
    "ADAPTER": DELIVERY_TIMEOUT,
    "ADAPTER_TRANSPORT": DELIVERY_TIMEOUT,
    "DELIVERY": DELIVERY_TIMEOUT,
    "ADAPTER_SUBPROCESS": DELIVERY_TIMEOUT,
    "CLAIM": AGENT_EXECUTION_TIMEOUT,
    "CLAIM_DEADLINE": AGENT_EXECUTION_TIMEOUT,
    "AGENT": AGENT_EXECUTION_TIMEOUT,
    "AGENT_EXECUTION": AGENT_EXECUTION_TIMEOUT,
    "RECONCILIATION": ARTIFACT_RECONCILIATION_TIMEOUT,
    "ARTIFACT_RECONCILIATION": ARTIFACT_RECONCILIATION_TIMEOUT,
    "HARVEST": ARTIFACT_RECONCILIATION_TIMEOUT,
    "ARTIFACT_HARVEST": ARTIFACT_RECONCILIATION_TIMEOUT,
}

# ---- termination whitelist -------------------------------------------------
HANDLE_SOURCES = frozenset({
    "supervisor_process_handle", "process_group", "job_object",
})


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #
class TimeoutRecoveryError(AEPError):
    """Base error for Timeout Artifact Recovery policy misuse."""

    code = "TIMEOUT_RECOVERY_ERROR"

    def __init__(self, message: str = "", *, reason_code: str = "",
                 problems: list[str] | None = None):
        text = f"{self.code}: {message}" if message else self.code
        super().__init__(text)
        self.reason_code = reason_code or self.code
        self.problems = list(problems or [])


class InvalidTimeoutKind(TimeoutRecoveryError):
    code = "INVALID_TIMEOUT_KIND"


class InvalidTransition(TimeoutRecoveryError):
    code = "INVALID_RECOVERY_TRANSITION"


class HarvestInvalid(TimeoutRecoveryError):
    code = "HARVEST_INVALID"


class TerminationDenied(TimeoutRecoveryError):
    code = "TERMINATION_DENIED"


class ReplacementDenied(TimeoutRecoveryError):
    code = "REPLACEMENT_DENIED"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _norm(value: object) -> str:
    return _text(value).upper().replace("-", "_").replace(" ", "_")


def _moment(value: object = None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat()
    return str(value)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _positive_int(value: object) -> bool:
    return _is_int(value) and value >= 1


def _bool(value: object) -> bool:
    return value is True


def clamp_claim_timeout(value: object = None) -> int:
    """Clamp a claim timeout to 30..86400 seconds (default 600).

    Mirrors ``wake_daemon.claim_deadline`` so both layers share one rule.
    """
    seconds = AGENT_EXECUTION_TIMEOUT_SECONDS if value is None else value
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        seconds = AGENT_EXECUTION_TIMEOUT_SECONDS
    return max(AGENT_EXECUTION_TIMEOUT_MIN_SECONDS,
               min(seconds, AGENT_EXECUTION_TIMEOUT_MAX_SECONDS))


# --------------------------------------------------------------------------- #
# timeout classification
# --------------------------------------------------------------------------- #
def timeout_semantics(kind: object) -> dict[str, Any]:
    """Return the fixed ownership/proof semantics of one timeout kind."""
    key = _norm(kind)
    if key not in TIMEOUT_KINDS:
        raise InvalidTimeoutKind(
            f"unknown timeout kind {kind!r}", reason_code="UNKNOWN_TIMEOUT_KIND")
    semantics = dict(TIMEOUT_SEMANTICS[key])
    return {"schema": SCHEMA_VERSION, "timeout_kind": key,
            "owner": TIMEOUT_OWNERS[key], **semantics,
            "reason_code": "TIMEOUT_SEMANTICS"}


def classify_timeout(source: object, *,
                     claim_timeout_seconds: object = None) -> dict[str, Any]:
    """Classify a timeout by its owning layer, never by elapsed time.

    ``source`` names the layer that timed out (``adapter``/``delivery`` ->
    ``DELIVERY_TIMEOUT``, ``claim``/``claim_deadline`` ->
    ``AGENT_EXECUTION_TIMEOUT``, ``reconciliation``/``harvest`` ->
    ``ARTIFACT_RECONCILIATION_TIMEOUT``).  Unknown sources fail closed.
    """
    key = _norm(source)
    kind = _SOURCE_TO_KIND.get(key)
    if kind is None:
        raise InvalidTimeoutKind(
            f"unknown timeout source {source!r}", reason_code="UNKNOWN_TIMEOUT_SOURCE")
    if kind == DELIVERY_TIMEOUT:
        limit = DELIVERY_TIMEOUT_SECONDS
    elif kind == AGENT_EXECUTION_TIMEOUT:
        limit = clamp_claim_timeout(claim_timeout_seconds)
    else:
        limit = ARTIFACT_RECONCILIATION_TIMEOUT_SECONDS
    return {
        "schema": SCHEMA_VERSION,
        "timeout_kind": kind,
        "owner": TIMEOUT_OWNERS[kind],
        "limit_seconds": limit,
        "proves_delivery_call_ended": TIMEOUT_SEMANTICS[kind]["proves_delivery_call_ended"],
        "proves_subtask_ended": False,
        "proves_executor_stopped": False,
        "reason_code": "TIMEOUT_CLASSIFIED",
    }


# --------------------------------------------------------------------------- #
# record creation / validation / transitions
# --------------------------------------------------------------------------- #
def new_record(*, task_id: object, attempt_id: object, run_id: object,
               fencing_token: object, round_id: object = "",
               generation: object = None, execution_id: object = "",
               now: object = None) -> dict[str, Any]:
    """Create a recovery record in ``RUNNING`` for one attempt/run."""
    task = _text(task_id)
    attempt = _text(attempt_id)
    run = _text(run_id)
    if not task or not attempt or not run:
        raise TimeoutRecoveryError(
            "task_id, attempt_id and run_id are required",
            reason_code="MISSING_RECORD_IDENTITY")
    if not _positive_int(fencing_token):
        raise TimeoutRecoveryError(
            "fencing_token must be a positive integer",
            reason_code="INVALID_FENCING_TOKEN")
    gen = fencing_token if generation is None else generation
    if not _positive_int(gen):
        raise TimeoutRecoveryError(
            "generation must be a positive integer",
            reason_code="INVALID_GENERATION")
    moment = _moment(now)
    return {
        "schema": SCHEMA_VERSION,
        "task_id": task,
        "round_id": _text(round_id),
        "attempt_id": attempt,
        "run_id": run,
        "execution_id": _text(execution_id) or attempt,
        "fencing_token": int(fencing_token),
        "generation": int(gen),
        "state": RUNNING,
        "timeout_kind": None,
        "timeout_source": None,
        "timeout_limit_seconds": None,
        "detected_at": None,
        "reconciling_at": None,
        "concluded_at": None,
        "termination_confirmed": False,
        "handle_writable": True,
        "isolated": False,
        "isolated_reason": None,
        "harvest": None,
        "terminations": [],
        "replacement_fence": None,
        "fencing_history": [],
        "reason_code": "CREATED",
        "verified": False,
        "requires_evidence_gate": True,
        "side_effect_semantics": SIDE_EFFECT_SEMANTICS,
        "history": [{"from": None, "to": RUNNING, "at": moment,
                     "reason_code": "CREATED"}],
        "created_at": moment,
        "updated_at": moment,
    }


def validate_record(record: object) -> dict[str, Any]:
    """Validate the shape of a recovery record; returns it unchanged."""
    if not isinstance(record, Mapping):
        raise TimeoutRecoveryError(
            "recovery record must be a mapping", reason_code="INVALID_RECORD")
    problems: list[str] = []
    if record.get("schema") != SCHEMA_VERSION:
        problems.append("SCHEMA_MISMATCH")
    for key in ("task_id", "attempt_id", "run_id"):
        if not _text(record.get(key)):
            problems.append(f"MISSING_{key.upper()}")
    if not isinstance(record.get("round_id", ""), str):
        problems.append("INVALID_ROUND_ID")
    if not _positive_int(record.get("fencing_token")):
        problems.append("INVALID_FENCING_TOKEN")
    if not _positive_int(record.get("generation")):
        problems.append("INVALID_GENERATION")
    if _norm(record.get("state")) not in STATES:
        problems.append("INVALID_STATE")
    kind = record.get("timeout_kind")
    if kind is not None and _norm(kind) not in TIMEOUT_KINDS:
        problems.append("INVALID_TIMEOUT_KIND")
    if not isinstance(record.get("history"), list):
        problems.append("INVALID_HISTORY")
    if not isinstance(record.get("terminations", []), list):
        problems.append("INVALID_TERMINATIONS")
    if not problems:
        state = _norm(record.get("state"))
        history = record.get("history") or []
        if not history:
            problems.append("EMPTY_HISTORY")
        else:
            previous = None
            chain_ok = True
            for index, entry in enumerate(history):
                if not isinstance(entry, Mapping):
                    problems.append("INVALID_HISTORY_ENTRY")
                    chain_ok = False
                    break
                source = entry.get("from")
                target_state = _norm(entry.get("to"))
                if index == 0:
                    if source is not None or target_state != RUNNING:
                        problems.append("HISTORY_ORIGIN_MISMATCH")
                        chain_ok = False
                        break
                else:
                    if _norm(source) != previous:
                        problems.append("HISTORY_STATE_MISMATCH")
                        chain_ok = False
                        break
                    if target_state not in ALLOWED_TRANSITIONS.get(
                            previous, frozenset()):
                        problems.append("HISTORY_INVALID_TRANSITION")
                        chain_ok = False
                        break
                previous = target_state
            if chain_ok and previous != state:
                problems.append("HISTORY_STATE_MISMATCH")
        kind = record.get("timeout_kind")
        if state == RUNNING:
            if kind is not None:
                problems.append("UNEXPECTED_TIMEOUT_KIND")
        elif _norm(kind) not in TIMEOUT_KINDS:
            problems.append("MISSING_TIMEOUT_KIND")
        harvest = record.get("harvest")
        isolated = record.get("isolated")
        confirmed = record.get("termination_confirmed")
        writable = record.get("handle_writable")
        if record.get("verified") is True:
            problems.append("TIMEOUT_STATE_CANNOT_BE_VERIFIED")
        if state in (TIMEOUT_WITH_ARTIFACTS, TIMEOUT_NO_ARTIFACTS):
            if isolated is not True:
                problems.append("CONCLUDED_NOT_ISOLATED")
            if not (confirmed is True or writable is False):
                problems.append("ISOLATION_PROOF_MISSING")
            if record.get("requires_evidence_gate") is not True:
                problems.append("MISSING_EVIDENCE_GATE_REQUIREMENT")
            try:
                validated = validate_harvest(harvest, record=record)
                complete = bool(validated.get("complete"))
            except HarvestInvalid:
                problems.append("HARVEST_INVALID")
            else:
                if state == TIMEOUT_WITH_ARTIFACTS and not complete:
                    problems.append("ARTIFACTS_STATE_WITH_INCOMPLETE_HARVEST")
                if state == TIMEOUT_NO_ARTIFACTS and complete:
                    problems.append("NO_ARTIFACTS_STATE_WITH_COMPLETE_HARVEST")
        else:
            if isolated is True:
                problems.append("UNEXPECTED_ISOLATION")
            if harvest is not None:
                problems.append("UNEXPECTED_HARVEST")
    if problems:
        raise TimeoutRecoveryError(
            "invalid recovery record", reason_code=problems[0],
            problems=problems)
    return dict(record)


def _transition(record: Mapping[str, Any], to_state: str, *,
                now: object, reason_code: str,
                fields: Mapping[str, Any] | None = None) -> dict[str, Any]:
    validate_record(record)
    current = _norm(record["state"])
    if to_state not in ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(
            f"transition {current} -> {to_state} is not allowed",
            reason_code="INVALID_TRANSITION")
    moment = _moment(now)
    updated = copy.deepcopy(dict(record))
    if fields:
        updated.update(fields)
    updated["state"] = to_state
    updated["reason_code"] = reason_code
    updated["updated_at"] = moment
    updated["history"].append({
        "from": current, "to": to_state, "at": moment,
        "reason_code": reason_code,
    })
    return updated


def detect_timeout(record: Mapping[str, Any], *, timeout_kind: object,
                   source: object = "", claim_timeout_seconds: object = None,
                   limit_seconds: object = None,
                   now: object = None) -> dict[str, Any]:
    """``RUNNING -> TIMEOUT_DETECTED`` (duplicate same-kind detection is a no-op)."""
    validate_record(record)
    kind = _norm(timeout_kind)
    if kind not in TIMEOUT_KINDS:
        raise InvalidTimeoutKind(
            f"unknown timeout kind {timeout_kind!r}",
            reason_code="UNKNOWN_TIMEOUT_KIND")
    source_key = _norm(source)
    if source_key:
        source_kind = _SOURCE_TO_KIND.get(source_key)
        if source_kind is None:
            raise InvalidTimeoutKind(
                f"unknown timeout source {source!r}",
                reason_code="UNKNOWN_TIMEOUT_SOURCE")
        if source_kind != kind:
            raise InvalidTimeoutKind(
                f"timeout source {source!r} maps to {source_kind}, not {kind}",
                reason_code="TIMEOUT_SOURCE_MISMATCH")
    current = _norm(record["state"])
    if current == TIMEOUT_DETECTED and _norm(record.get("timeout_kind")) == kind:
        return copy.deepcopy(dict(record))
    if current != RUNNING:
        raise InvalidTransition(
            f"cannot detect timeout in state {current}",
            reason_code="INVALID_TRANSITION")
    if limit_seconds is None:
        if kind == DELIVERY_TIMEOUT:
            limit = DELIVERY_TIMEOUT_SECONDS
        elif kind == AGENT_EXECUTION_TIMEOUT:
            limit = clamp_claim_timeout(claim_timeout_seconds)
        else:
            limit = ARTIFACT_RECONCILIATION_TIMEOUT_SECONDS
    else:
        if not _positive_int(limit_seconds):
            raise TimeoutRecoveryError(
                "limit_seconds must be a positive integer",
                reason_code="INVALID_TIMEOUT_LIMIT")
        limit = int(limit_seconds)
    moment = _moment(now)
    return _transition(
        record, TIMEOUT_DETECTED, now=moment,
        reason_code=f"{kind}_DETECTED",
        fields={
            "timeout_kind": kind,
            "timeout_source": _norm(source) or None,
            "timeout_limit_seconds": limit,
            "detected_at": moment,
        })


def begin_reconciliation(record: Mapping[str, Any], *,
                         now: object = None) -> dict[str, Any]:
    """``TIMEOUT_DETECTED -> RECONCILING`` (duplicate call is a no-op)."""
    validate_record(record)
    if _norm(record["state"]) == RECONCILING:
        return copy.deepcopy(dict(record))
    moment = _moment(now)
    return _transition(
        record, RECONCILING, now=moment, reason_code="RECONCILIATION_STARTED",
        fields={"reconciling_at": moment})


def conclude_reconciliation(record: Mapping[str, Any], *,
                            termination_confirmed: object = False,
                            handle_writable: object = True,
                            harvest: Mapping[str, Any] | None = None,
                            now: object = None) -> dict[str, Any]:
    """Conclude ``RECONCILING`` into one of the three branches.

    Early harvest is only allowed when the old executor is confirmed
    terminated or its handle is judged non-writable; otherwise the attempt
    moves to ``WAITING_FOR_TERMINATION`` and a supplied harvest is rejected.
    ``TIMEOUT_WITH_ARTIFACTS`` never means verified: the record carries
    ``verified=False`` / ``requires_evidence_gate=True`` and the recovered
    artifacts must still pass the TASK-002 Evidence Gate.
    """
    validate_record(record)
    if _norm(record["state"]) != RECONCILING:
        raise InvalidTransition(
            f"cannot conclude reconciliation in state {record['state']}",
            reason_code="INVALID_TRANSITION")
    moment = _moment(now)
    confirmed = _bool(termination_confirmed)
    writable = handle_writable is not False
    isolated = confirmed or not writable
    if not isolated:
        if harvest is not None:
            raise HarvestInvalid(
                "early harvest is forbidden while the old executor may still write",
                reason_code="EARLY_HARVEST_FORBIDDEN")
        return _transition(
            record, WAITING_FOR_TERMINATION, now=moment,
            reason_code="EXECUTION_STILL_RUNNING",
            fields={
                "termination_confirmed": False,
                "handle_writable": True,
                "isolated": False,
                "isolated_reason": None,
                "concluded_at": None,
                "harvest": None,
            })
    if harvest is None:
        raise HarvestInvalid(
            "conclusion requires a harvest record",
            reason_code="HARVEST_REQUIRED")
    validated = validate_harvest(harvest, record=record)
    complete = bool(validated["complete"])
    reasons = list(validated.get("incomplete_reasons") or [])
    if complete:
        state = TIMEOUT_WITH_ARTIFACTS
        reason_code = "ARTIFACTS_COMPLETE"
    else:
        state = TIMEOUT_NO_ARTIFACTS
        reason_code = reasons[0] if reasons else "NO_COMPLETE_ARTIFACTS"
    isolated_reason = (
        "OLD_EXECUTOR_TERMINATED" if confirmed else "HANDLE_NOT_WRITABLE")
    return _transition(
        record, state, now=moment, reason_code=reason_code,
        fields={
            "termination_confirmed": confirmed,
            "handle_writable": writable,
            "isolated": True,
            "isolated_reason": isolated_reason,
            "concluded_at": moment,
            "harvest": validated,
            "verified": False,
            "requires_evidence_gate": True,
        })


def require_fencing(record: Mapping[str, Any], *,
                    now: object = None) -> dict[str, Any]:
    """``WAITING_FOR_TERMINATION -> FENCING_REQUIRED``."""
    validate_record(record)
    moment = _moment(now)
    return _transition(
        record, FENCING_REQUIRED, now=moment,
        reason_code="OLD_EXECUTOR_NOT_ISOLATED",
        fields={"concluded_at": moment, "isolated": False,
                "verified": False, "requires_evidence_gate": True})


def next_attempt_token(records: Iterable[object] = ()) -> int:
    """Smallest strictly greater fencing token for a replacement attempt."""
    highest = 0
    for item in records:
        if isinstance(item, Mapping):
            token = item.get("fencing_token")
        else:
            token = item
        if _positive_int(token):
            highest = max(highest, int(token))
    return highest + 1


def issue_replacement_fence(record: Mapping[str, Any], *,
                            fencing_token: object, generation: object = None,
                            actor: object = "system",
                            now: object = None) -> dict[str, Any]:
    """Record a strictly greater replacement fence for ``FENCING_REQUIRED``.

    The old record keeps its original token/generation; the replacement
    fence proves the old attempt was fenced before a new attempt may start.
    """
    validate_record(record)
    if _norm(record["state"]) != FENCING_REQUIRED:
        raise InvalidTransition(
            f"replacement fence requires FENCING_REQUIRED, got {record['state']}",
            reason_code="INVALID_TRANSITION")
    if not _positive_int(fencing_token):
        raise ReplacementDenied(
            "fencing_token must be a positive integer",
            reason_code="INVALID_FENCING_TOKEN")
    gen = fencing_token if generation is None else generation
    if not _positive_int(gen):
        raise ReplacementDenied(
            "generation must be a positive integer",
            reason_code="INVALID_GENERATION")
    token = int(fencing_token)
    gen = int(gen)
    existing = record.get("replacement_fence")
    if isinstance(existing, Mapping):
        if existing.get("fencing_token") == token and existing.get("generation") == gen:
            return copy.deepcopy(dict(record))
        if token < int(existing.get("fencing_token") or 0):
            raise ReplacementDenied(
                f"replacement token {token} must not fall below issued fence "
                f"{existing.get('fencing_token')}",
                reason_code="FENCING_TOKEN_NOT_MONOTONIC")
        if gen < int(existing.get("generation") or 0):
            raise ReplacementDenied(
                f"replacement generation {gen} must not fall below issued fence "
                f"{existing.get('generation')}",
                reason_code="GENERATION_NOT_MONOTONIC")
    if token <= int(record["fencing_token"]):
        raise ReplacementDenied(
            f"replacement token {token} must exceed old token "
            f"{record['fencing_token']}",
            reason_code="FENCING_TOKEN_NOT_MONOTONIC")
    if gen <= int(record["generation"]):
        raise ReplacementDenied(
            f"replacement generation {gen} must exceed old generation "
            f"{record['generation']}",
            reason_code="GENERATION_NOT_MONOTONIC")
    moment = _moment(now)
    updated = copy.deepcopy(dict(record))
    fence = {"fencing_token": token, "generation": gen, "at": moment,
             "actor": _text(actor) or "system"}
    updated["replacement_fence"] = fence
    updated.setdefault("fencing_history", []).append(fence)
    updated["reason_code"] = "REPLACEMENT_FENCE_ISSUED"
    updated["updated_at"] = moment
    return updated


def can_dispatch_replacement(record: Mapping[str, Any], *,
                             new_fencing_token: object,
                             new_generation: object = None) -> dict[str, Any]:
    """Decide whether a replacement attempt may be dispatched."""
    validate_record(record)
    state = _norm(record["state"])
    token = new_fencing_token
    gen = token if new_generation is None else new_generation

    def result(allowed: bool, reason: str) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "task_id": record["task_id"],
            "attempt_id": record["attempt_id"],
            "state": state,
            "allowed": bool(allowed),
            "reason_code": reason,
            "new_fencing_token": token,
            "new_generation": gen,
        }

    if state in (RUNNING, TIMEOUT_DETECTED, RECONCILING):
        return result(False, "RECOVERY_NOT_CONCLUDED")
    if state == WAITING_FOR_TERMINATION:
        return result(False, "OLD_EXECUTOR_NOT_ISOLATED")
    if not _positive_int(token):
        return result(False, "INVALID_FENCING_TOKEN")
    if token <= int(record["fencing_token"]):
        return result(False, "FENCING_TOKEN_NOT_ADVANCED")
    if not _positive_int(gen) or gen <= int(record["generation"]):
        return result(False, "GENERATION_NOT_ADVANCED")
    if state in (TIMEOUT_WITH_ARTIFACTS, TIMEOUT_NO_ARTIFACTS):
        if record.get("isolated") is True:
            return result(True, "OLD_EXECUTOR_TERMINATED_OR_UNWRITABLE")
        return result(False, "OLD_EXECUTOR_NOT_ISOLATED")
    if state == FENCING_REQUIRED:
        fence = record.get("replacement_fence")
        if not isinstance(fence, Mapping):
            return result(False, "FENCING_NOT_ISSUED")
        if token < int(fence.get("fencing_token") or 0):
            return result(False, "FENCING_TOKEN_BELOW_ISSUED_FENCE")
        if gen < int(fence.get("generation") or 0):
            return result(False, "GENERATION_BELOW_ISSUED_FENCE")
        return result(True, "OLD_EXECUTOR_FENCED")
    return result(False, "RECOVERY_NOT_CONCLUDED")


# --------------------------------------------------------------------------- #
# termination whitelist
# --------------------------------------------------------------------------- #
def termination_command(pid: int, *, force: bool = True) -> dict[str, Any]:
    """Explicit whitelist command shapes for managed child termination."""
    if force:
        return {
            "windows": ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
            "posix": {"signal": "SIGKILL", "process_group": int(pid)},
        }
    return {
        "windows": ["taskkill", "/PID", str(int(pid)), "/T"],
        "posix": {"signal": "SIGTERM", "process_group": int(pid)},
    }


def authorize_termination(target: Mapping[str, Any], *,
                          execution_id: object,
                          force: bool = True) -> dict[str, Any]:
    """Evaluate the timeout termination whitelist for one target process.

    Returns a decision mapping with ``allowed`` and ``reason_code``.  The
    whitelist allows only processes created by this execution whose handle is
    held by the supervisor (process handle / process group / job object),
    whose identity is verified by PID + creation time, and -- for forced tree
    kills -- only after the grace period.  Desktop/bridged clients are never
    killed (lease release + handover only); name-similarity kills are refused.
    """
    current = _text(execution_id)

    def deny(reason: str, *, action: str = "DENY",
             pid: object = None) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "allowed": False,
            "action": action,
            "reason_code": reason,
            "pid": pid if _positive_int(pid) else None,
            "force": bool(force),
            "execution_id": current,
            "whitelisted": False,
            "command": None,
        }

    if not isinstance(target, Mapping):
        return deny("INVALID_TARGET")
    pid = target.get("pid")
    if not _positive_int(pid):
        return deny("INVALID_TARGET")
    if target.get("name_similarity_only") is True:
        return deny("NAME_SIMILARITY_FORBIDDEN", pid=pid)
    if target.get("is_desktop_client") is True or target.get("bridged_lease") is True:
        return deny("DESKTOP_CLIENT_LEASE_ONLY",
                    action="RELEASE_LEASE_AND_HANDOVER", pid=pid)
    target_execution = _text(target.get("execution_id"))
    if (target.get("created_by_current_execution") is not True
            or not current or target_execution != current):
        return deny("NOT_CREATED_BY_THIS_EXECUTION", pid=pid)
    handle_source = _text(target.get("handle_source"))
    if handle_source not in HANDLE_SOURCES:
        return deny("NO_HANDLE_HELD", pid=pid)
    identity = target.get("identity_verified")
    if identity is False:
        return deny("PROCESS_IDENTITY_MISMATCH", pid=pid)
    if identity is not True:
        return deny("PROCESS_IDENTITY_UNVERIFIED", pid=pid)
    if force and target.get("grace_elapsed") is not True:
        return deny("GRACE_NOT_ELAPSED", pid=pid)
    action = "TERMINATE_PROCESS_TREE" if force else "TERMINATE_GRACEFUL"
    return {
        "schema": SCHEMA_VERSION,
        "allowed": True,
        "action": action,
        "reason_code": ("WHITELISTED_TREE_KILL_AFTER_GRACE" if force
                        else "WHITELISTED_GRACEFUL_STOP"),
        "pid": int(pid),
        "force": bool(force),
        "execution_id": current,
        "whitelisted": True,
        "handle_source": handle_source,
        "command": termination_command(int(pid), force=force),
    }


def require_termination_authorized(target: Mapping[str, Any], *,
                                   execution_id: object,
                                   force: bool = True) -> dict[str, Any]:
    """Like :func:`authorize_termination` but raises :class:`TerminationDenied`."""
    decision = authorize_termination(target, execution_id=execution_id,
                                     force=force)
    if not decision["allowed"]:
        raise TerminationDenied(
            f"termination denied: {decision['reason_code']}",
            reason_code=decision["reason_code"])
    return decision


def build_termination_record(*, target: Mapping[str, Any],
                             decision: Mapping[str, Any], at: object,
                             exit_code: object = None,
                             forced: bool = True,
                             wait_seconds: object = None,
                             error: object = "") -> dict[str, Any]:
    """Build the audit record for one authorized termination.

    Records pid, parent pid, command line, handle source, time, exit code and
    the whitelist decision that authorized it.
    """
    if not isinstance(decision, Mapping) or decision.get("allowed") is not True:
        raise TerminationDenied(
            "termination record requires an allowed whitelist decision",
            reason_code="TERMINATION_NOT_AUTHORIZED")
    if not isinstance(target, Mapping):
        raise TimeoutRecoveryError("termination target must be a mapping",
                                   reason_code="INVALID_TARGET")
    pid = target.get("pid")
    if not _positive_int(pid):
        raise TimeoutRecoveryError("target pid must be a positive integer",
                                   reason_code="INVALID_TARGET")
    ppid = target.get("ppid")
    if ppid is not None and not _is_int(ppid):
        raise TimeoutRecoveryError("target ppid must be an integer or null",
                                   reason_code="INVALID_TARGET")
    command_line = target.get("command_line", "")
    if not isinstance(command_line, str):
        raise TimeoutRecoveryError("target command_line must be a string",
                                   reason_code="INVALID_TARGET")
    handle_source = _text(target.get("handle_source"))
    if handle_source not in HANDLE_SOURCES:
        raise TimeoutRecoveryError(
            "target handle_source is not a whitelisted handle",
            reason_code="NO_HANDLE_HELD")
    if exit_code is not None and not _is_int(exit_code):
        raise TimeoutRecoveryError("exit_code must be an integer or null",
                                   reason_code="INVALID_EXIT_CODE")
    moment = _moment(at)
    record = {
        "schema": TERMINATION_SCHEMA,
        "pid": int(pid),
        "ppid": ppid,
        "command_line": command_line,
        "handle_source": handle_source,
        "execution_id": _text(target.get("execution_id")),
        "process_started_at": _text(target.get("process_started_at")),
        "at": moment,
        "exit_code": exit_code,
        "forced": bool(forced),
        "wait_seconds": (round(float(wait_seconds), 3)
                         if isinstance(wait_seconds, (int, float))
                         and not isinstance(wait_seconds, bool) else None),
        "authorized": True,
        "reason_code": str(decision.get("reason_code") or ""),
        "command": copy.deepcopy(decision.get("command")),
        "error": str(error or ""),
    }
    return validate_termination_record(record)


def validate_termination_record(record: object) -> dict[str, Any]:
    """Validate the required termination audit fields."""
    if not isinstance(record, Mapping):
        raise TimeoutRecoveryError("termination record must be a mapping",
                                   reason_code="INVALID_TERMINATION_RECORD")
    problems: list[str] = []
    if record.get("schema") != TERMINATION_SCHEMA:
        problems.append("SCHEMA_MISMATCH")
    if not _positive_int(record.get("pid")):
        problems.append("MISSING_PID")
    ppid = record.get("ppid")
    if ppid is not None and not _is_int(ppid):
        problems.append("INVALID_PPID")
    if not isinstance(record.get("command_line"), str) or not _text(
            record.get("command_line")):
        problems.append("MISSING_COMMAND_LINE")
    if _text(record.get("handle_source")) not in HANDLE_SOURCES:
        problems.append("MISSING_HANDLE_SOURCE")
    if not _text(record.get("at")):
        problems.append("MISSING_AT")
    exit_code = record.get("exit_code")
    if exit_code is not None and not _is_int(exit_code):
        problems.append("INVALID_EXIT_CODE")
    if record.get("authorized") is not True:
        problems.append("NOT_AUTHORIZED")
    if problems:
        raise TimeoutRecoveryError(
            "invalid termination record", reason_code=problems[0],
            problems=problems)
    return dict(record)


def record_termination(record: Mapping[str, Any], termination: Mapping[str, Any],
                       *, now: object = None) -> dict[str, Any]:
    """Append one validated termination audit entry to the recovery record."""
    validate_record(record)
    state = _norm(record["state"])
    if state not in (TIMEOUT_DETECTED, RECONCILING, WAITING_FOR_TERMINATION):
        raise InvalidTransition(
            f"cannot record termination in state {state}",
            reason_code="INVALID_STATE_FOR_TERMINATION")
    entry = validate_termination_record(termination)
    moment = _moment(now)
    updated = copy.deepcopy(dict(record))
    updated.setdefault("terminations", []).append(copy.deepcopy(entry))
    updated["updated_at"] = moment
    return updated


def verify_target_identity(pid: object, claimed_started_at: object) -> bool | None:
    """PID reuse guard: compare PID + creation time via process_identity."""
    if not _positive_int(pid):
        return None
    if not isinstance(claimed_started_at, str):
        return None
    return process_identity.verify_precise(int(pid), claimed_started_at)


# --------------------------------------------------------------------------- #
# harvest
# --------------------------------------------------------------------------- #
def _normalize_path(raw: object, root: Path) -> Path:
    path = Path(str(raw))
    if not path.is_absolute():
        path = root / path
    return path


def _file_stat(path: Path) -> dict[str, Any]:
    try:
        stat = path.stat()
    except OSError:
        return {"present": False, "bytes": None, "mtime_ns": None}
    return {"present": True, "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _snapshot_stats(paths: Iterable[Path]) -> dict[str, tuple]:
    snapshot: dict[str, tuple] = {}
    for path in paths:
        stat = _file_stat(path)
        snapshot[str(path)] = (stat["present"], stat["bytes"], stat["mtime_ns"])
    return snapshot


def harvest_incomplete_reasons(harvest: Mapping[str, Any]) -> list[str]:
    """Recompute why a harvest is not complete (never trusts a bool alone)."""
    reasons: list[str] = []
    if not isinstance(harvest, Mapping):
        return ["HARVEST_NOT_A_MAPPING"]
    manifest = harvest.get("manifest")
    artifacts = manifest.get("artifacts") if isinstance(manifest, Mapping) else None
    if not isinstance(manifest, Mapping) or manifest.get("complete") is not True:
        reasons.append("MANIFEST_INCOMPLETE")
    if not isinstance(artifacts, list) or not artifacts:
        reasons.append("NO_ARTIFACTS")
    verification = harvest.get("independent_verification")
    if not isinstance(verification, Mapping) or verification.get("ok") is not True:
        reasons.append("INDEPENDENT_VERIFICATION_FAILED")
    if harvest.get("files_changing") is not False:
        reasons.append("FILES_STILL_CHANGING")
    residual = harvest.get("residual_processes")
    if not isinstance(residual, list) or residual:
        reasons.append("RESIDUAL_PROCESSES")
    return reasons


def harvest_complete(harvest: Mapping[str, Any]) -> bool:
    return not harvest_incomplete_reasons(harvest)


def _harvest_problems(harvest: object, *,
                      record: Mapping[str, Any] | None = None) -> list[str]:
    problems: list[str] = []
    if not isinstance(harvest, Mapping):
        return ["HARVEST_NOT_A_MAPPING"]
    if harvest.get("schema") != HARVEST_SCHEMA:
        problems.append("SCHEMA_MISMATCH")
    for key in ("run_id", "task_id", "attempt_id"):
        if not _text(harvest.get(key)):
            problems.append(f"MISSING_{key.upper()}")
    if not isinstance(harvest.get("round_id", ""), str):
        problems.append("INVALID_ROUND_ID")
    if not _text(harvest.get("collected_at")):
        problems.append("MISSING_COLLECTED_AT")
    if not isinstance(harvest.get("files_changing"), bool):
        problems.append("INVALID_FILES_CHANGING")
    residual = harvest.get("residual_processes")
    if not isinstance(residual, list) or not all(
            isinstance(item, Mapping) for item in residual):
        problems.append("INVALID_RESIDUAL_PROCESSES")
    if not isinstance(harvest.get("workspace_diff"), Mapping):
        problems.append("INVALID_WORKSPACE_DIFF")
    if not isinstance(harvest.get("logs"), list):
        problems.append("INVALID_LOGS")
    exit_status = harvest.get("exit_status")
    if (not isinstance(exit_status, Mapping)
            or not _text(exit_status.get("state"))):
        problems.append("INVALID_EXIT_STATUS")
    manifest = harvest.get("manifest")
    if (not isinstance(manifest, Mapping)
            or not isinstance(manifest.get("artifacts"), list)
            or not isinstance(manifest.get("complete"), bool)):
        problems.append("INVALID_MANIFEST")
    verification = harvest.get("independent_verification")
    if (not isinstance(verification, Mapping)
            or not isinstance(verification.get("ok"), bool)):
        problems.append("INVALID_INDEPENDENT_VERIFICATION")
    if not isinstance(harvest.get("complete"), bool):
        problems.append("INVALID_COMPLETE_FLAG")
    if record is not None:
        for key in ("task_id", "attempt_id", "run_id"):
            if _text(harvest.get(key)) != _text(record.get(key)):
                problems.append("HARVEST_ASSOCIATION_MISMATCH")
                break
        rec_round = _text(record.get("round_id"))
        har_round = _text(harvest.get("round_id"))
        if rec_round != har_round:
            problems.append("HARVEST_ASSOCIATION_MISMATCH")
    if not problems:
        recomputed = harvest_complete(harvest)
        if recomputed != harvest.get("complete"):
            problems.append("HARVEST_COMPLETENESS_MISMATCH")
    return problems


def validate_harvest(harvest: object, *,
                     record: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Validate a harvest record, recomputing completeness (no forged bools)."""
    problems = _harvest_problems(harvest, record=record)
    if problems:
        unique = list(dict.fromkeys(problems))
        raise HarvestInvalid(
            "invalid harvest record: " + ", ".join(unique),
            reason_code=unique[0], problems=unique)
    return copy.deepcopy(dict(harvest))


def collect_workspace_diff(workspace_root: object, *,
                           runner: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Best-effort ``git status`` + ``git diff --stat`` snapshot for the workspace."""
    root = Path(workspace_root)
    run = runner or _default_git_runner
    try:
        status = run(["git", "-C", str(root), "status", "--porcelain=v1"], root)
        diff = run(["git", "-C", str(root), "diff", "--no-ext-diff", "--stat"], root)
    except Exception as exc:  # noqa: BLE001 - diff is evidence, not a gate
        return {"available": False, "reason": f"{type(exc).__name__}: {exc}",
                "changed_files": [], "diff_stat": "", "diff_sha256": None}
    status_code = getattr(status, "returncode", 1)
    diff_code = getattr(diff, "returncode", 1)
    if status_code != 0 or diff_code != 0:
        return {"available": False,
                "reason": f"git_exit_{status_code}_{diff_code}",
                "changed_files": [], "diff_stat": "", "diff_sha256": None}
    status_out = getattr(status, "stdout", "") or ""
    diff_out = getattr(diff, "stdout", "") or ""
    changed = [line[3:].strip() for line in status_out.splitlines()
               if len(line) > 3 and line[3:].strip()]
    return {
        "available": True,
        "changed_files": changed,
        "diff_stat": diff_out.strip(),
        "diff_sha256": hashlib.sha256(diff_out.encode("utf-8")).hexdigest(),
    }


def _default_git_runner(args: list[str], cwd: Path) -> Any:
    import subprocess

    return subprocess.run(args, cwd=str(cwd), capture_output=True, text=True,
                          timeout=10, check=False)


def _normalize_exit_status(exit_status: object) -> dict[str, Any]:
    if exit_status is None:
        return {"state": "TIMEOUT", "code": None, "signal": None}
    if _is_int(exit_status):
        return {"state": "EXITED", "code": int(exit_status), "signal": None}
    if isinstance(exit_status, Mapping):
        state = _text(exit_status.get("state")) or "UNKNOWN"
        code = exit_status.get("code")
        return {"state": state,
                "code": int(code) if _is_int(code) else None,
                "signal": exit_status.get("signal")}
    return {"state": "UNKNOWN", "code": None, "signal": None}


def collect_harvest(*, workspace_root: object, artifact_paths: Iterable[object] = (),
                    run_id: object, task_id: object, attempt_id: object,
                    round_id: object = "", log_paths: Iterable[object] = (),
                    exit_status: object = None,
                    residual_processes: Iterable[Mapping[str, Any]] = (),
                    workspace_diff: object = None,
                    files_changing: object = None,
                    settle_seconds: float = 0.0,
                    sleep: Callable[[float], None] = time.sleep,
                    independent_verifier: Callable[[dict], Any] | None = None,
                    git_runner: Callable[..., Any] | None = None,
                    now: object = None) -> dict[str, Any]:
    """Collect one harvest record from the workspace.

    The SHA-256 manifest is built with :mod:`artifact_manifest` and then
    re-verified in a separate pass (the "independent verification" result).
    ``files_changing`` is detected by comparing file stats before and after
    the manifest build (optionally after ``settle_seconds``); callers may
    supply an explicit bool instead.
    """
    root = Path(workspace_root)
    moment = _moment(now)
    artifacts = [_normalize_path(raw, root) for raw in artifact_paths]
    logs = [_normalize_path(raw, root) for raw in log_paths]
    watched = artifacts + logs

    before = _snapshot_stats(watched)
    if isinstance(files_changing, bool):
        changing = files_changing
    else:
        if settle_seconds and settle_seconds > 0:
            sleep(float(settle_seconds))
        changing = False

    try:
        manifest = artifact_manifest.build([str(path) for path in artifacts],
                                           root=root)
    except ValueError:
        manifest = artifact_manifest.build([str(path) for path in artifacts])

    log_rows: list[dict[str, Any]] = []
    for path in logs:
        if path.is_file():
            log_rows.append({"path": str(path), "present": True,
                             "bytes": path.stat().st_size,
                             "sha256": artifact_manifest.sha256(path)})
        else:
            log_rows.append({"path": str(path), "present": False,
                             "bytes": None, "sha256": None})

    verifier = independent_verifier or artifact_manifest.verify
    try:
        raw_verification = verifier(copy.deepcopy(manifest))
        if isinstance(raw_verification, Mapping):
            verification = copy.deepcopy(dict(raw_verification))
        else:
            verification = {"ok": False, "failures": [
                {"reason": "verifier_returned_non_mapping"}]}
    except Exception as exc:  # noqa: BLE001 - verification failure is recorded
        verification = {"ok": False, "failures": [
            {"reason": f"verifier_error:{type(exc).__name__}:{exc}"}]}
    verification.setdefault("failures", [])
    verification["ok"] = verification.get("ok") is True
    verification["checked"] = verification.get("checked", len(artifacts))
    verification["method"] = str(verification.get("method")
                                or ("artifact_manifest.verify"
                                    if independent_verifier is None
                                    else getattr(verifier, "__name__", "custom")))
    verification["at"] = moment

    if not isinstance(files_changing, bool):
        after = _snapshot_stats(watched)
        changing = after != before

    if workspace_diff is None:
        diff = collect_workspace_diff(root, runner=git_runner)
    elif isinstance(workspace_diff, Mapping):
        diff = copy.deepcopy(dict(workspace_diff))
    else:
        diff = {"available": True, "diff": str(workspace_diff),
                "changed_files": [], "diff_stat": "", "diff_sha256": None}

    residual = [copy.deepcopy(dict(item)) for item in residual_processes]
    harvest: dict[str, Any] = {
        "schema": HARVEST_SCHEMA,
        "run_id": _text(run_id),
        "task_id": _text(task_id),
        "round_id": _text(round_id),
        "attempt_id": _text(attempt_id),
        "collected_at": moment,
        "workspace_root": str(root),
        "files_changing": bool(changing),
        "residual_processes": residual,
        "workspace_diff": diff,
        "logs": log_rows,
        "exit_status": _normalize_exit_status(exit_status),
        "manifest": manifest,
        "independent_verification": verification,
        "recovered_artifacts_are_not_success": True,
    }
    harvest["incomplete_reasons"] = harvest_incomplete_reasons(harvest)
    harvest["complete"] = not harvest["incomplete_reasons"]
    return harvest


# --------------------------------------------------------------------------- #
# recovered result gating (Evidence Gate + Claim Gate composition)
# --------------------------------------------------------------------------- #
def idempotency_key(*, task_id: object, attempt_id: object, action: object,
                    round_id: object = "", run_id: object = "",
                    target: object = "") -> str:
    """Deterministic action-ledger idempotency key for one recovery side effect.

    External side effects are not exactly-once: a timeout may have happened
    after the effect.  Callers record retried/cleanup actions under this key
    so a duplicate action can be recognised instead of re-executed.
    """
    task = _text(task_id)
    attempt = _text(attempt_id)
    verb = _text(action)
    if not task or not attempt or not verb:
        raise TimeoutRecoveryError(
            "task_id, attempt_id and action are required for an idempotency key",
            reason_code="MISSING_IDEMPOTENCY_FIELDS")
    payload = {
        "task_id": task,
        "round_id": _text(round_id),
        "attempt_id": attempt,
        "run_id": _text(run_id),
        "action": verb,
        "target": _text(target),
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":")).encode("utf-8")).hexdigest()[:24]
    return f"{verb}:{digest}"


def _gate_association_mismatch(record: Mapping[str, Any],
                               gate: Mapping[str, Any]) -> str:
    for key in ("task_id", "attempt_id", "run_id"):
        value = _text(gate.get(key))
        if value and value != _text(record.get(key)):
            return f"GATE_{key.upper()}_MISMATCH"
    round_value = _text(gate.get("round_id"))
    if round_value and round_value != _text(record.get("round_id")):
        return "GATE_ROUND_ID_MISMATCH"
    ref = gate.get("evidence_ref")
    if isinstance(ref, Mapping):
        ref_run = _text(ref.get("run_id"))
        if ref_run and ref_run != _text(record.get("run_id")):
            return "GATE_EVIDENCE_REF_RUN_MISMATCH"
        ref_task = _text(ref.get("task_id"))
        if ref_task and ref_task != _text(record.get("task_id")):
            return "GATE_EVIDENCE_REF_TASK_MISMATCH"
        ref_attempt = _text(ref.get("attempt_id"))
        if ref_attempt and ref_attempt != _text(record.get("attempt_id")):
            return "GATE_EVIDENCE_REF_ATTEMPT_MISMATCH"
    return ""


def evaluate_recovered_result(record: Mapping[str, Any], *,
                              evidence_gate: Mapping[str, Any] | None = None,
                              claim: Mapping[str, Any] | None = None,
                              execution: Mapping[str, Any] | None = None,
                              subject: Mapping[str, Any] | None = None
                              ) -> dict[str, Any]:
    """Grade a recovered result; ``TIMEOUT_WITH_ARTIFACTS`` is never success.

    * ``TIMEOUT_NO_ARTIFACTS`` / non-terminal records are not eligible.
    * Without a persisted TASK-002 Evidence Gate record the result is
      ``PENDING_EVIDENCE_GATE`` (``verified=False``).
    * An untrusted gate (not ``VALID`` or legacy-tagged) is ``REJECTED``.
    * A valid gate still leaves the result ``EVIDENCE_VALID_PENDING_CLAIM``
      until a formal success claim is evaluated by the Claim Gate against the
      real execution facts; only a consistent success claim yields
      ``VERIFIED``.  A timeout execution state contradicts a success claim.
    """
    try:
        validate_record(record)
    except TimeoutRecoveryError as exc:
        safe = record if isinstance(record, Mapping) else {}
        reason = ("HARVEST_INVALID" if "HARVEST_INVALID" in exc.problems
                  else "INVALID_RECORD")
        return {
            "schema": SCHEMA_VERSION,
            "task_id": _text(safe.get("task_id")),
            "round_id": _text(safe.get("round_id")),
            "attempt_id": _text(safe.get("attempt_id")),
            "run_id": _text(safe.get("run_id")),
            "timeout_kind": safe.get("timeout_kind"),
            "state": _norm(safe.get("state")),
            "recovered_artifacts_are_not_success": True,
            "side_effect_semantics": SIDE_EFFECT_SEMANTICS,
            "eligible": False,
            "verified": False,
            "status": "REJECTED",
            "reason_code": reason,
            "problems": list(exc.problems),
        }
    state = _norm(record["state"])
    base = {
        "schema": SCHEMA_VERSION,
        "task_id": record["task_id"],
        "round_id": record.get("round_id") or "",
        "attempt_id": record["attempt_id"],
        "run_id": record["run_id"],
        "timeout_kind": record.get("timeout_kind"),
        "state": state,
        "recovered_artifacts_are_not_success": True,
        "side_effect_semantics": SIDE_EFFECT_SEMANTICS,
    }

    def outcome(*, eligible: bool, verified: bool, status: str,
                reason_code: str, **extra: Any) -> dict[str, Any]:
        return {**base, "eligible": bool(eligible), "verified": bool(verified),
                "status": status, "reason_code": reason_code, **extra}

    if state != TIMEOUT_WITH_ARTIFACTS:
        reason = ("NO_COMPLETE_ARTIFACTS" if state == TIMEOUT_NO_ARTIFACTS
                  else "RECOVERY_NOT_CONCLUDED_WITH_ARTIFACTS")
        return outcome(eligible=False, verified=False, status="NOT_RECOVERABLE",
                       reason_code=reason)
    try:
        validate_harvest(record.get("harvest"), record=record)
    except HarvestInvalid as exc:
        return outcome(eligible=False, verified=False, status="REJECTED",
                       reason_code="HARVEST_INVALID",
                       problems=list(exc.problems))
    if subject is not None:
        if not isinstance(subject, Mapping):
            return outcome(eligible=False, verified=False, status="REJECTED",
                           reason_code="RESULT_ASSOCIATION_MISMATCH")
        for key in ("task_id", "attempt_id", "run_id"):
            if _text(subject.get(key)) != _text(record.get(key)):
                return outcome(eligible=False, verified=False, status="REJECTED",
                               reason_code="RESULT_ASSOCIATION_MISMATCH")
        rec_round = _text(record.get("round_id"))
        sub_round = _text(subject.get("round_id"))
        if rec_round != sub_round:
            return outcome(eligible=False, verified=False, status="REJECTED",
                           reason_code="RESULT_ASSOCIATION_MISMATCH")
    if evidence_gate is None:
        return outcome(eligible=True, verified=False,
                       status="PENDING_EVIDENCE_GATE",
                       reason_code="EVIDENCE_GATE_REQUIRED")
    if not isinstance(evidence_gate, Mapping):
        return outcome(eligible=False, verified=False, status="REJECTED",
                       reason_code="EVIDENCE_GATE_NOT_VALID",
                       evidence_status=None)
    gate_status = _text(evidence_gate.get("status")).upper() or None
    if not convergence_gate.evidence_gate_trusted(evidence_gate):
        return outcome(eligible=False, verified=False, status="REJECTED",
                       reason_code="EVIDENCE_GATE_NOT_VALID",
                       evidence_status=gate_status)
    mismatch = _gate_association_mismatch(record, evidence_gate)
    if mismatch:
        return outcome(eligible=False, verified=False, status="REJECTED",
                       reason_code="RESULT_ASSOCIATION_MISMATCH",
                       evidence_status=gate_status, detail=mismatch)
    if claim is None:
        return outcome(eligible=True, verified=False,
                       status="EVIDENCE_VALID_PENDING_CLAIM",
                       reason_code="RECOVERED_ARTIFACTS_EVIDENCE_VALID_PENDING_CLAIM",
                       evidence_status=gate_status)
    if not isinstance(claim, Mapping) or not isinstance(execution, Mapping):
        raise TimeoutRecoveryError(
            "claim and execution mappings are required to evaluate a claim",
            reason_code="EXECUTION_REQUIRED_FOR_CLAIM")
    record_task = _text(record.get("task_id"))
    claim_task = _text(claim.get("task_id"))
    if claim_task and claim_task != record_task:
        return outcome(eligible=False, verified=False, status="REJECTED",
                       reason_code="RESULT_ASSOCIATION_MISMATCH",
                       evidence_status=gate_status,
                       detail="CLAIM_TASK_MISMATCH")
    execution_task = _text(execution.get("task_id"))
    if execution_task and execution_task != record_task:
        return outcome(eligible=False, verified=False, status="REJECTED",
                       reason_code="RESULT_ASSOCIATION_MISMATCH",
                       evidence_status=gate_status,
                       detail="EXECUTION_TASK_MISMATCH")
    verdict = convergence_gate.evaluate_claim(
        claim, execution, evidence_gate,
        expected_attempt_id=record["attempt_id"],
        expected_run_id=record["run_id"])
    if not verdict.get("claimed_success"):
        return outcome(eligible=True, verified=False,
                       status="NOT_A_SUCCESS_CLAIM",
                       reason_code="NOT_A_SUCCESS_CLAIM",
                       evidence_status=gate_status, claim_verdict=verdict)
    if verdict.get("verdict") != convergence_gate.CLAIM_CONSISTENT:
        return outcome(eligible=False, verified=False,
                       status="CLAIM_CONTRADICTED",
                       reason_code="CLAIM_GATE_NOT_CONSISTENT",
                       evidence_status=gate_status, claim_verdict=verdict)
    return outcome(eligible=True, verified=True, status="VERIFIED",
                   reason_code="RECOVERED_ARTIFACTS_VERIFIED",
                   evidence_status=gate_status, claim_verdict=verdict)


# --------------------------------------------------------------------------- #
# fenced persistence
# --------------------------------------------------------------------------- #
def recovery_dir(root: object) -> Path:
    return Path(root) / "recovery"


def _safe_name(value: object, fallback: str = "unknown") -> str:
    raw = _text(value)
    cleaned = "".join(ch if (ch.isalnum() or ch in "._-") else "_"
                      for ch in raw)[:100]
    if not cleaned:
        return fallback
    if cleaned != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        return f"{cleaned}-{digest}"
    return cleaned


def record_path(root: object, *, task_id: object, attempt_id: object) -> Path:
    return recovery_dir(root) / _safe_name(task_id) / f"{_safe_name(attempt_id)}.json"


def audit_log_path(root: object) -> Path:
    return recovery_dir(root) / "audit.jsonl"


def append_audit(root: object, record: Mapping[str, Any]) -> None:
    path = audit_log_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(record), ensure_ascii=False,
                                    sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        pass


def read_audit(root: object) -> list[dict[str, Any]]:
    path = audit_log_path(root)
    rows: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _fence_mismatch(record: Mapping[str, Any],
                    fence: state_store.ExecutionFenceContext) -> str:
    if fence.task_id != _text(record.get("task_id")):
        return "FENCE_TASK_MISMATCH"
    if fence.attempt_id != _text(record.get("attempt_id")):
        return "FENCE_ATTEMPT_MISMATCH"
    if fence.run_id != _text(record.get("run_id")):
        return "FENCE_RUN_MISMATCH"
    if fence.fencing_token != int(record.get("fencing_token") or 0):
        return "FENCE_TOKEN_MISMATCH"
    return ""


def _rejected_audit(*, tag: str, mode: str, domain: str, path: Path,
                    fence: state_store.ExecutionFenceContext | None,
                    detail: str) -> dict[str, Any]:
    return {
        "at": _moment(),
        "event": "state_write",
        "audit_tag": tag,
        "written": False,
        "mode": mode,
        "domain": domain,
        "path": str(path),
        "fence": fence.as_dict() if fence is not None else None,
        "detail": detail,
    }


def require_cleanup_fence(fence: state_store.ExecutionFenceContext, *,
                          root: object,
                          ledger_root: object = None,
                          snapshot_provider: Callable[[Path], object] | None = None,
                          audit_sink: Callable[[dict[str, Any]], Any] | None = None
                          ) -> dict[str, Any]:
    """Verify a fencing token in enforced mode before any timeout cleanup write.

    Raises :class:`state_store.StaleFencingToken`,
    :class:`state_store.StaleExecutionFence` or
    :class:`state_store.FenceUnverifiable`; stale/unverifiable attempts are
    audited through *audit_sink* (default: ``recovery/audit.jsonl``).
    """
    sink = audit_sink if audit_sink is not None else (
        lambda record: append_audit(root, record))
    tag, verified = state_store.evaluate_fence(
        fence, root=root, mode="enforced", ledger_root=ledger_root,
        snapshot_provider=snapshot_provider, audit_sink=sink,
        domain="timeout_recovery")
    return {
        "schema": SCHEMA_VERSION,
        "audit_tag": tag,
        "fence_checked": bool(verified),
        "fence": fence.as_dict() if fence is not None else None,
    }


def write_record(root: object, record: Mapping[str, Any], *,
                 fence: state_store.ExecutionFenceContext,
                 ledger_root: object = None,
                 snapshot_provider: Callable[[Path], object] | None = None,
                 audit_sink: Callable[[dict[str, Any]], Any] | None = None
                 ) -> dict[str, Any]:
    """Persist a recovery record through the fenced state-store write path.

    The fence must match the record's task/attempt/run/token.  The write goes
    through :func:`state_store.write_json_state` under the shared state lock
    with the advisory fence pre-check **in enforced mode** (no compat bypass
    for cleanup writes); the ledger remains authoritative.  Old-token writes
    are rejected and audited (``written=False``).
    """
    validate_record(record)
    target = record_path(root, task_id=record["task_id"],
                         attempt_id=record["attempt_id"])
    sink = audit_sink if audit_sink is not None else (
        lambda row: append_audit(root, row))
    if not isinstance(fence, state_store.ExecutionFenceContext):
        error = state_store.StaleExecutionFence(
            "recovery writes require an ExecutionFenceContext")
        sink(_rejected_audit(tag=error.code.lower(), mode="enforced",
                             domain="timeout_recovery", path=target,
                             fence=None, detail=str(error)))
        raise error
    mismatch = _fence_mismatch(record, fence)
    if mismatch:
        error = state_store.StaleFencingToken(
            f"fence does not match recovery record: {mismatch}")
        sink(_rejected_audit(tag=error.code.lower(), mode="enforced",
                             domain="timeout_recovery", path=target,
                             fence=fence, detail=str(error)))
        raise error
    result = state_store.write_json_state(
        target, copy.deepcopy(dict(record)), root=root, domain="state",
        fence=fence, mode="enforced", ledger_root=ledger_root,
        snapshot_provider=snapshot_provider, audit_sink=sink)
    return {
        "schema": SCHEMA_VERSION,
        "path": str(result.path),
        "written": bool(result.written),
        "audit_tag": result.audit_tag,
        "attempts": int(result.attempts),
        "fence_checked": bool(result.fence_checked),
    }


def read_record(root: object, *, task_id: object,
                attempt_id: object) -> dict[str, Any] | None:
    path = record_path(root, task_id=task_id, attempt_id=attempt_id)
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    return row if isinstance(row, dict) else None


def list_records(root: object, *, task_id: object = "") -> list[dict[str, Any]]:
    base = recovery_dir(root)
    if _text(task_id):
        directory = base / _safe_name(task_id)
        files = sorted(directory.glob("*.json")) if directory.is_dir() else []
    else:
        files = sorted(base.glob("*/*.json")) if base.is_dir() else []
    rows: list[dict[str, Any]] = []
    for path in files:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            continue
        if isinstance(row, dict) and row.get("schema") == SCHEMA_VERSION:
            rows.append(row)
    return rows
