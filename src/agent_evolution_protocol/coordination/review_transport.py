"""Deterministic chunked-review transport state machine with serialized state-file CAS.

Transport control belongs to the host, not to model prose.  A model may skip an
ACK on the last chunk and return a complete verdict directly; this state machine
lets the host explicitly accept that verdict and mark still-unacknowledged
``SENT`` chunks as ``SUPERSEDED_BY_FINAL`` instead of re-sending material.  It
never treats an ACK string as proof of understanding, never finalizes without an
explicit host call, and never accepts a truncated or out-of-order verdict.

State-file mutations are serialized with a dedicated OS-level exclusive lock on
``<state>.lock`` (stdlib ``fcntl`` / ``msvcrt``) around the whole
read-check-transition-atomic-replace critical section.  ``expected_revision`` is
mandatory; a stale revision returns ``revision_conflict`` without overwriting
another writer's update.  The lock is local to this module's state file and
does not touch AEP's ledger lock, fsync policy or safety gate.
"""
from __future__ import annotations

import contextlib
import copy
import errno
import hashlib
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

SCHEMA = "aep-review-transport-v1"
CHUNK_STATES = ("PENDING", "SENT", "ACKED", "SUPERSEDED_BY_FINAL")
OVERALL_ACTIVE = "ACTIVE"
OVERALL_FINALIZED = "FINALIZED"
MAX_ACK_CHARS = 64
DEFAULT_MIN_CHARS = 800
DEFAULT_LOCK_TIMEOUT = 30.0
FINALIZED_BY = "host-explicit-finalize"
CONVERGENCE_REASON = "host-accepted-complete-verdict"

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_STATE_FIELDS = frozenset(
    {
        "schema",
        "revision",
        "tag_prefix",
        "package_sha256",
        "total_chunks",
        "overall_state",
        "chunks",
        "verdict_sha256",
        "finalized_by",
        "convergence_reason",
    }
)
_CHUNK_FIELDS = frozenset(
    {"index", "state", "chunk_sha256", "ack_text", "superseded_by_final_sha256"}
)


class ReviewTransportError(ValueError):
    """Deterministic transport/state-file failure with a stable reason code."""

    def __init__(self, reason: str, message: str = ""):
        self.reason = reason
        super().__init__(message or reason)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_hex64(value: Any) -> bool:
    return type(value) is str and bool(_HEX64.match(value))


def _is_int(value: Any) -> bool:
    return type(value) is int


def init_state(tag_prefix: str, package_sha256: str, total_chunks: int) -> dict[str, Any]:
    """Create a fresh ACTIVE state with contiguous chunk slots 1..N."""
    if type(tag_prefix) is not str or not tag_prefix.strip():
        raise ReviewTransportError("invalid_arguments", "tag_prefix must be a non-empty string")
    if not _is_hex64(package_sha256):
        raise ReviewTransportError("invalid_arguments", "package_sha256 must be 64 lowercase hex")
    if not _is_int(total_chunks) or total_chunks < 1 or total_chunks > 10000:
        raise ReviewTransportError("invalid_arguments", "total_chunks must be an int within 1..10000")
    state = {
        "schema": SCHEMA,
        "revision": 0,
        "tag_prefix": tag_prefix,
        "package_sha256": package_sha256,
        "total_chunks": total_chunks,
        "overall_state": OVERALL_ACTIVE,
        "chunks": [
            {
                "index": index,
                "state": "PENDING",
                "chunk_sha256": None,
                "ack_text": None,
                "superseded_by_final_sha256": None,
            }
            for index in range(1, total_chunks + 1)
        ],
        "verdict_sha256": None,
        "finalized_by": None,
        "convergence_reason": None,
    }
    validate_state(state)
    return state


