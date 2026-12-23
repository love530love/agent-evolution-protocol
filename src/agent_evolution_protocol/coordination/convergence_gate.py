"""Claim Gate and Convergence Gate policy (TASK-003A, v0.7.26).

Pure-new-module first stage of TASK-003.  It answers two questions that the
TASK-002 Evidence Gate deliberately does not answer:

* **Claim Gate** -- is a formal success claim consistent with the real
  execution record (exit status, failure records, attempt/run identity) and
  with the *already persisted* Evidence Gate conclusion?  It never re-runs
  manifest validation and never trusts a caller boolean.
* **Convergence Gate** -- has the current task round reached its terminal
  ``CONVERGED_DONE`` state, may a verified result still derive a new
  ``CATFISH_CHALLENGE``, and how are ``--force-round`` and human overrides
  recorded without rewriting old-round evidence?

Verdicts (fixed enums):

* Claim: ``CONSISTENT`` / ``CONTRADICTED`` / ``INCOMPLETE`` / ``UNKNOWN``.
  ``UNKNOWN`` never becomes success.
* Convergence: ``NEEDS_CHALLENGE`` / ``CONVERGED_DONE``.
* Legacy events (``audit_tag=legacy_unverified`` / ``legacy_exempt``) are
  never trusted as execution evidence, never upgraded to ``VERIFIED`` and
  never satisfy the convergence criteria.

Pure: no filesystem, no network, no clock (callers pass timestamps).  Runtime
wiring into ``evolution_loop`` and the CLI is TASK-003B.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import hashlib
import json
import re
from typing import Any

from .foundation.errors import AEPError

__all__ = [
    "SCHEMA_VERSION",
    "LEGACY_AUDIT_TAG",
    "CLAIM_CONSISTENT",
    "CLAIM_CONTRADICTED",
    "CLAIM_INCOMPLETE",
    "CLAIM_UNKNOWN",
    "CLAIM_VERDICTS",
    "CONVERGED_DONE",
    "NEEDS_CHALLENGE",
    "ROUND_STATUSES",
    "CHALLENGE_VERIFIED",
    "ConvergenceGateError",
    "ClaimGateError",
    "ConvergenceGateRejected",
    "OverrideRejected",
    "ForceRoundRejected",
    "evidence_gate_trusted",
    "evaluate_claim",
    "evaluate_convergence",
    "should_derive_challenge",
    "next_round_id",
    "force_round",
    "validate_override",
    "apply_override",
]

#: Independent schema tag for records produced by this module.
SCHEMA_VERSION = "aep-convergence-gate-v1"

#: Audit tag TASK-002 attaches to legacy events kept for compatibility only.
LEGACY_AUDIT_TAG = "legacy_unverified"

# ---- Claim verdicts (fixed enum, never extended ad hoc) --------------------
CLAIM_CONSISTENT = "CONSISTENT"
CLAIM_CONTRADICTED = "CONTRADICTED"
CLAIM_INCOMPLETE = "INCOMPLETE"
CLAIM_UNKNOWN = "UNKNOWN"
CLAIM_VERDICTS = frozenset({
    CLAIM_CONSISTENT, CLAIM_CONTRADICTED, CLAIM_INCOMPLETE, CLAIM_UNKNOWN,
})

# ---- Evidence Gate statuses consumed from TASK-002 -------------------------
_EVIDENCE_VALID = "VALID"
_EVIDENCE_MISSING = "MISSING"
_EVIDENCE_INVALID = "INVALID"
_EVIDENCE_INDEPENDENCE_VIOLATION = "INDEPENDENCE_VIOLATION"
_EVIDENCE_UNKNOWN = "UNKNOWN"

#: Execution states that contradict a success claim (spec §5.1).
_CONFLICTING_EXECUTION_STATES = frozenset({
    "RUNNING", "TIMEOUT", "FAILED", "CANCELLED", "KILLED", "FENCED",
})

# ---- Convergence statuses --------------------------------------------------
CONVERGED_DONE = "CONVERGED_DONE"
NEEDS_CHALLENGE = "NEEDS_CHALLENGE"
ROUND_STATUSES = frozenset({"OPEN", NEEDS_CHALLENGE, CONVERGED_DONE})

#: A challenge only counts toward convergence when verified.
CHALLENGE_VERIFIED = "VERIFIED"

#: Override targets that would forge a machine verification result.  A human
#: risk acceptance is recorded as ``HUMAN_EXCEPTION`` instead.
_FORGED_VERIFICATION_TARGETS = frozenset({
    "VERIFIED", "VALID", "EVIDENCE_VALID",
})

#: Override targets that would forge the terminal convergence state.
_FORGED_CONVERGENCE_TARGETS = frozenset({CONVERGED_DONE})

_ROUND_ID_RE = re.compile(r"(?:^|[-_])R?(\d+)$", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #
class ConvergenceGateError(AEPError):
    """Base error for Claim/Convergence gate policy misuse."""

    code = "CONVERGENCE_GATE_ERROR"


class ClaimGateError(ConvergenceGateError):
    """Claim Gate received a non-mapping claim or execution record."""

    code = "CLAIM_GATE_ERROR"


class ConvergenceGateRejected(ConvergenceGateError):
    """A force-round or override request violated the gate contract."""

    code = "CONVERGENCE_GATE_REJECTED"

    def __init__(self, message: str, *, reason_code: str = "CONVERGENCE_GATE_REJECTED"):
        super().__init__(f"{reason_code}: {message}")
        self.message = message
        self.reason_code = reason_code


class OverrideRejected(ConvergenceGateRejected):
    """An override record was incomplete or tried to forge verification."""

    code = "OVERRIDE_REJECTED"


class ForceRoundRejected(ConvergenceGateRejected):
    """A ``--force-round`` request lacked actor/reason/timestamp or collided."""

    code = "FORCE_ROUND_REJECTED"


# --------------------------------------------------------------------------- #
# small pure helpers
# --------------------------------------------------------------------------- #
def _text(value: object) -> str:
    return str(value or "").strip()


def _norm(value: object) -> str:
    return str(value or "").strip().upper()


def _token_claims(value: object, targets: frozenset[str]) -> str:
    """Return the forged status token claimed by ``value`` (or ``""``).

    Exact matches and token-delimited spellings such as ``"status=VERIFIED"``
    or ``"VERIFIED / HUMAN_EXCEPTION"`` are both detected.
    """
    norm = _norm(value)
    if not norm:
        return ""
    if norm in targets:
        return norm
    for token in re.split(r"[^A-Z0-9_]+", norm):
        if token and token in targets:
            return token
    return ""


def _flag(value: object) -> bool:
    """Strict-ish boolean coercion: the string ``"false"`` is False.

    JSON booleans are ``bool``; ``0``/``1`` and common string spellings are
    accepted, but a non-empty string never silently becomes truthy.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value) if value is not None else False


