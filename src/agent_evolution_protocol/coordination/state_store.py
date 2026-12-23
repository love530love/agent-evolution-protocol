"""Unified shared-state write path and advisory execution-fence pre-check.

TASK-001A foundation for v0.7.26.  Every shared state write that migrates to
this module goes through **one** lock primitive
(:class:`agent_evolution_protocol.federation.locking.workspace_lock`) and
**one** atomic-write implementation
(:func:`agent_evolution_protocol.coordination.foundation.io.write_json_atomic` /
``write_text_atomic``).  No second lock engine or temp-file writer lives here.

Lock registry and hierarchy (spec §3.2)
---------------------------------------

============================================================  =====  ===========================================  ======================================================
Domain        Lock file (relative to coordination root)      Level  Role                                         Allowed acquisition context
============================================================  =====  ===========================================  ======================================================
``claims``    ``claims/.lock``                               L0     leaf (claim gate)                            top-level only; nothing may be acquired inside
``evolution`` ``evolution/.lock``                              L1     transaction lock                             top-level only; may acquire L2 and/or L3 inside
``liveness``  ``liveness/.lock``                             L2     liveness sentinel lock                       top-level, or inside L1 (existing ``release_claim`` nesting)
``state``     ``state/.lock``                                L3     shared state (task_states/wake/supervisor/journal index)  top-level, inside L1, or inside L1→L2
============================================================  =====  ===========================================  ======================================================

Allowed nestings: ``L1→L2`` (the existing
``evolution_loop.process`` → ``liveness_sentinel.release_claim`` nesting),
``L1→L3`` (without L2), and ``L1→L2→L3``.  Forbidden: ``L3→L1``, ``L3→L2``,
``L2→L1``, ``L2→L3``, ``L0→anything``, ``L1→L3→L2``.  The assertion is
thread-local (``threading.local``) and only covers the four registered locks;
it never queries cross-process state, so it is cheap.  Re-entering the lock
already on top of the current thread's stack (same domain) is allowed and
ref-counted, matching ``workspace_lock``'s per-thread re-entrancy.

Out-of-scope locks: the 22 ``workspace_lock`` acquisition sites in 12 files
listed in spec §3.2 (``relay/duty.py``, ``federation/store.py``,
``federation/engine.py``, ``approvals.py``, ``client_route_calibration.py``,
``cockpit_server.py``, ``join_reconcile_scan.py``, ``join_reconciler.py``,
``session_registry.py``, ``wake_event_fence.py``, ``session_lease.py``,
``unattended_queue.py``) are independent leaf locks.  They do not pass through
this module, so the thread-local assertion cannot observe them; the rule that
they must never be co-held with L0–L3 is a documentation-level rule.

Known assertion blind spot (documented, not yet closed): the existing direct
``workspace_lock`` callers that predate this module (``evolution_loop.py:693``,
``liveness_sentinel.py:652,797``, ``claim_conflicts.py:350``) still call
``workspace_lock`` directly rather than ``state_lock``, so a lock they hold is
invisible to the thread-local stack.  Until those call sites are migrated to
``state_lock`` (caller-migration commit of TASK-001A / TASK-005), an L3
acquisition made from inside such a direct caller would not be flagged as
``L2→L3`` / ``L0→L3``.  No such call exists today (the module has no callers
yet).

Execution fence (advisory pre-check only)
-----------------------------------------

:class:`ExecutionFenceContext` is checked against the read-only ledger API
(:meth:`runtime.ledger.Ledger.snapshot`, one snapshot per check, reused).
The ledger write path (``_ensure_not_fenced`` in ``runtime/ledger.py``) remains
the **authoritative** fencing check; this module only refuses writes early so
stale executors do not even touch coordination state.  The fence check and the
state write run inside the same L3 domain lock (no TOCTOU between check and
write *within* coordination), but the residual window stays: the ledger attempt
can advance immediately after the pre-check snapshot was taken.  Coordination
does not re-validate after the write; the ledger's own write-time check is the
final arbiter.

``coord_root → ledger root`` resolution
---------------------------------------

``runtime.ledger.Ledger(workspace)`` stores ``events.jsonl`` at
``<workspace>/runtime/``.  :func:`resolve_ledger_root` resolves that runtime
directory as follows:

1. explicit ``ledger_root`` (either the runtime directory itself or a workspace
   root whose ``runtime/events.jsonl`` exists);
2. for ``coord_root`` named ``coordination``: ``<coord_root.parent>/runtime``
   (the CLI default ``<workspace>/coordination``);
3. otherwise ``<coord_root>/runtime`` first (a coordination root that doubles
   as the workspace root), then ``<coord_root.parent>/runtime`` (a custom
   coordination directory under the workspace).

A candidate counts only when ``events.jsonl`` exists.  If nothing matches (or
the snapshot cannot be read), the fence is **unverifiable**:
``FenceUnverifiable`` (``FENCE_UNVERIFIABLE``) is raised in ``enforced`` mode;
in ``compat`` mode the write is allowed with ``audit_tag="legacy_unfenced"``
per spec §3.3 (the audit record's ``detail`` carries ``FENCE_UNVERIFIABLE``
so the cause stays distinguishable from a plain missing-token legacy write).

Spec-vs-code note: ``Ledger.snapshot()`` returns ``Projection.as_dict()``,
which does **not** expose ``task_max_token`` even though the ``Projection``
dataclass carries it (``runtime/ledger.py``).  This module prefers an explicit
``task_max_token`` mapping when a snapshot provides one and otherwise derives
the task's current max token from the ``attempts`` projection (the reducer only
stores attempts whose token exceeded the running max, so the max over a task's
attempts equals ``task_max_token``).  If neither source is usable the check
fails closed as ``FENCE_UNVERIFIABLE``.

Fence outcomes
--------------

* ``fence is None`` + ``compat`` → write allowed, ``audit_tag="legacy_unfenced"``.
* ``fence is None`` + ``enforced`` → ``StaleExecutionFence``
  (``STALE_EXECUTION_FENCE``); legacy unfenced write paths are rejected.
* ``fence`` provided and valid → write allowed, ``audit_tag="fence_verified"``.
* attempt missing / ended / belongs to another task / ``run_id`` differs from a
  recorded ``session_id`` → ``StaleExecutionFence`` in **both** modes.
* attempt fenced, token mismatch, or token != current task max token →
  ``StaleFencingToken`` (``STALE_FENCING_TOKEN``) in **both** modes.
* ledger missing/unresolvable/unreadable or snapshot unusable →
  ``FenceUnverifiable`` in ``enforced``; allowed with
  ``audit_tag="legacy_unfenced"`` in ``compat`` (spec §3.3).

Writes retry transient Windows sharing/access errors (WinError 5/32/33 or
``PermissionError``) with bounded exponential backoff; exhaustion raises
:class:`RetryExhausted` (a :class:`StorageError`) explicitly.  Importing this
module has no side effects.
"""

