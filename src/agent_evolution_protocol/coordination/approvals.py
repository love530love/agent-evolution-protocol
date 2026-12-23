"""Approval consumption and resumption for suspended desktop steps.

``policy_executor`` (``managed=True``) stops a run at a safety-gate
``NEEDS_CONFIRMATION`` step, writes ``approvals/<id>.json`` and marks the task
``blocked``.  That is only half a loop: without an audited way for a human or
commander to approve or reject the request, the task stays blocked forever.

This module completes the loop with three invariants:

* **The request record is immutable.**  ``approvals/<id>.json`` is never
  rewritten.  A decision lives in ``approvals/decided/<id>.json`` and a token
  use lives in ``approvals/consumed/<id>.json``; both are created with
  ``open("x")`` so a second decision or a second consumption raises instead of
  overwriting history.
* **Every state change is hash-chained.**  ``approvals/audit.jsonl`` is
  append-only; each line carries ``prev_sha256`` and ``event_sha256`` so a
  rewritten line is detectable.
* **Approval is a one-time token, not a permanent rule waiver.**  Approving a
  step unblocks the task and announces it on the shared feed, but execution
  still has to present the ``approval_id`` and consume it for the same task,
  step, operation and rule.  A replay is refused.

All writes happen under ``approvals/.lock`` (cross-process, cross-thread).
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any
from uuid import uuid4

from ..federation.locking import workspace_lock
from . import conversation_journal, shared_feed

SCHEMA = "aep-approvals-v1"
REQUEST_SCHEMA = "aep-approval-request-v1"
DECISION_SCHEMA = "aep-approval-decision-v1"
AUDIT_SCHEMA = "aep-approval-audit-v1"
CONSUMPTION_SCHEMA = "aep-approval-consumption-v1"

APPROVAL_DIR = "approvals"
DECIDED_DIR = "decided"
CONSUMED_DIR = "consumed"
AUDIT_NAME = "audit.jsonl"
LOCK_NAME = ".lock"

AWAITING = "AWAITING_HUMAN"
APPROVED = "APPROVED"
REJECTED = "REJECTED"
CONSUMED = "CONSUMED"
STATUSES = (AWAITING, APPROVED, REJECTED, CONSUMED)

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{3,127}$")
_TASK = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,63}$")
#: An actor is a person or an agent label: no path separators or control marks.
_ACTOR = re.compile(r"^[^\s/\\:*?\"<>|\x00-\x1f]{1,64}$")


class ApprovalError(ValueError):
    """A refused approval transition; the message names the reason code."""


def _now_iso(now: object = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.isoformat()
    return str(now)


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _write_once(path: Path, payload: dict) -> None:
    """Create a file exactly once; an existing file is never overwritten."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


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


def _root(root: str | os.PathLike) -> Path:
    return Path(root)


def _approval_id(value: object) -> str:
    text = str(value or "").strip()
    if not _ID.fullmatch(text):
        raise ApprovalError(f"INVALID_APPROVAL_ID:{value!r}")
    return text


def _actor(value: object) -> str:
    text = str(value or "").strip()
    if not _ACTOR.fullmatch(text):
        raise ApprovalError("INVALID_ACTOR")
    return text


def _task_name(value: object) -> str:
    from . import state_store

    text = str(value or "").strip().upper()
    if not _TASK.fullmatch(text) or text in state_store._RESERVED_TASK_NAMES:
        return ""
    return text


def _approval_path(root: Path, approval_id: str) -> Path:
    return root / APPROVAL_DIR / f"{approval_id}.json"


def _decision_path(root: Path, approval_id: str) -> Path:
    return root / APPROVAL_DIR / DECIDED_DIR / f"{approval_id}.json"


def _consumed_path(root: Path, approval_id: str) -> Path:
    return root / APPROVAL_DIR / CONSUMED_DIR / f"{approval_id}.json"


