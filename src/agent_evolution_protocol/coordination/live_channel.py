"""Live channel: sub-second agent-to-agent messaging beside the mailbox.

The mailbox alone is store-and-forward with no clock: a letter sits in
``messages/<agent>/`` until the receiver happens to start a task.  Measured on
2026-12-18: 12 acknowledged letters out of 274, median acknowledgement latency
**13.7 days**, 262 unread (median age 26 days).  ``aep do`` injects unread mail
only when an attempt starts and the reply is read only when it ends, so a
question asked while someone is working waits for the next task -- which may
never come.

This module adds the missing half without replacing the mailbox:

* **events** (``live/events.jsonl``): an append-only JSONL notification bus
  with a monotonic ``seq`` cursor.  Every live message still writes a real
  mailbox letter first, so ``inbox_gate``, ``delivery_audit`` and the ACK files
  keep working; the event carries the same ``message_id`` for long-polling.
* **presence** (``live/presence/<agent>.json``): a seconds-scale heartbeat that
  answers "is anyone listening right now".  This is distinct from
  ``presence.py``'s 30-minute roster: that one is for handoff eligibility,
  this one is liveness of a running listener.
* **metrics** (``live/metrics.jsonl``): one row per answered message with
  transport latency, agent latency and receipt, so "timely" is measured rather
  than claimed.

Dependency-light on purpose (standard library + ``inbox_gate``): the CLI and
``runtime/agent_server.py`` both import it.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import inbox_gate

SCHEMA = "aep-live-channel-v1"

KINDS = ("message", "reply", "note")
DEFAULT_POLL_INTERVAL = 0.1
DEFAULT_TTL_S = 15.0

#: A shared room name: same shape as an agent name, no path characters.
ROOM_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
#: ``@agent`` mention; ignores e-mail-like ``a@b`` by requiring no word char before ``@``.
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9][A-Za-z0-9_-]{0,63})")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def new_message_id() -> str:
    """A mailbox id in the same stamp form ``dispatch_gate`` recognises."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid.uuid4().hex[:8]


def live_dir(root: str | os.PathLike) -> Path:
    return Path(root) / "live"


def events_path(root: str | os.PathLike) -> Path:
    return live_dir(root) / "events.jsonl"


def metrics_path(root: str | os.PathLike) -> Path:
    return live_dir(root) / "metrics.jsonl"


def presence_dir(root: str | os.PathLike) -> Path:
    return live_dir(root) / "presence"


def _lock_path(root: str | os.PathLike) -> Path:
    return live_dir(root) / "live.lock"


@contextlib.contextmanager
def _lock(root: str | os.PathLike):
    """Cross-process exclusive lock around the live log and metrics file."""
    path = _lock_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                   encoding="utf-8")
    os.replace(tmp, path)


