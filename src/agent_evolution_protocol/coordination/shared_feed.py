"""Shared feed: one transparent stream of user instructions, model replies,
announcements, progress and room messages, with per-agent read cursors.

The facts already existed, but on two disconnected surfaces:

* ``private_conversations/events/*.json`` -- the journal written by
  ``coord-chat-publish`` (``actor=user`` = user instruction, ``actor=assistant``
  = model reply), ``legion_announce`` (announcements), ``team_dispatch``,
  ``presence`` and hooks.  Cursor: ``private_conversations/cursors/<agent>.json``.
* ``live/rooms/<room>.jsonl`` -- the shared group chat written by
  ``coord-live room``.  Cursor: ``live/rooms/<room>.reads.json``.

Neither surface alone let an arriving agent answer "what did the user ask, what
did the models answer, what was announced, what is being discussed" in one
place, and ``coord-situation`` showed rooms but not the journal.  This module
merges both into one read-only feed (``read_feed``), advances both cursors with
one acknowledgement (``ack_feed``), discovers every agent that left a trace in
the coordination zone (``discover_agents``), and records a migration enrollment
plus one shared announcement (``migrate``).

Read-only by default; ``--ack`` / ``apply=True`` are the only write paths --
the same "read-only by default, explicit opt-in writes" rule the rest of the
CLI follows.  No operation here wakes an agent, sends mail or fabricates a
read receipt.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import uuid

from ..isotime import parse_iso_or_none
from . import conversation_journal, inbox_gate, live_channel

SCHEMA = "aep-shared-feed-v1"
ENROLLMENT_SCHEMA = "aep-enrollment-v1"
MIGRATE_SCHEMA = "aep-migrate-v1"

#: The room every shared announcement lands in (see legion_announce.py).
SHARED_ROOM = "agent-legion"

#: Journal actor names that are roles, not agents.
RESERVED_ACTORS = frozenset({"user", "assistant", "presence", "presence-roster", "system", "all"})

#: Presence-proxy identities relay desktop presence for an agent; they are not
#: agents and must not appear as ones in the roster.
PROXY_PREFIX = "proxy-"

#: Categories of a feed event, in the order they are reported.
CATEGORIES = (
    "user_instruction",
    "assistant_reply",
    "announcement",
    "agent_result",
    "status",
    "ack",
    "room_message",
)

DEFAULT_MIGRATION_NOTICE = (
    "【共享信息流迁移】协作区已接入统一战况与共享信息流，所有 Agent 可随时看到进度并接替开发。\n"
    "\n"
    "每个 Agent 开工前运行：\n"
    "- aep --coord-root {root} coord-situation --agent <name>   "
    "# 战况板：任务/心跳/未读信件/房间/共享信息流；未结任务附可执行的 aep do 接手命令\n"
    "- aep --coord-root {root} coord-feed --agent <name> --ack  "
    "# 共享信息流：用户指令、模型回复、通报、房间消息统一读取并推进游标\n"
    "\n"
    "规则：未读信件先 `coord-inbox --ack`；需要当场答复用 `coord-live ask`；公开讨论用 `coord-live room`；"
    "活着的工作者受保护，接手需 `--force-takeover`。房间/信息流发言不等于 ACK 或验收，结论必须回写账本/任务。"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _agent(name: object) -> str:
    text = str(name or "").strip().lower()
    if not conversation_journal.SAFE_AGENT.fullmatch(text):
        raise ValueError(f"invalid agent name: {name!r}")
    return text


def classify_journal(event: dict) -> dict:
    """Map one journal event to ``{category, role}``.

    ``user``/``assistant`` are roles; every other actor is an agent.  The
    classification is total on purpose: an unknown kind still shows up as an
    announcement instead of disappearing from the feed.
    """
    actor = str(event.get("actor") or "")
    kind = str(event.get("kind") or "")
    if actor == "user":
        return {"category": "user_instruction", "role": "user"}
    if actor == "assistant":
        return {"category": "assistant_reply", "role": "assistant"}
    if kind == "message":
        return {"category": "announcement", "role": "agent"}
    if kind == "result":
        return {"category": "agent_result", "role": "agent"}
    if kind in ("status", "ack"):
        return {"category": kind, "role": "agent"}
    return {"category": "announcement", "role": "agent"}


def _journal_item(event: dict, cursor_id: str | None) -> dict:
    classified = classify_journal(event)
    item = {
        "stream": "journal",
        "id": event.get("id"),
        "at": event.get("recorded_at"),
        "room": event.get("room"),
        "category": classified["category"],
        "role": classified["role"],
        "actor": event.get("actor"),
        "source": event.get("source"),
        "kind": event.get("kind"),
        "text": event.get("text") or "",
    }
    if cursor_id is not None:
        item["unread"] = bool(str(event.get("id") or "") > cursor_id)
    raw_hook = event.get("raw_hook")
    if isinstance(raw_hook, dict) and raw_hook:
        item["raw_hook"] = raw_hook
        hint = raw_hook.get("resume_hint")
        if isinstance(hint, dict):
            item["resume_hint"] = hint
    return item


def _room_item(record: dict, cursor_seq: int | None) -> dict:
    item = {
        "stream": "room",
        "id": record.get("id"),
        "seq": int(record.get("seq") or 0),
        "at": record.get("at"),
        "room": record.get("room"),
        "category": "room_message",
        "role": "agent",
        "actor": record.get("sender"),
        "source": record.get("sender"),
        "kind": "message",
        "text": record.get("text") or "",
        "mentions": list(record.get("mentions") or []),
    }
    if cursor_seq is not None:
        item["unread"] = int(record.get("seq") or 0) > cursor_seq
    return item


def _order_key(item: dict) -> tuple:
    moment = parse_iso_or_none(str(item.get("at") or ""), assume_utc=True)
    stamp = moment.timestamp() if moment is not None else 0.0
    return (
        stamp,
        0 if item.get("stream") == "journal" else 1,
        int(item.get("seq") or 0),
        str(item.get("id") or ""),
    )


def _load_journal(root: Path) -> list[dict]:
    folder = conversation_journal.archive_root(root) / "events"
    if not folder.is_dir():
        return []
    events: list[dict] = []
    for path in sorted(folder.glob("*.json")):
        if not conversation_journal.SAFE_EVENT.fullmatch(path.stem):
            continue
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(item, dict):
            events.append(item)
    events.sort(key=lambda event: str(event.get("id") or ""))
    return events


def _load_rooms(root: Path) -> dict[str, list[dict]]:
    folder = live_channel.room_dir(root)
    if not folder.is_dir():
        return {}
    rooms: dict[str, list[dict]] = {}
    for path in sorted(folder.glob("*.jsonl")):
        name = path.stem
        if not live_channel.ROOM_NAME_RE.match(name):
            continue
        messages, _ = live_channel.scan_room(root, name, 0)
        rooms[name] = messages
    return rooms


def _load_sources(root: Path, *, include_rooms: bool = True) -> tuple[list[dict], dict[str, list[dict]]]:
    return _load_journal(root), (_load_rooms(root) if include_rooms else {})


def read_feed(
    root: str | os.PathLike,
    *,
    viewer: str | None = None,
    limit: int = 50,
    categories: list[str] | tuple[str, ...] | None = None,
    room: str | None = None,
    include_rooms: bool = True,
) -> dict:
    """Merge the journal and live rooms into one feed (read-only).

    ``events`` holds the newest ``limit`` matching rows in chronological order.
    ``counts`` and ``unread`` are computed over the whole merged set, not only
    the returned window, so a filtered view never hides unread totals.
    """
    root = Path(root)
    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError("limit must be an integer between 1 and 500") from exc
    if not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    who = _agent(viewer) if viewer else None
    selected: set[str] | None = None
    if categories:
        selected = {str(item).strip().lower() for item in categories if str(item).strip()}
        if selected:
            unknown = selected - set(CATEGORIES)
            if unknown:
                raise ValueError("unknown category: " + ", ".join(sorted(unknown)))
        else:
            selected = None
    room_filter = str(room).strip().lower() if room else None
    if room_filter is not None and not live_channel.ROOM_NAME_RE.match(room_filter):
        raise ValueError(f"invalid room name {room!r}")

    journal, rooms = _load_sources(root, include_rooms=include_rooms)
    journal_cursor = conversation_journal.cursor_for(root, who) if who else None
    room_cursors = (
        {name: live_channel.room_cursor(root, name, who) for name in rooms}
        if who
        else None
    )

    merged: list[dict] = []
    for event in journal:
        merged.append(_journal_item(event, journal_cursor))
    for name, messages in rooms.items():
        cursor = room_cursors[name] if room_cursors is not None else None
        for record in messages:
            merged.append(_room_item(record, cursor))
    merged.sort(key=_order_key)

    by_category = {category: 0 for category in CATEGORIES}
    for item in merged:
        by_category[item["category"]] += 1
    unread = None
    if who is not None:
        unread_by = {category: 0 for category in CATEGORIES}
        for item in merged:
            if item.get("unread"):
                unread_by[item["category"]] += 1
        unread = {"total": sum(unread_by.values()), "by_category": unread_by}

    filtered = merged
    if selected is not None:
        filtered = [item for item in filtered if item["category"] in selected]
    if room_filter is not None:
        filtered = [
            item for item in filtered
            if str(item.get("room") or "").lower() == room_filter
        ]
    events = filtered[-limit:]

    return {
        "schema": SCHEMA,
        "at": _now(),
        "coord_root": str(root),
        "viewer": who,
        "filters": {
            "categories": sorted(selected) if selected else None,
            "room": room_filter,
            "include_rooms": bool(include_rooms),
        },
        "limit": limit,
        "events": events,
        "counts": {
            "total": len(merged),
            "by_category": by_category,
            "returned": len(events),
        },
        "unread": unread,
        "cursors": (
            {"journal": journal_cursor, "rooms": room_cursors}
            if who is not None
            else None
        ),
    }


def ack_feed(
    root: str | os.PathLike,
    *,
    agent: str,
    journal_through: str | None = None,
    room_through: dict[str, int] | None = None,
) -> dict:
    """Advance the agent's journal cursor and room cursors (never backwards)."""
    who = _agent(agent)
    root = Path(root)
    journal_receipt = None
    if journal_through:
        current = conversation_journal.cursor_for(root, who)
        if current and str(journal_through) <= current:
            journal_receipt = {
                "agent": who,
                "through": current,
                "advanced": False,
                "note": "cursor already at or ahead of this event",
            }
        else:
            payload = conversation_journal.acknowledge(
                root, agent=who, through=str(journal_through)
            )
            journal_receipt = {**payload, "advanced": True}
    room_receipts = []
    for room, seq in sorted((room_through or {}).items()):
        receipt = live_channel.room_ack(root, room, who, upto=int(seq))
        receipt["advanced"] = receipt["read_seq"] > receipt["previous_seq"]
        room_receipts.append(receipt)
    return {"agent": who, "journal": journal_receipt, "rooms": room_receipts}


