"""Hold a wake until the target's quota resets instead of burning or dropping it.

Capacity records already carry ``resets_at`` when a named source observes a
client as EXHAUSTED, but nothing scheduled around that fact: a wake created for
an exhausted client either fired into the void or waited for a human.  This
module turns *fresh* exhausted evidence with a *future* reset into one
deferral hint.  Everything else -- UNKNOWN, stale, AVAILABLE, LOW, a missing or
already-passed reset -- returns ``None`` so the caller keeps its normal
dispatch decision.  Evidence that is merely unknown must never read as
"defer", the same way it never reads as "available".
"""
from __future__ import annotations

from datetime import datetime, timezone

from ..coalition import capacity
from ..isotime import parse_iso_or_none


def for_capacity(coord_root, agent: str, *, now: datetime | None = None) -> dict | None:
    """One deferral hint from the target's live capacity record, or None."""
    at = now or datetime.now(timezone.utc)
    if not isinstance(at, datetime):
        raise ValueError("now must be a datetime")
    row = capacity.read(coord_root, agent, now=at)
    if row["state"] != "EXHAUSTED":
        return None
    resets = parse_iso_or_none(row.get("resets_at") or "")
    if resets is None:
        return None
    if resets.tzinfo is None:
        resets = resets.replace(tzinfo=timezone.utc)
    if resets <= at:
        return None
    return {
        "defer_until": resets.isoformat(timespec="milliseconds"),
        "reason": "CAPACITY_EXHAUSTED",
        "agent": agent,
        "resets_at": row.get("resets_at"),
        "observed_at": row.get("observed_at"),
        "source": row.get("source"),
    }