from __future__ import annotations

from contextlib import contextmanager
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

from ..federation.locking import LockTimeout, workspace_lock
from .foundation.errors import AEPError, StorageError
from .foundation.io import read_json as _foundation_read_json
from .foundation.io import write_json_atomic, write_text_atomic

__all__ = [
    "AUDIT_FENCE_UNVERIFIABLE",
    "AUDIT_FENCE_VERIFIED",
    "AUDIT_LEGACY_UNFENCED",
    "DEFAULT_LOCK_TIMEOUT",
    "ExecutionFenceContext",
    "ExecutionFenceError",
    "FenceUnverifiable",
    "LOCK_REGISTRY",
    "LockOrderViolation",
    "LockTimeout",
    "RetryExhausted",
    "StaleExecutionFence",
    "StaleFencingToken",
    "StateStoreError",
    "WriteResult",
    "current_levels",
    "evaluate_fence",
    "held_domains",
    "lock_path_for",
    "read_json",
    "reset_lock_stack",
    "resolve_ledger_root",
    "state_lock",
    "task_state_path",
    "update_json",
    "update_task_state",
    "write_json_state",
    "write_text_state",
]


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class StateStoreError(AEPError):
    """Base error for shared-state coordination writes."""


class LockOrderViolation(StateStoreError):
    """A lock was acquired in a nesting order forbidden by the registry."""


