"""Claim Gate and Convergence Gate policy tests (TASK-003A, v0.7.26).

Pure policy tests: no filesystem, no clock, no evolution_loop wiring.  They
cover ChatGPT's P0 negative matrix and Google's convergence/override rules.
"""
from __future__ import annotations

import copy
import json
import unittest

from agent_evolution_protocol.coordination import convergence_gate as cg


def _gate(status="VALID", **extra):
    record = {"status": status, "reason_code": "EVIDENCE_VALID",
              "audit_tag": "evidence_valid", "legacy_exempt": False}
    record.update(extra)
    return record


def _claim(**overrides):
    base = {"task_id": "TASK-1", "agent": "qoder", "claimed_success": True,
            "attempt_id": "attempt-1", "run_id": "run-1"}
    base.update(overrides)
    return base


def _execution(**overrides):
    base = {"task_id": "TASK-1", "agent": "qoder", "attempt_id": "attempt-1",
            "run_id": "run-1", "state": "SUCCEEDED", "exit_code": 0,
            "failure_records": [], "adapter_reliable": True,
            "structured_outcome": None}
    base.update(overrides)
    return base


def _snapshot(**overrides):
    base = {
        "task_id": "TASK-1",
        "round_id": "TASK-1-R1",
        "status": "OPEN",
        "target_met": True,
        "latest_challenge": {
            "round_id": "TASK-1-R1",
            "status": "VERIFIED",
            "heterogeneous": True,
            "blocking": False,
            "audit_tag": "evidence_valid",
            "legacy_exempt": False,
        },
        "blockers": [],
        "independence_violation": False,
    }
    base.update(overrides)
    return base


class TestEvidenceGateConsumption(unittest.TestCase):
    def test_only_valid_non_legacy_gate_is_trusted(self):
        self.assertTrue(cg.evidence_gate_trusted(_gate("VALID")))
        for status in ("MISSING", "INVALID", "INDEPENDENCE_VIOLATION",
                       "UNKNOWN", "", None):
            self.assertFalse(cg.evidence_gate_trusted(_gate(status)))
        self.assertFalse(cg.evidence_gate_trusted(None))
        self.assertFalse(cg.evidence_gate_trusted(
            _gate("VALID", legacy_exempt=True)))
        self.assertFalse(cg.evidence_gate_trusted(
            _gate("VALID", audit_tag="legacy_unverified")))

    def test_claim_gate_does_not_revalidate_manifests(self):
        # The module only consumes the persisted record: an unknown extra
        # key such as evidence_ref is ignored, not re-verified.
        gate = _gate("VALID", manifest_sha256="0" * 64,
                     evidence_ref={"run_id": "run-1"})
        result = cg.evaluate_claim(_claim(), _execution(), gate)
        self.assertEqual(result["verdict"], cg.CLAIM_CONSISTENT)