def _clean_list(values: object) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    return [str(item) for item in values if str(item or "").strip()]


def _is_legacy(record: Mapping[str, Any] | None) -> bool:
    if not isinstance(record, Mapping):
        return False
    if _flag(record.get("legacy_exempt")):
        return True
    return _text(record.get("audit_tag")).lower() == LEGACY_AUDIT_TAG


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Claim Gate
# --------------------------------------------------------------------------- #
def evidence_gate_trusted(gate: Mapping[str, Any] | None) -> bool:
    """True only for a persisted TASK-002 conclusion usable as evidence.

    ``VALID`` without ``legacy_exempt`` / ``legacy_unverified`` is the only
    trusted shape.  ``UNKNOWN``, ``MISSING``, ``INVALID``,
    ``INDEPENDENCE_VIOLATION`` and every legacy-tagged record are not trusted.
    """
    if not isinstance(gate, Mapping):
        return False
    if _norm(gate.get("status")) != _EVIDENCE_VALID:
        return False
    return not _is_legacy(gate)


def _claim_result(*, task_id: str, agent: str, claimed_success: bool,
                  verdict: str, reason_code: str, conflicts: list[str],
                  missing: list[str], execution_state: str | None,
                  exit_code: int | None, evidence_status: str | None,
                  legacy: bool) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "gate": "claim",
        "task_id": task_id,
        "agent": agent,
        "verdict": verdict,
        "reason_code": reason_code,
        "conflicts": list(conflicts),
        "missing": list(missing),
        "claimed_success": bool(claimed_success),
        "execution_state": execution_state or None,
        "exit_code": exit_code,
        "evidence_status": evidence_status or None,
        "evidence_trusted": bool(
            not legacy and evidence_status == _EVIDENCE_VALID),
        "legacy_unverified": bool(legacy),
        "accepted": verdict == CLAIM_CONSISTENT,
    }


