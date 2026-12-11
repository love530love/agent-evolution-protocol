"""One shape for "did it happen", so no verb can quietly mean "I tried".

The surface had grown a different evidence shape per command.  ``coord-status``
returns sessions, ``coord-delivery-audit`` returns counts, ``coord-acp-prompt``
returns ``delivery_state``, ``coord-proc-census`` returns verdicts -- each one
correct, none of them comparable, and an operator had to know which word meant
"finished" in which command.  The words are not interchangeable and never were:
``DEPOSITED`` is not ``AGENT_ACK``, ``MESSAGE_VISIBLE`` is not a read receipt,
and ``AGENT_RESPONDED`` is not an acknowledgement.  The problem was that a
reader had to already know that to read any of it.

This module does not add a fifth vocabulary.  It wraps
:mod:`action_verification`, whose three outcomes already say the right thing --
``PASS``, ``FAIL``, ``UNKNOWN`` -- and whose ``verdict()`` already refuses to
round up.  What it adds is one envelope every action returns:

    action      which verb produced this
    status      DONE | UNVERIFIED | FAILED | REFUSED
    verified    True | False | None, derived from status, never set directly
    why_not     empty only when status is DONE
    checks      what was actually looked at
    not_checked what was not, named out loud
    next        what to do when it is not DONE

Three rules are load-bearing:

1. **``verified`` is derived, not declared.**  A caller cannot produce
   ``status=DONE`` with ``verified=False``, and cannot produce a DONE with a
   non-empty ``why_not``.  The two fields are one fact spelled twice, so they
   are computed in one place.
2. **``UNVERIFIED`` is a first-class outcome, not a failure to be smoothed
   over.**  "It ran and nothing proves it" is the single most common real
   state on a desktop, and an envelope that only offers success/failure forces
   every caller to lie in one direction or the other.
3. **``not_checked`` is not decoration.**  A verdict that says what it did not
   look at can be trusted further than one that implies it looked everywhere.
"""
from __future__ import annotations

from typing import Any, Iterable

SCHEMA = "aep-action-report-v1"

DONE = "DONE"
UNVERIFIED = "UNVERIFIED"
FAILED = "FAILED"
REFUSED = "REFUSED"
STATUSES = frozenset({DONE, UNVERIFIED, FAILED, REFUSED})

#: Statuses that mean the action did not happen.  A caller that only wants to
#: know "is this done" reads ``status == DONE``; one that wants to know whether
#: to retry reads this set.
NOT_DONE = frozenset({UNVERIFIED, FAILED, REFUSED})

#: Only used when the caller supplied no reason of its own.  A blank reason on
#: a non-DONE status would leave the reader with a status and no remedy.
_FALLBACK_REASON = {
    UNVERIFIED: "NO_VERIFICATION_AVAILABLE",
    FAILED: "CHECK_FAILED",
    REFUSED: "REFUSED",
}


def _sentence(action: str, status: str, why_not: str, next_step: str,
              detail: str = "") -> str:
    """One line a person can read without knowing the schema."""
    if status == DONE:
        line = f"{action}: done, and checked."
    elif status == FAILED:
        line = f"{action}: did not happen -- {why_not}."
    elif status == UNVERIFIED:
        line = f"{action}: ran, but nothing proves it -- {why_not}."
    else:
        line = f"{action}: not attempted -- {why_not}."
    if detail:
        line += " " + str(detail).strip()
    if next_step:
        line += f" Next: {next_step}"
    return line


def status_for(verified: "bool | None") -> str:
    """The status a tri-state verdict maps to.  One place, no exceptions."""
    if verified is True:
        return DONE
    if verified is False:
        return FAILED
    if verified is None:
        return UNVERIFIED
    raise ValueError("verified must be True, False or None")


def report(action: str, *, verified: "bool | None", reason: str = "",
           checks: Iterable[dict] = (), evidence: dict | None = None,
           next_step: str = "", intent: str = "",
           not_checked: Iterable[str] = (), detail: str = "") -> dict:
    """Build the envelope from a tri-state verdict.

    ``verified`` must be one of the three values ``action_verification`` uses.
    ``None`` is not a stand-in for ``False``: it means the question was never
    answered, and it maps to ``UNVERIFIED`` rather than to a failure.

    ``detail`` is appended to the summary and nothing else.  It exists so a
    composite action can say "2 of 6 reachable" without touching the fields
    that carry the claim -- prose may add facts, never soften a verdict.
    """
    status = status_for(verified)

    action = str(action or "").strip()
    if not action:
        raise ValueError("an action report needs an action name")

    why_not = "" if status == DONE else (str(reason or "").strip()
                                         or _FALLBACK_REASON[status])
    if status == DONE:
        # A DONE with a leftover reason is a contradiction: something did not
        # add up and the caller should find out which field is stale.
        reason = ""

    payload = {
        "schema": SCHEMA,
        "action": action,
        "intent": str(intent or ""),
        "status": status,
        "verified": verified,
        "why_not": why_not,
        "checks": [check for check in checks if isinstance(check, dict)],
        "evidence": dict(evidence or {}),
        "not_checked": [str(item) for item in not_checked],
        "next": str(next_step or ""),
    }
    payload["summary"] = _sentence(action, status, why_not, payload["next"],
                                   detail=detail)
    return payload


def from_verdict(action: str, verdict: dict, *, evidence: dict | None = None,
                 next_step: str = "", intent: str = "",
                 not_checked: Iterable[str] = (), detail: str = "") -> dict:
    """Adapt an ``action_verification.verdict()`` result.

    One conversion point, so the two vocabularies cannot drift apart.  The
    verdict's own ``reason`` is carried through verbatim -- it is the name of
    the check that failed, and renaming it here would break the trail back to
    the check.
    """
    verdict = verdict if isinstance(verdict, dict) else {}
    return report(action, verified=verdict.get("verified"),
                  reason=str(verdict.get("reason") or ""),
                  checks=verdict.get("checks") or (),
                  evidence=evidence, next_step=next_step, intent=intent,
                  not_checked=not_checked, detail=detail)


def refuse(action: str, reason: str, *, next_step: str = "",
           evidence: dict | None = None, intent: str = "") -> dict:
    """Not attempted, and say why.

    A refusal is not a failure: nothing was tried, so ``verified`` is ``None``
    and no check is claimed.  Collapsing it into ``FAILED`` would tell a caller
    the action was tried and did not work, which is a different bug report.
    """
    payload = report(action, verified=None, reason=reason, evidence=evidence,
                     next_step=next_step, intent=intent)
    payload["status"] = REFUSED
    payload["summary"] = _sentence(action, REFUSED, payload["why_not"],
                                   payload["next"])
    return payload


def is_done(payload: dict) -> bool:
    """Whether the envelope says the action happened, checked."""
    return isinstance(payload, dict) and payload.get("status") == DONE


def exit_code(payload: dict) -> int:
    """0 only for DONE; 1 for a refutation; 3 for "I cannot tell".

    The distinction is worth an exit code because a shell pipeline treats them
    differently: 1 is "stop, this is broken", 3 is "stop, this is unknown" --
    and the second one should never be allowed to look like success.
    """
    status = (payload or {}).get("status")
    if status == DONE:
        return 0
    if status == FAILED:
        return 1
    if status == REFUSED:
        return 2
    return 3