def ack_from_feed(root: str | os.PathLike, agent: str, feed: dict) -> dict:
    """Acknowledge through the newest journal event and per-room seq in *feed*."""
    events = list(feed.get("events") or [])
    journal_ids = [
        str(item.get("id"))
        for item in events
        if item.get("stream") == "journal" and item.get("id")
    ]
    room_through: dict[str, int] = {}
    for item in events:
        if item.get("stream") != "room" or not item.get("room"):
            continue
        name = str(item["room"])
        room_through[name] = max(room_through.get(name, 0), int(item.get("seq") or 0))
    through = max(journal_ids) if journal_ids else None
    return ack_feed(root, agent=agent, journal_through=through, room_through=room_through)


def discover_agents(root: str | os.PathLike) -> dict[str, list[str]]:
    """Every agent that left a trace in the coordination zone, with its sources."""
    root = Path(root)
    found: dict[str, set[str]] = {}

    def add(name: object, source: str) -> None:
        text = str(name or "").strip().lower()
        if not text or text in RESERVED_ACTORS or text.startswith(PROXY_PREFIX):
            return
        if not conversation_journal.SAFE_AGENT.fullmatch(text):
            return
        found.setdefault(text, set()).add(source)

    sessions = root / "sessions"
    if sessions.is_dir():
        for path in sorted(sessions.glob("*.json")):
            add(path.stem, "session")

    messages = root / "messages"
    if messages.is_dir():
        for path in sorted(messages.iterdir()):
            if path.is_dir():
                add(path.name, "mailbox")

    task_states = root / "task_states"
    if task_states.is_dir():
        for path in sorted(task_states.glob("*.json")):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(item, dict):
                add(item.get("owner"), "task_state")

    claims = root / "claims"
    if claims.is_dir():
        for path in sorted(claims.glob("*/owner.json")):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(item, dict):
                add(item.get("agent"), "claim")

    legacy_presence = root / "presence" / "agents"
    if legacy_presence.is_dir():
        for path in sorted(legacy_presence.glob("*.json")):
            if not path.stem.startswith(PROXY_PREFIX):
                add(path.stem, "presence")

    for event in _load_journal(root):
        add(event.get("source"), "journal")
        add(event.get("actor"), "journal")

    for row in live_channel.presence_rows(root):
        add(row.get("agent"), "live")

    for name, messages in _load_rooms(root).items():
        for record in messages:
            add(record.get("sender"), "room")

    return {name: sorted(sources) for name, sources in sorted(found.items())}


