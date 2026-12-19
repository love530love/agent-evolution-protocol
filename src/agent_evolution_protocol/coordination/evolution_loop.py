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

from datetime import datetime, timezone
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
    conversation_journal, legion_ledger, liveness_sentinel, role_contract,
    roles_scaffold, shared_feed,
)

SCHEMA = "aep-evolution-loop-v1"
EVAL_SCHEMA = "aep-evolution-eval-v1"
STATE_SCHEMA = "aep-evolution-state-v1"
ARCHIVE_SCHEMA = "aep-evolution-archive-v1"
DESTRUCTION_SCHEMA = "aep-evolution-destruction-v1"
CHALLENGE_ACTION = "CATFISH_CHALLENGE"
DESTRUCTION_ACTION = "CREATIVE_DESTRUCTION"

DEFAULT_FAILURE_THRESHOLD = 3
EVOLUTION_DIR = "evolution"
STATE_NAME = "state.json"
LOCK_NAME = ".lock"
ARCHIVE_DIR = "archive"
DESTRUCTION_DIR = "destructions"
MAX_PROCESSED = 500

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
# agent result recording (event source)
# --------------------------------------------------------------------------- #
def record_agent_result(root: str | os.PathLike, *, task_id: str, agent: str,
                        verified: bool = True, outcome: str = "",
                        evidence: Iterable[Any] | None = None,
                        summary: str = "", reason: str = "",
                        constraints: Iterable[Any] | None = None,
                        now: object = None) -> dict:
    """Append a structured ``agent_result`` journal event for the loop.

    ``verified=True`` yields a result with verification evidence (which makes
    the loop issue a catfish challenge); ``verified=False`` or
    ``outcome="failed"`` counts as one failure toward creative destruction.
    """
    base = Path(root)
    task = _task(task_id)
    who = _agent(agent)
    verdict = str(outcome or ("verified" if verified else "failed")).strip().lower()
    evidence_list = [str(item) for item in (evidence or []) if str(item).strip()]
    constraints_list = [str(item) for item in (constraints or []) if str(item).strip()]
    hook = {
        "origin": "evolution-loop",
        "kind": "agent_result",
        "task": task,
        "agent": who,
        "verified": bool(verified) and verdict not in _FAILED_OUTCOMES,
        "outcome": verdict,
        "evidence": evidence_list,
        "reason": str(reason or ""),
        "negative_constraints": constraints_list,
        "at": _moment(now),
    }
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
    if hook.get("evidence") or hook.get("verification"):
        return "verified"
    return ""


def _event_verified(event: dict) -> bool:
    if _event_outcome(event) != "verified":
        return False
    hook = _event_hook(event)
    return bool(hook.get("verified") is True or hook.get("evidence") or hook.get("verification"))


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
             executor_pool=None, now: object = None) -> dict:
    """Read-only projection: what the loop *would* challenge or destroy."""
    base = Path(root)
    state = load_state(base)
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
        pending.append({"event_id": event.get("id"), "task": task, "agent": who,
                        "outcome": outcome, "verified": _event_verified(event)})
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
        elif outcome == "verified" and _event_verified(event):
            row["consecutive_failures"] = 0
            target = _pick_catfish(base, exclude=[who] if who else [], override=catfish_pool)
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
    path = root / "task_states" / f"{task}.json"
    existing = _read_task_state(root, task)
    updated = {
        **existing,
        "task": task,
        "phase": "ready",
        "owner": "",
        "at": moment,
        "goal": str(existing.get("goal") or task),
        "evidence": list(existing.get("evidence") or []),
        "blocked_reason": f"CREATIVE_DESTRUCTION:{destruction_id}",
        "negative_constraints": list(constraints),
        "destruction_id": destruction_id,
        "next_action": "new candidate reconstructs from scratch; honor negative_constraints",
        "human_required": False,
        "stale_after_hours": existing.get("stale_after_hours", 12),
    }
    _atomic_write(path, updated)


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


def _issue_challenge(root: Path, task: str, event: dict, *, apply: bool, moment: str,
                     catfish_pool, exclude: Iterable[str] = ()) -> dict:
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
    payload = legion_ledger.challenge(
        root, agent=target,
        reason=f"verified result on {task} needs an independent falsification attempt",
        alternative="an alternative explanation or a cheaper counter-example",
        predicted_signature=f"task={task} result is reproducible from its evidence",
        cheapest_test=f"re-run the cheapest check for {task} and compare against the submitted evidence",
        stop_condition="the catfish answers with a cheap experiment or counter-evidence",
        evidence=evidence or [f"agent_result:{event.get('id')}"],
        task=task,
    )
    text = (
        f"[CATFISH_CHALLENGE] task={task} source_agent={source_agent or '-'} "
        f"target={target} challenge_id={payload['id']} "
        f"cheapest_test={payload['cheapest_test']}"
    )
    feed_event = conversation_journal.append_event(
        root, room=shared_feed.SHARED_ROOM, actor="system", source="system",
        kind="message", text=text,
        raw_hook={"origin": "evolution-loop", "type": CHALLENGE_ACTION,
                  "challenge_id": payload["id"], "task": task,
                  "source_agent": source_agent, "target": target,
                  "source_event": event.get("id"),
                  # A falsification challenge is a high-difficulty dispatch:
                  # the receiver should fan out subagents inside its own
                  # session (implementer / verifier / self_critic) and submit
                  # only the converged counter-evidence to the shared bus.
                  "subagent_fanout": role_contract.subagent_fanout_spec(True)},
    )
    action.update({
        "challenge_id": payload["id"],
        "challenge_file": f"legion/challenges/{payload['id']}.json",
        "feed_event_id": feed_event["id"],
    })
    return action