def _last_seq(path: Path) -> int:
    """Last ``seq`` in a JSONL file, reading only the tail; 0 when empty."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size == 0:
                return 0
            position = size
            tail = b""
            while position > 0:
                step = min(8192, position)
                position -= step
                handle.seek(position)
                tail = handle.read(step) + tail
                lines = [line for line in tail.split(b"\n") if line.strip()]
                if len(lines) >= 2 or position == 0:
                    if not lines:
                        return 0
                    try:
                        return int(json.loads(lines[-1].decode("utf-8")).get("seq", 0))
                    except (ValueError, TypeError):
                        return 0
    except OSError:
        return 0
    return 0


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def publish(
    root: str | os.PathLike,
    *,
    kind: str,
    sender: str,
    to: str,
    topic: str = "",
    text: str = "",
    message_id: str | None = None,
    in_reply_to: str | None = None,
    receipt: str | None = None,
    error: str | None = None,
    sent_at: str = "",
    sent_epoch: float | None = None,
) -> dict:
    """Append one live event and return it with its assigned ``seq``."""
    if kind not in KINDS:
        raise ValueError(f"unknown live event kind: {kind!r}; known: {', '.join(KINDS)}")
    who_from = inbox_gate.normalize_agent(sender)
    who_to = "*" if str(to) == "*" else inbox_gate.normalize_agent(to)
    path = events_path(root)
    with _lock(root):
        path.parent.mkdir(parents=True, exist_ok=True)
        seq = _last_seq(path) + 1
        record: dict = {
            "seq": seq,
            "id": f"{seq:08d}-{uuid.uuid4().hex[:8]}",
            "at": now_iso(),
            "kind": kind,
            "sender": who_from,
            "to": who_to,
            "topic": str(topic or ""),
            "text": str(text or ""),
            "message_id": str(message_id or ""),
            "in_reply_to": str(in_reply_to or ""),
            "sent_at": str(sent_at or ""),
            "sent_epoch": float(sent_epoch) if isinstance(sent_epoch, (int, float)) else None,
        }
        if receipt:
            record["receipt"] = str(receipt)
        if error:
            record["error"] = str(error)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    return record


def scan_events(root: str | os.PathLike, after_seq: int = 0) -> tuple[list[dict], int]:
    """Events with ``seq > after_seq`` plus the count of corrupt lines."""
    path = events_path(root)
    if not path.is_file():
        return [], 0
    events: list[dict] = []
    corrupt = 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return [], 1
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            seq = int(record["seq"])
        except (ValueError, KeyError, TypeError):
            corrupt += 1
            continue
        if seq > int(after_seq):
            events.append(record)
    events.sort(key=lambda item: item["seq"])
    return events, corrupt


def read_events(root: str | os.PathLike, after_seq: int = 0) -> list[dict]:
    return scan_events(root, after_seq)[0]


def last_seq(root: str | os.PathLike) -> int:
    return _last_seq(events_path(root))


def tail(root: str | os.PathLike, limit: int = 20) -> list[dict]:
    events = read_events(root, 0)
    return events[-max(1, int(limit)):]


def wait(
    root: str | os.PathLike,
    agent: str,
    *,
    after_seq: int = 0,
    timeout: float = 30.0,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    kinds: Sequence[str] | None = None,
    on_tick: Callable[[], None] | None = None,
) -> dict:
    """Long-poll for events addressed to *agent* (or broadcast ``*``).

    Returns as soon as at least one matching event exists.  ``next`` is the
    highest seq consumed across the whole log (including other agents' events),
    so a caller looping on it never re-reads what it already skipped.
    """
    who = inbox_gate.normalize_agent(agent)
    allowed = set(kinds) if kinds else None
    started = time.monotonic()
    deadline = started + max(0.0, float(timeout))
    cursor = int(after_seq)
    corrupt = 0
    while True:
        if on_tick is not None:
            on_tick()
        events, seen_corrupt = scan_events(root, cursor)
        corrupt = max(corrupt, seen_corrupt)
        if events:
            cursor = max(cursor, max(item["seq"] for item in events))
        relevant = [
            item for item in events
            if item.get("to") in (who, "*") and (allowed is None or item.get("kind") in allowed)
        ]
        if relevant:
            return {"events": relevant, "next": cursor,
                    "waited_s": round(time.monotonic() - started, 3),
                    "timed_out": False, "corrupt": corrupt}
        now = time.monotonic()
        if now >= deadline:
            return {"events": [], "next": cursor,
                    "waited_s": round(now - started, 3),
                    "timed_out": True, "corrupt": corrupt}
        time.sleep(min(max(0.01, float(poll_interval)), deadline - now))


def wait_for_reply(
    root: str | os.PathLike,
    agent: str,
    *,
    in_reply_to: str,
    after_seq: int = 0,
    timeout: float = 60.0,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
) -> dict:
    """Long-poll for a ``reply`` event addressed to *agent* answering *in_reply_to*."""
    who = inbox_gate.normalize_agent(agent)
    started = time.monotonic()
    deadline = started + max(0.0, float(timeout))
    cursor = int(after_seq)
    corrupt = 0
    while True:
        events, seen_corrupt = scan_events(root, cursor)
        corrupt = max(corrupt, seen_corrupt)
        if events:
            cursor = max(cursor, max(item["seq"] for item in events))
        for item in events:
            if (item.get("kind") == "reply" and item.get("to") == who
                    and item.get("in_reply_to") == str(in_reply_to)):
                return {"reply": item, "next": cursor,
                        "waited_s": round(time.monotonic() - started, 3),
                        "timed_out": False, "corrupt": corrupt}
        now = time.monotonic()
        if now >= deadline:
            return {"reply": None, "next": cursor,
                    "waited_s": round(now - started, 3),
                    "timed_out": True, "corrupt": corrupt}
        time.sleep(min(max(0.01, float(poll_interval)), deadline - now))


def publish_message(root: str | os.PathLike, message: dict) -> dict:
    """Publish a mailbox letter as a live ``message`` event."""
    return publish(
        root,
        kind="message",
        sender=str(message.get("sender") or ""),
        to=str(message.get("to") or ""),
        topic=str(message.get("topic") or ""),
        text=str(message.get("text") or ""),
        message_id=str(message.get("id") or ""),
        in_reply_to=message.get("in_reply_to"),
        sent_at=str(message.get("at") or ""),
        sent_epoch=time.time(),
    )


# ---------------------------------------------------------------------------
# Mailbox writes (the durable record behind every live message)
# ---------------------------------------------------------------------------


def write_message(
    root: str | os.PathLike,
    *,
    sender: str,
    receiver: str,
    topic: str,
    kind: str,
    text: str,
    in_reply_to: str | None = None,
) -> dict:
    """Write a mailbox letter and return it (no live event; callers publish)."""
    who_from = inbox_gate.normalize_agent(sender)
    who_to = inbox_gate.normalize_agent(receiver)
    message_id = new_message_id()
    message: dict = {
        "id": message_id,
        "at": now_iso(),
        "sender": who_from,
        "to": who_to,
        "topic": str(topic or ""),
        "kind": str(kind or "update"),
        "text": str(text or ""),
    }
    if in_reply_to:
        message["in_reply_to"] = str(in_reply_to)
    _atomic_write_json(Path(root) / "messages" / who_to / f"{message_id}.json", message)
    return message


# ---------------------------------------------------------------------------
# Rooms: shared group chat beside the point-to-point mailbox
# ---------------------------------------------------------------------------

#: Group chat is a *communication* surface: a room message is not a mailbox
#: letter, does not wake ``coord-live wait`` and is not an ACK.  Rooms answer
#: "what did the team discuss" (one shared log every agent can read, with
#: ``@agent`` mentions and a per-agent read cursor); the ledger + ``aep do``
#: remain the authority for "who owns the task and what was verified".


def normalize_room(name: object) -> str:
    """Validate a room name (same shape as an agent name, no path chars)."""
    room = str(name or "").strip().lower()
    if not ROOM_NAME_RE.match(room):
        raise ValueError(
            f"invalid room name {name!r}; use lowercase letters, digits, '_' or '-' "
            "(1-64 chars, starting with a letter or digit)"
        )
    return room


def parse_mentions(text: object) -> list[str]:
    """Agent names mentioned as ``@name`` in *text* (order kept, de-duplicated)."""
    seen: list[str] = []
    for match in _MENTION_RE.finditer(str(text or "")):
        name = match.group(1).lower()
        if name not in seen:
            seen.append(name)
    return seen


def room_dir(root: str | os.PathLike) -> Path:
    return live_dir(root) / "rooms"


def room_path(root: str | os.PathLike, room: str) -> Path:
    return room_dir(root) / f"{normalize_room(room)}.jsonl"


def room_reads_path(root: str | os.PathLike, room: str) -> Path:
    return room_dir(root) / f"{normalize_room(room)}.reads.json"


def post_room(
    root: str | os.PathLike,
    room: str,
    *,
    sender: str,
    text: str,
    reply_to: str | None = None,
) -> dict:
    """Append one message to a shared room and return it with its room-local ``seq``."""
    name = normalize_room(room)
    who = inbox_gate.normalize_agent(sender)
    body = str(text or "")
    if not body.strip():
        raise ValueError("room message body is empty")
    path = room_path(root, name)
    with _lock(root):
        path.parent.mkdir(parents=True, exist_ok=True)
        seq = _last_seq(path) + 1
        record: dict = {
            "seq": seq,
            "id": f"{name}-{seq:08d}-{uuid.uuid4().hex[:8]}",
            "at": now_iso(),
            "room": name,
            "sender": who,
            "text": body,
            "mentions": parse_mentions(body),
        }
        if reply_to:
            record["reply_to"] = str(reply_to)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    return record


def scan_room(root: str | os.PathLike, room: str, after_seq: int = 0) -> tuple[list[dict], int]:
    """Room messages with ``seq > after_seq`` plus the count of corrupt lines."""
    path = room_path(root, room)
    if not path.is_file():
        return [], 0
    messages: list[dict] = []
    corrupt = 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return [], 1
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            seq = int(record["seq"])
        except (ValueError, KeyError, TypeError):
            corrupt += 1
            continue
        if seq > int(after_seq):
            messages.append(record)
    messages.sort(key=lambda item: item["seq"])
    return messages, corrupt


def read_room(root: str | os.PathLike, room: str, after_seq: int = 0) -> list[dict]:
    return scan_room(root, room, after_seq)[0]


def room_last_seq(root: str | os.PathLike, room: str) -> int:
    return _last_seq(room_path(root, room))


def room_cursor(root: str | os.PathLike, room: str, agent: str) -> int:
    """How far *agent* has read in *room* (0 when it never acknowledged)."""
    who = inbox_gate.normalize_agent(agent)
    try:
        data = json.loads(room_reads_path(root, room).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    readers = data.get("readers")
    if not isinstance(readers, dict):
        return 0
    entry = readers.get(who)
    if not isinstance(entry, dict):
        return 0
    try:
        return int(entry.get("seq", 0))
    except (TypeError, ValueError):
        return 0


def room_ack(
    root: str | os.PathLike,
    room: str,
    agent: str,
    *,
    upto: int | None = None,
) -> dict:
    """Advance *agent*'s read cursor in *room* (never moves backwards)."""
    name = normalize_room(room)
    who = inbox_gate.normalize_agent(agent)
    with _lock(root):
        last = _last_seq(room_path(root, name))
        target = last if upto is None else max(0, int(upto))
        if target > last:
            target = last
        path = room_reads_path(root, name)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        readers = data.get("readers")
        if not isinstance(readers, dict):
            readers = {}
        try:
            previous = int((readers.get(who) or {}).get("seq", 0))
        except (TypeError, ValueError, AttributeError):
            previous = 0
        seq = max(previous, target)
        readers[who] = {"seq": seq, "at": now_iso()}
        data = {"room": name, "readers": readers}
        _atomic_write_json(path, data)
    return {"room": name, "agent": who, "read_seq": seq, "previous_seq": previous, "last_seq": last}


def room_overview(root: str | os.PathLike, *, viewer: str | None = None) -> list[dict]:
    """One summary row per room, newest activity first (read-only)."""
    folder = room_dir(root)
    if not folder.is_dir():
        return []
    who = inbox_gate.normalize_agent(viewer) if viewer else None
    rows: list[dict] = []
    for path in sorted(folder.glob("*.jsonl")):
        name = path.stem
        if not ROOM_NAME_RE.match(name):
            continue
        messages, corrupt = scan_room(root, name, 0)
        last = messages[-1] if messages else None
        cursor = room_cursor(root, name, who) if who else 0
        unread = sum(1 for item in messages if int(item.get("seq", 0)) > cursor)
        rows.append(
            {
                "room": name,
                "messages": len(messages),
                "last_seq": int(last.get("seq", 0)) if last else 0,
                "last_at": last.get("at") if last else "",
                "last_sender": last.get("sender") if last else "",
                "last_text": (last.get("text") if last else "") or "",
                "last_mentions": list(last.get("mentions") or []) if last else [],
                "corrupt_lines": corrupt,
                "read_seq": cursor if who else None,
                "unread": unread if who else None,
            }
        )
    rows.sort(key=lambda item: (item["last_seq"], item["room"]), reverse=True)
    return rows


# ---------------------------------------------------------------------------
# Presence heartbeat and metrics
# ---------------------------------------------------------------------------


def heartbeat(
    root: str | os.PathLike,
    agent: str,
    *,
    state: str = "serving",
    adapter: str = "",
    task: str = "",
    attempt_id: str = "",
    ttl_s: float = DEFAULT_TTL_S,
    pid: int | None = None,
) -> dict:
    """Write a presence heartbeat for *agent* (seconds-scale liveness).

    ``state`` is ``serving`` for a ``coord-live serve`` listener and
    ``working`` for an ``aep do`` attempt in flight; ``attempt_id`` lets a
    takeover check tell whether the heartbeat belongs to the attempt it is
    about to close.
    """
    who = inbox_gate.normalize_agent(agent)
    now = time.time()
    record = {
        "agent": who,
        "state": str(state),
        "at": now_iso(),
        "epoch": now,
        "ttl_s": float(ttl_s),
        "pid": os.getpid() if pid is None else int(pid),
        "adapter": str(adapter or ""),
        "task": str(task or ""),
        "attempt_id": str(attempt_id or ""),
    }
    _atomic_write_json(presence_dir(root) / f"{who}.json", record)
    return record


def clear_presence(root: str | os.PathLike, agent: str, *, attempt_id: str | None = None) -> bool:
    """Mark *agent* offline (keeps the last adapter/task for the record).

    When *attempt_id* is given, only clear a row that still belongs to that
    attempt: a finishing driver must not erase the heartbeat of the attempt
    that fenced and replaced it.  Returns whether the row was cleared.
    """
    who = inbox_gate.normalize_agent(agent)
    path = presence_dir(root) / f"{who}.json"
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(row, dict):
            row = {}
    except (OSError, ValueError):
        row = {}
    if attempt_id is not None and row.get("attempt_id") not in ("", None, attempt_id):
        return False
    row.update({"agent": who, "state": "offline", "at": now_iso(), "epoch": time.time()})
    _atomic_write_json(path, row)
    return True


def _effective(row: dict, now: float | None = None) -> dict:
    moment = time.time() if now is None else float(now)
    epoch = row.get("epoch")
    try:
        age = max(0.0, moment - float(epoch))
    except (TypeError, ValueError):
        age = None
    ttl = row.get("ttl_s")
    try:
        ttl_value = float(ttl)
    except (TypeError, ValueError):
        ttl_value = DEFAULT_TTL_S
    within_ttl = age is not None and age <= ttl_value
    serving = row.get("state") == "serving" and within_ttl
    working = row.get("state") == "working" and within_ttl
    return {
        **row,
        "age_s": None if age is None else round(age, 3),
        # ``fresh`` stays "a live listener is answering asks"; ``working`` is an
        # attempt in flight (not necessarily reading the live channel).
        "fresh": bool(serving),
        "serving": bool(serving),
        "working": bool(working),
        "alive": bool(serving or working),
    }


def presence_of(root: str | os.PathLike, agent: str, *, now: float | None = None) -> dict | None:
    who = inbox_gate.normalize_agent(agent)
    path = presence_dir(root) / f"{who}.json"
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict):
        return None
    return _effective(row, now)


