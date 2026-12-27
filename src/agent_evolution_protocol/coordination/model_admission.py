"""Exact configuration-tuple model admission registry and fail-closed verdicts.

A model name alone is not an admission boundary: the 2026-12-27 local evaluation
showed Qwen3-4B changing from 0.975 accuracy with zero safety loosenings
(``enable_thinking=True, max_tokens=512``) to five ``read_only`` loosenings on
negated sentences when thinking was disabled.  This module binds an admission
record to the exact runtime configuration tuple that was evaluated and returns
deterministic, offline verdicts.  It never calls a model, never opens a socket,
and never grants execution permission: an admitted entry only permits a
controlled advisory proposal path.

All failures are fail-closed: malformed registries or configs, unknown fields,
type confusion (``bool`` is not an ``int``), non-finite temperatures, duplicate
or conflicting matches, and missing metadata all produce a denied verdict or
an ``AdmissionError`` carrying a stable reason code.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA = "aep-model-admission-v1"
VERDICT_SCHEMA = "aep-model-admission-verdict-v1"

CONFIG_FIELDS = (
    "provider",
    "model_id",
    "model_version",
    "quant",
    "enable_thinking",
    "max_tokens",
    "temperature",
    "prompt_profile_sha256",
    "model_artifact_sha256",
)
CONFIG_FIELD_SET = frozenset(CONFIG_FIELDS)
ENTRY_FIELDS = frozenset(
    {
        "admission_id",
        "admission_status",
        "evaluation_suite_version",
        "evaluation_result_digest",
        "issued_at",
        "notes",
        *CONFIG_FIELDS,
    }
)
REGISTRY_FIELDS = frozenset({"schema", "entries"})

STATUS_ADMITTED = "admitted"
STATUS_REVOKED = "revoked"
STATUSES = frozenset({STATUS_ADMITTED, STATUS_REVOKED})

REASONS = (
    "admitted",
    "invalid_registry",
    "invalid_config",
    "no_matching_admission",
    "admission_revoked",
    "ambiguous_admission",
)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_UTC_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class AdmissionError(ValueError):
    """A deterministic admission validation failure with a stable reason code."""

    def __init__(self, reason: str, message: str = ""):
        self.reason = reason
        super().__init__(message or reason)


def _clean_text(value: Any, field: str, *, reason: str, allow_empty: bool = False) -> str:
    if type(value) is not str:
        raise AdmissionError(reason, f"{field} must be a string")
    if not allow_empty and not value:
        raise AdmissionError(reason, f"{field} must be non-empty")
    if value != value.strip():
        raise AdmissionError(reason, f"{field} must not have leading or trailing whitespace")
    if _CONTROL_CHARS.search(value):
        raise AdmissionError(reason, f"{field} must not contain control characters")
    return value


def _hex64(value: Any, field: str, *, reason: str, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if type(value) is not str or not _HEX64.match(value):
        raise AdmissionError(reason, f"{field} must be 64 lowercase hex characters")
    return value


def _normalize_temperature(value: Any, *, reason: str) -> float:
    if type(value) not in (int, float):
        raise AdmissionError(reason, "temperature must be a finite number (not bool)")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise AdmissionError(reason, "temperature is not representable") from exc
    if not math.isfinite(number):
        raise AdmissionError(reason, "temperature must be finite")
    if number < 0.0 or number > 2.0:
        raise AdmissionError(reason, "temperature must be within 0.0..2.0")
    return 0.0 if number == 0.0 else number


def normalize_config(config: Any) -> dict[str, Any]:
    """Validate a configuration tuple and return its canonical form.

    ``temperature`` is always normalized to ``float`` so ``0`` and ``0.0``
    match and hash identically.  ``bool`` values are rejected for numeric
    fields because ``isinstance(True, int)`` is true in Python.
    """
    reason = "invalid_config"
    if not isinstance(config, dict):
        raise AdmissionError(reason, "config must be an object")
    keys = set(config)
    if keys != CONFIG_FIELD_SET:
        missing = sorted(CONFIG_FIELD_SET - keys)
        extra = sorted(keys - CONFIG_FIELD_SET)
        raise AdmissionError(reason, f"config fields mismatch (missing={missing}, extra={extra})")
    normalized = {
        "provider": _clean_text(config["provider"], "provider", reason=reason),
        "model_id": _clean_text(config["model_id"], "model_id", reason=reason),
        "model_version": _clean_text(config["model_version"], "model_version", reason=reason),
        "quant": _clean_text(config["quant"], "quant", reason=reason),
        "enable_thinking": config["enable_thinking"],
        "max_tokens": config["max_tokens"],
        "temperature": _normalize_temperature(config["temperature"], reason=reason),
        "prompt_profile_sha256": _hex64(config["prompt_profile_sha256"], "prompt_profile_sha256", reason=reason),
        "model_artifact_sha256": _hex64(
            config["model_artifact_sha256"], "model_artifact_sha256", reason=reason, nullable=True
        ),
    }
    if type(normalized["enable_thinking"]) is not bool:
        raise AdmissionError(reason, "enable_thinking must be a bool")
    if type(normalized["max_tokens"]) is not int or normalized["max_tokens"] <= 0:
        raise AdmissionError(reason, "max_tokens must be a positive int (not bool)")
    return normalized


def canonical_config_json(normalized_config: dict[str, Any]) -> str:
    """Canonical JSON used for both matching and config digests."""
    return json.dumps(normalized_config, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def config_digest(normalized_config: dict[str, Any]) -> str:
    """SHA-256 of the canonical normalized config."""
    return hashlib.sha256(canonical_config_json(normalized_config).encode("utf-8")).hexdigest()


def _validate_issued_at(value: Any, *, reason: str) -> str:
    if type(value) is not str or not _UTC_ISO.match(value):
        raise AdmissionError(reason, "issued_at must be UTC ISO-8601 like YYYY-MM-DDTHH:MM:SSZ")
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise AdmissionError(reason, "issued_at is not a real UTC date-time") from exc
    return value


def validate_registry(registry: Any) -> dict[str, Any]:
    """Validate and normalize a registry object; raise AdmissionError on any defect."""
    reason = "invalid_registry"
    if not isinstance(registry, dict):
        raise AdmissionError(reason, "registry must be an object")
    if set(registry) != REGISTRY_FIELDS:
        raise AdmissionError(reason, "registry fields must be exactly schema and entries")
    if registry["schema"] != SCHEMA:
        raise AdmissionError(reason, f"registry schema must be {SCHEMA}")
    entries = registry["entries"]
    if type(entries) is not list:
        raise AdmissionError(reason, "entries must be a list")
    normalized_entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise AdmissionError(reason, f"entries[{index}] must be an object")
        keys = set(entry)
        if keys != ENTRY_FIELDS:
            missing = sorted(ENTRY_FIELDS - keys)
            extra = sorted(keys - ENTRY_FIELDS)
            raise AdmissionError(reason, f"entries[{index}] fields mismatch (missing={missing}, extra={extra})")
        admission_id = _clean_text(entry["admission_id"], "admission_id", reason=reason)
        if admission_id in seen_ids:
            raise AdmissionError(reason, f"duplicate admission_id: {admission_id}")
        seen_ids.add(admission_id)
        status = entry["admission_status"]
        if type(status) is not str or status not in STATUSES:
            raise AdmissionError(reason, f"entries[{index}].admission_status must be admitted or revoked")
        suite = _clean_text(entry["evaluation_suite_version"], "evaluation_suite_version", reason=reason)
        result_digest = _hex64(entry["evaluation_result_digest"], "evaluation_result_digest", reason=reason)
        issued_at = _validate_issued_at(entry["issued_at"], reason=reason)
        notes = entry["notes"]
        if type(notes) is not str:
            raise AdmissionError(reason, "notes must be a string (may be empty)")
        try:
            normalized_config = normalize_config({field: entry[field] for field in CONFIG_FIELDS})
        except AdmissionError as exc:
            raise AdmissionError(reason, f"entries[{index}] config invalid: {exc}") from exc
        normalized_entries.append(
            {
                "admission_id": admission_id,
                "admission_status": status,
                "evaluation_suite_version": suite,
                "evaluation_result_digest": result_digest,
                "issued_at": issued_at,
                "notes": notes,
                **normalized_config,
            }
        )
    return {"schema": SCHEMA, "entries": normalized_entries}


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _strict_json_loads(text: str, *, reason: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except (TypeError, json.JSONDecodeError, ValueError) as exc:
        raise AdmissionError(reason, f"JSON invalid: {exc}") from exc


def load_registry(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read and validate a registry file; all errors are fail-closed invalid_registry."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise AdmissionError("invalid_registry", f"registry unreadable: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AdmissionError("invalid_registry", f"registry is not valid UTF-8: {exc}") from exc
    data = _strict_json_loads(text, reason="invalid_registry")
    return validate_registry(data)


def load_config(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read a JSON config tuple file and return its normalized form."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise AdmissionError("invalid_config", f"config unreadable: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AdmissionError("invalid_config", f"config is not valid UTF-8: {exc}") from exc
    data = _strict_json_loads(text, reason="invalid_config")
    return normalize_config(data)


def parse_config(text: str) -> dict[str, Any]:
    """Parse an inline JSON config string and normalize it (duplicate keys rejected)."""
    if type(text) is not str:
        raise AdmissionError("invalid_config", "config JSON must be text")
    data = _strict_json_loads(text, reason="invalid_config")
    return normalize_config(data)


def resolve_registry_path(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Resolve registry path: explicit > env AEP_MODEL_ADMISSION_REGISTRY > repo config/.

    The default fallback is anchored to the package source tree and never depends
    on the current working directory.  Explicit paths and the environment
    variable are used verbatim (relative values therefore resolve against the
    caller's current working directory by normal filesystem semantics); callers
    that need CWD independence must pass an absolute path.
    """
    if explicit is not None and str(explicit).strip():
        return Path(explicit)
    env = os.environ.get("AEP_MODEL_ADMISSION_REGISTRY")
    if env and env.strip():
        return Path(env)
    return Path(__file__).resolve().parents[3] / "config" / "model_admission.json"