def validate_state(state: Any) -> dict[str, Any]:
    """Validate full state invariants; raise ReviewTransportError('invalid_state')."""
    reason = "invalid_state"
    if not isinstance(state, dict) or set(state) != _STATE_FIELDS:
        raise ReviewTransportError(reason, "state fields mismatch")
    if state["schema"] != SCHEMA:
        raise ReviewTransportError(reason, f"state schema must be {SCHEMA}")
    if not _is_int(state["revision"]) or state["revision"] < 0:
        raise ReviewTransportError(reason, "revision must be a non-negative int")
    if type(state["tag_prefix"]) is not str or not state["tag_prefix"].strip():
        raise ReviewTransportError(reason, "tag_prefix must be a non-empty string")
    if not _is_hex64(state["package_sha256"]):
        raise ReviewTransportError(reason, "package_sha256 must be 64 lowercase hex")
    total = state["total_chunks"]
    if not _is_int(total) or total < 1 or total > 10000:
        raise ReviewTransportError(reason, "total_chunks must be an int within 1..10000")
    chunks = state["chunks"]
    if type(chunks) is not list or len(chunks) != total:
        raise ReviewTransportError(reason, "chunks length must equal total_chunks")
    overall = state["overall_state"]
    if overall not in (OVERALL_ACTIVE, OVERALL_FINALIZED):
        raise ReviewTransportError(reason, "overall_state must be ACTIVE or FINALIZED")
    seen_finalized = 0
    for expected_index, chunk in enumerate(chunks, start=1):
        if not isinstance(chunk, dict) or set(chunk) != _CHUNK_FIELDS:
            raise ReviewTransportError(reason, f"chunk {expected_index} fields mismatch")
        if chunk["index"] != expected_index or not _is_int(chunk["index"]):
            raise ReviewTransportError(reason, f"chunk index must be contiguous at {expected_index}")
        chunk_state = chunk["state"]
        if chunk_state not in CHUNK_STATES:
            raise ReviewTransportError(reason, f"chunk {expected_index} has invalid state")
        digest = chunk["chunk_sha256"]
        ack_text = chunk["ack_text"]
        superseded = chunk["superseded_by_final_sha256"]
        if chunk_state == "PENDING":
            if digest is not None or ack_text is not None or superseded is not None:
                raise ReviewTransportError(reason, f"PENDING chunk {expected_index} must be empty")
        elif chunk_state == "SENT":
            if not _is_hex64(digest) or ack_text is not None or superseded is not None:
                raise ReviewTransportError(reason, f"SENT chunk {expected_index} inconsistent")
        elif chunk_state == "ACKED":
            if not _is_hex64(digest) or type(ack_text) is not str or not ack_text or superseded is not None:
                raise ReviewTransportError(reason, f"ACKED chunk {expected_index} inconsistent")
        elif chunk_state == "SUPERSEDED_BY_FINAL":
            if not _is_hex64(digest) or ack_text is not None or not _is_hex64(superseded):
                raise ReviewTransportError(reason, f"SUPERSEDED chunk {expected_index} inconsistent")
            seen_finalized += 1
    verdict = state["verdict_sha256"]
    finalized_by = state["finalized_by"]
    convergence = state["convergence_reason"]
    if overall == OVERALL_ACTIVE:
        if verdict is not None or finalized_by is not None or convergence is not None:
            raise ReviewTransportError(reason, "ACTIVE state must not carry verdict fields")
        if seen_finalized:
            raise ReviewTransportError(reason, "ACTIVE state must not contain superseded chunks")
        if any(chunk["state"] == "SUPERSEDED_BY_FINAL" for chunk in chunks):
            raise ReviewTransportError(reason, "ACTIVE state must not contain superseded chunks")
    else:
        if not _is_hex64(verdict):
            raise ReviewTransportError(reason, "FINALIZED state requires verdict_sha256")
        if finalized_by != FINALIZED_BY or convergence != CONVERGENCE_REASON:
            raise ReviewTransportError(reason, "FINALIZED state audit fields mismatch")
        if any(chunk["state"] in ("PENDING", "SENT") for chunk in chunks):
            raise ReviewTransportError(reason, "FINALIZED state requires every chunk delivered")
        for chunk in chunks:
            if chunk["state"] == "SUPERSEDED_BY_FINAL" and chunk["superseded_by_final_sha256"] != verdict:
                raise ReviewTransportError(reason, "superseded chunk digest must equal verdict_sha256")
    return state


def _result(ok: bool, reason: str, state: dict[str, Any], *, changed: bool = False,
            **extra: Any) -> dict[str, Any]:
    payload = {"ok": ok, "reason": reason, "changed": changed, "state": state}
    payload.update(extra)
    return payload


