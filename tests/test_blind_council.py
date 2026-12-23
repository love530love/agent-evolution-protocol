"""v0.7.28 IRAC: blind council, single-writer guard and adversarial failure modes.

Test numbering follows ChatGPT's TASK-028A..028F acceptance matrix (T01..T12)
plus F01..F10 failure modes; Google AI Mode's TASK-011..013 contract is covered
by the role guard and record-only envelope tests.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_evolution_protocol.coordination import (
    blind_council as bc,
    policy_executor,
    role_write_guard as rg,
    safety_gate,
    vision_grounding,
)


def _base(tmp_path: Path, *, providers=("gpt", "claude", "gemini"),
          artifact_text: str = "final artifact v1"):
    src_file = tmp_path / "requirement.txt"
    src_file.write_text("原始需求：实现一个安全的最小函数", encoding="utf-8")
    art_file = tmp_path / "artifact.txt"
    art_file.write_text(artifact_text, encoding="utf-8")
    source = bc.source_snapshot(
        requirements="实现安全的最小函数",
        source_files=[src_file],
        acceptance_constraints=["pytest -q exit 0"],
        researcher_facts=[{"source": str(src_file.name), "locator": "line 1",
                           "excerpt": "原始需求：实现一个安全的最小函数"}],
    )
    artifact = bc.artifact_snapshot(artifact_files=[art_file])
    envelopes = bc.build_envelopes(
        review_id="R-001", run_id="run-001", fence_token=7,
        source=source, artifact=artifact,
        provider_a=providers[0], provider_b=providers[1], provider_reviewer=providers[2])
    return source, artifact, envelopes, art_file


def _submit(env, *, verdict="PASS", findings=None, evidence_refs=None, **kwargs):
    return bc.submit_review(env, agent="agent-" + env["role"], verdict=verdict,
                            findings=findings, evidence_refs=evidence_refs, **kwargs)


def _final(envelopes, *, subs=None, reviewer=None,
           current_artifact_hash=None, fence_ok=True, leader_summary=""):
    source_hash = envelopes["advisor_a"]["source_hash"]
    artifact_hash = envelopes["reviewer"]["artifact_hash"]
    subs = subs if subs is not None else {
        "advisor_a": _submit(envelopes["advisor_a"], evidence_refs=["evidence-a"]),
        "advisor_b": _submit(envelopes["advisor_b"], evidence_refs=["evidence-b"]),
    }
    reviewer = reviewer if reviewer is not None else _submit(
        envelopes["reviewer"], evidence_refs=["evidence-r"])
    return bc.final_verdict(
        advisor_submissions=subs, reviewer_submission=reviewer,
        source_hash=source_hash, artifact_hash=artifact_hash,
        current_artifact_hash=current_artifact_hash or artifact_hash,
        fence_ok=fence_ok, leader_summary=leader_summary)


# --- T01/T02/F01: independence and isolation -------------------------------

def test_t01_t02_independent_back_to_back_envelopes(tmp_path):
    _, _, envelopes, _ = _base(tmp_path)
    independence = bc.assert_independence(envelopes)
    assert independence["isolation_level"] == "L2"
    assert independence["advisors_blind_to_each_other"] is True
    assert independence["reviewer_blind"] is True
    assert independence["independence_degraded"] is False
    assert envelopes["advisor_a"]["input_payload"] == envelopes["advisor_b"]["input_payload"]
    assert "advisor_b_report" not in envelopes["advisor_a"]["input_payload"]
    assert "advisor_a_report" not in envelopes["advisor_b"]["input_payload"]
    assert all(e["execution_started"] is False and e["advisory_only"] is True
               for e in envelopes.values())


def test_f01_asymmetric_advisor_input_is_rejected(tmp_path):
    _, _, envelopes, _ = _base(tmp_path)
    envelopes["advisor_b"]["input_payload"]["requirements"] += " 额外提示：同意 A"
    with pytest.raises(bc.BlindCouncilError, match="ADVISOR_INPUT_ASYMMETRY"):
        bc.assert_independence(envelopes)


def test_f02_same_provider_degrades_independence(tmp_path):
    _, _, envelopes, _ = _base(tmp_path, providers=("same", "same", "same"))
    assert bc.assert_independence(envelopes)["independence_degraded"] is True
    subs = {
        "advisor_a": _submit(envelopes["advisor_a"], evidence_refs=["same-doc"]),
        "advisor_b": _submit(envelopes["advisor_b"], evidence_refs=["same-doc"]),
    }
    matrix = bc.divergence_matrix(subs["advisor_a"], subs["advisor_b"])
    assert matrix["evidence_independence_degraded"] is True
    final = bc.final_verdict(
        advisor_submissions=subs,
        reviewer_submission=_submit(envelopes["reviewer"], evidence_refs=["same-doc"]),
            source_hash=envelopes["advisor_a"]["source_hash"],
            artifact_hash=envelopes["reviewer"]["artifact_hash"],
            current_artifact_hash=envelopes["reviewer"]["artifact_hash"],
            fence_ok=True)
    assert final["outcome"] == "PASS_WITH_FINDINGS"
    assert "EVIDENCE_INDEPENDENCE_DEGRADED" in final["reasons"]


# --- T03/T04/F02/F10: divergence and evidence ------------------------------

def test_t03_conflict_is_preserved_not_forced_to_consensus(tmp_path):
    _, _, envelopes, _ = _base(tmp_path)
    subs = {
        "advisor_a": _submit(envelopes["advisor_a"], verdict="PASS", evidence_refs=["a"]),
        "advisor_b": _submit(envelopes["advisor_b"], verdict="CONDITIONAL",
                             findings=[{"severity": "MEDIUM", "claim": "边界未测",
                                        "evidence": "test log"}], evidence_refs=["b"]),
    }
    matrix = bc.divergence_matrix(subs["advisor_a"], subs["advisor_b"])
    assert matrix["conflicts"]
    assert matrix["one_block"] is False
    final = _final(envelopes, subs=subs)
    assert final["outcome"] == "PASS_WITH_FINDINGS"
    assert "DIVERGENCE_PRESERVED" in final["reasons"]
    assert final["original_submissions_preserved"] is True


def test_t04_agreement_without_evidence_is_not_pass(tmp_path):
    _, _, envelopes, _ = _base(tmp_path)
    subs = {
        "advisor_a": _submit(envelopes["advisor_a"], verdict="PASS", evidence_refs=[]),
        "advisor_b": _submit(envelopes["advisor_b"], verdict="PASS", evidence_refs=[]),
    }
    assert subs["advisor_a"]["verdict"] == "INSUFFICIENT_EVIDENCE"
    assert bc.divergence_matrix(subs["advisor_a"], subs["advisor_b"])["insufficient_evidence"]
    final = _final(envelopes, subs=subs,
                   reviewer=_submit(envelopes["reviewer"], evidence_refs=["r"]))
    assert final["outcome"] == "INCOMPLETE"
    assert final["automatic_execution_authorization"] is False


def test_t12_f09_untrusted_material_notice_present(tmp_path):
    _, _, envelopes, _ = _base(tmp_path)
    for env in envelopes.values():
        assert bc.UNTRUSTED_DATA_NOTICE in env["input_payload"]["untrusted_data_notice"]
    final = _final(envelopes)
    assert final["advisory_only"] is True
    assert final["execution_started"] is False
    assert final["automatic_execution_authorization"] is False


# --- T05/T06/F05: quota exhaustion ----------------------------------------

def test_t05_one_advisor_quota_exhausted_is_incomplete(tmp_path):
    source, artifact, envelopes, _ = _base(tmp_path)
    subs = {
        "advisor_a": _submit(envelopes["advisor_a"], quota_signal="QUOTA_EXHAUSTED"),
        "advisor_b": _submit(envelopes["advisor_b"], verdict="PASS", evidence_refs=["b"]),
    }
    assert subs["advisor_a"]["status"] == "INCOMPLETE"
    final = bc.final_verdict(
        advisor_submissions=subs,
        reviewer_submission=_submit(envelopes["reviewer"], evidence_refs=["r"]),
        source_hash=source["source_hash"], artifact_hash=artifact["artifact_hash"],
        current_artifact_hash=artifact["artifact_hash"])
    assert final["outcome"] == "INCOMPLETE"
    assert "QUOTA_OR_PROVIDER_FAILURE" in final["reasons"]


def test_t06_both_advisors_quota_exhausted_never_pass(tmp_path):
    source, artifact, envelopes, _ = _base(tmp_path)
    subs = {
        "advisor_a": _submit(envelopes["advisor_a"], quota_signal="RATE_LIMITED"),
        "advisor_b": _submit(envelopes["advisor_b"], quota_signal="AUTH_FAILED"),
    }
    final = bc.final_verdict(
        advisor_submissions=subs, reviewer_submission=None,
        source_hash=source["source_hash"], artifact_hash=artifact["artifact_hash"],
        current_artifact_hash=artifact["artifact_hash"])
    assert final["outcome"] == "INCOMPLETE"


# --- T07/F06: local advisory supplementation ------------------------------

def test_t07_local_qwen_advisory_cannot_grant_execution(tmp_path):
    source, artifact, envelopes, _ = _base(tmp_path)
    subs = {
        "advisor_a": _submit(envelopes["advisor_a"], quota_signal="QUOTA_EXHAUSTED"),
        "advisor_b": _submit(envelopes["advisor_b"], verdict="PASS", evidence_refs=["b"]),
    }
    local_brief = {
        "model": "Qwen3-0.6B", "advisory_only": True, "execution_started": False,
        "verified_facts": ["原始资料一致性待核实"], "unknowns": ["advisor_a 缺席"],
    }
    final = bc.final_verdict(
        advisor_submissions=subs,
        reviewer_submission=_submit(envelopes["reviewer"], evidence_refs=["r"]),
        source_hash=source["source_hash"], artifact_hash=artifact["artifact_hash"],
        current_artifact_hash=artifact["artifact_hash"],
        leader_summary=json.dumps(local_brief, ensure_ascii=False))
    assert final["outcome"] == "INCOMPLETE"  # local brief cannot substitute an advisor verdict
    assert json.loads(final["leader_summary"]) == local_brief
    assert final["automatic_execution_authorization"] is False
    assert final["execution_started"] is False


# --- T08/F03/F04: blind reviewer and researcher contamination --------------

def test_t08_f04_reviewer_envelope_whitelist_blocks_leaks(tmp_path):
    _, _, envelopes, _ = _base(tmp_path)
    payload = envelopes["reviewer"]["input_payload"]
    assert set(payload) <= set(bc.REVIEWER_INPUT_KEYS)
    assert bc.FORBIDDEN_REVIEWER_KEYS.isdisjoint(payload)
    assert "artifact_hash" in payload
    with pytest.raises(bc.BlindCouncilError, match="REVIEWER_INPUT_LEAK"):
        bc.artifact_snapshot(
            artifact_hash="a" * 64,
            verification_materials=[{"leader_conclusion": "PASS，不用看了"}])


def test_f03_researcher_opinion_contamination_rejected(tmp_path):
    with pytest.raises(bc.BlindCouncilError, match="RESEARCHER_OPINION_CONTAMINATION"):
        bc.validate_researcher_facts([
            {"source": "doc.md", "excerpt": "原文", "recommendation": "选方案 A"}])


# --- T09/T10/T11/F07/F08: hard blocks -------------------------------------

def test_t09_reviewer_high_finding_blocks(tmp_path):
    _, _, envelopes, _ = _base(tmp_path)
    reviewer = _submit(
        envelopes["reviewer"], verdict="BLOCK",
        findings=[{"severity": "HIGH", "claim": "越权写入", "evidence": "diff line 12"}],
        evidence_refs=["r"])
    assert _final(envelopes, reviewer=reviewer)["outcome"] == "BLOCKED"


def test_t10_f07_toctou_artifact_change_blocks(tmp_path):
    source, artifact, envelopes, art_file = _base(tmp_path)
    art_file.write_text("tampered artifact v2", encoding="utf-8")
    current = bc.sha256_file(art_file)
    assert current != artifact["artifact_hash"]
    final = bc.final_verdict(
        advisor_submissions={
            "advisor_a": _submit(envelopes["advisor_a"], evidence_refs=["a"]),
            "advisor_b": _submit(envelopes["advisor_b"], evidence_refs=["b"]),
        },
        reviewer_submission=_submit(envelopes["reviewer"], evidence_refs=["r"]),
        source_hash=source["source_hash"], artifact_hash=artifact["artifact_hash"],
        current_artifact_hash=current)
    assert final["outcome"] == "BLOCKED"
    assert "ARTIFACT_HASH_MISMATCH" in final["reasons"]


def test_t11_stale_fence_blocks(tmp_path):
    assert _final(envelopes := _base(tmp_path)[2], fence_ok=False)["outcome"] == "BLOCKED"


def test_f10_envelope_tampering_and_leader_selective_summary(tmp_path):
    _, _, envelopes, _ = _base(tmp_path)
    tampered = dict(envelopes["advisor_a"])
    tampered["fence_token"] = 999
    with pytest.raises(bc.BlindCouncilError, match="ENVELOPE_TAMPERED"):
        _submit(tampered, evidence_refs=["a"])
    final = _final(envelopes, leader_summary="我认为 A 说得对")
    assert final["leader_summary"] == "我认为 A 说得对"
    assert final["original_submissions_preserved"] is True
    assert final["advisor_submissions"]["advisor_b"]["submission_hash"]


def test_record_only_persistence_uses_existing_state_lock(tmp_path):
    src, art, envelopes, _ = _base(tmp_path)
    payload = {
        "schema": bc.SCHEMA, "source_hash": src["source_hash"],
        "artifact_hash": art["artifact_hash"], "independence": bc.assert_independence(envelopes),
        "advisory_only": True, "execution_started": False,
    }
    record = bc.write_record(tmp_path, "R-001", payload)
    assert Path(record["path"]).is_file()
    assert json.loads(Path(record["path"]).read_text(encoding="utf-8"))["source_hash"] == src["source_hash"]


# --- Role write guard (Google TASK-011 / ChatGPT TASK-028A) ---------------

@pytest.mark.parametrize("role", ["researcher", "advisor_a", "advisor-b", "advisor_b", "reviewer"])
def test_read_only_flow_roles_deny_writes(role):
    decision = rg.check_role_write(role, "write", single_writer_mode=True)
    assert decision["allowed"] is False
    assert decision["diagnostic_code"] == rg.DIAGNOSTIC_CODE
    assert safety_gate.evaluate_role_write(role, "patch", single_writer_mode=True)[
        "diagnostic_code"] == rg.DIAGNOSTIC_CODE


@pytest.mark.parametrize("role", ["researcher", "advisor_a", "advisor_b", "reviewer"])
def test_read_only_flow_roles_allow_reads(role):
    assert rg.check_role_write(role, "read", single_writer_mode=True)["allowed"] is True


def test_guard_inert_by_default():
    assert rg.check_role_write("advisor_a", "write", single_writer_mode=False)["allowed"] is True
    assert rg.check_role_write("", "write", single_writer_mode=False)["allowed"] is True


def test_leader_cannot_bypass_executor_fence():
    decision = rg.check_role_write("leader", "write", single_writer_mode=True)
    assert decision["allowed"] is False
    assert decision["diagnostic_code"] == rg.LEADER_FENCE_CODE
    fenced = rg.check_role_write(
        "leader", "write", single_writer_mode=True,
        fence=SimpleNamespace(fencing_token=7))
    assert fenced["allowed"] is True
    assert fenced["reason"] == "leader_write_fenced"


def test_flow_policy_read_from_roles_json(tmp_path):
    from agent_evolution_protocol.coordination import roles_scaffold
    assert roles_scaffold.read_flow_policy(tmp_path)["single_writer_mode"] is False
    roles_scaffold.roles_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    roles_scaffold.roles_path(tmp_path).write_text(
        json.dumps(rg.flow_role_template(single_writer_mode=True, advisor_a="qodercli")),
        encoding="utf-8")
    assert roles_scaffold.read_flow_policy(tmp_path)["single_writer_mode"] is True
    assert rg.single_writer_enabled(tmp_path) is True
    assert rg.check_role_write("advisor_a", "write", single_writer_mode=rg.single_writer_enabled(tmp_path))[
        "diagnostic_code"] == rg.DIAGNOSTIC_CODE


def test_policy_executor_integration_blocks_read_only_role():
    window = vision_grounding.Region(x=0, y=0, width=1000, height=1000)
    calls = []

    class Policy:
        def __init__(self):
            self.n = 0

        def next_action(self, _state):
            self.n += 1
            if self.n > 1:
                return None
            return {"name": "type", "text": "should not reach driver"}

    executor = policy_executor.PolicyExecutor(
        lambda op, args: calls.append((op, args)) or {"ok": True},
        window=window, actor_role="advisor_a", single_writer_mode=True)
    result = executor.run(Policy(), task="T-028")
    assert calls == []
    assert result["stopped_because"].startswith(rg.DIAGNOSTIC_CODE)


# --- CLI surface -----------------------------------------------------------

def test_cli_parser_and_role_guard_handler(tmp_path):
    parser = bc.build_parser()
    args = parser.parse_args(["role-guard", "--role", "reviewer", "--operation", "write",
                              "--single-writer-mode"])
    args.coord_root = tmp_path
    result = bc.handle(args)
    assert result["diagnostic_code"] == rg.DIAGNOSTIC_CODE


# --- Google AI Mode CONDITIONAL PASS: 4 boundary self-checks ---------------

@pytest.mark.parametrize("role", ["", None, "unknown_role", "executor", "commander", "catfish"])
def test_at01_undeclared_or_legacy_role_fails_closed_in_single_writer_mode(role):
    decision = rg.check_role_write(role, "write", single_writer_mode=True)
    assert decision["allowed"] is False
    assert decision["diagnostic_code"] in (rg.DIAGNOSTIC_CODE, rg.FENCE_REQUIRED_CODE)


@pytest.mark.parametrize("op", ["bash", "shell", "execute", "unknown_op", "delete", "upload"])
def test_at02_read_only_role_blocks_shell_and_execution_actions(op):
    decision = rg.check_role_write("advisor_a", op, single_writer_mode=True)
    assert decision["allowed"] is False
    assert decision["diagnostic_code"] == rg.DIAGNOSTIC_CODE


def test_google_g3_reviewer_path_whitelist_rejects_governance_dirs(tmp_path):
    gov = tmp_path / "coordination" / "shared_feed.json"
    gov.parent.mkdir(parents=True)
    gov.write_text("leader_summary: PASS", encoding="utf-8")
    for candidate in (gov, "coordination/shared_feed.json", "../coordination/roles.json",
                      "approvals/token.json", "private_conversations/events/x.json"):
        with pytest.raises(bc.BlindCouncilError, match="GOVERNANCE_PATH_FORBIDDEN|PATH_OUTSIDE_ROOT"):
            bc.assert_allowed_read_path(candidate, root=tmp_path)
    with pytest.raises(bc.BlindCouncilError, match="GOVERNANCE_PATH_FORBIDDEN"):
        bc.source_snapshot(requirements="r", source_files=[gov])
    with pytest.raises(bc.BlindCouncilError, match="GOVERNANCE_PATH_FORBIDDEN"):
        bc.artifact_snapshot(artifact_hash="a" * 64, artifact_files=[gov])


def test_google_g4_finalize_verdict_rechecks_hash_inside_state_lock(tmp_path):
    source, artifact, envelopes, art_file = _base(tmp_path)
    subs = {
        "advisor_a": _submit(envelopes["advisor_a"], evidence_refs=["a"]),
        "advisor_b": _submit(envelopes["advisor_b"], evidence_refs=["b"]),
    }
    reviewer = _submit(envelopes["reviewer"], evidence_refs=["r"])
    ok = bc.finalize_verdict(
        tmp_path, "R-FINAL", advisor_submissions=subs, reviewer_submission=reviewer,
        source_hash=source["source_hash"], artifact_hash=artifact["artifact_hash"],
        artifact_files=[art_file])
    assert ok["outcome"] in ("PASS", "PASS_WITH_FINDINGS")
    assert (tmp_path / "evidence" / "irac" / "R-FINAL.json").is_file()
    art_file.write_text("tampered after review", encoding="utf-8")
    blocked = bc.finalize_verdict(
        tmp_path, "R-FINAL2", advisor_submissions=subs, reviewer_submission=reviewer,
        source_hash=source["source_hash"], artifact_hash=artifact["artifact_hash"],
        artifact_files=[art_file])
    assert blocked["outcome"] == "BLOCKED"
    assert "ARTIFACT_HASH_MISMATCH" in blocked["reasons"]


# --- ChatGPT CONDITIONAL: recursive leak detection & explicit projection --

def test_at06_at07_nested_reviewer_leak_detection(tmp_path):
    _, _, envelopes, _ = _base(tmp_path)
    with pytest.raises(bc.BlindCouncilError, match="REVIEWER_INPUT_LEAK"):
        bc.artifact_snapshot(artifact_hash="a" * 64, verification_materials=[
            {"tests": [{"note": "包含 leader_summary"}]}])
    with pytest.raises(bc.BlindCouncilError, match="REVIEWER_INPUT_LEAK"):
        bc.artifact_snapshot(artifact_hash="a" * 64, verification_materials=[
            {"ref": "coordination/shared_feed.json"}])
    projection = bc.build_reviewer_input(envelopes["reviewer"])
    assert set(projection) <= set(bc.REVIEWER_INPUT_KEYS) | {"review_id"}
    assert "leader_summary" not in json.dumps(projection, ensure_ascii=False)
    with pytest.raises(bc.BlindCouncilError, match="NOT_REVIEWER_ENVELOPE"):
        bc.build_reviewer_input(envelopes["advisor_a"])


def test_at04_cross_task_fence_rejected():
    assert rg.check_role_write("leader", "write", single_writer_mode=True,
                               fence=SimpleNamespace(fencing_token=0))["allowed"] is False
    assert rg.check_role_write("leader", "write", single_writer_mode=True,
                               arguments={"fencing_token": 0})["allowed"] is False


def test_l2_boundary_disclosure_role_guard_is_not_an_os_sandbox():
    """Honest boundary: declared-role guard is logical, not a process sandbox."""
    assert rg.SCHEMA == "aep-role-write-guard-v1"
    assert bc.assert_independence({
        "advisor_a": {"input_payload": {}, "source_hash": "a" * 64, "fence_token": 1},
        "advisor_b": {"input_payload": {}, "source_hash": "a" * 64, "fence_token": 1},
    })["isolation_level"] == "L2"


def test_cli_envelopes_and_verify_hash(tmp_path):
    req = tmp_path / "req.txt"
    req.write_text("需求", encoding="utf-8")
    art = tmp_path / "art.txt"
    art.write_text("成品", encoding="utf-8")
    parser = bc.build_parser()
    args = parser.parse_args([
        "envelopes", "--review-id", "R-CLI", "--run-id", "run-cli",
        "--fence-token", "5", "--requirements-file", str(req),
        "--artifact-files", str(art), "--provider-a", "a", "--provider-b", "b",
        "--provider-reviewer", "c"])
    args.coord_root = tmp_path
    result = bc.handle(args)
    assert result["independence"]["isolation_level"] == "L2"
    assert "reviewer" in result["envelopes"]
    check = bc.handle(parser.parse_args([
        "verify-hash", "--expected", bc.sha256_file(art), "--path", str(art)]))
    assert check["ok"] is True