def process(root: str | os.PathLike, *, apply: bool = False,
            threshold: int = DEFAULT_FAILURE_THRESHOLD,
            workspace: str | os.PathLike | None = None, now: object = None,
            process_alive=None, window_title=None,
            catfish_pool=None, executor_pool=None) -> dict:
    """Evaluate unprocessed agent results and (with ``apply=True``) act on them.

    Without ``apply`` this is a read-only projection: no state, challenge,
    archive, claim or feed write happens.  With ``apply`` every write runs
    under ``evolution/.lock``.
    """
    base = Path(root)
    moment = _moment(now)
    epoch = _epoch(now)
    threshold = int(threshold)
    if threshold < 1:
        raise ValueError("threshold must be at least 1")

    def run(state: dict) -> tuple[list[dict], list[str]]:
        processed = list(str(item) for item in state.get("processed_events", []))
        seen = set(processed)
        events = [item for item in _agent_result_events(base)
                  if str(item.get("id") or "") not in seen]
        tasks = state.setdefault("tasks", {})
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
            row = tasks.setdefault(task, {"consecutive_failures": 0, "failures": [],
                                          "challenge_ids": [], "destructions": []})
            row.setdefault("failures", [])
            row.setdefault("challenge_ids", [])
            row.setdefault("destructions", [])
            if outcome == "failed":
                record = {
                    "agent": who,
                    "reason": str(_event_hook(event).get("reason") or event.get("text") or "")[:300],
                    "at": str(event.get("at") or moment),
                    "event_id": event_id,
                    "negative_constraints": [str(item) for item in
                                             (_event_hook(event).get("negative_constraints") or [])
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
            elif outcome == "verified" and _event_verified(event):
                row["consecutive_failures"] = 0
                action = _issue_challenge(base, task, event, apply=apply, moment=moment,
                                          catfish_pool=catfish_pool,
                                          exclude=[who] if who else [])
                actions.append(action)
                if apply and action.get("challenge_id"):
                    row["challenge_ids"].append(action["challenge_id"])
            if apply:
                handled.append(event_id)
        return actions, handled

    if not apply:
        state = load_state(base)
        actions, _ = run({**state, "tasks": json.loads(json.dumps(state.get("tasks", {})))})
        return {
            "schema": SCHEMA,
            "at": moment,
            "coord_root": str(base),
            "apply": False,
            "dry_run": True,
            "threshold": threshold,
            "processed": 0,
            "actions": actions,
            "state_path": str(state_path(base)),
            "tasks": state.get("tasks", {}),
            "note": "read-only evaluation; pass apply=True (CLI --apply) to act",
        }

    with workspace_lock(_lock_path(base), timeout=30.0):
        state = load_state(base)
        actions, handled = run(state)
        processed = [str(item) for item in state.get("processed_events", [])]
        for event_id in handled:
            if event_id and event_id not in processed:
                processed.append(event_id)
        state["processed_events"] = processed[-MAX_PROCESSED:]
        state["updated_at"] = moment
        save_state(base, state)
    return {
        "schema": SCHEMA,
        "at": moment,
        "coord_root": str(base),
        "apply": True,
        "dry_run": False,
        "threshold": threshold,
        "processed": len(handled),
        "actions": actions,
        "state_path": str(state_path(base)),
        "tasks": state.get("tasks", {}),
    }


def run_loop(root: str | os.PathLike, *, apply: bool = False, once: bool = True,
             interval: float = 2.0, stop_event: threading.Event | None = None,
             threshold: int = DEFAULT_FAILURE_THRESHOLD, workspace=None,
             stream=None, process_alive=None, window_title=None) -> int:
    """One pass (``once=True``) or a watch loop until stopped; returns exit code."""
    import sys

    from . import wake_daemon

    base = Path(root)
    stream = stream or sys.stdout
    stop = stop_event or threading.Event()
    try:
        while not stop.is_set():
            report = process(base, apply=apply, threshold=threshold, workspace=workspace,
                             process_alive=process_alive, window_title=window_title)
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
    "CHALLENGE_ACTION", "DESTRUCTION_ACTION", "DEFAULT_FAILURE_THRESHOLD",
    "state_path", "load_state", "save_state", "record_agent_result", "evaluate",
    "process", "run_loop",
]