def evaluate_claim(claim: Mapping[str, Any],
                   execution: Mapping[str, Any],
                   evidence_gate: Mapping[str, Any] | None = None, *,
                   expected_attempt_id: object = None,
                   expected_run_id: object = None) -> dict[str, Any]:
    """Evaluate a formal result claim against execution facts + gate result.

    ``claim`` keys: ``task_id``, ``agent``, ``claimed_success`` (bool),
    ``attempt_id``, ``run_id``.

    ``execution`` keys: ``task_id``, ``agent``, ``attempt_id``, ``run_id``,
    ``state`` (e.g. ``SUCCEEDED`` / ``RUNNING`` / ``TIMEOUT`` / ``FAILED``),
    ``exit_code`` (int or None), ``failure_records`` (list, optional),
    ``adapter_reliable`` (bool, default True), ``structured_outcome``
    (``success`` / ``failure`` / None).

    ``evidence_gate`` is the **persisted** TASK-002 gate record; this function
    consumes it and never re-validates manifests.
    """
    if not isinstance(claim, Mapping) or not isinstance(execution, Mapping):
        raise ClaimGateError("claim and execution must be mappings")

    task_id = _text(claim.get("task_id") or execution.get("task_id"))
    agent = _text(claim.get("agent") or execution.get("agent")).lower()
    claimed_success = _flag(claim.get("claimed_success"))
    gate = evidence_gate if isinstance(evidence_gate, Mapping) else None
    gate_status = _norm(gate.get("status")) if gate is not None else ""
    legacy = _is_legacy(gate)

    if not claimed_success:
        return _claim_result(
            task_id=task_id, agent=agent, claimed_success=False,
            verdict=CLAIM_CONSISTENT, reason_code="NOT_A_SUCCESS_CLAIM",
            conflicts=[], missing=[], execution_state=None, exit_code=None,
            evidence_status=gate_status, legacy=legacy)

    conflicts: list[str] = []
    missing: list[str] = []

    state = _norm(execution.get("state"))
    if state in _CONFLICTING_EXECUTION_STATES:
        conflicts.append("EXECUTION_STATE_CONFLICT")

    raw_exit = execution.get("exit_code")
    exit_code: int | None = None
    if raw_exit is not None:
        if isinstance(raw_exit, bool) or not isinstance(raw_exit, int):
            missing.append("INVALID_EXIT_CODE")
        else:
            exit_code = raw_exit
            if exit_code != 0:
                conflicts.append("NONZERO_EXIT_CODE")

    failure_records = execution.get("failure_records")
    if isinstance(failure_records, (list, tuple)):
        failure_count = len(failure_records)
    elif isinstance(failure_records, Mapping):
        failure_count = len(failure_records)
    elif isinstance(failure_records, str):
        failure_count = 1 if failure_records.strip() else 0
    elif failure_records is None:
        failure_count = 0
    else:
        failure_count = 1 if failure_records else 0
    if failure_count > 0:
        conflicts.append("FAILURE_RECORDED")

    structured = _text(execution.get("structured_outcome")).lower()
    if structured == "failure":
        conflicts.append("STRUCTURED_OUTCOME_FAILURE")

    # Identity alignment: every non-empty value among claim/execution/expected
    # must agree.  A mismatch means the claim points at another execution.
    claim_attempt = _text(claim.get("attempt_id"))
    exec_attempt = _text(execution.get("attempt_id"))
    expected_attempt = _text(expected_attempt_id)
    attempts = {item for item in (claim_attempt, exec_attempt,
                                  expected_attempt) if item}
    if len(attempts) > 1:
        conflicts.append("ATTEMPT_MISMATCH")

    claim_run = _text(claim.get("run_id"))
    exec_run = _text(execution.get("run_id"))
    expected_run = _text(expected_run_id)
    runs = {item for item in (claim_run, exec_run, expected_run) if item}
    if len(runs) > 1:
        conflicts.append("RUN_ID_MISMATCH")

    if gate_status == _EVIDENCE_INVALID:
        conflicts.append("EVIDENCE_INVALID")
    elif gate_status == _EVIDENCE_INDEPENDENCE_VIOLATION:
        conflicts.append("EVIDENCE_INDEPENDENCE_VIOLATION")

    if conflicts:
        return _claim_result(
            task_id=task_id, agent=agent, claimed_success=True,
            verdict=CLAIM_CONTRADICTED, reason_code=conflicts[0],
            conflicts=conflicts, missing=missing, execution_state=state,
            exit_code=exit_code, evidence_status=gate_status, legacy=legacy)

    # Legacy records are preserved for compatibility, never promoted.
    if legacy:
        return _claim_result(
            task_id=task_id, agent=agent, claimed_success=True,
            verdict=CLAIM_UNKNOWN, reason_code="LEGACY_UNVERIFIED",
            conflicts=[], missing=[], execution_state=state,
            exit_code=exit_code, evidence_status=gate_status, legacy=True)

    if not claim_attempt or not exec_attempt:
        missing.append("MISSING_ATTEMPT_ID")
    if not claim_run or not exec_run:
        missing.append("MISSING_RUN_ID")
    if exit_code is None and structured not in ("success", "failure") \
            and "INVALID_EXIT_CODE" not in missing:
        missing.append("MISSING_EXIT_STATUS")
    if gate is None:
        missing.append("MISSING_EVIDENCE_GATE")
    elif gate_status == _EVIDENCE_MISSING:
        missing.append("EVIDENCE_MISSING")

    if missing:
        return _claim_result(
            task_id=task_id, agent=agent, claimed_success=True,
            verdict=CLAIM_INCOMPLETE, reason_code=missing[0],
            conflicts=[], missing=missing, execution_state=state,
            exit_code=exit_code, evidence_status=gate_status, legacy=False)

    if gate_status == _EVIDENCE_UNKNOWN:
        return _claim_result(
            task_id=task_id, agent=agent, claimed_success=True,
            verdict=CLAIM_UNKNOWN, reason_code="EVIDENCE_UNKNOWN",
            conflicts=[], missing=[], execution_state=state,
            exit_code=exit_code, evidence_status=gate_status, legacy=False)

    adapter_reliable = execution.get("adapter_reliable")
    if adapter_reliable is not None and not _flag(adapter_reliable) \
            and structured != "success":
        return _claim_result(
            task_id=task_id, agent=agent, claimed_success=True,
            verdict=CLAIM_UNKNOWN, reason_code="ADAPTER_UNRELIABLE",
            conflicts=[], missing=[], execution_state=state,
            exit_code=exit_code, evidence_status=gate_status, legacy=False)

    if not evidence_gate_trusted(gate):
        return _claim_result(
            task_id=task_id, agent=agent, claimed_success=True,
            verdict=CLAIM_UNKNOWN, reason_code="EVIDENCE_UNTRUSTED",
            conflicts=[], missing=[], execution_state=state,
            exit_code=exit_code, evidence_status=gate_status, legacy=legacy)

    return _claim_result(
        task_id=task_id, agent=agent, claimed_success=True,
        verdict=CLAIM_CONSISTENT, reason_code="CLAIM_CONSISTENT",
        conflicts=[], missing=[], execution_state=state, exit_code=exit_code,
        evidence_status=gate_status, legacy=False)


