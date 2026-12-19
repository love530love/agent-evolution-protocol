"""Situation board: one read-only view of what is running, who is alive, and what to run next.

Fragments already existed and each answered one narrow question:

* ``runtime-status`` projects the ledger, but only when you name the workspace,
  and it carries no clock and no liveness -- an attempt without an outcome
  looks the same whether its driver is working right now or died an hour ago;
* ``coord-live who`` shows who is listening on the live bus, not what they are
  working on;
* ``coord-triage`` reads ``task_states/*.json``, not the runtime ledger;
* ``coord-inbox`` shows unread mail for one named agent.

So a second agent arriving mid-flight could not answer "what is in progress,
who is on it, is it stuck or dead, what should I run to take it over" without
running four commands, cross-referencing timestamps by hand, and reconstructing
the original ``aep do`` arguments from the ledger.

This module builds that one board and -- the part that makes takeover real --
emits the exact ``aep do --task-id ...`` argv for each open task, with the
original goal/acceptance/criteria/agents/mailbox identity recovered from the
ledger.  It is strictly read-only: it never writes the ledger, the live log or
the mailbox.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from ..isotime import parse_iso_or_none, to_utc

SCHEMA = "aep-situation-v1"

TERMINAL_STATES = ("verified", "failed", "cancelled")
OPEN_STATES = ("pending", "ready", "dispatched", "blocked")

#: attempt detail is diagnostic; keep the board readable
_DETAIL_CLIP = 200
_TEXT_CLIP = 200


def _now_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _clip(text: object, limit: int = _TEXT_CLIP) -> str:
    collapsed = " ".join(part.strip() for part in str(text or "").splitlines() if part.strip())
    return collapsed[:limit]


def _coordination_root(workspace: Path, coord_root: str | Path | None) -> Path:
    from ..coordination import inbox_gate

    if coord_root is not None:
        return Path(coord_root).resolve()
    for candidate in (workspace / "coordination", workspace):
        if inbox_gate.has_layout(candidate):
            return candidate.resolve()
    return (workspace / "coordination").resolve()


def _wake_route(root: Path, agent: str) -> bool:
    try:
        from ..coordination import team_dispatch

        return bool(team_dispatch.has_wake_route(root, agent))
    except Exception:
        return False


def _inbox_counts(root: Path) -> dict[str, dict]:
    """Unread/unreadable counts per mailbox identity under one coordination root."""
    from ..coordination import inbox_gate

    counts: dict[str, dict] = {}
    messages_dir = root / "messages"
    if not messages_dir.is_dir():
        return counts
    for folder in sorted(messages_dir.iterdir()):
        if not folder.is_dir():
            continue
        try:
            agent = inbox_gate.normalize_agent(folder.name)
        except ValueError:
            continue
        scanned = inbox_gate.scan(root, agent)
        counts[agent] = {
            "agent": agent,
            "unread": len(scanned["unread"]),
            "unreadable": len(scanned["unreadable"]),
            "oldest_unread_at": scanned["unread"][0]["at"] if scanned["unread"] else "",
        }
    return counts


def _legacy_tasks(root: Path, moment: datetime) -> list[dict]:
    """Open ``task_states/*.json`` rows (the pre-ledger coordination surface)."""
    task_dir = root / "task_states"
    if not task_dir.is_dir():
        return []
    rows: list[dict] = []
    for path in sorted(task_dir.glob("*.json")):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(item, dict):
            continue
        if item.get("phase") in {"done", "abandoned"}:
            continue
        at = parse_iso_or_none(str(item.get("at") or ""), assume_utc=True)
        age_hours = None
        if at is not None:
            age_hours = round((moment - to_utc(at)).total_seconds() / 3600.0, 2)
        try:
            stale_after = float(item.get("stale_after_hours", 12) or 12)
        except (TypeError, ValueError):
            stale_after = 12.0
        stale = age_hours is not None and age_hours > stale_after
        rows.append(
            {
                "task": str(item.get("task") or path.stem),
                "owner": str(item.get("owner") or ""),
                "phase": str(item.get("phase") or ""),
                "goal": _clip(item.get("goal"), 300),
                "next_action": _clip(item.get("next_action"), 300),
                "human_required": bool(item.get("human_required")),
                "at": str(item.get("at") or ""),
                "age_hours": age_hours,
                "stale_after_hours": stale_after,
                "stale": bool(stale),
                "source": str(path),
            }
        )
    rows.sort(key=lambda row: (row["age_hours"] if row["age_hours"] is not None else -1.0), reverse=True)
    return rows


def _takeover_argv(
    workspace: Path,
    coord_root: Path,
    task_id: str,
    task: dict,
    *,
    viewer: str | None,
    force: bool,
) -> list[str] | None:
    """The ``aep do`` command that resumes *task_id* with its recorded policy."""
    agents = list(task.get("agents") or [])
    if not agents:
        return None
    argv = [
        "aep",
        "do",
        "--workspace",
        str(workspace),
        "--task-id",
        task_id,
        "--goal",
        str(task.get("goal") or ""),
        "--acceptance",
        str(task.get("acceptance") or ""),
        "--agents",
        ",".join(agents),
    ]
    for criterion in task.get("criteria") or []:
        argv.extend(["--criteria", str(criterion)])
    mailbox_agent = task.get("mailbox_agent")
    if mailbox_agent:
        argv.extend(["--mailbox-agent", str(mailbox_agent)])
        argv.extend(["--mailbox-root", str(coord_root)])
    if force:
        argv.append("--force-takeover")
    if viewer:
        argv.extend(["--actor", viewer])
    return argv


def build_situation(
    workspace: str | Path,
    coord_root: str | Path | None = None,
    *,
    viewer: str | None = None,
    limit: int = 10,
    now: datetime | None = None,
) -> dict:
    """Assemble the unified board.  Read-only; never writes any file."""
    from ..coordination import live_channel, shared_feed

    workspace_path = Path(workspace).resolve()
    moment = to_utc(now) if now is not None else datetime.now(timezone.utc)
    root = _coordination_root(workspace_path, coord_root)
    limit = max(1, int(limit))

    # -- runtime ledger (only when it exists: a board must not create one) --
    ledger_path = workspace_path / "runtime" / "events.jsonl"
    runtime_tasks_raw: dict[str, dict] = {}
    diagnostics: list[dict] = []
    events_seq = 0
    if ledger_path.is_file():
        from .do_runner import runtime_status

        status = runtime_status(workspace_path)
        runtime_tasks_raw = status.get("tasks", {})
        diagnostics = list(status.get("diagnostics", []))
        events_seq = int(status.get("events", 0))

    # -- live presence ------------------------------------------------------
    rows = live_channel.presence_rows(root)
    live_by_attempt: dict[str, dict] = {}
    for row in rows:
        attempt_id = str(row.get("attempt_id") or "")
        if attempt_id:
            live_by_attempt[attempt_id] = row

    inbox_counts = _inbox_counts(root)
    fresh_agents = {row["agent"] for row in rows if row.get("fresh")}
    rooms = [
        {**row, "last_text": _clip(row.get("last_text"), _TEXT_CLIP)}
        for row in live_channel.room_overview(root, viewer=viewer)
    ]
    feed = shared_feed.read_feed(root, viewer=viewer, limit=limit)
    roster = shared_feed.roster(root)
    feed_events: list[dict] = []
    for item in feed["events"]:
        row = {
            key: item.get(key)
            for key in ("stream", "id", "at", "room", "category", "role",
                        "actor", "source", "kind", "unread")
            if key in item
        }
        if "seq" in item:
            row["seq"] = item["seq"]
        if "mentions" in item:
            row["mentions"] = item["mentions"]
        row["text"] = _clip(item.get("text"), _TEXT_CLIP)
        feed_events.append(row)

    # -- runtime tasks ------------------------------------------------------
    runtime_tasks: list[dict] = []
    for task_id, task in runtime_tasks_raw.items():
        attempts = list(task.get("attempts") or [])
        open_attempts = [a for a in attempts if a.get("outcome") is None and not a.get("fenced")]
        active = open_attempts[-1] if open_attempts else None
        if active is None and attempts and task.get("state") == "dispatched":
            # state says dispatched but the last attempt already ended: the
            # board reports the inconsistency instead of hiding it.
            active = attempts[-1]
        live_row = None
        if active is not None:
            live_row = live_by_attempt.get(str(active.get("attempt_id") or ""))
        live_summary = None
        if live_row is not None:
            live_summary = {
                "agent": live_row.get("agent"),
                "state": live_row.get("state"),
                "alive": bool(live_row.get("alive")),
                "working": bool(live_row.get("working")),
                "age_s": live_row.get("age_s"),
                "pid": live_row.get("pid"),
                "attempt_id": live_row.get("attempt_id"),
            }
        alive_worker = bool(active is not None and live_summary and live_summary["alive"])

        state = str(task.get("state") or "")
        terminal = state in TERMINAL_STATES
        declared_agents = list(task.get("agents") or [])
        attempted_agents = sorted({str(a.get("agent")) for a in attempts if a.get("agent")})
        runnable_agents = [name for name in declared_agents if name not in attempted_agents]

        needs_attention = (not terminal) and (state in OPEN_STATES or active is not None)
        action: str | None = None
        action_reason = ""
        resumable = False
        requires_force = False
        argv: list[str] | None = None

        if terminal:
            action = "done"
            action_reason = f"task is terminal ({state})"
        elif active is not None and alive_worker:
            action = "wait"
            requires_force = True
            resumable = True
            action_reason = (
                f"attempt {active.get('attempt_id')} by {active.get('agent')} is running "
                f"(working heartbeat age {live_summary.get('age_s')}s, pid {live_summary.get('pid')}); "
                "wait for it, or pass --force-takeover to fence a live worker"
            )
            argv = _takeover_argv(
                workspace_path, root, task_id, task, viewer=viewer, force=True
            )
        elif active is not None:
            action = "takeover"
            resumable = True
            action_reason = (
                f"attempt {active.get('attempt_id')} by {active.get('agent')} has no outcome and "
                "no live working heartbeat: its driver is gone; resuming closes it as unknown and "
                "starts a fresh attempt on a different agent"
            )
            if not runnable_agents:
                action_reason += " (note: every declared agent was already attempted, so a resume has nobody left to run)"
            argv = _takeover_argv(
                workspace_path, root, task_id, task, viewer=viewer, force=False
            )
        elif state in ("pending", "ready"):
            action = "run"
            resumable = True
            action_reason = f"task is {state} with no open attempt; run it with the recorded policy"
            argv = _takeover_argv(
                workspace_path, root, task_id, task, viewer=viewer, force=False
            )
        elif state == "blocked":
            if runnable_agents:
                action = "resume"
                resumable = True
                action_reason = (
                    "task is blocked and declared agent(s) "
                    + ", ".join(runnable_agents)
                    + " have not been attempted yet; resuming retries them"
                )
                argv = _takeover_argv(
                    workspace_path, root, task_id, task, viewer=viewer, force=False
                )
            else:
                action = "human"
                action_reason = (
                    "task is blocked and every declared agent has already been attempted; "
                    "resuming with the same --agents would skip them all, so a person must "
                    "change the plan, the environment or the declared agents"
                )
        elif state == "dispatched":
            action = "takeover"
            resumable = True
            action_reason = "task is dispatched but the ledger holds no open attempt; resume it"
            argv = _takeover_argv(
                workspace_path, root, task_id, task, viewer=viewer, force=False
            )
        else:
            action = "inspect"
            action_reason = f"unhandled task state {state!r}"

        runtime_tasks.append(
            {
                "task_id": task_id,
                "state": state,
                "goal": task.get("goal"),
                "acceptance": task.get("acceptance"),
                "criteria": task.get("criteria"),
                "agents": declared_agents,
                "mailbox_agent": task.get("mailbox_agent"),
                "reason": task.get("reason"),
                "created_ts": task.get("created_ts"),
                "updated_ts": task.get("updated_ts"),
                "last_attempt_id": task.get("last_attempt_id"),
                "attempted_agents": attempted_agents,
                "runnable_agents": runnable_agents,
                "active_attempt": (
                    {
                        "attempt_id": active.get("attempt_id"),
                        "agent": active.get("agent"),
                        "fencing_token": active.get("fencing_token"),
                        "outcome": active.get("outcome"),
                        "started_ts": active.get("started_ts"),
                        "ended_ts": active.get("ended_ts"),
                    }
                    if active is not None
                    else None
                ),
                "live": live_summary,
                "alive": alive_worker,
                "needs_attention": needs_attention,
                "action": action,
                "action_reason": action_reason,
                "resumable": resumable,
                "requires_force": requires_force,
                "takeover_argv": argv,
                "attempts": [
                    {
                        "attempt_id": a.get("attempt_id"),
                        "agent": a.get("agent"),
                        "fencing_token": a.get("fencing_token"),
                        "fenced": a.get("fenced"),
                        "outcome": a.get("outcome"),
                        "started_ts": a.get("started_ts"),
                        "ended_ts": a.get("ended_ts"),
                        "detail": _clip(a.get("detail"), _DETAIL_CLIP) or None,
                    }
                    for a in attempts
                ],
                "evidence": [
                    {
                        "evidence_id": e.get("evidence_id"),
                        "kind": e.get("kind"),
                        "verdict": e.get("verdict"),
                        "producer": e.get("producer"),
                    }
                    for e in task.get("evidence") or []
                ],
            }
        )
    runtime_tasks.sort(
        key=lambda item: (str(item.get("updated_ts") or ""), item["task_id"]), reverse=True
    )

    # -- live agents / waiting mailboxes ------------------------------------
    live_agents: list[dict] = []
    for row in rows:
        agent = str(row.get("agent") or "")
        live_agents.append(
            {
                "agent": agent,
                "state": row.get("state"),
                "alive": bool(row.get("alive")),
                "serving": bool(row.get("serving")),
                "working": bool(row.get("working")),
                "age_s": row.get("age_s"),
                "pid": row.get("pid"),
                "adapter": row.get("adapter"),
                "task": row.get("task"),
                "attempt_id": row.get("attempt_id"),
                "unread_count": inbox_counts.get(agent, {}).get("unread", 0),
                "wake_route": _wake_route(root, agent),
            }
        )
    waiting: list[dict] = []
    for agent, info in inbox_counts.items():
        if info["unread"] <= 0 or agent in fresh_agents:
            continue
        known = any(row["agent"] == agent for row in rows)
        waiting.append(
            {
                "agent": agent,
                "unread_count": info["unread"],
                "oldest_unread_at": info["oldest_unread_at"],
                "presence": "stale" if known else "unknown",
                "wake_route": _wake_route(root, agent),
            }
        )
    waiting.sort(key=lambda item: (-item["unread_count"], item["agent"]))

    recent_events = []
    for event in live_channel.tail(root, limit=limit):
        recent_events.append(
            {
                "seq": event.get("seq"),
                "at": event.get("at"),
                "kind": event.get("kind"),
                "sender": event.get("sender"),
                "to": event.get("to"),
                "topic": event.get("topic"),
                "message_id": event.get("message_id"),
                "in_reply_to": event.get("in_reply_to"),
                "receipt": event.get("receipt"),
                "text": _clip(event.get("text"), _TEXT_CLIP),
            }
        )
    metrics = live_channel.last_metrics(root)

    # -- legacy task_states -------------------------------------------------
    legacy = _legacy_tasks(root, moment)

    # -- next: one ordered list of executable moves --------------------------
    next_actions: list[dict] = []
    for item in runtime_tasks:
        if not item["needs_attention"]:
            continue
        next_actions.append(
            {
                "kind": "runtime",
                "task": item["task_id"],
                "state": item["state"],
                "action": item["action"],
                "reason": item["action_reason"],
                "alive": item["alive"],
                "requires_force": item["requires_force"],
                "resumable": item["resumable"],
                "argv": item["takeover_argv"],
            }
        )
    for item in legacy:
        if not (item["stale"] or item["human_required"]):
            continue
        next_actions.append(
            {
                "kind": "task_state",
                "task": item["task"],
                "state": item["phase"],
                "action": "triage",
                "reason": (
                    f"legacy task file is {'stale' if item['stale'] else 'open'}"
                    + (f" ({item['age_hours']}h old)" if item["age_hours"] is not None else "")
                    + (" and marked human_required" if item["human_required"] else "")
                    + (f": {item['next_action']}" if item["next_action"] else "")
                ),
                "owner": item["owner"],
                "alive": False,
                "requires_force": False,
                "resumable": False,
                "argv": (
                    ["aep", "--coord-root", str(root), "coord-triage", "--agent", item["owner"]]
                    if item["owner"]
                    else None
                ),
            }
        )

    viewer_info = None
    if viewer:
        info = inbox_counts.get(viewer, {})
        feed_unread = (feed.get("unread") or {}).get("by_category") or {}
        viewer_info = {
            "agent": viewer,
            "unread_count": int(info.get("unread", 0)),
            "unreadable_count": int(info.get("unreadable", 0)),
            "oldest_unread_at": info.get("oldest_unread_at", ""),
            "unread_room_messages": int(feed_unread.get("room_message", 0)),
            "unread_feed": int((feed.get("unread") or {}).get("total", 0)),
            "unread_user_instructions": int(feed_unread.get("user_instruction", 0)),
            "unread_assistant_replies": int(feed_unread.get("assistant_reply", 0)),
            "unread_announcements": int(feed_unread.get("announcement", 0)),
        }

    unread_total = sum(int(info.get("unread", 0)) for info in inbox_counts.values())
    summary = {
        "tasks": len(runtime_tasks),
        "needs_attention": sum(1 for item in runtime_tasks if item["needs_attention"]),
        "alive_workers": sum(1 for item in runtime_tasks if item["alive"]),
        "ready_to_take_over": sum(
            1 for item in runtime_tasks
            if item["needs_attention"] and item["action"] in ("takeover", "resume", "run")
        ),
        "blocked": sum(1 for item in runtime_tasks if item["state"] == "blocked"),
        "terminal": sum(1 for item in runtime_tasks if item["state"] in TERMINAL_STATES),
        "live_agents": len(fresh_agents),
        "working_agents": sum(1 for row in rows if row.get("working")),
        "waiting_mailboxes": len(waiting),
        "unread_total": unread_total,
        "rooms": len(rooms),
        "unread_room_messages": (
            sum(int(row.get("unread") or 0) for row in rooms) if viewer else 0
        ),
        "agents": len(roster),
        "feed_events": len(feed_events),
        "unread_feed": viewer_info["unread_feed"] if viewer_info else 0,
        "legacy_open": len(legacy),
        "legacy_stale": sum(1 for item in legacy if item["stale"]),
        "legacy_human_required": sum(1 for item in legacy if item["human_required"]),
        "diagnostics": len(diagnostics),
    }

    return {
        "schema": SCHEMA,
        "at": _now_iso(moment),
        "workspace": str(workspace_path),
        "coord_root": str(root),
        "viewer": viewer_info,
        "runtime": {
            "ledger": str(ledger_path),
            "present": ledger_path.is_file(),
            "events": events_seq,
            "tasks": runtime_tasks,
            "diagnostics": diagnostics[:limit],
        },
        "legacy_tasks": legacy,
        "rooms": rooms,
        "feed": {
            "events": feed_events,
            "counts": feed["counts"],
            "unread": feed["unread"],
            "cursors": feed["cursors"],
        },
        "roster": roster,
        "live": {
            "agents": live_agents,
            "waiting": waiting,
            "event_seq": live_channel.last_seq(root),
            "recent_events": recent_events,
            "metrics": metrics,
        },
        "inbox": {
            "by_agent": inbox_counts,
            "unread_total": unread_total,
        },
        "summary": summary,
        "next": next_actions,
    }