class RetryExhausted(StorageError):
    """A transient Windows sharing/access error survived every bounded retry."""

    def __init__(self, message: str, *, attempts: int = 0,
                 last_error: BaseException | None = None):
        super().__init__(message)
        self.attempts = attempts
        self.last_error = last_error


class ExecutionFenceError(AEPError):
    """Base error for advisory execution-fence refusals."""

    code = "EXECUTION_FENCE_ERROR"

    def __init__(self, message: str = "", *, detail: dict | None = None):
        text = f"{self.code}: {message}" if message else self.code
        super().__init__(text)
        self.detail = dict(detail or {})


class StaleFencingToken(ExecutionFenceError):
    """The fence's token is not the current token of its attempt/task."""

    code = "STALE_FENCING_TOKEN"


class StaleExecutionFence(ExecutionFenceError):
    """The fence does not name a live attempt bound to the task, or is absent."""

    code = "STALE_EXECUTION_FENCE"


class FenceUnverifiable(ExecutionFenceError):
    """The ledger store could not be located or its snapshot cannot answer."""

    code = "FENCE_UNVERIFIABLE"


# --------------------------------------------------------------------------- #
# Lock registry and thread-local hierarchy assertion
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class LockSpec:
    domain: str
    level: int
    relative_path: tuple[str, ...]
    role: str


LOCK_REGISTRY: dict[str, LockSpec] = {
    "claims": LockSpec("claims", 0, ("claims", ".lock"), "claim gate leaf"),
    "evolution": LockSpec("evolution", 1, ("evolution", ".lock"),
                          "evolution transaction lock"),
    "liveness": LockSpec("liveness", 2, ("liveness", ".lock"),
                         "liveness sentinel lock"),
    "state": LockSpec("state", 3, ("state", ".lock"),
                      "shared state lock (task_states/wake/supervisor/journal index)"),
}

DEFAULT_LOCK_TIMEOUT = 30.0

_HELD = threading.local()


def _stack() -> list[list[Any]]:
    """Current thread's held-lock stack: entries are ``[level, domain, depth]``."""
    stack = getattr(_HELD, "stack", None)
    if stack is None:
        stack = []
        _HELD.stack = stack
    return stack


def current_levels() -> tuple[int, ...]:
    """Return the hierarchy levels currently held by this thread, outermost first."""
    return tuple(int(entry[0]) for entry in _stack())


def held_domains() -> tuple[str, ...]:
    """Return the domains currently held by this thread, outermost first."""
    return tuple(str(entry[1]) for entry in _stack())


def reset_lock_stack() -> None:
    """Test helper: forget the current thread's held-lock stack."""
    _stack().clear()


def _spec(domain: str) -> LockSpec:
    spec = LOCK_REGISTRY.get(domain)
    if spec is None:
        known = ", ".join(sorted(LOCK_REGISTRY))
        raise ValueError(f"unknown lock domain {domain!r}; known: {known}")
    return spec


def lock_path_for(root: str | os.PathLike, domain: str = "state") -> Path:
    """Return the lock file path for *domain* under coordination root *root*."""
    spec = _spec(domain)
    return Path(root).joinpath(*spec.relative_path)


def _check_order(spec: LockSpec, stack: list[list[Any]]) -> None:
    """Raise :class:`LockOrderViolation` unless *spec* may nest on *stack*."""
    if not stack:
        return
    if stack[-1][1] == spec.domain:
        return  # re-entrant acquisition of the same lock by the owning thread
    effective = [(entry[0], entry[1]) for entry in stack]
    level = spec.level
    if level == 2:
        allowed = effective == [(1, "evolution")]
    elif level == 3:
        allowed = effective in (
            [(1, "evolution")],
            [(1, "evolution"), (2, "liveness")],
        )
    else:
        # L0 is top-level only; L1 is top-level only.
        allowed = False
    if not allowed:
        held = "->".join(f"L{entry[0]}({entry[1]})" for entry in stack)
        raise LockOrderViolation(
            f"forbidden lock order: cannot acquire L{level}({spec.domain}) "
            f"while holding {held}"
        )


