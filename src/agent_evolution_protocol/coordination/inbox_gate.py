"""Inbox gate: unread mail rides with the task and must be acknowledged.

The failure this module answers, observed across every mailbox in
``coordination/messages/`` (dozens of letters, almost none acknowledged): a
sender deposits a letter and assumes the receiver will read it before starting
work.  The receiver never opens the mailbox, so the letter sits unread for
weeks and the sender never learns whether anything was read.  A convention
("read coord-digest first") cannot close that loop because the agent that does
not look never sees the convention either.

So reading is not left to diligence.  Three rules make it mechanical:

1. **In-band delivery.**  Every prompt AEP sends to an agent (``aep do``, a
   dispatched ``coord-send``, a ``wake``) carries the agent's unread letters
   inline, ahead of the task text.  The mail arrives with the task; there is
   nothing to remember.
2. **Receipt from the reply, not from file presence.**  A letter is marked read
   (``acks/<agent>/<id>.json``) only when the reply itself echoes an
   ``ACK <message id>`` line for it.  No echo, no receipt; the letter stays
   unread and is injected again next time.
3. **No silent pass.**  When a dispatched task carried unread mail and the
   reply ignored it, the attempt does not verify -- ``aep do`` records a
   ``mail.ack`` evidence row with ``UNVERIFIED`` and the task is not allowed to
   become ``verified``.  The sender sees the gap in the ledger and in
   ``coord-delivery-status`` (which reads the same ``acks/`` files).

Desktop dispatch has one extra constraint: ``dispatch_gate`` refuses any order
whose text carries a second event id (``one_event_id``), and mailbox ids are
stamp ids.  The ``desktop`` rendering therefore omits raw ids and neutralises
id-like tokens in letter bodies; it tells the agent to drain via
``coord-inbox`` instead.  ``inline`` (CLI) keeps full ids because the reply is
parsed directly and never goes through the desktop gate.

Dependency-light on purpose: the CLI and the runtime both import this module,
so it must not import either of them.  ``STAMP_ID_PATTERN`` mirrors
``coordination.dispatch_gate.STAMP_ID_PATTERN`` (a test asserts they match).
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

SCHEMA = "aep-inbox-gate-v1"

#: Mirror of ``dispatch_gate.STAMP_ID_PATTERN`` (mailbox/timestamp id form).
STAMP_ID_PATTERN = r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{8}"
_STAMP_RE = re.compile(rf"^{STAMP_ID_PATTERN}$")
_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

#: One acknowledgement line in a reply.  Deliberately tolerant of markdown
#: decoration (bullets, bold, backticks, full-width colon, a pipe or dash
#: separator) because the format is produced by a model, not a parser.
_ACK_LINE = re.compile(
    r"^[\s>*\-•]*(?:[*_`]*)ACK(?:ED)?(?:NOWLEDGED)?\b[*_`]*\s*[:：]?\s*"
    r"(?:id\s*[=:]\s*)?[*_`]*(" + STAMP_ID_PATTERN + r")\b[*_`]*\s*[:：|丨\-—]?\s*(.*)$",
    re.IGNORECASE,
)
#: Fallback for "已读并 ACK <id>" mid-sentence: ACK must sit within 24 chars
#: before the id on the same line.
_ACK_INLINE = re.compile(
    r"\bACK(?:ED)?\b[^\n]{0,24}?(" + STAMP_ID_PATTERN + r")\b", re.IGNORECASE
)

#: Default caps for the inline block.  A prompt is not a mailbox dump: the
#: oldest letters come first and the rest are named by count.
DEFAULT_MAX_ITEMS = 6
DEFAULT_MAX_CHARS = 3000
ITEM_TEXT_LIMIT = 500
DISPOSITION_LIMIT = 200


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_agent(agent: str) -> str:
    name = str(agent or "").strip().lower()
    if not _AGENT_RE.match(name):
        raise ValueError(f"invalid mailbox agent name: {agent!r}")
    return name


def is_stamp_id(value: object) -> bool:
    return isinstance(value, str) and _STAMP_RE.match(value) is not None


def has_layout(root: str | os.PathLike) -> bool:
    """True when *root* looks like a coordination root (messages/ or sessions/)."""
    path = Path(root)
    return (path / "messages").is_dir() or (path / "sessions").is_dir()


def _clip(text: object, limit: int) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)].rstrip() + "…"


def _read_json(path: Path) -> dict | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Reading the mailbox
# ---------------------------------------------------------------------------


def scan(root: str | os.PathLike, agent: str) -> dict:
    """Unread and unreadable letters for one agent in one root.

    A letter is unread until ``acks/<agent>/<id>.json`` exists.  A corrupt
    letter is reported under ``unreadable`` instead of being silently dropped:
    "nothing parsed" must never look like "mailbox empty".
    """
    root_path = Path(root)
    who = normalize_agent(agent)
    folder = root_path / "messages" / who
    ack_folder = root_path / "acks" / who
    unread: list[dict] = []
    unreadable: list[dict] = []
    if not folder.is_dir():
        return {"root": str(root_path), "agent": who, "unread": unread, "unreadable": unreadable}
    for path in sorted(folder.glob("*.json")):
        message_id = path.stem
        if not is_stamp_id(message_id):
            unreadable.append({"root": str(root_path), "path": str(path),
                               "error": "file name is not a mailbox message id"})
            continue
        if (ack_folder / f"{message_id}.json").is_file():
            continue
        message = _read_json(path)
        if message is None:
            unreadable.append({"root": str(root_path), "path": str(path),
                               "error": "unreadable JSON"})
            continue
        declared = message.get("id")
        if declared is not None and str(declared) != message_id:
            unreadable.append({"root": str(root_path), "path": str(path),
                               "error": f"id mismatch: file {message_id!r} vs body {declared!r}"})
            continue
        unread.append({
            "root": str(root_path),
            "id": message_id,
            "at": str(message.get("at") or ""),
            "sender": str(message.get("sender") or ""),
            "to": str(message.get("to") or who),
            "topic": str(message.get("topic") or ""),
            "kind": str(message.get("kind") or ""),
            "text": str(message.get("text") or ""),
            "path": str(path),
        })
    unread.sort(key=lambda item: (item["at"], item["id"]))
    return {"root": str(root_path), "agent": who, "unread": unread, "unreadable": unreadable}


def collect_unread(
    roots: Iterable[str | os.PathLike],
    agent: str,
    *,
    exclude_ids: Iterable[str] = (),
) -> list[dict]:
    """Merge unread letters across *roots*, de-duplicated by message id."""
    excluded = {str(item) for item in exclude_ids}
    seen: set[str] = set()
    merged: list[dict] = []
    for root in roots:
        for item in scan(root, agent)["unread"]:
            if item["id"] in excluded or item["id"] in seen:
                continue
            seen.add(item["id"])
            merged.append(item)
    merged.sort(key=lambda item: (item["at"], item["id"]))
    return merged


def collect_unreadable(roots: Iterable[str | os.PathLike], agent: str) -> list[dict]:
    rows: list[dict] = []
    for root in roots:
        rows.extend(scan(root, agent)["unreadable"])
    return rows


# ---------------------------------------------------------------------------
# Rendering the in-band block
# ---------------------------------------------------------------------------


def _sanitize_for_desktop(text: str) -> str:
    """Strip tokens ``dispatch_gate`` would count as a second event id.

    ``dispatch_gate`` requires exactly one event id in the typed text and that
    it equals the order's.  A letter body quoting another message id (or a
    task marker) must not refuse the very order that carries the mailbox.
    """
    from .dispatch_gate import EVENT, TASK_MARKER  # local import: avoid a cycle

    cleaned = EVENT.sub("[id]", str(text or ""))
    cleaned = TASK_MARKER.sub("[AEP-task]", cleaned)
    return cleaned.replace("AEP-ACK", "ACK")


def render_block(
    items: Sequence[dict],
    *,
    agent: str,
    mode: str = "inline",
    root: str | os.PathLike | None = None,
    unreadable: int = 0,
    max_items: int = DEFAULT_MAX_ITEMS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Render the unread-mail block that precedes a task prompt.

    ``mode="inline"`` keeps full message ids and asks for ``ACK <id>`` lines in
    the reply (the CLI path parses them).  ``mode="desktop"`` omits ids and
    points the agent at ``coord-inbox --ack`` so ``dispatch_gate`` keeps seeing
    one event id in the typed text.
    """
    who = normalize_agent(agent)
    shown = list(items[: max(0, int(max_items))])
    hidden = len(items) - len(shown)
    header = f"【未读信箱】{who}：你有 {len(items)} 封未读信件，必须先读再执行任务。"
    if hidden > 0:
        header += f"（这里列出最早 {len(shown)} 封，其余 {hidden} 封见 coord-inbox）"
    lines = [header]
    if unreadable:
        lines.append(f"另有 {unreadable} 封信件无法解析（需人工核查，未计入上面数量）。")
    budget = max(0, int(max_chars))
    for position, item in enumerate(shown, 1):
        if mode == "desktop":
            head = (f"[{position}] 来自 {item.get('sender', '')} | 主题 {item.get('topic', '')}"
                    f" | 类型 {item.get('kind', '')} | 时间 {item.get('at', '')}")
            body = _clip(item.get("text"), ITEM_TEXT_LIMIT)
            block = _sanitize_for_desktop(f"{head}\n    {body}")
        else:
            head = (f"[{position}] 信件id={item['id']} | 来自 {item.get('sender', '')}"
                    f" | 主题 {item.get('topic', '')} | 类型 {item.get('kind', '')}"
                    f" | 时间 {item.get('at', '')}")
            body = _clip(item.get("text"), ITEM_TEXT_LIMIT)
            block = f"{head}\n    {body}"
        if budget and len(block) > budget:
            lines.append(f"…（余下 {len(shown) - position + 1} 封因长度限制未展开，见 coord-inbox）")
            break
        budget = max(0, budget - len(block)) if budget else 0
        lines.append(block)
    if mode == "desktop":
        root_text = str(Path(root)) if root is not None else "coordination"
        lines.append(
            "【开工前】先运行 `aep --coord-root " + root_text + " coord-inbox --agent " + who
            + " --ack` 读完全部未读并回执；未读未清零不要开始新任务。"
        )
    else:
        lines.append(
            "【回复要求】完成任务后，在最终回复末尾为本节每封未读信件各写一行："
            "`ACK <信件id> | <一句话处置>`。未逐封 ACK 的信件视为未读，本次任务不会通过验收。"
        )
    return "\n".join(lines)


