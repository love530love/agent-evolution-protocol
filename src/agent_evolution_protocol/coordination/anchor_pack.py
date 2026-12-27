"""Deterministic Anchor Pack builder with content-addressed immutable publication.

Anchor Packs are self-contained handoff packages for one review lane: the lane's
own previous verdict excerpt, an incremental delta, and artifact digests.  The
manifest records caller-declared source lanes and honest scan capability
(``forbidden_terms_scan_passed`` is lexical defense-in-depth only;
``cross_lane_isolation_proven`` is always false).

Publication writes immutable content-addressed files
``<prefix>.<pack_sha256>.txt`` / ``.manifest.json`` and only then atomically
replaces ``<prefix>.latest.json``.  Old versions are never overwritten or
deleted; a crash or failure before the pointer swap leaves the previous valid
version selected.  All inputs are read with a bounded ``read(max_input_bytes+1)``
so stat/read TOCTOU cannot exceed the cap.
"""
from __future__ import annotations

import contextlib
from datetime import datetime
import errno
import hashlib
import json
import math
import os
import re
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any

SCHEMA = "aep-anchor-pack-v1"
MANIFEST_SCHEMA = "aep-anchor-pack-manifest-v1"
POINTER_SCHEMA = "aep-anchor-pack-pointer-v1"
DEFAULT_MAX_BYTES = 12000
MIN_MAX_BYTES = 256
MAX_MAX_BYTES = 1048576
DEFAULT_MAX_INPUT_BYTES = 2 * 1024 * 1024
MANIFEST_MAX_BYTES = 64 * 1024
PUBLISH_LOCK_TIMEOUT = 30.0
_NUMERIC_REVISION = re.compile(r"^\d+$")
_UTC_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

LANE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)

LANE_ALIASES = {
    "chatgpt": ("google", "gemini", "ai mode", "ai模式", "bard", "deepmind", "google ai"),
    "google": ("chatgpt", "openai", "gpt-4", "gpt-5", "gpt4", "gpt5"),
}
LANE_CODES = {"chatgpt": "cg", "google": "gg"}
LANE_URLS = {
    "chatgpt": ("gemini.google.com", "google.com/search", "google.com/aimode"),
    "google": ("chatgpt.com/c/", "chat.openai.com"),
}
_FINGERPRINT_RE = re.compile(r"r(\d{1,3})([a-z]{2})")
_ATTRIBUTION_RE = re.compile(
    r"(?:chatgpt|openai|google|gemini)\s*(?:认为|建议|裁决|评审|said|says|recommends|verdict|approve|request_changes)"
)
_ATTRIBUTION_PHRASES = ("gemini", "google ai mode")


class AnchorPackError(ValueError):
    """Deterministic Anchor Pack failure with stable reason and optional details."""

    def __init__(self, reason: str, message: str = "", *, details: dict[str, Any] | None = None):
        self.reason = reason
        self.details = details or {}
        super().__init__(message or reason)