@contextmanager
def state_lock(root: str | os.PathLike, domain: str = "state", *,
               timeout: float | None = None):
    """Acquire the registered domain lock under *root* with order assertion.

    Reuses :class:`federation.locking.workspace_lock`; pushes/pops the
    thread-local hierarchy stack around the critical section.  Yields the lock
    file path.  Raises :class:`LockOrderViolation` on a forbidden nesting and
    :class:`federation.locking.LockTimeout` when the lock is busy past
    *timeout* (default :data:`DEFAULT_LOCK_TIMEOUT` seconds).
    """
    spec = _spec(domain)
    _check_order(spec, _stack())
    path = lock_path_for(root, spec.domain)
    wait = DEFAULT_LOCK_TIMEOUT if timeout is None else float(timeout)
    with workspace_lock(path, timeout=wait):
        stack = _stack()
        if stack and stack[-1][1] == spec.domain:
            stack[-1][2] += 1
            pushed = False
        else:
            stack.append([spec.level, spec.domain, 1])
            pushed = True
        try:
            yield path
        finally:
            current = _stack()
            if pushed:
                if current and current[-1][1] == spec.domain:
                    current.pop()
            elif current and current[-1][1] == spec.domain:
                current[-1][2] -= 1


# --------------------------------------------------------------------------- #
# Execution fence context and read-only ledger pre-check
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ExecutionFenceContext:
    """Identity of the executor that claims the right to write shared state.

    Fields are fixed by spec §3.3.  The context is advisory: the ledger's own
    write-time fencing check remains authoritative.
    """

    task_id: str
    attempt_id: str
    fencing_token: int
    run_id: str

    def __post_init__(self) -> None:
        for name in ("task_id", "attempt_id", "run_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if (isinstance(self.fencing_token, bool)
                or not isinstance(self.fencing_token, int)
                or self.fencing_token < 1):
            raise ValueError("fencing_token must be a positive integer")

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "fencing_token": self.fencing_token,
            "run_id": self.run_id,
        }


AUDIT_FENCE_VERIFIED = "fence_verified"
AUDIT_LEGACY_UNFENCED = "legacy_unfenced"
AUDIT_FENCE_UNVERIFIABLE = "legacy_unfenced"  # spec §3.3; cause recorded in audit detail

_MODES = ("compat", "enforced")


def resolve_ledger_root(coord_root: str | os.PathLike, *,
                        ledger_root: str | os.PathLike | None = None) -> Path | None:
    """Resolve the runtime ledger directory (holding ``events.jsonl``).

    See the module docstring for the documented ``coord_root → ledger root``
    rules.  Returns ``None`` when no ledger store can be located, which callers
    must treat as ``FENCE_UNVERIFIABLE``.
    """
    if ledger_root is not None:
        base = Path(ledger_root)
        for candidate in (base, base / "runtime"):
            if (candidate / "events.jsonl").is_file():
                return candidate
        return None
    coord = Path(coord_root)
    if coord.name == "coordination":
        candidates = [coord.parent / "runtime", coord / "runtime"]
    else:
        candidates = [coord / "runtime", coord.parent / "runtime"]
    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.abspath(str(candidate))
        if key in seen:
            continue
        seen.add(key)
        if (candidate / "events.jsonl").is_file():
            return candidate
    return None


def _default_snapshot(ledger_root: Path) -> dict:
    # Imported lazily: keeps module import cheap and avoids any import cycle.
    from ..runtime.ledger import Ledger

    with Ledger(Path(ledger_root).parent) as ledger:
        return ledger.snapshot()


def _task_max_token(snapshot: dict, attempts: dict, task_id: str) -> int | None:
    explicit = snapshot.get("task_max_token")
    if isinstance(explicit, dict) and task_id in explicit:
        value = explicit.get(task_id)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    tokens: list[int] = []
    for item in attempts.values():
        if not isinstance(item, dict) or item.get("task_id") != task_id:
            continue
        token = item.get("fencing_token")
        if isinstance(token, int) and not isinstance(token, bool):
            tokens.append(token)
    if not tokens:
        return 0
    return max(tokens)