def mark_sent(state: dict[str, Any], index: int, chunk_sha256: str) -> dict[str, Any]:
    """Move PENDING->SENT; same digest is idempotent, a different digest conflicts."""
    validate_state(state)
    if not _is_int(index) or index < 1 or index > state["total_chunks"]:
        return _result(False, "invalid_index", state)
    if not _is_hex64(chunk_sha256):
        return _result(False, "invalid_chunk_digest", state)
    if state["overall_state"] == OVERALL_FINALIZED:
        return _result(False, "already_finalized", state)
    new_state = copy.deepcopy(state)
    chunk = new_state["chunks"][index - 1]
    if chunk["state"] == "PENDING":
        chunk["state"] = "SENT"
        chunk["chunk_sha256"] = chunk_sha256
        new_state["revision"] += 1
        return _result(True, "sent", new_state, changed=True)
    if chunk["state"] == "SENT":
        if chunk["chunk_sha256"] == chunk_sha256:
            return _result(True, "already_sent", state)
        return _result(False, "conflicting_chunk_digest", state)
    return _result(False, "invalid_transition", state)


def mark_acked(state: dict[str, Any], index: int, ack_text: str) -> dict[str, Any]:
    """Move SENT->ACKED only for the exact ``收到 k/N`` marker within 64 chars."""
    validate_state(state)
    if not _is_int(index) or index < 1 or index > state["total_chunks"]:
        return _result(False, "invalid_index", state)
    if state["overall_state"] == OVERALL_FINALIZED:
        return _result(False, "already_finalized", state)
    chunk = state["chunks"][index - 1]
    if chunk["state"] == "PENDING":
        return _result(False, "chunk_not_sent", state)
    if chunk["state"] == "SUPERSEDED_BY_FINAL":
        return _result(False, "invalid_transition", state)
    if type(ack_text) is not str:
        return _result(False, "invalid_ack", state)
    cleaned = ack_text.strip()
    if chunk["state"] == "ACKED":
        if chunk["ack_text"] == cleaned:
            return _result(True, "already_acked", state)
        return _result(False, "conflicting_ack", state)
    if len(cleaned) > MAX_ACK_CHARS:
        return _result(False, "ack_too_long", state)
    marker = f"收到 {index}/{state['total_chunks']}"
    if cleaned != marker:
        return _result(False, "invalid_ack", state)
    new_state = copy.deepcopy(state)
    target = new_state["chunks"][index - 1]
    target["state"] = "ACKED"
    target["ack_text"] = cleaned
    new_state["revision"] += 1
    return _result(True, "acked", new_state, changed=True)


def finalize_with_verdict(state: dict[str, Any], verdict_text: str,
                          required_markers: list[str] | tuple[str, ...],
                          min_chars: int = DEFAULT_MIN_CHARS) -> dict[str, Any]:
    """Explicit host finalize: ordered markers + min length + all chunks sent.

    On success every still-SENT chunk becomes ``SUPERSEDED_BY_FINAL`` and records
    the verdict digest; ACKED chunks stay ACKED.  Same verdict is idempotent;
    a different verdict after finalization conflicts.
    """
    validate_state(state)
    if type(verdict_text) is not str:
        return _result(False, "invalid_arguments", state)
    if type(required_markers) not in (list, tuple) or not required_markers:
        return _result(False, "invalid_arguments", state)
    markers: list[str] = []
    for marker in required_markers:
        if type(marker) is not str or not marker:
            return _result(False, "invalid_arguments", state)
        markers.append(marker)
    if not _is_int(min_chars) or min_chars < 0:
        return _result(False, "invalid_arguments", state)
    normalized = _normalize_newlines(verdict_text)
    verdict_sha = _sha256_text(normalized)
    if state["overall_state"] == OVERALL_FINALIZED:
        if state["verdict_sha256"] == verdict_sha:
            return _result(True, "already_finalized", state)
        return _result(False, "conflicting_final_verdict", state)
    if any(chunk["state"] == "PENDING" for chunk in state["chunks"]):
        return _result(False, "chunks_not_sent", state)
    if len(normalized) < min_chars:
        return _result(False, "incomplete_verdict", state)
    cursor = 0
    for marker in markers:
        position = normalized.find(marker, cursor)
        if position < 0:
            return _result(False, "incomplete_verdict", state)
        cursor = position + len(marker)
    new_state = copy.deepcopy(state)
    superseded = 0
    for chunk in new_state["chunks"]:
        if chunk["state"] == "SENT":
            chunk["state"] = "SUPERSEDED_BY_FINAL"
            chunk["superseded_by_final_sha256"] = verdict_sha
            superseded += 1
    new_state["overall_state"] = OVERALL_FINALIZED
    new_state["verdict_sha256"] = verdict_sha
    new_state["finalized_by"] = FINALIZED_BY
    new_state["convergence_reason"] = CONVERGENCE_REASON
    new_state["revision"] += 1
    return _result(True, "finalized", new_state, changed=True, superseded_chunks=superseded)


