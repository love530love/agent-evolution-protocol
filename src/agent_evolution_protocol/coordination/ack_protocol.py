"""One answer to "did the target agent actually accept this task".

The token we ask the agent to reply with is written into the message we send,
so it also appears in our own request. Production captures may not reliably
attribute speaker or direction. Unknown attribution remains a candidate for
inspection, but cannot prove an agent reply. Explicit assistant and incoming
attribution are required in addition to the remaining guards:

* the order's ``session_id`` -- another conversation answering the same question
  is not this task's answer; an order with no session id is ``session_unknown``.
* ``recorded_at > created_at`` -- event ids are stable per task, so a re-delivery
  reuses the id and an old reply would otherwise satisfy the new order.

A *late* reply is accepted.  The distinction that matters is "arrived after we
sent", not "arrived inside some window": a timeout is a statement about our
patience, not about the agent, and treating it as refusal is what produces
duplicate sends.  ``state`` therefore has no ``timeout`` value at all.

``CEASED`` is not one fact.  ``commander`` ends an order there for two different
reasons, and only the note tells them apart: ``DELIVERY_UNPROVEN`` means the
adapter failed before anything was typed, while ``SUBMISSION_UNCONFIRMED`` means
a send *may* have happened and must not be retried automatically.  Collapsing
both into ``not_sent`` states something we do not know -- measured on a real
order here (``2026-10-30T0422243473450000-04d70400``), the verdict read
``not_sent`` for an order whose own last attempt said ``possible send``.  Hence
``delivery()`` has three answers.

The fifth state is ``abandoned``, and it exists so that "we stopped waiting" can
never be confused with "it worked" or "it timed out".  A hold with no ceiling
would pin a task forever, but a *timeout* that advances the DAG would delete the
whole guarantee this module provides -- so ending the wait requires a named human
and a written reason, and its consequence is ``blocked``, not ``done``.  A late
reply is still accepted after an abandonment: the agent did answer, we simply
stopped asking, and the record keeps both facts.  Keeping both means the verdict
reports the reply *and* the sign-off while the order's own ``state`` stays
``ABANDONED`` -- a sign-off is not a cache entry that a later event invalidates,
and treating it as one let a late ACK complete a task a human had closed.

Replies that do not carry the token are *observed*, never accepted.  A screen
capture or transcript readback may show that the target agent wrote something in
the anchored session after our send without the exact ``AEP-ACK:<event_id>``
line -- OCR drops characters, agents paraphrase, or the reply simply predates
the token convention.  Surfacing "a reply exists but the token did not match"
as ``reply_observed`` / ``observation: OBSERVED_REPLY`` gives an operator
something to inspect instead of a bare "unacked"; it changes no state, satisfies
no guard and never lets :func:`may_advance` pass.  The wire token itself is
unchanged.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

SCHEMA = "aep-ack-verdict-v1"
#: Must stay identical to ``commander.ACK_TOKEN`` and ``dispatch_gate.ACK_TOKEN``.
ACK_TOKEN = "AEP-ACK"
#: Order states that prove characters reached the conversation.
SENT_STATES = frozenset({"MESSAGE_VISIBLE", "AGENT_ACK"})
UNCONFIRMED_STATES = frozenset({"INPUT_SUBMITTED", "SUBMITTED_UNCONFIRMED"})
#: Prefix ``commander`` writes on a ``CEASED`` attempt whose send may have
#: happened.  Matched as a prefix rather than a whole sentence so the note can
#: gain explanation without silently losing its meaning here.
UNCONFIRMED_NOTE = "SUBMISSION_UNCONFIRMED"
#: ``CEASED`` prefixes that say nothing was typed.  Recorded so the two kinds of
#: ``CEASED`` are both named in one place instead of one being implied.
UNPROVEN_NOTE = "DELIVERY_UNPROVEN"
#: The order state a human sets when they stop waiting.  Deliberately *not* a
#: timeout: a timeout is our patience expiring, this is someone signing off, and
#: the two must not share a word or the guarantee becomes a schedule.
ABANDONED_STATE = "ABANDONED"
#: Observation label for an attributed reply that does not carry the token.
#: An observation is evidence to inspect, not acceptance; the wire token stays
#: ``AEP-ACK:<event_id>`` and only a token-bearing accepted reply advances work.
OBSERVED_REPLY = "OBSERVED_REPLY"
#: How many observed replies the verdict keeps in full.  The count is always
#: reported, so a busy session cannot grow the receipt without bound while the
#: operator still learns how many unconfirmed replies were seen.
OBSERVED_LIMIT = 5

#: Why a token-bearing event was not accepted.  Each one is a real failure mode,
#: and keeping them apart is the difference between "no answer yet" and "the
#: wrong conversation answered".
#:
#: ``own_text`` -- the line is the order's own body echoed back.  The order
#: stores ``"text"`` (the message we typed), so without this guard every order
#: would ACK itself at deposit time.  This is the original purpose of the
#: ``role != "assistant"`` guard: our own request reads the same as a reply.
#:
#: ``not_agent_role`` -- the line is explicitly attributed to ``user`` or
#: ``system``, not the agent.  This is the strong rejection: we know it is not
#: the agent's line.
#:
#: ``not_assistant`` -- kept for backward compatibility with existing verdicts
#: on disk; new verdicts use the more precise reasons above.
#:
#: ``not_incoming`` and ``own_text_outgoing`` -- direction guards.  An
#: ``outgoing`` line that is not our own text is still refused, but the reason
#: distinguishes "we sent this" from "this is our order body bounced back".
REJECTIONS = {
    "own_text": ("the line matches the order's own body; our request reads the same as a reply, "
                 "so a self-echo must not satisfy the token check"),
    "own_text_unavailable": ("the capture has no speaker attribution and the order body is unavailable, "
                              "so this line cannot safely be distinguished from our own send"),
    "not_agent_role": "the line is explicitly attributed to user or system, not the agent",
    "not_assistant": "the line is not attributed to the agent; our own request reads the same",
    "own_text_outgoing": ("the line was captured as outgoing and matches the order's own body; "
                          "this is our send, not a reply"),
    "not_incoming": "the line was captured as outgoing, so it is something we sent",
    "role_unverified": "the capture does not attribute the candidate to the target agent",
    "direction_unverified": "the capture does not attribute the candidate to an incoming message",
    "foreign_session": "the reply came from a different conversation than the order's",
    "session_unknown": ("the order recorded no session id, so no reply can be attributed to "
                        "it -- not the same fact as a reply from elsewhere, and not fixable by "
                        "looking harder in this conversation"),
    "stale": "the reply predates this order; event ids are stable per task, so this is an older delivery's answer",
    "no_timestamp": "the reply carries no timestamp, so it cannot be placed after the send",
}


def token_for(event_id: str) -> str:
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValueError("event_id is required")
    return f"{ACK_TOKEN}:{event_id}"


def _moment(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def delivery(order: dict[str, Any]) -> str:
    """``proven`` / ``unconfirmed`` / ``none`` -- what the ladder actually shows.

    ``proven`` means an attempt recorded a state that cannot exist without the
    characters having reached the conversation.  ``unconfirmed`` means an attempt
    only recorded input or ended with a note saying a send may have happened;
    that is neither proof of delivery nor proof that no send occurred.

    ``state_before_abandon`` is read as well, because abandoning an order
    overwrites ``state`` with ``ABANDONED`` and would otherwise delete the only
    place the delivery was recorded -- an action that erases a fact is worse than
    no action.  Measured on a hand-built order that reached ``MESSAGE_VISIBLE``
    without an attempt row: after the sign-off the verdict read ``delivery:
    none``, ``sent: false``, i.e. the abandonment had un-sent the message.
    """
    if not isinstance(order, dict):
        raise ValueError("order must be an object")
    attempts = [attempt for attempt in order.get("attempts") or [] if isinstance(attempt, dict)]
    for candidate in (order.get("state", ""), order.get("state_before_abandon", "")):
        if str(candidate) in SENT_STATES:
            return "proven"
    if any(str(attempt.get("state", "")) in SENT_STATES for attempt in attempts):
        return "proven"
    if any(str(candidate) in UNCONFIRMED_STATES
           for candidate in (order.get("state", ""), order.get("state_before_abandon", ""))):
        return "unconfirmed"
    if any(str(attempt.get("state", "")) in UNCONFIRMED_STATES for attempt in attempts):
        return "unconfirmed"
    if any(str(attempt.get("note", "")).startswith(UNCONFIRMED_NOTE) for attempt in attempts):
        return "unconfirmed"
    return "none"


def sent(order: dict[str, Any]) -> bool:
    """Whether anything was *proven* to reach this order's conversation.

    Deliberately narrow: the supervisor's hold uses this, and an order whose send
    is merely possible must not pin a task waiting for a reply that may have
    never been asked for.
    """
    return delivery(order) == "proven"


def abandoned(order: dict[str, Any]) -> dict[str, Any] | None:
    """The human sign-off that ended the wait, or ``None``.

    Returns the recorded facts rather than a boolean, for the same reason the
    verdict returns ``rejected`` instead of a bare ``False``: "abandoned" with no
    "by whom, when, why" is not something an operator can act on, and it is also
    not something an audit can rely on.
    """
    if not isinstance(order, dict):
        raise ValueError("order must be an object")
    if str(order.get("state", "")) != ABANDONED_STATE:
        return None
    return {
        "by": str(order.get("abandoned_by", "")),
        "at": str(order.get("abandoned_at", "")),
        "reason": str(order.get("abandon_reason", "")),
    }




def _strip_token(text: str, token: str) -> str:
    """Remove the ACK token from text for body-comparison purposes."""
    return text.replace(token, "")


def _is_own_text(line: str, own_text: str, token: str) -> bool:
    """True when the captured line is the order's own body echoed back.

    The order stores ``"text"`` (the message we typed into the client), and a
    UIA/OCR capture of the same window will include that text.  Without this
    guard, every order would satisfy its own token check at deposit time.

    Comparison is whitespace-insensitive: OCR inserts spaces between CJK
    glyphs, and the capture pipeline cleans some but not all of them.  The
    token itself is stripped from both sides before comparing, because the
    token is in the order body by design and its presence in the captured
    line is what triggered the candidate search.
    """
    if not own_text:
        return False
    clean_line = " ".join(line.split())
    clean_body = " ".join(own_text.split())
    if not clean_line or not clean_body:
        return False
    body_without_token = _strip_token(clean_body, token)
    line_without_token = _strip_token(clean_line, token)
    # The captured line may contain surrounding context (timestamp prefix,
    # reply chain) while still being our own body.  Substring check on the
    # body without token catches that; the reverse catches a bare echo.
    if body_without_token and body_without_token in line_without_token:
        return True
    if line_without_token and line_without_token in body_without_token:
        return True
    return False


def classify(event: dict[str, Any], *, token: str, session_id: str,
             created_at: Any, own_text: str = "",
             line: str = "") -> dict[str, Any]:
    """Judge one candidate event.  Returns ``accepted`` plus the reason it was not.

    Unknown role or direction is retained as rejected candidate evidence, not
    inferred to be an agent response just because it differs from our prompt.
    """
    row = {
        "event": str(event.get("id", "")),
        "role": str(event.get("role", "")),
        "direction": str(event.get("direction", "")),
        "session_id": str(event.get("session_id", "")),
        "recorded_at": str(event.get("recorded_at", "")),
        "accepted": False,
        "reason": "",
    }
    role = event.get("role", "unknown")
    direction = event.get("direction", "unknown")

    # --- Role guard (three-valued) ---
    if role in ("user", "system"):
        row["reason"] = "not_agent_role"
        return row
    if role == "assistant":
        pass  # explicit attribution, proceed to direction guard
    else:
        # role == "unknown" (or any unrecognised value): the body is required
        # to distinguish an incoming reply from our own echoed request.
        if not own_text:
            row["reason"] = "own_text_unavailable"
            return row
        if _is_own_text(line or "", own_text, token):
            row["reason"] = "own_text"
            return row
        row["reason"] = "role_unverified"
        return row

    # --- Direction guard (same three-valued pattern) ---
    if direction == "outgoing":
        if own_text and _is_own_text(line or "", own_text, token):
            row["reason"] = "own_text_outgoing"
            return row
        row["reason"] = "not_incoming"
        return row
    if direction != "incoming":
        row["reason"] = "direction_unverified"
        return row

    if not session_id:
        # Measured on the real inbox: 6 of 24 orders carry no session id, so this
        # branch decides their verdict forever.  Calling it ``foreign_session``
        # would claim the reply came from somewhere else, which we do not know --
        # and it would send an operator hunting through other windows for an
        # answer that could never be accepted.  The true statement is narrower:
        # nothing can be attributed to a conversation that was never recorded.
        row["reason"] = "session_unknown"
        return row
    if row["session_id"] != session_id:
        row["reason"] = "foreign_session"
        return row
    moment = _moment(row["recorded_at"])
    deposited = _moment(created_at)
    if moment is None:
        row["reason"] = "no_timestamp"
        return row
    if deposited is not None and moment <= deposited:
        row["reason"] = "stale"
        return row
    row["accepted"] = True
    return row


def _joined(event: dict[str, Any]) -> str:
    lines_list = event.get("added_lines") or []
    if isinstance(lines_list, str):
        lines_list = [lines_list]
    return "\n".join(str(line) for line in lines_list)


def verdict(order: dict[str, Any], *, events: list[dict[str, Any]],
            now: datetime | None = None) -> dict[str, Any]:
    """The single ACK judgement for one order.

    ``events`` is the transcript for this order's target, as recorded.  Nothing
    else is consulted: a screen snapshot, a composer draft or a process that is
    still running cannot produce an ACK, and pretending otherwise is how "the
    window is focused" gets promoted to "the agent is working".

    Token-less events still pass the same attribution guards and are reported as
    ``observed_replies`` when they look like genuine replies in the anchored
    session; ``reply_observed`` names that observation without touching
    ``accepted``, ``state`` or :func:`may_advance`.
    """
    if not isinstance(order, dict):
        raise ValueError("order must be an object")
    event_id = str(order.get("event_id", "")).strip()
    if not event_id:
        raise ValueError("order has no event_id")
    token = token_for(event_id)
    session_id = str(order.get("session_id", ""))
    created_at = order.get("created_at", "")
    own_text = str(order.get("text", ""))

    candidates = []
    observations = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        # Compare the full event delta, not only the token-bearing line: UIA/OCR
        # may split our multi-line prompt into several captured lines while the
        # ACK token appears on only one of them.
        joined = _joined(event)
        if token in joined:
            candidates.append(classify(event, token=token, session_id=session_id,
                                       created_at=created_at, own_text=own_text,
                                       line=joined))
            continue
        row = classify(event, token=token, session_id=session_id,
                       created_at=created_at, own_text=own_text, line=joined)
        if not row["accepted"]:
            continue
        if not joined.strip():
            # An event with no text delta is not a reply; only real captured
            # lines may count as an observation.
            continue
        # Without a token anchor nothing proves this line is not our own text
        # echoed back with the token dropped by OCR, so the self-echo guard is
        # applied here as well; a false "reply observed" is still a false fact.
        if own_text and _is_own_text(joined, own_text, token):
            continue
        observations.append(row)
    accepted = [row for row in candidates if row["accepted"]]
    reached = delivery(order)
    signoff = abandoned(order)
    if accepted:
        state = "acked"
    elif signoff is not None:
        # Still not an ACK, but no longer "waiting".  Reporting sent_unacked here
        # would leave a supervisor waiting for an answer to a question nobody is
        # asking any more -- and "abandoned" is the only state that lets the
        # consequence be "blocked for a human" instead of "done".
        state = "abandoned"
    elif reached == "proven":
        state = "sent_unacked"
    elif reached == "unconfirmed":
        # Not "waiting" and not "never sent": a fourth answer, because the two
        # existing ones would both be false claims about what happened.
        state = "submitted_unconfirmed"
    else:
        state = "not_sent"

    rejected = [row for row in candidates if not row["accepted"]]
    return {
        "schema": SCHEMA,
        "order_id": str(order.get("id", "")),
        "target": str(order.get("target", "")),
        "task": str(order.get("task", "")),
        "event_id": event_id,
        "token": token,
        "state": state,
        "accepted": bool(accepted),
        "sent": reached == "proven",
        "delivery": reached,
        "sent_at": str(created_at),
        "abandoned": signoff,
        # Two facts, neither hidden: a reply exists *and* a person ended the
        # wait.  ``late_ack`` names the combination so no reader has to derive
        # it from two fields and get it wrong; ``late_acks`` is what
        # ``commander`` recorded durably when it declined to move the order.
        "late_ack": bool(accepted) and signoff is not None,
        "late_acks": [dict(row) for row in order.get("late_acks") or []
                      if isinstance(row, dict)],
        "evidence": accepted[0] if accepted else None,
        "candidates": len(candidates),
        "rejected": rejected,
        "reason": "" if accepted else (rejected[0]["reason"] if rejected else ""),
        # Observation, not acceptance: token-less replies are reported so an
        # operator can look, and never counted toward the ACK guarantees.
        "reply_observed": bool(observations),
        "observation": OBSERVED_REPLY if observations else "",
        "observed_count": len(observations),
        "observed_replies": observations[:OBSERVED_LIMIT],
        "at": (now or datetime.now(timezone.utc)).isoformat(),
    }


def may_advance(value: dict[str, Any]) -> bool:
    """The rule the supervisor uses: no accepted ACK, no downstream progress.

    A sign-off outranks an ACK here even though both are on record.  The
    supervisor checks ``abandoned`` before this function, so in practice the
    guard is belt-and-braces; it is still written down because ``may_advance``
    is the documented answer to "may the DAG move", and "a machine event may
    revoke a human decision" is the one answer that must never come out of it.
    """
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        return False
    if value.get("abandoned") is not None:
        return False
    return value.get("accepted") is True