def _verify_fence_snapshot(fence: ExecutionFenceContext, snapshot: object) -> None:
    if not isinstance(snapshot, dict):
        raise FenceUnverifiable("ledger snapshot is not a mapping")
    attempts = snapshot.get("attempts")
    if not isinstance(attempts, dict):
        raise FenceUnverifiable("ledger snapshot has no attempts projection")
    attempt = attempts.get(fence.attempt_id)
    if not isinstance(attempt, dict):
        raise StaleExecutionFence(
            f"attempt {fence.attempt_id!r} is not present in the ledger")
    if attempt.get("task_id") != fence.task_id:
        raise StaleExecutionFence(
            f"attempt {fence.attempt_id!r} belongs to task "
            f"{attempt.get('task_id')!r}, not {fence.task_id!r}")
    if attempt.get("outcome") is not None or attempt.get("ended_ts"):
        raise StaleExecutionFence(
            f"attempt {fence.attempt_id!r} has already ended "
            f"(outcome={attempt.get('outcome')!r})")
    session_id = attempt.get("session_id")
    if session_id is not None and session_id != fence.run_id:
        raise StaleExecutionFence(
            f"fence run_id {fence.run_id!r} does not match attempt "
            f"{fence.attempt_id!r} session {session_id!r}")
    if attempt.get("fenced"):
        raise StaleFencingToken(
            f"attempt {fence.attempt_id!r} is fenced by a newer fencing token")
    attempt_token = attempt.get("fencing_token")
    if not isinstance(attempt_token, int) or isinstance(attempt_token, bool):
        raise FenceUnverifiable(
            f"attempt {fence.attempt_id!r} has no usable fencing_token")
    if attempt_token != fence.fencing_token:
        raise StaleFencingToken(
            f"fence token {fence.fencing_token} != attempt "
            f"{fence.attempt_id!r} token {attempt_token}")
    current_max = _task_max_token(snapshot, attempts, fence.task_id)
    if current_max is None:
        raise FenceUnverifiable(
            f"ledger snapshot cannot determine max fencing token for task "
            f"{fence.task_id!r}")
    if fence.fencing_token != current_max:
        raise StaleFencingToken(
            f"fence token {fence.fencing_token} != current max token "
            f"{current_max} for task {fence.task_id!r}")


def _audit_record(*, tag: str, mode: str, domain: str, path: Path | None,
                  fence: ExecutionFenceContext | None, written: bool,
                  detail: str | None = None) -> dict:
    record: dict[str, Any] = {
        "at": datetime.now(timezone.utc).isoformat(),
        "event": "state_write",
        "audit_tag": tag,
        "written": bool(written),
        "mode": mode,
        "domain": domain,
        "path": str(path) if path is not None else None,
        "fence": fence.as_dict() if fence is not None else None,
    }
    if detail:
        record["detail"] = detail
    return record


def _emit_audit(sink: Callable[[dict], Any] | None, record: dict) -> None:
    if sink is None:
        return
    try:
        sink(record)
    except Exception:  # noqa: BLE001 - audit failures never mask state outcomes
        pass


