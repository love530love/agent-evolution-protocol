"""Deterministic provider health ledger (H1) for multi-vendor failover.

The ledger records only host-observed structured outcomes.  Model natural
language is never accepted as quota, health, ACK or success evidence.  All
clock values are injected by the caller; pure transition functions never read
the system clock or touch the filesystem.

Threat model: ``owner_id`` and ``lease_id`` are logical correlation identifiers
for cooperative processes, not cryptographic capabilities.  The trust boundary
is OS file permissions on the per-tuple state directory plus the per-state OS
lock.  Protecting against a same-privilege malicious process forging another
owner is explicitly out of scope for this stdlib-only release.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ._safe_paths import (
    PathSafetyError,
    atomic_write_replace,
    file_lock,
    safe_read_bytes,
    validate_safe_label,
    verify_directory,
)

SCHEMA = "aep-provider-health-v1"
EVENT_SCHEMA = "aep-provider-health-event-v1"
POLICY_VERSION = "aep-provider-health-policy-v1"

STATES = ("HEALTHY", "RATE_LIMITED", "QUOTA_EXHAUSTED", "DEGRADED", "IDENTITY_LOCKED")
FAULT_STATES = ("RATE_LIMITED", "QUOTA_EXHAUSTED", "DEGRADED")
OUTCOMES = (
    "success",
    "rate_limited",
    "quota_exhausted",
    "server_error",
    "timeout",
    "network_error",
    "identity_mismatch",
)
CERTAINTIES = ("CERTAIN", "INDETERMINATE")

DEGRADED_FAILURE_THRESHOLD = 3
MIN_DEGRADED_FAILURE_THRESHOLD = 1
MAX_DEGRADED_FAILURE_THRESHOLD = 100
BASE_COOLDOWN_SECONDS = 30
DEGRADED_COOLDOWN_SECONDS = 60
QUOTA_COOLDOWN_SECONDS = 300
MAX_COOLDOWN_SECONDS = 86400
DEFAULT_PROBE_LEASE_SECONDS = 30
MIN_PROBE_LEASE_SECONDS = 1
MAX_PROBE_LEASE_SECONDS = 300

MAX_JSON_BYTES = 1_048_576
MAX_SEQ = 2_147_483_647
MAX_FAILURES = 2_147_483_647
MAX_RETRY_AFTER = 86400
MAX_REASON_CHARS = 500
MAX_BACKOFF_EXPONENT = 20

PROVIDER_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_PROVIDER_RE = re.compile(PROVIDER_PATTERN)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_STATE_FIELDS = frozenset({
    "schema", "provider", "config_digest", "state", "policy",
    "consecutive_failures", "cooldown_until_utc", "last_outcome",
    "last_outcome_certainty", "indeterminate_count", "last_observed_at_utc",
    "last_observation_seq", "revision", "updated_at_utc",
    "reset_reason", "reset_at_utc", "reset_actor", "probe_lease",
})
_LEASE_FIELDS = frozenset({
    "lease_id", "config_digest", "owner_id", "acquired_at_utc", "expires_at_utc",
})
_EVENT_FIELDS = frozenset({
    "schema", "source", "config_digest", "outcome", "observed_at_utc",
    "observation_seq", "identity_verified", "owner_id", "http_status",
    "retry_after_seconds", "lease_id",
})


class ProviderHealthError(ValueError):
    """Deterministic H1 error carrying a stable AEP code and detail."""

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


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ProviderHealthError("AEP-H1-001", "duplicate_json_key", observed=key)
        result[key] = value
    return result


def parse_utc(value: Any, *, field: str = "time") -> datetime:
    """Parse an exact second-precision UTC timestamp and validate the date."""
    if type(value) is not str or not _UTC_RE.fullmatch(value):
        raise ProviderHealthError("AEP-H1-001", f"invalid_{field}", observed=str(value)[:80])
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ProviderHealthError("AEP-H1-001", f"invalid_{field}", observed=value) from exc
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise ProviderHealthError("AEP-H1-001", f"invalid_{field}", observed=value)
    return parsed


def format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_int(value: Any) -> bool:
    return type(value) is int


def _hex64(value: Any, *, field: str) -> str:
    if type(value) is not str or not _HEX64_RE.fullmatch(value):
        raise ProviderHealthError("AEP-H1-001", f"invalid_{field}", observed=str(value)[:80])
    return value


def _check_provider(provider: Any) -> str:
    if type(provider) is not str or not _PROVIDER_RE.fullmatch(provider):
        raise ProviderHealthError("AEP-H1-001", "invalid_provider", observed=str(provider)[:80])
    return provider


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _lease_id(config_digest: str, owner_id: str, acquired_at_utc: str,
              expires_at_utc: str, expected_revision: int) -> str:
    payload = {
        "config_digest": config_digest,
        "owner_id": owner_id,
        "acquired_at_utc": acquired_at_utc,
        "expires_at_utc": expires_at_utc,
        "expected_revision": expected_revision,
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _validate_policy(policy: Any) -> dict[str, Any]:
    if not isinstance(policy, dict) or set(policy) != {"policy_version", "degraded_failure_threshold"}:
        raise ProviderHealthError("AEP-H1-001", "invalid_policy")
    if policy["policy_version"] != POLICY_VERSION:
        raise ProviderHealthError("AEP-H1-001", "invalid_policy_version",
                                  observed=str(policy["policy_version"])[:80])
    threshold = policy["degraded_failure_threshold"]
    if not _is_int(threshold) or not (
        MIN_DEGRADED_FAILURE_THRESHOLD <= threshold <= MAX_DEGRADED_FAILURE_THRESHOLD
    ):
        raise ProviderHealthError("AEP-H1-001", "invalid_degraded_failure_threshold",
                                  observed=str(threshold)[:80])
    return {"policy_version": POLICY_VERSION, "degraded_failure_threshold": threshold}


def initial_state(provider: str, config_digest: str, *, now_utc: str,
                  degraded_failure_threshold: int = DEGRADED_FAILURE_THRESHOLD) -> dict[str, Any]:
    """Build a fresh HEALTHY ledger state without touching the filesystem."""
    _check_provider(provider)
    _hex64(config_digest, field="config_digest")
    parse_utc(now_utc, field="now_utc")
    if not _is_int(degraded_failure_threshold) or not (
        MIN_DEGRADED_FAILURE_THRESHOLD <= degraded_failure_threshold <= MAX_DEGRADED_FAILURE_THRESHOLD
    ):
        raise ProviderHealthError("AEP-H1-001", "invalid_degraded_failure_threshold",
                                  observed=str(degraded_failure_threshold)[:80])
    return {
        "schema": SCHEMA,
        "provider": provider,
        "config_digest": config_digest,
        "state": "HEALTHY",
        "policy": {
            "policy_version": POLICY_VERSION,
            "degraded_failure_threshold": degraded_failure_threshold,
        },
        "consecutive_failures": 0,
        "cooldown_until_utc": None,
        "last_outcome": None,
        "last_outcome_certainty": None,
        "indeterminate_count": 0,
        "last_observed_at_utc": None,
        "last_observation_seq": -1,
        "revision": 0,
        "updated_at_utc": now_utc,
        "reset_reason": None,
        "reset_at_utc": None,
        "reset_actor": None,
        "probe_lease": None,
    }


def _validate_lease(lease: Any, *, config_digest: str) -> None:
    if not isinstance(lease, dict) or set(lease) != _LEASE_FIELDS:
        raise ProviderHealthError("AEP-H1-001", "invalid_probe_lease")
    _hex64(lease["lease_id"], field="lease_id")
    if lease["config_digest"] != config_digest:
        raise ProviderHealthError("AEP-H1-001", "probe_lease_config_mismatch")
    validate_safe_label(lease["owner_id"], field="owner_id")
    acquired = parse_utc(lease["acquired_at_utc"], field="lease_acquired_at_utc")
    expires = parse_utc(lease["expires_at_utc"], field="lease_expires_at_utc")
    if expires <= acquired:
        raise ProviderHealthError("AEP-H1-001", "invalid_probe_lease_window")


def validate_state(state: Any) -> dict[str, Any]:
    """Validate all structural and cross-field invariants of a ledger state."""
    if not isinstance(state, dict) or set(state) != _STATE_FIELDS:
        raise ProviderHealthError("AEP-H1-001", "invalid_state_fields")
    if state["schema"] != SCHEMA:
        raise ProviderHealthError("AEP-H1-001", "invalid_state_schema")
    _check_provider(state["provider"])
    _hex64(state["config_digest"], field="config_digest")
    persisted = state["state"]
    if persisted not in STATES:
        raise ProviderHealthError("AEP-H1-001", "invalid_state_value", observed=str(persisted)[:80])
    policy = _validate_policy(state["policy"])
    threshold = policy["degraded_failure_threshold"]

    failures = state["consecutive_failures"]
    if not _is_int(failures) or not (0 <= failures <= MAX_FAILURES):
        raise ProviderHealthError("AEP-H1-001", "invalid_consecutive_failures")
    indeterminate = state["indeterminate_count"]
    if not _is_int(indeterminate) or not (0 <= indeterminate <= MAX_FAILURES):
        raise ProviderHealthError("AEP-H1-001", "invalid_indeterminate_count")
    seq = state["last_observation_seq"]
    if not _is_int(seq) or not (-1 <= seq <= MAX_SEQ):
        raise ProviderHealthError("AEP-H1-001", "invalid_last_observation_seq")
    revision = state["revision"]
    if not _is_int(revision) or not (0 <= revision <= MAX_SEQ):
        raise ProviderHealthError("AEP-H1-001", "invalid_revision")
    parse_utc(state["updated_at_utc"], field="updated_at_utc")

    cooldown = state["cooldown_until_utc"]
    if cooldown is not None:
        parse_utc(cooldown, field="cooldown_until_utc")
    last_outcome = state["last_outcome"]
    if last_outcome is not None and last_outcome not in OUTCOMES:
        raise ProviderHealthError("AEP-H1-001", "invalid_last_outcome")
    certainty = state["last_outcome_certainty"]
    if certainty is not None and certainty not in CERTAINTIES:
        raise ProviderHealthError("AEP-H1-001", "invalid_last_outcome_certainty")
    last_observed = state["last_observed_at_utc"]
    if last_observed is not None:
        parse_utc(last_observed, field="last_observed_at_utc")

    if last_outcome is None:
        if certainty is not None:
            raise ProviderHealthError("AEP-H1-001", "certainty_without_outcome")
    else:
        expected_certainty = "INDETERMINATE" if last_outcome == "timeout" else "CERTAIN"
        if certainty != expected_certainty:
            raise ProviderHealthError("AEP-H1-001", "certainty_outcome_mismatch")
    if seq == -1:
        if last_observed is not None or last_outcome is not None:
            raise ProviderHealthError("AEP-H1-001", "empty_sequence_inconsistent")
    else:
        if last_observed is None or last_outcome is None:
            raise ProviderHealthError("AEP-H1-001", "sequence_observation_inconsistent")

    reset_reason = state["reset_reason"]
    reset_at = state["reset_at_utc"]
    reset_actor = state["reset_actor"]
    if (reset_reason is None) != (reset_at is None):
        raise ProviderHealthError("AEP-H1-001", "reset_fields_inconsistent")
    if reset_reason is not None:
        if type(reset_reason) is not str or not reset_reason or len(reset_reason) > MAX_REASON_CHARS:
            raise ProviderHealthError("AEP-H1-001", "invalid_reset_reason")
        if _CONTROL_RE.search(reset_reason):
            raise ProviderHealthError("AEP-H1-001", "invalid_reset_reason")
        parse_utc(reset_at, field="reset_at_utc")
    if reset_actor is not None:
        validate_safe_label(reset_actor, field="reset_actor")

    lease = state["probe_lease"]
    if lease is not None:
        _validate_lease(lease, config_digest=state["config_digest"])

    if persisted == "HEALTHY":
        if cooldown is not None or lease is not None:
            raise ProviderHealthError("AEP-H1-001", "healthy_state_inconsistent")
    elif persisted in FAULT_STATES:
        if cooldown is None or failures < 1:
            raise ProviderHealthError("AEP-H1-001", "fault_state_inconsistent")
    elif persisted == "IDENTITY_LOCKED":
        if cooldown is not None or lease is not None or failures < 1:
            raise ProviderHealthError("AEP-H1-001", "identity_locked_inconsistent")
        if last_outcome != "identity_mismatch":
            raise ProviderHealthError("AEP-H1-001", "identity_locked_outcome_mismatch")

    if persisted == "DEGRADED" and failures < threshold:
        raise ProviderHealthError("AEP-H1-001", "degraded_below_threshold")
    return state


def derive_effective_state(state: dict[str, Any], now_utc: str) -> str:
    """Return the derived read-only state for the given instant."""
    validate_state(state)
    now = parse_utc(now_utc, field="now_utc")
    persisted = state["state"]
    if persisted == "IDENTITY_LOCKED":
        return "IDENTITY_LOCKED"
    if persisted == "HEALTHY":
        return "HEALTHY"
    cooldown = parse_utc(state["cooldown_until_utc"], field="cooldown_until_utc")
    return "HALF_OPEN" if now >= cooldown else persisted


def cooldown_elapsed(state: dict[str, Any], now_utc: str) -> bool:
    validate_state(state)
    if state["state"] in ("HEALTHY", "IDENTITY_LOCKED"):
        return False
    now = parse_utc(now_utc, field="now_utc")
    return now >= parse_utc(state["cooldown_until_utc"], field="cooldown_until_utc")


def _validate_http_status(outcome: str, http_status: Any) -> None:
    if http_status is None:
        if outcome in ("success", "rate_limited", "quota_exhausted", "server_error"):
            raise ProviderHealthError("AEP-H1-001", "http_status_required", observed=outcome)
        return
    if not _is_int(http_status) or not (100 <= http_status <= 599):
        raise ProviderHealthError("AEP-H1-001", "invalid_http_status", observed=str(http_status)[:80])
    if outcome == "success" and not (200 <= http_status <= 299):
        raise ProviderHealthError("AEP-H1-001", "http_status_outcome_mismatch", observed=http_status)
    if outcome == "rate_limited" and http_status != 429:
        raise ProviderHealthError("AEP-H1-001", "http_status_outcome_mismatch", observed=http_status)
    if outcome == "quota_exhausted" and http_status not in (402, 403):
        raise ProviderHealthError("AEP-H1-001", "http_status_outcome_mismatch", observed=http_status)
    if outcome == "server_error" and not (500 <= http_status <= 599):
        raise ProviderHealthError("AEP-H1-001", "http_status_outcome_mismatch", observed=http_status)


def validate_event(event: Any, *, now_utc: str) -> dict[str, Any]:
    """Validate a host-observed event strictly; unknown fields fail closed."""
    now = parse_utc(now_utc, field="now_utc")
    if not isinstance(event, dict) or set(event) != _EVENT_FIELDS:
        raise ProviderHealthError("AEP-H1-001", "invalid_event_fields")
    if event["schema"] != EVENT_SCHEMA:
        raise ProviderHealthError("AEP-H1-001", "invalid_event_schema")
    if event["source"] != "host-observed":
        raise ProviderHealthError("AEP-H1-001", "source_must_be_host_observed",
                                  observed=str(event["source"])[:80])
    _hex64(event["config_digest"], field="config_digest")
    outcome = event["outcome"]
    if outcome not in OUTCOMES:
        raise ProviderHealthError("AEP-H1-001", "invalid_outcome", observed=str(outcome)[:80])
    observed_at = parse_utc(event["observed_at_utc"], field="observed_at_utc")
    if observed_at > now:
        raise ProviderHealthError("AEP-H1-001", "future_observation", observed=event["observed_at_utc"])
    seq = event["observation_seq"]
    if not _is_int(seq) or not (0 <= seq <= MAX_SEQ):
        raise ProviderHealthError("AEP-H1-001", "invalid_observation_seq")
    if type(event["identity_verified"]) is not bool:
        raise ProviderHealthError("AEP-H1-001", "invalid_identity_verified")
    validate_safe_label(event["owner_id"], field="owner_id")
    _validate_http_status(outcome, event["http_status"])
    retry_after = event["retry_after_seconds"]
    if retry_after is not None:
        if not _is_int(retry_after) or not (0 <= retry_after <= MAX_RETRY_AFTER):
            raise ProviderHealthError("AEP-H1-001", "invalid_retry_after_seconds")
        if outcome in ("success", "identity_mismatch"):
            raise ProviderHealthError("AEP-H1-001", "retry_after_not_applicable", observed=outcome)
    lease_id = event["lease_id"]
    if lease_id is not None:
        _hex64(lease_id, field="lease_id")
    identity_verified = event["identity_verified"]
    if outcome == "success" and identity_verified is not True:
        raise ProviderHealthError("AEP-H1-001", "identity_flag_inconsistent", observed=outcome)
    if outcome == "identity_mismatch" and identity_verified is not False:
        raise ProviderHealthError("AEP-H1-001", "identity_flag_inconsistent", observed=outcome)
    if outcome not in ("success", "identity_mismatch") and identity_verified is not True:
        raise ProviderHealthError("AEP-H1-001", "identity_flag_inconsistent", observed=outcome)
    return event


def _bounded_cooldown(now: datetime, seconds: int) -> str:
    bounded = max(0, min(int(seconds), MAX_COOLDOWN_SECONDS))
    return format_utc(now + _timedelta(seconds=bounded))


def _timedelta(*, seconds: int):
    from datetime import timedelta

    return timedelta(seconds=seconds)


def _backoff_seconds(base: int, exponent: int) -> int:
    if exponent > MAX_BACKOFF_EXPONENT:
        return MAX_COOLDOWN_SECONDS
    value = base * (2 ** exponent)
    return min(value, MAX_COOLDOWN_SECONDS)


def _apply_outcome(state: dict[str, Any], event: dict[str, Any], now: datetime) -> dict[str, Any]:
    outcome = event["outcome"]
    updated = json.loads(json.dumps(state))
    failures = updated["consecutive_failures"]
    retry_after = event["retry_after_seconds"]
    threshold = updated["policy"]["degraded_failure_threshold"]
    updated["last_outcome"] = outcome
    updated["last_observation_seq"] = event["observation_seq"]
    updated["last_observed_at_utc"] = event["observed_at_utc"]
    updated["probe_lease"] = None
    updated["updated_at_utc"] = format_utc(now)
    updated["revision"] = updated["revision"] + 1

    if outcome == "success":
        updated["state"] = "HEALTHY"
        updated["consecutive_failures"] = 0
        updated["cooldown_until_utc"] = None
        updated["last_outcome_certainty"] = "CERTAIN"
        return updated

    failures += 1
    updated["consecutive_failures"] = failures
    if outcome == "timeout":
        updated["last_outcome_certainty"] = "INDETERMINATE"
        updated["indeterminate_count"] = updated["indeterminate_count"] + 1
    else:
        updated["last_outcome_certainty"] = "CERTAIN"

    if outcome == "identity_mismatch":
        updated["state"] = "IDENTITY_LOCKED"
        updated["cooldown_until_utc"] = None
        return updated

    if outcome == "rate_limited":
        seconds = retry_after if retry_after is not None else _backoff_seconds(
            BASE_COOLDOWN_SECONDS, min(failures - 1, MAX_BACKOFF_EXPONENT + 1)
        )
        updated["state"] = "RATE_LIMITED"
        updated["cooldown_until_utc"] = _bounded_cooldown(now, seconds)
        return updated

    if outcome == "quota_exhausted":
        seconds = retry_after if retry_after is not None else _backoff_seconds(
            QUOTA_COOLDOWN_SECONDS, min(failures - 1, MAX_BACKOFF_EXPONENT + 1)
        )
        updated["state"] = "QUOTA_EXHAUSTED"
        updated["cooldown_until_utc"] = _bounded_cooldown(now, seconds)
        return updated

    # server_error / timeout / network_error
    if failures >= threshold:
        exponent = min(failures - threshold, MAX_BACKOFF_EXPONENT + 1)
        seconds = retry_after if retry_after is not None else _backoff_seconds(
            DEGRADED_COOLDOWN_SECONDS, exponent
        )
        updated["state"] = "DEGRADED"
        updated["cooldown_until_utc"] = _bounded_cooldown(now, seconds)
    # Below threshold the persisted state and cooldown are intentionally kept.
    return updated


def transition_health_state(state: dict[str, Any], event: dict[str, Any], *,
                            now_utc: str) -> dict[str, Any]:
    """Pure transition function; IDENTITY_LOCKED can never be cleared by an event."""
    validate_state(state)
    now = parse_utc(now_utc, field="now_utc")
    validate_event(event, now_utc=now_utc)
    if event["config_digest"] != state["config_digest"]:
        raise ProviderHealthError("AEP-H1-001", "event_config_digest_mismatch")
    if state["state"] == "IDENTITY_LOCKED":
        raise ProviderHealthError("AEP-H1-003", "identity_locked_observation_rejected")
    if event["observation_seq"] <= state["last_observation_seq"]:
        raise ProviderHealthError("AEP-H1-001", "stale_observation",
                                  expected=state["last_observation_seq"] + 1,
                                  observed=event["observation_seq"])
    if state["last_observed_at_utc"] is not None:
        if parse_utc(event["observed_at_utc"], field="observed_at_utc") < parse_utc(
            state["last_observed_at_utc"], field="last_observed_at_utc"
        ):
            raise ProviderHealthError("AEP-H1-001", "stale_observation",
                                      expected=state["last_observed_at_utc"],
                                      observed=event["observed_at_utc"])
    effective = derive_effective_state(state, now_utc)
    if effective == "HALF_OPEN":
        lease = state["probe_lease"]
        if lease is None:
            raise ProviderHealthError("AEP-H1-002", "probe_lease_required")
        if event["lease_id"] is None:
            raise ProviderHealthError("AEP-H1-002", "probe_lease_required")
        if now >= parse_utc(lease["expires_at_utc"], field="lease_expires_at_utc"):
            raise ProviderHealthError("AEP-H1-002", "probe_lease_expired")
        if event["lease_id"] != lease["lease_id"] or event["owner_id"] != lease["owner_id"]:
            raise ProviderHealthError("AEP-H1-002", "probe_lease_mismatch")
        if event["config_digest"] != lease["config_digest"]:
            raise ProviderHealthError("AEP-H1-002", "probe_lease_config_mismatch")
    elif event["lease_id"] is not None:
        raise ProviderHealthError("AEP-H1-001", "unexpected_lease_id")
    return _apply_outcome(state, event, now)


def _state_dir(coord_root: Path) -> Path:
    root = Path(coord_root)
    if not root.exists() or not root.is_dir():
        raise ProviderHealthError("AEP-H1-001", "coord_root_missing", path=str(root))
    try:
        verify_directory(root)
    except PathSafetyError as exc:
        raise ProviderHealthError("AEP-H1-001", exc.detail, path=exc.path) from exc
    state_dir = root / "provider_health"
    if state_dir.exists() or state_dir.is_symlink():
        if state_dir.is_symlink() or not state_dir.is_dir():
            raise ProviderHealthError("AEP-H1-001", "state_directory_unsafe", path=str(state_dir))
    else:
        try:
            state_dir.mkdir(mode=0o700)
        except OSError as exc:
            raise ProviderHealthError("AEP-H1-001", "state_directory_create_failed",
                                      path=f"{state_dir}:{exc}") from exc
    return state_dir


def _state_filename(provider: str, config_digest: str) -> str:
    _check_provider(provider)
    _hex64(config_digest, field="config_digest")
    return f"{provider}__{config_digest}.json"


def _load_state(state_dir: Path, filename: str) -> dict[str, Any]:
    try:
        raw, _ = safe_read_bytes(state_dir, filename, max_bytes=MAX_JSON_BYTES, code="AEP-H1-001")
    except PathSafetyError as exc:
        raise ProviderHealthError("AEP-H1-001", exc.detail, path=exc.path) from exc
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except ProviderHealthError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProviderHealthError("AEP-H1-001", "invalid_state_json", path=filename) from exc
    return validate_state(data)


def _write_state(state_dir: Path, filename: str, state: dict[str, Any]) -> None:
    validate_state(state)
    payload = (json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    try:
        atomic_write_replace(state_dir, filename, payload, conflict_code="AEP-H1-002")
    except PathSafetyError as exc:
        raise ProviderHealthError("AEP-H1-002", exc.detail, path=exc.path) from exc


def init_state_file(coord_root: Path, *, provider: str, config_digest: str, now_utc: str,
                    degraded_failure_threshold: int = DEGRADED_FAILURE_THRESHOLD) -> dict[str, Any]:
    state_dir = _state_dir(coord_root)
    filename = _state_filename(provider, config_digest)
    state = initial_state(provider, config_digest, now_utc=now_utc,
                          degraded_failure_threshold=degraded_failure_threshold)
    try:
        with file_lock(state_dir, filename + ".lock", conflict_code="AEP-H1-002"):
            if (state_dir / filename).exists() or (state_dir / filename).is_symlink():
                raise ProviderHealthError("AEP-H1-002", "state_exists", path=filename)
            _write_state(state_dir, filename, state)
    except PathSafetyError as exc:
        raise ProviderHealthError("AEP-H1-002", exc.detail, path=exc.path) from exc
    return state


def load_state_file(coord_root: Path, *, provider: str, config_digest: str) -> dict[str, Any]:
    state_dir = _state_dir(coord_root)
    filename = _state_filename(provider, config_digest)
    return _load_state(state_dir, filename)


def status_view(coord_root: Path, *, provider: str, config_digest: str, now_utc: str) -> dict[str, Any]:
    """Read-only view exposing persisted and derived states separately."""
    state = load_state_file(coord_root, provider=provider, config_digest=config_digest)
    parse_utc(now_utc, field="now_utc")
    effective = derive_effective_state(state, now_utc)
    lease = state["probe_lease"]
    lease_active = False
    if lease is not None:
        lease_active = parse_utc(now_utc, field="now_utc") < parse_utc(
            lease["expires_at_utc"], field="lease_expires_at_utc"
        )
    view = dict(state)
    view.update({
        "persisted_state": state["state"],
        "effective_state": effective,
        "cooldown_elapsed": cooldown_elapsed(state, now_utc),
        "probe_lease_active": lease_active,
    })
    return view


def acquire_probe_lease(coord_root: Path, *, provider: str, config_digest: str, owner_id: str,
                        now_utc: str, expected_revision: int,
                        ttl_seconds: int = DEFAULT_PROBE_LEASE_SECONDS) -> dict[str, Any]:
    validate_safe_label(owner_id, field="owner_id")
    if not _is_int(ttl_seconds) or not (MIN_PROBE_LEASE_SECONDS <= ttl_seconds <= MAX_PROBE_LEASE_SECONDS):
        raise ProviderHealthError("AEP-H1-001", "invalid_lease_ttl", observed=str(ttl_seconds)[:80])
    if not _is_int(expected_revision) or expected_revision < 0:
        raise ProviderHealthError("AEP-H1-001", "invalid_expected_revision")
    now = parse_utc(now_utc, field="now_utc")
    state_dir = _state_dir(coord_root)
    filename = _state_filename(provider, config_digest)
    try:
        with file_lock(state_dir, filename + ".lock", conflict_code="AEP-H1-002"):
            state = _load_state(state_dir, filename)
            if state["revision"] != expected_revision:
                raise ProviderHealthError("AEP-H1-002", "revision_conflict",
                                          expected=expected_revision, observed=state["revision"])
            if derive_effective_state(state, now_utc) != "HALF_OPEN":
                raise ProviderHealthError("AEP-H1-002", "probe_lease_not_allowed")
            existing = state["probe_lease"]
            if existing is not None and now < parse_utc(
                existing["expires_at_utc"], field="lease_expires_at_utc"
            ):
                raise ProviderHealthError("AEP-H1-002", "probe_lease_busy",
                                          observed=existing["owner_id"])
            acquired = format_utc(now)
            expires = format_utc(now + _timedelta(seconds=ttl_seconds))
            new_state = json.loads(json.dumps(state))
            new_state["probe_lease"] = {
                "lease_id": _lease_id(config_digest, owner_id, acquired, expires, expected_revision),
                "config_digest": config_digest,
                "owner_id": owner_id,
                "acquired_at_utc": acquired,
                "expires_at_utc": expires,
            }
            new_state["revision"] = state["revision"] + 1
            new_state["updated_at_utc"] = now_utc
            _write_state(state_dir, filename, new_state)
            return new_state
    except PathSafetyError as exc:
        raise ProviderHealthError("AEP-H1-002", exc.detail, path=exc.path) from exc


def record_observation(coord_root: Path, *, provider: str, config_digest: str,
                       event: dict[str, Any], expected_revision: int, now_utc: str) -> dict[str, Any]:
    if not _is_int(expected_revision) or expected_revision < 0:
        raise ProviderHealthError("AEP-H1-001", "invalid_expected_revision")
    validate_event(event, now_utc=now_utc)
    if event["config_digest"] != config_digest:
        raise ProviderHealthError("AEP-H1-001", "event_config_digest_mismatch")
    state_dir = _state_dir(coord_root)
    filename = _state_filename(provider, config_digest)
    try:
        with file_lock(state_dir, filename + ".lock", conflict_code="AEP-H1-002"):
            state = _load_state(state_dir, filename)
            if state["revision"] != expected_revision:
                raise ProviderHealthError("AEP-H1-002", "revision_conflict",
                                          expected=expected_revision, observed=state["revision"])
            if state["state"] == "IDENTITY_LOCKED":
                raise ProviderHealthError("AEP-H1-003", "identity_locked_observation_rejected")
            new_state = transition_health_state(state, event, now_utc=now_utc)
            _write_state(state_dir, filename, new_state)
            return new_state
    except PathSafetyError as exc:
        raise ProviderHealthError("AEP-H1-002", exc.detail, path=exc.path) from exc


def reset_identity_lock(coord_root: Path, *, provider: str, config_digest: str, reason: str,
                        actor: str | None = None, now_utc: str,
                        expected_revision: int) -> dict[str, Any]:
    if type(reason) is not str or not reason or len(reason) > MAX_REASON_CHARS or _CONTROL_RE.search(reason):
        raise ProviderHealthError("AEP-H1-001", "invalid_reset_reason")
    if actor is not None:
        validate_safe_label(actor, field="reset_actor")
    if not _is_int(expected_revision) or expected_revision < 0:
        raise ProviderHealthError("AEP-H1-001", "invalid_expected_revision")
    parse_utc(now_utc, field="now_utc")
    state_dir = _state_dir(coord_root)
    filename = _state_filename(provider, config_digest)
    try:
        with file_lock(state_dir, filename + ".lock", conflict_code="AEP-H1-002"):
            state = _load_state(state_dir, filename)
            if state["revision"] != expected_revision:
                raise ProviderHealthError("AEP-H1-002", "revision_conflict",
                                          expected=expected_revision, observed=state["revision"])
            if state["state"] != "IDENTITY_LOCKED":
                raise ProviderHealthError("AEP-H1-002", "reset_not_allowed",
                                          observed=state["state"])
            new_state = json.loads(json.dumps(state))
            new_state["state"] = "HEALTHY"
            new_state["consecutive_failures"] = 0
            new_state["cooldown_until_utc"] = None
            new_state["probe_lease"] = None
            new_state["reset_reason"] = reason
            new_state["reset_at_utc"] = now_utc
            new_state["reset_actor"] = actor
            new_state["revision"] = state["revision"] + 1
            new_state["updated_at_utc"] = now_utc
            _write_state(state_dir, filename, new_state)
            return new_state
    except PathSafetyError as exc:
        raise ProviderHealthError("AEP-H1-002", exc.detail, path=exc.path) from exc
