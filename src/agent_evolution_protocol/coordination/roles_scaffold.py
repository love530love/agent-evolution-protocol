"""Default ``shared/roles.json`` scaffold: commander / executor / catfish pools.

``liveness_sentinel.is_commander`` already reads ``shared/roles.json`` when the
file exists, but nothing created it, so every failover needed an explicit
``--role commander``.  This module writes a conservative scaffold once (never
overwriting an existing file) from ``workspace-init --roles-scaffold`` or
``coord-migrate --apply --roles-scaffold``.

Shape::

    {
      "schema": "aep-roles-v1",
      "updated_at": "...",
      "roles": {"<commander>": "commander"},
      "pools": {
        "commander": ["<commander>"],
        "executor": ["<agent>", ...],
        "catfish": ["<agent>", ...]
      },
      "agents": {"<agent>": {"role": "commander" | "executor" | "catfish"}}
    }

The pools are ordered candidate lists, not a claim that an agent is online.
Liveness is still decided by :mod:`liveness_sentinel` from real signals.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Iterable
from uuid import uuid4

SCHEMA = "aep-roles-v1"
ROLES_PARTS = ("shared", "roles.json")
ROLE_NAMES = ("commander", "executor", "catfish")
POOL_NAMES = ("commander", "executor", "catfish")

_AGENT = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def roles_path(root: str | os.PathLike) -> Path:
    return Path(root).joinpath(*ROLES_PARTS)


def _clean_agents(agents: Iterable[Any] | None) -> list[str]:
    seen: list[str] = []
    for item in agents or ():
        name = str(item or "").strip().lower()
        if _AGENT.fullmatch(name) and name not in seen:
            seen.append(name)
    return seen


def build_scaffold(*, agents: Iterable[Any] | None = None, commander: str | None = None,
                   executor: Iterable[Any] | None = None,
                   catfish: Iterable[Any] | None = None, now: object = None) -> dict:
    """Build the scaffold payload without writing anything."""
    names = _clean_agents(agents)
    boss = str(commander or "").strip().lower()
    if boss and not _AGENT.fullmatch(boss):
        boss = ""
    if not boss and names:
        # The first known agent is only a *candidate*; no role is asserted
        # unless the caller named one explicitly.
        boss = ""
    exec_pool = _clean_agents(executor) if executor is not None else list(names)
    fish_pool = _clean_agents(catfish) if catfish is not None else list(names)
    if boss:
        if boss not in exec_pool:
            exec_pool.insert(0, boss)
        if boss not in fish_pool:
            fish_pool.insert(0, boss)
    moment = now if isinstance(now, str) and now else datetime.now(timezone.utc).isoformat()
    roles: dict[str, str] = {boss: "commander"} if boss else {}
    agents_map: dict[str, dict[str, str]] = {}
    for name in names:
        role = "commander" if name == boss else "executor"
        agents_map[name] = {"role": role}
    if boss and boss not in agents_map:
        agents_map[boss] = {"role": "commander"}
    for name in fish_pool:
        agents_map.setdefault(name, {"role": "catfish"})
    return {
        "schema": SCHEMA,
        "updated_at": moment,
        "note": (
            "Candidate pools only; real availability comes from coord-liveness. "
            "Edit roles/pools to declare who may act as commander, executor or catfish."
        ),
        "roles": roles,
        "pools": {
            "commander": [boss] if boss else [],
            "executor": exec_pool,
            "catfish": fish_pool,
        },
        "agents": agents_map,
    }


def ensure_scaffold(root: str | os.PathLike, *, agents: Iterable[Any] | None = None,
                    commander: str | None = None, executor: Iterable[Any] | None = None,
                    catfish: Iterable[Any] | None = None, now: object = None) -> dict:
    """Write ``shared/roles.json`` only when it does not exist yet.

    Returns ``{"path", "created", "payload"}``.  An existing file is left
    untouched (``created: False``) so a hand-edited role table is never lost.
    """
    path = roles_path(root)
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        return {"path": str(path), "created": False,
                "payload": existing if isinstance(existing, dict) else None}
    payload = build_scaffold(agents=agents, commander=commander, executor=executor,
                             catfish=catfish, now=now)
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
    return {"path": str(path), "created": True, "payload": payload}


def read_roles(root: str | os.PathLike) -> dict:
    """Read-only view: ``{"roles": {...}, "pools": {...}, "agents": {...}}``."""
    try:
        data = json.loads(roles_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"roles": {}, "pools": {}, "agents": {}}
    if not isinstance(data, dict):
        return {"roles": {}, "pools": {}, "agents": {}}
    return {
        "roles": data.get("roles") if isinstance(data.get("roles"), dict) else {},
        "pools": data.get("pools") if isinstance(data.get("pools"), dict) else {},
        "agents": data.get("agents") if isinstance(data.get("agents"), dict) else {},
    }


def pool(root: str | os.PathLike, name: str) -> list[str]:
    """Ordered candidate names for a pool (invalid entries dropped)."""
    pools = read_roles(root)["pools"]
    raw = pools.get(name)
    return _clean_agents(raw if isinstance(raw, list) else [])


def read_flow_policy(root: str | os.PathLike) -> dict:
    """Read the optional v0.7.28 flow-role policy without mutating anything.

    Returns ``{"single_writer_mode": bool, "flow_roles": {...}}``.  Missing or
    malformed data is treated as ``single_writer_mode=False`` (inert).
    """
    try:
        data = json.loads(roles_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        return {"single_writer_mode": False, "flow_roles": {}}
    flow = data.get("flow_roles")
    return {
        "single_writer_mode": data.get("single_writer_mode") is True,
        "flow_roles": flow if isinstance(flow, dict) else {},
    }


__all__ = [
    "SCHEMA", "ROLES_PARTS", "ROLE_NAMES", "POOL_NAMES", "roles_path",
    "build_scaffold", "ensure_scaffold", "read_roles", "pool", "read_flow_policy",
]
