"""Autonomous coordinator: one bounded sense -> judge -> decide -> act -> loop pass.

This is a **decision layer**, not a fifth scheduler and not a new transport.
Four single-step chains already own the actual work:

* ``campaign_tick.tick`` -- settlement, deadlines, presence, mailbox ingestion;
* ``mission_pulse.pulse`` -- persisted missions -> DEPOSITED orders;
* ``coordinator_tick.tick`` -- the *only* dispatch path (it internally calls
  exactly one of ``federation/supervisor.step`` or ``commander.tick``);
* ``loop_verdict.check`` / ``closure_audit.audit`` -- read-only recomputation of
  the evidence that would justify closing a handoff loop.

What was missing is the layer between them: an agent-independent "duty officer"
that can answer, on every tick, *what do we know, what is blocked, what should we
do next, and why did we not do it*.  This module is that layer.

Hard rules, inherited from the rest of the project and enforced here:

1. Read-only by default.  ``apply=True`` is the only write path.
2. No fabricated ACK.  Every ACK/VERIFIED fact comes from an existing receipt
   or a recomputing module; this module never writes one itself.
3. Exactly one dispatch call.  A failed dispatch is recorded, never retried
   here -- ``coordinator_tick`` may already have typed into a session.
4. ``stale`` is not ``offline``.  Stale evidence blocks *dispatch*, not the
   existence of a retained seat.
5. No model, no timer, no daemon, no subprocess, no desktop automation of its
   own, no system task.  Time is injectable for deterministic tests.

The output is an audit record: each stage says what it read, what it concluded,
and which evidence was unavailable.  A broken source is reported, never guessed
around, and never turned into permission to send.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from . import bridge, campaign_tick, closure_audit, commander, coordinator_tick
from . import loop_verdict, presence, session_readiness, unattended_queue

SCHEMA = "aep-autonomous-coordinator-v1"
NOTE = (
    "Read-only sense/judge/decide by default; apply=True is the only write path. "
    "One dispatch call at most. ACK and VERIFIED are never minted here."
)
ERRORS = (OSError, ValueError, KeyError, TypeError, RuntimeError)

# Maximum number of delegation events re-verified in one pass.  Bounds the
# work so a growing mailbox cannot turn a single tick into an unbounded scan.
MAX_VERIFY_EVENTS = 3


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str:
    return (value or _utcnow()).astimezone(timezone.utc).isoformat()


def _safe(label: str, read, unavailable: dict) -> Any:
    """Read one source; record failure instead of guessing a value."""
    try:
        return read()
    except ERRORS as exc:
        unavailable[label] = f"{type(exc).__name__}: {exc}"
        return None


def _delegation_events(root: Path, limit: int = MAX_VERIFY_EVENTS) -> list[dict]:
    """Recent delegation requests with enough fields for a bounded recheck."""
    folder = Path(root) / "delegation" / "inbox"
    if not folder.exists():
        return []
    rows = []
    for path in sorted(folder.glob("*.json"))[-limit:]:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        event_id = str(row.get("id") or path.stem)
        sender = str(row.get("from") or "")
        target = str(row.get("to") or "")
        if event_id and sender and target:
            rows.append({"event_id": event_id, "sender": sender, "target": target})
    return rows


def sense(root: Path, *, bridge_root: Path | None = None,
          now: datetime | None = None) -> dict:
    """Gather evidence from existing sources.  Never writes, never sends."""
    root = Path(root)
    unavailable: dict[str, str] = {}
    snap = _safe("presence", lambda: presence.snapshot(root), unavailable)
    orders = _safe("commander", lambda: commander.status(root), unavailable)
    queue = _safe("unattended", lambda: unattended_queue.status(root), unavailable)
    due = _safe("campaign_due", lambda: campaign_tick.next_due(root), unavailable)
    readiness = _safe("session_readiness", lambda: session_readiness.report(root),
                      unavailable)

    events = _delegation_events(root)
    verdicts: list[dict] = []
    if bridge_root is not None and events:
        for event in events:
            row = _safe(
                f"loop_verdict:{event['event_id']}",
                lambda e=event: loop_verdict.check(
                    root, Path(bridge_root), e["event_id"],
                    sender=e["sender"], target=e["target"]),
                unavailable)
            if row is not None:
                verdicts.append({"event_id": event["event_id"],
                                 "verdict": row.get("verdict"),
                                 "reasons": row.get("reasons") or []})
    closure = None
    if bridge_root is not None:
        closure = _safe("closure_audit",
                        lambda: closure_audit.audit(root, Path(bridge_root)),
                        unavailable)
        if closure is not None:
            closure = {"all_closed": closure.get("all_closed"),
                       "layers_closed": closure.get("layers_closed") or []}

    by_state: dict[str, int] = {}
    for order in (orders or {}).get("orders") or []:
        state = str(order.get("state") or "UNKNOWN")
        by_state[state] = by_state.get(state, 0) + 1

    strength = (snap or {}).get("strength") or {}
    return {
        "schema": SCHEMA, "at": _iso(now), "stage": "sense",
        "presence": {"online": int(strength.get("online") or 0),
                     "stale": int(strength.get("stale") or 0),
                     "offline": int(strength.get("offline") or 0)},
        "orders": {"by_state": by_state,
                   "total": sum(by_state.values())},
        "unattended_counts": (queue or {}).get("counts") or {},
        "next_due_at": (due or {}).get("next_due_at") or "",
        "loop_verdicts": verdicts,
        "closure": closure,
        "session_readiness": {"ready": (readiness or {}).get("ready") or [],
                              "blocked_agents": len((readiness or {}).get("agents") or [])},
        "unavailable": unavailable,
    }


def judge(snapshot: dict) -> dict:
    """Decide what the evidence supports.  Pure function, no side effects."""
    presence_online = int(snapshot.get("presence", {}).get("online") or 0)
    presence_stale = int(snapshot.get("presence", {}).get("stale") or 0)
    by_state = snapshot.get("orders", {}).get("by_state") or {}
    unavailable = snapshot.get("unavailable") or {}
    blockers: list[str] = []
    verified_events = [v for v in snapshot.get("loop_verdicts") or []
                       if v.get("verdict") == loop_verdict.VERIFIED]
    unverified_events = [v for v in snapshot.get("loop_verdicts") or []
                         if v.get("verdict") != loop_verdict.VERIFIED]

    if presence_online <= 0:
        blockers.append("NO_FRESH_PRESENCE")
    if by_state.get("DEPOSITED", 0) <= 0:
        blockers.append("NO_DEPOSITED_ORDER")
    if "session_readiness" in snapshot:
        readiness = snapshot.get("session_readiness") or {}
        if "session_readiness" in unavailable:
            blockers.append("SESSION_READINESS_UNAVAILABLE")
        elif not readiness.get("ready"):
            blockers.append("NO_ANCHOR_READY_AGENT")
    if any(key.startswith("loop_verdict:") for key in unavailable):
        blockers.append("LOOP_VERDICT_UNAVAILABLE")
    if "closure_audit" in unavailable:
        blockers.append("CLOSURE_AUDIT_UNAVAILABLE")
    if unverified_events:
        blockers.append("UNVERIFIED_HANDOFF_LOOP")

    if blockers:
        status = "HOLD"
    else:
        status = "READY"

    return {
        "schema": SCHEMA, "stage": "judge", "status": status,
        "blockers": blockers,
        "progress": {
            "fresh_online_agents": presence_online,
            "stale_seats_retained": presence_stale,
            "deposited_orders": by_state.get("DEPOSITED", 0),
            "acked_orders": by_state.get("AGENT_ACK", 0),
            "verified_loops": len(verified_events),
            "unverified_loops": len(unverified_events),
            "closure_all_closed": (snapshot.get("closure") or {}).get("all_closed"),
        },
        "note": ("stale seats are retained, not offline; they only block "
                 "dispatch while no fresh presence exists"),
    }


def decide(verdict: dict, *, apply: bool) -> dict:
    """Choose the next bounded action from the judgement.  No side effects."""
    blockers = verdict.get("blockers") or []
    if verdict.get("status") != "READY" and blockers:
        action = "hold"
        reasons = ["BLOCKED:" + name for name in blockers]
    elif apply:
        action = "dispatch_once"
        reasons = ["FRESH_PRESENCE_AND_ORDER", "SINGLE_DISPATCH_PATH"]
    else:
        action = "report_only"
        reasons = ["DRY_RUN", "READY_BUT_NOT_APPLIED"]

    return {
        "schema": SCHEMA, "stage": "decide", "action": action,
        "reasons": reasons, "apply": bool(apply),
        "dispatch_callable": "coordinator_tick.tick" if action == "dispatch_once" else "",
        "will_write": action == "dispatch_once",
    }


def cycle(root, *, apply: bool = False, bridge_root=None, kernel_root=None,
          workspace_id: str = "", agents=None, sender: str = "coordinator",
          now: datetime | None = None) -> dict:
    """One bounded sense -> judge -> decide -> act -> loop pass.

    ``act`` calls ``coordinator_tick.tick`` at most once, with its own
    ``apply`` flag.  A failure there is recorded as a failed dispatch; it is
    never retried in this pass because a send may already have happened.
    """
    root = Path(root)
    bridge_root = Path(bridge_root) if bridge_root is not None else Path(bridge.ROOT)
    kernel_root = Path(kernel_root) if kernel_root is not None else None
    names = [str(name).strip() for name in (agents or []) if str(name).strip()]
    at = _iso(now)

    snapshot = sense(root, bridge_root=bridge_root, now=now)
    verdict = judge(snapshot)
    decision = decide(verdict, apply=apply)

    report: dict = {
        "schema": SCHEMA, "at": at, "applied": bool(apply),
        "sense": snapshot, "judge": verdict, "decide": decision,
        "act": {"status": "skipped", "reason": "", "dispatch_path": "none"},
        "loop": {"verdict": "NOT_COMPLETE", "writes_performed": 0,
                 "after": None, "reason": ""},
        "note": NOTE,
    }

    if decision["action"] != "dispatch_once":
        report["act"]["reason"] = decision["action"]
        report["loop"]["reason"] = "NO_DISPATCH_THIS_PASS"
        return report

    try:
        dispatch = coordinator_tick.tick(
            root, apply=True, bridge_root=bridge_root, kernel_root=kernel_root,
            workspace_id=workspace_id, agents=names, sender=sender)
    except ERRORS as exc:
        report["act"] = {"status": "failed",
                         "reason": f"{type(exc).__name__}: {exc}",
                         "dispatch_path": "none"}
        report["loop"]["reason"] = "DISPATCH_FAILED_NO_RETRY"
        return report

    report["act"] = {
        "status": "ok", "reason": "SINGLE_DISPATCH",
        "dispatch_path": dispatch.get("dispatch_path") or "none",
        "halted": dispatch.get("halted") or "",
        "writes_performed": int(dispatch.get("writes_performed") or 0),
        "stages": [{"stage": row.get("stage"), "status": row.get("status")}
                   for row in dispatch.get("stages") or []],
    }
    report["loop"]["writes_performed"] = int(dispatch.get("writes_performed") or 0)

    # Re-read only: a completed loop is never asserted from the write itself.
    after = sense(root, bridge_root=bridge_root, now=now)
    report["loop"]["after"] = {"presence": after.get("presence"),
                               "orders": after.get("orders"),
                               "unavailable": after.get("unavailable")}
    recheck = judge(after)
    report["loop"]["verdict"] = ("COMPLETE" if recheck.get("status") == "READY"
                                 and (after.get("closure") or {}).get("all_closed") is True
                                 else "NOT_COMPLETE")
    report["loop"]["reason"] = ("CLOSURE_ALL_CLOSED" if
                                report["loop"]["verdict"] == "COMPLETE"
                                else "EVIDENCE_NOT_ALL_CLOSED")
    return report


def serve(root, *, apply: bool = False, bridge_root=None, kernel_root=None,
          workspace_id: str = "", agents=None, sender: str = "coordinator",
          interval: float = 30.0, max_ticks: int = 0, stop_file: Path | None = None,
          now_fn=None, sleep_fn=None) -> dict:
    """Bounded值守 loop over :func:`cycle`.  Read-only unless explicitly applied.

    ``max_ticks<=0`` means unlimited, matching the other AEP loop commands; a
    stop file ends the loop between ticks.  A failed dispatch stops the loop: a
    send may already have happened, so no further tick may retry it here.
    """
    root = Path(root)
    now_fn = now_fn or _utcnow
    sleep_fn = sleep_fn or (lambda _seconds: None)
    ticks = 0
    history: list[dict] = []
    stop = Path(stop_file) if stop_file is not None else None
    while True:
        if stop is not None and stop.exists():
            return {"schema": SCHEMA, "mode": "serve", "ticks": ticks,
                    "stopped": "STOP_FILE", "history": history}
        report = cycle(root, apply=apply, bridge_root=bridge_root,
                       kernel_root=kernel_root, workspace_id=workspace_id,
                       agents=agents, sender=sender, now=now_fn())
        ticks += 1
        history.append({"at": report["at"], "judge": report["judge"]["status"],
                        "action": report["decide"]["action"],
                        "act": report["act"]["status"],
                        "loop": report["loop"]["verdict"]})
        if report["act"]["status"] == "failed":
            return {"schema": SCHEMA, "mode": "serve", "ticks": ticks,
                    "stopped": "DISPATCH_FAILED_NO_RETRY", "history": history}
        if max_ticks > 0 and ticks >= max_ticks:
            return {"schema": SCHEMA, "mode": "serve", "ticks": ticks,
                    "stopped": "MAX_TICKS", "history": history}
        sleep_fn(interval)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="One bounded autonomous coordinator pass")
    parser.add_argument("--coord-root", type=Path, default=Path(".") / "coordination")
    parser.add_argument("--bridge-root", type=Path, default=None)
    parser.add_argument("--kernel-root", type=Path, default=None)
    parser.add_argument("--workspace", default="")
    parser.add_argument("--agents", default="")
    parser.add_argument("--sender", default="coordinator")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--serve", action="store_true",
                        help="run bounded repeated passes instead of one pass")
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--max-ticks", type=int, default=1)
    parser.add_argument("--stop-file", type=Path, default=None)
    args = parser.parse_args(argv)
    names = [part.strip() for part in args.agents.split(",") if part.strip()]
    if args.serve:
        payload = serve(args.coord_root, apply=args.apply,
                        bridge_root=args.bridge_root,
                        kernel_root=args.kernel_root,
                        workspace_id=args.workspace, agents=names,
                        sender=args.sender, interval=args.interval,
                        max_ticks=args.max_ticks, stop_file=args.stop_file)
    else:
        payload = cycle(args.coord_root, apply=args.apply,
                        bridge_root=args.bridge_root,
                        kernel_root=args.kernel_root,
                        workspace_id=args.workspace, agents=names,
                        sender=args.sender)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