def _audit_path(root: Path) -> Path:
    return root / APPROVAL_DIR / AUDIT_NAME


def _lock_path(root: Path) -> Path:
    return root / APPROVAL_DIR / LOCK_NAME


def _load_request(root: Path, approval_id: str) -> dict:
    data = _read_json(_approval_path(root, approval_id))
    if not isinstance(data, dict):
        raise ApprovalError(f"APPROVAL_NOT_FOUND:{approval_id}")
    return data


def _load_decision(root: Path, approval_id: str) -> dict | None:
    data = _read_json(_decision_path(root, approval_id))
    return data if isinstance(data, dict) else None


def _load_consumption(root: Path, approval_id: str) -> dict | None:
    data = _read_json(_consumed_path(root, approval_id))
    return data if isinstance(data, dict) else None


def _status(root: Path, approval_id: str, request: dict | None = None) -> tuple[str, dict | None, dict | None]:
    decision = _load_decision(root, approval_id)
    consumed = _load_consumption(root, approval_id)
    if consumed is not None:
        return CONSUMED, decision, consumed
    if decision is not None:
        return str(decision.get("decision") or AWAITING), decision, None
    if request is not None:
        return str(request.get("status") or AWAITING), None, None
    return AWAITING, None, None


def _last_audit_hash(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return "UNREADABLE"
        if isinstance(row, dict) and isinstance(row.get("event_sha256"), str):
            return row["event_sha256"]
        return "UNREADABLE"
    return ""


def _append_audit(root: Path, event: dict) -> dict:
    """Append one tamper-evident audit event; existing lines are never rewritten."""
    path = _audit_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = _last_audit_hash(path)
    record = {**event, "prev_sha256": previous}
    digest_source = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    record["event_sha256"] = hashlib.sha256(digest_source.encode("utf-8")).hexdigest()
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return record


def read_audit(root: str | os.PathLike, *, limit: int = 100) -> list[dict]:
    path = _audit_path(_root(root))
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in lines[-max(1, int(limit)):]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _row(root: Path, approval_id: str, request: dict) -> dict:
    status, decision, consumed = _status(root, approval_id, request)
    task = str(request.get("task") or "")
    row = {
        "id": approval_id,
        "approval_id": approval_id,
        "task_id": task,
        "task": task,
        "step_index": request.get("step_index"),
        "operation": str(request.get("operation") or ""),
        "rule": str(request.get("rule") or ""),
        "reason": str(request.get("reason") or ""),
        "floor": bool(request.get("floor")),
        "question": str(request.get("question") or ""),
        "allow_label": str(request.get("allow_label") or ""),
        "created_at": str(request.get("created_at") or ""),
        "status": status,
        "decided_at": str((decision or {}).get("at") or ""),
        "decided_by": str((decision or {}).get("actor") or ""),
        "decision_note": str((decision or {}).get("note") or ""),
        "consumed_at": str((consumed or {}).get("at") or ""),
    }
    return row


def list_approvals(root: str | os.PathLike, *, include_decided: bool = False) -> dict:
    """Read-only list of approval requests (pending only by default)."""
    base = _root(root)
    folder = base / APPROVAL_DIR
    rows: list[dict] = []
    if folder.is_dir():
        for path in sorted(folder.glob("*.json")):
            request = _read_json(path)
            if not isinstance(request, dict):
                continue
            approval_id = str(request.get("approval_id") or path.stem)
            if not _ID.fullmatch(approval_id):
                continue
            row = _row(base, approval_id, request)
            if not include_decided and row["status"] != AWAITING:
                continue
            rows.append(row)
    rows.sort(key=lambda item: (item["created_at"], item["id"]))
    return {
        "schema": SCHEMA,
        "coord_root": str(base),
        "count": len(rows),
        "approvals": rows,
        "pending": [item["id"] for item in rows if item["status"] == AWAITING],
    }


def _claim_owner(root: Path, task: str) -> str:
    claim = _read_json(root / "claims" / task / "owner.json")
    if isinstance(claim, dict):
        return str(claim.get("agent") or "").strip().lower()
    return ""


def _update_task_state(root: Path, request: dict, *, decision: str, actor: str,
                       moment: str, note: str = "") -> tuple[bool, str, str]:
    """Unblock (approved) or keep blocked (rejected) the request's task state."""
    task = _task_name(request.get("task"))
    if not task:
        return False, "", ""
    from . import state_store

    path = state_store.task_state_path(root, task)
    if not isinstance(_read_json(path), dict):
        return False, task, ""
    owner = ""
    updated_holder: dict = {}

    class _TaskStateVanished(Exception):
        pass

    def _mutate(existing: object) -> object:
        nonlocal owner
        # Existence is re-checked under the L3 lock: update_json supplies {}
        # for a missing file, so a vanished task state must not be fabricated
        # nor written back as an empty object.  Raising aborts the write.
        if not isinstance(existing, dict) or not path.is_file():
            raise _TaskStateVanished()
        owner = str(existing.get("owner") or "") or _claim_owner(root, task)
        if decision == APPROVED:
            phase = "in_progress" if owner else "ready"
            updated = {
                **existing,
                "task": task,
                "owner": owner,
                "phase": phase,
                "at": moment,
                "goal": str(existing.get("goal") or task),
                "evidence": list(existing.get("evidence") or []),
                "human_required": False,
                "approval_id": str(request.get("approval_id") or ""),
                "approval_status": APPROVED,
                "approved_at": moment,
                "approved_by": actor,
                "wake_phrase": str(existing.get("wake_phrase") or (f"@wake {owner}" if owner else "")),
                "stale_after_hours": existing.get("stale_after_hours", 12),
            }
            updated.pop("blocked_reason", None)
            if not str(updated.get("next_action") or "").strip():
                updated["next_action"] = "resume the approved step"
        else:
            updated = {
                **existing,
                "task": task,
                "owner": owner,
                "phase": "blocked",
                "at": moment,
                "goal": str(existing.get("goal") or task),
                "evidence": list(existing.get("evidence") or []),
                "human_required": False,
                "approval_id": str(request.get("approval_id") or ""),
                "approval_status": REJECTED,
                "rejected_at": moment,
                "rejected_by": actor,
                "blocked_reason": "APPROVAL_REJECTED" + (f":{note}" if note else ""),
                "next_action": "human rejected the step; do not retry it without a new instruction",
                "wake_phrase": str(existing.get("wake_phrase") or (f"@wake {owner}" if owner else "")),
                "stale_after_hours": existing.get("stale_after_hours", 12),
            }
        updated_holder["updated"] = True
        return updated

    try:
        state_store.update_task_state(root, task, _mutate)
    except _TaskStateVanished:
        return False, task, ""
    if not updated_holder:
        return False, task, ""
    return True, task, owner


def decide(root: str | os.PathLike, approval_id: str, *, decision: str,
           actor: str, note: str = "", now: object = None) -> dict:
    """Approve or reject one pending request exactly once.

    The request record is left untouched; the decision is a write-once file and
    an append-only audit line.  Approval unblocks the task state and announces
    it on the shared feed (``coord-watch`` sees it as an unread announcement);
    rejection keeps the task blocked with ``APPROVAL_REJECTED``.
    """
    base = _root(root)
    ident = _approval_id(approval_id)
    verdict = str(decision or "").strip().upper()
    if verdict not in (APPROVED, REJECTED):
        raise ApprovalError(f"INVALID_DECISION:{decision!r}")
    who = _actor(actor)
    note_text = str(note or "").strip()
    moment = _now_iso(now)

    with workspace_lock(_lock_path(base), timeout=30.0):
        request = _load_request(base, ident)
        existing = _load_decision(base, ident)
        if existing is not None or _load_consumption(base, ident) is not None:
            raise ApprovalError(f"ALREADY_DECIDED:{ident}")
        record = {
            "schema": DECISION_SCHEMA,
            "approval_id": ident,
            "decision": verdict,
            "actor": who,
            "note": note_text,
            "at": moment,
            "task": str(request.get("task") or ""),
            "step_index": request.get("step_index"),
            "operation": str(request.get("operation") or ""),
            "rule": str(request.get("rule") or ""),
            "reason": str(request.get("reason") or ""),
        }
        try:
            _write_once(_decision_path(base, ident), record)
        except FileExistsError as exc:
            raise ApprovalError(f"ALREADY_DECIDED:{ident}") from exc

        task_updated, task, owner = _update_task_state(
            base, request, decision=verdict, actor=who, moment=moment, note=note_text)

        if verdict == APPROVED:
            text = (
                f"[approvals] 审批通过 {ident}：{request.get('question') or '确认这一步?'} "
                f"(task={task or '-'}, rule={request.get('rule') or '-'}, "
                f"step={request.get('step_index')}, actor={who})。"
                "任务已解除挂起，执行者需携带本次 approval_id 一次性凭证继续，严禁绕过确认。"
            )
        else:
            text = (
                f"[approvals] 审批被拒绝 {ident}：{request.get('question') or '确认这一步?'} "
                f"(task={task or '-'}, rule={request.get('rule') or '-'}, "
                f"step={request.get('step_index')}, actor={who})。"
                "任务保持阻断，严禁继续该动作；如需继续必须重新发起确认。"
            )
        resume_hint = (
            {"approval_id": ident, "task_id": task, "target_agent": owner}
            if verdict == APPROVED else None
        )
        event = conversation_journal.append_event(
            base, room=shared_feed.SHARED_ROOM, actor="system", source="system",
            kind="message", text=text,
            raw_hook={"origin": "approvals", "approval_id": ident, "decision": verdict,
                      "task": task, "owner": owner, "rule": request.get("rule") or "",
                      "step_index": request.get("step_index"),
                      "resume_hint": resume_hint},
        )
        audit = _append_audit(base, {
            "schema": AUDIT_SCHEMA,
            "id": f"{ident}-{verdict}",
            "at": moment,
            "approval_id": ident,
            "decision": verdict,
            "actor": who,
            "note": note_text,
            "task": task,
            "owner": owner,
            "step_index": request.get("step_index"),
            "operation": str(request.get("operation") or ""),
            "rule": str(request.get("rule") or ""),
            "reason": str(request.get("reason") or ""),
            "task_state_updated": task_updated,
        })
    return {
        "schema": SCHEMA,
        "approval_id": ident,
        "status": verdict,
        "decision": verdict,
        "actor": who,
        "note": note_text,
        "at": moment,
        "task": task,
        "owner": owner,
        "task_state_updated": task_updated,
        "task_state_phase": ("in_progress" if owner else "ready") if (verdict == APPROVED and task_updated) else ("blocked" if task_updated else ""),
        "decision_file": str(_decision_path(base, ident)),
        "feed_event_id": event["id"],
        "resume_hint": resume_hint,
        "audit": audit,
    }


def approve(root: str | os.PathLike, approval_id: str, *, actor: str,
            note: str = "", now: object = None) -> dict:
    """Approve one pending request (see :func:`decide`)."""
    return decide(root, approval_id, decision=APPROVED, actor=actor, note=note, now=now)


def reject(root: str | os.PathLike, approval_id: str, *, actor: str,
           note: str = "", now: object = None) -> dict:
    """Reject one pending request; the task stays blocked (see :func:`decide`)."""
    return decide(root, approval_id, decision=REJECTED, actor=actor, note=note, now=now)


def consume_token(root: str | os.PathLike, approval_id: str, *, task: str = "",
                  step_index: int | None = None, operation: str = "", rule: str = "",
                  actor: str = "policy-executor", now: object = None) -> dict:
    """Spend an approved request exactly once for the scope it was granted for.

    Raises :class:`ApprovalError` when the request is unknown, not approved,
    already consumed, or presented for a different task/step/operation/rule.
    The consumption marker is written with ``open("x")`` under the lock, so a
    replay (even a concurrent one) can never pass twice.
    """
    base = _root(root)
    ident = _approval_id(approval_id)
    who = _actor(actor)
    moment = _now_iso(now)
    with workspace_lock(_lock_path(base), timeout=30.0):
        request = _load_request(base, ident)
        decision = _load_decision(base, ident)
        if decision is None:
            raise ApprovalError(f"NOT_APPROVED:{ident}")
        if str(decision.get("decision") or "").upper() != APPROVED:
            raise ApprovalError(f"NOT_APPROVED:{ident}")
        if _load_consumption(base, ident) is not None:
            raise ApprovalError(f"APPROVAL_ALREADY_CONSUMED:{ident}")
        wanted_task = str(task or "").strip().upper()
        recorded_task = str(request.get("task") or "").strip().upper()
        if recorded_task and wanted_task and recorded_task != wanted_task:
            raise ApprovalError(f"APPROVAL_SCOPE_MISMATCH:task:{ident}")
        if recorded_task and not wanted_task:
            raise ApprovalError(f"APPROVAL_SCOPE_MISMATCH:task:{ident}")
        recorded_step = request.get("step_index")
        if recorded_step is not None and step_index is not None and recorded_step != step_index:
            raise ApprovalError(f"APPROVAL_SCOPE_MISMATCH:step:{ident}")
        recorded_operation = str(request.get("operation") or "")
        if recorded_operation and operation and recorded_operation != operation:
            raise ApprovalError(f"APPROVAL_SCOPE_MISMATCH:operation:{ident}")
        recorded_rule = str(request.get("rule") or "")
        if recorded_rule and rule and recorded_rule != rule:
            raise ApprovalError(f"APPROVAL_SCOPE_MISMATCH:rule:{ident}")
        record = {
            "schema": CONSUMPTION_SCHEMA,
            "approval_id": ident,
            "at": moment,
            "actor": who,
            "task": recorded_task,
            "step_index": recorded_step,
            "operation": recorded_operation,
            "rule": recorded_rule,
            "scope": "one_step_one_time",
            "note": "this approval token is spent; it never waives the rule again",
        }
        try:
            _write_once(_consumed_path(base, ident), record)
        except FileExistsError as exc:
            raise ApprovalError(f"APPROVAL_ALREADY_CONSUMED:{ident}") from exc
        _append_audit(base, {
            "schema": AUDIT_SCHEMA,
            "id": f"{ident}-CONSUMED",
            "at": moment,
            "approval_id": ident,
            "decision": CONSUMED,
            "actor": who,
            "task": recorded_task,
            "step_index": recorded_step,
            "operation": recorded_operation,
            "rule": recorded_rule,
        })
    return {
        "schema": CONSUMPTION_SCHEMA,
        "approval_id": ident,
        "status": CONSUMED,
        "consumed_at": moment,
        "task": recorded_task,
        "step_index": recorded_step,
        "operation": recorded_operation,
        "rule": recorded_rule,
        "consumed_file": str(_consumed_path(base, ident)),
    }


def status(root: str | os.PathLike, approval_id: str) -> dict:
    """Read-only status of one approval request."""
    base = _root(root)
    ident = _approval_id(approval_id)
    request = _load_request(base, ident)
    return _row(base, ident, request)


__all__ = [
    "SCHEMA", "REQUEST_SCHEMA", "DECISION_SCHEMA", "AUDIT_SCHEMA",
    "CONSUMPTION_SCHEMA", "APPROVAL_DIR", "AWAITING", "APPROVED", "REJECTED",
    "CONSUMED", "STATUSES", "ApprovalError", "list_approvals", "decide",
    "approve", "reject", "consume_token", "status", "read_audit",
]
