"""Stop the scheduler from hammering a target that is already failing.

``AUTO_RESUME_BACKOFF_SECONDS`` bounds a *single order's* retries.  It says
nothing about the case that actually hurts: five different orders, all aimed at
the same agent, all failing for the same reason.  Each one is individually
within its own budget, and together they are a retry storm -- every attempt
finds the window, types, fails, and leaves another client process behind.

So this module answers a different question: *has this target been failing
lately, regardless of which order was asking?*

The answer is derived from the ledger, not from a counter that has to be kept
correct across crashes and concurrent ticks.  Two consequences worth stating:

* A restart cannot forget a cooldown, because there is nothing to remember.
* An operator can recompute the decision by hand from ``inbox/*.json``.

Only ``FAILED`` attempts count.  A ``DEFERRED`` is a "not yet" -- the target is
busy, not broken -- and it already has its own bounded budget
(``AUTO_RESUME_LIMIT``).  Cooling a healthy-but-busy agent would convert a
queue into an outage.

The cooldown deliberately does **not** block an explicit dispatch.  A person who
reads the receipt and says "send it anyway" is exercising judgement the
scheduler does not have; only the automatic path is gated.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_evolution_protocol.coordination.foundation import read_json

#: How many failures inside the window before the target is cooled down.
COOLDOWN_AFTER_FAILURES = 2
#: First cooldown; doubles with each further failure.
COOLDOWN_BASE_SECONDS = 120
#: Ceiling, so a long outage does not park a target for an hour.
COOLDOWN_MAX_SECONDS = 900
#: Failures older than this are history, not a current condition.
COOLDOWN_WINDOW_SECONDS = 1800

SCHEMA = "aep-target-cooldown-v1"


def _moment(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _inbox(root) -> Path:
    return Path(root) / "commander" / "inbox"


def failures(root, target: str, *, now: datetime | None = None) -> list[dict]:
    """Every ``FAILED`` attempt aimed at *target* inside the window, oldest first.

    A corrupt order contributes nothing: this runs inside the scheduler, and a
    bad file must not stop every other target from being scheduled.
    """
    now = now or datetime.now(timezone.utc)
    window_start = now - timedelta(seconds=COOLDOWN_WINDOW_SECONDS)
    found: list[dict] = []
    folder = _inbox(root)
    if not folder.is_dir():
        return found
    for path in sorted(folder.glob("*.json")):
        order = read_json(path, default=None)
        if not isinstance(order, dict):
            continue
        if str(order.get("target", "")) != target:
            continue
        for attempt in order.get("attempts", []) or []:
            if not isinstance(attempt, dict):
                continue
            if attempt.get("state") != "FAILED":
                continue
            at = _moment(attempt.get("at"))
            if at is None or at < window_start or at > now:
                # An unreadable or future timestamp is not evidence of a recent
                # failure.  Counting it would let a clock skew cool a target.
                continue
            found.append({
                "at": at,
                "order_id": str(order.get("id", path.stem)),
                "task": str(order.get("task", "")),
                "note": str(attempt.get("note", "")),
            })
    found.sort(key=lambda item: item["at"])
    return found


def status(root, target: str, *, now: datetime | None = None) -> dict:
    """Is *target* cooling down, and until when?

    ``active`` is the only field a caller should branch on.
    """
    now = now or datetime.now(timezone.utc)
    recent = failures(root, target, now=now)
    count = len(recent)
    if count < COOLDOWN_AFTER_FAILURES:
        return {
            "schema": SCHEMA,
            "target": target,
            "active": False,
            "failures": count,
            "threshold": COOLDOWN_AFTER_FAILURES,
            "until": None,
            "seconds_remaining": 0,
            "evidence": recent[-3:],
            "reason": (f"{count} failure(s) in the last "
                       f"{COOLDOWN_WINDOW_SECONDS // 60} minutes; the threshold "
                       f"is {COOLDOWN_AFTER_FAILURES}."),
            "next": "Schedule normally.",
        }
    over = count - COOLDOWN_AFTER_FAILURES
    seconds = min(COOLDOWN_BASE_SECONDS * (2 ** over), COOLDOWN_MAX_SECONDS)
    last = recent[-1]["at"]
    until = last + timedelta(seconds=seconds)
    remaining = max(0, int((until - now).total_seconds()))
    return {
        "schema": SCHEMA,
        "target": target,
        "active": remaining > 0,
        "failures": count,
        "threshold": COOLDOWN_AFTER_FAILURES,
        "until": until.isoformat(),
        "seconds_remaining": remaining,
        "cooldown_seconds": seconds,
        "evidence": recent[-3:],
        "reason": (f"{count} failures in the last {COOLDOWN_WINDOW_SECONDS // 60} "
                   f"minutes; cooling for {seconds}s after the last one "
                   f"({last.isoformat()})."),
        "next": ("Wait for the cooldown, or fix the cause and dispatch "
                 "explicitly -- the cooldown gates the scheduler, not a person."
                 if remaining > 0 else
                 "The cooldown has elapsed; schedule normally."),
    }