class TestClaimGate(unittest.TestCase):
    def test_consistent_claim(self):
        result = cg.evaluate_claim(_claim(), _execution(), _gate("VALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONSISTENT)
        self.assertEqual(result["reason_code"], "CLAIM_CONSISTENT")
        self.assertTrue(result["accepted"])
        self.assertTrue(result["evidence_trusted"])
        self.assertEqual(result["conflicts"], [])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["gate"], "claim")
        self.assertEqual(result["schema"], cg.SCHEMA_VERSION)

    def test_nonzero_exit_code_contradicts_success_claim(self):
        result = cg.evaluate_claim(
            _claim(), _execution(exit_code=1), _gate("VALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        self.assertEqual(result["reason_code"], "NONZERO_EXIT_CODE")
        self.assertFalse(result["accepted"])
        self.assertIn("NONZERO_EXIT_CODE", result["conflicts"])

    def test_failure_record_contradicts_success_claim(self):
        result = cg.evaluate_claim(
            _claim(), _execution(failure_records=[{"at": "t0"}]),
            _gate("VALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        self.assertEqual(result["reason_code"], "FAILURE_RECORDED")

    def test_malformed_non_empty_failure_records_still_contradict(self):
        for bad in ({"error": "boom"}, "boom", 1, ["x"]):
            with self.subTest(bad=bad):
                result = cg.evaluate_claim(
                    _claim(), _execution(failure_records=bad),
                    _gate("VALID"))
                self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
                self.assertIn("FAILURE_RECORDED", result["conflicts"])

    def test_empty_failure_record_shapes_are_consistent(self):
        for empty in (None, [], (), {}, ""):
            with self.subTest(empty=empty):
                result = cg.evaluate_claim(
                    _claim(), _execution(failure_records=empty),
                    _gate("VALID"))
                self.assertEqual(result["verdict"], cg.CLAIM_CONSISTENT)

    def test_conflicting_execution_states_contradict_success_claim(self):
        for state in ("RUNNING", "TIMEOUT", "FAILED", "CANCELLED",
                      "KILLED", "FENCED"):
            with self.subTest(state=state):
                result = cg.evaluate_claim(
                    _claim(), _execution(state=state), _gate("VALID"))
                self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
                self.assertIn("EXECUTION_STATE_CONFLICT", result["conflicts"])

    def test_structured_failure_contradicts_success_claim(self):
        result = cg.evaluate_claim(
            _claim(), _execution(structured_outcome="failure"),
            _gate("VALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        self.assertIn("STRUCTURED_OUTCOME_FAILURE", result["conflicts"])

    def test_attempt_id_mismatch_is_rejected(self):
        # claim vs execution
        result = cg.evaluate_claim(
            _claim(attempt_id="attempt-1"),
            _execution(attempt_id="attempt-2"), _gate("VALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        self.assertEqual(result["reason_code"], "ATTEMPT_MISMATCH")
        # execution vs expected current attempt (stale attempt)
        result = cg.evaluate_claim(
            _claim(), _execution(), _gate("VALID"),
            expected_attempt_id="attempt-current")
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        self.assertEqual(result["reason_code"], "ATTEMPT_MISMATCH")

    def test_run_id_mismatch_is_rejected(self):
        result = cg.evaluate_claim(
            _claim(run_id="run-1"), _execution(run_id="run-2"),
            _gate("VALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        self.assertEqual(result["reason_code"], "RUN_ID_MISMATCH")

    def test_missing_execution_record_fields_are_incomplete(self):
        result = cg.evaluate_claim(
            _claim(attempt_id="", run_id=""),
            _execution(attempt_id="", run_id="", exit_code=None),
            _gate("VALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_INCOMPLETE)
        self.assertIn("MISSING_ATTEMPT_ID", result["missing"])
        self.assertIn("MISSING_RUN_ID", result["missing"])
        self.assertIn("MISSING_EXIT_STATUS", result["missing"])
        self.assertFalse(result["accepted"])

    def test_exit_code_zero_alone_is_not_success(self):
        # Without a persisted VALID evidence gate, exit_code=0 is incomplete.
        result = cg.evaluate_claim(_claim(), _execution(), None)
        self.assertEqual(result["verdict"], cg.CLAIM_INCOMPLETE)
        self.assertEqual(result["reason_code"], "MISSING_EVIDENCE_GATE")
        result = cg.evaluate_claim(_claim(), _execution(), _gate("MISSING"))
        self.assertEqual(result["verdict"], cg.CLAIM_INCOMPLETE)
        self.assertEqual(result["reason_code"], "EVIDENCE_MISSING")

    def test_invalid_and_independence_violation_contradict(self):
        result = cg.evaluate_claim(
            _claim(), _execution(), _gate("INVALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        self.assertEqual(result["reason_code"], "EVIDENCE_INVALID")
        result = cg.evaluate_claim(
            _claim(), _execution(), _gate("INDEPENDENCE_VIOLATION"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        self.assertEqual(result["reason_code"], "EVIDENCE_INDEPENDENCE_VIOLATION")

    def test_unknown_evidence_gate_never_becomes_success(self):
        result = cg.evaluate_claim(_claim(), _execution(), _gate("UNKNOWN"))
        self.assertEqual(result["verdict"], cg.CLAIM_UNKNOWN)
        self.assertEqual(result["reason_code"], "EVIDENCE_UNKNOWN")
        self.assertFalse(result["accepted"])

    def test_legacy_unverified_is_never_promoted(self):
        for gate in (
            _gate("UNKNOWN", audit_tag="legacy_unverified"),
            _gate("UNKNOWN", legacy_exempt=True),
            # Even a legacy record forged as VALID stays untrusted.
            _gate("VALID", audit_tag="legacy_unverified"),
            _gate("VALID", legacy_exempt=True),
        ):
            with self.subTest(gate=gate):
                result = cg.evaluate_claim(_claim(), _execution(), gate)
                self.assertEqual(result["verdict"], cg.CLAIM_UNKNOWN)
                self.assertEqual(result["reason_code"], "LEGACY_UNVERIFIED")
                self.assertTrue(result["legacy_unverified"])
                self.assertFalse(result["evidence_trusted"])
                self.assertFalse(result["accepted"])

    def test_legacy_with_hard_failure_still_contradicts(self):
        gate = _gate("UNKNOWN", audit_tag="legacy_unverified")
        result = cg.evaluate_claim(
            _claim(), _execution(exit_code=3), gate)
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        self.assertEqual(result["reason_code"], "NONZERO_EXIT_CODE")

    def test_unreliable_adapter_exit_zero_is_unknown(self):
        result = cg.evaluate_claim(
            _claim(), _execution(adapter_reliable=False), _gate("VALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_UNKNOWN)
        self.assertEqual(result["reason_code"], "ADAPTER_UNRELIABLE")
        self.assertFalse(result["accepted"])

    def test_false_like_adapter_flags_are_not_reliable(self):
        for bad in ("false", 0):
            with self.subTest(bad=bad):
                result = cg.evaluate_claim(
                    _claim(), _execution(adapter_reliable=bad),
                    _gate("VALID"))
                self.assertEqual(result["verdict"], cg.CLAIM_UNKNOWN)
                self.assertEqual(result["reason_code"], "ADAPTER_UNRELIABLE")

    def test_unreliable_adapter_with_structured_success_is_consistent(self):
        result = cg.evaluate_claim(
            _claim(),
            _execution(adapter_reliable=False, structured_outcome="success"),
            _gate("VALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONSISTENT)

    def test_non_success_claim_is_consistent(self):
        result = cg.evaluate_claim(
            _claim(claimed_success=False),
            _execution(state="FAILED", exit_code=2), _gate("MISSING"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONSISTENT)
        self.assertEqual(result["reason_code"], "NOT_A_SUCCESS_CLAIM")
        self.assertTrue(result["accepted"])

    def test_invalid_exit_code_type_is_incomplete(self):
        for bad in ("0", 0.0, True, []):
            with self.subTest(bad=bad):
                result = cg.evaluate_claim(
                    _claim(), _execution(exit_code=bad), _gate("VALID"))
                self.assertEqual(result["verdict"], cg.CLAIM_INCOMPLETE)
                self.assertIn("INVALID_EXIT_CODE", result["missing"])

    def test_all_conflicts_are_reported_with_first_as_reason(self):
        result = cg.evaluate_claim(
            _claim(attempt_id="attempt-x"),
            _execution(exit_code=2, failure_records=[{"id": 1}],
                       attempt_id="attempt-1", run_id="run-9"),
            _gate("INVALID"))
        self.assertEqual(result["verdict"], cg.CLAIM_CONTRADICTED)
        for token in ("NONZERO_EXIT_CODE", "FAILURE_RECORDED",
                      "ATTEMPT_MISMATCH", "RUN_ID_MISMATCH",
                      "EVIDENCE_INVALID"):
            self.assertIn(token, result["conflicts"])
        self.assertEqual(result["reason_code"], result["conflicts"][0])

    def test_claim_and_execution_must_be_mappings(self):
        with self.assertRaises(cg.ClaimGateError):
            cg.evaluate_claim("bad", _execution(), _gate("VALID"))
        with self.assertRaises(cg.ClaimGateError):
            cg.evaluate_claim(_claim(), None, _gate("VALID"))

    def test_evaluate_claim_is_pure_and_deterministic(self):
        claim, execution, gate = _claim(), _execution(), _gate("VALID")
        before = (copy.deepcopy(claim), copy.deepcopy(execution),
                  copy.deepcopy(gate))
        first = cg.evaluate_claim(claim, execution, gate)
        second = cg.evaluate_claim(claim, execution, gate)
        self.assertEqual(first, second)
        self.assertEqual((claim, execution, gate), before)
        json.dumps(first, ensure_ascii=False)


class TestConvergenceGate(unittest.TestCase):
    def test_verified_is_not_converged_done(self):
        result = cg.evaluate_convergence(_snapshot(target_met=False))
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "TARGET_NOT_MET")
        self.assertFalse(result["converged"])
        self.assertTrue(result["auto_evolution"])

    def test_converged_done_requires_all_criteria(self):
        result = cg.evaluate_convergence(_snapshot())
        self.assertEqual(result["status"], cg.CONVERGED_DONE)
        self.assertEqual(result["reason_code"], "CONVERGENCE_CRITERIA_MET")
        self.assertTrue(result["converged"])
        self.assertFalse(result["auto_evolution"])

    def test_unverified_or_missing_challenge_needs_challenge(self):
        for challenge, reason in (
            (None, "NO_CHALLENGE_RESULT"),
            ({"round_id": "TASK-1-R1", "status": "PENDING",
              "heterogeneous": True}, "CHALLENGE_NOT_VERIFIED"),
            ({"round_id": "TASK-1-R1", "status": "REJECTED",
              "heterogeneous": True}, "CHALLENGE_NOT_VERIFIED"),
        ):
            with self.subTest(reason=reason):
                snap = _snapshot()
                if challenge is None:
                    snap["latest_challenge"] = None
                else:
                    snap["latest_challenge"] = challenge
                result = cg.evaluate_convergence(snap)
                self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
                self.assertEqual(result["reason_code"], reason)
                self.assertTrue(result["auto_evolution"])

    def test_homogeneous_challenge_does_not_converge(self):
        snap = _snapshot()
        snap["latest_challenge"] = dict(snap["latest_challenge"],
                                        heterogeneous=False)
        result = cg.evaluate_convergence(snap)
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "CHALLENGE_NOT_HETEROGENEOUS")

    def test_missing_heterogeneous_flag_fails_closed(self):
        snap = _snapshot()
        challenge = dict(snap["latest_challenge"])
        challenge.pop("heterogeneous")
        snap["latest_challenge"] = challenge
        result = cg.evaluate_convergence(snap)
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "CHALLENGE_NOT_HETEROGENEOUS")

    def test_blockers_and_independence_block_convergence(self):
        result = cg.evaluate_convergence(
            _snapshot(blockers=["pending-review"]))
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "UNRESOLVED_BLOCKERS")
        self.assertFalse(result["auto_evolution"])
        result = cg.evaluate_convergence(
            _snapshot(independence_violation=True))
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "INDEPENDENCE_VIOLATION")
        self.assertFalse(result["auto_evolution"])

    def test_independence_violation_blocks_auto_evolution_before_target(self):
        result = cg.evaluate_convergence(
            _snapshot(target_met=False, independence_violation=True))
        self.assertEqual(result["reason_code"], "INDEPENDENCE_VIOLATION")
        self.assertFalse(result["auto_evolution"])
        self.assertFalse(result["converged"])

    def test_missing_round_ids_fail_closed(self):
        result = cg.evaluate_convergence(_snapshot(round_id=""))
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "MISSING_ROUND_ID")
        snap = _snapshot()
        challenge = dict(snap["latest_challenge"])
        challenge.pop("round_id")
        snap["latest_challenge"] = challenge
        result = cg.evaluate_convergence(snap)
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "CHALLENGE_ROUND_UNKNOWN")

    def test_string_false_flags_do_not_count_as_true(self):
        result = cg.evaluate_convergence(_snapshot(target_met="false"))
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "TARGET_NOT_MET")
        snap = _snapshot()
        snap["latest_challenge"] = dict(snap["latest_challenge"],
                                        heterogeneous="false")
        result = cg.evaluate_convergence(snap)
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "CHALLENGE_NOT_HETEROGENEOUS")

    def test_legacy_challenge_never_counts_as_verified(self):
        snap = _snapshot()
        snap["latest_challenge"] = {
            "round_id": "TASK-1-R1", "status": "VERIFIED",
            "heterogeneous": True, "blocking": False,
            "audit_tag": "legacy_unverified", "legacy_exempt": False,
        }
        result = cg.evaluate_convergence(snap)
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"],
                         "LEGACY_UNVERIFIED_NOT_TRUSTED")
        self.assertTrue(result["legacy_unverified"])
        self.assertFalse(result["auto_evolution"])

    def test_challenge_from_another_round_does_not_count(self):
        snap = _snapshot()
        snap["latest_challenge"] = dict(snap["latest_challenge"],
                                        round_id="TASK-1-R0")
        result = cg.evaluate_convergence(snap)
        self.assertEqual(result["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(result["reason_code"], "CHALLENGE_FROM_OTHER_ROUND")

    def test_converged_done_is_sticky_against_late_events(self):
        snap = _snapshot(status=cg.CONVERGED_DONE, target_met=False,
                         blockers=["late"], independence_violation=True)
        result = cg.evaluate_convergence(snap)
        self.assertEqual(result["status"], cg.CONVERGED_DONE)
        self.assertEqual(result["reason_code"], "ALREADY_CONVERGED")
        self.assertFalse(result["auto_evolution"])

    def test_evaluate_convergence_is_pure(self):
        snap = _snapshot()
        before = copy.deepcopy(snap)
        first = cg.evaluate_convergence(snap)
        second = cg.evaluate_convergence(snap)
        self.assertEqual(first, second)
        self.assertEqual(snap, before)
        json.dumps(first, ensure_ascii=False)

    def test_non_mapping_snapshot_is_rejected(self):
        with self.assertRaises(cg.ConvergenceGateError):
            cg.evaluate_convergence(["not", "a", "mapping"])


class TestChallengeDerivation(unittest.TestCase):
    def test_open_round_verified_event_can_derive(self):
        result = cg.should_derive_challenge(
            {"round_id": "TASK-1-R1", "status": "OPEN"},
            {"round_id": "TASK-1-R1", "verified": True,
             "evidence_gate": _gate("VALID")})
        self.assertTrue(result["derive"])
        self.assertEqual(result["reason_code"], "CHALLENGE_ELIGIBLE")

    def test_converged_round_never_derives(self):
        result = cg.should_derive_challenge(
            {"round_id": "TASK-1-R1", "status": cg.CONVERGED_DONE},
            {"round_id": "TASK-1-R1", "verified": True,
             "evidence_gate": _gate("VALID")})
        self.assertFalse(result["derive"])
        self.assertEqual(result["reason_code"], "ROUND_ALREADY_CONVERGED")

    def test_stale_round_event_does_not_pollute_new_round(self):
        # Old round TASK-1-R1 converged; a new round R2 was forced.  A late
        # event carrying the old round id must not derive into R2.
        result = cg.should_derive_challenge(
            {"round_id": "TASK-1-R2", "status": "OPEN"},
            {"round_id": "TASK-1-R1", "verified": True,
             "evidence_gate": _gate("VALID")})
        self.assertFalse(result["derive"])
        self.assertEqual(result["reason_code"], "STALE_ROUND_EVENT")

    def test_legacy_or_untrusted_evidence_never_derives(self):
        for event, reason in (
            ({"round_id": "TASK-1-R1", "verified": True,
              "legacy_unverified": True}, "LEGACY_UNVERIFIED_NOT_TRUSTED"),
            ({"round_id": "TASK-1-R1", "verified": True,
              "legacy_exempt": True, "evidence_gate": _gate("VALID")},
             "LEGACY_UNVERIFIED_NOT_TRUSTED"),
            ({"round_id": "TASK-1-R1", "verified": True,
              "audit_tag": "legacy_unverified",
              "evidence_gate": _gate("VALID")},
             "LEGACY_UNVERIFIED_NOT_TRUSTED"),
            ({"round_id": "TASK-1-R1", "verified": True,
              "evidence_gate": _gate("UNKNOWN",
                                     audit_tag="legacy_unverified")},
             "LEGACY_UNVERIFIED_NOT_TRUSTED"),
            ({"round_id": "TASK-1-R1", "verified": True,
              "evidence_gate": _gate("INVALID")}, "EVENT_EVIDENCE_UNTRUSTED"),
            ({"round_id": "TASK-1-R1", "verified": False,
              "evidence_gate": _gate("VALID")}, "EVENT_NOT_VERIFIED"),
        ):
            with self.subTest(reason=reason, event=event):
                result = cg.should_derive_challenge(
                    {"round_id": "TASK-1-R1", "status": "OPEN"}, event)
                self.assertFalse(result["derive"])
                self.assertEqual(result["reason_code"], reason)

    def test_derivation_without_round_id_on_event_uses_active_round(self):
        result = cg.should_derive_challenge(
            {"round_id": "TASK-1-R1", "status": "OPEN"},
            {"verified": True})
        self.assertTrue(result["derive"])
        self.assertEqual(result["round_id"], "TASK-1-R1")
        # An event without a round id is attributed to the active round.
        result = cg.should_derive_challenge(
            {"round_id": "TASK-1-R2", "status": "OPEN"},
            {"verified": True}, current_round_id="TASK-1-R2")
        self.assertTrue(result["derive"])
        self.assertEqual(result["round_id"], "TASK-1-R2")


class TestForceRound(unittest.TestCase):
    def test_next_round_id_increments_and_skips_existing(self):
        self.assertEqual(cg.next_round_id("TASK-1", []), "TASK-1-R1")
        self.assertEqual(
            cg.next_round_id("TASK-1", ["TASK-1-R1", "TASK-1-R2"]),
            "TASK-1-R3")
        self.assertEqual(
            cg.next_round_id("TASK-1", ["TASK-1-R3", "TASK-1-R1"]),
            "TASK-1-R4")
        with self.assertRaises(cg.ForceRoundRejected):
            cg.next_round_id("", [])

    def test_force_round_creates_new_round_with_full_audit(self):
        old = {"task_id": "TASK-1", "round_id": "TASK-1-R1",
               "status": cg.CONVERGED_DONE, "history": []}
        before = copy.deepcopy(old)
        created = cg.force_round(
            old, actor="qoder", reason="user asked for another falsification",
            now="2026-12-23T04:00:00+00:00",
            existing_round_ids=["TASK-1-R1"])
        self.assertEqual(created["round_id"], "TASK-1-R2")
        self.assertEqual(created["previous_round_id"], "TASK-1-R1")
        self.assertEqual(created["status"], "OPEN")
        self.assertEqual(created["actor"], "qoder")
        self.assertEqual(created["reason"], "user asked for another falsification")
        self.assertEqual(created["created_at"], "2026-12-23T04:00:00+00:00")
        self.assertFalse(created["inherits_verified"])
        self.assertTrue(created["auto_evolution"])
        self.assertEqual(created["history"], ["TASK-1-R1"])
        self.assertEqual(created["round_index"], 2)
        # Old round record is never rewritten.
        self.assertEqual(old, before)

    def test_force_round_rejects_missing_actor_reason_timestamp(self):
        old = {"task_id": "TASK-1", "round_id": "TASK-1-R1"}
        for kwargs, code in (
            ({"actor": "", "reason": "r", "now": "t"}, "MISSING_ACTOR"),
            ({"actor": "a", "reason": " ", "now": "t"}, "MISSING_REASON"),
            ({"actor": "a", "reason": "r", "now": ""}, "MISSING_TIMESTAMP"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(cg.ForceRoundRejected) as ctx:
                    cg.force_round(old, **kwargs)
                self.assertEqual(ctx.exception.reason_code, code)

    def test_force_round_rejects_round_id_collision(self):
        old = {"task_id": "TASK-1", "round_id": "TASK-1-R1"}
        with self.assertRaises(cg.ForceRoundRejected) as ctx:
            cg.force_round(old, actor="a", reason="r", now="t",
                           existing_round_ids=["TASK-1-R2"],
                           new_round_id="TASK-1-R2")
        self.assertEqual(ctx.exception.reason_code, "ROUND_ID_COLLISION")
        with self.assertRaises(cg.ForceRoundRejected) as ctx:
            cg.force_round(old, actor="a", reason="r", now="t",
                           new_round_id="TASK-1-R1")
        self.assertEqual(ctx.exception.reason_code, "ROUND_ID_COLLISION")

    def test_force_round_explicit_id_must_be_fresh(self):
        old = {"task_id": "TASK-1", "round_id": "TASK-1-R1"}
        created = cg.force_round(old, actor="a", reason="r", now="t",
                                 new_round_id="TASK-1-R7")
        self.assertEqual(created["round_id"], "TASK-1-R7")
        self.assertEqual(created["round_index"], 7)

    def test_new_round_does_not_inherit_old_verified(self):
        old = {"task_id": "TASK-1", "round_id": "TASK-1-R1",
               "status": cg.CONVERGED_DONE,
               "latest_challenge": {"status": "VERIFIED",
                                    "heterogeneous": True}}
        new_round = cg.force_round(old, actor="a", reason="r", now="t",
                                   existing_round_ids=["TASK-1-R1"])
        snapshot = {
            "task_id": "TASK-1", "round_id": new_round["round_id"],
            "status": new_round["status"], "target_met": True,
            "latest_challenge": None, "blockers": [],
            "independence_violation": False,
        }
        decision = cg.evaluate_convergence(snapshot)
        self.assertEqual(decision["status"], cg.NEEDS_CHALLENGE)
        self.assertEqual(decision["reason_code"], "NO_CHALLENGE_RESULT")


class TestOverrideAudit(unittest.TestCase):
    def _override(self, **overrides):
        base = {
            "actor": "qoder",
            "reason": "human accepts residual risk after review",
            "rule": "supervisor-risk-acceptance",
            "before": "UNKNOWN",
            "after": "HUMAN_EXCEPTION",
            "target_task_id": "TASK-1",
            "target_round_id": "TASK-1-R1",
            "timestamp": "2026-12-23T05:00:00+00:00",
        }
        base.update(overrides)
        return base

    def test_valid_override_is_normalised_with_audit_fields(self):
        record = cg.validate_override(self._override())
        self.assertEqual(record["kind"], "override")
        self.assertTrue(record["override_id"].startswith("ovr-"))
        self.assertEqual(record["actor"], "qoder")
        self.assertEqual(record["reason"],
                         "human accepts residual risk after review")
        self.assertEqual(record["rule"], "supervisor-risk-acceptance")
        self.assertEqual(record["before"], "UNKNOWN")
        self.assertEqual(record["after"], "HUMAN_EXCEPTION")
        self.assertIs(record["continue_auto_evolution"], False)
        self.assertIs(record["modifies_evidence"], False)
        self.assertEqual(record["timestamp"], "2026-12-23T05:00:00+00:00")
        self.assertIsNone(record["authorization_source"])

    def test_override_id_is_deterministic_and_stable(self):
        first = cg.validate_override(self._override())
        second = cg.validate_override(self._override())
        self.assertEqual(first["override_id"], second["override_id"])
        different = cg.validate_override(self._override(reason="other"))
        self.assertNotEqual(first["override_id"], different["override_id"])

    def test_override_missing_fields_are_rejected(self):
        for field, code in (
            ("actor", "MISSING_ACTOR"),
            ("reason", "MISSING_REASON"),
            ("rule", "MISSING_RULE"),
            ("before", "MISSING_BEFORE"),
            ("after", "MISSING_AFTER"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(cg.OverrideRejected) as ctx:
                    cg.validate_override(self._override(**{field: " "}))
                self.assertEqual(ctx.exception.reason_code, code)
        payload = self._override()
        payload.pop("timestamp")
        with self.assertRaises(cg.OverrideRejected) as ctx:
            cg.validate_override(payload)
        self.assertEqual(ctx.exception.reason_code, "MISSING_TIMESTAMP")

    def test_override_cannot_forge_verified(self):
        for after in ("VERIFIED", "verified", "VALID", "EVIDENCE_VALID"):
            with self.subTest(after=after):
                with self.assertRaises(cg.OverrideRejected) as ctx:
                    cg.validate_override(self._override(after=after))
                self.assertEqual(ctx.exception.reason_code,
                                 "OVERRIDE_CANNOT_FORGE_VERIFICATION")

    def test_override_cannot_forge_converged_done(self):
        with self.assertRaises(cg.OverrideRejected) as ctx:
            cg.validate_override(self._override(after="CONVERGED_DONE"))
        self.assertEqual(ctx.exception.reason_code,
                         "OVERRIDE_CANNOT_FORGE_CONVERGENCE")

    def test_override_continue_auto_evolution_requires_authorization(self):
        with self.assertRaises(cg.OverrideRejected) as ctx:
            cg.validate_override(self._override(
                continue_auto_evolution=True))
        self.assertEqual(ctx.exception.reason_code,
                         "MISSING_AUTHORIZATION_SOURCE")
        with self.assertRaises(cg.OverrideRejected) as ctx:
            cg.validate_override(self._override(
                continue_auto_evolution="yes"))
        self.assertEqual(ctx.exception.reason_code, "INVALID_CONTINUE_FLAG")
        record = cg.validate_override(self._override(
            continue_auto_evolution=True,
            authorization_source="user message 2026-12-23"))
        self.assertTrue(record["continue_auto_evolution"])
        self.assertEqual(record["authorization_source"],
                         "user message 2026-12-23")

    def test_apply_override_appends_without_mutating_evidence(self):
        round_record = {
            "task_id": "TASK-1", "round_id": "TASK-1-R1",
            "status": "OPEN", "auto_evolution": True,
            "evidence": {"manifest_sha256": "a" * 64},
            "overrides": [{"override_id": "ovr-old"}],
        }
        before = copy.deepcopy(round_record)
        updated = cg.apply_override(round_record, self._override())
        self.assertEqual(round_record, before)
        self.assertEqual(updated["evidence"], before["evidence"])
        self.assertEqual(len(updated["overrides"]), 2)
        self.assertEqual(updated["overrides"][0], {"override_id": "ovr-old"})
        self.assertEqual(updated["status"], "OPEN")  # HUMAN_EXCEPTION label
        self.assertFalse(updated["auto_evolution"])
        self.assertEqual(updated["last_override_id"],
                         updated["overrides"][1]["override_id"])

    def test_override_default_does_not_continue_auto_evolution(self):
        round_record = {"task_id": "TASK-1", "round_id": "TASK-1-R1",
                        "status": "OPEN", "auto_evolution": True}
        updated = cg.apply_override(round_record, self._override())
        self.assertFalse(updated["auto_evolution"])

    def test_override_never_mutates_round_status_or_evidence(self):
        round_record = {"task_id": "TASK-1", "round_id": "TASK-1-R1",
                        "status": "OPEN", "auto_evolution": True}
        updated = cg.apply_override(
            round_record,
            self._override(after="NEEDS_CHALLENGE",
                           continue_auto_evolution=True,
                           authorization_source="user approved"))
        # Audit-only ruling: round status is unchanged even when the label
        # looks like a status; auto_evolution follows the explicit flag.
        self.assertEqual(updated["status"], "OPEN")
        self.assertTrue(updated["auto_evolution"])
        self.assertEqual(updated["overrides"][0]["after"], "NEEDS_CHALLENGE")

    def test_apply_override_rejects_non_mapping_record(self):
        with self.assertRaises(cg.OverrideRejected):
            cg.apply_override("bad", self._override())


class TestCrossModuleScenario(unittest.TestCase):
    """Old round converged -> force-round -> late old event -> new round."""

    def test_late_old_round_event_cannot_reopen_or_pollute(self):
        old_round = {"task_id": "TASK-1", "round_id": "TASK-1-R1",
                     "status": "OPEN", "history": []}
        old_snapshot = _snapshot(
            status=old_round["status"],
            latest_challenge={"round_id": "TASK-1-R1",
                              "status": "VERIFIED",
                              "heterogeneous": True})
        converged = cg.evaluate_convergence(old_snapshot)
        self.assertEqual(converged["status"], cg.CONVERGED_DONE)

        # Round is now converged: normal verified event cannot derive.
        old_round["status"] = converged["status"]
        blocked = cg.should_derive_challenge(
            old_round, {"round_id": "TASK-1-R1", "verified": True,
                        "evidence_gate": _gate("VALID")})
        self.assertFalse(blocked["derive"])
        self.assertEqual(blocked["reason_code"], "ROUND_ALREADY_CONVERGED")

        # --force-round opens R2 without inheriting R1's verification.
        new_round = cg.force_round(
            old_round, actor="qoder", reason="fresh round",
            now="2026-12-23T06:00:00+00:00",
            existing_round_ids=["TASK-1-R1"])
        self.assertEqual(new_round["round_id"], "TASK-1-R2")
        self.assertFalse(new_round["inherits_verified"])

        # A late result from R1 arrives after R2 exists: ignored for R2.
        late = cg.should_derive_challenge(
            new_round, {"round_id": "TASK-1-R1", "verified": True,
                        "evidence_gate": _gate("VALID")})
        self.assertFalse(late["derive"])
        self.assertEqual(late["reason_code"], "STALE_ROUND_EVENT")

        # R2 itself has no challenge yet, so it cannot be converged.
        new_snapshot = {
            "task_id": "TASK-1", "round_id": "TASK-1-R2",
            "status": new_round["status"], "target_met": True,
            "latest_challenge": None, "blockers": [],
            "independence_violation": False,
        }
        self.assertEqual(cg.evaluate_convergence(new_snapshot)["status"],
                         cg.NEEDS_CHALLENGE)

        # The old round snapshot is still sticky CONVERGED_DONE.
        sticky = cg.evaluate_convergence(dict(old_snapshot,
                                              status=cg.CONVERGED_DONE))
        self.assertEqual(sticky["status"], cg.CONVERGED_DONE)


if __name__ == "__main__":
    unittest.main()
