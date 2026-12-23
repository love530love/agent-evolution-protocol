"""Red Queen -> catfish -> creative destruction loop for the coordination zone.

The loop is a read-only evaluator by default.  Nothing is written, challenged
or destroyed unless the caller explicitly drives it with ``apply=True`` (the
CLI's ``--apply``) or runs the watch loop:

* A verified ``agent_result`` on a task makes the loop consult the
  ``catfish`` pool in ``shared/roles.json`` and issue a standard falsification
  challenge (``legion_ledger.challenge`` + a ``CATFISH_CHALLENGE`` announcement
  in ``shared_feed``) so ``coord-watch`` can wake the catfish node.
* Consecutive failed/refuted results on the same task reaching the threshold
  (default 3) trigger **creative destruction**: the contaminated branch
  snapshot is archived (write-once), the failing executor's claim is released
  (owner-checked), a distilled ``Negative Constraints`` list is attached to a
  handoff brief, and a fresh candidate is dispatched to rebuild from scratch.

State lives in ``evolution/state.json``; archives in ``evolution/archive/``,
destruction records in ``evolution/destructions/``.  Writes hold
``evolution/.lock``.
"""
from __future__ import annotations

from collections.abc import Mapping
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Iterable
from uuid import uuid4

from ..federation.locking import workspace_lock
from . import (
    agent_identity, convergence_gate, conversation_journal, legion_ledger,
    liveness_sentinel, role_contract, roles_scaffold, shared_feed,
    subagent_evidence,
)
from .foundation.errors import AEPError

SCHEMA = "aep-evolution-loop-v1"
EVAL_SCHEMA = "aep-evolution-eval-v1"
STATE_SCHEMA = "aep-evolution-state-v1"
ARCHIVE_SCHEMA = "aep-evolution-archive-v1"
DESTRUCTION_SCHEMA = "aep-evolution-destruction-v1"
EVIDENCE_GATE_SCHEMA = "aep-evidence-gate-v1"
CONVERGENCE_GATE_SCHEMA = convergence_gate.SCHEMA_VERSION
ROUND_RECORD_SCHEMA = "aep-convergence-round-v1"
CHALLENGE_RESULT_SCHEMA = "aep-challenge-result-v1"
CHALLENGE_ACTION = "CATFISH_CHALLENGE"
DESTRUCTION_ACTION = "CREATIVE_DESTRUCTION"
CONVERGENCE_GATE_ACTION = "CONVERGENCE_GATE"

#: Evidence gate mode default for existing callers.  Opt-in ``enforced`` is
#: selected explicitly via ``evidence_mode``/``mode`` or the evolution state
#: config key ``subagent_evidence.mode`` (equivalently
#: ``config.subagent_evidence.mode``; documented as
#: ``evolution.subagent_evidence.mode`` since it lives in evolution/state.json).
DEFAULT_EVIDENCE_MODE = "compat"
EVIDENCE_MODES = ("compat", "enforced")
LEGACY_AUDIT_TAG = "legacy_unverified"

DISPOSITION_VERIFIED = "VERIFIED"
DISPOSITION_MISSING = "MISSING_SUBAGENT_EVIDENCE"
DISPOSITION_SUPERVISOR = "SUPERVISOR_REVIEW"
DISPOSITION_LEGACY = "LEGACY_UNVERIFIED"
DISPOSITION_NOT_REQUIRED = "NOT_REQUIRED"

DEFAULT_FAILURE_THRESHOLD = 3
EVOLUTION_DIR = "evolution"
STATE_NAME = "state.json"
LOCK_NAME = ".lock"
ARCHIVE_DIR = "archive"
DESTRUCTION_DIR = "destructions"
AUDIT_DIR = "audit"
MAX_PROCESSED = 500

# Convergence round retention bounds (TASK-003B).  Overflow is appended to
# ``evolution/audit/rounds.jsonl`` before being trimmed from state so the
# audit chain is never silently dropped.
MAX_ROUND_HISTORY = 100
MAX_ROUND_OVERRIDES = 200
MAX_ROUND_HISTORY_RECORDS = 100
MAX_CHALLENGE_RESULTS = 2000
MAX_ROUND_AUDIT = 1000
MAX_STALE_ROUND_EVENTS = 500
_CONVERGED_PHASES = frozenset({"done", "completed", "complete"})

