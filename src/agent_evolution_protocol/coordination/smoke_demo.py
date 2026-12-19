"""Zero-damage end-to-end smoke demo for the whole coordination loop.

``aep coord-smoke-demo`` runs the full chain in an isolated directory (a fresh
temporary directory by default, or an explicitly supplied empty ``--coord-root``)
and never touches the real workspace:

1. roles scaffold (commander / executor / catfish pools);
2. publish a user instruction into the shared feed;
3. safety gate stops a terminal-typed step (confirm floor) -> suspend ->
   human approval -> resume hint -> one-time token consumed once (replay denied);
4. simulate commander quota exhaustion -> failover switches command to the next
   commander-pool candidate (brief + checkpoint + hash-chained audit);
5. verified result -> catfish challenge; three consecutive failures -> creative
   destruction with ``subagent_fanout.required`` handoff;
6. return a structured summary report (and a readable checklist).

Everything is local and deterministic; no desktop input, no subprocess, no
sleep.  A run finishes in well under five seconds.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any, Callable

from . import (
    approvals,
    conversation_journal,
    evolution_loop,
    live_channel,
    liveness_sentinel,
    policy_executor,
    roles_scaffold,
    safety_gate,
    shared_feed,
)

SCHEMA = "aep-smoke-demo-v1"

COMMANDER = "qoder"
SUCCESSOR = "codex"
THIRD_AGENT = "claude"
TASK_APPROVAL = "SMOKE-APPROVAL"
TASK_CHALLENGE = "SMOKE-CHALLENGE"
TASK_DESTROY = "SMOKE-DESTROY"
DESTRUCTION_THRESHOLD = 3


def _iso(now: object = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.isoformat()
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), timezone.utc).isoformat()
    return str(now)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _prepare_root(root: str | os.PathLike | None) -> tuple[Path, bool]:
    """Return ``(path, temporary)``; refuse to touch a non-empty tree."""
    if root is None:
        return Path(tempfile.mkdtemp(prefix="aep-smoke-")), True
    path = Path(root).resolve()
    if path.exists():
        if not path.is_dir():
            raise ValueError(f"coord_root {path} exists and is not a directory")
        if any(path.iterdir()):
            raise ValueError(
                f"refusing to run the smoke demo in non-empty coord_root {path}; "
                "pass a new or empty test directory, or omit --coord-root to use a temp dir")
    else:
        path.mkdir(parents=True, exist_ok=True)
    return path, False


def _feed_events(root: Path, categories: list[str] | None = None, limit: int = 200) -> list[dict]:
    feed = shared_feed.read_feed(root, viewer=COMMANDER, categories=categories, limit=limit)
    rows = feed.get("events")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _step_roles(root: Path, now: object) -> tuple[bool, str, dict[str, Any]]:
    scaffold = roles_scaffold.ensure_scaffold(
        root, agents=[COMMANDER, SUCCESSOR, THIRD_AGENT], commander=COMMANDER,
        executor=[COMMANDER, SUCCESSOR, THIRD_AGENT],
        catfish=[SUCCESSOR, THIRD_AGENT], now=now)
    roles_path = roles_scaffold.roles_path(root)
    data = _read_json(roles_path)
    pools = data.setdefault("pools", {})
    if not isinstance(pools, dict):
        pools = {}
        data["pools"] = pools
    # Commander succession order: qoder first, codex next.
    pools["commander"] = [COMMANDER, SUCCESSOR]
    _write_json(roles_path, data)
    view = roles_scaffold.read_roles(root)
    ok = (view["pools"].get("commander") == [COMMANDER, SUCCESSOR]
          and SUCCESSOR in view["pools"].get("executor", [])
          and SUCCESSOR in view["pools"].get("catfish", []))
    evidence = {
        "roles_file": str(roles_path.relative_to(root).as_posix()),
        "created": bool(scaffold.get("created")),
        "pools": view["pools"],
    }
    detail = (f"pools commander={view['pools'].get('commander')} "
              f"executor={view['pools'].get('executor')} catfish={view['pools'].get('catfish')}")
    return ok, detail, evidence


def _step_instruction(root: Path) -> tuple[bool, str, dict[str, Any]]:
    event = conversation_journal.append_event(
        root, room=shared_feed.SHARED_ROOM, actor="user", source="user",
        kind="message",
        text="[smoke] 发布用户指令：请各角色确认共享信息流可见，并按安全门与审批流程推进。")
    visible = [row for row in _feed_events(root, ["user_instruction"])
               if str(row.get("id") or "") == str(event.get("id") or "")]
    ok = len(visible) == 1 and visible[0].get("category") == "user_instruction"
    evidence = {
        "event_id": event.get("id"),
        "category": visible[0].get("category") if visible else None,
        "visible_to": COMMANDER,
    }
    detail = f"user instruction {event.get('id')} visible in shared feed as user_instruction"
    return ok, detail, evidence


def _step_approval(root: Path, now: object) -> tuple[bool, str, dict[str, Any]]:
    payload = "aep smoke demo delivery payload"
    decision = safety_gate.evaluate_plan_step(
        "type", {"text": payload}, policy="smart", platform="windows",
        window="Windows Terminal")
    if not decision or decision.get("action") != safety_gate.CONFIRM:
        return False, f"expected confirm floor for terminal input, got {decision}", {
            "decision": decision}
    step = policy_executor.Step(
        index=0, action="type", operation="type", arguments={"text": payload})
    block = policy_executor.confirmation_block(
        step, decision, task=TASK_APPROVAL, window="Windows Terminal")
    suspended = policy_executor.suspend_confirmation(
        root, block, task=TASK_APPROVAL, now=_iso(now))
    approval_id = str(suspended.get("approval_id") or "")
    pending = approvals.list_approvals(root)
    task_before = _read_json(root / "task_states" / f"{TASK_APPROVAL}.json")
    blocked_ok = (pending.get("count") == 1 and approval_id in pending.get("pending", [])
                  and task_before.get("phase") == "blocked"
                  and bool(task_before.get("human_required")))

    approved = approvals.approve(
        root, approval_id, actor="human", note="smoke demo approval", now=now)
    task_after = _read_json(root / "task_states" / f"{TASK_APPROVAL}.json")
    hint = approved.get("resume_hint") or {}
    feed_match = None
    for row in _feed_events(root):
        hook = row.get("raw_hook") if isinstance(row.get("raw_hook"), dict) else {}
        if str(hook.get("approval_id") or "") == approval_id and hook.get("resume_hint"):
            feed_match = hook
            break
    resumed_ok = (
        task_after.get("phase") in ("ready", "in_progress")
        and not task_after.get("human_required")
        and isinstance(hint, dict) and hint.get("approval_id") == approval_id
        and feed_match is not None
        and feed_match.get("resume_hint", {}).get("approval_id") == approval_id
    )

    consumed = approvals.consume_token(
        root, approval_id, task=TASK_APPROVAL, step_index=0, operation="type",
        rule=str(decision.get("rule") or ""), actor="smoke-demo", now=now)
    replay_blocked = False
    replay_error = ""
    try:
        approvals.consume_token(
            root, approval_id, task=TASK_APPROVAL, step_index=0, operation="type",
            rule=str(decision.get("rule") or ""), actor="smoke-demo", now=now)
    except approvals.ApprovalError as exc:
        replay_blocked = True
        replay_error = str(exc)
    ok = bool(blocked_ok and resumed_ok and replay_blocked
              and consumed.get("status") == approvals.CONSUMED)
    evidence = {
        "approval_id": approval_id,
        "decision": decision.get("action"),
        "reason": decision.get("reason"),
        "rule": decision.get("rule"),
        "floor": decision.get("floor"),
        "suspended": suspended.get("status"),
        "task_phase_before": task_before.get("phase"),
        "task_phase_after": task_after.get("phase"),
        "resume_hint": hint,
        "token_status": consumed.get("status"),
        "replay_blocked": replay_blocked,
        "replay_error": replay_error,
        "feed_event_id": approved.get("feed_event_id"),
    }
    detail = (f"approval {approval_id}: blocked -> approved ({task_after.get('phase')}) -> "
              f"resume_hint -> token consumed once, replay={replay_error or 'not-blocked'}")
    return ok, detail, evidence


def _step_failover(root: Path) -> tuple[bool, str, dict[str, Any]]:
    # Fresh serving heartbeats so both the commander and its successor are
    # observed as ONLINE_IDLE before the quota signal lands.
    live_channel.heartbeat(root, COMMANDER, state="serving", pid=os.getpid(), ttl_s=60.0)
    live_channel.heartbeat(root, SUCCESSOR, state="serving", pid=os.getpid(), ttl_s=60.0)
    epoch = time.time() + 0.001
    result = liveness_sentinel.failover(
        root, agent=COMMANDER, reason="quota_exhausted", role="commander",
        now=epoch, process_alive=lambda _pid: True,
        window_title=lambda _pid: "", note="smoke demo quota exhaustion")
    brief = result.get("brief") if isinstance(result.get("brief"), dict) else {}
    after = liveness_sentinel.probe(
        root, now=epoch, process_alive=lambda _pid: True,
        window_title=lambda _pid: "", agents=[COMMANDER])
    after_rows = [row for row in after.get("agents", []) if isinstance(row, dict)]
    state_after = after_rows[0].get("state") if after_rows else None
    audit = liveness_sentinel.read_audit(root, limit=10)
    audit_match = [row for row in audit
                   if str(row.get("id") or "") == str(result.get("failover_id") or "")]
    checkpoint_file = root / str(result.get("checkpoint_file") or "")
    brief_file = root / str(result.get("brief_file") or "")
    ok = (
        result.get("status") == "FAILED_OVER"
        and state_after == liveness_sentinel.QUOTA_EXHAUSTED
        and brief.get("role") == "commander"
        and brief.get("from_agent") == COMMANDER
        and brief.get("to_agent") == SUCCESSOR
        and result.get("quota_recorded") is True
        and checkpoint_file.is_file()
        and brief_file.is_file()
        and bool(audit_match)
    )
    evidence = {
        "failover_id": result.get("failover_id"),
        "status": result.get("status"),
        "state_before": result.get("state_before"),
        "state_after": state_after,
        "reason_before": result.get("reason_before"),
        "commander": COMMANDER,
        "successor": brief.get("to_agent"),
        "role": brief.get("role"),
        "quota_recorded": result.get("quota_recorded"),
        "checkpoint_file": result.get("checkpoint_file"),
        "brief_file": result.get("brief_file"),
        "audit_id": audit_match[0].get("id") if audit_match else None,
    }
    detail = (f"commander {COMMANDER} QUOTA_EXHAUSTED -> failover {result.get('failover_id')} "
              f"-> brief commander to {brief.get('to_agent')} (audit chained)")
    return ok, detail, evidence


def _step_evolution(root: Path, now: object) -> tuple[bool, str, dict[str, Any]]:
    challenge_event = evolution_loop.record_agent_result(
        root, task_id=TASK_CHALLENGE, agent=COMMANDER, verified=True,
        evidence=["pytest -q: passed", "screenshot: after.png"],
        summary="[smoke] verified result for catfish challenge", now=now)
    failure_events = []
    for index in range(1, DESTRUCTION_THRESHOLD + 1):
        failure_events.append(evolution_loop.record_agent_result(
            root, task_id=TASK_DESTROY, agent=COMMANDER, verified=False,
            reason=f"smoke failure {index}: approach did not converge",
            constraints=[f"avoid smoke failure pattern {index}"],
            summary=f"[smoke] failed attempt {index}", now=now))
    outcome = evolution_loop.process(
        root, apply=True, threshold=DESTRUCTION_THRESHOLD, now=now)
    actions = [row for row in outcome.get("actions", []) if isinstance(row, dict)]
    challenge = next((row for row in actions
                      if row.get("type") == evolution_loop.CHALLENGE_ACTION
                      and row.get("task") == TASK_CHALLENGE), None)
    destruction = next((row for row in actions
                        if row.get("type") == evolution_loop.DESTRUCTION_ACTION
                        and row.get("task") == TASK_DESTROY), None)
    handoff = (destruction or {}).get("handoff") if isinstance(destruction, dict) else None
    fanout = handoff.get("subagent_fanout") if isinstance(handoff, dict) else None
    challenge_ok = bool(challenge and challenge.get("status") == "CHALLENGE_CREATED"
                        and challenge.get("target") in (SUCCESSOR, THIRD_AGENT)
                        and challenge.get("target") != COMMANDER
                        and challenge.get("challenge_id"))
    destruction_ok = bool(destruction
                          and destruction.get("status") == "DESTRUCTION_EXECUTED"
                          and destruction.get("failed_agent") == COMMANDER
                          and destruction.get("new_candidate") in (SUCCESSOR, THIRD_AGENT)
                          and destruction.get("new_candidate") != COMMANDER
                          and isinstance(fanout, dict) and fanout.get("required") is True)
    ok = bool(challenge_ok and destruction_ok)
    evidence = {
        "challenge_event_id": challenge_event.get("id"),
        "challenge_id": (challenge or {}).get("challenge_id"),
        "challenge_target": (challenge or {}).get("target"),
        "challenge_file": (challenge or {}).get("challenge_file"),
        "failure_event_ids": [row.get("id") for row in failure_events],
        "destruction_id": (destruction or {}).get("destruction_id"),
        "destruction_file": (destruction or {}).get("destruction_file"),
        "destruction_candidate": (destruction or {}).get("new_candidate"),
        "negative_constraints": (destruction or {}).get("negative_constraints"),
        "handoff_role": handoff.get("role") if isinstance(handoff, dict) else None,
        "subagent_fanout": fanout,
        "processed": outcome.get("processed"),
    }
    detail = (f"catfish challenge {evidence['challenge_id']} -> "
              f"{(challenge or {}).get('target')}; creative destruction "
              f"{evidence['destruction_id']} -> {(destruction or {}).get('new_candidate')} "
              f"(fanout required={isinstance(fanout, dict) and fanout.get('required') is True})")
    return ok, detail, evidence


def run_smoke(root: str | os.PathLike | None = None, *, keep: bool = False,
              now: object = None) -> dict[str, Any]:
    """Run the whole smoke chain in an isolated root and return the report."""
    started = time.perf_counter()
    path, temporary = _prepare_root(root)
    steps: list[dict[str, Any]] = []
    summary: dict[str, Any] = {
        "steps": 0, "passed": 0, "approval_id": None, "failover_id": None,
        "successor": None, "challenge_id": None, "destruction_id": None,
    }

    plan: list[tuple[str, str, Callable[[], tuple[bool, str, dict[str, Any]]]]] = [
        ("roles", "roles scaffold (commander/executor/catfish pools)",
         lambda: _step_roles(path, now)),
        ("instruction", "publish user instruction to shared feed",
         lambda: _step_instruction(path)),
        ("approval", "safety gate confirm floor -> approval -> one-time resume",
         lambda: _step_approval(path, now)),
        ("failover", "commander quota exhaustion -> failover to successor",
         lambda: _step_failover(path)),
        ("evolution", "catfish challenge + creative destruction (subagent fanout)",
         lambda: _step_evolution(path, now)),
    ]

    removed = False
    try:
        for name, title, runner in plan:
            try:
                ok, detail, evidence = runner()
            except Exception as exc:  # noqa: BLE001 - report the step, never crash the demo
                ok, detail, evidence = False, f"{type(exc).__name__}: {exc}", {}
            steps.append({
                "name": name, "title": title, "ok": bool(ok),
                "detail": str(detail), "evidence": evidence if isinstance(evidence, dict) else {},
            })
    finally:
        if temporary and not keep:
            shutil.rmtree(path, ignore_errors=True)
            removed = True

    passed = sum(1 for row in steps if row["ok"])
    summary["steps"] = len(steps)
    summary["passed"] = passed
    by_name = {row["name"]: row.get("evidence", {}) for row in steps}
    summary["approval_id"] = by_name.get("approval", {}).get("approval_id")
    summary["failover_id"] = by_name.get("failover", {}).get("failover_id")
    summary["successor"] = by_name.get("failover", {}).get("successor")
    summary["challenge_id"] = by_name.get("evolution", {}).get("challenge_id")
    summary["destruction_id"] = by_name.get("evolution", {}).get("destruction_id")

    elapsed_ms = int(round((time.perf_counter() - started) * 1000))
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "ok": passed == len(steps) and len(steps) == len(plan),
        "coord_root": str(path),
        "temporary": temporary,
        "kept": bool((not temporary) or keep),
        "removed": removed if temporary else False,
        "elapsed_ms": elapsed_ms,
        "steps": steps,
        "summary": summary,
    }
    return report


def render_text(report: dict[str, Any]) -> str:
    """Readable checklist of one smoke run (ASCII-only for any console)."""
    lines = [
        f"AEP smoke demo ({report.get('schema')}) coord_root={report.get('coord_root')}",
        f"temporary={report.get('temporary')} kept={report.get('kept')} "
        f"elapsed_ms={report.get('elapsed_ms')}",
    ]
    for index, row in enumerate(report.get("steps", []), start=1):
        marker = "[OK]" if row.get("ok") else "[FAIL]"
        lines.append(f"{marker} {index}. {row.get('title')}")
        lines.append(f"      {row.get('detail')}")
    summary = report.get("summary", {})
    verdict = "PASS" if report.get("ok") else "FAIL"
    lines.append(
        f"RESULT: {verdict} ({summary.get('passed')}/{summary.get('steps')} steps) "
        f"approval={summary.get('approval_id')} failover={summary.get('failover_id')} "
        f"successor={summary.get('successor')} challenge={summary.get('challenge_id')} "
        f"destruction={summary.get('destruction_id')}")
    if report.get("kept"):
        lines.append(f"artifacts kept at: {report.get('coord_root')}")
    return "\n".join(lines)


__all__ = ["SCHEMA", "run_smoke", "render_text"]
