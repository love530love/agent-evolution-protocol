"""Whether the files a finished task promised are actually on disk.

``result_readback`` already refuses evidence that is a word instead of a path.
This module is the next step it leaves open: given a contract that names each
deliverable by path -- and optionally by hash, minimum size, or required JSON
keys -- read the filesystem and report one fact per item.

Nothing here writes, repairs, downloads, or executes anything.  A relative
path resolves under the caller's root; an absolute path is checked where it
points.  A missing hash is not a failure, but the observed hash is always
reported so the next reader can pin it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Any

SCHEMA = "aep-result-contract-v1"
FIELDS = frozenset({"path", "sha256", "required_keys", "min_bytes"})
_HEX = re.compile(r"^[0-9a-f]{64}$")

VERIFIED = "VERIFIED"
MISSING = "MISSING"
NOT_A_FILE = "NOT_A_FILE"
UNREADABLE = "UNREADABLE"
TOO_SMALL = "TOO_SMALL"
HASH_MISMATCH = "HASH_MISMATCH"
INVALID_JSON = "INVALID_JSON"
KEYS_MISSING = "KEYS_MISSING"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _canonical(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")


def _digest(value: object) -> str:
    return "sha256:" + sha256(_canonical(value)).hexdigest()


def _declared_hash(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("sha256 must be a string")
    text = value.strip().lower()
    if text.startswith("sha256:"):
        text = text[7:]
    if not _HEX.fullmatch(text):
        raise ValueError("sha256 must be 64 hex characters, optionally prefixed with sha256:")
    return text


def _keys(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError("required_keys must be a non-empty list")
    seen: list[str] = []
    for key in value:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("required_keys entries must be non-empty strings")
        if key not in seen:
            seen.append(key)
    return seen


def normalize(contract: Any) -> dict[str, Any]:
    """Validate one contract and return the normalized copy it promises."""
    if not isinstance(contract, dict):
        raise ValueError("contract must be an object")
    if contract.get("schema") != SCHEMA:
        raise ValueError(f"contract schema must be {SCHEMA}")
    extra = sorted(set(contract) - {"schema", "deliverables"})
    if extra:
        raise ValueError("contract has unknown fields: " + ", ".join(extra))
    items = contract.get("deliverables")
    if not isinstance(items, list) or not items:
        raise ValueError("deliverables must be a non-empty list")
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"deliverable {index} must be an object")
        unknown = sorted(set(item) - FIELDS)
        if unknown:
            raise ValueError(f"deliverable {index} has unknown fields: " + ", ".join(unknown))
        path = item.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"deliverable {index} path must be a non-empty string")
        row: dict[str, Any] = {"path": path}
        if "sha256" in item:
            row["sha256"] = _declared_hash(item["sha256"])
        if "min_bytes" in item:
            size = item["min_bytes"]
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                raise ValueError(f"deliverable {index} min_bytes must be a non-negative integer")
            row["min_bytes"] = size
        if "required_keys" in item:
            row["required_keys"] = _keys(item["required_keys"])
        normalized.append(row)
    return {"schema": SCHEMA, "deliverables": normalized}


def load(path: Path) -> dict[str, Any]:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    return normalize(value)


def from_mission(mission: dict[str, Any]) -> dict[str, Any]:
    """Turn ``mission_intake`` deliverables into a contract.

    A plain string is a path promise only; a dict is passed through the same
    field checks as any other deliverable.
    """
    rows = mission.get("deliverables") if isinstance(mission, dict) else None
    if not isinstance(rows, list):
        raise ValueError("mission deliverables must be a list")
    items: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if isinstance(row, str):
            items.append({"path": row})
        elif isinstance(row, dict):
            items.append(row)
        else:
            raise ValueError(f"mission deliverable {index} must be a string or an object")
    return normalize({"schema": SCHEMA, "deliverables": items})


def _declared(item: dict[str, Any]) -> dict[str, Any]:
    declared = {"path": item["path"]}
    if "sha256" in item:
        declared["sha256"] = "sha256:" + item["sha256"]
    if "min_bytes" in item:
        declared["min_bytes"] = item["min_bytes"]
    if "required_keys" in item:
        declared["required_keys"] = item["required_keys"]
    return declared


def _failed(base: dict[str, Any], status: str, reason: str, **observed: Any) -> dict[str, Any]:
    return {**base, "status": status, "verified": False, "reason": reason, **observed}


def _verify_item(item: dict[str, Any], root: Path) -> dict[str, Any]:
    target = Path(item["path"])
    resolved = target if target.is_absolute() else Path(root) / target
    base = {"path": item["path"], "resolved": str(resolved), "declared": _declared(item)}
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        return _failed(base, MISSING, f"path is missing or unreadable: {exc.__class__.__name__}")
    if not resolved.is_file():
        return _failed(base, NOT_A_FILE, "path is not a regular file", bytes=size)
    if "min_bytes" in item and size < item["min_bytes"]:
        return _failed(base, TOO_SMALL,
                       f"{size} bytes is below the declared minimum {item['min_bytes']}",
                       bytes=size)
    try:
        data = resolved.read_bytes()
    except OSError as exc:
        return _failed(base, UNREADABLE, f"file could not be read: {exc.__class__.__name__}")
    observed = sha256(data).hexdigest()
    result: dict[str, Any] = {**base, "status": VERIFIED, "verified": True,
                              "bytes": size, "sha256": "sha256:" + observed}
    if "sha256" in item and observed != item["sha256"]:
        return _failed(base, HASH_MISMATCH,
                       "observed digest differs from the declared sha256",
                       bytes=size, sha256="sha256:" + observed)
    if "required_keys" in item:
        try:
            value = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _failed(base, INVALID_JSON, "required_keys was declared but the file is not valid UTF-8 JSON",
                           bytes=size, sha256="sha256:" + observed)
        if not isinstance(value, dict):
            return _failed(base, INVALID_JSON, "required_keys was declared but the JSON top level is not an object",
                           bytes=size, sha256="sha256:" + observed)
        missing = [key for key in item["required_keys"] if key not in value]
        if missing:
            return _failed(base, KEYS_MISSING, "required JSON keys are absent",
                           bytes=size, sha256="sha256:" + observed, missing_keys=missing)
    return result


def verify(contract: Any, *, root: Path | str = ".") -> dict[str, Any]:
    """Check every deliverable once and report facts, never repairs."""
    normalized = normalize(contract)
    root_path = Path(root).resolve()
    items = [_verify_item(item, root_path) for item in normalized["deliverables"]]
    verified = sum(1 for item in items if item["verified"])
    return {
        "schema": SCHEMA,
        "at": _utc(),
        "root": str(root_path),
        "contract_sha256": _digest(normalized),
        "verified": verified == len(items),
        "counts": {"total": len(items), "verified": verified,
                   "failed": len(items) - verified},
        "deliverables": items,
    }