def inject_into_text(
    text: str,
    *,
    roots: Iterable[str | os.PathLike],
    agent: str,
    mode: str = "inline",
    exclude_ids: Iterable[str] = (),
    max_items: int = DEFAULT_MAX_ITEMS,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> tuple[str, list[dict]]:
    """Prepend the unread-mail block to *text*; unchanged when there is none.

    Returns ``(new_text, items)``.  ``items`` is empty exactly when *text* was
    returned untouched, so callers can tell "nothing to read" from "injected".
    """
    root_list = [Path(item) for item in roots]
    items = collect_unread(root_list, agent, exclude_ids=exclude_ids)
    if not items:
        return text, []
    unreadable = len(collect_unreadable(root_list, agent))
    block = render_block(
        items, agent=agent, mode=mode, root=root_list[0] if root_list else None,
        unreadable=unreadable, max_items=max_items, max_chars=max_chars,
    )
    return block + "\n\n" + str(text or "").lstrip(), items


# ---------------------------------------------------------------------------
# Parsing acknowledgements from a reply
# ---------------------------------------------------------------------------


def parse_acks(reply: str, expected_ids: Sequence[str]) -> dict[str, str]:
    """Return ``{canonical_id: disposition}`` for ids acknowledged in *reply*.

    Matching is case-insensitive on the id so a model that lowercases the
    timestamp still counts; the canonical id from *expected_ids* is returned.
    Only ids the caller actually injected are considered -- a reply cannot
    invent an acknowledgement for a letter that was never shown.
    """
    canonical = {str(item).lower(): str(item) for item in expected_ids}
    found: dict[str, str] = {}
    body = str(reply or "")
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _ACK_LINE.match(line)
        if match is None:
            continue
        message_id = canonical.get(match.group(1).lower())
        if message_id is None or message_id in found:
            continue
        disposition = _clip(match.group(2).strip(" \t:：|丨-—*`"), DISPOSITION_LIMIT)
        found[message_id] = disposition
    if len(found) < len(canonical):
        for line in body.splitlines():
            for match in _ACK_INLINE.finditer(line):
                message_id = canonical.get(match.group(1).lower())
                if message_id is None or message_id in found:
                    continue
                tail = line[match.end():].strip(" \t:：|丨-—*`")
                found[message_id] = _clip(tail, DISPOSITION_LIMIT)
    return found


def verify_reply(reply: str, items: Sequence[dict]) -> tuple[list[str], list[str], dict[str, str]]:
    """Split injected *items* into ``(acked_ids, missing_ids, dispositions)``."""
    expected = [str(item["id"]) for item in items]
    dispositions = parse_acks(reply, expected)
    acked = [item_id for item_id in expected if item_id in dispositions]
    missing = [item_id for item_id in expected if item_id not in dispositions]
    return acked, missing, dispositions


# ---------------------------------------------------------------------------
# Writing the read receipt
# ---------------------------------------------------------------------------


def record_ack(
    root: str | os.PathLike,
    agent: str,
    message_id: str,
    *,
    via: str,
    task_id: str | None = None,
    attempt_id: str | None = None,
    reply_sha256: str | None = None,
    disposition: str = "",
    topic: str | None = None,
) -> dict:
    """Write ``acks/<agent>/<id>.json`` once; an existing receipt is kept.

    The receipt keeps the fields existing readers rely on (``id``, ``agent``,
    ``at``, ``topic``, ``batch``) and adds provenance (``via``, ``task_id``,
    ``attempt_id``, ``reply_sha256``, ``disposition``).  ``execution_proven``
    stays ``False``: an acknowledgement is not proof the work was done.
    """
    root_path = Path(root)
    who = normalize_agent(agent)
    if not is_stamp_id(message_id):
        raise ValueError(f"invalid mailbox message id: {message_id!r}")
    ack_path = root_path / "acks" / who / f"{message_id}.json"
    if ack_path.is_file():
        return {"written": False, "id": message_id, "agent": who,
                "path": str(ack_path), "reason": "already acknowledged"}
    if topic is None:
        message = _read_json(root_path / "messages" / who / f"{message_id}.json")
        topic = str((message or {}).get("topic") or "")
    payload: dict = {
        "id": message_id,
        "agent": who,
        "at": now_iso(),
        "topic": topic,
        "batch": False,
        "via": str(via),
        "execution_proven": False,
    }
    if task_id:
        payload["task_id"] = str(task_id)
    if attempt_id:
        payload["attempt_id"] = str(attempt_id)
    if reply_sha256:
        payload["reply_sha256"] = str(reply_sha256)
    if disposition:
        payload["disposition"] = str(disposition)
    _atomic_write_json(ack_path, payload)
    return {"written": True, "id": message_id, "agent": who, "path": str(ack_path)}
