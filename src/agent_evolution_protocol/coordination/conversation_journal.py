"""Workspace-local, append-only conversation archive.

Only an explicitly connected hook or a manual publisher can provide content.
No client is scraped and no agent is woken by this module.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from .workspace_identity import validate_workspace_id


SAFE_AGENT = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
SAFE_EVENT = re.compile(r"^[0-9]{8}T[0-9]{12}Z-[0-9a-f]{12}$")


def archive_root(coord_root: Path) -> Path:
    return Path(coord_root) / "private_conversations"


def append_event(coord_root: Path, *, room: str, actor: str, source: str, kind: str,
                 text: str, session_id: str = "", cwd: str = "", raw_hook: dict | None = None,
                 workspace_id: str | None = None, event_id: str | None = None) -> dict:
    if workspace_id is not None:
        validate_workspace_id(workspace_id)
    root = archive_root(coord_root)
    events = root / "events"
    events.mkdir(parents=True, exist_ok=True)
    if event_id is not None:
        if not SAFE_EVENT.fullmatch(event_id):
            raise ValueError("invalid event_id")
        existing = events / f"{event_id}.json"
        if existing.is_file():
            # Explicit event ids are idempotent: a retried commit reuses the
            # already appended announcement instead of duplicating it.
            return json.loads(existing.read_text(encoding="utf-8"))
    else:
        event_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:12]
    event = {
        "id": event_id, "recorded_at": datetime.now(timezone.utc).isoformat(),
        "room": room, "actor": actor, "source": source, "kind": kind,
        "text": text, "session_id": session_id, "cwd": cwd,
        "visibility": "workspace", "raw_hook": raw_hook,
    }
    if workspace_id is not None:
        event["workspace_id"] = workspace_id
    path = events / f"{event_id}.json"
    temporary = events / f"{event_id}.{uuid4().hex}.tmp"
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(event, handle, ensure_ascii=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return event


def cursor_for(coord_root: Path, agent: str) -> str:
    if not SAFE_AGENT.fullmatch(agent):
        raise ValueError("invalid agent")
    path = archive_root(coord_root) / "cursors" / f"{agent}.json"
    if not path.exists():
        return ""
    data = json.loads(path.read_text(encoding="utf-8"))
    value = str(data.get("through", ""))
    return value if SAFE_EVENT.fullmatch(value) else ""


def read_events(coord_root: Path, *, after: str = "", limit: int = 50,
                include_raw: bool = False, latest: bool = False) -> list[dict]:
    if after and not SAFE_EVENT.fullmatch(after):
        raise ValueError("invalid cursor")
    if not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    if latest and after:
        raise ValueError("latest cannot be combined with after")
    folder = archive_root(coord_root) / "events"
    if not folder.exists():
        return []
    paths = [path for path in sorted(folder.glob("*.json")) if SAFE_EVENT.fullmatch(path.stem)]
    paths = paths[-limit:] if latest else [path for path in paths if path.stem > after][:limit]
    result = []
    for path in paths:
        item = json.loads(path.read_text(encoding="utf-8"))
        if not include_raw:
            item.pop("raw_hook", None)
        result.append(item)
    return result


def acknowledge(coord_root: Path, *, agent: str, through: str) -> dict:
    if not SAFE_AGENT.fullmatch(agent) or not SAFE_EVENT.fullmatch(through):
        raise ValueError("invalid agent or event ID")
    root = archive_root(coord_root)
    if not (root / "events" / f"{through}.json").is_file():
        raise ValueError("unknown event ID")
    path = root / "cursors" / f"{agent}.json"
    from . import state_store
    with state_store.state_lock(coord_root, "state"):
        current = cursor_for(coord_root, agent)
        if current and through < current:
            raise ValueError("cursor cannot move backwards")
        payload = {"agent": agent, "through": through, "acknowledged_at": datetime.now(timezone.utc).isoformat()}
        state_store.write_json_state(path, payload, root=coord_root, domain="state")
    return payload
