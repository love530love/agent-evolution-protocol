"""Three identical blockers are not three attempts.  They are one route, walked three times.

``target_cooldown`` answers "has this target been failing lately" and its remedy
is *wait*.  This module answers a different question: **has the same blocker
come back unchanged?**  Its remedy is not waiting, because time does not fix a
route -- a stale heartbeat does not become fresh because an hour passed, and an
unreadable transcript does not become readable because we tried again.  The
remedy is to change the route: a different channel, or a different agent.

The unit is a fingerprint: ``(blocking_check, why_not)``.  Both are structured
tokens produced by ``aep do diagnose-delivery`` (``presence`` /
``PRESENCE_STALE``), not prose, so "the same blocker" is a string comparison
rather than a judgement call.

Three rules this module will not bend:

1. **A blocker with no name is not recorded.**  Three empty ``why_not`` values
   would compare equal and look exactly like a repetition.  Recording one is
   refused instead.
2. **A success breaks the run.**  Reaching the agent is proof the route works,
   and a run that survives a success is a counter that lies.
3. **An entry written by an older version is not a guess.**  Entries without a
   fingerprint break the run rather than matching whatever came before them.

This is a counter, not evidence.  The evidence is the commander ledger; this
file is capped at :data:`MAX_ENTRIES` per agent precisely because it is derived
state that a supervisor loop may write every tick, and an uncapped append-only
file in that position fills a disk.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from agent_evolution_protocol.coordination.battle_orders import _atomic_json

SCHEMA = "aep-route-ledger-v1"

#: How many consecutive identical fingerprints before the route is exhausted.
EXHAUST_AFTER = 3

#: Rolling cap per agent.  Derived state, not an audit trail.
MAX_ENTRIES = 50

BLOCKED = "blocked"
UNPROVEN = "unproven"
CLEARED = "cleared"
OUTCOMES = (BLOCKED, UNPROVEN, CLEARED)

#: Reasons that retrying cannot fix.  A route that keeps producing one of these
#: is not unlucky, it is pointed at something that will not answer.
#:
#: An allowlist, not "any failure", because most failures are about the *order*
#: and not about the *route*: ``EXPIRED`` means a deadline passed,
#: ``INSTRUCTION_REVISION_SUPERSEDED`` means the task text changed,
#: ``STALE_IMPROVEMENT_STAGE`` means the proposal moved on.  Recording those as
#: route blockers would hold an agent off the whole fleet because one order ran
#: out of time -- the same collapsing error that made ``0 of 20 reachable``
#: unreadable.
ROUTE_BLOCKERS = frozenset({
    "EXECUTOR_TOO_LOW",        # UIPI: the executor cannot reach the target at all
    "SESSION_MARKER_MISSING",  # the profile's marker is wrong; the same profile fails again
    "DISPATCH_ERROR",          # the adapter raised; the transport itself is broken
    "NO_WINDOW",               # the profile no longer resolves to a window
    "WINDOW_NOT_FOUND",
})

#: The check name for a blocker found during delivery.  ``diagnose-delivery``
#: names ``presence``/``channel``/``cooldown``; a failure inside the send is a
#: fourth, different place to look, and it needs a different fix than any of
#: those three.
DISPATCH_CHECK = "dispatch"


def _folder(root) -> Path:
    return Path(root) / "route_ledger"


def _path(root, agent: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(agent or "")).strip("._")
    if not safe:
        raise ValueError("agent name required")
    return _folder(root) / f"{safe[:80]}.json"


def fingerprint(blocking_check: str, why_not: str) -> str:
    """A stable short id for one blocker.  Empty when either half is missing.

    Both halves are required: ``PRESENCE_STALE`` on its own does not say which
    check produced it, and ``presence`` on its own does not say what went wrong.
    """
    blocking = str(blocking_check or "").strip()
    why = str(why_not or "").strip()
    if not blocking or not why:
        return ""
    return hashlib.sha256(f"{blocking}\x00{why}".encode("utf-8")).hexdigest()[:16]


def _load(root, agent: str) -> list[dict]:
    path = _path(root, agent)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # A corrupt counter must not stop the scheduler; it also must not be
        # silently replaced by an empty one, so the caller sees no history.
        return []
    entries = data.get("entries") if isinstance(data, dict) else None
    return [entry for entry in entries or [] if isinstance(entry, dict)]


def record(root, agent: str, *, blocking_check: str = "", why_not: str = "",
           outcome: str = BLOCKED, source: str = "", note: str = "",
           order_id: str = "", attempt_at: str = "") -> dict:
    """Append one observation.  Returns the entry and the resulting run.

    ``outcome`` is ``blocked`` (the route was walked and failed), ``unproven``
    (walked and nothing could be concluded) or ``cleared`` (the route worked).
    ``blocked`` and ``unproven`` both need a fingerprint; ``cleared`` must not
    carry one, because a success is not a blocker that happened to match.

    ``order_id``/``attempt_at`` identify the attempt this entry came from, so
    :func:`observe` can tell "the same failure, seen again" from "the same
    failure, happened again".  Callers that are not observing an order attempt
    leave them empty.
    """
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {', '.join(OUTCOMES)}")
    mark = fingerprint(blocking_check, why_not)
    if outcome == CLEARED:
        if mark:
            raise ValueError("a cleared route carries no blocker; drop blocking_check/why_not")
    elif not mark:
        raise ValueError(
            "a blocker needs both blocking_check and why_not: three nameless "
            "failures would compare equal and look like a repetition")
    entry = {
        "at": datetime.now(timezone.utc).isoformat(),
        "outcome": outcome,
        "blocking_check": str(blocking_check or "").strip(),
        "why_not": str(why_not or "").strip(),
        "fingerprint": mark,
        "source": str(source or ""),
        "note": str(note or ""),
        "order": str(order_id or ""),
        "attempt_at": str(attempt_at or ""),
    }
    entries = _load(root, agent)
    entries.append(entry)
    path = _path(root, agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_json(path, {"schema": SCHEMA, "agent": agent, "entries": entries[-MAX_ENTRIES:]})
    return {"entry": entry, **run(entries)}


def run(entries: list[dict]) -> dict:
    """The trailing streak of one fingerprint, from a list of entries.

    Kept separate from :func:`strikes` so the arithmetic can be tested on lists
    without a filesystem, and so ``fleet`` can pass in entries it already read.
    """
    if not entries:
        return {"exhausted": False, "strikes": 0, "fingerprint": "",
                "blocking_check": "", "why_not": "", "since": "",
                "threshold": EXHAUST_AFTER}
    last = entries[-1]
    mark = str(last.get("fingerprint") or "")
    if last.get("outcome") == CLEARED or not mark:
        return {"exhausted": False, "strikes": 0, "fingerprint": "",
                "blocking_check": "", "why_not": "", "since": "",
                "threshold": EXHAUST_AFTER}
    strikes = 0
    since = ""
    for entry in reversed(entries):
        if str(entry.get("fingerprint") or "") != mark:
            break
        if entry.get("outcome") == CLEARED:
            break
        strikes += 1
        since = str(entry.get("at") or "")
    return {
        "exhausted": strikes >= EXHAUST_AFTER,
        "strikes": strikes,
        "fingerprint": mark,
        "blocking_check": str(last.get("blocking_check") or ""),
        "why_not": str(last.get("why_not") or ""),
        "since": since,
        "threshold": EXHAUST_AFTER,
    }


def strikes(root, agent: str) -> dict:
    """The trailing run for *agent*, read from disk."""
    return run(_load(root, agent))


def blocker_of(attempt: dict) -> tuple[str, str]:
    """``(blocking_check, why_not)`` for one order attempt, or ``("", "")``.

    Only the structured ``receipt.status`` is read, and only a reason in
    :data:`ROUTE_BLOCKERS` counts.  A free-text note is deliberately not parsed:
    ``"ceasefire after 4 failed attempts"`` describes the counter, not the
    blocker, and two different blockers produce the same sentence.
    """
    if not isinstance(attempt, dict):
        return ("", "")
    receipt = attempt.get("receipt")
    if not isinstance(receipt, dict):
        return ("", "")
    status = str(receipt.get("status") or "").strip()
    if status in ROUTE_BLOCKERS:
        return (DISPATCH_CHECK, status)
    return ("", "")


def observe(root, order: dict, *, source: str = "commander.tick") -> dict | None:
    """Record what the newest attempt of *order* proves, at most once per attempt.

    Returns the :func:`record` result (entry plus the resulting run), or
    ``None`` when the attempt said nothing about the route.  It does not raise
    for a nameless blocker: the scheduler must not stop because a receipt was
    vague, and :func:`record` would refuse exactly that.

    **One attempt is one entry, however many ticks look at it.**  ``tick``
    observes every order it touched, so without this an order parked at a
    blocker would write the same entry every tick and reach the threshold in
    three ticks -- reporting a route as exhausted because the clock moved,
    which is the precise confusion this module exists to remove.  The identity
    is the order id plus the attempt's own timestamp.
    """
    order = order if isinstance(order, dict) else {}
    agent = str(order.get("target") or "")
    order_id = str(order.get("id") or "")
    attempts = order.get("attempts") or []
    if not agent or not attempts:
        return None
    last = attempts[-1] if isinstance(attempts[-1], dict) else {}
    attempt_at = str(last.get("at") or "")
    if not attempt_at:
        return None
    for entry in reversed(_load(root, agent)):
        if entry.get("order") == order_id and entry.get("attempt_at") == attempt_at:
            return None
    if str(last.get("state") or "") == "AGENT_ACK":
        return record(root, agent, outcome=CLEARED, source=source,
                      order_id=order_id, attempt_at=attempt_at,
                      note="the route reached the agent")
    blocking, why = blocker_of(last)
    if not blocking:
        return None
    return record(root, agent, blocking_check=blocking, why_not=why,
                  outcome=BLOCKED, source=source,
                  order_id=order_id, attempt_at=attempt_at)


def history(root, agent: str, *, limit: int = 10) -> dict:
    """Recent observations, newest last, plus the current run."""
    entries = _load(root, agent)
    keep = max(1, int(limit or 1))
    return {"schema": SCHEMA, "agent": agent, "entries": entries[-keep:],
            "total": len(entries), **run(entries)}


def next_step(state: dict) -> str:
    """What to do about the run, in one sentence a caller can act on."""
    if state.get("exhausted"):
        return (f"this route is exhausted: {state.get('blocking_check')} / "
                f"{state.get('why_not')} has come back {state.get('strikes')} times "
                "unchanged. Change the channel or change the agent; retrying it "
                "again will fail the same way")
    if state.get("strikes"):
        return (f"{state.get('strikes')} of {state.get('threshold')} identical "
                f"blockers ({state.get('blocking_check')} / {state.get('why_not')}); "
                "fix that one thing before walking this route again")
    return "no repeated blocker on record for this agent"
