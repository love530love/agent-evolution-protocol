"""Sub-agent evidence manifest, path containment and three-role independence.

TASK-002A (v0.7.26): pure-new-module first stage of TASK-002.  This module owns
the independent ``aep-subagent-run-v1`` artifact/schema -- it is never carried
by the ``aep-subagent-fanout-v1`` handoff contract in :mod:`role_contract` --
the ``evidence/<TASK_ID>/<RUN_ID>/`` disk layout, Windows-safe path
containment, manifest hashing and the three-role physical-separation check
(implementer / verifier / self_critic).

Scope of this module:

* :class:`SubAgentRunManifest` plus ``to_dict`` / ``from_dict`` and strict
  schema validation (:func:`validate_manifest`, :class:`EvidenceSchemaError`).
* Persistence under an evidence root: :func:`evidence_root_for`,
  :func:`run_dir`, :func:`write_manifest` (never overwrites a completed run),
  :func:`read_manifest` (strict re-read with hash/size recomputation).
* Canonical manifest hash :func:`compute_evidence_sha256` (sorted keys, UTF-8,
  compact separators, ``evidence_sha256`` key excluded).
* Component-level path containment: safe ``TASK_ID`` / ``RUN_ID`` names,
  relative-only manifest paths, ``resolve()`` containment (case-insensitive on
  Windows), rejection of symlink/reparse-point escapes and prefix confusion
  (``TASK-1`` vs ``TASK-10``).
* :func:`check_independence` for the three roles (distinct ``run_id``,
  distinct ``provider_session_id`` with ``session_fingerprint`` fallback,
  forbidden chain derivation, same-parent siblings allowed).
* :func:`validate_subagent_evidence` and :func:`verify_task_evidence` returning
  the fixed status enum ``VALID`` / ``MISSING`` / ``INVALID`` /
  ``INDEPENDENCE_VIOLATION`` / ``UNKNOWN``.

Pure: no network, no clock, no reads or writes outside the supplied evidence
root, and no runtime integration (TASK-003 wires the gate into
``evolution_loop``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import timedelta
from enum import Enum
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
from typing import Any

from ..isotime import parse_iso
from . import state_store
from .foundation.errors import AEPError
from .foundation.io import write_json_atomic

__all__ = [
    "EVIDENCE_SCHEMA_VERSION",
    "SCHEMA_VERSION",
    "ROLES",
    "EvidenceStatus",
    "EvidenceError",
    "EvidenceSchemaError",
    "EvidencePathError",
    "MissingEvidenceError",
    "ManifestNotFound",
    "EvidenceFileMissing",
    "RunAlreadyExists",
    "ValidationOutcome",
    "SubAgentRunManifest",
    "IndependenceResult",
    "EvidenceValidationResult",
    "compute_evidence_sha256",
    "validate_manifest",
    "session_fingerprint",
    "is_proper_subsequence",
    "check_independence",
    "evidence_root_for",
    "run_dir",
    "write_manifest",
    "read_manifest",
    "validate_subagent_evidence",
    "verify_task_evidence",
    "has_substantive_evidence",
]

#: Independent artifact/schema version for sub-agent run evidence (spec §4.2).
SCHEMA_VERSION = "aep-subagent-run-v1"
EVIDENCE_SCHEMA_VERSION = SCHEMA_VERSION

#: Task-local duty roles; mirrors ``role_contract.FANOUT_ROLES`` ids.
ROLES = ("implementer", "verifier", "self_critic")

# Bounds: keep manifests small and reject obviously abusive payloads.
MAX_NAME_LENGTH = 128
MAX_STRING_LENGTH = 256
MAX_PATH_LENGTH = 512
MAX_PATH_DEPTH = 64
MAX_LINEAGE_LENGTH = 64
MAX_OUTPUT_ENTRIES = 1024
MAX_TIMESTAMP_LENGTH = 64

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_RESERVED_DEVICE_RE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]|CONIN\$|CONOUT\$)$", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_FORBIDDEN_PATH_CHARS = frozenset('<>:"|?*\\')

_FIELDS = (
    "schema_version",
    "task_id",
    "run_id",
    "attempt_id",
    "fencing_token",
    "role_id",
    "provider_id",
    "provider_session_id",
    "parent_run_id",
    "context_lineage",
    "input_manifest",
    "output_manifest",
    "started_at",
    "finished_at",
    "exit_code",
    "raw_log_ref",
    "evidence_sha256",
)

_LAYOUT_DIRS = ("input", "output", "raw", "verification")

# Reason codes used by the module.
REASON_VALID = "EVIDENCE_VALID"
REASON_MANIFEST_MISSING = "MANIFEST_MISSING"
REASON_SCHEMA_INVALID = "SCHEMA_INVALID"
REASON_SCHEMA_VERSION_INVALID = "SCHEMA_VERSION_INVALID"
REASON_MISSING_FIELD = "MISSING_FIELD"
REASON_UNKNOWN_FIELD = "UNKNOWN_FIELD"
REASON_UNSAFE_NAME = "UNSAFE_NAME"
REASON_PATH_ESCAPE = "PATH_ESCAPE"
REASON_INVALID_ROLE = "INVALID_ROLE"
REASON_INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
REASON_INVALID_SHA256 = "INVALID_SHA256"
REASON_INVALID_FIELD = "INVALID_FIELD"
REASON_EVIDENCE_SHA256_MISMATCH = "EVIDENCE_SHA256_MISMATCH"
REASON_MANIFEST_UNPARSEABLE = "MANIFEST_UNPARSEABLE"
REASON_OUTPUT_HASH_MISMATCH = "OUTPUT_HASH_MISMATCH"
REASON_OUTPUT_SIZE_MISMATCH = "OUTPUT_SIZE_MISMATCH"
REASON_RUN_DIR_MISMATCH = "RUN_DIR_MISMATCH"
REASON_TASK_ID_MISMATCH = "TASK_ID_MISMATCH"
REASON_DUPLICATE_RUN_ID = "DUPLICATE_RUN_ID"
REASON_STALE_FENCING_TOKEN = "STALE_FENCING_TOKEN"
REASON_STALE_EXECUTION_FENCE = "STALE_EXECUTION_FENCE"
REASON_FENCE_UNVERIFIABLE = "FENCE_UNVERIFIABLE"
REASON_SESSION_CREDENTIAL_UNAVAILABLE = "SESSION_CREDENTIAL_UNAVAILABLE"
REASON_SAME_RUN_ID = "SAME_RUN_ID"
REASON_SAME_PROVIDER_SESSION = "SAME_PROVIDER_SESSION"
REASON_CHAIN_DERIVATION = "CHAIN_DERIVATION"
REASON_NO_REQUIRED_ROLES = "NO_REQUIRED_ROLES"


# --------------------------------------------------------------------------- #
# Errors and status types
# --------------------------------------------------------------------------- #
class EvidenceError(AEPError):
    """Base error for sub-agent evidence schema / persistence failures."""


class EvidenceSchemaError(EvidenceError):
    """A manifest or evidence check failed a schema/hash/content rule."""

    def __init__(self, message: str, *, reason_code: str = REASON_SCHEMA_INVALID,
                 details: Mapping[str, Any] | None = None):
        super().__init__(f"{reason_code}: {message}")
        self.message = message
        self.reason_code = reason_code
        self.details = dict(details or {})


class EvidencePathError(EvidenceSchemaError):
    """A path violated containment or Windows safe-name rules."""

    def __init__(self, message: str, *, reason_code: str = REASON_PATH_ESCAPE,
                 details: Mapping[str, Any] | None = None):
        super().__init__(message, reason_code=reason_code, details=details)


class MissingEvidenceError(EvidenceError):
    """A required manifest or listed evidence file is absent (MISSING)."""

    def __init__(self, message: str, *,
                 reason_code: str = REASON_MANIFEST_MISSING,
                 details: Mapping[str, Any] | None = None):
        super().__init__(f"{reason_code}: {message}")
        self.message = message
        self.reason_code = reason_code
        self.details = dict(details or {})


class ManifestNotFound(MissingEvidenceError):
    """``manifest.json`` does not exist for the requested run directory."""

    def __init__(self, message: str = "manifest.json not found", *,
                 details: Mapping[str, Any] | None = None):
        super().__init__(message, reason_code=REASON_MANIFEST_MISSING,
                         details=details)


class EvidenceFileMissing(MissingEvidenceError):
    """A file listed in the manifest is absent or not a regular file."""

    def __init__(self, message: str, *,
                 reason_code: str = "EVIDENCE_FILE_MISSING",
                 details: Mapping[str, Any] | None = None):
        super().__init__(message, reason_code=reason_code, details=details)


class RunAlreadyExists(EvidenceError):
    """Refused to overwrite an existing completed run manifest."""


class EvidenceStatus(str, Enum):
    """Fixed evidence verification outcome enum (spec §2.2)."""

    VALID = "VALID"
    MISSING = "MISSING"
    INVALID = "INVALID"
    INDEPENDENCE_VIOLATION = "INDEPENDENCE_VIOLATION"
    UNKNOWN = "UNKNOWN"

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return self.value


@dataclass(frozen=True)
class ValidationOutcome:
    """Result of strict manifest schema validation."""

    valid: bool
    reason_code: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IndependenceResult:
    """Result of the three-role physical-separation check."""

    status: EvidenceStatus
    reason_code: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EvidenceValidationResult:
    """Result of validating a single manifest or a whole task evidence set."""

    status: EvidenceStatus
    reason_code: str
    details: dict[str, Any] = field(default_factory=dict)
    manifest_sha256: str | None = None


# --------------------------------------------------------------------------- #
# Primitive validation helpers
# --------------------------------------------------------------------------- #
def _fail(reason_code: str, message: str, **details: Any) -> ValidationOutcome:
    payload: dict[str, Any] = {"message": message}
    payload.update(details)
    return ValidationOutcome(False, reason_code, payload)


def _safe_name_error(value: Any, field_name: str) -> str | None:
    """Return an error string if *value* is not a Windows-safe name."""
    if not isinstance(value, str) or not value:
        return f"{field_name} must be a non-empty string"
    if len(value) > MAX_NAME_LENGTH:
        return f"{field_name} exceeds {MAX_NAME_LENGTH} characters"
    if _CONTROL_RE.search(value):
        return f"{field_name} contains control characters"
    if value != value.strip():
        return f"{field_name} has leading or trailing whitespace"
    if value.endswith("."):
        return f"{field_name} must not end with a dot"
    if "/" in value or "\\" in value:
        return f"{field_name} must not contain path separators"
    if ".." in value:
        return f"{field_name} must not contain '..'"
    if ":" in value:
        return f"{field_name} must not contain ':'"
    if not _SAFE_NAME_RE.fullmatch(value):
        return f"{field_name} contains unsupported characters"
    stem = value.split(".", 1)[0]
    if _RESERVED_DEVICE_RE.fullmatch(stem):
        return f"{field_name} is a reserved Windows device name"
    return None


def _relative_path_error(value: Any, field_name: str) -> str | None:
    """Return an error string if *value* is not a safe relative path."""
    if not isinstance(value, str) or not value:
        return f"{field_name} must be a non-empty relative path"
    if len(value) > MAX_PATH_LENGTH:
        return f"{field_name} exceeds {MAX_PATH_LENGTH} characters"
    if _CONTROL_RE.search(value):
        return f"{field_name} contains control characters"
    if value != value.strip():
        return f"{field_name} has leading or trailing whitespace"
    if value.startswith("/") or value.startswith("\\"):
        return f"{field_name} must not be absolute, UNC or device-prefixed"
    if "\\" in value:
        return f"{field_name} must use '/' separators only"
    if ":" in value:
        return f"{field_name} must not contain a drive or stream prefix"
    parts = value.split("/")
    if len(parts) > MAX_PATH_DEPTH:
        return f"{field_name} exceeds {MAX_PATH_DEPTH} path components"
    for part in parts:
        if not part:
            return f"{field_name} contains an empty path component"
        if part in (".", "..") or ".." in part:
            return f"{field_name} must not contain '.' or '..' components"
        if part != part.strip() or part.endswith("."):
            return f"{field_name} component has leading/trailing space or trailing dot"
        if any(ch in _FORBIDDEN_PATH_CHARS for ch in part):
            return f"{field_name} contains a forbidden Windows path character"
        if _CONTROL_RE.search(part):
            return f"{field_name} contains control characters"
        stem = part.split(".", 1)[0]
        if _RESERVED_DEVICE_RE.fullmatch(stem):
            return f"{field_name} uses a reserved Windows device name"
    return None


def _relative_path_parts(value: str, field_name: str) -> list[str]:
    error = _relative_path_error(value, field_name)
    if error is not None:
        raise EvidencePathError(error, reason_code=REASON_PATH_ESCAPE,
                                details={"field": field_name, "value": value})
    return value.split("/")


def _sha256_error(value: Any, field_name: str) -> str | None:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        return f"{field_name} must be 64 lowercase hex characters"
    return None


def _timestamp_error(value: Any, field_name: str) -> tuple[Any, str | None]:
    if not isinstance(value, str) or not value.strip():
        return None, f"{field_name} must be a non-empty ISO-8601 UTC string"
    if len(value) > MAX_TIMESTAMP_LENGTH:
        return None, f"{field_name} exceeds {MAX_TIMESTAMP_LENGTH} characters"
    try:
        parsed = parse_iso(value)
    except ValueError:
        return None, f"{field_name} is not a valid ISO-8601 timestamp"
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        return None, f"{field_name} must be timezone-aware UTC"
    return parsed, None


def _bounded_text_error(value: Any, field_name: str, *, max_length: int,
                        allow_empty: bool = False) -> str | None:
    if not isinstance(value, str):
        return f"{field_name} must be a string"
    if not allow_empty and not value.strip():
        return f"{field_name} must be a non-empty string"
    if len(value) > max_length:
        return f"{field_name} exceeds {max_length} characters"
    if _CONTROL_RE.search(value):
        return f"{field_name} contains control characters"
    return None


def _is_link_like(path: Path) -> bool:
    """True for a symlink or Windows reparse point (junction included)."""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction):
            try:
                if is_junction():
                    return True
            except OSError:
                pass
        if os.name == "nt":
            stat_result = os.lstat(path)
            attributes = getattr(stat_result, "st_file_attributes", 0)
            if attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
                return True
    except OSError:
        return False
    return False


def _path_is_within(child: Path, parent: Path, *, allow_equal: bool = False) -> bool:
    """Component-level containment (case-insensitive on Windows)."""
    child_parts = [os.path.normcase(part) for part in child.parts]
    parent_parts = [os.path.normcase(part) for part in parent.parts]
    if len(child_parts) < len(parent_parts):
        return False
    if len(child_parts) == len(parent_parts):
        return allow_equal and child_parts == parent_parts
    return child_parts[:len(parent_parts)] == parent_parts


def _checked_child(base: Path, base_resolved: Path, name: str,
                   field_name: str) -> Path:
    """Validate one direct child component of *base* (containment + links)."""
    error = _safe_name_error(name, field_name)
    if error is not None:
        raise EvidencePathError(error, reason_code=REASON_UNSAFE_NAME,
                                details={"field": field_name, "value": name})
    candidate = base / name
    if candidate.exists() or candidate.is_symlink():
        if _is_link_like(candidate):
            raise EvidencePathError(
                f"{field_name} path component is a symlink/reparse point: {name}",
                reason_code=REASON_PATH_ESCAPE,
                details={"field": field_name, "value": name})
        if not candidate.is_dir():
            raise EvidencePathError(
                f"{field_name} path component is not a directory: {name}",
                reason_code=REASON_PATH_ESCAPE,
                details={"field": field_name, "value": name})
    resolved = candidate.resolve(strict=False)
    if not _path_is_within(resolved, base_resolved):
        raise EvidencePathError(
            f"{field_name} escapes its root directory: {name}",
            reason_code=REASON_PATH_ESCAPE,
            details={"field": field_name, "value": name})
    return candidate


def _resolve_manifest_path(run_path: Path, relative: str,
                           field_name: str) -> Path:
    """Validate a manifest relative path against *run_path* (no escape)."""
    parts = _relative_path_parts(relative, field_name)
    base_resolved = run_path.resolve(strict=False)
    current = run_path
    for part in parts:
        current = current / part
        if current.exists() or current.is_symlink():
            if _is_link_like(current):
                raise EvidencePathError(
                    f"{field_name} traverses a symlink/reparse point: {relative}",
                    reason_code=REASON_PATH_ESCAPE,
                    details={"field": field_name, "value": relative})
    resolved = current.resolve(strict=False)
    if not _path_is_within(resolved, base_resolved):
        raise EvidencePathError(
            f"{field_name} escapes the run directory: {relative}",
            reason_code=REASON_PATH_ESCAPE,
            details={"field": field_name, "value": relative})
    return current


# --------------------------------------------------------------------------- #
# Canonical manifest hash
# --------------------------------------------------------------------------- #
def compute_evidence_sha256(manifest_dict: Mapping[str, Any] | "SubAgentRunManifest") -> str:
    """SHA-256 over canonical JSON of the manifest without ``evidence_sha256``.

    Canonical form: UTF-8, sorted keys, compact separators (``,`` / ``:``),
    non-ASCII preserved.  The ``evidence_sha256`` key itself is excluded so the
    digest can be stored in the manifest and re-verified on read.
    """
    if isinstance(manifest_dict, SubAgentRunManifest):
        data = manifest_dict.to_dict()
    elif isinstance(manifest_dict, Mapping):
        data = dict(manifest_dict)
    else:
        raise EvidenceSchemaError("manifest must be a mapping",
                                  reason_code="MANIFEST_NOT_OBJECT")
    data.pop("evidence_sha256", None)
    try:
        canonical = json.dumps(
            data, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise EvidenceSchemaError(
            f"manifest is not canonical-JSON serialisable: {exc}",
            reason_code=REASON_INVALID_FIELD) from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Manifest dataclass
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SubAgentRunManifest:
    """Persistent record of one sub-agent run (``aep-subagent-run-v1``)."""

    task_id: str
    run_id: str
    attempt_id: str
    fencing_token: int
    role_id: str
    provider_id: str
    provider_session_id: str | None
    parent_run_id: str | None
    context_lineage: list[str]
    input_manifest: dict[str, Any]
    output_manifest: list[dict[str, Any]]
    started_at: str
    finished_at: str
    exit_code: int | None
    raw_log_ref: str
    evidence_sha256: str = ""
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        data = self.to_dict()
        outcome = _validate_manifest_dict(
            data, verify_hash=False, allow_empty_hash=True)
        if not outcome.valid:
            raise EvidenceSchemaError(
                str(outcome.details.get("message", "invalid manifest")),
                reason_code=outcome.reason_code, details=outcome.details)

    def to_dict(self) -> dict[str, Any]:
        lineage = self.context_lineage
        if isinstance(lineage, (list, tuple)):
            lineage = list(lineage)
        outputs = self.output_manifest
        if isinstance(outputs, (list, tuple)):
            outputs = [dict(item) if isinstance(item, Mapping) else item
                       for item in outputs]
        inputs = self.input_manifest
        if isinstance(inputs, Mapping):
            inputs = dict(inputs)
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "attempt_id": self.attempt_id,
            "fencing_token": self.fencing_token,
            "role_id": self.role_id,
            "provider_id": self.provider_id,
            "provider_session_id": self.provider_session_id,
            "parent_run_id": self.parent_run_id,
            "context_lineage": lineage,
            "input_manifest": inputs,
            "output_manifest": outputs,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "raw_log_ref": self.raw_log_ref,
            "evidence_sha256": self.evidence_sha256,
        }

    def seal(self) -> "SubAgentRunManifest":
        """Return a copy with ``evidence_sha256`` recomputed over canonical JSON."""
        digest = compute_evidence_sha256(self.to_dict())
        return replace(self, evidence_sha256=digest)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SubAgentRunManifest":
        """Strictly validate *data* (including ``evidence_sha256``) and build."""
        outcome = validate_manifest(data)
        if not outcome.valid:
            raise EvidenceSchemaError(
                str(outcome.details.get("message", "invalid manifest")),
                reason_code=outcome.reason_code, details=outcome.details)
        values = {name: data[name] for name in _FIELDS}
        return cls(**values)


# --------------------------------------------------------------------------- #
# Strict schema validation
# --------------------------------------------------------------------------- #
def _validate_manifest_dict(data: Any, *, verify_hash: bool,
                            allow_empty_hash: bool) -> ValidationOutcome:
    if not isinstance(data, Mapping):
        return _fail("MANIFEST_NOT_OBJECT", "manifest must be a JSON object")
    if "schema_version" not in data:
        return _fail(REASON_SCHEMA_VERSION_INVALID,
                     "manifest is missing schema_version")
    version = data.get("schema_version")
    if not isinstance(version, str) or version != SCHEMA_VERSION:
        return _fail(REASON_SCHEMA_VERSION_INVALID,
                     f"unknown schema_version: {version!r}",
                     expected=SCHEMA_VERSION)
    missing = [name for name in _FIELDS if name not in data]
    if missing:
        return _fail(REASON_MISSING_FIELD,
                     f"manifest missing fields: {', '.join(sorted(missing))}",
                     missing=sorted(missing))
    unknown = sorted(set(data) - set(_FIELDS))
    if unknown:
        return _fail(REASON_UNKNOWN_FIELD,
                     f"manifest has unknown fields: {', '.join(unknown)}",
                     unknown=unknown)

    for name in ("task_id", "run_id"):
        error = _safe_name_error(data[name], name)
        if error is not None:
            return _fail(REASON_UNSAFE_NAME, error, field=name)
    error = _bounded_text_error(data["attempt_id"], "attempt_id",
                                max_length=MAX_NAME_LENGTH)
    if error is not None:
        return _fail(REASON_INVALID_FIELD, error, field="attempt_id")
    token = data["fencing_token"]
    if isinstance(token, bool) or not isinstance(token, int) or token < 1:
        return _fail(REASON_INVALID_FIELD,
                     "fencing_token must be a positive integer",
                     field="fencing_token")
    role_id = data["role_id"]
    if not isinstance(role_id, str) or role_id not in ROLES:
        return _fail(REASON_INVALID_ROLE,
                     f"role_id must be one of {ROLES}", field="role_id",
                     value=role_id)
    error = _bounded_text_error(data["provider_id"], "provider_id",
                                max_length=MAX_NAME_LENGTH)
    if error is not None:
        return _fail(REASON_INVALID_FIELD, error, field="provider_id")
    session = data["provider_session_id"]
    if session is not None:
        error = _bounded_text_error(session, "provider_session_id",
                                    max_length=MAX_STRING_LENGTH,
                                    allow_empty=True)
        if error is not None:
            return _fail(REASON_INVALID_FIELD, error,
                         field="provider_session_id")
    parent = data["parent_run_id"]
    if parent is not None:
        error = _safe_name_error(parent, "parent_run_id")
        if error is not None:
            return _fail(REASON_UNSAFE_NAME, error, field="parent_run_id")

    lineage = data["context_lineage"]
    if not isinstance(lineage, (list, tuple)):
        return _fail(REASON_INVALID_FIELD,
                     "context_lineage must be a list of run ids",
                     field="context_lineage")
    if len(lineage) > MAX_LINEAGE_LENGTH:
        return _fail(REASON_INVALID_FIELD,
                     f"context_lineage exceeds {MAX_LINEAGE_LENGTH} entries",
                     field="context_lineage")
    for index, item in enumerate(lineage):
        error = _safe_name_error(item, f"context_lineage[{index}]")
        if error is not None:
            return _fail(REASON_UNSAFE_NAME, error,
                         field="context_lineage", index=index)
    if data["run_id"] in lineage:
        return _fail(REASON_INVALID_FIELD,
                     "context_lineage must exclude the manifest's own run_id",
                     field="context_lineage")

    inputs = data["input_manifest"]
    if not isinstance(inputs, Mapping):
        return _fail(REASON_INVALID_FIELD,
                     "input_manifest must be an object {ref, sha256}",
                     field="input_manifest")
    if set(inputs) != {"ref", "sha256"}:
        return _fail(REASON_INVALID_FIELD,
                     "input_manifest must contain exactly ref and sha256",
                     field="input_manifest")
    error = _relative_path_error(inputs["ref"], "input_manifest.ref")
    if error is not None:
        return _fail(REASON_PATH_ESCAPE, error, field="input_manifest.ref")
    error = _sha256_error(inputs["sha256"], "input_manifest.sha256")
    if error is not None:
        return _fail(REASON_INVALID_SHA256, error, field="input_manifest.sha256")

    outputs = data["output_manifest"]
    if not isinstance(outputs, (list, tuple)):
        return _fail(REASON_INVALID_FIELD,
                     "output_manifest must be a list", field="output_manifest")
    if len(outputs) > MAX_OUTPUT_ENTRIES:
        return _fail(REASON_INVALID_FIELD,
                     f"output_manifest exceeds {MAX_OUTPUT_ENTRIES} entries",
                     field="output_manifest")
    seen_paths: set[str] = set()
    for index, entry in enumerate(outputs):
        if not isinstance(entry, Mapping):
            return _fail(REASON_INVALID_FIELD,
                         f"output_manifest[{index}] must be an object",
                         field="output_manifest", index=index)
        if set(entry) != {"path", "sha256", "bytes"}:
            return _fail(REASON_INVALID_FIELD,
                         f"output_manifest[{index}] must contain exactly "
                         "path, sha256, bytes",
                         field="output_manifest", index=index)
        error = _relative_path_error(entry["path"],
                                     f"output_manifest[{index}].path")
        if error is not None:
            return _fail(REASON_PATH_ESCAPE, error, field="output_manifest.path",
                         index=index)
        error = _sha256_error(entry["sha256"], f"output_manifest[{index}].sha256")
        if error is not None:
            return _fail(REASON_INVALID_SHA256, error,
                         field="output_manifest.sha256", index=index)
        size = entry["bytes"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return _fail(REASON_INVALID_FIELD,
                         f"output_manifest[{index}].bytes must be a "
                         "non-negative integer",
                         field="output_manifest.bytes", index=index)
        if entry["path"] in seen_paths:
            return _fail(REASON_INVALID_FIELD,
                         f"duplicate output_manifest path: {entry['path']}",
                         field="output_manifest.path", path=entry["path"])
        seen_paths.add(entry["path"])

    started, error = _timestamp_error(data["started_at"], "started_at")
    if error is not None:
        return _fail(REASON_INVALID_TIMESTAMP, error, field="started_at")
    finished, error = _timestamp_error(data["finished_at"], "finished_at")
    if error is not None:
        return _fail(REASON_INVALID_TIMESTAMP, error, field="finished_at")
    if finished < started:
        return _fail(REASON_INVALID_TIMESTAMP,
                     "finished_at must not precede started_at",
                     field="finished_at")

    exit_code = data["exit_code"]
    if exit_code is not None:
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            return _fail(REASON_INVALID_FIELD,
                         "exit_code must be an integer or null",
                         field="exit_code")
        if exit_code < -(2 ** 31) or exit_code > 2 ** 31 - 1:
            return _fail(REASON_INVALID_FIELD,
                         "exit_code is out of range", field="exit_code")

    error = _relative_path_error(data["raw_log_ref"], "raw_log_ref")
    if error is not None:
        return _fail(REASON_PATH_ESCAPE, error, field="raw_log_ref")

    digest = data["evidence_sha256"]
    if digest == "" and allow_empty_hash:
        pass
    else:
        error = _sha256_error(digest, "evidence_sha256")
        if error is not None:
            return _fail(REASON_INVALID_SHA256, error, field="evidence_sha256")
        if verify_hash:
            try:
                computed = compute_evidence_sha256(data)
            except EvidenceSchemaError as exc:
                return _fail(exc.reason_code, exc.message)
            if computed != digest:
                return _fail(REASON_EVIDENCE_SHA256_MISMATCH,
                             "evidence_sha256 does not match canonical manifest",
                             expected=computed, actual=digest)
    return ValidationOutcome(True, "OK", {})


def validate_manifest(data: Any) -> ValidationOutcome:
    """Strictly validate a manifest mapping (schema, types, paths, hash).

    Returns a :class:`ValidationOutcome`; never raises for malformed input.
    The ``evidence_sha256`` field is recomputed and must match.
    """
    if isinstance(data, SubAgentRunManifest):
        data = data.to_dict()
    return _validate_manifest_dict(data, verify_hash=True, allow_empty_hash=False)


# --------------------------------------------------------------------------- #
# Evidence root layout and path containment
# --------------------------------------------------------------------------- #
def evidence_root_for(coord_or_workspace_root: str | os.PathLike) -> Path:
    """Return ``<root>/evidence`` for a coordination or workspace root."""
    return Path(coord_or_workspace_root) / "evidence"


def run_dir(evidence_root: str | os.PathLike, task_id: str,
            run_id: str) -> Path:
    """Return ``<evidence_root>/<TASK_ID>/<RUN_ID>`` after containment checks.

    Raises :class:`EvidencePathError` for unsafe names, symlink/reparse-point
    escapes or component-level containment failures (``TASK-1`` vs
    ``TASK-10`` prefix confusion is impossible because parts are compared).
    """
    root = Path(evidence_root)
    if root.exists() and not root.is_dir():
        raise EvidencePathError(
            f"evidence root is not a directory: {root}",
            reason_code=REASON_PATH_ESCAPE)
    root_resolved = root.resolve(strict=False)
    task_path = _checked_child(root, root_resolved, task_id, "task_id")
    _checked_child(task_path, root_resolved, run_id, "run_id")
    return root / task_id / run_id


def _ensure_layout(run_path: Path) -> None:
    run_resolved = run_path.resolve(strict=False)
    for name in _LAYOUT_DIRS:
        subdir = run_path / name
        if subdir.exists() or subdir.is_symlink():
            if _is_link_like(subdir) or not subdir.is_dir():
                raise EvidencePathError(
                    f"run layout entry {name!r} is not a plain directory",
                    reason_code=REASON_PATH_ESCAPE)
            if not _path_is_within(subdir.resolve(strict=False), run_resolved):
                raise EvidencePathError(
                    f"run layout entry {name!r} escapes the run directory",
                    reason_code=REASON_PATH_ESCAPE)
        else:
            subdir.mkdir()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise EvidenceSchemaError(
            f"cannot read evidence file {path.name}: {exc}",
            reason_code="EVIDENCE_UNREADABLE") from exc
    return digest.hexdigest()


def _raise_manifest_outcome(outcome: ValidationOutcome) -> None:
    message = str(outcome.details.get("message", "invalid manifest"))
    if outcome.reason_code in (REASON_PATH_ESCAPE, REASON_UNSAFE_NAME):
        raise EvidencePathError(message, reason_code=outcome.reason_code,
                                details=outcome.details)
    raise EvidenceSchemaError(message, reason_code=outcome.reason_code,
                              details=outcome.details)


def write_manifest(evidence_root: str | os.PathLike,
                   manifest: SubAgentRunManifest | Mapping[str, Any], *,
                   create_layout: bool = True) -> Path:
    """Persist a manifest under ``evidence/<TASK_ID>/<RUN_ID>/manifest.json``.

    Creates the run layout ``{manifest.json, input/, output/, raw/,
    verification/}``.  An empty ``evidence_sha256`` is sealed automatically; a
    non-empty wrong hash is rejected.  Refuses to overwrite an existing
    completed run manifest with :class:`RunAlreadyExists` (re-execution must
    use a new ``run_id``).  Returns the manifest path.
    """
    if isinstance(manifest, SubAgentRunManifest):
        obj = manifest.seal() if not manifest.evidence_sha256 else manifest
        data = obj.to_dict()
    elif isinstance(manifest, Mapping):
        data = dict(manifest)
        if not data.get("evidence_sha256"):
            data["evidence_sha256"] = compute_evidence_sha256(data)
        outcome = validate_manifest(data)
        if not outcome.valid:
            _raise_manifest_outcome(outcome)
        obj = SubAgentRunManifest.from_dict(data)
    else:
        raise EvidenceSchemaError("manifest must be a mapping or "
                                  "SubAgentRunManifest",
                                  reason_code="MANIFEST_NOT_OBJECT")
    outcome = validate_manifest(obj.to_dict())
    if not outcome.valid:
        _raise_manifest_outcome(outcome)

    root = Path(evidence_root)
    run_path = run_dir(root, obj.task_id, obj.run_id)
    manifest_path = run_path / "manifest.json"
    if manifest_path.exists() or manifest_path.is_symlink():
        raise RunAlreadyExists(
            f"completed run manifest already exists for "
            f"{obj.task_id}/{obj.run_id}; use a new run_id")
    run_path.mkdir(parents=True, exist_ok=True)
    if create_layout:
        _ensure_layout(run_path)

    # Apply the same path containment checks on write as on read.
    _resolve_manifest_path(run_path, obj.input_manifest["ref"],
                           "input_manifest.ref")
    _resolve_manifest_path(run_path, obj.raw_log_ref, "raw_log_ref")
    for entry in obj.output_manifest:
        _resolve_manifest_path(run_path, entry["path"],
                               "output_manifest.path")

    if manifest_path.exists() or manifest_path.is_symlink():
        raise RunAlreadyExists(
            f"completed run manifest already exists for "
            f"{obj.task_id}/{obj.run_id}; use a new run_id")
    write_json_atomic(manifest_path, obj.to_dict())
    return manifest_path


def read_manifest(evidence_root: str | os.PathLike, task_id: str,
                  run_id: str) -> SubAgentRunManifest:
    """Strictly read and verify ``evidence/<TASK_ID>/<RUN_ID>/manifest.json``.

    Recomputes ``evidence_sha256``, binds ``task_id``/``run_id`` to the
    directory, rejects path escapes and verifies every ``output_manifest``
    entry (existence, SHA-256, byte size) plus ``raw_log_ref`` existence.
    """
    root = Path(evidence_root)
    run_path = run_dir(root, task_id, run_id)
    manifest_path = run_path / "manifest.json"
    if not manifest_path.exists() and not manifest_path.is_symlink():
        raise ManifestNotFound(
            f"manifest.json not found for {task_id}/{run_id}",
            details={"task_id": task_id, "run_id": run_id})
    if _is_link_like(manifest_path):
        raise EvidencePathError(
            "manifest.json is a symlink/reparse point",
            reason_code=REASON_PATH_ESCAPE)
    run_resolved = run_path.resolve(strict=False)
    if not _path_is_within(manifest_path.resolve(strict=False), run_resolved):
        raise EvidencePathError(
            "manifest.json escapes the run directory",
            reason_code=REASON_PATH_ESCAPE)
    if not manifest_path.is_file():
        raise ManifestNotFound(
            f"manifest.json is not a regular file for {task_id}/{run_id}",
            details={"task_id": task_id, "run_id": run_id})
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise EvidenceSchemaError(
            f"cannot read manifest.json: {exc}",
            reason_code=REASON_MANIFEST_UNPARSEABLE) from exc
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        # json.JSONDecodeError is a ValueError; RecursionError covers deeply
        # nested input that json.loads cannot decode.
        raise EvidenceSchemaError(
            f"manifest.json is not valid JSON: {exc}",
            reason_code=REASON_MANIFEST_UNPARSEABLE) from exc
    if not isinstance(data, Mapping):
        raise EvidenceSchemaError("manifest.json must contain a JSON object",
                                  reason_code="MANIFEST_NOT_OBJECT")
    outcome = validate_manifest(data)
    if not outcome.valid:
        _raise_manifest_outcome(outcome)
    manifest = SubAgentRunManifest.from_dict(data)
    if manifest.task_id != task_id:
        raise EvidenceSchemaError(
            f"manifest task_id {manifest.task_id!r} does not match "
            f"directory task {task_id!r}",
            reason_code=REASON_TASK_ID_MISMATCH,
            details={"expected_task_id": task_id,
                     "manifest_task_id": manifest.task_id,
                     "run_id": manifest.run_id})
    if manifest.run_id != run_id:
        raise EvidenceSchemaError(
            f"manifest run_id {manifest.run_id!r} does not match "
            f"directory run {run_id!r}",
            reason_code=REASON_RUN_DIR_MISMATCH,
            details={"directory_run_id": run_id,
                     "manifest_run_id": manifest.run_id})

    _resolve_manifest_path(run_path, manifest.input_manifest["ref"],
                           "input_manifest.ref")
    for entry in manifest.output_manifest:
        target = _resolve_manifest_path(run_path, entry["path"],
                                        "output_manifest.path")
        if not target.exists() or not target.is_file():
            raise EvidenceFileMissing(
                f"output file missing: {entry['path']}",
                reason_code="EVIDENCE_FILE_MISSING",
                details={"path": entry["path"], "run_id": manifest.run_id,
                         "role_id": manifest.role_id})
        digest = _sha256_file(target)
        if digest != entry["sha256"]:
            raise EvidenceSchemaError(
                f"output hash mismatch for {entry['path']}",
                reason_code=REASON_OUTPUT_HASH_MISMATCH,
                details={"path": entry["path"], "expected": entry["sha256"],
                         "actual": digest, "run_id": manifest.run_id,
                         "role_id": manifest.role_id})
        size = target.stat().st_size
        if size != entry["bytes"]:
            raise EvidenceSchemaError(
                f"output size mismatch for {entry['path']}: "
                f"{size} != {entry['bytes']}",
                reason_code=REASON_OUTPUT_SIZE_MISMATCH,
                details={"path": entry["path"], "expected": entry["bytes"],
                         "actual": size, "run_id": manifest.run_id,
                         "role_id": manifest.role_id})
    raw_target = _resolve_manifest_path(run_path, manifest.raw_log_ref,
                                        "raw_log_ref")
    if not raw_target.exists() or not raw_target.is_file():
        raise EvidenceFileMissing(
            f"raw log missing: {manifest.raw_log_ref}",
            reason_code="RAW_LOG_MISSING",
            details={"path": manifest.raw_log_ref, "run_id": manifest.run_id,
                     "role_id": manifest.role_id})
    return manifest


# --------------------------------------------------------------------------- #
# Three-role physical separation
# --------------------------------------------------------------------------- #
def session_fingerprint(provider_id: str,
                        provider_session_id: str | None) -> str:
    """Deterministic fallback: ``sha256(provider_id + "\\0" + session_id)``.

    Deliberately not ``coordination.session_fingerprint.compute()`` (that
    helper hashes a different tuple); spec §4.3 fixes this exact formula.
    """
    session = provider_session_id if isinstance(provider_session_id, str) else ""
    material = f"{provider_id}\0{session}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _session_credential(manifest: SubAgentRunManifest) -> str | None:
    value = manifest.provider_session_id
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.upper() == "UNKNOWN":
        return None
    return text


def is_proper_subsequence(candidate: Any, container: Any) -> bool:
    """True iff *candidate* is a non-empty proper subsequence of *container*.

    ``B`` is contained in ``A`` iff ``B`` is non-empty, every element of ``B``
    appears in order in ``A``, and ``len(B) < len(A)``.  Identical lists (e.g.
    same-parent siblings ``[parent]`` / ``[parent]``) are therefore allowed.
    """
    if not isinstance(candidate, (list, tuple)):
        return False
    if not isinstance(container, (list, tuple)):
        return False
    if not candidate or len(candidate) >= len(container):
        return False
    iterator = iter(container)
    for item in candidate:
        if not any(item == other for other in iterator):
            return False
    return True


def _coerce_manifest(raw: Any) -> SubAgentRunManifest:
    if isinstance(raw, SubAgentRunManifest):
        return raw
    if isinstance(raw, Mapping):
        outcome = validate_manifest(raw)
        if not outcome.valid:
            raise EvidenceSchemaError(
                str(outcome.details.get("message", "invalid manifest")),
                reason_code=outcome.reason_code, details=outcome.details)
        return SubAgentRunManifest.from_dict(raw)
    raise EvidenceSchemaError("manifest must be a mapping or "
                              "SubAgentRunManifest",
                              reason_code="MANIFEST_NOT_OBJECT")


def check_independence(
        manifests_by_role: Mapping[str, SubAgentRunManifest | Mapping[str, Any]]
) -> IndependenceResult:
    """Check three-role physical separation across role manifests.

    Rules (spec §4.3):

    1. ``run_id`` must be distinct across roles;
    2. ``provider_session_id`` must be distinct when both sides are non-empty;
       if a credential is unavailable (``None`` / empty / ``"UNKNOWN"``) the
       fallback ``session_fingerprint`` is computed, but the outcome is
       ``UNKNOWN`` -- never ``VALID`` -- because distinct sessions cannot be
       proven;
    3. chain derivation is forbidden: any role whose ``context_lineage``
       contains another role's ``run_id`` (or whose lineage contains the other
       role's lineage as a proper subsequence) is an
       ``INDEPENDENCE_VIOLATION``.  Same-parent siblings with identical
       lineages such as ``[parent_run_id]`` are allowed.
    """
    if not isinstance(manifests_by_role, Mapping):
        return IndependenceResult(EvidenceStatus.INVALID, "MANIFESTS_INVALID",
                                  {"message": "manifests_by_role must be a mapping"})
    if not manifests_by_role:
        return IndependenceResult(EvidenceStatus.UNKNOWN, "NO_MANIFESTS",
                                  {"message": "no manifests supplied"})
    manifests: dict[str, SubAgentRunManifest] = {}
    for role, raw in manifests_by_role.items():
        if not isinstance(role, str) or role not in ROLES:
            return IndependenceResult(
                EvidenceStatus.INVALID, "UNKNOWN_ROLE",
                {"role_id": role, "allowed_roles": list(ROLES)})
        try:
            manifest = _coerce_manifest(raw)
        except EvidenceSchemaError as exc:
            return IndependenceResult(EvidenceStatus.INVALID, exc.reason_code,
                                      {"role_id": role, **exc.details})
        if manifest.role_id != role:
            return IndependenceResult(
                EvidenceStatus.INVALID, "ROLE_MISMATCH",
                {"expected_role": role, "manifest_role": manifest.role_id,
                 "run_id": manifest.run_id})
        manifests[role] = manifest

    role_order = [role for role in ROLES if role in manifests]

    # Rule 1: distinct run_id across roles.
    run_owner: dict[str, str] = {}
    for role in role_order:
        run_id = manifests[role].run_id
        if run_id in run_owner:
            return IndependenceResult(
                EvidenceStatus.INDEPENDENCE_VIOLATION, REASON_SAME_RUN_ID,
                {"roles": [run_owner[run_id], role], "run_id": run_id})
        run_owner[run_id] = role

    # Rule 3: no chain derivation (ancestor run_id or proper-subsequence lineage).
    for role_a in role_order:
        manifest_a = manifests[role_a]
        for role_b in role_order:
            if role_a == role_b:
                continue
            manifest_b = manifests[role_b]
            if manifest_b.run_id in manifest_a.context_lineage:
                return IndependenceResult(
                    EvidenceStatus.INDEPENDENCE_VIOLATION,
                    REASON_CHAIN_DERIVATION,
                    {"role": role_a, "derived_from_role": role_b,
                     "ancestor_run_id": manifest_b.run_id,
                     "lineage": list(manifest_a.context_lineage),
                     "kind": "run_id_in_lineage"})
            if is_proper_subsequence(manifest_b.context_lineage,
                                     manifest_a.context_lineage):
                return IndependenceResult(
                    EvidenceStatus.INDEPENDENCE_VIOLATION,
                    REASON_CHAIN_DERIVATION,
                    {"role": role_a, "derived_from_role": role_b,
                     "lineage": list(manifest_a.context_lineage),
                     "ancestor_lineage": list(manifest_b.context_lineage),
                     "kind": "lineage_subsequence"})

    # Rule 2: distinct provider sessions, UNKNOWN when a credential is absent.
    unavailable: list[str] = []
    fingerprints: dict[str, str] = {}
    for role in role_order:
        manifest = manifests[role]
        fingerprints[role] = session_fingerprint(
            manifest.provider_id, manifest.provider_session_id)
        if _session_credential(manifest) is None:
            unavailable.append(role)
    for role_a, role_b in itertools.combinations(role_order, 2):
        manifest_a = manifests[role_a]
        manifest_b = manifests[role_b]
        cred_a = _session_credential(manifest_a)
        cred_b = _session_credential(manifest_b)
        if cred_a is not None and cred_b is not None:
            if cred_a == cred_b:
                return IndependenceResult(
                    EvidenceStatus.INDEPENDENCE_VIOLATION,
                    REASON_SAME_PROVIDER_SESSION,
                    {"roles": [role_a, role_b],
                     "provider_id": manifest_a.provider_id,
                     "provider_session_id": cred_a})
        # Fallback fingerprint is always computed and reported; when either
        # credential is unavailable we fail closed as UNKNOWN below.
    if unavailable:
        return IndependenceResult(
            EvidenceStatus.UNKNOWN, REASON_SESSION_CREDENTIAL_UNAVAILABLE,
            {"roles_without_credential": unavailable,
             "roles": role_order,
             "session_fingerprints": fingerprints,
             "message": "provider_session_id unavailable; distinct sessions "
                        "cannot be proven"})
    return IndependenceResult(
        EvidenceStatus.VALID, "INDEPENDENCE_OK",
        {"roles": role_order,
         "run_ids": {role: manifests[role].run_id for role in role_order},
         "session_fingerprints": fingerprints})


# --------------------------------------------------------------------------- #
# Evidence validation
# --------------------------------------------------------------------------- #
def has_substantive_evidence(evidence: Any = None,
                             verification: Any = None) -> bool:
    """Return True only for non-empty, substantive evidence payloads.

    Truthy-but-empty containers (``{}``, ``[]``, ``""``) are **not** valid
    evidence; this guards against the legacy "truthy field means verified"
    shortcut.
    """
    def substantive(value: Any) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, Mapping):
            return any(substantive(item) for item in value.values())
        if isinstance(value, (list, tuple, set, frozenset)):
            return any(substantive(item) for item in value)
        return bool(value)

    return substantive(evidence) or substantive(verification)


def _evaluate_execution_fence(
        execution_fence: Any, task_id: str, task_context: Mapping[str, Any],
        *, default_root: str | os.PathLike | None = None,
) -> tuple[EvidenceStatus, str, dict[str, Any]]:
    """Run the advisory fence pre-check via :mod:`state_store`.

    Returns ``(VALID, ..., details)`` on success or a failure mapping:
    stale token/fence -> ``INVALID`` (``STALE_FENCING_TOKEN`` /
    ``STALE_EXECUTION_FENCE``); unverifiable -> ``UNKNOWN``
    (``FENCE_UNVERIFIABLE``).
    """
    if isinstance(execution_fence, state_store.ExecutionFenceContext):
        fence = execution_fence
    elif isinstance(execution_fence, Mapping):
        try:
            fence = state_store.ExecutionFenceContext(
                task_id=execution_fence["task_id"],
                attempt_id=execution_fence["attempt_id"],
                fencing_token=execution_fence["fencing_token"],
                run_id=execution_fence["run_id"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            return (EvidenceStatus.INVALID, "INVALID_FENCE_CONTEXT",
                    {"fence_error": str(exc)})
    else:
        return (EvidenceStatus.INVALID, "INVALID_FENCE_CONTEXT",
                {"fence_error": "execution_fence must be an "
                                "ExecutionFenceContext or mapping"})
    if fence.task_id != task_id:
        return (EvidenceStatus.INVALID, REASON_STALE_EXECUTION_FENCE,
                {"fence_error": f"fence task_id {fence.task_id!r} does not "
                                f"match task {task_id!r}",
                 "fence": fence.as_dict()})
    root = (task_context.get("coord_root")
            or task_context.get("workspace_root")
            or default_root)
    if root is None:
        return (EvidenceStatus.UNKNOWN, REASON_FENCE_UNVERIFIABLE,
                {"fence_error": "coord_root not provided; cannot locate "
                                "runtime ledger"})
    try:
        tag, verified = state_store.evaluate_fence(
            fence, root=root, mode="enforced",
            ledger_root=task_context.get("ledger_root"),
            snapshot_provider=task_context.get("snapshot_provider"))
    except state_store.StaleFencingToken as exc:
        return (EvidenceStatus.INVALID, REASON_STALE_FENCING_TOKEN,
                {"fence_error": str(exc)})
    except state_store.StaleExecutionFence as exc:
        return (EvidenceStatus.INVALID, REASON_STALE_EXECUTION_FENCE,
                {"fence_error": str(exc)})
    except state_store.FenceUnverifiable as exc:
        return (EvidenceStatus.UNKNOWN, REASON_FENCE_UNVERIFIABLE,
                {"fence_error": str(exc)})
    except state_store.ExecutionFenceError as exc:
        return (EvidenceStatus.UNKNOWN, REASON_FENCE_UNVERIFIABLE,
                {"fence_error": str(exc)})
    except Exception as exc:  # noqa: BLE001 - unreadable ledger is UNKNOWN
        return (EvidenceStatus.UNKNOWN, REASON_FENCE_UNVERIFIABLE,
                {"fence_error": f"{type(exc).__name__}: {exc}"})
    return (EvidenceStatus.VALID, "FENCE_VERIFIED",
            {"fence_audit_tag": tag, "fence_verified": bool(verified),
             "fence": fence.as_dict()})


def validate_subagent_evidence(
        manifest: SubAgentRunManifest | Mapping[str, Any] | Any,
        task_context: Mapping[str, Any] | Any,
        execution_fence: Any = None,
) -> EvidenceValidationResult:
    """Validate one sub-agent manifest against task context and optional fence.

    Does not read the filesystem; :func:`verify_task_evidence` adds disk
    binding, file hash/size checks and the three-role independence check.
    """
    if isinstance(manifest, SubAgentRunManifest):
        outcome = validate_manifest(manifest.to_dict())
        manifest_obj: SubAgentRunManifest | None = manifest
    elif isinstance(manifest, Mapping):
        outcome = validate_manifest(manifest)
        manifest_obj = (SubAgentRunManifest.from_dict(manifest)
                        if outcome.valid else None)
    else:
        return EvidenceValidationResult(
            EvidenceStatus.INVALID, "MANIFEST_NOT_OBJECT",
            {"message": "manifest must be a mapping or SubAgentRunManifest"},
            None)
    if not outcome.valid:
        return EvidenceValidationResult(
            EvidenceStatus.INVALID, outcome.reason_code, dict(outcome.details),
            None)
    assert manifest_obj is not None
    if not isinstance(task_context, Mapping):
        return EvidenceValidationResult(
            EvidenceStatus.INVALID, "TASK_CONTEXT_INVALID",
            {"message": "task_context must be a mapping"},
            manifest_obj.evidence_sha256)
    task_id = task_context.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        return EvidenceValidationResult(
            EvidenceStatus.INVALID, "TASK_CONTEXT_INVALID",
            {"message": "task_context.task_id must be a non-empty string"},
            manifest_obj.evidence_sha256)
    details: dict[str, Any] = {
        "task_id": task_id,
        "run_id": manifest_obj.run_id,
        "role_id": manifest_obj.role_id,
        "fence_checked": False,
    }
    if manifest_obj.task_id != task_id:
        details["manifest_task_id"] = manifest_obj.task_id
        return EvidenceValidationResult(
            EvidenceStatus.INVALID, REASON_TASK_ID_MISMATCH, details,
            manifest_obj.evidence_sha256)
    required_roles = task_context.get("required_roles")
    if required_roles is not None:
        if isinstance(required_roles, str):
            required_roles = [required_roles]
        if not isinstance(required_roles, (list, tuple, set, frozenset)):
            return EvidenceValidationResult(
                EvidenceStatus.INVALID, "TASK_CONTEXT_INVALID",
                {**details, "message": "required_roles must be a sequence"},
                manifest_obj.evidence_sha256)
        if manifest_obj.role_id not in required_roles:
            details["required_roles"] = list(required_roles)
            return EvidenceValidationResult(
                EvidenceStatus.INVALID, "ROLE_NOT_REQUIRED", details,
                manifest_obj.evidence_sha256)
    if execution_fence is not None:
        status, reason, fence_details = _evaluate_execution_fence(
            execution_fence, task_id, task_context)
        details.update(fence_details)
        if status is not EvidenceStatus.VALID:
            return EvidenceValidationResult(
                status, reason, details, manifest_obj.evidence_sha256)
        details["fence_checked"] = True
    else:
        details["fence_skipped"] = True
        details["fence_note"] = ("execution_fence not provided; "
                                 "fence pre-check skipped")
    return EvidenceValidationResult(
        EvidenceStatus.VALID, REASON_VALID, details,
        manifest_obj.evidence_sha256)


def _load_explicit_manifest(root: Path, task_id: str,
                            raw: Any) -> SubAgentRunManifest:
    """Resolve an explicit manifest/run_id and bind it to the on-disk run."""
    if isinstance(raw, str):
        return read_manifest(root, task_id, raw)
    if isinstance(raw, SubAgentRunManifest):
        outcome = validate_manifest(raw.to_dict())
        if not outcome.valid:
            raise EvidenceSchemaError(
                str(outcome.details.get("message", "invalid manifest")),
                reason_code=outcome.reason_code, details=outcome.details)
        provided = raw
    elif isinstance(raw, Mapping):
        outcome = validate_manifest(raw)
        if not outcome.valid:
            raise EvidenceSchemaError(
                str(outcome.details.get("message", "invalid manifest")),
                reason_code=outcome.reason_code, details=outcome.details)
        provided = SubAgentRunManifest.from_dict(raw)
    else:
        raise EvidenceSchemaError("manifest must be a mapping or "
                                  "SubAgentRunManifest",
                                  reason_code="MANIFEST_INVALID")
    disk = read_manifest(root, task_id, provided.run_id)
    if disk.evidence_sha256 != provided.evidence_sha256:
        raise EvidenceSchemaError(
            f"manifest content for run {provided.run_id!r} does not match "
            "the on-disk manifest",
            reason_code="MANIFEST_CONTENT_MISMATCH",
            details={"run_id": provided.run_id,
                     "provided_sha256": provided.evidence_sha256,
                     "disk_sha256": disk.evidence_sha256})
    return disk


def _result_from_error(exc: EvidenceError, details: dict[str, Any],
                       manifest_sha256: str | None = None
                       ) -> EvidenceValidationResult:
    merged = dict(details)
    for key, value in getattr(exc, "details", {}).items():
        merged.setdefault(key, value)
    merged["message"] = str(exc)
    if isinstance(exc, MissingEvidenceError):
        return EvidenceValidationResult(EvidenceStatus.MISSING,
                                        exc.reason_code, merged,
                                        manifest_sha256)
    if isinstance(exc, EvidencePathError):
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        exc.reason_code, merged,
                                        manifest_sha256)
    if isinstance(exc, EvidenceSchemaError):
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        exc.reason_code, merged,
                                        manifest_sha256)
    return EvidenceValidationResult(EvidenceStatus.INVALID, "EVIDENCE_INVALID",
                                    merged, manifest_sha256)


def verify_task_evidence(
        task_id: str,
        evidence_root: str | os.PathLike,
        required_roles: Any,
        manifests: Any = None,
        task_context: Mapping[str, Any] | None = None,
        *,
        execution_fence: Any = None,
) -> EvidenceValidationResult:
    """Verify evidence for a task and return the fixed status enum.

    * ``MISSING`` when a required role has no manifest / manifest file absent
      (or a listed evidence file is missing);
    * ``INVALID`` for unparseable manifests, schema errors, run/task/directory
      mismatches, hash/size mismatches, path escapes, ``evidence_sha256``
      mismatch, duplicate run ids or a manifest copied into another run dir;
    * ``INDEPENDENCE_VIOLATION`` per :func:`check_independence`;
    * ``UNKNOWN`` when a provider session credential is unavailable, the fence
      ledger is unverifiable or evidence cannot be checked;
    * ``VALID`` only when every required role passes and all checks succeed.

    ``manifests`` may be ``None`` (discover run directories under
    ``evidence/<TASK_ID>/``), a mapping ``role -> manifest | dict | run_id``,
    or a sequence of manifests.  ``task_context`` may carry ``coord_root``,
    ``ledger_root``, ``snapshot_provider``, ``run_ids`` and optional
    ``evidence``/``verification`` payloads (empty ones are never treated as
    valid evidence).  When no fence is supplied the fence check is skipped and
    recorded in ``details``; no fence result is fabricated.
    """
    details: dict[str, Any] = {
        "task_id": task_id,
        "fence_checked": False,
    }
    error = _safe_name_error(task_id, "task_id")
    if error is not None:
        details["message"] = error
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        REASON_UNSAFE_NAME, details, None)

    if isinstance(required_roles, str):
        roles = [required_roles]
    elif isinstance(required_roles, (list, tuple, set, frozenset)):
        roles = list(required_roles)
    else:
        details["message"] = "required_roles must be a sequence of role ids"
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        "INVALID_REQUIRED_ROLES", details, None)
    if not roles:
        details["message"] = "required_roles must not be empty"
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        REASON_NO_REQUIRED_ROLES, details, None)
    for role in roles:
        if not isinstance(role, str) or role not in ROLES:
            details["message"] = f"unknown required role: {role!r}"
            return EvidenceValidationResult(EvidenceStatus.INVALID,
                                            "UNKNOWN_ROLE", details, None)
    if len(set(roles)) != len(roles):
        details["message"] = "required_roles contains duplicates"
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        "DUPLICATE_REQUIRED_ROLE", details, None)
    details["required_roles"] = list(roles)

    if task_context is None:
        context: dict[str, Any] = {}
    elif isinstance(task_context, Mapping):
        context = dict(task_context)
    else:
        details["message"] = "task_context must be a mapping"
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        "TASK_CONTEXT_INVALID", details, None)
    context_task = context.get("task_id")
    if context_task is not None and context_task != task_id:
        details["message"] = (f"task_context.task_id {context_task!r} does "
                              f"not match {task_id!r}")
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        REASON_TASK_ID_MISMATCH, details, None)
    context_roles = context.get("required_roles")
    if context_roles is not None:
        if isinstance(context_roles, str):
            context_roles = [context_roles]
        if not isinstance(context_roles, (list, tuple, set, frozenset)):
            details["message"] = "task_context.required_roles must be a sequence"
            return EvidenceValidationResult(EvidenceStatus.INVALID,
                                            "TASK_CONTEXT_INVALID", details,
                                            None)
        if any(not isinstance(item, str) for item in context_roles):
            details["message"] = ("task_context.required_roles must contain only "
                                  "strings")
            return EvidenceValidationResult(EvidenceStatus.INVALID,
                                            "TASK_CONTEXT_INVALID", details,
                                            None)
        if set(context_roles) != set(roles):
            details["message"] = ("task_context.required_roles conflicts with "
                                  "the required_roles argument")
            return EvidenceValidationResult(EvidenceStatus.INVALID,
                                            "REQUIRED_ROLES_MISMATCH", details,
                                            None)
    context["task_id"] = task_id
    context["required_roles"] = list(roles)
    if ("evidence" in context or "verification" in context) and not (
            has_substantive_evidence(context.get("evidence"),
                                     context.get("verification"))):
        details["evidence_payload_ignored"] = True

    root = Path(evidence_root)
    if root.exists() and not root.is_dir():
        details["message"] = f"evidence root is not a directory: {root}"
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        REASON_PATH_ESCAPE, details, None)

    # Optional advisory execution-fence pre-check (once per verification).
    fence = execution_fence if execution_fence is not None \
        else context.get("execution_fence")
    if fence is not None:
        default_root = root.parent if root.name == "evidence" else root
        status, reason, fence_details = _evaluate_execution_fence(
            fence, task_id, context, default_root=default_root)
        details.update(fence_details)
        if status is not EvidenceStatus.VALID:
            return EvidenceValidationResult(status, reason, details, None)
        details["fence_checked"] = True
    else:
        details["fence_skipped"] = True
        details["fence_note"] = ("execution_fence not provided; "
                                 "fence pre-check skipped")

    selected: dict[str, SubAgentRunManifest] = {}
    missing_roles: list[str] = []
    problems: list[dict[str, Any]] = []

    if manifests is None:
        # Discover run directories under evidence/<TASK_ID>/.
        root_resolved = root.resolve(strict=False)
        try:
            task_path = _checked_child(root, root_resolved, task_id, "task_id")
        except EvidencePathError as exc:
            details.update(exc.details)
            details["message"] = str(exc)
            return EvidenceValidationResult(EvidenceStatus.INVALID,
                                            exc.reason_code, details, None)
        if not task_path.is_dir():
            details["missing_roles"] = list(roles)
            details["message"] = "task evidence directory is absent"
            return EvidenceValidationResult(EvidenceStatus.MISSING,
                                            REASON_MANIFEST_MISSING, details,
                                            None)
        collected: list[SubAgentRunManifest] = []
        for entry in sorted(task_path.iterdir(), key=lambda item: item.name):
            if _is_link_like(entry):
                details["message"] = (
                    f"link/reparse point in task evidence directory: "
                    f"{entry.name}")
                return EvidenceValidationResult(EvidenceStatus.INVALID,
                                                REASON_PATH_ESCAPE, details,
                                                None)
            if not entry.is_dir():
                continue
            name_error = _safe_name_error(entry.name, "run_id")
            if name_error is not None:
                details["message"] = name_error
                return EvidenceValidationResult(EvidenceStatus.INVALID,
                                                REASON_UNSAFE_NAME, details,
                                                None)
            try:
                collected.append(read_manifest(root, task_id, entry.name))
            except MissingEvidenceError as exc:
                problems.append({"run_id": entry.name,
                                 "status": EvidenceStatus.MISSING.value,
                                 "reason_code": exc.reason_code,
                                 "message": str(exc)})
            except EvidenceError as exc:
                result = _result_from_error(exc, details)
                if result.status is EvidenceStatus.MISSING:
                    result.details["run_id"] = entry.name
                    problems.append({"run_id": entry.name,
                                     "status": EvidenceStatus.MISSING.value,
                                     "reason_code": result.reason_code,
                                     "message": str(exc)})
                    continue
                result.details["run_id"] = entry.name
                return result
        seen_runs: set[str] = set()
        for manifest in collected:
            if manifest.run_id in seen_runs:
                details["message"] = (f"duplicate run_id "
                                      f"{manifest.run_id!r} in evidence tree")
                return EvidenceValidationResult(
                    EvidenceStatus.INVALID, REASON_DUPLICATE_RUN_ID, details,
                    manifest.evidence_sha256)
            seen_runs.add(manifest.run_id)
        by_role: dict[str, list[SubAgentRunManifest]] = {}
        for manifest in collected:
            by_role.setdefault(manifest.role_id, []).append(manifest)
        run_ids_context = context.get("run_ids")
        if not isinstance(run_ids_context, Mapping):
            run_ids_context = {}
        for role in roles:
            candidates = by_role.get(role, [])
            if role in run_ids_context:
                wanted = run_ids_context[role]
                candidates = [item for item in candidates
                              if item.run_id == wanted]
            if not candidates:
                missing_roles.append(role)
                continue
            if len(candidates) > 1:
                details["role_id"] = role
                details["candidate_run_ids"] = [item.run_id
                                                for item in candidates]
                details["message"] = (
                    f"multiple runs found for role {role!r}")
                return EvidenceValidationResult(
                    EvidenceStatus.INVALID, "AMBIGUOUS_ROLE_RUN", details,
                    None)
            selected[role] = candidates[0]
    elif isinstance(manifests, Mapping):
        for role in roles:
            raw = manifests.get(role)
            if raw is None:
                missing_roles.append(role)
                continue
            try:
                manifest = _load_explicit_manifest(root, task_id, raw)
            except MissingEvidenceError as exc:
                missing_roles.append(role)
                problems.append({"role_id": role,
                                 "status": EvidenceStatus.MISSING.value,
                                 "reason_code": exc.reason_code,
                                 "message": str(exc)})
                continue
            except EvidenceError as exc:
                return _result_from_error(exc, details)
            if manifest.role_id != role:
                details["role_id"] = role
                details["manifest_role"] = manifest.role_id
                details["message"] = (f"manifest role {manifest.role_id!r} "
                                      f"does not match mapping role {role!r}")
                return EvidenceValidationResult(
                    EvidenceStatus.INVALID, "ROLE_MISMATCH", details,
                    manifest.evidence_sha256)
            selected[role] = manifest
    elif isinstance(manifests, (list, tuple)):
        normalized: list[SubAgentRunManifest] = []
        for raw in manifests:
            try:
                normalized.append(_load_explicit_manifest(root, task_id, raw))
            except EvidenceError as exc:
                return _result_from_error(exc, details)
        seen_runs = set()
        for manifest in normalized:
            if manifest.run_id in seen_runs:
                details["message"] = (f"duplicate run_id "
                                      f"{manifest.run_id!r} in manifests")
                return EvidenceValidationResult(
                    EvidenceStatus.INVALID, REASON_DUPLICATE_RUN_ID, details,
                    manifest.evidence_sha256)
            seen_runs.add(manifest.run_id)
        by_role = {}
        for manifest in normalized:
            by_role.setdefault(manifest.role_id, []).append(manifest)
        run_ids_context = context.get("run_ids")
        if not isinstance(run_ids_context, Mapping):
            run_ids_context = {}
        for role in roles:
            candidates = by_role.get(role, [])
            if role in run_ids_context:
                candidates = [item for item in candidates
                              if item.run_id == run_ids_context[role]]
            if not candidates:
                missing_roles.append(role)
                continue
            if len(candidates) > 1:
                details["role_id"] = role
                details["candidate_run_ids"] = [item.run_id
                                                for item in candidates]
                details["message"] = (
                    f"multiple runs found for role {role!r}")
                return EvidenceValidationResult(
                    EvidenceStatus.INVALID, "AMBIGUOUS_ROLE_RUN", details,
                    None)
            selected[role] = candidates[0]
    else:
        details["message"] = ("manifests must be None, a mapping or a "
                              "sequence of manifests")
        return EvidenceValidationResult(EvidenceStatus.INVALID,
                                        "MANIFESTS_INVALID", details, None)

    if missing_roles:
        details["missing_roles"] = missing_roles
        if problems:
            details["problems"] = problems
        details.setdefault("message", "required role evidence is missing")
        reason = (problems[0]["reason_code"] if problems
                  and len(problems) == 1 else REASON_MANIFEST_MISSING)
        return EvidenceValidationResult(EvidenceStatus.MISSING, reason,
                                        details, None)

    # Duplicate run_id across roles (fail closed as INVALID at gate level).
    run_owner: dict[str, str] = {}
    for role in roles:
        manifest = selected[role]
        if manifest.run_id in run_owner:
            details["run_id"] = manifest.run_id
            details["roles"] = [run_owner[manifest.run_id], role]
            details["message"] = (f"duplicate run_id {manifest.run_id!r} "
                                  "across roles")
            return EvidenceValidationResult(
                EvidenceStatus.INVALID, REASON_DUPLICATE_RUN_ID, details,
                manifest.evidence_sha256)
        run_owner[manifest.run_id] = role

    # Per-manifest validation (schema + task binding; fence already checked).
    for role in roles:
        manifest = selected[role]
        result = validate_subagent_evidence(manifest, context,
                                            execution_fence=None)
        if result.status is not EvidenceStatus.VALID:
            result.details.update({
                "role_id": role,
                "run_id": manifest.run_id,
                "fence_checked": details.get("fence_checked", False),
            })
            if "fence_note" in details:
                result.details.setdefault("fence_note",
                                          details["fence_note"])
            return result

    independence = check_independence(selected)
    if independence.status is not EvidenceStatus.VALID:
        details["independence"] = independence.details
        single_hash = (selected[roles[0]].evidence_sha256
                       if len(roles) == 1 else None)
        return EvidenceValidationResult(
            independence.status, independence.reason_code, details,
            single_hash)

    details["roles_checked"] = list(roles)
    details["run_ids"] = {role: selected[role].run_id for role in roles}
    details["manifest_sha256_by_role"] = {
        role: selected[role].evidence_sha256 for role in roles}
    details["independence"] = independence.details
    single_hash = (selected[roles[0]].evidence_sha256
                   if len(roles) == 1 else None)
    return EvidenceValidationResult(EvidenceStatus.VALID, REASON_VALID,
                                    details, single_hash)
