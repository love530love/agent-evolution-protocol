"""CONVERGE: the fourth protocol primitive for convergence of agent findings.

This is a pure, deterministic prototype of the CONVERGE primitive proposed in
``docs/coordination/AEP_AS_HTTP_CODEBUDDY_FIRST_ANSWER_20261218.zh-CN.md``.
It is deliberately *advisory only*: it aggregates independent findings,
locates contradictions about the same proposition, and proposes discriminating
questions.  It never adopts a result, never authenticates an agent, and never
executes anything.

Why a primitive
---------------
The other primitives are PROPOSE (commit-reveal), WITNESS (evidence ladder) and
YIELD/TAKEOVER (handoff).  None expresses "many agents' outputs meet, disagree,
and a new candidate is forged and sent back to verification".  CONVERGE fills
that gap without deciding truth itself.

Contract properties
-------------------
* **pure** -- no filesystem, network, clock, random, subprocess or model call.
* **fail-closed** -- a claim without evidence cannot win a contradiction; it is
  recorded but never silently promoted.
* **anti-conformity** -- agreement is not evidence.  Two claims agreeing are
  reported as ``corroborated`` but still carry their evidence levels; identical
  text from many agents does not raise its grade.
* **recomputable** -- identical inputs yield byte-identical output; ids derive
  from canonical content, not from wall clock or randomness.
"""
from __future__ import annotations

import hashlib
import json
import re

SCHEMA = "aep-converge-v1"

#: Evidence ladder, weakest first.  A claim's weight is its position here.
EVIDENCE_LADDER = (
    "DEPOSITED", "MESSAGE_VISIBLE", "AGENT_ACK", "VERIFIED",
)

_AGENT = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_PROP = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")


def _canonical(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _claim_id(agent, proposition, value):
    raw = _canonical({"a": agent, "p": proposition, "v": value})
    return "C-" + hashlib.sha256(raw).hexdigest()[:12]


def _normalise_claim(raw):
    if not isinstance(raw, dict):
        raise ValueError("claim must be an object")
    required = ("agent", "proposition", "value", "evidence")
    missing = [key for key in required if key not in raw]
    if missing:
        raise ValueError("claim missing fields: " + ", ".join(sorted(missing)))
    agent = raw["agent"]
    proposition = raw["proposition"]
    value = raw["value"]
    evidence = raw["evidence"]
    if not isinstance(agent, str) or not _AGENT.fullmatch(agent):
        raise ValueError("invalid agent")
    if not isinstance(proposition, str) or not _PROP.fullmatch(proposition):
        raise ValueError("invalid proposition")
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise ValueError("invalid claim value")
    if not isinstance(evidence, str) or evidence not in EVIDENCE_LADDER:
        raise ValueError("invalid evidence level")
    note = raw.get("note", "")
    if not isinstance(note, str) or len(note) > 1024:
        raise ValueError("invalid note")
    return {
        "agent": agent,
        "proposition": proposition,
        "value": value.strip(),
        "evidence": evidence,
        "note": note,
    }


def _grade_weight(level):
    return EVIDENCE_LADDER.index(level)


def converge(claims):
    """Aggregate independent claims into contradictions and candidate questions.

    ``claims`` is a list of dicts with keys ``agent``, ``proposition``, ``value``,
    ``evidence`` (one of ``EVIDENCE_LADDER``) and optional ``note``.  Returns a
    JSON-serialisable envelope.  No claim is adopted; every disagreement becomes
    a *discriminating question* that a caller must answer with a real experiment.
    """
    if not isinstance(claims, (list, tuple)):
        raise ValueError("claims must be a list")
    normalised = [_normalise_claim(raw) for raw in claims]

    by_proposition = {}
    for claim in normalised:
        by_proposition.setdefault(claim["proposition"], []).append(claim)

    propositions = []
    candidates = []
    for proposition in sorted(by_proposition):
        group = by_proposition[proposition]
        values = {}
        for claim in group:
            values.setdefault(claim["value"], []).append(claim)

        views = []
        for value in sorted(values):
            supporters = values[value]
            best = max(supporters, key=lambda c: _grade_weight(c["evidence"]))
            view = {
                "value": value,
                "supporters": [c["agent"] for c in supporters],
                "top_evidence": best["evidence"],
                "claim_ids": [_claim_id(c["agent"], c["proposition"], c["value"])
                              for c in supporters],
            }
            views.append(view)

        distinct = len(values)
        status = "CORROBORATED" if distinct == 1 else "CONTRADICTION"

        # A contradiction is only actionable when at least two distinct values
        # carry evidence; single bare assertions do not become facts.
        evidenced_values = [v for v in values
                            if max(_grade_weight(c["evidence"]) for c in values[v]) > 0]
        actionable = distinct > 1 and len(evidenced_values) >= 2

        if actionable:
            question = {
                "question_id": "Q-" + hashlib.sha256(
                    _canonical({"p": proposition, "v": sorted(values)})).hexdigest()[:12],
                "proposition": proposition,
                "values": sorted(values),
                "status": "NEEDS_DISCRIMINATING_EXPERIMENT",
            }
            candidates.append(question)

        propositions.append({
            "proposition": proposition,
            "status": status,
            "distinct_values": distinct,
            "views": views,
            "actionable_contradiction": actionable,
        })

    return {
        "schema": SCHEMA,
        "claim_count": len(normalised),
        "propositions": propositions,
        "candidates": candidates,
        "adopted": [],
        "note": ("advisory_only: no result is adopted; agreement is not evidence; "
                 "answer each candidate question with a real experiment"),
    }