def normalize_for_scan(text: str) -> str:
    """NFKC + zero-width removal + whitespace folding + casefold."""
    normalized = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)
    return re.sub(r"\s+", " ", normalized).casefold()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _parse_utc(value: Any):
    if type(value) is not str or not _UTC_ISO.match(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def _validate_lane(lane: Any) -> str:
    if type(lane) is not str or not LANE_RE.match(lane):
        raise AnchorPackError("invalid_lane", "lane must match [a-z][a-z0-9_-]{0,31}")
    return lane


def _validate_label(label: Any) -> str:
    if type(label) is not str or not LABEL_RE.match(label):
        raise AnchorPackError("invalid_label", "label must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    return label


def _validate_text_field(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if type(value) is not str or (not allow_empty and not value.strip()):
        raise AnchorPackError("invalid_arguments", f"{field} must be a non-empty string")
    if _CONTROL.search(value):
        raise AnchorPackError("invalid_arguments", f"{field} must not contain control characters")
    return value


def prepare_input(path: str | os.PathLike[str], *, kind: str, label: str,
                  source_lane: str, max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES) -> dict[str, Any]:
    """Read one input with a bounded read and strict UTF-8 decoding."""
    _validate_label(label)
    if type(max_input_bytes) is not int or max_input_bytes <= 0:
        raise AnchorPackError("invalid_arguments", "max_input_bytes must be a positive int")
    target = Path(path)
    try:
        with target.open("rb") as handle:
            data = handle.read(max_input_bytes + 1)
    except OSError as exc:
        raise AnchorPackError("input_unreadable", f"{kind} {label}: {exc}") from exc
    if len(data) > max_input_bytes:
        raise AnchorPackError(
            "input_too_large",
            f"{kind} {label} exceeds max_input_bytes={max_input_bytes}",
            details={"kind": kind, "label": label, "limit": max_input_bytes},
        )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AnchorPackError("invalid_utf8", f"{kind} {label}: {exc}") from exc
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    encoded = text.encode("utf-8")
    return {
        "kind": kind,
        "label": label,
        "source_lane": source_lane,
        "origin": "file",
        "text": text,
        "bytes": len(encoded),
        "sha256": _sha256_bytes(encoded),
        "source_bytes": len(data),
        "source_sha256": _sha256_bytes(data),
    }


def material_from_text(kind: str, label: str, source_lane: str, text: str) -> dict[str, Any]:
    """Build a memory material whose canonical bytes/hash are over normalized text.

    ``bytes``/``sha256`` always describe the normalized LF text that is scanned
    and packed; ``source_bytes``/``source_sha256`` describe the original raw
    input (identical to text bytes/hash for in-memory materials, and the raw
    file bytes for ``prepare_input``).  ``_validate_materials`` re-derives the
    text identity from ``text`` so a caller cannot forge ``bytes``/``sha256``.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    encoded = normalized.encode("utf-8")
    digest = _sha256_bytes(encoded)
    return {
        "kind": kind,
        "label": label,
        "source_lane": source_lane,
        "origin": "memory",
        "text": normalized,
        "bytes": len(encoded),
        "sha256": digest,
        "source_bytes": len(encoded),
        "source_sha256": digest,
    }


def _find_hits(normalized_text: str, terms: list[str], *, kind: str) -> list[dict[str, Any]]:
    hits = []
    for term in terms:
        index = normalized_text.find(term)
        if index >= 0:
            hits.append({"kind": kind, "term": term, "offset": index})
    return hits


def _fingerprint_hits(normalized_text: str, lane: str) -> list[dict[str, Any]]:
    target_code = LANE_CODES.get(lane)
    if target_code is None:
        return []
    known_codes = set(LANE_CODES.values())
    hits = []
    for match in _FINGERPRINT_RE.finditer(normalized_text):
        code = match.group(2)
        if code in known_codes and code != target_code:
            hits.append({"kind": "session_fingerprint", "term": match.group(0), "offset": match.start()})
    return hits


def _url_hits(normalized_text: str, lane: str) -> list[dict[str, Any]]:
    hits = []
    for url in LANE_URLS.get(lane, ()):
        index = normalized_text.find(url)
        if index >= 0:
            hits.append({"kind": "other_lane_url", "term": url, "offset": index})
    return hits


def _scan_text(text: str, *, lane: str, explicit_terms: list[str], profile: str) -> list[dict[str, Any]]:
    normalized = normalize_for_scan(text)
    hits = _find_hits(normalized, explicit_terms, kind="explicit_term")
    if profile == "strict":
        aliases = [normalize_for_scan(alias) for alias in LANE_ALIASES.get(lane, ())]
        hits.extend(_find_hits(normalized, aliases, kind="other_lane_alias"))
    elif profile == "attribution":
        for match in _ATTRIBUTION_RE.finditer(normalized):
            hits.append({"kind": "attribution_phrase", "term": match.group(0), "offset": match.start()})
        hits.extend(_find_hits(normalized, list(_ATTRIBUTION_PHRASES), kind="attribution_phrase"))
    else:
        raise AnchorPackError("invalid_scan_profile", f"unknown scan profile: {profile}")
    hits.extend(_fingerprint_hits(normalized, lane))
    hits.extend(_url_hits(normalized, lane))
    hits.sort(key=lambda hit: (hit["offset"], hit["kind"], hit["term"]))
    return hits


def _validate_materials(lane: str, materials: list[dict[str, Any]]) -> tuple[dict, dict, list[dict]]:
    prev = None
    delta = None
    artifacts: list[dict[str, Any]] = []
    labels: set[str] = set()
    for item in materials:
        if not isinstance(item, dict):
            raise AnchorPackError("invalid_arguments", "material must be an object")
        for field in ("kind", "label", "source_lane", "origin", "text", "bytes", "sha256",
                      "source_bytes", "source_sha256"):
            if field not in item:
                raise AnchorPackError("invalid_arguments", f"material missing {field}")
        kind = item["kind"]
        label = _validate_label(item["label"])
        if label in labels:
            raise AnchorPackError("duplicate_label", f"duplicate material label: {label}")
        labels.add(label)
        source_lane = item["source_lane"]
        if type(source_lane) is not str or not (source_lane == "shared" or LANE_RE.match(source_lane)):
            raise AnchorPackError("invalid_source_lane", f"invalid source lane: {source_lane!r}")
        if type(item["text"]) is not str:
            raise AnchorPackError("invalid_arguments", "material text must be a string")
        encoded = item["text"].encode("utf-8")
        expected_bytes = len(encoded)
        expected_sha = _sha256_bytes(encoded)
        if (type(item["bytes"]) is not int or item["bytes"] != expected_bytes
                or type(item["sha256"]) is not str or item["sha256"] != expected_sha):
            raise AnchorPackError("material_integrity_mismatch",
                                  f"material {label} bytes/sha256 do not match text")
        origin = item["origin"]
        if origin not in ("file", "memory"):
            raise AnchorPackError("invalid_arguments", "material origin must be file or memory")
        if type(item["source_bytes"]) is not int or item["source_bytes"] < 0 \
                or type(item["source_sha256"]) is not str or not _HEX64.match(item["source_sha256"]):
            raise AnchorPackError("invalid_arguments", "material source bytes/sha256 invalid")
        if origin == "memory" and (item["source_bytes"] != expected_bytes
                                   or item["source_sha256"] != expected_sha):
            raise AnchorPackError("material_integrity_mismatch",
                                  f"memory material {label} source identity mismatch")
        if kind == "prev_verdict":
            if prev is not None:
                raise AnchorPackError("invalid_arguments", "exactly one prev_verdict is required")
            if source_lane != lane:
                raise AnchorPackError("source_lane_mismatch",
                                      "prev_verdict source_lane must equal target lane")
            prev = item
        elif kind == "delta":
            if delta is not None:
                raise AnchorPackError("invalid_arguments", "exactly one delta is required")
            if source_lane not in ("shared", lane):
                raise AnchorPackError("source_lane_forbidden",
                                      "delta source_lane must be shared or the target lane")
            delta = item
        elif kind == "artifact":
            if source_lane not in ("shared", lane):
                raise AnchorPackError("source_lane_forbidden",
                                      "artifact source_lane must be shared or the target lane")
            artifacts.append(item)
        else:
            raise AnchorPackError("invalid_arguments", f"unknown material kind: {kind}")
    if prev is None or delta is None:
        raise AnchorPackError("invalid_arguments", "prev_verdict and delta are required")
    artifacts.sort(key=lambda item: item["label"])
    return prev, delta, artifacts


def build_pack_from_materials(*, lane: str, task_id: str, revision: str,
                              materials: list[dict[str, Any]],
                              forbidden_terms: list[str] | tuple[str, ...] = (),
                              max_bytes: int = DEFAULT_MAX_BYTES,
                              generated_at: str | None = None) -> tuple[str, dict[str, Any]]:
    """Build deterministic pack text and manifest from validated material objects."""
    _validate_lane(lane)
    _validate_text_field(task_id, "task_id")
    _validate_text_field(revision, "revision")
    if type(max_bytes) is not int or not (MIN_MAX_BYTES <= max_bytes <= MAX_MAX_BYTES):
        raise AnchorPackError("invalid_arguments",
                              f"max_bytes must be within {MIN_MAX_BYTES}..{MAX_MAX_BYTES}")
    if generated_at is not None:
        _validate_text_field(generated_at, "generated_at")
        if _parse_utc(generated_at) is None:
            raise AnchorPackError("invalid_arguments",
                                  "generated_at must be a real UTC ISO-8601 timestamp YYYY-MM-DDTHH:MM:SSZ")
    if not isinstance(forbidden_terms, (list, tuple)):
        raise AnchorPackError("invalid_arguments", "forbidden_terms must be a list")
    explicit_terms: list[str] = []
    for term in forbidden_terms:
        if type(term) is not str or not term.strip():
            raise AnchorPackError("invalid_arguments", "forbidden terms must be non-empty strings")
        explicit_terms.append(normalize_for_scan(term))
    explicit_terms = sorted(set(explicit_terms))
    if lane not in LANE_ALIASES and not explicit_terms:
        raise AnchorPackError("forbidden_terms_required",
                              "unknown lane requires at least one explicit forbidden term")
    prev, delta, artifacts = _validate_materials(lane, materials)

    header_lines = [
        "# AEP Anchor Pack",
        f"schema: {SCHEMA}",
        f"lane: {lane}",
        f"task_id: {task_id}",
        f"revision: {revision}",
    ]
    if generated_at is not None:
        header_lines.append(f"generated_at: {generated_at}")
    header_lines.extend([
        f"prev_verdict_source_lane: {prev['source_lane']}",
        f"delta_source_lane: {delta['source_lane']}",
        "inputs:",
    ])
    ordered = [prev, delta, *artifacts]
    for item in ordered:
        header_lines.append(
            f"- kind={item['kind']} label={item['label']} source_lane={item['source_lane']} "
            f"origin={item['origin']} bytes={item['bytes']} sha256={item['sha256']} "
            f"source_sha256={item['source_sha256']}"
        )
    header_text = "\n".join(header_lines) + "\n"

    scan_plan = [
        ("header", "strict", header_text),
        ("prev_verdict", "strict", prev["text"]),
        ("delta", "attribution", delta["text"]),
    ]
    for artifact in artifacts:
        scan_plan.append((f"artifact:{artifact['label']}", "attribution", artifact["text"]))
    for section, profile, text in scan_plan:
        hits = _scan_text(text, lane=lane, explicit_terms=explicit_terms, profile=profile)
        if hits:
            hit = hits[0]
            raise AnchorPackError(
                "forbidden_term_hit",
                f"{section}: {hit['kind']} {hit['term']!r} at offset {hit['offset']}",
                details={"section": section, "scan_profile": profile, **hit},
            )

    body_parts = [
        header_text,
        "## Previous Verdict (same lane)\n",
        prev["text"].rstrip("\n") + "\n",
        "## Delta\n",
        delta["text"].rstrip("\n") + "\n",
        "## Artifacts\n",
    ]
    if artifacts:
        for artifact in artifacts:
            body_parts.append(
                f"### artifact: {artifact['label']} (sha256={artifact['sha256']}, bytes={artifact['bytes']})\n"
            )
            body_parts.append(artifact["text"].rstrip("\n") + "\n")
    else:
        body_parts.append("(none)\n")
    pack_text = "\n".join(body_parts)
    pack_bytes = pack_text.encode("utf-8")
    if len(pack_bytes) > max_bytes:
        raise AnchorPackError(
            "pack_too_large",
            f"pack is {len(pack_bytes)} bytes, exceeds max_bytes={max_bytes}",
            details={"bytes": len(pack_bytes), "max_bytes": max_bytes},
        )
    pack_sha = _sha256_bytes(pack_bytes)
    manifest_inputs = []
    for item in ordered:
        profile = "strict" if item["kind"] == "prev_verdict" else "attribution"
        manifest_inputs.append({
            "kind": item["kind"],
            "label": item["label"],
            "source_lane": item["source_lane"],
            "origin": item["origin"],
            "bytes": item["bytes"],
            "sha256": item["sha256"],
            "source_bytes": item["source_bytes"],
            "source_sha256": item["source_sha256"],
            "scan_profile": profile,
            "scanned_bytes": len(item["text"].encode("utf-8")),
            "scan_passed": True,
        })
    strict_terms = sorted(set(explicit_terms) | {
        normalize_for_scan(alias) for alias in LANE_ALIASES.get(lane, ())
    })
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "pack_schema": SCHEMA,
        "pack_sha256": pack_sha,
        "pack_bytes": len(pack_bytes),
        "lane": lane,
        "task_id": task_id,
        "revision": revision,
        "max_bytes": max_bytes,
        "inputs": manifest_inputs,
        "header_scan_profile": "strict",
        "header_scan_passed": True,
        "forbidden_terms_checked": strict_terms,
        "attribution_patterns_checked": [
            "attribution_regex", "gemini", "google ai mode", "session_fingerprint", "other_lane_urls"
        ],
        "forbidden_terms_scan_passed": True,
        "cross_lane_isolation_proven": False,
        "source_attestation": "caller-declared",
        "scan_capability_note": "lexical defense-in-depth only; not proof of source isolation",
    }
    if generated_at is not None:
        manifest["generated_at"] = generated_at
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if len(manifest_bytes) > MANIFEST_MAX_BYTES:
        raise AnchorPackError("manifest_too_large", f"manifest is {len(manifest_bytes)} bytes")
    return pack_text, manifest


def _atomic_replace(src: str, dst: Path) -> None:
    os.replace(src, dst)


def _write_temp_file(directory: Path, prefix: str, data: bytes) -> str:
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(directory))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return tmp_name


def _write_immutable_version_file(path: Path, data: bytes) -> str:
    if path.exists():
        existing = path.read_bytes()
        if existing == data:
            return "exists_identical"
        raise AnchorPackError("version_file_conflict",
                              f"immutable version file exists with different bytes: {path.name}")
    try:
        tmp_name = _write_temp_file(path.parent, f".{path.name}.", data)
    except OSError as exc:
        raise AnchorPackError("version_publish_failed", f"{path.name}: {exc}") from exc
    try:
        _atomic_replace(tmp_name, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise AnchorPackError("version_publish_failed", f"{path.name}: {exc}") from exc
    return "created"


def _verify_version_file(path: Path, expected: bytes) -> None:
    try:
        actual = path.read_bytes()
    except OSError as exc:
        raise AnchorPackError("version_verify_failed", f"{path.name}: {exc}") from exc
    if actual != expected:
        raise AnchorPackError("version_verify_failed", f"{path.name} digest mismatch")


def _write_pointer_atomic(path: Path, data: bytes) -> None:
    try:
        tmp_name = _write_temp_file(path.parent, f".{path.name}.", data)
    except OSError as exc:
        raise AnchorPackError("pointer_publish_failed", f"{path.name}: {exc}") from exc
    try:
        _atomic_replace(tmp_name, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise AnchorPackError("pointer_publish_failed", f"{path.name}: {exc}") from exc


def _lock_contention(exc: OSError) -> bool:
    """True only for OS errors that actually mean another holder owns the lock."""
    if exc.errno in (errno.EACCES, errno.EAGAIN):
        return True
    if os.name == "nt" and getattr(exc, "winerror", None) in (33, 170):
        # ERROR_LOCK_VIOLATION / ERROR_LOCKED from msvcrt.locking.
        return True
    return False


def _bounded_lock_wait(timeout: float | None) -> float:
    if timeout is None:
        return PUBLISH_LOCK_TIMEOUT
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise AnchorPackError("invalid_arguments", "lock timeout must be a finite number >= 0")
    try:
        wait = float(timeout)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AnchorPackError("invalid_arguments", "lock timeout must be a finite number >= 0") from exc
    if not math.isfinite(wait) or wait < 0.0:
        raise AnchorPackError("invalid_arguments", "lock timeout must be a finite number >= 0")
    return wait


@contextlib.contextmanager
def _publish_lock(directory: Path, name: str, *, timeout: float | None = None):
    """Serialize publications per prefix with a stable OS lock file and bounded wait."""
    wait = _bounded_lock_wait(timeout)
    lock_path = directory / f"{name}.publish.lock"
    handle = open(lock_path, "a+b")
    try:
        fd = handle.fileno()
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            deadline = time.monotonic() + wait
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if not _lock_contention(exc):
                        raise AnchorPackError("publish_lock_failed",
                                              f"anchor pack publish lock failed: {exc}") from exc
                    if time.monotonic() >= deadline:
                        raise AnchorPackError("publish_lock_timeout",
                                              "anchor pack publish lock timed out") from exc
                    time.sleep(0.01)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    handle.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if not _lock_contention(exc):
                        raise AnchorPackError("publish_lock_failed",
                                              f"anchor pack publish lock failed: {exc}") from exc
                    if time.monotonic() >= deadline:
                        raise AnchorPackError("publish_lock_timeout",
                                              "anchor pack publish lock timed out") from exc
                    time.sleep(0.01)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        handle.close()


def _read_pointer(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnchorPackError("pointer_invalid", f"existing pointer is unreadable: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != POINTER_SCHEMA:
        raise AnchorPackError("pointer_invalid", "existing pointer schema is invalid")
    if not isinstance(data.get("pack_sha256"), str) or not _HEX64.match(data["pack_sha256"]):
        raise AnchorPackError("pointer_invalid", "existing pointer pack_sha256 is invalid")
    old_revision = data.get("revision")
    if type(old_revision) is not str or not old_revision or "\n" in old_revision or "\r" in old_revision:
        raise AnchorPackError("pointer_invalid", "existing pointer revision is invalid")
    if "generated_at" in data and (type(data["generated_at"]) is not str
                                   or _parse_utc(data["generated_at"]) is None):
        raise AnchorPackError("pointer_invalid", "existing pointer generated_at is invalid")
    return data


def _check_pointer_ordering(existing: dict[str, Any], new_revision: str,
                            new_pack_sha: str, new_generated_at: str | None,
                            *, new_manifest_sha: str | None = None) -> str:
    """Refuse a stale or incomparable publication from overwriting a newer pointer.

    Ordering is evaluated *before* any identical-digest shortcut, so a stale,
    damaged or incomparable pointer can never be treated as an idempotent republish
    even when the pack text is unchanged.

    * both revisions numeric strings: integer comparison;
    * one numeric and one non-numeric: fail closed ``incomparable_revision``;
    * both non-numeric: both sides need valid canonical UTC ``generated_at``
      timestamps; missing/invalid timestamps fail closed ``incomparable_revision``;
    * equal ordering key: allowed only when both pack digest and manifest digest
      match the pointer (true idempotency), otherwise ``version_conflict``;
    * returns ``"equal"`` for an exact identical republish, ``"newer"`` otherwise.
    """
    identical = (existing.get("pack_sha256") == new_pack_sha
                 and new_manifest_sha is not None
                 and existing.get("manifest_sha256") == new_manifest_sha)
    old_revision = existing.get("revision")
    old_is_num = type(old_revision) is str and bool(_NUMERIC_REVISION.match(old_revision))
    new_is_num = type(new_revision) is str and bool(_NUMERIC_REVISION.match(new_revision))
    if old_is_num and new_is_num:
        old_value = int(old_revision)
        new_value = int(new_revision)
        if new_value < old_value:
            raise AnchorPackError(
                "stale_publication",
                f"revision {new_revision} is older than current pointer revision {old_revision}")
        if new_value == old_value:
            if identical:
                return "equal"
            raise AnchorPackError(
                "version_conflict",
                f"revision {new_revision} already points to a different publication")
        return "newer"
    if old_is_num != new_is_num:
        raise AnchorPackError(
            "incomparable_revision",
            "cannot order a numeric revision against a non-numeric revision")
    old_dt = _parse_utc(existing.get("generated_at"))
    new_dt = _parse_utc(new_generated_at)
    if old_dt is None or new_dt is None:
        raise AnchorPackError(
            "incomparable_revision",
            "non-numeric revisions require valid canonical UTC generated_at on both sides")
    if new_dt < old_dt:
        raise AnchorPackError(
            "stale_publication",
            "generated_at is older than the current pointer")
    if new_dt == old_dt:
        if identical:
            return "equal"
        raise AnchorPackError(
            "version_conflict",
            "generated_at equals the current pointer but the publication differs")
    return "newer"


def publish_anchor_pack(out_dir: str | os.PathLike[str], name: str, pack_text: str,
                        manifest: dict[str, Any],
                        *, lock_timeout: float | None = None) -> dict[str, Any]:
    """Publish immutable version files, verify them, then atomically swap the pointer.

    Publications per ``name`` are serialized with a stable OS lock file and
    bounded wait.  The pointer is the single commit point and carries the
    manifest revision; older or incomparable revisions are refused with
    ``stale_publication`` / ``incomparable_revision`` / ``version_conflict`` so
    an old build cannot overwrite a newer one.
    """
    _validate_label(name)
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    pack_bytes = pack_text.encode("utf-8")
    pack_sha = _sha256_bytes(pack_bytes)
    if manifest.get("pack_sha256") != pack_sha:
        raise AnchorPackError("manifest_mismatch", "manifest pack_sha256 does not match pack text")
    if manifest.get("pack_bytes") != len(pack_bytes):
        raise AnchorPackError("manifest_mismatch", "manifest pack_bytes does not match pack text")
    new_revision = manifest.get("revision")
    if type(new_revision) is not str or not new_revision or "\n" in new_revision or "\r" in new_revision:
        raise AnchorPackError("manifest_mismatch", "manifest revision must be a non-empty single-line str")
    new_generated_at = manifest.get("generated_at")
    if "generated_at" in manifest and (type(new_generated_at) is not str
                                       or _parse_utc(new_generated_at) is None):
        raise AnchorPackError("manifest_mismatch", "manifest generated_at must be canonical UTC ISO-8601")
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    manifest_sha = _sha256_bytes(manifest_bytes)
    pack_name = f"{name}.{pack_sha}.txt"
    manifest_name = f"{name}.{pack_sha}.manifest.json"
    pointer_name = f"{name}.latest.json"
    pack_path = directory / pack_name
    manifest_path = directory / manifest_name
    pointer_path = directory / pointer_name
    with _publish_lock(directory, name, timeout=lock_timeout):
        existing_pointer = _read_pointer(pointer_path)
        order = "newer"
        if existing_pointer is not None:
            order = _check_pointer_ordering(existing_pointer, new_revision, pack_sha,
                                            new_generated_at, new_manifest_sha=manifest_sha)
        pack_status = _write_immutable_version_file(pack_path, pack_bytes)
        manifest_status = _write_immutable_version_file(manifest_path, manifest_bytes)
        _verify_version_file(pack_path, pack_bytes)
        _verify_version_file(manifest_path, manifest_bytes)
        if order == "equal":
            pointer_status = "exists_identical"
        else:
            pointer = {
                "schema": POINTER_SCHEMA,
                "pack_file": pack_name,
                "manifest_file": manifest_name,
                "pack_sha256": pack_sha,
                "manifest_sha256": manifest_sha,
                "revision": new_revision,
            }
            if "generated_at" in manifest:
                pointer["generated_at"] = manifest["generated_at"]
            pointer_bytes = (json.dumps(pointer, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
            pointer_status = "updated" if existing_pointer is not None else "created"
            _write_pointer_atomic(pointer_path, pointer_bytes)
    return {
        "ok": True,
        "published": True,
        "out_dir": str(directory),
        "pack_file": pack_name,
        "manifest_file": manifest_name,
        "pointer_file": pointer_name,
        "pack_sha256": pack_sha,
        "manifest_sha256": manifest_sha,
        "pack_bytes": len(pack_bytes),
        "manifest_bytes": len(manifest_bytes),
        "version_files": {"pack": pack_status, "manifest": manifest_status},
        "pointer_status": pointer_status,
    }


def parse_artifact_spec(spec: str) -> tuple[str, str, str]:
    """Parse ``label=path[@lane]``; default lane is ``shared``."""
    if type(spec) is not str or "=" not in spec:
        raise AnchorPackError("invalid_artifact_spec", "artifact must be label=path[@lane]")
    label, rest = spec.split("=", 1)
    _validate_label(label)
    source_lane = "shared"
    if "@" in rest:
        candidate_path, candidate_lane = rest.rsplit("@", 1)
        if candidate_path and LANE_RE.match(candidate_lane):
            rest = candidate_path
            source_lane = candidate_lane
    if not rest:
        raise AnchorPackError("invalid_artifact_spec", "artifact path is empty")
    return label, rest, source_lane


def build_from_paths(*, lane: str, task_id: str, revision: str,
                     prev_verdict_path: str | os.PathLike[str],
                     prev_verdict_source_lane: str,
                     delta_path: str | os.PathLike[str],
                     delta_source_lane: str = "shared",
                     artifact_specs: list[str] | tuple[str, ...] = (),
                     forbidden_terms: list[str] | tuple[str, ...] = (),
                     max_bytes: int = DEFAULT_MAX_BYTES,
                     max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES,
                     generated_at: str | None = None) -> tuple[str, dict[str, Any]]:
    """File-oriented convenience wrapper used by the CLI."""
    _validate_lane(lane)
    if prev_verdict_source_lane != lane:
        raise AnchorPackError("source_lane_mismatch",
                              "prev_verdict source_lane must equal target lane")
    if delta_source_lane not in ("shared", lane):
        raise AnchorPackError("source_lane_forbidden",
                              "delta source_lane must be shared or the target lane")
    materials = [
        prepare_input(prev_verdict_path, kind="prev_verdict", label="prev_verdict",
                      source_lane=prev_verdict_source_lane, max_input_bytes=max_input_bytes),
        prepare_input(delta_path, kind="delta", label="delta",
                      source_lane=delta_source_lane, max_input_bytes=max_input_bytes),
    ]
    for spec in artifact_specs:
        label, path, source_lane = parse_artifact_spec(spec)
        if source_lane not in ("shared", lane):
            raise AnchorPackError("source_lane_forbidden",
                                  "artifact source_lane must be shared or the target lane")
        materials.append(prepare_input(path, kind="artifact", label=label,
                                       source_lane=source_lane, max_input_bytes=max_input_bytes))
    return build_pack_from_materials(lane=lane, task_id=task_id, revision=revision,
                                     materials=materials, forbidden_terms=forbidden_terms,
                                     max_bytes=max_bytes, generated_at=generated_at)