def roster(root: str | os.PathLike) -> list[dict]:
    """Per-agent visibility summary: sources, unread counts and ready commands."""
    root = Path(root)
    discovered = discover_agents(root)
    journal, rooms = _load_sources(root)
    rows: list[dict] = []
    for name, sources in discovered.items():
        cursor = conversation_journal.cursor_for(root, name)
        journal_unread = sum(
            1 for event in journal if str(event.get("id") or "") > cursor
        )
        room_unread = 0
        for room_name, messages in rooms.items():
            room_cursor = live_channel.room_cursor(root, room_name, name)
            room_unread += sum(
                1 for record in messages if int(record.get("seq") or 0) > room_cursor
            )
        mail_unread = 0
        if (root / "messages" / name).is_dir():
            try:
                mail_unread = len(inbox_gate.scan(root, name)["unread"])
            except (OSError, ValueError):
                mail_unread = 0
        presence_row = live_channel.presence_of(root, name)
        presence_state = presence_row["state"] if presence_row else "unknown"
        if presence_row is None:
            legacy_path = root / "presence" / "agents" / f"{name}.json"
            if legacy_path.is_file():
                try:
                    legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    legacy = None
                if isinstance(legacy, dict) and legacy.get("state"):
                    presence_state = str(legacy["state"])
        rows.append(
            {
                "agent": name,
                "sources": sources,
                "has_session": (root / "sessions" / f"{name}.json").is_file(),
                "has_mailbox": (root / "messages" / name).is_dir(),
                "unread_mail": mail_unread,
                "unread_journal": journal_unread,
                "unread_rooms": room_unread,
                "unread_feed": journal_unread + room_unread,
                "presence": presence_state,
                "alive": bool(presence_row and presence_row.get("alive")),
                "situation_command": f"aep --coord-root {root} coord-situation --agent {name}",
                "feed_command": f"aep --coord-root {root} coord-feed --agent {name}",
            }
        )
    rows.sort(key=lambda row: (-row["unread_feed"], row["agent"]))
    return rows