_AGENT = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_TASK = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,63}$")
_FAILED_OUTCOMES = frozenset({"failed", "failure", "rejected", "refuted", "beaten", "error"})


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _moment(now: object = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.isoformat()
    return str(now)


def _epoch(now: object = None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return float(now)
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    try:
        parsed = datetime.fromisoformat(str(now))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return time.time()


def _agent(value: object) -> str:
    text = str(value or "").strip().lower()
    if not _AGENT.fullmatch(text):
        raise ValueError(f"invalid agent name: {value!r}")
    return text


def _task(value: object) -> str:
    text = str(value or "").strip().upper()
    if not _TASK.fullmatch(text):
        raise ValueError(f"invalid task id: {value!r}")
    return text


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


def _write_once(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def _evolution_root(root: Path) -> Path:
    return Path(root) / EVOLUTION_DIR


def state_path(root: str | os.PathLike) -> Path:
    return _evolution_root(Path(root)) / STATE_NAME


def _lock_path(root: Path) -> Path:
    return _evolution_root(root) / LOCK_NAME


def _empty_state() -> dict:
    return {"schema": STATE_SCHEMA, "processed_events": [], "tasks": {}}


def load_state(root: str | os.PathLike) -> dict:
    data = _read_json(state_path(root))
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
        return _empty_state()
    data.setdefault("schema", STATE_SCHEMA)
    data.setdefault("processed_events", [])
    return data


def save_state(root: str | os.PathLike, state: dict) -> None:
    _atomic_write(state_path(root), state)


def _neutral_text(value: object, *, limit: int = 200) -> str:
    text = str(value or "").replace("_", " ").strip()
    for marker in (";", "|", "&", ">", "<", "`", "$", "\\", "/", ":", "\r", "\n"):
        text = text.replace(marker, " ")
    return " ".join(text.split())[:limit]


# --------------------------------------------------------------------------- #
# evidence gate (single validator shared by all three layers)
# --------------------------------------------------------------------------- #
class EvidenceGateRejected(AEPError):
    """Enforced evidence gate refused an unverifiable ``verified=True`` claim."""

    code = "EVIDENCE_GATE_REJECTED"

    def __init__(self, message: str, *, status: str = "MISSING",
                 reason_code: str = "MISSING_SUBAGENT_EVIDENCE",
                 gate: dict | None = None):
        super().__init__(f"{reason_code}: {message}")
        self.message = message
        self.status = status
        self.reason_code = reason_code
        self.gate = dict(gate or {})


def _validate_evidence_mode(value: object, source: str = "mode") -> str:
    text = str(value or "").strip().lower()
    if text not in EVIDENCE_MODES:
        raise ValueError(f"{source} must be one of {EVIDENCE_MODES}, got {value!r}")
    return text


def _explicit_evidence_mode(evidence_mode: object = None,
                            mode: object = None) -> str | None:
    values: list[str] = []
    if evidence_mode is not None:
        values.append(_validate_evidence_mode(evidence_mode, "evidence_mode"))
    if mode is not None:
        values.append(_validate_evidence_mode(mode, "mode"))
    if len(set(values)) > 1:
        raise ValueError("conflicting evidence_mode and mode values")
    return values[0] if values else None


def _state_evidence_mode(state: object) -> str | None:
    if not isinstance(state, Mapping):
        return None
    candidates: list[object] = []
    section = state.get("subagent_evidence")
    if isinstance(section, Mapping) and "mode" in section:
        candidates.append(section.get("mode"))
    config = state.get("config")
    if isinstance(config, Mapping):
        nested = config.get("subagent_evidence")
        if isinstance(nested, Mapping) and "mode" in nested:
            candidates.append(nested.get("mode"))
    if not candidates:
        return None
    modes = {_validate_evidence_mode(item, "evolution.subagent_evidence.mode")
             for item in candidates}
    if len(modes) > 1:
        raise ValueError("conflicting evolution.subagent_evidence.mode values")
    return modes.pop()


def _resolve_evidence_mode(explicit: str | None = None,
                           alias: str | None = None,
                           state: object = None) -> str:
    chosen = _explicit_evidence_mode(explicit, alias)
    if chosen is not None:
        return chosen
    state_mode = _state_evidence_mode(state)
    if state_mode is not None:
        return state_mode
    return DEFAULT_EVIDENCE_MODE


def set_evidence_mode(root: str | os.PathLike, mode: str, *, actor: str,
                      reason: str, now: object = None) -> dict:
    """Persist ``evolution.subagent_evidence.mode`` with an audit trail.

    Mode changes require a non-empty ``actor`` and ``reason`` (spec §2.3) and
    are recorded in ``state["evidence_mode_audit"]`` under ``evolution/.lock``.
    """
    target = _validate_evidence_mode(mode)
    who = str(actor or "").strip()
    why = str(reason or "").strip()
    if not who or not why:
        raise ValueError("actor and reason are required to change evidence mode")
    base = Path(root)
    moment = _moment(now)
    with workspace_lock(_lock_path(base), timeout=30.0):
        state = load_state(base)
        before = _state_evidence_mode(state) or DEFAULT_EVIDENCE_MODE
        section = state.get("subagent_evidence")
        if not isinstance(section, dict):
            section = {}
            state["subagent_evidence"] = section
        section["mode"] = target
        audit = state.get("evidence_mode_audit")
        if not isinstance(audit, list):
            audit = []
            state["evidence_mode_audit"] = audit
        audit.append({
            "at": moment,
            "event": "evidence_mode_changed",
            "actor": who,
            "reason": why,
            "rule": "evolution.subagent_evidence.mode",
            "before": before,
            "after": target,
            "continue_auto_evolution": target == "enforced",
        })
        state["updated_at"] = moment
        save_state(base, state)
    return {"before": before, "after": target, "actor": who, "reason": why}


def _json_safe(value: object) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _ref_from_value(raw: object, role_hint: str | None = None) -> dict | None:
    if isinstance(raw, str):
        run_id = raw.strip()
        return ({"role_id": role_hint, "run_id": run_id, "manifest_sha256": None}
                if run_id else None)
    if isinstance(raw, subagent_evidence.SubAgentRunManifest):
        data: Mapping = raw.to_dict()
    elif isinstance(raw, Mapping):
        data = raw
    else:
        return None
    run_id = str(data.get("run_id") or "").strip()
    if not run_id:
        return None
    sha_raw = data.get("manifest_sha256") or data.get("evidence_sha256")
    if sha_raw is None and "schema_version" in data:
        try:
            sha_raw = subagent_evidence.compute_evidence_sha256(data)
        except subagent_evidence.EvidenceError:
            sha_raw = None
    sha = str(sha_raw).strip().lower() if sha_raw is not None else None
    if not sha:
        sha = None
    role = role_hint or data.get("role_id") or data.get("role")
    role_text = str(role).strip() if role else None
    return {"role_id": role_text, "run_id": run_id, "manifest_sha256": sha}


def _normalize_evidence_refs(evidence_ref: object = None,
                             subagent_runs: object = None) -> dict:
    roles: dict[str, dict] = {}
    loose: list[dict] = []
    primary: dict | None = None
    evidence_root: str | None = None
    required_roles: list[str] | None = None
    present = False

    def add_ref(ref: dict | None) -> None:
        nonlocal present
        if ref is None:
            return
        present = True
        role = ref.get("role_id")
        if role in subagent_evidence.ROLES:
            roles.setdefault(role, ref)
        else:
            loose.append(ref)

    def collect(container: object, role_hint: str | None = None) -> None:
        if container is None:
            return
        if isinstance(container, Mapping):
            if "run_id" in container or "manifest_sha256" in container:
                add_ref(_ref_from_value(container, role_hint))
                return
            for key, value in container.items():
                key_text = str(key)
                hint = key_text if key_text in subagent_evidence.ROLES else role_hint
                if isinstance(value, Mapping) and "runs" in value and "run_id" not in value:
                    collect(value.get("runs"), hint)
                    continue
                if isinstance(value, (list, tuple)) and key_text == "runs":
                    collect(value, hint)
                    continue
                add_ref(_ref_from_value(value, hint))
            return
        if isinstance(container, (list, tuple)):
            for item in container:
                add_ref(_ref_from_value(item, role_hint))
            return
        add_ref(_ref_from_value(container, role_hint))

    if evidence_ref is not None:
        if isinstance(evidence_ref, Mapping):
            root_value = evidence_ref.get("evidence_root")
            if isinstance(root_value, (str, os.PathLike)) and str(root_value).strip():
                evidence_root = str(root_value)
            # Caller-supplied required_roles must never narrow the three-role
            # gate (spec §4.3/§4.4): the required set is fixed to ROLES and any
            # caller value is ignored.
            if "run_id" in evidence_ref or "manifest_sha256" in evidence_ref:
                primary = _ref_from_value(evidence_ref, evidence_ref.get("role_id")
                                          or evidence_ref.get("role"))
                add_ref(primary)
            if "runs" in evidence_ref:
                collect(evidence_ref.get("runs"))
            role_like = {key: value for key, value in evidence_ref.items()
                         if str(key) in subagent_evidence.ROLES}
            if role_like:
                collect(role_like)
        else:
            collect(evidence_ref)
    if subagent_runs is not None:
        collect(subagent_runs)

    complete_roles = {role: ref for role, ref in roles.items()
                      if ref.get("run_id") and ref.get("manifest_sha256")}
    complete_loose = [ref for ref in loose
                      if ref.get("run_id") and ref.get("manifest_sha256")]
    has_any = bool(roles or loose)
    incomplete = has_any and (
        len(complete_roles) != len(roles) or len(complete_loose) != len(loose))
    return {
        "roles": complete_roles,
        "loose": complete_loose,
        "primary": primary,
        "evidence_root": evidence_root,
        "required_roles": required_roles,
        "present": has_any,
        "incomplete": incomplete,
        "complete": bool(complete_roles or complete_loose),
    }


def _trim_gate_details(details: object) -> dict:
    if not isinstance(details, Mapping):
        return {}
    safe = _json_safe(details)
    if not isinstance(safe, dict):
        return {}
    # Keep the record bounded; drop bulky raw payloads if any slipped in.
    for key in list(safe):
        value = safe[key]
        if isinstance(value, str) and len(value) > 500:
            safe[key] = value[:500]
    return safe


def _gate_result(*, base: Path, mode: str, moment: str, status: str,
                 reason_code: str, disposition: str, audit_tag: str,
                 evidence_reason_code: str | None = None,
                 manifest_sha256: str | None = None,
                 manifest_sha256_by_role: dict | None = None,
                 evidence_root: Path | None = None,
                 evidence_ref: object = None,
                 details: dict | None = None,
                 legacy_exempt: bool = False) -> dict:
    verified = status == "VALID" or bool(legacy_exempt)
    if not legacy_exempt and audit_tag != "not_required":
        # Compat/enforced events carrying a manifest ref (or enforced
        # no-ref refusals) record the gate status itself as the audit tag;
        # legacy no-ref events keep the fixed ``legacy_unverified`` tag.
        audit_tag = status
    return {
        "schema": EVIDENCE_GATE_SCHEMA,
        "gate_version": EVIDENCE_GATE_SCHEMA,
        "status": status,
        "reason_code": reason_code,
        "evidence_reason_code": evidence_reason_code or reason_code,
        "disposition": disposition,
        "audit_tag": audit_tag,
        "mode": mode,
        "checked_at": moment,
        "manifest_sha256": manifest_sha256,
        "manifest_sha256_by_role": dict(manifest_sha256_by_role or {}),
        "evidence_root": str(evidence_root) if evidence_root is not None else None,
        "evidence_ref": _json_safe(evidence_ref) if evidence_ref is not None else None,
        "details": _trim_gate_details(details),
        "legacy_exempt": bool(legacy_exempt),
        "verified": bool(verified),
    }


def _gate_record(gate: Mapping) -> dict:
    """Compact, JSON-safe persisted gate conclusion."""
    return {
        "schema": EVIDENCE_GATE_SCHEMA,
        "gate_version": EVIDENCE_GATE_SCHEMA,
        "status": str(gate.get("status") or "UNKNOWN"),
        "reason_code": str(gate.get("reason_code") or "UNKNOWN"),
        "evidence_reason_code": gate.get("evidence_reason_code"),
        "disposition": gate.get("disposition"),
        "audit_tag": gate.get("audit_tag"),
        "mode": gate.get("mode"),
        "checked_at": gate.get("checked_at"),
        "manifest_sha256": gate.get("manifest_sha256"),
        "manifest_sha256_by_role": _json_safe(gate.get("manifest_sha256_by_role") or {}),
        "evidence_ref": _json_safe(gate.get("evidence_ref")),
        "details": _trim_gate_details(gate.get("details")),
        "legacy_exempt": bool(gate.get("legacy_exempt")),
    }


def _evaluate_evidence_gate(base: Path, *, task: str, mode: str, moment: str,
                            evidence_ref: object = None,
                            subagent_runs: object = None,
                            evidence_root: str | os.PathLike | None = None,
                            require: bool = True) -> dict:
    """Single evidence-gate validator used by all three layers.

    Entry fail-fast (``record_agent_result``), the authoritative ``process()``
    transaction and the consumer ``_event_verified`` all call this function.
    It never trusts caller-supplied ``verified`` booleans or truthy
    ``evidence``/``verification`` dicts: verification always re-reads the
    persisted ``aep-subagent-run-v1`` manifests, recomputes hashes/sizes and
    runs the three-role independence check via :mod:`subagent_evidence`.
    """
    try:
        effective_mode = _validate_evidence_mode(mode)
    except ValueError:
        effective_mode = DEFAULT_EVIDENCE_MODE
    normalized = _normalize_evidence_refs(evidence_ref, subagent_runs)
    root_value = evidence_root if evidence_root is not None else normalized.get("evidence_root")
    if root_value:
        eroot = Path(str(root_value))
        if not eroot.is_absolute():
            eroot = base / eroot
    else:
        eroot = subagent_evidence.evidence_root_for(base)

    if not require:
        return _gate_result(
            base=base, mode=effective_mode, moment=moment,
            status=subagent_evidence.EvidenceStatus.UNKNOWN.value,
            reason_code="EVIDENCE_NOT_REQUIRED",
            disposition=DISPOSITION_NOT_REQUIRED, audit_tag="not_required",
            evidence_root=eroot,
            details={"message": "event does not claim a verified result"})

    if not normalized["complete"]:
        if normalized["present"]:
            # A reference was supplied but lacks run_id/manifest_sha256.
            if effective_mode == "enforced":
                return _gate_result(
                    base=base, mode=effective_mode, moment=moment,
                    status=subagent_evidence.EvidenceStatus.MISSING.value,
                    reason_code="MISSING_SUBAGENT_EVIDENCE",
                    evidence_reason_code="EVIDENCE_REF_INCOMPLETE",
                    disposition=DISPOSITION_MISSING,
                    audit_tag="missing_subagent_evidence",
                    evidence_root=eroot, evidence_ref=normalized,
                    details={"message": "evidence_ref requires run_id and "
                                        "manifest_sha256"})
            return _gate_result(
                base=base, mode=effective_mode, moment=moment,
                status=subagent_evidence.EvidenceStatus.UNKNOWN.value,
                reason_code="EVIDENCE_REF_INCOMPLETE",
                evidence_reason_code="EVIDENCE_REF_INCOMPLETE",
                disposition=DISPOSITION_SUPERVISOR,
                audit_tag="evidence_unknown",
                evidence_root=eroot, evidence_ref=normalized,
                details={"message": "evidence_ref requires run_id and "
                                    "manifest_sha256"})
        if effective_mode == "enforced":
            return _gate_result(
                base=base, mode=effective_mode, moment=moment,
                status=subagent_evidence.EvidenceStatus.MISSING.value,
                reason_code="MISSING_SUBAGENT_EVIDENCE",
                evidence_reason_code=subagent_evidence.REASON_MANIFEST_MISSING,
                disposition=DISPOSITION_MISSING,
                audit_tag="missing_subagent_evidence",
                evidence_root=eroot,
                details={"message": "no persisted sub-agent manifest reference"})
        return _gate_result(
            base=base, mode=effective_mode, moment=moment,
            status=subagent_evidence.EvidenceStatus.UNKNOWN.value,
            reason_code="LEGACY_UNVERIFIED",
            evidence_reason_code="LEGACY_UNVERIFIED",
            disposition=DISPOSITION_LEGACY,
            audit_tag=LEGACY_AUDIT_TAG,
            evidence_root=eroot,
            details={"message": "legacy event without manifest reference; "
                                "compat exemption (never auto-upgraded)"},
            legacy_exempt=True)

    roles = normalized["roles"]
    loose = normalized["loose"]
    required_roles = list(subagent_evidence.ROLES)

    # Pre-check every referenced manifest against disk (hash binding).
    manifest_hashes: dict[str, str] = {}
    missing_refs: list[dict] = []
    try:
        for ref in list(roles.values()) + list(loose):
            run_id = str(ref.get("run_id") or "")
            try:
                manifest = subagent_evidence.read_manifest(eroot, task, run_id)
            except subagent_evidence.MissingEvidenceError as exc:
                missing_refs.append({"run_id": run_id, "reason_code": exc.reason_code,
                                     "message": str(exc)})
                continue
            except subagent_evidence.EvidenceError as exc:
                return _gate_result(
                    base=base, mode=effective_mode, moment=moment,
                    status=subagent_evidence.EvidenceStatus.INVALID.value,
                    reason_code=exc.reason_code,
                    disposition=DISPOSITION_SUPERVISOR,
                    audit_tag="evidence_invalid",
                    evidence_root=eroot, evidence_ref=normalized,
                    details={"message": str(exc), "run_id": run_id,
                             **getattr(exc, "details", {})})
            except Exception as exc:  # noqa: BLE001 - unreadable evidence is UNKNOWN
                return _gate_result(
                    base=base, mode=effective_mode, moment=moment,
                    status=subagent_evidence.EvidenceStatus.UNKNOWN.value,
                    reason_code="EVIDENCE_UNREADABLE",
                    disposition=DISPOSITION_SUPERVISOR,
                    audit_tag="evidence_unknown",
                    evidence_root=eroot, evidence_ref=normalized,
                    details={"message": f"{type(exc).__name__}: {exc}",
                             "run_id": run_id})
            actual = manifest.evidence_sha256
            expected = ref.get("manifest_sha256")
            if expected and expected != actual:
                return _gate_result(
                    base=base, mode=effective_mode, moment=moment,
                    status=subagent_evidence.EvidenceStatus.INVALID.value,
                    reason_code="MANIFEST_SHA256_MISMATCH",
                    disposition=DISPOSITION_SUPERVISOR,
                    audit_tag="evidence_invalid",
                    manifest_sha256=actual,
                    evidence_root=eroot, evidence_ref=normalized,
                    details={"message": "manifest hash does not match the "
                                        "persisted manifest",
                             "run_id": run_id, "expected": expected,
                             "actual": actual})
            manifest_hashes[run_id] = actual
    except Exception as exc:  # noqa: BLE001 - fail closed as UNKNOWN
        return _gate_result(
            base=base, mode=effective_mode, moment=moment,
            status=subagent_evidence.EvidenceStatus.UNKNOWN.value,
            reason_code="GATE_EVALUATION_ERROR",
            disposition=DISPOSITION_SUPERVISOR,
            audit_tag="evidence_unknown",
            evidence_root=eroot, evidence_ref=normalized,
            details={"message": f"{type(exc).__name__}: {exc}"})

    if missing_refs:
        return _gate_result(
            base=base, mode=effective_mode, moment=moment,
            status=subagent_evidence.EvidenceStatus.MISSING.value,
            reason_code="MISSING_SUBAGENT_EVIDENCE",
            evidence_reason_code=str(missing_refs[0].get("reason_code")
                                     or subagent_evidence.REASON_MANIFEST_MISSING),
            disposition=DISPOSITION_MISSING,
            audit_tag="missing_subagent_evidence",
            evidence_root=eroot, evidence_ref=normalized,
            details={"message": "referenced manifest is missing",
                     "missing": missing_refs})

    full_roles = set(required_roles) <= set(roles)
    manifests_arg: object
    if full_roles:
        manifests_arg = {role: roles[role]["run_id"] for role in required_roles}
    else:
        manifests_arg = None

    try:
        result = subagent_evidence.verify_task_evidence(
            task, eroot, required_roles, manifests_arg,
            task_context={"coord_root": str(base), "task_id": task})
    except Exception as exc:  # noqa: BLE001 - fail closed as UNKNOWN
        return _gate_result(
            base=base, mode=effective_mode, moment=moment,
            status=subagent_evidence.EvidenceStatus.UNKNOWN.value,
            reason_code="GATE_EVALUATION_ERROR",
            disposition=DISPOSITION_SUPERVISOR,
            audit_tag="evidence_unknown",
            evidence_root=eroot, evidence_ref=normalized,
            details={"message": f"{type(exc).__name__}: {exc}"})

    status = result.status.value if hasattr(result.status, "value") else str(result.status)
    details = _trim_gate_details(result.details)
    manifest_by_role = dict(result.details.get("manifest_sha256_by_role") or {})
    primary_sha = None
    if isinstance(normalized.get("primary"), Mapping):
        primary_sha = normalized["primary"].get("manifest_sha256")
    if not primary_sha:
        all_refs = list(roles.values()) + list(loose)
        if len(all_refs) == 1:
            primary_sha = all_refs[0].get("manifest_sha256")
    if not primary_sha and result.manifest_sha256:
        primary_sha = result.manifest_sha256

    if status == subagent_evidence.EvidenceStatus.VALID.value:
        # Bind the selected runs back to the supplied references.
        run_ids = result.details.get("run_ids") or {}
        for role, ref in roles.items():
            if role in required_roles and run_ids.get(role) != ref.get("run_id"):
                return _gate_result(
                    base=base, mode=effective_mode, moment=moment,
                    status=subagent_evidence.EvidenceStatus.INVALID.value,
                    reason_code="EVIDENCE_REF_MISMATCH",
                    disposition=DISPOSITION_SUPERVISOR,
                    audit_tag="evidence_invalid",
                    manifest_sha256=primary_sha,
                    manifest_sha256_by_role=manifest_by_role,
                    evidence_root=eroot, evidence_ref=normalized,
                    details={"message": "referenced run is not the selected run "
                                        "for its role",
                             "role_id": role, "expected_run_id": ref.get("run_id"),
                             "selected_run_id": run_ids.get(role)})
        selected_runs = set(str(item) for item in run_ids.values())
        for ref in loose:
            if ref.get("run_id") not in selected_runs:
                return _gate_result(
                    base=base, mode=effective_mode, moment=moment,
                    status=subagent_evidence.EvidenceStatus.INVALID.value,
                    reason_code="EVIDENCE_REF_MISMATCH",
                    disposition=DISPOSITION_SUPERVISOR,
                    audit_tag="evidence_invalid",
                    manifest_sha256=primary_sha,
                    manifest_sha256_by_role=manifest_by_role,
                    evidence_root=eroot, evidence_ref=normalized,
                    details={"message": "referenced run is not among the "
                                        "verified role runs",
                             "run_id": ref.get("run_id"),
                             "selected_run_ids": sorted(selected_runs)})
        if not manifest_by_role:
            for role in required_roles:
                run_id = run_ids.get(role)
                if run_id and run_id in manifest_hashes:
                    manifest_by_role[role] = manifest_hashes[run_id]
        return _gate_result(
            base=base, mode=effective_mode, moment=moment,
            status=status, reason_code=subagent_evidence.REASON_VALID,
            disposition=DISPOSITION_VERIFIED, audit_tag="evidence_valid",
            manifest_sha256=primary_sha,
            manifest_sha256_by_role=manifest_by_role,
            evidence_root=eroot, evidence_ref=normalized, details=details)

    if status == subagent_evidence.EvidenceStatus.MISSING.value:
        return _gate_result(
            base=base, mode=effective_mode, moment=moment,
            status=status, reason_code="MISSING_SUBAGENT_EVIDENCE",
            evidence_reason_code=result.reason_code,
            disposition=DISPOSITION_MISSING,
            audit_tag="missing_subagent_evidence",
            manifest_sha256=primary_sha,
            manifest_sha256_by_role=manifest_by_role,
            evidence_root=eroot, evidence_ref=normalized, details=details)

    if status == subagent_evidence.EvidenceStatus.INDEPENDENCE_VIOLATION.value:
        return _gate_result(
            base=base, mode=effective_mode, moment=moment,
            status=status, reason_code=result.reason_code,
            disposition=DISPOSITION_SUPERVISOR,
            audit_tag="independence_violation",
            manifest_sha256=primary_sha,
            manifest_sha256_by_role=manifest_by_role,
            evidence_root=eroot, evidence_ref=normalized, details=details)

    if status == subagent_evidence.EvidenceStatus.UNKNOWN.value:
        return _gate_result(
            base=base, mode=effective_mode, moment=moment,
            status=status, reason_code=result.reason_code,
            disposition=DISPOSITION_SUPERVISOR,
            audit_tag="evidence_unknown",
            manifest_sha256=primary_sha,
            manifest_sha256_by_role=manifest_by_role,
            evidence_root=eroot, evidence_ref=normalized, details=details)

    return _gate_result(
        base=base, mode=effective_mode, moment=moment,
        status=subagent_evidence.EvidenceStatus.INVALID.value,
        reason_code=result.reason_code,
        disposition=DISPOSITION_SUPERVISOR,
        audit_tag="evidence_invalid",
        manifest_sha256=primary_sha,
        manifest_sha256_by_role=manifest_by_role,
        evidence_root=eroot, evidence_ref=normalized, details=details)


# --------------------------------------------------------------------------- #
# agent result recording (event source)
# --------------------------------------------------------------------------- #
def record_agent_result(root: str | os.PathLike, *, task_id: str, agent: str,
                        verified: bool = True, outcome: str = "",
                        evidence: Iterable[Any] | None = None,
                        summary: str = "", reason: str = "",
                        constraints: Iterable[Any] | None = None,
                        now: object = None,
                        evidence_ref: dict | None = None,
                        subagent_runs: list[dict] | None = None,
                        evidence_root: str | None = None,
                        evidence_mode: str | None = None,
                        mode: str | None = None,
                        challenge_id: str | None = None,
                        round_id: str | None = None,
                        run_id: str | None = None,
                        attempt_id: str | None = None,
                        challenge_blocking: bool | None = None) -> dict:
    """Append a structured ``agent_result`` journal event for the loop.

    ``verified=True`` claims a verified result; the evidence gate decides
    whether that claim may project as VERIFIED and derive a challenge:

    * ``enforced`` (``evidence_mode="enforced"`` or state config
      ``evolution.subagent_evidence.mode = "enforced"``): a ``verified=True``
      claim without a persisted manifest reference (``evidence_ref`` with
      ``run_id`` + ``manifest_sha256`` or ``subagent_runs``) or whose gate
      result is not ``VALID`` raises :class:`EvidenceGateRejected` **before**
      the journal append (fail-fast entry check).
    * ``compat`` (default for existing callers): the event is appended with
      ``evidence_status``/``audit_tag``; legacy ``verified=True`` events
      without a manifest ref are tagged ``legacy_unverified`` (gate status
      ``UNKNOWN``) and are never auto-upgraded to VERIFIED by the consumer.

    ``verified=False`` or ``outcome="failed"`` counts as one failure toward
    creative destruction and is not gated.
    """
    base = Path(root)
    task = _task(task_id)
    who = _agent(agent)
    verdict = str(outcome or ("verified" if verified else "failed")).strip().lower()
    claimed_verified = bool(verified) and verdict not in _FAILED_OUTCOMES
    evidence_list = [str(item) for item in (evidence or []) if str(item).strip()]
    constraints_list = [str(item) for item in (constraints or []) if str(item).strip()]
    moment = _moment(now)
    state = load_state(base)
    explicit_mode = _explicit_evidence_mode(evidence_mode, mode)
    effective_mode = _resolve_evidence_mode(explicit_mode, None, state)
    gate = _evaluate_evidence_gate(
        base, task=task, mode=effective_mode, moment=moment,
        evidence_ref=evidence_ref, subagent_runs=subagent_runs,
        evidence_root=evidence_root, require=claimed_verified)
    gate_record = _gate_record(gate)
    if effective_mode == "enforced" and claimed_verified:
        if gate["status"] != subagent_evidence.EvidenceStatus.VALID.value or not gate["verified"]:
            raise EvidenceGateRejected(
                f"verified agent_result for {task} requires VALID subagent "
                f"evidence (status={gate['status']}, "
                f"reason={gate['reason_code']})",
                status=gate["status"], reason_code=gate["reason_code"],
                gate=gate_record)
    hook = {
        "origin": "evolution-loop",
        "kind": "agent_result",
        "task": task,
        "agent": who,
        "verified": claimed_verified,
        "outcome": verdict,
        "evidence": evidence_list,
        "reason": str(reason or ""),
        "negative_constraints": constraints_list,
        "at": moment,
        "evidence_status": gate["status"],
        "audit_tag": gate["audit_tag"],
        "evidence_mode": effective_mode,
        "gate": gate_record,
    }
    if evidence_ref is not None:
        hook["evidence_ref"] = _json_safe(evidence_ref)
    if subagent_runs is not None:
        hook["subagent_runs"] = _json_safe(subagent_runs)
    if evidence_root is not None or evidence_ref is not None or subagent_runs is not None:
        hook["evidence_root"] = gate.get("evidence_root")
    # TASK-003B association fields: a challenge response names the challenge
    # it answers (plus optional round/run/attempt identity).  These are only
    # correlation hints; projection still re-validates the persisted challenge
    # definition, the current round and the evidence gate.
    if challenge_id is not None:
        hook["challenge_id"] = str(challenge_id).strip()
    if round_id is not None:
        hook["round_id"] = str(round_id).strip()
    if run_id is not None:
        hook["run_id"] = str(run_id).strip()
    if attempt_id is not None:
        hook["attempt_id"] = str(attempt_id).strip()
    if challenge_blocking is not None:
        hook["challenge_blocking"] = bool(challenge_blocking)
    text = str(summary or "").strip() or (
        f"[agent-result] task={task} agent={who} outcome={verdict}")
    return conversation_journal.append_event(
        base, room=shared_feed.SHARED_ROOM, actor=who, source=who,
        kind="result", text=text, raw_hook=hook)


def _event_hook(event: dict) -> dict:
    hook = event.get("raw_hook")
    return hook if isinstance(hook, dict) else {}


def _event_task(event: dict) -> str:
    hook = _event_hook(event)
    raw = hook.get("task") or hook.get("task_id") or event.get("task") or ""
    text = str(raw).strip().upper()
    return text if _TASK.fullmatch(text) else ""


def _event_agent(event: dict) -> str:
    hook = _event_hook(event)
    raw = hook.get("agent") or event.get("actor") or ""
    text = str(raw).strip().lower()
    return text if _AGENT.fullmatch(text) else ""


def _event_outcome(event: dict) -> str:
    hook = _event_hook(event)
    outcome = str(hook.get("outcome") or hook.get("status") or "").strip().lower()
    if outcome in _FAILED_OUTCOMES:
        return "failed"
    if hook.get("verified") is False:
        return "failed"
    if hook.get("verified") is True:
        return "verified"
    # Truthy ``evidence``/``verification`` dicts never imply verified; the
    # evidence gate decides from persisted manifests only.
    return ""


def _event_verified(event: dict, *, base: Path | None = None,
                    state: dict | None = None,
                    mode: str | None = None) -> bool:
    """Consumer-layer defensive recheck (never trusts truthy fields).

    Consumes the authoritative persisted gate conclusion from
    ``state["evidence_gates"][event_id]`` when present.  If absent and the
    event carries a manifest reference, recomputes through the same
    :func:`_evaluate_evidence_gate` validator (so tampered/missing manifests
    fail closed).  Without any manifest reference only the ``compat`` legacy
    exemption (``verified=True`` + ``audit_tag=legacy_unverified``) may
    project as verified; ``enforced`` returns ``False``.
    """
    hook = _event_hook(event)
    if _event_outcome(event) != "verified":
        return False
    effective_mode = _resolve_evidence_mode(
        mode, None, state if isinstance(state, dict) else None)
    event_id = str(event.get("id") or "")
    refs_present = bool(hook.get("evidence_ref") or hook.get("subagent_runs"))
    if isinstance(state, dict):
        gates = state.get("evidence_gates")
        if isinstance(gates, dict):
            persisted = gates.get(event_id)
            if isinstance(persisted, dict):
                status = str(persisted.get("status") or "").upper()
                audit_tag = str(persisted.get("audit_tag") or "")
                legacy_exempt = (bool(persisted.get("legacy_exempt"))
                                 or audit_tag == LEGACY_AUDIT_TAG)
                if status == subagent_evidence.EvidenceStatus.VALID.value:
                    return True
                if (status == subagent_evidence.EvidenceStatus.UNKNOWN.value
                        and legacy_exempt and effective_mode == "compat"
                        and not refs_present and hook.get("verified") is True):
                    return True
                return False
    if refs_present:
        if base is None:
            return False
        task = _event_task(event)
        if not task:
            return False
        computed = _evaluate_evidence_gate(
            Path(base), task=task, mode=effective_mode,
            moment=str(event.get("at") or _moment()),
            evidence_ref=hook.get("evidence_ref"),
            subagent_runs=hook.get("subagent_runs"),
            evidence_root=hook.get("evidence_root"), require=True)
        return (computed.get("status")
                == subagent_evidence.EvidenceStatus.VALID.value
                and bool(computed.get("verified")))
    # No manifest reference and no persisted conclusion: compat legacy only.
    if effective_mode != "compat" or hook.get("verified") is not True:
        return False
    gate = hook.get("gate")
    if isinstance(gate, dict):
        status = str(gate.get("status") or "").upper()
        if status not in ("", subagent_evidence.EvidenceStatus.UNKNOWN.value):
            return False
    return True


def _agent_result_events(root: Path) -> list[dict]:
    try:
        feed = shared_feed.read_feed(root, limit=500)
    except Exception:  # noqa: BLE001 - a broken feed is an empty feed
        return []
    rows = [item for item in (feed.get("events") or []) if item.get("category") == "agent_result"]
    rows.sort(key=lambda item: (str(item.get("at") or ""), str(item.get("id") or "")))
    return rows


def _read_task_state(root: Path, task: str) -> dict:
    data = _read_json(root / "task_states" / f"{task}.json")
    return data if isinstance(data, dict) else {}


def _read_claim(root: Path, task: str) -> dict | None:
    data = _read_json(root / "claims" / task / "owner.json")
    return data if isinstance(data, dict) else None


def _task_failures(task_state: dict) -> list[dict]:
    rows = task_state.get("failures")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


# --------------------------------------------------------------------------- #
# pools / candidate selection
# --------------------------------------------------------------------------- #
def _pool(root: Path, name: str, override: Iterable[Any] | None) -> list[str]:
    raw = override if override is not None else roles_scaffold.pool(root, name)
    result: list[str] = []
    for item in raw or ():
        who = str(item or "").strip().lower()
        if _AGENT.fullmatch(who) and who not in result:
            result.append(who)
    return result


def _pick_catfish(root: Path, *, exclude: Iterable[str] = (), override=None) -> str:
    skip = {str(name).strip().lower() for name in exclude}
    for name in _pool(root, "catfish", override):
        if name not in skip:
            return name
    return ""


def _pick_executor(root: Path, *, failed_agent: str = "", override=None,
                   workspace=None, now=None, process_alive=None,
                   window_title=None) -> str:
    pool = [name for name in _pool(root, "executor", override) if name != failed_agent]
    if not pool:
        return ""
    try:
        snapshot = liveness_sentinel.probe(
            root, workspace=workspace, now=_epoch(now),
            process_alive=process_alive, window_title=window_title)
        idle = [row["agent"] for row in snapshot.get("agents", [])
                if row.get("state") == liveness_sentinel.ONLINE_IDLE and not row.get("blocked")]
    except Exception:  # noqa: BLE001 - fall back to pool order
        idle = []
    for name in pool:
        if name in idle:
            return name
    return pool[0]


def _distill_constraints(failures: list[dict]) -> list[str]:
    constraints: list[str] = []
    for index, row in enumerate(failures, start=1):
        candidates: list[str] = []
        if isinstance(row.get("negative_constraints"), list):
            candidates.extend(str(item) for item in row["negative_constraints"])
        if row.get("constraint"):
            candidates.append(str(row["constraint"]))
        if row.get("reason"):
            candidates.append(f"avoid repeating: {row['reason']}")
        if not candidates:
            candidates.append(f"failure {index} on this task")
        for item in candidates:
            cleaned = _neutral_text(item)
            if cleaned and cleaned not in constraints:
                constraints.append(cleaned)
    return constraints[:20] or ["avoid repeating the failed approach"]


# --------------------------------------------------------------------------- #
# evaluate (read-only)
# --------------------------------------------------------------------------- #
def evaluate(root: str | os.PathLike, *, threshold: int = DEFAULT_FAILURE_THRESHOLD,
             workspace: str | os.PathLike | None = None, catfish_pool=None,
             executor_pool=None, now: object = None,
             evidence_mode: str | None = None, mode: str | None = None) -> dict:
    """Read-only projection: what the loop *would* challenge or destroy."""
    base = Path(root)
    state = load_state(base)
    explicit_mode = _explicit_evidence_mode(evidence_mode, mode)
    effective_mode = _resolve_evidence_mode(explicit_mode, None, state)
    processed = set(str(item) for item in state.get("processed_events", []))
    events = [item for item in _agent_result_events(base) if str(item.get("id") or "") not in processed]
    tasks = {task: dict(row) for task, row in state.get("tasks", {}).items() if isinstance(row, dict)}
    actions: list[dict] = []
    pending: list[dict] = []
    for event in events:
        task = _event_task(event)
        who = _event_agent(event)
        outcome = _event_outcome(event)
        if not task:
            pending.append({"event_id": event.get("id"), "task": "", "outcome": outcome,
                            "reason": "missing_task"})
            continue
        row = tasks.setdefault(task, {"consecutive_failures": 0, "failures": [],
                                      "challenge_ids": [], "destructions": []})
        verified = _event_verified(event, base=base, state=state,
                                   mode=effective_mode)
        pending.append({"event_id": event.get("id"), "task": task, "agent": who,
                        "outcome": outcome, "verified": verified})
        hook = _event_hook(event)
        rounds = state.get("rounds")
        round_record = rounds.get(task) if isinstance(rounds, dict) else None
        if hook.get("round_id") or hook.get("challenge_id"):
            effective_round = round_record if isinstance(round_record, dict) else {
                "task_id": task,
                "round_id": convergence_gate.next_round_id(
                    task, _existing_round_ids(state, task)),
            }
            stale_reason, _stale_round = _stale_round_reason(
                base, state, effective_round, hook)
            if stale_reason:
                actions.append({
                    "type": CONVERGENCE_GATE_ACTION, "task": task,
                    "round_id": effective_round.get("round_id"),
                    "status": "STALE_ROUND_EVENT",
                    "reason_code": stale_reason,
                })
                continue
        if outcome == "failed":
            row["consecutive_failures"] = int(row.get("consecutive_failures") or 0) + 1
            if row["consecutive_failures"] >= int(threshold):
                failed_agent = who
                candidate = _pick_executor(base, failed_agent=failed_agent,
                                           override=executor_pool, workspace=workspace, now=now)
                actions.append({
                    "type": DESTRUCTION_ACTION, "task": task,
                    "failed_agent": failed_agent, "new_candidate": candidate or None,
                    "consecutive_failures": row["consecutive_failures"],
                    "status": "DRY_RUN" if candidate else "NO_CANDIDATE",
                })
                row["consecutive_failures"] = 0
        elif outcome == "verified" and verified:
            row["consecutive_failures"] = 0
            blocked_reason = ""
            if isinstance(round_record, dict):
                if str(round_record.get("status") or "").upper() \
                        == convergence_gate.CONVERGED_DONE:
                    blocked_reason = "ROUND_ALREADY_CONVERGED"
                elif round_record.get("auto_evolution") is False:
                    blocked_reason = "AUTO_EVOLUTION_DISABLED"
                else:
                    verdict = convergence_gate.evaluate_convergence(
                        _convergence_snapshot(base, state, task, round_record))
                    if verdict.get("status") == convergence_gate.CONVERGED_DONE:
                        blocked_reason = "ROUND_ALREADY_CONVERGED"
                    elif verdict.get("auto_evolution") is False:
                        blocked_reason = str(
                            verdict.get("reason_code") or "AUTO_EVOLUTION_DISABLED")
            if blocked_reason:
                actions.append({
                    "type": CONVERGENCE_GATE_ACTION, "task": task,
                    "round_id": (round_record or {}).get("round_id"),
                    "status": "DERIVATION_BLOCKED",
                    "reason_code": blocked_reason,
                })
            else:
                target = _pick_catfish(base, exclude=[who] if who else [],
                                       override=catfish_pool)
                actions.append({
                    "type": CHALLENGE_ACTION, "task": task, "source_agent": who,
                    "target": target or None,
                    "status": "DRY_RUN" if target else "NO_CATFISH_CANDIDATE",
                })
    return {
        "schema": EVAL_SCHEMA,
        "at": _moment(now),
        "coord_root": str(base),
        "read_only": True,
        "threshold": int(threshold),
        "evidence_mode": effective_mode,
        "catfish_pool": _pool(base, "catfish", catfish_pool),
        "executor_pool": _pool(base, "executor", executor_pool),
        "pending_results": pending,
        "actions": actions,
        "tasks": tasks,
        "state_path": str(state_path(base)),
    }


# --------------------------------------------------------------------------- #
# process (explicit apply)
# --------------------------------------------------------------------------- #
def _archive_snapshot(root: Path, task: str, destruction_id: str, *, failed_agent: str,
                      failures: list[dict], constraints: list[str], moment: str) -> Path:
    path = _evolution_root(root) / ARCHIVE_DIR / task / f"{destruction_id}.json"
    payload = {
        "schema": ARCHIVE_SCHEMA,
        "destruction_id": destruction_id,
        "at": moment,
        "task": task,
        "failed_agent": failed_agent,
        "task_state": _read_task_state(root, task),
        "claim": _read_claim(root, task),
        "failures": failures,
        "negative_constraints": constraints,
        "note": "contaminated branch snapshot archived before reconstruction",
    }
    _write_once(path, payload)
    return path


def _update_task_state_for_destruction(root: Path, task: str, *, destruction_id: str,
                                       constraints: list[str], moment: str) -> None:
    from . import state_store

    def _mutate(existing: object) -> object:
        state = existing if isinstance(existing, dict) else {}
        return {
            **state,
            "task": task,
            "phase": "ready",
            "owner": "",
            "at": moment,
            "goal": str(state.get("goal") or task),
            "evidence": list(state.get("evidence") or []),
            "blocked_reason": f"CREATIVE_DESTRUCTION:{destruction_id}",
            "negative_constraints": list(constraints),
            "destruction_id": destruction_id,
            "next_action": "new candidate reconstructs from scratch; honor negative_constraints",
            "human_required": False,
            "stale_after_hours": state.get("stale_after_hours", 12),
        }

    state_store.update_task_state(root, task, _mutate)


def _trigger_destruction(root: Path, task: str, task_state: dict, failures: list[dict], *,
                         apply: bool, threshold: int, moment: str, epoch: float,
                         workspace, process_alive, window_title, executor_pool) -> dict:
    destruction_id = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8]
    last = failures[-1] if failures else {}
    failed_agent = str(last.get("agent") or "").strip().lower()
    if not _AGENT.fullmatch(failed_agent):
        failed_agent = ""
    constraints = _distill_constraints(failures)
    candidate = _pick_executor(root, failed_agent=failed_agent, override=executor_pool,
                               workspace=workspace, now=epoch, process_alive=process_alive,
                               window_title=window_title)
    archive_path = _evolution_root(root) / ARCHIVE_DIR / task / f"{destruction_id}.json"
    destruction_path = _evolution_root(root) / DESTRUCTION_DIR / f"{destruction_id}.json"
    action: dict[str, Any] = {
        "type": DESTRUCTION_ACTION,
        "task": task,
        "destruction_id": destruction_id,
        "failed_agent": failed_agent,
        "new_candidate": candidate or None,
        "negative_constraints": constraints,
        "threshold": int(threshold),
        "status": "DRY_RUN" if not apply else ("DESTRUCTION_EXECUTED" if candidate else "NO_CANDIDATE"),
    }
    if not apply:
        action["archive_ref"] = str(archive_path.relative_to(root).as_posix())
        return action

    _archive_snapshot(root, task, destruction_id, failed_agent=failed_agent,
                      failures=failures, constraints=constraints, moment=moment)
    released = {"released": False, "task": task, "reason": "no_claim"}
    if failed_agent:
        try:
            released = liveness_sentinel.release_claim(root, task=task, agent=failed_agent)
        except (OSError, ValueError) as exc:
            released = {"released": False, "task": task, "reason": type(exc).__name__}
    _update_task_state_for_destruction(root, task, destruction_id=destruction_id,
                                       constraints=constraints, moment=moment)

    handoff = None
    next_commands: list[str] = []
    if candidate:
        # ``handoff_brief`` refuses paths and shell-command markers; a failure
        # reason can legitimately mention a command, so only brief-safe lessons
        # are forwarded while the full list stays in the destruction record.
        brief_constraints: list[str] = []
        for item in constraints:
            try:
                role_contract._neutral(item, "negative_constraints")
            except ValueError:
                continue
            brief_constraints.append(item)
        handoff = role_contract.handoff_brief(
            liveness_sentinel.SUCCESSOR_ROLE,
            from_agent=failed_agent or "commander",
            to_agent=candidate,
            reason="creative destruction reconstruction",
            negative_constraints=brief_constraints or None,
            subagent_fanout={"required": True},
        )
        next_commands = [f"aep --coord-root {root} coord-claim --agent {candidate} --task {task}"]
    record = {
        "schema": DESTRUCTION_SCHEMA,
        "destruction_id": destruction_id,
        "at": moment,
        "task": task,
        "failed_agent": failed_agent,
        "new_candidate": candidate or None,
        "threshold": int(threshold),
        "archive_ref": str(archive_path.relative_to(root).as_posix()),
        "negative_constraints": constraints,
        "released_claim": released,
        "handoff": handoff,
        "next_commands": next_commands,
        "note": "old claim released; new candidate rebuilds from scratch honoring negative constraints",
    }
    _write_once(destruction_path, record)
    text = (
        f"[CREATIVE_DESTRUCTION] task={task} failed_agent={failed_agent or '-'} "
        f"new_candidate={candidate or '-'} destruction_id={destruction_id} "
        f"negative_constraints={'; '.join(constraints[:5])}"
    )
    event = conversation_journal.append_event(
        root, room=shared_feed.SHARED_ROOM, actor="system", source="system",
        kind="message", text=text,
        raw_hook={"origin": "evolution-loop", "type": DESTRUCTION_ACTION,
                  "destruction_id": destruction_id, "task": task,
                  "failed_agent": failed_agent, "target": candidate,
                  "negative_constraints": constraints,
                  "archive_ref": record["archive_ref"]},
    )
    action.update({
        "archive_ref": record["archive_ref"],
        "destruction_file": str(destruction_path.relative_to(root).as_posix()),
        "released_claim": released,
        "handoff": handoff,
        "feed_event_id": event["id"],
    })
    return action


# --------------------------------------------------------------------------- #
# convergence rounds + challenge_result projection (TASK-003B)
# --------------------------------------------------------------------------- #
def _flag(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value) if value is not None else False


def _audit_path(base: Path) -> Path:
    return _evolution_root(base) / AUDIT_DIR / "rounds.jsonl"


def _archive_records(base: Path, kind: str, records: list) -> None:
    """Append trimmed audit records to the append-only audit archive."""
    if not records:
        return
    path = _audit_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(
                {"kind": kind, "archived_at": _moment(),
                 "record": _json_safe(record)},
                ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _flush_archives(base: Path, archives: list[tuple[str, list]]) -> None:
    """Append trimmed audit records for a round-state commit."""
    for kind, records in archives:
        _archive_records(base, kind, records)


def _archive_checkpoint(base: Path) -> tuple[bool, int]:
    path = _audit_path(base)
    try:
        return True, path.stat().st_size
    except OSError:
        return False, 0


def _restore_archive(base: Path, checkpoint: tuple[bool, int]) -> None:
    """Best-effort rollback of the audit archive to ``checkpoint``."""
    existed, size = checkpoint
    path = _audit_path(base)
    try:
        if not existed:
            if path.exists():
                path.unlink()
            return
        if path.exists():
            with path.open("r+b") as handle:
                handle.truncate(size)
                handle.flush()
                os.fsync(handle.fileno())
    except OSError:
        pass


def _challenge_feed_event_id(challenge_id: str) -> str:
    """Deterministic feed event id derived from a challenge id (idempotent)."""
    text = str(challenge_id or "").strip()
    if not text:
        return ""
    prefix = text.rsplit("-", 1)[0]
    suffix = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    candidate = f"{prefix}-{suffix}"
    if conversation_journal.SAFE_EVENT.fullmatch(candidate):
        return candidate
    return ""


def _commit_round_state(base: Path, state: dict,
                        archives: list[tuple[str, list]], moment: str,
                        pending_writes: list[dict]) -> None:
    """Commit round state together with archive rows, challenge files and feed.

    Archive rows, challenge files and their deterministic feed announcements
    are written before ``save_state`` and rolled back if the commit fails, so
    a failed transaction leaves no orphan files or duplicate archive rows.
    """
    state["updated_at"] = moment
    checkpoint = _archive_checkpoint(base)
    created_files: list[Path] = []
    try:
        _flush_archives(base, archives)
        for item in pending_writes:
            challenge_path = (base / "legion" / "challenges"
                              / f"{item['payload']['id']}.json")
            challenge_existed = challenge_path.exists()
            legion_ledger.write_challenge(base, item["payload"])
            if not challenge_existed:
                created_files.append(challenge_path)
            feed_id = str(item.get("feed_event_id") or "")
            feed_path = (conversation_journal.archive_root(base) / "events"
                         / f"{feed_id}.json") if feed_id else None
            feed_existed = bool(feed_path is not None and feed_path.exists())
            feed_event = conversation_journal.append_event(
                base, room=shared_feed.SHARED_ROOM, actor="system",
                source="system", kind="message", text=item["text"],
                raw_hook=item["raw_hook"], event_id=feed_id or None)
            if feed_path is not None and not feed_existed:
                created_files.append(feed_path)
            action = item.get("action")
            if isinstance(action, dict):
                action["feed_event_id"] = feed_event["id"]
        save_state(base, state)
    except BaseException:
        _restore_archive(base, checkpoint)
        for path in reversed(created_files):
            try:
                path.unlink()
            except OSError:
                pass
        raise


def _existing_round_ids(state: Mapping, task: str) -> list[str]:
    ids: list[str] = []

    def add(value: object) -> None:
        text = str(value or "").strip()
        if text and text not in ids:
            ids.append(text)

    rounds = state.get("rounds")
    record = rounds.get(task) if isinstance(rounds, Mapping) else None
    if isinstance(record, Mapping):
        add(record.get("round_id"))
        for item in record.get("history") or []:
            add(item)
    history_map = state.get("round_history")
    if isinstance(history_map, Mapping):
        for old in history_map.get(task) or []:
            if isinstance(old, Mapping):
                add(old.get("round_id"))
                for item in old.get("history") or []:
                    add(item)
    challenge_rounds = state.get("challenge_rounds")
    if isinstance(challenge_rounds, Mapping):
        for entry in challenge_rounds.values():
            if isinstance(entry, Mapping) and entry.get("task_id") == task:
                add(entry.get("round_id"))
    return ids


def _ensure_round(state: dict, task: str, moment: str) -> dict:
    """Lazily create ``rounds[task]``; never overwrites an existing round."""
    rounds = state.get("rounds")
    if not isinstance(rounds, dict):
        rounds = {}
        state["rounds"] = rounds
    record = rounds.get(task)
    if not isinstance(record, dict) or not str(record.get("round_id") or "").strip():
        existing = _existing_round_ids(state, task)
        record = {
            "schema": ROUND_RECORD_SCHEMA,
            "task_id": task,
            "round_id": convergence_gate.next_round_id(task, existing),
            "status": "OPEN",
            "history": [],
            "overrides": [],
            "auto_evolution": True,
            "challenge_ids": [],
            "created_at": moment,
            "updated_at": moment,
        }
        rounds[task] = record
        return record
    record.setdefault("schema", ROUND_RECORD_SCHEMA)
    record.setdefault("task_id", task)
    if not isinstance(record.get("history"), list):
        record["history"] = []
    if not isinstance(record.get("overrides"), list):
        record["overrides"] = []
    if not isinstance(record.get("challenge_ids"), list):
        record["challenge_ids"] = []
    record.setdefault("auto_evolution", True)
    record.setdefault("created_at", moment)
    record.setdefault("updated_at", moment)
    return record


def _append_round_audit(state: dict, entry: dict) -> None:
    audit = state.get("round_audit")
    if not isinstance(audit, list):
        audit = []
        state["round_audit"] = audit
    audit.append(entry)


def _record_stale_event(state: dict, *, task: str, event_id: str,
                        event_round: str, current_round: str,
                        challenge_id: str, reason_code: str,
                        moment: str) -> None:
    stale = state.get("stale_round_events")
    if not isinstance(stale, list):
        stale = []
        state["stale_round_events"] = stale
    entry = {
        "event_id": event_id,
        "task_id": task,
        "round_id": event_round or None,
        "current_round_id": current_round or None,
        "challenge_id": challenge_id or None,
        "reason_code": reason_code,
        "at": moment,
    }
    stale.append(entry)
    _append_round_audit(state, {"kind": "stale_round_event", **entry})


_CHALLENGE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


def _read_challenge(base: Path, challenge_id: str) -> dict | None:
    if not challenge_id or not _CHALLENGE_ID.fullmatch(challenge_id):
        return None
    data = _read_json(base / "legion" / "challenges" / f"{challenge_id}.json")
    return data if isinstance(data, dict) else None


def _challenge_round_for(base: Path, state: Mapping, challenge_id: str,
                         payload: Mapping | None = None) -> str:
    # The loop's own issue registry is authoritative; the challenge file is
    # only a fallback for diagnostics (a tampered file must not move a
    # challenge into another round).
    mapping = state.get("challenge_rounds")
    entry = mapping.get(challenge_id) if isinstance(mapping, Mapping) else None
    if isinstance(entry, Mapping):
        raw = str(entry.get("round_id") or "").strip()
        if raw:
            return raw
    if isinstance(payload, Mapping):
        raw = str(payload.get("round_id") or "").strip()
        if raw:
            return raw
    if payload is None:
        loaded = _read_challenge(base, challenge_id)
        if isinstance(loaded, Mapping):
            return str(loaded.get("round_id") or "").strip()
    return ""


def _effective_identity(root: Path, name: str) -> bool:
    """True only for a well-formed agent identity known to the collaboration.

    Identities are exact values (no prefix/alias matching, see
    :mod:`agent_identity`).  When a roles scaffold exists, a name must be
    listed there (roles/agents/pools); the legacy bridge roster is only a
    fallback for roots without any scaffold, so unknown legacy names cannot
    be used to fake an independent third party.
    """
    if not name or not _AGENT.fullmatch(name):
        return False
    if not roles_scaffold.roles_path(root).is_file():
        # No scaffold at all: the legacy bridge roster remains the fallback.
        return name in agent_identity.LEGACY_BRIDGE_AGENTS
    roles = roles_scaffold.read_roles(root)
    known: set[str] = set()
    for key in ("roles", "agents"):
        mapping = roles.get(key)
        if isinstance(mapping, Mapping):
            known.update(str(item).strip().lower() for item in mapping)
    for pool in (roles.get("pools") or {}).values():
        if isinstance(pool, list):
            known.update(str(item).strip().lower() for item in pool
                         if str(item).strip())
    # A scaffold exists (even if empty or malformed): fail closed instead of
    # falling back to legacy roster names such as ``autoclaw``.
    return name in known


def _event_run_attempt(hook: Mapping) -> tuple[str, str]:
    run_id = str(hook.get("run_id") or "").strip()
    attempt_id = str(hook.get("attempt_id") or "").strip()
    ref = hook.get("evidence_ref")
    if isinstance(ref, Mapping):
        if not run_id:
            run_id = str(ref.get("run_id") or "").strip()
            if not run_id:
                roles = ref.get("roles")
                if isinstance(roles, Mapping):
                    impl = roles.get("implementer")
                    if isinstance(impl, Mapping):
                        run_id = str(impl.get("run_id") or "").strip()
                    elif isinstance(impl, str):
                        run_id = impl.strip()
                if not run_id:
                    primary = ref.get("primary")
                    if isinstance(primary, Mapping):
                        run_id = str(primary.get("run_id") or "").strip()
        if not attempt_id:
            attempt_id = str(ref.get("attempt_id") or "").strip()
    return run_id, attempt_id


def _project_challenge_result(base: Path, state: dict, *, event: dict,
                              event_id: str, task: str, who: str,
                              hook: Mapping, gate_record: Mapping,
                              moment: str) -> tuple[dict | None, bool]:
    """Project an explicit persisted ``challenge_result`` (VERIFIED).

    Authoritative chain (ChatGPT TASK-003B ruling): a validated agent_result
    event carrying ``challenge_id`` -> TASK-002 Evidence Gate VALID (already
    persisted in ``state["evidence_gates"][event_id]`` in this same
    transaction) -> challenge file / task / round / identity / heterogeneity
    validation -> one persisted record keyed by ``challenge_id``.

    Returns ``(record, stale)`` where ``stale`` is True only when the
    challenge belongs to an older round (audit-only stale event recorded);
    the caller must then stop convergence evaluation and derivation.

    Rejections and duplicates are audit-only and never touch the current
    round's convergence inputs.
    """
    challenge_id = str(hook.get("challenge_id") or "").strip()
    if not challenge_id:
        return None, False
    audit = {
        "kind": "challenge_result",
        "challenge_id": challenge_id,
        "task_id": task,
        "event_id": event_id,
        "at": moment,
    }

    def reject(reason_code: str, **extra) -> None:
        _append_round_audit(state, {**audit, "status": "REJECTED",
                                    "reason_code": reason_code, **extra})

    persisted = (state.get("evidence_gates") or {}).get(event_id)
    gate = persisted if isinstance(persisted, Mapping) else gate_record
    if not (isinstance(gate, Mapping)
            and str(gate.get("status") or "").upper() == "VALID"
            and convergence_gate.evidence_gate_trusted(gate)):
        reject("EVIDENCE_GATE_NOT_VALID",
               evidence_status=str((gate or {}).get("status") or "UNKNOWN"))
        return None, False

    payload = _read_challenge(base, challenge_id)
    if payload is None:
        reject("CHALLENGE_NOT_FOUND")
        return None, False
    registry = state.get("challenge_rounds")
    entry = registry.get(challenge_id) if isinstance(registry, Mapping) else None
    if not isinstance(entry, Mapping):
        # Only challenges issued by this loop (recorded in the same
        # transaction as the challenge file) may become VERIFIED results;
        # a hand-written or orphan challenge file is rejected.
        reject("CHALLENGE_NOT_ISSUED_BY_LOOP")
        return None, False
    if str(payload.get("kind") or "catfish_challenge") != "catfish_challenge":
        reject("INVALID_CHALLENGE")
        return None, False
    entry_task = str(entry.get("task_id") or "").strip().upper()
    entry_round = str(entry.get("round_id") or "").strip()
    entry_challenger = str(entry.get("challenger") or "").strip().lower()
    challenge_task = str(payload.get("task") or "").strip().upper()
    if challenge_task != task or entry_task != task:
        reject("CHALLENGE_TASK_MISMATCH", challenge_task=challenge_task or None)
        return None, False

    round_record = _ensure_round(state, task, moment)
    current_round = str(round_record.get("round_id") or "").strip()
    if not entry_round:
        reject("CHALLENGE_ROUND_UNKNOWN")
        return None, False
    file_round = str(payload.get("round_id") or "").strip()
    if file_round and file_round != entry_round:
        reject("CHALLENGE_DEFINITION_MISMATCH",
               registry_round_id=entry_round, challenge_round_id=file_round)
        return None, False
    challenge_round = entry_round
    if challenge_round != current_round:
        # Late response for an older round: old-round audit history only,
        # never a current-round convergence input.
        _record_stale_event(state, task=task, event_id=event_id,
                            event_round=challenge_round,
                            current_round=current_round,
                            challenge_id=challenge_id,
                            reason_code="CHALLENGE_ROUND_MISMATCH",
                            moment=moment)
        return None, True

    challenger = str(payload.get("target") or "").strip().lower()
    if entry_challenger and challenger != entry_challenger:
        reject("CHALLENGE_DEFINITION_MISMATCH",
               registry_challenger=entry_challenger, challenge_target=challenger)
        return None, False
    actor = str(event.get("actor") or "").strip().lower()
    responder = str(who or "").strip().lower()
    if actor and responder and actor != responder:
        reject("RESPONDER_IDENTITY_MISMATCH",
               event_actor=actor, hook_agent=responder)
        return None, False
    if not _effective_identity(base, challenger):
        reject("CHALLENGER_NOT_VALID", challenger=challenger or None)
        return None, False
    if not _effective_identity(base, responder):
        reject("INVALID_RESPONDER", responder=responder or None)
        return None, False
    if agent_identity.is_same(challenger, responder):
        reject("CHALLENGE_NOT_HETEROGENEOUS",
               challenger=challenger, responder=responder)
        return None, False

    results = state.get("challenge_results")
    if not isinstance(results, dict):
        results = {}
        state["challenge_results"] = results
    existing = results.get(challenge_id)
    if isinstance(existing, Mapping):
        _append_round_audit(state, {**audit, "status": "DUPLICATE",
                                    "reason_code": "DUPLICATE_CHALLENGE_RESULT",
                                    "verified_at": existing.get("verified_at")})
        return dict(existing), False

    run_id, attempt_id = _event_run_attempt(hook)
    blocking = (_flag(hook.get("challenge_blocking"))
                or _flag(payload.get("blocking")))
    record = {
        "schema": CHALLENGE_RESULT_SCHEMA,
        "challenge_id": challenge_id,
        "task_id": task,
        "round_id": challenge_round,
        "challenger": challenger,
        "responder": responder,
        "event_id": event_id,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "evidence_gate": "VALID",
        "evidence_status": str(gate.get("status") or "VALID").upper(),
        "manifest_sha256": gate.get("manifest_sha256"),
        "heterogeneous": True,
        "blocking": bool(blocking),
        "status": convergence_gate.CHALLENGE_VERIFIED,
        "audit_tag": gate.get("audit_tag"),
        "legacy_exempt": False,
        "verified_at": moment,
    }
    results[challenge_id] = record
    _append_round_audit(state, {**audit, "status": "PROJECTED",
                                "reason_code": "CHALLENGE_VERIFIED",
                                "round_id": challenge_round,
                                "challenger": challenger,
                                "responder": responder})
    return record, False


def _round_challenge_results(state: Mapping, task: str,
                             round_id: str) -> list[dict]:
    results = state.get("challenge_results")
    if not isinstance(results, Mapping):
        return []
    rows = [dict(record) for record in results.values()
            if isinstance(record, Mapping)
            and str(record.get("task_id") or "") == task
            and str(record.get("round_id") or "") == round_id]
    rows.sort(key=lambda item: (str(item.get("verified_at") or ""),
                                str(item.get("challenge_id") or "")))
    return rows


def _challenge_snapshot(records: list[dict]) -> dict | None:
    """Aggregate the round's challenge_result set for the convergence gate.

    Convergence consumes the whole current-round set (deduplicated by
    ``challenge_id`` key); any blocking verified result blocks convergence.
    """
    valid = [row for row in records
             if str(row.get("status") or "").upper()
             == convergence_gate.CHALLENGE_VERIFIED
             and str(row.get("evidence_gate") or "").upper() == "VALID"
             and not _flag(row.get("legacy_exempt"))
             and str(row.get("audit_tag") or "") != LEGACY_AUDIT_TAG]
    if not valid:
        return None
    blocking = [row for row in valid if _flag(row.get("blocking"))]
    if blocking:
        chosen = blocking[-1]
    else:
        eligible = [row for row in valid if _flag(row.get("heterogeneous"))]
        chosen = eligible[-1] if eligible else valid[-1]
    return {
        "challenge_id": chosen.get("challenge_id"),
        "round_id": chosen.get("round_id"),
        "status": chosen.get("status"),
        "heterogeneous": bool(_flag(chosen.get("heterogeneous"))),
        "blocking": bool(_flag(chosen.get("blocking"))),
        "audit_tag": chosen.get("audit_tag"),
        "legacy_exempt": bool(_flag(chosen.get("legacy_exempt"))),
        "verified_at": chosen.get("verified_at"),
    }


def _convergence_snapshot(base: Path, state: Mapping, task: str,
                          round_record: Mapping) -> dict:
    task_state = _read_task_state(base, task)
    phase = str(task_state.get("phase") or "").strip().lower()
    target_met = (task_state.get("target_met") is True
                  or phase in _CONVERGED_PHASES)
    blockers: list[str] = []
    raw_blockers = task_state.get("blockers")
    if isinstance(raw_blockers, list):
        blockers.extend(str(item).strip() for item in raw_blockers
                        if str(item).strip())
    blocked_reason = str(task_state.get("blocked_reason") or "").strip()
    if blocked_reason:
        blockers.append(blocked_reason)
    round_id = str(round_record.get("round_id") or "").strip()
    records = _round_challenge_results(state, task, round_id)
    return {
        "task_id": task,
        "round_id": round_id,
        "status": round_record.get("status"),
        "target_met": bool(target_met),
        "latest_challenge": _challenge_snapshot(records),
        "blockers": blockers,
        "independence_violation": task_state.get("independence_violation") is True,
    }


def _evaluate_round(base: Path, state: dict, task: str, round_record: dict,
                    moment: str, *, apply: bool) -> tuple[dict | None, dict]:
    """Evaluate convergence inside the transaction; action only on transition."""
    snapshot = _convergence_snapshot(base, state, task, round_record)
    result = convergence_gate.evaluate_convergence(snapshot)
    round_id = str(round_record.get("round_id") or "").strip()
    status = str(round_record.get("status") or "OPEN").upper()
    if result["status"] == convergence_gate.CONVERGED_DONE:
        if status == convergence_gate.CONVERGED_DONE:
            return None, result  # sticky: already converged, late events never reopen
        round_record["status"] = convergence_gate.CONVERGED_DONE
        round_record["auto_evolution"] = False
        round_record["converged_at"] = moment
        round_record["convergence_reason"] = result["reason_code"]
        round_record["updated_at"] = moment
        _append_round_audit(state, {
            "kind": "convergence_transition",
            "task_id": task,
            "round_id": round_id,
            "from": status,
            "to": convergence_gate.CONVERGED_DONE,
            "reason_code": result["reason_code"],
            "at": moment,
        })
        return {
            "type": CONVERGENCE_GATE_ACTION,
            "task": task,
            "round_id": round_id,
            "status": convergence_gate.CONVERGED_DONE,
            "reason_code": result["reason_code"],
            "convergence": result,
            "applied": bool(apply),
        }, result
    if result["status"] == convergence_gate.NEEDS_CHALLENGE:
        if status != convergence_gate.NEEDS_CHALLENGE:
            round_record["status"] = convergence_gate.NEEDS_CHALLENGE
            round_record["updated_at"] = moment
        round_record["last_convergence_reason"] = result["reason_code"]
    return None, result


def _stale_round_reason(base: Path, state: Mapping, round_record: Mapping,
                        hook: Mapping) -> tuple[str, str]:
    current = str(round_record.get("round_id") or "").strip()
    event_round = str(hook.get("round_id") or "").strip()
    challenge_id = str(hook.get("challenge_id") or "").strip()
    if challenge_id:
        # Only the loop's own issue registry decides round staleness; an
        # unregistered / tampered challenge is rejected by projection instead.
        registry = state.get("challenge_rounds")
        entry = registry.get(challenge_id) if isinstance(registry, Mapping) else None
        if isinstance(entry, Mapping):
            entry_task = str(entry.get("task_id") or "").strip().upper()
            round_task = str(round_record.get("task_id") or "").strip().upper()
            if not (entry_task and round_task and entry_task != round_task):
                challenge_round = str(entry.get("round_id") or "").strip()
                if challenge_round and current and challenge_round != current:
                    # Even when the event claims the current round id, a
                    # challenge issued for an older round is stale.
                    return "STALE_ROUND_EVENT", challenge_round
    if event_round and current and event_round != current:
        return "STALE_ROUND_EVENT", event_round
    return "", ""


def _derivation_decision(round_record: Mapping, event: Mapping,
                         gate_record: Mapping, hook: Mapping) -> dict:
    event_round = str(hook.get("round_id") or "").strip()
    trusted_gate = (gate_record
                    if convergence_gate.evidence_gate_trusted(gate_record)
                    else None)
    return convergence_gate.should_derive_challenge(
        round_record,
        {"round_id": event_round or None,
         "verified": True,
         "evidence_gate": trusted_gate,
         # TASK-002 compat boundary: legacy compat events may still derive a
         # challenge (existing behaviour), but can never become a VERIFIED
         # challenge_result or satisfy convergence (projection enforces it).
         "legacy_unverified": False},
        current_round_id=str(round_record.get("round_id") or ""),
    )


def _bound_round_state(state: dict) -> list[tuple[str, list]]:
    """Apply retention bounds and return overflow for post-commit archiving."""
    archives: list[tuple[str, list]] = []

    def bound(items: object, limit: int, kind: str) -> list:
        if not isinstance(items, list):
            return []
        limit = max(1, int(limit))
        if len(items) <= limit:
            return list(items)
        overflow = items[: len(items) - limit]
        kept = items[len(items) - limit:]
        if overflow:
            archives.append((kind, overflow))
        return list(kept)

    rounds = state.get("rounds")
    current_rounds: set[tuple[str, str]] = set()
    if isinstance(rounds, dict):
        for task, record in rounds.items():
            if not isinstance(record, dict):
                continue
            if record.get("round_id"):
                current_rounds.add((str(task), str(record["round_id"])))
            record["history"] = bound(
                record.get("history"), MAX_ROUND_HISTORY, "round_history")
            record["overrides"] = bound(
                record.get("overrides"), MAX_ROUND_OVERRIDES, "round_overrides")
            record["challenge_ids"] = bound(
                record.get("challenge_ids"), MAX_CHALLENGE_RESULTS,
                "round_challenge_ids")
    history_map = state.get("round_history")
    if isinstance(history_map, dict):
        for task, rows in list(history_map.items()):
            if isinstance(rows, list):
                history_map[task] = bound(
                    rows, MAX_ROUND_HISTORY_RECORDS, "round_history_records")
    results = state.get("challenge_results")
    if isinstance(results, dict) and len(results) > MAX_CHALLENGE_RESULTS:
        # Current-round and blocking results are never evicted: dropping a
        # blocking result could otherwise flip a blocked round to converged.
        protected = {
            key for key, record in results.items()
            if isinstance(record, Mapping) and (
                (str(record.get("task_id") or ""),
                 str(record.get("round_id") or "")) in current_rounds
                or _flag(record.get("blocking")))
        }
        removable = sorted(
            (key for key in results if key not in protected),
            key=lambda key: (
                str((results[key] or {}).get("verified_at") or "")
                if isinstance(results[key], Mapping) else "",
                str(key),
            ),
        )
        overflow_count = max(0, len(results) - MAX_CHALLENGE_RESULTS)
        overflow_keys = removable[:overflow_count]
        overflow = [results.pop(key) for key in overflow_keys]
        if overflow:
            archives.append(("challenge_results", overflow))
    registry = state.get("challenge_rounds")
    if isinstance(registry, dict) and len(registry) > MAX_CHALLENGE_RESULTS:
        protected_ids = {
            cid for cid, entry in registry.items()
            if isinstance(entry, Mapping) and (
                (str(entry.get("task_id") or ""),
                 str(entry.get("round_id") or "")) in current_rounds)
        }
        removable = sorted(
            (cid for cid in registry if cid not in protected_ids),
            key=lambda cid: (
                str((registry[cid] or {}).get("created_at") or "")
                if isinstance(registry[cid], Mapping) else "",
                str(cid),
            ),
        )
        overflow_count = max(0, len(registry) - MAX_CHALLENGE_RESULTS)
        overflow = [registry.pop(cid) for cid in removable[:overflow_count]]
        if overflow:
            archives.append(("challenge_rounds", overflow))
    for key, limit, kind in (("round_audit", MAX_ROUND_AUDIT, "round_audit"),
                             ("stale_round_events", MAX_STALE_ROUND_EVENTS,
                              "stale_round_events")):
        if isinstance(state.get(key), list):
            state[key] = bound(state[key], limit, kind)
    return archives


def _issue_challenge(root: Path, task: str, event: dict, *, apply: bool, moment: str,
                     catfish_pool, exclude: Iterable[str] = (),
                     round_id: str = "", state: dict | None = None,
                     pending: list | None = None) -> dict:
    source_agent = _event_agent(event)
    hook = _event_hook(event)
    evidence = [str(item) for item in (hook.get("evidence") or []) if str(item).strip()]
    target = _pick_catfish(root, exclude=list(exclude), override=catfish_pool)
    action: dict[str, Any] = {
        "type": CHALLENGE_ACTION,
        "task": task,
        "source_agent": source_agent,
        "source_event": event.get("id"),
        "target": target or None,
        "status": "DRY_RUN" if not apply else ("CHALLENGE_CREATED" if target else "NO_CATFISH_CANDIDATE"),
    }
    if not apply or not target:
        return action
    payload = legion_ledger.build_challenge(
        agent=target,
        reason=f"verified result on {task} needs an independent falsification attempt",
        alternative="an alternative explanation or a cheaper counter-example",
        predicted_signature=f"task={task} result is reproducible from its evidence",
        cheapest_test=f"re-run the cheapest check for {task} and compare against the submitted evidence",
        stop_condition="the catfish answers with a cheap experiment or counter-evidence",
        evidence=evidence or [f"agent_result:{event.get('id')}"],
        task=task,
        round_id=round_id,
    )
    if state is not None and round_id:
        challenge_rounds = state.get("challenge_rounds")
        if not isinstance(challenge_rounds, dict):
            challenge_rounds = {}
            state["challenge_rounds"] = challenge_rounds
        challenge_rounds[payload["id"]] = {
            "challenge_id": payload["id"],
            "task_id": task,
            "round_id": round_id,
            "challenger": target,
            "event_id": event.get("id"),
            "created_at": moment,
        }
    text = (
        f"[CATFISH_CHALLENGE] task={task} source_agent={source_agent or '-'} "
        f"target={target} challenge_id={payload['id']} "
        f"cheapest_test={payload['cheapest_test']}"
    )
    feed_hook = {
        "origin": "evolution-loop", "type": CHALLENGE_ACTION,
        "challenge_id": payload["id"], "task": task,
        "source_agent": source_agent, "target": target,
        "source_event": event.get("id"),
        # A falsification challenge is a high-difficulty dispatch:
        # the receiver should fan out subagents inside its own
        # session (implementer / verifier / self_critic) and submit
        # only the converged counter-evidence to the shared bus.
        "subagent_fanout": role_contract.subagent_fanout_spec(True),
    }
    feed_id = _challenge_feed_event_id(payload["id"])
    action.update({
        "challenge_id": payload["id"],
        "challenge_file": f"legion/challenges/{payload['id']}.json",
    })
    if feed_id:
        action["feed_event_id"] = feed_id
    item = {"payload": payload, "text": text, "raw_hook": feed_hook,
            "feed_event_id": feed_id, "action": action}
    if pending is not None:
        # Deferred: the file and the feed announcement are written by the
        # transaction helper so a failed save leaves no orphan challenge.
        pending.append(item)
        return action
    _write_challenge_side_effects(root, item)
    return action


def _write_challenge_side_effects(root: Path, item: dict) -> None:
    """Write a challenge file and append its feed announcement."""
    legion_ledger.write_challenge(root, item["payload"])
    feed_event = conversation_journal.append_event(
        root, room=shared_feed.SHARED_ROOM, actor="system", source="system",
        kind="message", text=item["text"], raw_hook=item["raw_hook"],
        event_id=item.get("feed_event_id") or None)
    action = item.get("action")
    if isinstance(action, dict):
        action["feed_event_id"] = feed_event["id"]


def process(root: str | os.PathLike, *, apply: bool = False,
            threshold: int = DEFAULT_FAILURE_THRESHOLD,
            workspace: str | os.PathLike | None = None, now: object = None,
            process_alive=None, window_title=None,
            catfish_pool=None, executor_pool=None,
            evidence_mode: str | None = None, mode: str | None = None) -> dict:
    """Evaluate unprocessed agent results and (with ``apply=True``) act on them.

    Without ``apply`` this is a read-only projection: no state, challenge,
    archive, claim or feed write happens.  With ``apply`` every write runs
    under ``evolution/.lock``; the evidence gate is evaluated inside that
    critical section and its conclusion is persisted together with the
    ``processed_events`` projection in one ``save_state`` transaction.
    """
    base = Path(root)
    moment = _moment(now)
    epoch = _epoch(now)
    threshold = int(threshold)
    if threshold < 1:
        raise ValueError("threshold must be at least 1")
    explicit_mode = _explicit_evidence_mode(evidence_mode, mode)
    pending_writes: list[dict] = []

    def run(state: dict) -> tuple[list[dict], list[str]]:
        effective_mode = _resolve_evidence_mode(explicit_mode, None, state)
        processed = list(str(item) for item in state.get("processed_events", []))
        seen = set(processed)
        events = [item for item in _agent_result_events(base)
                  if str(item.get("id") or "") not in seen]
        tasks = state.setdefault("tasks", {})
        gates = state.get("evidence_gates")
        if not isinstance(gates, dict):
            gates = {}
            state["evidence_gates"] = gates
        supervisor = state.get("supervisor_review")
        if not isinstance(supervisor, list):
            supervisor = []
            state["supervisor_review"] = supervisor
        if not isinstance(state.get("rounds"), dict):
            state["rounds"] = {}
        if not isinstance(state.get("challenge_results"), dict):
            state["challenge_results"] = {}
        if not isinstance(state.get("challenge_rounds"), dict):
            state["challenge_rounds"] = {}
        actions: list[dict] = []
        handled: list[str] = []
        for event in events:
            event_id = str(event.get("id") or "")
            task = _event_task(event)
            who = _event_agent(event)
            outcome = _event_outcome(event)
            if not task:
                actions.append({"type": "IGNORED", "event": event_id,
                                "status": "MISSING_TASK" if apply else "DRY_RUN"})
                if apply:
                    handled.append(event_id)
                continue
            hook = _event_hook(event)
            # Round staleness applies to every outcome (verified or failed) and
            # is decided before any task row, evidence gate or supervisor
            # review write: a late event for an older round must only write
            # old-round audit history, never touch the current round.
            round_record = None
            if hook.get("round_id") or hook.get("challenge_id"):
                rounds = state.get("rounds")
                current = rounds.get(task) if isinstance(rounds, dict) else None
                if isinstance(current, dict) and str(current.get("round_id") or "").strip():
                    effective_round = current
                else:
                    effective_round = {
                        "task_id": task,
                        "round_id": convergence_gate.next_round_id(
                            task, _existing_round_ids(state, task)),
                    }
                stale_reason, stale_round = _stale_round_reason(
                    base, state, effective_round, hook)
                if stale_reason:
                    _record_stale_event(
                        state, task=task, event_id=event_id,
                        event_round=stale_round,
                        current_round=str(effective_round.get("round_id") or ""),
                        challenge_id=str(hook.get("challenge_id") or ""),
                        reason_code=stale_reason, moment=moment)
                    actions.append({
                        "type": CONVERGENCE_GATE_ACTION,
                        "task": task,
                        "agent": who,
                        "event_id": event_id,
                        "round_id": effective_round.get("round_id"),
                        "status": "STALE_ROUND_EVENT",
                        "reason_code": stale_reason,
                        "applied": bool(apply),
                    })
                    if apply:
                        handled.append(event_id)
                    continue
                round_record = _ensure_round(state, task, moment)
            row = tasks.setdefault(task, {"consecutive_failures": 0, "failures": [],
                                          "challenge_ids": [], "destructions": []})
            row.setdefault("failures", [])
            row.setdefault("challenge_ids", [])
            row.setdefault("destructions", [])
            gate = _evaluate_evidence_gate(
                base, task=task, mode=effective_mode, moment=moment,
                evidence_ref=hook.get("evidence_ref"),
                subagent_runs=hook.get("subagent_runs"),
                evidence_root=hook.get("evidence_root"),
                require=(outcome == "verified"))
            gate_record = _gate_record(gate)
            gates[event_id] = gate_record
            if gate.get("disposition") == DISPOSITION_SUPERVISOR:
                supervisor.append({
                    "event_id": event_id,
                    "task": task,
                    "agent": who,
                    "status": gate["status"],
                    "reason_code": gate["reason_code"],
                    "evidence_reason_code": gate.get("evidence_reason_code"),
                    "disposition": DISPOSITION_SUPERVISOR,
                    "rule": "subagent_evidence_gate",
                    "mode": effective_mode,
                    "manifest_sha256": gate.get("manifest_sha256"),
                    "at": moment,
                })
            if outcome == "failed":
                if hook.get("challenge_id"):
                    _append_round_audit(state, {
                        "kind": "challenge_result",
                        "challenge_id": str(hook.get("challenge_id")),
                        "task_id": task,
                        "event_id": event_id,
                        "status": "REJECTED",
                        "reason_code": "EVENT_NOT_VERIFIED",
                        "at": moment,
                    })
                record = {
                    "agent": who,
                    "reason": str(hook.get("reason") or event.get("text") or "")[:300],
                    "at": str(event.get("at") or moment),
                    "event_id": event_id,
                    "negative_constraints": [str(item) for item in
                                             (hook.get("negative_constraints") or [])
                                             if str(item).strip()],
                }
                row["failures"].append(record)
                row["consecutive_failures"] = int(row.get("consecutive_failures") or 0) + 1
                if row["consecutive_failures"] >= threshold:
                    action = _trigger_destruction(
                        base, task, _read_task_state(base, task), list(row["failures"]),
                        apply=apply, threshold=threshold, moment=moment, epoch=epoch,
                        workspace=workspace, process_alive=process_alive,
                        window_title=window_title, executor_pool=executor_pool)
                    actions.append(action)
                    if apply:
                        row["destructions"].append(action["destruction_id"])
                        row["consecutive_failures"] = 0
                else:
                    actions.append({
                        "type": "FAILURE_RECORDED", "task": task, "agent": who,
                        "consecutive_failures": row["consecutive_failures"],
                        "threshold": threshold,
                        "status": "RECORDED" if apply else "DRY_RUN",
                    })
            elif outcome == "verified":
                if _event_verified(event, base=base, state=state,
                                   mode=effective_mode):
                    if round_record is None:
                        round_record = _ensure_round(state, task, moment)
                    # Order matters (Google TASK-003A ruling): the gate
                    # conclusion for this event is already persisted in
                    # ``gates[event_id]`` above; only then may the
                    # challenge_result projection and convergence gate run.
                    _, projection_stale = _project_challenge_result(
                        base, state, event=event, event_id=event_id,
                        task=task, who=who, hook=hook,
                        gate_record=gates[event_id], moment=moment)
                    if projection_stale:
                        actions.append({
                            "type": CONVERGENCE_GATE_ACTION,
                            "task": task,
                            "agent": who,
                            "event_id": event_id,
                            "round_id": round_record.get("round_id"),
                            "status": "STALE_ROUND_EVENT",
                            "reason_code": "STALE_ROUND_EVENT",
                            "applied": bool(apply),
                        })
                    else:
                        row["consecutive_failures"] = 0
                        convergence_action, convergence_result = _evaluate_round(
                            base, state, task, round_record, moment, apply=apply)
                        if convergence_action is not None:
                            actions.append(convergence_action)
                        elif (convergence_result.get("status")
                              == convergence_gate.NEEDS_CHALLENGE
                              and convergence_result.get("auto_evolution") is False):
                            actions.append({
                                "type": CONVERGENCE_GATE_ACTION,
                                "task": task,
                                "agent": who,
                                "event_id": event_id,
                                "round_id": round_record.get("round_id"),
                                "status": "DERIVATION_BLOCKED",
                                "reason_code": convergence_result["reason_code"],
                                "mode": effective_mode,
                                "applied": bool(apply),
                            })
                        else:
                            decision = _derivation_decision(
                                round_record, event, gate_record, hook)
                            if decision["derive"] and round_record.get("auto_evolution") is False:
                                actions.append({
                                    "type": CONVERGENCE_GATE_ACTION,
                                    "task": task,
                                    "agent": who,
                                    "event_id": event_id,
                                    "round_id": round_record.get("round_id"),
                                    "status": "DERIVATION_BLOCKED",
                                    "reason_code": "AUTO_EVOLUTION_DISABLED",
                                    "mode": effective_mode,
                                    "applied": bool(apply),
                                })
                            elif decision["derive"]:
                                action = _issue_challenge(
                                    base, task, event, apply=apply, moment=moment,
                                    catfish_pool=catfish_pool,
                                    exclude=[who] if who else [],
                                    round_id=str(round_record.get("round_id") or ""),
                                    state=state, pending=pending_writes)
                                actions.append(action)
                                if apply and action.get("challenge_id"):
                                    row["challenge_ids"].append(action["challenge_id"])
                                    round_record["challenge_ids"].append(
                                        action["challenge_id"])
                            else:
                                actions.append({
                                    "type": CONVERGENCE_GATE_ACTION,
                                    "task": task,
                                    "agent": who,
                                    "event_id": event_id,
                                    "round_id": round_record.get("round_id"),
                                    "status": "DERIVATION_BLOCKED",
                                    "reason_code": decision["reason_code"],
                                    "mode": effective_mode,
                                    "applied": bool(apply),
                                })
                else:
                    row["evidence_status"] = gate["status"]
                    row["evidence_reason_code"] = gate["reason_code"]
                    if hook.get("challenge_id"):
                        _append_round_audit(state, {
                            "kind": "challenge_result",
                            "challenge_id": str(hook.get("challenge_id")),
                            "task_id": task,
                            "event_id": event_id,
                            "status": "REJECTED",
                            "reason_code": "EVIDENCE_GATE_NOT_VALID",
                            "at": moment,
                        })
                    actions.append({
                        "type": "EVIDENCE_GATE",
                        "task": task,
                        "agent": who,
                        "event_id": event_id,
                        "status": gate["disposition"],
                        "evidence_status": gate["status"],
                        "reason_code": gate["reason_code"],
                        "mode": effective_mode,
                        "applied": bool(apply),
                    })
            if apply:
                handled.append(event_id)
        return actions, handled

    if not apply:
        state = load_state(base)
        effective_mode = _resolve_evidence_mode(explicit_mode, None, state)
        projected = copy.deepcopy(state)
        actions, _ = run(projected)
        return {
            "schema": SCHEMA,
            "at": moment,
            "coord_root": str(base),
            "apply": False,
            "dry_run": True,
            "threshold": threshold,
            "evidence_mode": effective_mode,
            "processed": 0,
            "actions": actions,
            "state_path": str(state_path(base)),
            "tasks": state.get("tasks", {}),
            "rounds": projected.get("rounds", {}),
            "challenge_results": projected.get("challenge_results", {}),
            "note": "read-only evaluation; pass apply=True (CLI --apply) to act",
        }

    with workspace_lock(_lock_path(base), timeout=30.0):
        state = load_state(base)
        effective_mode = _resolve_evidence_mode(explicit_mode, None, state)
        actions, handled = run(state)
        processed = [str(item) for item in state.get("processed_events", [])]
        for event_id in handled:
            if event_id and event_id not in processed:
                processed.append(event_id)
        processed = processed[-MAX_PROCESSED:]
        state["processed_events"] = processed
        gates = state.get("evidence_gates")
        if isinstance(gates, dict):
            keep = set(processed)
            state["evidence_gates"] = {
                key: value for key, value in gates.items() if key in keep}
        reviews = state.get("supervisor_review")
        if isinstance(reviews, list):
            seen_reviews: set[str] = set()
            bounded: list = []
            for item in reversed(reviews):
                key = item.get("event_id") if isinstance(item, dict) else None
                if key and key in seen_reviews:
                    continue
                if key:
                    seen_reviews.add(key)
                bounded.append(item)
            state["supervisor_review"] = list(reversed(bounded))[-MAX_PROCESSED:]
        archives = _bound_round_state(state)
        _commit_round_state(base, state, archives, moment, pending_writes)
    return {
        "schema": SCHEMA,
        "at": moment,
        "coord_root": str(base),
        "apply": True,
        "dry_run": False,
        "threshold": threshold,
        "evidence_mode": effective_mode,
        "processed": len(handled),
        "actions": actions,
        "state_path": str(state_path(base)),
        "tasks": state.get("tasks", {}),
        "rounds": state.get("rounds", {}),
        "challenge_results": state.get("challenge_results", {}),
    }


def force_round(root: str | os.PathLike, task: str, *, actor: str,
                reason: str, now: object = None) -> dict:
    """Open a brand-new convergence round for ``task`` (``--force-round``).

    Creates a fresh round id, records ``previous_round_id`` and the human
    actor/reason, keeps ``inherits_verified=False`` and preserves the old
    round record (including its evidence and overrides) under
    ``state["round_history"][task]``; old-round evidence is never rewritten.
    """
    base = Path(root)
    task_id = _task(task)
    actor_text = str(actor or "").strip()
    reason_text = str(reason or "").strip()
    if not actor_text or not reason_text:
        raise ValueError("--force-round requires both --force-actor and --force-reason")
    moment = _moment(now)
    with workspace_lock(_lock_path(base), timeout=30.0):
        state = load_state(base)
        rounds = state.get("rounds")
        if not isinstance(rounds, dict):
            rounds = {}
            state["rounds"] = rounds
        current = rounds.get(task_id)
        existing_ids = _existing_round_ids(state, task_id)
        old_snapshot: dict | None = None
        if not isinstance(current, dict) or not str(current.get("round_id") or "").strip():
            # No round has been opened yet: --force-round simply opens the
            # first clean round (no predecessor, no inherited evidence).
            new_record = {
                "schema": ROUND_RECORD_SCHEMA,
                "kind": "force_round",
                "task_id": task_id,
                "round_id": convergence_gate.next_round_id(task_id, existing_ids),
                "previous_round_id": None,
                "round_index": 1,
                "status": "OPEN",
                "created_at": moment,
                "updated_at": moment,
                "actor": actor_text,
                "reason": reason_text,
                "inherits_verified": False,
                "auto_evolution": True,
                "history": [],
                "overrides": [],
                "challenge_ids": [],
            }
        else:
            new_record = convergence_gate.force_round(
                current, actor=actor_text, reason=reason_text, now=moment,
                existing_round_ids=existing_ids)
            new_record.update({
                "schema": ROUND_RECORD_SCHEMA,
                "kind": "force_round",
                "overrides": [],
                "challenge_ids": [],
                "updated_at": moment,
            })
            old_snapshot = json.loads(json.dumps(current))
        if old_snapshot is not None:
            history_map = state.get("round_history")
            if not isinstance(history_map, dict):
                history_map = {}
                state["round_history"] = history_map
            rows = history_map.get(task_id)
            if not isinstance(rows, list):
                rows = []
                history_map[task_id] = rows
            rows.append(old_snapshot)
        rounds[task_id] = new_record
        _append_round_audit(state, {
            "kind": "force_round",
            "task_id": task_id,
            "round_id": new_record["round_id"],
            "previous_round_id": new_record.get("previous_round_id"),
            "actor": actor_text,
            "reason": reason_text,
            "inherits_verified": False,
            "at": moment,
        })
        archives = _bound_round_state(state)
        _commit_round_state(base, state, archives, moment, [])
    return {
        "schema": SCHEMA,
        "kind": "force_round",
        "task_id": task_id,
        "round_id": new_record["round_id"],
        "previous_round_id": new_record.get("previous_round_id"),
        "round_index": new_record.get("round_index"),
        "status": new_record.get("status"),
        "inherits_verified": False,
        "auto_evolution": new_record.get("auto_evolution"),
        "history": list(new_record.get("history") or []),
        "actor": actor_text,
        "reason": reason_text,
        "at": moment,
        "round": new_record,
        "state_path": str(state_path(base)),
    }


def record_override(root: str | os.PathLike, *, task: str,
                    round_id: str | None = None, actor: str, reason: str,
                    rule: str, before: str, after: str,
                    continue_auto_evolution: bool = False,
                    authorization_source: str | None = None,
                    now: object = None) -> dict:
    """Record an audit-only human override ruling against a round.

    The round status and original evidence are never modified; the ruling is
    appended to the round's bounded ``overrides`` audit trail (overflow is
    archived).  Forging VERIFIED/VALID/CONVERGED_DONE is rejected by the
    policy module; a mismatch between ``round_id`` and the current round is
    rejected fail-closed.
    """
    base = Path(root)
    task_id = _task(task)
    moment = _moment(now)
    with workspace_lock(_lock_path(base), timeout=30.0):
        state = load_state(base)
        rounds = state.get("rounds")
        if not isinstance(rounds, dict):
            rounds = {}
            state["rounds"] = rounds
        record = rounds.get(task_id)
        if not isinstance(record, dict) or not str(record.get("round_id") or "").strip():
            raise convergence_gate.OverrideRejected(
                f"no convergence round exists for {task_id}",
                reason_code="ROUND_NOT_FOUND")
        current_round = str(record.get("round_id") or "").strip()
        requested_round = str(round_id or "").strip()
        if requested_round and requested_round != current_round:
            raise convergence_gate.OverrideRejected(
                f"round mismatch: target {requested_round} is not the current "
                f"round {current_round}",
                reason_code="ROUND_MISMATCH")
        override_input = {
            "actor": actor,
            "reason": reason,
            "rule": rule,
            "before": before,
            "after": after,
            "continue_auto_evolution": bool(continue_auto_evolution),
            "authorization_source": authorization_source,
            "target_task_id": task_id,
            "target_round_id": current_round,
            "timestamp": moment,
        }
        updated = convergence_gate.apply_override(record, override_input, now=moment)
        updated["schema"] = ROUND_RECORD_SCHEMA
        updated["task_id"] = task_id
        updated["updated_at"] = moment
        rounds[task_id] = updated
        override_record = (updated["overrides"][-1]
                           if updated.get("overrides") else None)
        _append_round_audit(state, {
            "kind": "override",
            "task_id": task_id,
            "round_id": current_round,
            "override_id": (override_record or {}).get("override_id"),
            "actor": (override_record or {}).get("actor"),
            "reason": (override_record or {}).get("reason"),
            "rule": (override_record or {}).get("rule"),
            "before": (override_record or {}).get("before"),
            "after": (override_record or {}).get("after"),
            "continue_auto_evolution": updated.get("auto_evolution"),
            "at": moment,
        })
        archives = _bound_round_state(state)
        _commit_round_state(base, state, archives, moment, [])
    return {
        "schema": SCHEMA,
        "kind": "override",
        "task_id": task_id,
        "round_id": current_round,
        "round_status": updated.get("status"),
        "auto_evolution": updated.get("auto_evolution"),
        "override": override_record,
        "overrides": list(updated.get("overrides") or []),
        "state_path": str(state_path(base)),
    }


def run_loop(root: str | os.PathLike, *, apply: bool = False, once: bool = True,
             interval: float = 2.0, stop_event: threading.Event | None = None,
             threshold: int = DEFAULT_FAILURE_THRESHOLD, workspace=None,
             stream=None, process_alive=None, window_title=None,
             evidence_mode: str | None = None, mode: str | None = None) -> int:
    """One pass (``once=True``) or a watch loop until stopped; returns exit code."""
    import sys

    from . import wake_daemon

    base = Path(root)
    stream = stream or sys.stdout
    stop = stop_event or threading.Event()
    try:
        while not stop.is_set():
            report = process(base, apply=apply, threshold=threshold, workspace=workspace,
                             process_alive=process_alive, window_title=window_title,
                             evidence_mode=evidence_mode, mode=mode)
            report["status"] = "EVOLUTION_PASS"
            print(json.dumps(report, ensure_ascii=False), file=stream, flush=True)
            if once:
                break
            fingerprint = wake_daemon.feed_fingerprint(base)
            wake_daemon._wait_for_change(base, fingerprint, timeout=float(interval),
                                         stop_event=stop, poll_interval=0.25)
        return 0
    except KeyboardInterrupt:
        return 0


__all__ = [
    "SCHEMA", "EVAL_SCHEMA", "STATE_SCHEMA", "ARCHIVE_SCHEMA", "DESTRUCTION_SCHEMA",
    "EVIDENCE_GATE_SCHEMA", "CONVERGENCE_GATE_SCHEMA", "ROUND_RECORD_SCHEMA",
    "CHALLENGE_RESULT_SCHEMA", "CHALLENGE_ACTION", "DESTRUCTION_ACTION",
    "CONVERGENCE_GATE_ACTION",
    "DEFAULT_EVIDENCE_MODE", "EVIDENCE_MODES", "LEGACY_AUDIT_TAG",
    "EvidenceGateRejected", "DEFAULT_FAILURE_THRESHOLD",
    "state_path", "load_state", "save_state", "set_evidence_mode",
    "record_agent_result", "evaluate", "process", "force_round",
    "record_override", "run_loop",
]
