"""Bound how far a dispatch can travel, because every hop can spawn processes.

AEP dispatches into sessions it does not own, and those sessions can dispatch
again.  Nothing in the protocol bounded that chain.  A fan-out of four can
become sixteen, each hop starts its own client processes and subagents, and the
machine's CPU is the thing that pays for it.  The orphan processes are a
*symptom* of the unbounded chain; a reaper cleans up after it, this module stops
it.

The depth of a hop is **evidence, not self-report**.  Two sources, and the
higher one wins:

* ``AEP_DISPATCH_DEPTH`` in the environment.  AEP sets it for processes it
  spawns itself (ACP children, external jobs, validation workers), so those
  inherit their parent's depth automatically.
* the deepest order this sender is **still working on**, read from the ledger.
  A GUI chat window does not inherit our environment, so a dispatched agent
  cannot be trusted to remember its own depth -- but it cannot shed it either,
  because the order that put it there is on disk.  This is the source that
  makes the guard work across the GUI boundary.

Why the ledger and not a counter in the message text: an agent that is asked to
"dispatch to X" could simply omit the counter.  It cannot omit the order it is
answering, because that order is how it was reached.

The limit is a **dispatch budget, not a security boundary.**  Raising
``AEP_MAX_DISPATCH_DEPTH`` is a deliberate act with a real cost; it is not a way
to make a fan-out fit.
"""
from __future__ import annotations

import os
from pathlib import Path

from agent_evolution_protocol.coordination.foundation import read_json

#: Depth of the *caller*, inherited by spawned processes.
ENV_DEPTH = "AEP_DISPATCH_DEPTH"
#: How many hops are allowed.  ``2`` means a human (0) may reach A, and A may
#: reach B; B may not dispatch again.
ENV_LIMIT = "AEP_MAX_DISPATCH_DEPTH"
DEFAULT_LIMIT = 2
#: Even an explicit override is bounded, so "raise it until it fits" cannot
#: quietly turn into "no limit".
MAX_LIMIT = 8

#: An order in one of these states is still being worked on, so it is evidence
#: that its target is a dispatched agent rather than a human's own session.
WORKING_STATES = frozenset({
    "DEPOSITED", "DEFERRED", "DISPATCHING",
    "WINDOW_FOUND", "INPUT_SUBMITTED", "MESSAGE_VISIBLE",
})


class DispatchDepthExceeded(ValueError):
    """Queueing this order would put the receiver past the depth budget."""


def _non_negative(value, name: str) -> int | None:
    """Parse a non-negative integer, rejecting the shapes that silently pass.

    ``True`` is an ``int`` in Python and ``" 3 "`` is not an ``int``; both would
    otherwise produce a budget that is not the one written down.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer, not a boolean")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = int(text, 10)
        except ValueError:
            raise ValueError(f"{name} must be an integer, got {text!r}") from None
    if not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def env_depth(environ: dict | None = None) -> int:
    """Depth inherited from the environment; 0 when unset or empty."""
    raw = (os.environ if environ is None else environ).get(ENV_DEPTH)
    parsed = _non_negative(raw, ENV_DEPTH)
    return 0 if parsed is None else parsed


def limit(environ: dict | None = None) -> int:
    """The hop budget, clamped to :data:`MAX_LIMIT`."""
    raw = (os.environ if environ is None else environ).get(ENV_LIMIT)
    parsed = _non_negative(raw, ENV_LIMIT)
    if parsed is None:
        return DEFAULT_LIMIT
    return min(parsed, MAX_LIMIT)


def _inbox(root) -> Path:
    return Path(root) / "commander" / "inbox"


def ledger_depth(root, sender: str) -> dict:
    """Deepest ``dispatch_depth`` among the orders *sender* is still working on.

    A corrupt or unreadable order contributes nothing rather than raising: this
    runs on the dispatch path, and a guard that fails closed on a bad file would
    turn a readable order into an outage.
    """
    deepest = 0
    evidence: list[dict] = []
    folder = _inbox(root)
    if not folder.is_dir():
        return {"depth": 0, "orders": evidence}
    for path in sorted(folder.glob("*.json")):
        order = read_json(path, default=None)
        if not isinstance(order, dict):
            continue
        if str(order.get("target", "")) != sender:
            continue
        if str(order.get("state", "")) not in WORKING_STATES:
            continue
        try:
            recorded = _non_negative(order.get("dispatch_depth"), "dispatch_depth")
        except ValueError:
            # An order written by a build without this field, or edited by hand.
            # It still proves the sender is a dispatched agent, so count it as
            # one hop rather than pretending the order is not there.
            recorded = 1
        if recorded is None:
            recorded = 1
        if recorded >= deepest:
            deepest = recorded
        evidence.append({
            "order_id": str(order.get("id", path.stem)),
            "task": str(order.get("task", "")),
            "sender": str(order.get("sender", "")),
            "state": str(order.get("state", "")),
            "dispatch_depth": recorded,
        })
    return {"depth": deepest, "orders": evidence}


def resolve_depth(root, sender: str, environ: dict | None = None) -> dict:
    """The sender's depth, and which source established it."""
    inherited = env_depth(environ)
    ledger = ledger_depth(root, sender)
    depth = max(inherited, ledger["depth"])
    if depth == 0:
        sources = ["none"]
    else:
        sources = []
        if inherited == depth:
            sources.append("environment")
        if ledger["depth"] == depth:
            sources.append("ledger")
    return {
        "depth": depth,
        "environment": inherited,
        "ledger": ledger["depth"],
        "sources": sources,
        "orders": ledger["orders"],
    }


def check(root, sender: str, environ: dict | None = None) -> dict:
    """Decide whether *sender* may queue one more hop.

    ``allowed`` is the only field a caller should branch on.  The rest is
    evidence: an operator reading a refusal needs to see which order put the
    sender at its current depth, not just that a number was too big.
    """
    resolved = resolve_depth(root, sender, environ)
    cap = limit(environ)
    depth = resolved["depth"]
    allowed = depth < cap
    next_depth = depth + 1
    if allowed:
        reason = (
            f"{sender} is {depth} hop(s) from a human; this order would put the "
            f"receiver at {next_depth} of a budget of {cap}."
        )
        next_step = "Queue the order."
    else:
        reason = (
            f"{sender} is already {depth} hop(s) from a human and the budget is "
            f"{cap}. This order would put the receiver at {next_depth}. "
            f"Answer the order that reached you instead of dispatching it "
            f"onward; if a deeper chain is genuinely required, raise "
            f"{ENV_LIMIT} deliberately -- each extra hop can start its own "
            f"client processes."
        )
        next_step = (
            f"Finish or hand back the current work, or raise {ENV_LIMIT} "
            f"(currently {cap}, hard ceiling {MAX_LIMIT}) and accept the "
            f"process cost."
        )
    return {
        "schema": "aep-dispatch-depth-v1",
        "sender": sender,
        "allowed": allowed,
        "depth": depth,
        "next_depth": next_depth,
        "limit": cap,
        "environment": resolved["environment"],
        "ledger": resolved["ledger"],
        "sources": resolved["sources"],
        "evidence": resolved["orders"],
        "reason": reason,
        "next": next_step,
    }
