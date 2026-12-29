"""Read-only deterministic provider selection (H3).

This module is a pure decision function: it never writes files, never acquires a
probe lease, never calls a model and never reads the system clock.  Selection
consumes the G1 admission registry plus H1 health snapshots and produces a
deterministic plan whose ``request_config`` must still be passed through the
existing G1 admission/runtime-bracketing entry points by the host.

Execution boundary (explicit, also carried in the output): a selection plan is
never an execution authorization.  ``execution_authorized`` and
``probe_lease_acquired`` are always ``false``.  ``selected.probe == true`` only
means the selected candidate is HALF_OPEN and requires recovery probing; the
host must re-read the current health revision, re-confirm the config identity,
call ``provider_health.acquire_probe_lease`` and only then execute the probe.
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import model_admission, provider_health
from .provider_health import ProviderHealthError

SCHEMA = "aep-provider-failover-v1"
NO_ELIGIBLE_CODE = "AEP-H1-004"
_HEX64 = provider_health._HEX64_RE
MAX_CANDIDATES = 256
CLEAN_TEXT_PATTERN = r"^[^\s\x00-\x1f\x7f](?:[^\x00-\x1f\x7f]*[^\s\x00-\x1f\x7f])?$"
_CLEAN_TEXT_RE = re.compile(CLEAN_TEXT_PATTERN)
_PLAN_FIELDS = frozenset({
    "schema", "read_only", "evaluated_at_utc", "eligible", "selected",
    "reason_code", "candidates", "execution_authorized", "probe_lease_acquired",
})
_SELECTED_FIELDS = frozenset({
    "config_digest", "admission_id", "provider", "model_id", "request_config",
    "effective_state", "probe", "priority_index",
})
_CANDIDATE_FIELDS = frozenset({
    "config_digest", "admission_id", "provider", "model_id", "admission_status",
    "persisted_state", "effective_state", "cooldown_until_utc", "cooldown_elapsed",
    "consecutive_failures", "last_outcome_certainty", "probe_lease_active",
    "priority_index", "eligible", "ineligible_reason",
})
_INELIGIBLE_REASONS = (
    "revoked",
    "health_record_missing",
    "health_record_invalid",
    "identity_locked",
    "cooldown_active",
    "degraded",
    "unknown_health_state",
)


class ProviderFailoverError(ValueError):
    def __init__(self, code: str, detail: str, *, path: str = "",
                 expected: Any = None, observed: Any = None) -> None:
        self.code = code
        self.detail = detail
        self.path = path
        self.expected = expected
        self.observed = observed
        super().__init__(f"{code}:{detail}")

    def as_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {"ok": False, "code": self.code, "detail": self.detail}
        if self.path:
            row["path"] = self.path
        if self.expected is not None:
            row["expected"] = self.expected
        if self.observed is not None:
            row["observed"] = self.observed
        return row


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _validate_priority(priority: Any) -> list[str]:
    if type(priority) is not list:
        raise ProviderFailoverError("AEP-H1-001", "invalid_priority")
    seen: set[str] = set()
    ordered: list[str] = []
    for item in priority:
        if type(item) is not str or not _HEX64.fullmatch(item):
            raise ProviderFailoverError("AEP-H1-001", "invalid_priority", observed=str(item)[:80])
        if item in seen:
            raise ProviderFailoverError("AEP-H1-001", "invalid_priority", observed="duplicate")
        seen.add(item)
        ordered.append(item)
    return ordered


def _index_health_states(health_states: Any) -> dict[str, Any]:
    if isinstance(health_states, dict):
        return dict(health_states)
    if isinstance(health_states, (list, tuple)):
        indexed: dict[str, Any] = {}
        for state in health_states:
            digest = state.get("config_digest") if isinstance(state, dict) else None
            if type(digest) is not str:
                raise ProviderFailoverError("AEP-H1-001", "invalid_health_snapshot")
            if digest in indexed:
                raise ProviderFailoverError("AEP-H1-001", "duplicate_health_snapshot", observed=digest)
            indexed[digest] = state
        return indexed
    raise ProviderFailoverError("AEP-H1-001", "invalid_health_snapshot")


def _candidate(entry: dict[str, Any], digest: str, state: Any, now_utc: str,
               priority_index: int | None) -> dict[str, Any]:
    request_config = {field: entry[field] for field in model_admission.CONFIG_FIELDS}
    row: dict[str, Any] = {
        "config_digest": digest,
        "admission_id": entry["admission_id"],
        "provider": entry["provider"],
        "model_id": entry["model_id"],
        "admission_status": entry["admission_status"],
        "persisted_state": None,
        "effective_state": None,
        "cooldown_until_utc": None,
        "cooldown_elapsed": None,
        "consecutive_failures": None,
        "last_outcome_certainty": None,
        "probe_lease_active": None,
        "priority_index": priority_index,
        "eligible": False,
        "ineligible_reason": None,
        "_request_config": request_config,
    }
    if entry["admission_status"] != "admitted":
        row["ineligible_reason"] = "revoked"
        return row
    if state is None:
        row["ineligible_reason"] = "health_record_missing"
        return row
    try:
        provider_health.validate_state(state)
        if state["config_digest"] != digest:
            raise ProviderHealthError("AEP-H1-001", "health_config_digest_mismatch")
        effective = provider_health.derive_effective_state(state, now_utc)
    except ProviderHealthError:
        row["ineligible_reason"] = "health_record_invalid"
        return row
    lease = state["probe_lease"]
    lease_active = bool(lease is not None and provider_health.parse_utc(
        now_utc, field="now_utc"
    ) < provider_health.parse_utc(lease["expires_at_utc"], field="lease_expires_at_utc"))
    row.update({
        "persisted_state": state["state"],
        "effective_state": effective,
        "cooldown_until_utc": state["cooldown_until_utc"],
        "cooldown_elapsed": provider_health.cooldown_elapsed(state, now_utc),
        "consecutive_failures": state["consecutive_failures"],
        "last_outcome_certainty": state["last_outcome_certainty"],
        "probe_lease_active": lease_active,
    })
    if effective == "IDENTITY_LOCKED":
        row["ineligible_reason"] = "identity_locked"
    elif effective in ("HEALTHY", "HALF_OPEN"):
        row["eligible"] = True
        row["ineligible_reason"] = None
    elif state["state"] == "DEGRADED":
        row["ineligible_reason"] = "degraded"
    elif state["state"] in ("RATE_LIMITED", "QUOTA_EXHAUSTED"):
        row["ineligible_reason"] = "cooldown_active"
    else:
        row["ineligible_reason"] = "unknown_health_state"
    return row


def select_provider(registry: Any, health_states: Any, *, priority: Any, now_utc: str) -> dict[str, Any]:
    """Return a deterministic, read-only failover plan."""
    provider_health.parse_utc(now_utc, field="now_utc")
    ordered_priority = _validate_priority(priority)
    try:
        normalized_registry = model_admission.validate_registry(registry)
    except model_admission.AdmissionError as exc:
        raise ProviderFailoverError("AEP-H1-001", "invalid_registry",
                                    observed=exc.reason if hasattr(exc, "reason") else str(exc)[:80]) from exc
    health = _index_health_states(health_states)

    entries: list[tuple[dict[str, Any], str]] = []
    seen_digests: set[str] = set()
    if len(ordered_priority) > MAX_CANDIDATES:
        raise ProviderFailoverError("AEP-H1-001", "invalid_priority", observed="too_many")
    if len(normalized_registry["entries"]) > MAX_CANDIDATES:
        raise ProviderFailoverError("AEP-H1-001", "invalid_registry", observed="too_many_entries")
    for entry in normalized_registry["entries"]:
        request_config = {field: entry[field] for field in model_admission.CONFIG_FIELDS}
        digest = model_admission.config_digest(model_admission.normalize_config(request_config))
        if digest in seen_digests:
            raise ProviderFailoverError("AEP-H1-001", "duplicate_config_digest", observed=digest)
        seen_digests.add(digest)
        entries.append((entry, digest))

    registry_digests = {digest for _, digest in entries}
    for digest in ordered_priority:
        if digest not in registry_digests:
            raise ProviderFailoverError("AEP-H1-001", "invalid_priority", observed="unknown_digest")

    priority_index = {digest: index for index, digest in enumerate(ordered_priority)}
    unlisted = sorted(digest for _, digest in entries if digest not in priority_index)
    priority_rank: dict[str, tuple[int, str]] = {
        digest: (index, digest) for digest, index in priority_index.items()
    }
    for offset, digest in enumerate(unlisted):
        priority_rank[digest] = (len(ordered_priority) + offset, digest)
    primary_digest = ordered_priority[0] if ordered_priority else None

    rows = [
        _candidate(entry, digest, health.get(digest), now_utc, priority_index.get(digest))
        for entry, digest in entries
    ]
    tier_of = {"HEALTHY": 0, "HALF_OPEN": 1}

    def sort_key(row: dict[str, Any]) -> tuple[Any, ...]:
        eligible_rank = 0 if row["eligible"] else 1
        tier = tier_of.get(row["effective_state"], 9) if row["eligible"] else 9
        sticky = 0 if (primary_digest is not None and row["config_digest"] == primary_digest) else 1
        rank, digest = priority_rank[row["config_digest"]]
        return (eligible_rank, tier, sticky, rank, digest)

    rows.sort(key=sort_key)
    selected_row = next((row for row in rows if row["eligible"]), None)
    selected = None
    if selected_row is not None:
        request_config = selected_row.pop("_request_config")
        digest = selected_row["config_digest"]
        if model_admission.config_digest(model_admission.normalize_config(request_config)) != digest:
            raise ProviderFailoverError("AEP-H1-001", "request_config_digest_mismatch")
        selected = {
            "config_digest": digest,
            "admission_id": selected_row["admission_id"],
            "provider": selected_row["provider"],
            "model_id": selected_row["model_id"],
            "request_config": request_config,
            "effective_state": selected_row["effective_state"],
            "probe": selected_row["effective_state"] == "HALF_OPEN",
            "priority_index": selected_row["priority_index"],
        }
    for row in rows:
        row.pop("_request_config", None)
    plan = {
        "schema": SCHEMA,
        "read_only": True,
        "execution_authorized": False,
        "probe_lease_acquired": False,
        "evaluated_at_utc": now_utc,
        "eligible": selected is not None,
        "selected": selected,
        "reason_code": None if selected is not None else NO_ELIGIBLE_CODE,
        "candidates": rows,
    }
    validate_plan(plan)
    return plan


def validate_plan(plan: Any) -> dict[str, Any]:
    """Strict validator for the ``aep-provider-failover-v1`` output contract."""
    if not isinstance(plan, dict) or set(plan) != _PLAN_FIELDS:
        raise ProviderFailoverError("AEP-H1-001", "invalid_plan_fields")
    if plan["schema"] != SCHEMA:
        raise ProviderFailoverError("AEP-H1-001", "invalid_plan_schema")
    if plan["read_only"] is not True:
        raise ProviderFailoverError("AEP-H1-001", "plan_read_only_must_be_true")
    if plan["execution_authorized"] is not False or plan["probe_lease_acquired"] is not False:
        raise ProviderFailoverError("AEP-H1-001", "plan_must_not_authorize_execution")
    provider_health.parse_utc(plan["evaluated_at_utc"], field="evaluated_at_utc")
    if type(plan["eligible"]) is not bool:
        raise ProviderFailoverError("AEP-H1-001", "invalid_plan_eligible")
    candidates = plan["candidates"]
    if type(candidates) is not list or len(candidates) > MAX_CANDIDATES:
        raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidates")
    by_digest: dict[str, dict[str, Any]] = {}
    for row in candidates:
        if not isinstance(row, dict) or set(row) != _CANDIDATE_FIELDS:
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_fields")
        digest = row["config_digest"]
        if type(digest) is not str or not _HEX64.fullmatch(digest) or digest in by_digest:
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_digest")
        if type(row["eligible"]) is not bool:
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_eligible")
        for field in ("admission_id", "provider", "model_id"):
            if type(row[field]) is not str or not _CLEAN_TEXT_RE.fullmatch(row[field]):
                raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_text")
        if row["admission_status"] not in ("admitted", "revoked"):
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_status")
        if row["cooldown_until_utc"] is not None:
            provider_health.parse_utc(row["cooldown_until_utc"], field="cooldown_until_utc")
        if row["cooldown_elapsed"] is not None and type(row["cooldown_elapsed"]) is not bool:
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_cooldown_elapsed")
        if row["probe_lease_active"] is not None and type(row["probe_lease_active"]) is not bool:
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_lease_active")
        if row["consecutive_failures"] is not None:
            if type(row["consecutive_failures"]) is not int or not (
                0 <= row["consecutive_failures"] <= provider_health.MAX_FAILURES
            ):
                raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_failures")
        if row["last_outcome_certainty"] is not None and row["last_outcome_certainty"] not in (
            provider_health.CERTAINTIES
        ):
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_certainty")
        if row["priority_index"] is not None:
            if type(row["priority_index"]) is not int or not (
                0 <= row["priority_index"] < MAX_CANDIDATES
            ):
                raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_priority")
        if row["persisted_state"] is not None and row["persisted_state"] not in provider_health.STATES:
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_state")
        if row["effective_state"] is not None and row["effective_state"] not in (
            *provider_health.STATES, "HALF_OPEN"
        ):
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_effective_state")
        if row["ineligible_reason"] is not None and row["ineligible_reason"] not in _INELIGIBLE_REASONS:
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_candidate_reason")
        if row["eligible"] and row["ineligible_reason"] is not None:
            raise ProviderFailoverError("AEP-H1-001", "eligible_candidate_has_reason")
        if not row["eligible"] and row["ineligible_reason"] is None:
            raise ProviderFailoverError("AEP-H1-001", "ineligible_candidate_missing_reason")
        by_digest[digest] = row
    selected = plan["selected"]
    if selected is None:
        if plan["eligible"] is not False or plan["reason_code"] != NO_ELIGIBLE_CODE:
            raise ProviderFailoverError("AEP-H1-001", "ineligible_plan_inconsistent")
        if any(row["eligible"] for row in candidates):
            raise ProviderFailoverError("AEP-H1-001", "ineligible_plan_has_eligible_candidate")
        return plan
    if plan["eligible"] is not True or plan["reason_code"] is not None:
        raise ProviderFailoverError("AEP-H1-001", "eligible_plan_inconsistent")
    if not isinstance(selected, dict) or set(selected) != _SELECTED_FIELDS:
        raise ProviderFailoverError("AEP-H1-001", "invalid_plan_selected_fields")
    for field in ("admission_id", "provider", "model_id"):
        if type(selected[field]) is not str or not _CLEAN_TEXT_RE.fullmatch(selected[field]):
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_selected_text")
    if selected["priority_index"] is not None:
        if type(selected["priority_index"]) is not int or not (
            0 <= selected["priority_index"] < MAX_CANDIDATES
        ):
            raise ProviderFailoverError("AEP-H1-001", "invalid_plan_selected_priority")
    row = by_digest.get(selected["config_digest"])
    if row is None or not row["eligible"] or row["effective_state"] != selected["effective_state"]:
        raise ProviderFailoverError("AEP-H1-001", "selected_not_eligible_candidate")
    for field in ("admission_id", "provider", "model_id", "priority_index"):
        if selected[field] != row[field]:
            raise ProviderFailoverError("AEP-H1-001", "selected_row_mismatch")
    if selected["effective_state"] not in ("HEALTHY", "HALF_OPEN"):
        raise ProviderFailoverError("AEP-H1-001", "invalid_plan_selected_state")
    if type(selected["probe"]) is not bool or selected["probe"] != (
        selected["effective_state"] == "HALF_OPEN"
    ):
        raise ProviderFailoverError("AEP-H1-001", "invalid_plan_probe_flag")
    try:
        normalized = model_admission.normalize_config(selected["request_config"])
    except model_admission.AdmissionError as exc:
        raise ProviderFailoverError("AEP-H1-001", "invalid_plan_request_config") from exc
    if model_admission.config_digest(normalized) != selected["config_digest"]:
        raise ProviderFailoverError("AEP-H1-001", "request_config_digest_mismatch")
    return plan