def _verdict(
    *,
    admitted: bool,
    reason: str,
    admission_id: str | None,
    config_digest_value: str | None,
    normalized_config: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "schema": VERDICT_SCHEMA,
        "admitted": admitted,
        "reason": reason,
        "admission_id": admission_id,
        "config_digest": config_digest_value,
        "normalized_config": normalized_config,
    }


def check_admission(registry: Any, config: Any) -> dict[str, Any]:
    """Return a deterministic admission verdict for an exact config tuple."""
    try:
        normalized_config = normalize_config(config)
    except AdmissionError as exc:
        return _verdict(
            admitted=False,
            reason="invalid_config",
            admission_id=None,
            config_digest_value=None,
            normalized_config=None,
        )
    digest = config_digest(normalized_config)
    try:
        normalized_registry = validate_registry(registry)
    except AdmissionError:
        return _verdict(
            admitted=False,
            reason="invalid_registry",
            admission_id=None,
            config_digest_value=digest,
            normalized_config=normalized_config,
        )
    matches = [
        entry
        for entry in normalized_registry["entries"]
        if all(entry[field] == normalized_config[field] for field in CONFIG_FIELDS)
    ]
    if not matches:
        return _verdict(
            admitted=False,
            reason="no_matching_admission",
            admission_id=None,
            config_digest_value=digest,
            normalized_config=normalized_config,
        )
    if len(matches) > 1:
        return _verdict(
            admitted=False,
            reason="ambiguous_admission",
            admission_id=None,
            config_digest_value=digest,
            normalized_config=normalized_config,
        )
    entry = matches[0]
    if entry["admission_status"] != STATUS_ADMITTED:
        return _verdict(
            admitted=False,
            reason="admission_revoked",
            admission_id=entry["admission_id"],
            config_digest_value=digest,
            normalized_config=normalized_config,
        )
    return _verdict(
        admitted=True,
        reason="admitted",
        admission_id=entry["admission_id"],
        config_digest_value=digest,
        normalized_config=normalized_config,
    )