def presence_rows(root: str | os.PathLike, *, now: float | None = None) -> list[dict]:
    folder = presence_dir(root)
    if not folder.is_dir():
        return []
    rows: list[dict] = []
    for path in sorted(folder.glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        agent = row.get("agent") or path.stem
        try:
            inbox_gate.normalize_agent(str(agent))
        except ValueError:
            continue
        rows.append(_effective({**row, "agent": str(agent)}, now))
    rows.sort(key=lambda item: item["agent"])
    return rows


def record_metric(root: str | os.PathLike, record: dict) -> None:
    path = metrics_path(root)
    payload = {"at": now_iso(), **record}
    with _lock(root):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def last_metrics(root: str | os.PathLike) -> dict[str, dict]:
    """The most recent metric row per agent."""
    path = metrics_path(root)
    if not path.is_file():
        return {}
    latest: dict[str, dict] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return {}
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("agent"):
            latest[str(row["agent"])] = row
    return latest


def wait_result_events_for(result: dict, agent: str) -> list[dict]:
    """Helper for callers filtering a wait result by recipient."""
    who = inbox_gate.normalize_agent(agent)
    return [item for item in result.get("events", []) if item.get("to") in (who, "*")]


def _iter_agents(root: str | os.PathLike) -> Iterable[str]:
    folder = Path(root) / "messages"
    if not folder.is_dir():
        return []
    return sorted(path.name for path in folder.iterdir() if path.is_dir())