def evaluate_fence(fence: ExecutionFenceContext | None, *,
                   root: str | os.PathLike, mode: str = "compat",
                   ledger_root: str | os.PathLike | None = None,
                   snapshot_provider: Callable[[Path], object] | None = None,
                   audit_sink: Callable[[dict], Any] | None = None,
                   domain: str = "state",
                   path: str | os.PathLike | None = None) -> tuple[str, bool]:
    """Run the advisory fence pre-check and return ``(audit_tag, verified)``.

    *verified* is True only when a real fence was checked against a ledger
    snapshot.  Raises :class:`StaleFencingToken`, :class:`StaleExecutionFence`
    or :class:`FenceUnverifiable` according to the module docstring; compat
    mode allows an unverifiable ledger and returns
    ``("legacy_unfenced", False)``.  A *snapshot_provider* callable (taking
    the coordination root) can be injected in tests; the default provider uses
    the real read-only ``Ledger.snapshot()`` API.  Exactly one snapshot is
    taken per call.
    """
    if mode not in _MODES:
        raise ValueError(f"mode must be one of {_MODES}, got {mode!r}")
    target = Path(path) if path is not None else None
    if fence is None:
        if mode == "compat":
            return AUDIT_LEGACY_UNFENCED, False
        error = StaleExecutionFence(
            "an ExecutionFenceContext is required for writes in enforced mode")
        _emit_audit(audit_sink, _audit_record(
            tag=error.code.lower(), mode=mode, domain=domain, path=target,
            fence=None, written=False, detail=str(error)))
        raise error

    try:
        if snapshot_provider is not None:
            snapshot = snapshot_provider(Path(root))
        else:
            resolved = resolve_ledger_root(root, ledger_root=ledger_root)
            if resolved is None:
                raise FenceUnverifiable(
                    "ledger store could not be located from the coordination root")
            snapshot = _default_snapshot(resolved)
        _verify_fence_snapshot(fence, snapshot)
    except FenceUnverifiable as exc:
        if mode == "compat":
            return AUDIT_FENCE_UNVERIFIABLE, False
        _emit_audit(audit_sink, _audit_record(
            tag=exc.code.lower(), mode=mode, domain=domain, path=target,
            fence=fence, written=False, detail=str(exc)))
        raise
    except ExecutionFenceError as exc:
        _emit_audit(audit_sink, _audit_record(
            tag=exc.code.lower(), mode=mode, domain=domain, path=target,
            fence=fence, written=False, detail=str(exc)))
        raise
    except Exception as exc:  # noqa: BLE001 - ledger read failures are UNKNOWN
        error = FenceUnverifiable(f"ledger snapshot unavailable: {exc}")
        if mode == "compat":
            return AUDIT_FENCE_UNVERIFIABLE, False
        _emit_audit(audit_sink, _audit_record(
            tag=error.code.lower(), mode=mode, domain=domain, path=target,
            fence=fence, written=False, detail=str(error)))
        raise error from exc
    return AUDIT_FENCE_VERIFIED, True


# --------------------------------------------------------------------------- #
# Bounded retry for transient Windows sharing/access errors
# --------------------------------------------------------------------------- #
WRITE_ATTEMPTS = 4
WRITE_BACKOFF_SECONDS = 0.05
TRANSIENT_WINERRORS = frozenset({5, 32, 33})