# --------------------------------------------------------------------------- #
# Convergence Gate
# --------------------------------------------------------------------------- #
def _convergence_result(*, task_id: str, round_id: str, status: str,
                        reason_code: str, target_met: bool,
                        auto_evolution: bool, independence_violation: bool,
                        blockers: list[str], challenge_status: str | None,
                        legacy: bool) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "gate": "convergence",
        "task_id": task_id,
        "round_id": round_id,
        "status": status,
        "reason_code": reason_code,
        "converged": status == CONVERGED_DONE,
        "auto_evolution": bool(auto_evolution),
        "target_met": bool(target_met),
        "independence_violation": bool(independence_violation),
        "blockers": list(blockers),
        "challenge_status": challenge_status or None,
        "legacy_unverified": bool(legacy),
    }


def evaluate_convergence(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Decide whether the round is ``CONVERGED_DONE`` or ``NEEDS_CHALLENGE``.

    ``snapshot`` keys: ``task_id``, ``round_id``, ``status`` (current round
    status), ``target_met`` (bool), ``latest_challenge`` (mapping with
    ``round_id``, ``status``, ``heterogeneous``, ``blocking``, ``audit_tag`` /
    ``legacy_exempt`` or None), ``blockers`` (sequence), and
    ``independence_violation`` (bool).

    ``VERIFIED`` is not ``CONVERGED_DONE``: convergence additionally needs
    ``target_met``, a heterogeneous verified challenge from this round, no
    unresolved blockers and no independence violation.  An already converged
    round is sticky: late events never reopen it.
    """
    if not isinstance(snapshot, Mapping):
        raise ConvergenceGateError("convergence snapshot must be a mapping")

    task_id = _text(snapshot.get("task_id"))
    round_id = _text(snapshot.get("round_id"))
    current = _norm(snapshot.get("status"))
    target_met = _flag(snapshot.get("target_met"))
    independence = _flag(snapshot.get("independence_violation"))
    blockers = _clean_list(snapshot.get("blockers"))
    challenge = snapshot.get("latest_challenge")
    challenge = challenge if isinstance(challenge, Mapping) else {}
    challenge_status = _norm(challenge.get("status"))
    legacy = _is_legacy(challenge)

    if current == CONVERGED_DONE:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=CONVERGED_DONE,
            reason_code="ALREADY_CONVERGED", target_met=target_met,
            auto_evolution=False, independence_violation=independence,
            blockers=blockers, challenge_status=challenge_status,
            legacy=legacy)

    if independence:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="INDEPENDENCE_VIOLATION", target_met=target_met,
            auto_evolution=False, independence_violation=True,
            blockers=blockers, challenge_status=challenge_status,
            legacy=legacy)

    if not target_met:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="TARGET_NOT_MET", target_met=False,
            auto_evolution=True, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=legacy)

    if blockers:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="UNRESOLVED_BLOCKERS", target_met=True,
            auto_evolution=False, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=legacy)

    if legacy:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="LEGACY_UNVERIFIED_NOT_TRUSTED", target_met=True,
            auto_evolution=False, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=True)

    if not challenge or not challenge_status:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="NO_CHALLENGE_RESULT", target_met=True,
            auto_evolution=True, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=False)

    if not round_id:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="MISSING_ROUND_ID", target_met=True,
            auto_evolution=False, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=False)

    challenge_round = _text(challenge.get("round_id"))
    if not challenge_round:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="CHALLENGE_ROUND_UNKNOWN", target_met=True,
            auto_evolution=False, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=False)
    if challenge_round != round_id:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="CHALLENGE_FROM_OTHER_ROUND", target_met=True,
            auto_evolution=True, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=legacy)

    if challenge_status != CHALLENGE_VERIFIED:
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="CHALLENGE_NOT_VERIFIED", target_met=True,
            auto_evolution=True, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=False)

    if not _flag(challenge.get("heterogeneous")):
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="CHALLENGE_NOT_HETEROGENEOUS", target_met=True,
            auto_evolution=True, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=False)

    if _flag(challenge.get("blocking")):
        return _convergence_result(
            task_id=task_id, round_id=round_id, status=NEEDS_CHALLENGE,
            reason_code="CHALLENGE_BLOCKING", target_met=True,
            auto_evolution=True, independence_violation=False,
            blockers=blockers, challenge_status=challenge_status,
            legacy=False)

    return _convergence_result(
        task_id=task_id, round_id=round_id, status=CONVERGED_DONE,
        reason_code="CONVERGENCE_CRITERIA_MET", target_met=True,
        auto_evolution=False, independence_violation=False,
        blockers=blockers, challenge_status=challenge_status, legacy=False)


def should_derive_challenge(round_record: Mapping[str, Any],
                            event: Mapping[str, Any], *,
                            current_round_id: object = None) -> dict[str, Any]:
    """Decide whether a verified result event may derive a new challenge.

    ``round_record`` keys: ``round_id``, ``status``.  ``event`` keys:
    ``round_id``, ``verified`` (bool), optional ``evidence_gate`` (persisted
    TASK-002 record) and ``legacy_unverified`` (bool).

    A converged round never derives again; a late event from an old round
    never pollutes a newer round; legacy/unverified/unsafe evidence never
    derives.
    """
    if not isinstance(round_record, Mapping) or not isinstance(event, Mapping):
        raise ConvergenceGateError("round_record and event must be mappings")

    active_round = _text(current_round_id) or _text(round_record.get("round_id"))
    event_round = _text(event.get("round_id"))
    round_status = _norm(round_record.get("status"))
    gate = event.get("evidence_gate")
    gate = gate if isinstance(gate, Mapping) else None
    legacy = (_flag(event.get("legacy_unverified")) or _is_legacy(event)
              or _is_legacy(gate))

    def decision(derive: bool, reason: str) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "gate": "challenge_derivation",
            "round_id": active_round,
            "event_round_id": event_round or None,
            "derive": bool(derive),
            "reason_code": reason,
        }

    if event_round and active_round and event_round != active_round:
        return decision(False, "STALE_ROUND_EVENT")
    if round_status == CONVERGED_DONE:
        return decision(False, "ROUND_ALREADY_CONVERGED")
    if legacy:
        return decision(False, "LEGACY_UNVERIFIED_NOT_TRUSTED")
    if _flag(event.get("verified")) is not True:
        return decision(False, "EVENT_NOT_VERIFIED")
    if gate is not None and not evidence_gate_trusted(gate):
        return decision(False, "EVENT_EVIDENCE_UNTRUSTED")
    return decision(True, "CHALLENGE_ELIGIBLE")


# --------------------------------------------------------------------------- #
# --force-round
# --------------------------------------------------------------------------- #
def next_round_id(task_id: object, existing_round_ids: Iterable[object] = ()) -> str:
    """Deterministic next round id ``<TASK>-R<n>`` skipping existing ids."""
    task = _text(task_id)
    if not task:
        raise ForceRoundRejected("task_id is required", reason_code="MISSING_TASK_ID")
    existing = {_text(item) for item in existing_round_ids if _text(item)}
    highest = 0
    for item in existing:
        match = _ROUND_ID_RE.search(item)
        if match:
            highest = max(highest, int(match.group(1)))
    index = highest + 1
    while True:
        candidate = f"{task}-R{index}"
        if candidate not in existing:
            return candidate
        index += 1


def force_round(round_record: Mapping[str, Any], *, actor: object,
                reason: object, now: object,
                existing_round_ids: Iterable[object] = (),
                new_round_id: object = None) -> dict[str, Any]:
    """Create a brand-new round; never mutates or inherits old-round proof."""
    if not isinstance(round_record, Mapping):
        raise ForceRoundRejected("round_record must be a mapping",
                                 reason_code="INVALID_ROUND_RECORD")
    old_id = _text(round_record.get("round_id"))
    if not old_id:
        raise ForceRoundRejected("round_record.round_id is required",
                                 reason_code="MISSING_ROUND_ID")
    actor_text = _text(actor)
    if not actor_text:
        raise ForceRoundRejected("actor is required", reason_code="MISSING_ACTOR")
    reason_text = _text(reason)
    if not reason_text:
        raise ForceRoundRejected("reason is required", reason_code="MISSING_REASON")
    moment = _text(now)
    if not moment:
        raise ForceRoundRejected("timestamp is required",
                                 reason_code="MISSING_TIMESTAMP")

    task_id = _text(round_record.get("task_id"))
    existing = {_text(item) for item in existing_round_ids if _text(item)}
    existing.add(old_id)
    history = _clean_list(round_record.get("history"))
    existing.update(history)
    requested = _text(new_round_id)
    if requested:
        if requested in existing:
            raise ForceRoundRejected(
                f"round id already exists: {requested}",
                reason_code="ROUND_ID_COLLISION")
        chosen = requested
    else:
        chosen = next_round_id(task_id, existing)

    old_match = _ROUND_ID_RE.search(old_id)
    chosen_match = _ROUND_ID_RE.search(chosen)
    old_index = int(old_match.group(1)) if old_match else 0
    new_index = int(chosen_match.group(1)) if chosen_match else old_index + 1
    return {
        "schema": SCHEMA_VERSION,
        "kind": "force_round",
        "task_id": task_id,
        "round_id": chosen,
        "previous_round_id": old_id,
        "round_index": new_index,
        "status": "OPEN",
        "created_at": moment,
        "actor": actor_text,
        "reason": reason_text,
        "inherits_verified": False,
        "auto_evolution": True,
        "history": history + [old_id],
    }


# --------------------------------------------------------------------------- #
# overrides (audit-only ruling records)
# --------------------------------------------------------------------------- #
def validate_override(override: Mapping[str, Any], *,
                      now: object = None) -> dict[str, Any]:
    """Validate and normalise an override audit record.

    Required non-empty fields: ``actor``, ``reason``, ``rule``, ``before``,
    ``after``, ``timestamp`` (or ``now``).  ``continue_auto_evolution``
    defaults to ``False``; turning it on requires ``authorization_source``.
    ``after`` may not be a machine verification status (``VERIFIED`` /
    ``VALID`` / ``EVIDENCE_VALID``) nor the terminal ``CONVERGED_DONE``: a
    human risk acceptance is recorded as ``HUMAN_EXCEPTION`` instead, and a
    fresh round is opened with :func:`force_round` rather than overriding
    convergence.
    """
    if not isinstance(override, Mapping):
        raise OverrideRejected("override must be a mapping",
                               reason_code="INVALID_OVERRIDE")

    def required(field: str, code: str) -> str:
        value = _text(override.get(field))
        if not value:
            raise OverrideRejected(f"override.{field} is required",
                                   reason_code=code)
        return value

    actor = required("actor", "MISSING_ACTOR")
    reason = required("reason", "MISSING_REASON")
    rule = required("rule", "MISSING_RULE")
    before = required("before", "MISSING_BEFORE")
    after = required("after", "MISSING_AFTER")
    moment = _text(override.get("timestamp") or now)
    if not moment:
        raise OverrideRejected("override.timestamp is required",
                               reason_code="MISSING_TIMESTAMP")

    forged_verification = _token_claims(after, _FORGED_VERIFICATION_TARGETS)
    if forged_verification:
        raise OverrideRejected(
            "override cannot forge machine verification status "
            f"{forged_verification}; record a HUMAN_EXCEPTION instead",
            reason_code="OVERRIDE_CANNOT_FORGE_VERIFICATION")
    forged_convergence = _token_claims(after, _FORGED_CONVERGENCE_TARGETS)
    if forged_convergence:
        raise OverrideRejected(
            "override cannot forge the terminal convergence state "
            f"{forged_convergence}; open a new round with --force-round instead",
            reason_code="OVERRIDE_CANNOT_FORGE_CONVERGENCE")
    for field, value in (("rule", rule), ("before", before)):
        forged_verification = _token_claims(value, _FORGED_VERIFICATION_TARGETS)
        if forged_verification:
            raise OverrideRejected(
                "override cannot claim a machine verification status in "
                f"{field} ({forged_verification}); record a HUMAN_EXCEPTION "
                "instead",
                reason_code="OVERRIDE_CANNOT_FORGE_VERIFICATION")
        forged_convergence = _token_claims(value, _FORGED_CONVERGENCE_TARGETS)
        if forged_convergence:
            raise OverrideRejected(
                "override cannot claim the terminal convergence state in "
                f"{field} ({forged_convergence}); open a new round with "
                "--force-round instead",
                reason_code="OVERRIDE_CANNOT_FORGE_CONVERGENCE")

    flag = override.get("continue_auto_evolution", False)
    if not isinstance(flag, bool):
        raise OverrideRejected("continue_auto_evolution must be a bool",
                               reason_code="INVALID_CONTINUE_FLAG")
    authorization = _text(override.get("authorization_source"))
    if flag and not authorization:
        raise OverrideRejected(
            "authorization_source is required when continue_auto_evolution "
            "is true", reason_code="MISSING_AUTHORIZATION_SOURCE")

    target_task = _text(override.get("target_task_id"))
    target_round = _text(override.get("target_round_id"))
    body = {
        "actor": actor,
        "reason": reason,
        "rule": rule,
        "before": before,
        "after": after,
        "continue_auto_evolution": flag,
        "authorization_source": authorization or None,
        "target_task_id": target_task or None,
        "target_round_id": target_round or None,
        "timestamp": moment,
    }
    override_id = _text(override.get("override_id"))
    if not override_id:
        override_id = "ovr-" + _canonical_sha256(body)[:16]
    return {
        "schema": SCHEMA_VERSION,
        "kind": "override",
        "override_id": override_id,
        "actor": actor,
        "reason": reason,
        "rule": rule,
        "before": before,
        "after": after,
        "continue_auto_evolution": flag,
        "authorization_source": authorization or None,
        "target_task_id": target_task or None,
        "target_round_id": target_round or None,
        "timestamp": moment,
        "modifies_evidence": False,
    }


def apply_override(round_record: Mapping[str, Any],
                   override: Mapping[str, Any], *,
                   now: object = None) -> dict[str, Any]:
    """Return a copy of ``round_record`` with the override appended.

    Original evidence, round status and prior overrides are never modified or
    deleted: an override is an audit-only ruling record.  Auto evolution
    continues only when the override explicitly opts in.
    """
    if not isinstance(round_record, Mapping):
        raise OverrideRejected("round_record must be a mapping",
                               reason_code="INVALID_ROUND_RECORD")
    record = validate_override(override, now=now)
    result = json.loads(json.dumps(dict(round_record))) if round_record else {}
    overrides = result.get("overrides")
    if not isinstance(overrides, list):
        overrides = []
    overrides = [json.loads(json.dumps(item)) if isinstance(item, Mapping)
                 else item for item in overrides]
    overrides.append(record)
    result["overrides"] = overrides
    result["auto_evolution"] = record["continue_auto_evolution"]
    result["last_override_id"] = record["override_id"]
    return result
