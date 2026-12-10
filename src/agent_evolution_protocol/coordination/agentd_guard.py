"""Keep the resident agentd alive from inside the supervised job.

The desktop guardian starts exactly one child (the supervisor) and owns a
Windows job with ``KILL_ON_JOB_CLOSE``.  Rather than teach the guardian to
manage two children, the supervisor ensures agentd on every tick: anything it
spawns inherits the same job, so one job kill still stops the whole tree.

agentd is always started in read-only mode here.  ``--apply`` stays a manual,
explicit decision; a watchdog must not silently widen write authority.

Failure is contained: a missing runtime, a busy port, or an exhausted restart
budget returns a status string and never raises into the supervisor tick.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any, Callable
from uuid import uuid4

from . import process_census

#: Census-visible identity of the resident service this guard starts.  The
#: nonce is the role name, not a random id, because the *guard* has to be able
#: to renew the claim from a later ``ensure()`` call without remembering a value.
OWNER_AGENT = "aep"
OWNER_TASK = "agentd"
OWNER_NONCE = OWNER_TASK

SCHEMA = "aep-agentd-guard-v1"
DEFAULT_PORT = 8791
STALE_AFTER = 180.0
BUDGET = 5
WINDOW_SECONDS = 600.0
# A freshly started agentd writes its heartbeat only after the socket is bound,
# so a short grace window is enough to tell "still booting" apart from "crashed
# and never came back" without spawning a second copy on the next tick.
GRACE_SECONDS = 20.0

Spawn = Callable[[Path], Any]


def _now() -> float:
    return time.time()


def _read(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _age_seconds(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime, timezone
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - parsed).total_seconds()


def _port_open(port: int, *, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _restart_rows(path: Path, *, window: float = WINDOW_SECONDS) -> list[dict]:
    if not path.is_file():
        return []
    cutoff = _now() - window
    rows: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and float(row.get("at") or 0) >= cutoff:
                rows.append(row)
    except OSError:
        return []
    return rows


def _recent_restarts(path: Path, *, window: float = WINDOW_SECONDS) -> int:
    return len(_restart_rows(path, window=window))


def _newest_restart_age(path: Path, *, window: float = WINDOW_SECONDS) -> float | None:
    rows = _restart_rows(path, window=window)
    if not rows:
        return None
    newest = max(float(row.get("at") or 0) for row in rows)
    return max(0.0, _now() - newest)


def _default_spawn(root: Path) -> Any:
    repo = Path(__file__).resolve().parents[3]
    env = dict(os.environ)
    # Editable checkouts need ``src`` on the path; an installed package already
    # resolves itself, so do not inject a path that has no package behind it.
    if (repo / "src" / "agent_evolution_protocol").is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(
            [part for part in (str(repo / "src"), existing) if part])
    nonce = OWNER_NONCE
    command = [sys.executable, "-m", "agent_evolution_protocol.coordination.agentd",
               "--coord-root", str(root)]
    # ``agentd.main`` accepts this flag purely so the stamp is not a fatal
    # unknown argument; the census is the only reader.
    command = process_census.stamped(command, OWNER_AGENT, task=OWNER_TASK, nonce=nonce)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    process = subprocess.Popen(command, shell=False, creationflags=flags, env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    try:
        process_census.write_lease(root, agent=OWNER_AGENT, task=OWNER_TASK,
                                   nonce=nonce, pid=getattr(process, "pid", None))
    except OSError:
        # A read-only coordination root must not turn a working service into a
        # failed start; the process is still correctly stamped, and the census
        # will report ATTRIBUTED_NO_LEASE rather than guessing.
        pass
    return process


def status(root: Path, *, stale_after: float = STALE_AFTER,
           port: int = DEFAULT_PORT) -> dict:
    root = Path(root)
    beat = _read(root / "agentd" / "heartbeat.json")
    age = _age_seconds((beat or {}).get("at"))
    stopped = (beat or {}).get("status") == "STOPPED"
    fresh = age is not None and age <= stale_after and not stopped
    port_open = _port_open(port)
    return {"schema": SCHEMA, "fresh": fresh, "age_seconds": age,
            # A heartbeat alone is not proof of life: a killed process leaves a
            # recent beat behind.  ``serving`` is the pair that cannot be faked
            # by a corpse.
            "serving": bool(fresh and port_open),
            "heartbeat": beat, "port_open": port_open,
            "restarts_in_window": _recent_restarts(root / "agentd" / "restarts.jsonl")}


def _renew_lease(root: Path, *, fresh: bool) -> None:
    """Renew the claim only while the service it names is actually alive.

    The lease is the *owner's* assertion, never the child's self-report.  That
    asymmetry is the whole point: the moment this guard stops renewing, a
    surviving stamped agentd turns into a ``REAP_CANDIDATE`` instead of quietly
    looking healthy forever.  A self-renewing child could never be an orphan.
    """
    if not fresh:
        return
    try:
        process_census.ensure_lease(root, agent=OWNER_AGENT, task=OWNER_TASK,
                                    nonce=OWNER_NONCE)
    except OSError:
        # An unwritable coordination root degrades the census to
        # ATTRIBUTED_NO_LEASE; it must not stop the service from running.
        pass


def ensure(root: Path, *, spawn: Spawn | None = None, stale_after: float = STALE_AFTER,
           port: int = DEFAULT_PORT, enabled: bool = True,
           budget: int = BUDGET, grace: float = GRACE_SECONDS) -> dict:
    """Return ALIVE / EXTERNAL_ALIVE / STARTING / STARTED / BUDGET_EXHAUSTED /
    SPAWN_FAILED / DISABLED."""
    root = Path(root)
    if not enabled:
        return {"schema": SCHEMA, "status": "DISABLED"}
    current = status(root, stale_after=stale_after, port=port)
    _renew_lease(root, fresh=bool(current["fresh"]))
    if current["serving"]:
        return {"schema": SCHEMA, "status": "ALIVE", **current}
    if current["port_open"]:
        # Something answers on the port but wrote no fresh heartbeat.  Treat it
        # as external and do not fight over the socket.
        return {"schema": SCHEMA, "status": "EXTERNAL_ALIVE", **current}
    if current["restarts_in_window"] >= budget:
        return {"schema": SCHEMA, "status": "BUDGET_EXHAUSTED", **current}
    last = _newest_restart_age(root / "agentd" / "restarts.jsonl")
    if last is not None and last < grace:
        # We started it moments ago and it has not bound yet.  Waiting one more
        # tick is cheaper than racing two instances for the same port.
        return {"schema": SCHEMA, "status": "STARTING",
                "restart_age_seconds": round(last, 3), **current}
    launcher = spawn or _default_spawn
    try:
        process = launcher(root)
        pid = getattr(process, "pid", None)
    except (OSError, ValueError) as exc:
        return {"schema": SCHEMA, "status": "SPAWN_FAILED", "error": str(exc)[:200], **current}
    log = root / "agentd" / "restarts.jsonl"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": _now(), "pid": pid, "run": uuid4().hex[:8]}) + "\n")
    except OSError:
        pass
    return {"schema": SCHEMA, "status": "STARTED", "pid": pid, **current}