def _is_transient(exc: BaseException) -> bool:
    """True when *exc* or its cause chain is a transient Windows lock error."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, PermissionError):
            return True
        winerror = getattr(current, "winerror", None)
        if isinstance(winerror, int) and winerror in TRANSIENT_WINERRORS:
            return True
        current = current.__cause__ or current.__context__
    return False


def _sleep_backoff(backoff: float, attempt_index: int) -> None:
    if backoff > 0:
        time.sleep(backoff * (2 ** (attempt_index - 1)))


def _resolve_attempts(attempts: int | None) -> int:
    value = WRITE_ATTEMPTS if attempts is None else int(attempts)
    if value < 1:
        raise ValueError("attempts must be at least 1")
    return value


def _resolve_backoff(backoff: float | None) -> float:
    value = WRITE_BACKOFF_SECONDS if backoff is None else float(backoff)
    if value < 0:
        raise ValueError("backoff must not be negative")
    return value


def _read_state_file(path: Path, default: Any) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return copy.deepcopy(default)
    except UnicodeDecodeError as exc:
        raise StorageError(f"cannot decode {path}: {exc}") from exc
    except OSError as exc:
        raise StorageError(f"cannot read {path}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise StorageError(f"corrupt JSON in {path}: {exc}") from exc


def _write_with_retry(path: Path, writer: Callable[[], Any],
                      attempts: int, backoff: float) -> int:
    for index in range(1, attempts + 1):
        try:
            writer()
        except (StorageError, OSError) as exc:
            if not _is_transient(exc):
                if isinstance(exc, StorageError):
                    raise
                raise StorageError(f"failed to write {path}: {exc}") from exc
            if index >= attempts:
                raise RetryExhausted(
                    f"failed to write {path} after {attempts} attempts: {exc}",
                    attempts=attempts, last_error=exc) from exc
            _sleep_backoff(backoff, index)
        else:
            return index
    raise AssertionError("unreachable")  # pragma: no cover


# --------------------------------------------------------------------------- #
# Public read / write API
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class WriteResult:
    """Outcome of a shared-state write through this module."""

    written: bool
    audit_tag: str
    path: Path
    attempts: int = 1
    fence_checked: bool = False


def read_json(path: str | os.PathLike, *, default: Any = None) -> Any:
    """Read JSON from *path*, returning *default* on missing/corrupt input.

    Thin re-export of :func:`coordination.foundation.io.read_json` so callers
    have one state-store import surface.
    """
    return _foundation_read_json(path, default=default)


def update_json(path: str | os.PathLike, mutator: Callable[[Any], Any], *,
                root: str | os.PathLike, domain: str = "state",
                timeout: float | None = None,
                fence: ExecutionFenceContext | None = None,
                mode: str = "compat",
                audit_sink: Callable[[dict], Any] | None = None,
                ledger_root: str | os.PathLike | None = None,
                snapshot_provider: Callable[[Path], object] | None = None,
                attempts: int | None = None,
                backoff: float | None = None) -> WriteResult:
    """Read-modify-write JSON under the domain lock.

    Acquires the domain lock, runs the advisory fence pre-check, reads the
    current JSON (missing file → ``{}``), calls ``mutator(data)``, writes the
    returned value via ``write_json_atomic``, and releases the lock.  A
    transient write failure retries by re-reading the file and re-running the
    mutator inside the same lock, so the mutator must tolerate being called
    more than once.  If the mutator raises, nothing is written.
    """
    target = Path(path)
    max_attempts = _resolve_attempts(attempts)
    base_backoff = _resolve_backoff(backoff)
    with state_lock(root, domain, timeout=timeout):
        audit_tag, fence_checked = evaluate_fence(
            fence, root=root, mode=mode, ledger_root=ledger_root,
            snapshot_provider=snapshot_provider, audit_sink=audit_sink,
            domain=domain, path=target)
        for index in range(1, max_attempts + 1):
            try:
                data = _read_state_file(target, {})
            except StorageError as exc:
                if _is_transient(exc):
                    if index >= max_attempts:
                        raise RetryExhausted(
                            f"failed to read {target} after {max_attempts} "
                            f"attempts: {exc}",
                            attempts=max_attempts, last_error=exc) from exc
                    _sleep_backoff(base_backoff, index)
                    continue
                raise
            updated = mutator(data)
            try:
                write_json_atomic(target, updated)
            except (StorageError, OSError) as exc:
                if not _is_transient(exc):
                    if isinstance(exc, StorageError):
                        raise
                    raise StorageError(f"failed to write {target}: {exc}") from exc
                if index >= max_attempts:
                    raise RetryExhausted(
                        f"failed to write {target} after {max_attempts} "
                        f"attempts: {exc}",
                        attempts=max_attempts, last_error=exc) from exc
                _sleep_backoff(base_backoff, index)
                continue
            _emit_audit(audit_sink, _audit_record(
                tag=audit_tag, mode=mode, domain=domain, path=target,
                fence=fence, written=True))
            return WriteResult(True, audit_tag, target, attempts=index,
                               fence_checked=fence_checked)
    raise AssertionError("unreachable")  # pragma: no cover


def write_json_state(path: str | os.PathLike, data: Any, *,
                     root: str | os.PathLike, domain: str = "state",
                     timeout: float | None = None,
                     fence: ExecutionFenceContext | None = None,
                     mode: str = "compat",
                     audit_sink: Callable[[dict], Any] | None = None,
                     ledger_root: str | os.PathLike | None = None,
                     snapshot_provider: Callable[[Path], object] | None = None,
                     attempts: int | None = None,
                     backoff: float | None = None) -> WriteResult:
    """Write JSON state under the domain lock with fence pre-check and retry."""
    target = Path(path)
    max_attempts = _resolve_attempts(attempts)
    base_backoff = _resolve_backoff(backoff)
    with state_lock(root, domain, timeout=timeout):
        audit_tag, fence_checked = evaluate_fence(
            fence, root=root, mode=mode, ledger_root=ledger_root,
            snapshot_provider=snapshot_provider, audit_sink=audit_sink,
            domain=domain, path=target)
        used = _write_with_retry(
            target, lambda: write_json_atomic(target, data),
            max_attempts, base_backoff)
        _emit_audit(audit_sink, _audit_record(
            tag=audit_tag, mode=mode, domain=domain, path=target,
            fence=fence, written=True))
        return WriteResult(True, audit_tag, target, attempts=used,
                           fence_checked=fence_checked)


def write_text_state(path: str | os.PathLike, text: str, *,
                     root: str | os.PathLike, domain: str = "state",
                     timeout: float | None = None,
                     fence: ExecutionFenceContext | None = None,
                     mode: str = "compat",
                     audit_sink: Callable[[dict], Any] | None = None,
                     ledger_root: str | os.PathLike | None = None,
                     snapshot_provider: Callable[[Path], object] | None = None,
                     attempts: int | None = None,
                     backoff: float | None = None) -> WriteResult:
    """Write UTF-8 text state atomically under the domain lock."""
    target = Path(path)
    max_attempts = _resolve_attempts(attempts)
    base_backoff = _resolve_backoff(backoff)
    with state_lock(root, domain, timeout=timeout):
        audit_tag, fence_checked = evaluate_fence(
            fence, root=root, mode=mode, ledger_root=ledger_root,
            snapshot_provider=snapshot_provider, audit_sink=audit_sink,
            domain=domain, path=target)
        used = _write_with_retry(
            target, lambda: write_text_atomic(target, text),
            max_attempts, base_backoff)
        _emit_audit(audit_sink, _audit_record(
            tag=audit_tag, mode=mode, domain=domain, path=target,
            fence=fence, written=True))
        return WriteResult(True, audit_tag, target, attempts=used,
                           fence_checked=fence_checked)


# --------------------------------------------------------------------------- #
# TASK-005: unified coordination task-state RMW entry point
# --------------------------------------------------------------------------- #
_TASK_NAME = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,63}$")
_RESERVED_TASK_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL",
     *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))})


def task_state_path(root: str | os.PathLike, task: object) -> Path:
    """Return ``root/task_states/<TASK>.json`` for a validated task ID."""
    name = str(task or "").strip().upper()
    if not _TASK_NAME.fullmatch(name) or name in _RESERVED_TASK_NAMES:
        raise ValueError(f"invalid task id: {task!r}")
    return Path(root) / "task_states" / f"{name}.json"


def update_task_state(root: str | os.PathLike, task: object,
                      mutator: Callable[[Any], Any], *,
                      domain: str = "state",
                      timeout: float | None = None,
                      fence: ExecutionFenceContext | None = None,
                      mode: str = "compat",
                      audit_sink: Callable[[dict], Any] | None = None,
                      ledger_root: str | os.PathLike | None = None,
                      snapshot_provider: Callable[[Path], object] | None = None,
                      attempts: int | None = None,
                      backoff: float | None = None) -> WriteResult:
    """Atomically read-modify-write ``task_states/<TASK>.json`` under the L3 lock.

    Single authoritative entry point for coordination task-state writes:
    acquires the registered L3 ``state`` lock (order-asserted), evaluates the
    optional execution fence, reads the current JSON under the lock, runs
    ``mutator(data)``, and commits via ``write_json_atomic`` (unique temp file)
    with bounded Windows lock-jitter retry.  A mutator that raises leaves the
    file unchanged.  Callers that hold an ``ExecutionFenceContext`` should pass
    ``mode="enforced"`` so stale writes are rejected before any state changes.
    """
    return update_json(
        task_state_path(root, task), mutator, root=root, domain=domain,
        timeout=timeout, fence=fence, mode=mode, audit_sink=audit_sink,
        ledger_root=ledger_root, snapshot_provider=snapshot_provider,
        attempts=attempts, backoff=backoff)
