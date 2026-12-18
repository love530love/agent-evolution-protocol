"""Tests for the CONVERGE primitive prototype."""
import json

import pytest

from agent_evolution_protocol.federation import convergence


def claim(agent, proposition, value, evidence="AGENT_ACK", note=""):
    return {"agent": agent, "proposition": proposition, "value": value,
            "evidence": evidence, "note": note}


def test_agreement_is_corroborated_but_not_adopted():
    out = convergence.converge([
        claim("qoder", "build.ok", "true"),
        claim("codex", "build.ok", "true"),
    ])
    prop = out["propositions"][0]
    assert prop["status"] == "CORROBORATED"
    assert out["candidates"] == []
    assert out["adopted"] == []
    assert prop["views"][0]["top_evidence"] == "AGENT_ACK"


def test_contradiction_becomes_discriminating_question():
    out = convergence.converge([
        claim("a", "kernel.valid", "true", "VERIFIED"),
        claim("b", "kernel.valid", "false", "VERIFIED"),
    ])
    prop = out["propositions"][0]
    assert prop["status"] == "CONTRADICTION"
    assert prop["actionable_contradiction"] is True
    assert out["candidates"][0]["status"] == "NEEDS_DISCRIMINATING_EXPERIMENT"
    assert out["adopted"] == []


def test_agreement_does_not_raise_evidence_grade():
    out = convergence.converge([
        claim("a", "x.fact", "1", "DEPOSITED"),
        claim("b", "x.fact", "1", "DEPOSITED"),
        claim("c", "x.fact", "1", "DEPOSITED"),
    ])
    view = out["propositions"][0]["views"][0]
    assert view["top_evidence"] == "DEPOSITED"
    assert len(view["supporters"]) == 3


def test_unevidenced_contradiction_is_not_actionable():
    out = convergence.converge([
        claim("a", "x.fact", "1", "DEPOSITED"),
        claim("b", "x.fact", "2", "DEPOSITED"),
    ])
    assert out["propositions"][0]["status"] == "CONTRADICTION"
    assert out["propositions"][0]["actionable_contradiction"] is False
    assert out["candidates"] == []


def test_grouping_by_proposition_and_recompute_stability():
    claims = [
        claim("a", "z.prop", "2", "AGENT_ACK"),
        claim("b", "a.prop", "1", "VERIFIED"),
    ]
    first = json.dumps(convergence.converge(claims), sort_keys=True)
    second = json.dumps(convergence.converge(claims), sort_keys=True)
    assert first == second
    out = json.loads(first)
    assert [p["proposition"] for p in out["propositions"]] == ["a.prop", "z.prop"]


def test_top_evidence_wins_within_same_value():
    out = convergence.converge([
        claim("a", "x.fact", "1", "MESSAGE_VISIBLE"),
        claim("b", "x.fact", "1", "VERIFIED"),
    ])
    assert out["propositions"][0]["views"][0]["top_evidence"] == "VERIFIED"


@pytest.mark.parametrize("bad", [
    None,
    {"agent": "A", "proposition": "x", "value": "1", "evidence": "VERIFIED"},
    {"agent": "a", "proposition": "x", "value": "1", "evidence": "GUESS"},
])
def test_invalid_claim_fails_closed(bad):
    with pytest.raises(ValueError):
        convergence.converge([bad])