def load_state_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read and validate a state file; missing or corrupt files fail closed."""
    target = Path(path)
    try:
        raw = target.read_bytes()
    except FileNotFoundError as exc:
        raise ReviewTransportError("state_missing", f"state file missing: {target}") from exc
    except OSError as exc:
        raise ReviewTransportError("invalid_state", f"state file unreadable: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReviewTransportError("invalid_state", f"state file is not valid UTF-8: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReviewTransportError("invalid_state", f"state JSON invalid: {exc}") from exc
    return validate_state(data)


def _atomic_replace(src: str, dst: Path) -> None:
    os.replace(src, dst)


def _write_state_atomic(path: Path, state: dict[str, Any]) -> None:
    payload = (json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    parent = path.parent if str(path.parent) else Path(".")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        _atomic_replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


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
        return DEFAULT_LOCK_TIMEOUT
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ReviewTransportError("invalid_arguments", "lock timeout must be a finite number >= 0")
    try:
        wait = float(timeout)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ReviewTransportError("invalid_arguments", "lock timeout must be a finite number >= 0") from exc
    if not math.isfinite(wait) or wait < 0.0:
        raise ReviewTransportError("invalid_arguments", "lock timeout must be a finite number >= 0")
    return wait


@contextlib.contextmanager
def _state_lock(path: Path, *, timeout: float | None = None):
    """Exclusive OS lock on a dedicated, stable ``<state>.lock`` file.

    Both Windows (``msvcrt.locking``) and POSIX (``fcntl.flock``) use bounded
    non-blocking polling against the same monotonic deadline; contention beyond
    ``timeout`` raises ``ReviewTransportError("lock_timeout")``.  Only lock
    contention errors are retried; other OS errors fail immediately with
    ``ReviewTransportError("lock_failed")``.
    """
    wait = _bounded_lock_wait(timeout)
    lock_path = Path(str(path) + ".lock")
    parent = lock_path.parent if str(lock_path.parent) else Path(".")
    if not parent.exists():
        raise ReviewTransportError("state_missing", f"state directory missing: {parent}")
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
                        raise ReviewTransportError("lock_failed", f"state lock failed: {exc}") from exc
                    if time.monotonic() >= deadline:
                        raise ReviewTransportError("lock_timeout", "state lock acquisition timed out") from exc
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
                        raise ReviewTransportError("lock_failed", f"state lock failed: {exc}") from exc
                    if time.monotonic() >= deadline:
                        raise ReviewTransportError("lock_timeout", "state lock acquisition timed out") from exc
                    time.sleep(0.01)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        handle.close()


def create_state_file(path: str | os.PathLike[str], *, tag_prefix: str,
                      package_sha256: str, total_chunks: int,
                      lock_timeout: float | None = None) -> dict[str, Any]:
    """Create a new state file under the lock; never overwrite an existing one."""
    target = Path(path)
    parent = target.parent if str(target.parent) else Path(".")
    parent.mkdir(parents=True, exist_ok=True)
    state = init_state(tag_prefix, package_sha256, total_chunks)
    with _state_lock(target, timeout=lock_timeout):
        if target.exists():
            raise ReviewTransportError("state_exists", f"state file already exists: {target}")
        _write_state_atomic(target, state)
    return _result(True, "initialized", state, changed=True)


def update_state_file(path: str | os.PathLike[str], transition: Callable[[dict[str, Any]], dict[str, Any]],
                      *, expected_revision: int, lock_timeout: float | None = None) -> dict[str, Any]:
    """Serialized read-check-transition-atomic-replace with mandatory CAS revision."""
    if not _is_int(expected_revision) or expected_revision < 0:
        raise ReviewTransportError("invalid_arguments", "expected_revision must be a non-negative int")
    target = Path(path)
    with _state_lock(target, timeout=lock_timeout):
        state = load_state_file(target)
        if state["revision"] != expected_revision:
            return _result(False, "revision_conflict", state,
                           expected_revision=expected_revision,
                           actual_revision=state["revision"])
        result = transition(state)
        if not isinstance(result, dict) or "ok" not in result or "state" not in result:
            raise ReviewTransportError("invalid_transition", "transition returned an invalid result")
        if result["ok"] and result.get("changed"):
            new_state = result["state"]
            validate_state(new_state)
            if new_state["revision"] != expected_revision + 1:
                raise ReviewTransportError("invalid_transition", "revision must increment by exactly one")
            _write_state_atomic(target, new_state)
        return result