def enrollment_path(root: str | os.PathLike) -> Path:
    return Path(root) / "shared" / "enrollment.json"


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def migrate(
    root: str | os.PathLike,
    *,
    apply: bool = False,
    text: str | None = None,
    source: str = "workbuddyai",
    workspace: str | os.PathLike | None = None,
    roles_scaffold: bool = False,
    commander: str | None = None,
) -> dict:
    """Enroll every discovered agent on the shared board (dry run by default).

    ``apply=True`` performs two writes: one announcement event in the shared
    ``agent-legion`` timeline and ``shared/enrollment.json``.  With
    ``roles_scaffold=True`` it also writes a default ``shared/roles.json``
    when that file does not exist yet (never overwriting an existing role
    table).  It never sends mail, wakes an agent or fabricates read receipts.
    """
    root = Path(root)
    signer = _agent(source)
    notice = None
    if text is not None:
        notice = str(text).strip()
        if not notice:
            raise ValueError("migration notice text is empty")
    agents = roster(root)
    summary = {
        "agents": len(agents),
        "with_session": sum(1 for row in agents if row["has_session"]),
        "with_mailbox": sum(1 for row in agents if row["has_mailbox"]),
        "live": sum(1 for row in agents if row["alive"]),
        "unread_mail": sum(row["unread_mail"] for row in agents),
        "unread_feed": sum(row["unread_feed"] for row in agents),
    }
    report = {
        "schema": MIGRATE_SCHEMA,
        "coord_root": str(root),
        "applied": False,
        "verdict": "DRY_RUN",
        "shared_room": SHARED_ROOM,
        "source": signer,
        "agents": agents,
        "summary": summary,
        "writes_performed": 0,
        "announcement": None,
        "enrollment_path": None,
        "roles_scaffold": bool(roles_scaffold),
        "roles_path": None,
        "roles_created": False,
        "next": [
            f"aep --coord-root {root} coord-situation --agent <agent>",
            f"aep --coord-root {root} coord-feed --agent <agent> --ack",
        ],
        "note": (
            "DRY_RUN performs no writes; pass --apply to write shared/enrollment.json "
            "and publish one announcement into the shared agent-legion timeline."
        ),
    }
    if not apply:
        return report
    body = notice or DEFAULT_MIGRATION_NOTICE.format(root=root)
    event = conversation_journal.append_event(
        root,
        room=SHARED_ROOM,
        actor=signer,
        source=signer,
        kind="message",
        text=body,
    )
    path = enrollment_path(root)
    payload = {
        "schema": ENROLLMENT_SCHEMA,
        "enrolled_at": _now(),
        "coord_root": str(root),
        "workspace": str(Path(workspace).resolve()) if workspace else None,
        "shared_room": SHARED_ROOM,
        "source": signer,
        "agents": [row["agent"] for row in agents],
        "agent_sources": {row["agent"]: row["sources"] for row in agents},
        "announcement_event_id": event["id"],
    }
    _atomic_write_json(path, payload)
    writes = 2
    roles_result = None
    if roles_scaffold:
        from . import roles_scaffold as roles_module

        roles_result = roles_module.ensure_scaffold(
            root, agents=[row["agent"] for row in agents],
            commander=commander if commander is not None else signer)
        if roles_result.get("created"):
            writes += 1
    report.update(
        applied=True,
        verdict="ENROLLED",
        writes_performed=writes,
        announcement={
            "event_id": event["id"],
            "room": SHARED_ROOM,
            "at": event["recorded_at"],
            "source": signer,
        },
        enrollment_path=str(path),
        roles_path=(roles_result or {}).get("path"),
        roles_created=bool((roles_result or {}).get("created")),
        note=(
            "ENROLLED records the roster and publishes one announcement; it does not "
            "send mail, wake agents or fabricate read receipts."
        ),
    )
    return report
