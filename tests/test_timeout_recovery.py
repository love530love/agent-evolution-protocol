"""Timeout Artifact Recovery and fencing tests (TASK-004, v0.7.26).

Covers spec §6: the strict state machine, the three timeout kinds by
ownership, the termination whitelist (owned + handle-held + PID/creation-time
identity + grace), harvest completeness with forged-flag rejection, fenced
persistence through ``ExecutionFenceContext`` (stale token rejected and
audited, including a real ledger attempt handover), replacement dispatch
monotonicity, Evidence/Claim Gate composition for recovered artifacts, and the
runtime wiring in ``wake_daemon`` / ``coord_supervisor``.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from agent_evolution_protocol.coordination import (
    artifact_manifest,
    coord_supervisor,
    process_identity,
    state_store,
    timeout_recovery as tr,
    wake_daemon,
)
from agent_evolution_protocol.coordination import session_registry
from agent_evolution_protocol.coordination.state_store import (
    ExecutionFenceContext,
    FenceUnverifiable,
    StaleExecutionFence,
    StaleFencingToken,
)
from agent_evolution_protocol.runtime.ledger import Ledger

NOW = "2026-12-24T01:00:00+00:00"
LATER = "2026-12-24T01:00:05+00:00"
ACTOR = "workbuddyai"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _record(**overrides):
    base = dict(task_id="TASK-4", round_id="TASK-4-R1", attempt_id="A1",
                run_id="run-1", fencing_token=1, now=NOW)
    base.update(overrides)
    return tr.new_record(**base)


def _harvest(workspace: Path, **overrides):
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "out").mkdir(exist_ok=True)
    (workspace / "out" / "result.txt").write_text("done\n", encoding="utf-8")
    base = dict(workspace_root=workspace, artifact_paths=["out/result.txt"],
                run_id="run-1", task_id="TASK-4", round_id="TASK-4-R1",
                attempt_id="A1", exit_status={"state": "TIMEOUT", "code": None},
                workspace_diff={"available": True, "changed_files": ["out/result.txt"]},
                files_changing=False, now=NOW)
    base.update(overrides)
    return tr.collect_harvest(**base)


def _gate(status="VALID", **extra):
    record = {"status": status, "reason_code": "EVIDENCE_VALID",
              "audit_tag": "evidence_valid", "legacy_exempt": False}
    record.update(extra)
    return record


def _claim(**overrides):
    base = {"task_id": "TASK-4", "agent": "qoder", "claimed_success": True,
            "attempt_id": "A1", "run_id": "run-1"}
    base.update(overrides)
    return base


def _execution(**overrides):
    base = {"task_id": "TASK-4", "agent": "qoder", "attempt_id": "A1",
            "run_id": "run-1", "state": "SUCCEEDED", "exit_code": 0,
            "failure_records": [], "adapter_reliable": True,
            "structured_outcome": None}
    base.update(overrides)
    return base


def _target(**overrides):
    base = {
        "pid": 4321,
        "ppid": 4000,
        "command_line": "python worker.py --task TASK-4",
        "execution_id": "exec-1",
        "created_by_current_execution": True,
        "handle_source": "supervisor_process_handle",
        "identity_verified": True,
        "grace_elapsed": True,
        "process_started_at": "2026-12-24T00:59:00.000000+00:00",
    }
    base.update(overrides)
    return base


def _fence(task_id="TASK-4", attempt_id="A1", token=1, run_id="run-1"):
    return ExecutionFenceContext(task_id=task_id, attempt_id=attempt_id,
                                 fencing_token=token, run_id=run_id)


def _snapshot(*, token=1, attempt_id="A1", task_id="TASK-4",
              run_id="run-1", **extra):
    snapshot = {
        "attempts": {
            attempt_id: {
                "id": attempt_id, "task_id": task_id, "fencing_token": token,
                "fenced": False, "session_id": run_id, "outcome": None,
                "ended_ts": None,
            },
        },
    }
    snapshot.update(extra)
    return snapshot


class _TempCase(unittest.TestCase):
    def setUp(self) -> None:
        state_store.reset_lock_stack()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "coord"
        self.root.mkdir()
        self.workspace = self.tmp / "ws"
        self.workspace.mkdir()

    def tearDown(self) -> None:
        state_store.reset_lock_stack()


# --------------------------------------------------------------------------- #
# 1. timeout classification
# --------------------------------------------------------------------------- #
class TestTimeoutClassification(unittest.TestCase):
    def test_delivery_timeout_is_adapter_subprocess_only(self):
        result = tr.classify_timeout("adapter")
        self.assertEqual(result["timeout_kind"], tr.DELIVERY_TIMEOUT)
        self.assertEqual(result["owner"], "adapter_subprocess")
        self.assertEqual(result["limit_seconds"], 60)
        self.assertTrue(result["proves_delivery_call_ended"])
        self.assertFalse(result["proves_subtask_ended"])
        self.assertFalse(result["proves_executor_stopped"])
        self.assertEqual(tr.classify_timeout("delivery")["timeout_kind"],
                         tr.DELIVERY_TIMEOUT)

    def test_agent_execution_timeout_clamps_claim_deadline(self):
        default = tr.classify_timeout("claim")
        self.assertEqual(default["timeout_kind"], tr.AGENT_EXECUTION_TIMEOUT)
        self.assertEqual(default["owner"], "claim_deadline")
        self.assertEqual(default["limit_seconds"], 600)
        self.assertFalse(default["proves_subtask_ended"])
        self.assertEqual(
            tr.classify_timeout("claim", claim_timeout_seconds=5)["limit_seconds"], 30)
        self.assertEqual(
            tr.classify_timeout("claim", claim_timeout_seconds=999999)["limit_seconds"],
            86400)
        self.assertEqual(
            tr.classify_timeout("claim", claim_timeout_seconds="bad")["limit_seconds"],
            600)
        self.assertEqual(tr.clamp_claim_timeout(None), 600)
        self.assertEqual(tr.clamp_claim_timeout(30), 30)
        self.assertEqual(tr.clamp_claim_timeout(86400), 86400)

    def test_reconciliation_timeout_is_harvest_owned(self):
        result = tr.classify_timeout("reconciliation")
        self.assertEqual(result["timeout_kind"], tr.ARTIFACT_RECONCILIATION_TIMEOUT)
        self.assertEqual(result["owner"], "artifact_harvest")
        self.assertEqual(result["limit_seconds"], 120)
        self.assertFalse(result["proves_subtask_ended"])
        self.assertEqual(tr.classify_timeout("harvest")["timeout_kind"],
                         tr.ARTIFACT_RECONCILIATION_TIMEOUT)

    def test_unknown_source_fails_closed(self):
        with self.assertRaises(tr.InvalidTimeoutKind) as caught:
            tr.classify_timeout("guess")
        self.assertEqual(caught.exception.reason_code, "UNKNOWN_TIMEOUT_SOURCE")
        with self.assertRaises(tr.InvalidTimeoutKind):
            tr.timeout_semantics("SOMETHING_ELSE")

    def test_no_timeout_kind_proves_subtask_or_executor_ended(self):
        for kind in tr.TIMEOUT_KINDS:
            semantics = tr.timeout_semantics(kind)
            self.assertFalse(semantics["proves_subtask_ended"], kind)
            self.assertFalse(semantics["proves_executor_stopped"], kind)
        self.assertTrue(
            tr.timeout_semantics(tr.DELIVERY_TIMEOUT)["proves_delivery_call_ended"])


# --------------------------------------------------------------------------- #
# 2. state machine
# --------------------------------------------------------------------------- #
class TestStateMachine(_TempCase):
    def test_full_with_artifacts_path(self):
        record = _record()
        self.assertEqual(record["state"], tr.RUNNING)
        self.assertEqual(len(record["history"]), 1)
        detected = tr.detect_timeout(
            record, timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, source="claim",
            now=LATER)
        self.assertEqual(detected["state"], tr.TIMEOUT_DETECTED)
        self.assertEqual(detected["timeout_kind"], tr.AGENT_EXECUTION_TIMEOUT)
        self.assertEqual(detected["timeout_limit_seconds"], 600)
        self.assertEqual(detected["detected_at"], LATER)
        self.assertEqual(record["state"], tr.RUNNING)  # pure: original untouched
        reconciling = tr.begin_reconciliation(detected, now=LATER)
        self.assertEqual(reconciling["state"], tr.RECONCILING)
        harvest = _harvest(self.workspace)
        self.assertTrue(harvest["complete"])
        concluded = tr.conclude_reconciliation(
            reconciling, termination_confirmed=True, harvest=harvest, now=LATER)
        self.assertEqual(concluded["state"], tr.TIMEOUT_WITH_ARTIFACTS)
        self.assertTrue(concluded["isolated"])
        self.assertEqual(concluded["isolated_reason"], "OLD_EXECUTOR_TERMINATED")
        self.assertFalse(concluded["verified"])
        self.assertTrue(concluded["requires_evidence_gate"])
        self.assertEqual(concluded["concluded_at"], LATER)
        self.assertEqual(concluded["harvest"]["run_id"], "run-1")
        self.assertEqual([row["to"] for row in concluded["history"]],
                         [tr.RUNNING, tr.TIMEOUT_DETECTED, tr.RECONCILING,
                          tr.TIMEOUT_WITH_ARTIFACTS])

    def test_no_artifacts_path(self):
        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.DELIVERY_TIMEOUT, now=LATER), now=LATER)
        harvest = _harvest(self.workspace, artifact_paths=[])
        self.assertFalse(harvest["complete"])
        self.assertIn("NO_ARTIFACTS", harvest["incomplete_reasons"])
        concluded = tr.conclude_reconciliation(
            record, termination_confirmed=True, harvest=harvest, now=LATER)
        self.assertEqual(concluded["state"], tr.TIMEOUT_NO_ARTIFACTS)
        self.assertEqual(concluded["reason_code"], "NO_ARTIFACTS")
        self.assertFalse(concluded["verified"])
        self.assertTrue(concluded["isolated"])

    def test_missing_artifact_is_not_complete(self):
        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.ARTIFACT_RECONCILIATION_TIMEOUT,
            now=LATER), now=LATER)
        harvest = _harvest(self.workspace,
                           artifact_paths=["out/result.txt", "out/missing.txt"])
        self.assertFalse(harvest["complete"])
        self.assertIn("MANIFEST_INCOMPLETE", harvest["incomplete_reasons"])
        concluded = tr.conclude_reconciliation(
            record, termination_confirmed=True, harvest=harvest, now=LATER)
        self.assertEqual(concluded["state"], tr.TIMEOUT_NO_ARTIFACTS)
        self.assertEqual(concluded["reason_code"], "MANIFEST_INCOMPLETE")
        self.assertFalse(concluded["harvest"]["complete"])

    def test_still_running_waits_then_requires_fencing(self):
        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
            now=LATER)
        waiting = tr.conclude_reconciliation(
            record, termination_confirmed=False, handle_writable=True,
            harvest=None, now=LATER)
        self.assertEqual(waiting["state"], tr.WAITING_FOR_TERMINATION)
        self.assertEqual(waiting["reason_code"], "EXECUTION_STILL_RUNNING")
        self.assertFalse(waiting["isolated"])
        self.assertIsNone(waiting["harvest"])
        self.assertIsNone(waiting["concluded_at"])
        dispatch = tr.can_dispatch_replacement(waiting, new_fencing_token=2)
        self.assertFalse(dispatch["allowed"])
        self.assertEqual(dispatch["reason_code"], "OLD_EXECUTOR_NOT_ISOLATED")
        fenced = tr.require_fencing(waiting, now=LATER)
        self.assertEqual(fenced["state"], tr.FENCING_REQUIRED)
        self.assertFalse(fenced["isolated"])
        self.assertEqual(fenced["concluded_at"], LATER)
        with self.assertRaises(tr.InvalidTransition):
            tr.require_fencing(fenced, now=LATER)
        with self.assertRaises(tr.InvalidTransition):
            tr.conclude_reconciliation(fenced, termination_confirmed=True,
                                       harvest=_harvest(self.workspace), now=LATER)
        with self.assertRaises(tr.InvalidTransition):
            tr.detect_timeout(fenced, timeout_kind=tr.DELIVERY_TIMEOUT, now=LATER)

    def test_early_harvest_forbidden_while_executor_may_still_write(self):
        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
            now=LATER)
        harvest = _harvest(self.workspace)
        with self.assertRaises(tr.HarvestInvalid) as caught:
            tr.conclude_reconciliation(record, termination_confirmed=False,
                                       handle_writable=True, harvest=harvest,
                                       now=LATER)
        self.assertEqual(caught.exception.reason_code, "EARLY_HARVEST_FORBIDDEN")
        self.assertEqual(record["state"], tr.RECONCILING)

    def test_non_writable_handle_allows_early_harvest(self):
        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
            now=LATER)
        harvest = _harvest(self.workspace)
        concluded = tr.conclude_reconciliation(
            record, termination_confirmed=False, handle_writable=False,
            harvest=harvest, now=LATER)
        self.assertEqual(concluded["state"], tr.TIMEOUT_WITH_ARTIFACTS)
        self.assertTrue(concluded["isolated"])
        self.assertEqual(concluded["isolated_reason"], "HANDLE_NOT_WRITABLE")
        self.assertFalse(concluded["termination_confirmed"])

    def test_conclusion_requires_harvest_when_isolated(self):
        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
            now=LATER)
        with self.assertRaises(tr.HarvestInvalid) as caught:
            tr.conclude_reconciliation(record, termination_confirmed=True,
                                       harvest=None, now=LATER)
        self.assertEqual(caught.exception.reason_code, "HARVEST_REQUIRED")

    def test_invalid_transitions_rejected(self):
        record = _record()
        for call in (
            lambda: tr.begin_reconciliation(record, now=LATER),
            lambda: tr.conclude_reconciliation(record, termination_confirmed=True,
                                               harvest=_harvest(self.workspace),
                                               now=LATER),
            lambda: tr.require_fencing(record, now=LATER),
            lambda: tr.issue_replacement_fence(record, fencing_token=2, now=LATER),
        ):
            with self.assertRaises(tr.InvalidTransition):
                call()
        with self.assertRaises(tr.InvalidTimeoutKind):
            tr.detect_timeout(record, timeout_kind="BOGUS", now=LATER)
        with self.assertRaises(tr.InvalidTransition):
            tr.record_termination(record, tr.build_termination_record(
                target=_target(),
                decision=tr.authorize_termination(_target(), execution_id="exec-1"),
                at=LATER), now=LATER)

    def test_duplicate_detection_and_reconciliation_are_idempotent(self):
        record = _record()
        first = tr.detect_timeout(record, timeout_kind=tr.DELIVERY_TIMEOUT,
                                  now=LATER)
        again = tr.detect_timeout(first, timeout_kind=tr.DELIVERY_TIMEOUT,
                                  now=LATER)
        self.assertEqual(again, first)
        self.assertEqual(len(again["history"]), 2)
        with self.assertRaises(tr.InvalidTransition):
            tr.detect_timeout(first, timeout_kind=tr.AGENT_EXECUTION_TIMEOUT,
                              now=LATER)
        started = tr.begin_reconciliation(first, now=LATER)
        repeated = tr.begin_reconciliation(started, now=LATER)
        self.assertEqual(repeated, started)
        self.assertEqual(len(repeated["history"]), 3)

    def test_timeout_source_must_match_kind(self):
        with self.assertRaises(tr.InvalidTimeoutKind) as caught:
            tr.detect_timeout(_record(), timeout_kind=tr.DELIVERY_TIMEOUT,
                              source="claim", now=LATER)
        self.assertEqual(caught.exception.reason_code, "TIMEOUT_SOURCE_MISMATCH")
        with self.assertRaises(tr.InvalidTimeoutKind) as unknown:
            tr.detect_timeout(_record(), timeout_kind=tr.DELIVERY_TIMEOUT,
                              source="guess", now=LATER)
        self.assertEqual(unknown.exception.reason_code, "UNKNOWN_TIMEOUT_SOURCE")
        ok = tr.detect_timeout(_record(), timeout_kind=tr.DELIVERY_TIMEOUT,
                               source="adapter", now=LATER)
        self.assertEqual(ok["timeout_source"], "ADAPTER")

    def test_no_timeout_kind_allows_early_harvest_without_isolation(self):
        for kind in tr.TIMEOUT_KINDS:
            with self.subTest(kind=kind):
                record = tr.begin_reconciliation(tr.detect_timeout(
                    _record(), timeout_kind=kind, now=LATER), now=LATER)
                waiting = tr.conclude_reconciliation(
                    record, termination_confirmed=False, handle_writable=True,
                    harvest=None, now=LATER)
                self.assertEqual(waiting["state"],
                                 tr.WAITING_FOR_TERMINATION)
                with self.assertRaises(tr.HarvestInvalid) as caught:
                    tr.conclude_reconciliation(
                        record, termination_confirmed=False,
                        handle_writable=True, harvest=_harvest(self.workspace),
                        now=LATER)
                self.assertEqual(caught.exception.reason_code,
                                 "EARLY_HARVEST_FORBIDDEN")

    def test_limit_override_and_validation(self):
        detected = tr.detect_timeout(_record(), timeout_kind=tr.DELIVERY_TIMEOUT,
                                     limit_seconds=45, now=LATER)
        self.assertEqual(detected["timeout_limit_seconds"], 45)
        with self.assertRaises(tr.TimeoutRecoveryError) as caught:
            tr.detect_timeout(_record(), timeout_kind=tr.DELIVERY_TIMEOUT,
                              limit_seconds=0, now=LATER)
        self.assertEqual(caught.exception.reason_code, "INVALID_TIMEOUT_LIMIT")

    def test_new_record_validates_identity_and_tokens(self):
        with self.assertRaises(tr.TimeoutRecoveryError) as caught:
            tr.new_record(task_id="", attempt_id="A1", run_id="run-1",
                          fencing_token=1, now=NOW)
        self.assertEqual(caught.exception.reason_code, "MISSING_RECORD_IDENTITY")
        with self.assertRaises(tr.TimeoutRecoveryError):
            tr.new_record(task_id="T", attempt_id="A1", run_id="run-1",
                          fencing_token=0, now=NOW)
        with self.assertRaises(tr.TimeoutRecoveryError):
            tr.new_record(task_id="T", attempt_id="A1", run_id="run-1",
                          fencing_token=True, now=NOW)
        with self.assertRaises(tr.TimeoutRecoveryError):
            tr.new_record(task_id="T", attempt_id="A1", run_id="run-1",
                          fencing_token=1, generation=0, now=NOW)
        self.assertEqual(_record(execution_id="")["execution_id"], "A1")


# --------------------------------------------------------------------------- #
# 3. harvest collection
# --------------------------------------------------------------------------- #
class TestHarvestCollection(_TempCase):
    def test_collect_harvest_builds_manifest_logs_and_verification(self):
        log_path = self.workspace / "logs" / "run.log"
        log_path.parent.mkdir(parents=True)
        log_path.write_text("line1\nline2\n", encoding="utf-8")
        harvest = _harvest(
            self.workspace, log_paths=["logs/run.log"],
            exit_status={"state": "TIMEOUT", "code": None, "signal": "SIGTERM"},
            residual_processes=[])
        self.assertEqual(harvest["schema"], tr.HARVEST_SCHEMA)
        self.assertTrue(harvest["complete"])
        self.assertEqual(harvest["incomplete_reasons"], [])
        self.assertEqual(harvest["collected_at"], NOW)
        self.assertTrue(harvest["recovered_artifacts_are_not_success"])
        artifact = harvest["manifest"]["artifacts"][0]
        expected = self.workspace / "out" / "result.txt"
        self.assertEqual(Path(artifact["path"]), expected.resolve())
        self.assertEqual(Path(artifact["relative"]), Path("out/result.txt"))
        self.assertEqual(artifact["sha256"], artifact_manifest.sha256(expected))
        self.assertEqual(artifact["bytes"], expected.stat().st_size)
        self.assertTrue(harvest["manifest"]["complete"])
        log_row = harvest["logs"][0]
        self.assertTrue(log_row["present"])
        self.assertEqual(log_row["sha256"], artifact_manifest.sha256(log_path))
        self.assertEqual(harvest["exit_status"],
                         {"state": "TIMEOUT", "code": None, "signal": "SIGTERM"})
        self.assertTrue(harvest["independent_verification"]["ok"])
        self.assertEqual(harvest["independent_verification"]["checked"], 1)
        self.assertEqual(harvest["independent_verification"]["method"],
                         "artifact_manifest.verify")
        validated = tr.validate_harvest(harvest)
        self.assertEqual(validated["complete"], True)

    def test_missing_artifact_marks_incomplete(self):
        harvest = _harvest(
            self.workspace,
            artifact_paths=["out/result.txt", "out/missing.txt"])
        self.assertFalse(harvest["complete"])
        self.assertIn("MANIFEST_INCOMPLETE", harvest["incomplete_reasons"])
        self.assertFalse(harvest["manifest"]["complete"])
        self.assertFalse(harvest["independent_verification"]["ok"])
        tr.validate_harvest(harvest)  # consistent incomplete record is valid

    def test_tampered_artifact_fails_independent_reverification(self):
        target = self.workspace / "out" / "result.txt"

        def tamper_then_verify(manifest):
            target.write_text("tampered\n", encoding="utf-8")
            return artifact_manifest.verify(manifest)

        harvest = _harvest(self.workspace,
                           independent_verifier=tamper_then_verify)
        self.assertFalse(harvest["complete"])
        self.assertIn("INDEPENDENT_VERIFICATION_FAILED",
                      harvest["incomplete_reasons"])
        self.assertFalse(harvest["independent_verification"]["ok"])
        self.assertEqual(
            harvest["independent_verification"]["failures"][0]["reason"],
            "hash_mismatch")

    def test_files_changing_detected_by_settle_window(self):
        target = self.workspace / "out" / "result.txt"

        def bump(_seconds):
            target.write_text("still writing\n", encoding="utf-8")

        harvest = _harvest(self.workspace, files_changing=None,
                           settle_seconds=0.01, sleep=bump)
        self.assertTrue(harvest["files_changing"])
        self.assertFalse(harvest["complete"])
        self.assertIn("FILES_STILL_CHANGING", harvest["incomplete_reasons"])

    def test_residual_processes_prevent_completeness(self):
        harvest = _harvest(
            self.workspace,
            residual_processes=[{"pid": 1234, "command_line": "python worker.py"}])
        self.assertFalse(harvest["complete"])
        self.assertIn("RESIDUAL_PROCESSES", harvest["incomplete_reasons"])

    def test_forged_complete_flag_rejected(self):
        harvest = _harvest(self.workspace)
        forged = copy.deepcopy(harvest)
        forged["manifest"]["complete"] = False
        with self.assertRaises(tr.HarvestInvalid) as caught:
            tr.validate_harvest(forged)
        self.assertEqual(caught.exception.reason_code,
                         "HARVEST_COMPLETENESS_MISMATCH")
        forged2 = copy.deepcopy(harvest)
        forged2["complete"] = False  # recompute says True -> mismatch
        with self.assertRaises(tr.HarvestInvalid) as caught2:
            tr.validate_harvest(forged2)
        self.assertEqual(caught2.exception.reason_code,
                         "HARVEST_COMPLETENESS_MISMATCH")

    def test_harvest_association_mismatch_rejected(self):
        record = _record()
        harvest = _harvest(self.workspace)
        for field, value in (("run_id", "other-run"),
                             ("attempt_id", "A2"),
                             ("task_id", "TASK-9"),
                             ("round_id", "TASK-4-R2")):
            with self.subTest(field=field):
                bad = copy.deepcopy(harvest)
                bad[field] = value
                with self.assertRaises(tr.HarvestInvalid) as caught:
                    tr.validate_harvest(bad, record=record)
                self.assertIn("HARVEST_ASSOCIATION_MISMATCH",
                              caught.exception.problems)

    def test_validate_harvest_requires_fields(self):
        harvest = _harvest(self.workspace)
        bad = copy.deepcopy(harvest)
        bad.pop("logs")
        with self.assertRaises(tr.HarvestInvalid) as caught:
            tr.validate_harvest(bad)
        self.assertIn("INVALID_LOGS", caught.exception.problems)
        bad2 = copy.deepcopy(harvest)
        bad2["exit_status"] = {"code": None}
        with self.assertRaises(tr.HarvestInvalid) as caught2:
            tr.validate_harvest(bad2)
        self.assertIn("INVALID_EXIT_STATUS", caught2.exception.problems)

    def test_collect_workspace_diff_with_fake_runner(self):
        class _Done:
            def __init__(self, stdout, returncode=0):
                self.stdout = stdout
                self.returncode = returncode

        def runner(args, cwd):
            if "status" in args:
                return _Done(" M out/result.txt\n?? scratch.txt\n")
            return _Done(" out/result.txt | 2 +-\n")

        diff = tr.collect_workspace_diff(self.workspace, runner=runner)
        self.assertTrue(diff["available"])
        self.assertEqual(diff["changed_files"], ["out/result.txt", "scratch.txt"])
        self.assertIn("out/result.txt", diff["diff_stat"])
        self.assertEqual(
            diff["diff_sha256"],
            __import__("hashlib").sha256(b" out/result.txt | 2 +-\n").hexdigest())

        def broken(args, cwd):
            raise OSError("git missing")

        self.assertFalse(tr.collect_workspace_diff(self.workspace,
                                                   runner=broken)["available"])
        self.assertFalse(tr.collect_workspace_diff(
            self.workspace, runner=lambda a, c: _Done("", 1))["available"])

    def test_collect_harvest_keeps_incomplete_diff_as_evidence(self):
        def broken(args, cwd):
            raise OSError("not a git repo")

        harvest = _harvest(self.workspace, workspace_diff=None,
                           git_runner=broken)
        self.assertFalse(harvest["workspace_diff"]["available"])
        self.assertTrue(harvest["complete"])  # diff availability is not a gate


# --------------------------------------------------------------------------- #
# 4. termination whitelist
# --------------------------------------------------------------------------- #
class TestTerminationWhitelist(_TempCase):
    def test_owned_handle_child_after_grace_is_whitelisted(self):
        decision = tr.authorize_termination(_target(), execution_id="exec-1")
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["action"], "TERMINATE_PROCESS_TREE")
        self.assertEqual(decision["reason_code"], "WHITELISTED_TREE_KILL_AFTER_GRACE")
        self.assertTrue(decision["whitelisted"])
        self.assertEqual(decision["command"]["windows"],
                         ["taskkill", "/PID", "4321", "/T", "/F"])
        self.assertEqual(decision["command"]["posix"],
                         {"signal": "SIGKILL", "process_group": 4321})
        for source in ("supervisor_process_handle", "process_group", "job_object"):
            allowed = tr.authorize_termination(
                _target(handle_source=source), execution_id="exec-1")
            self.assertTrue(allowed["allowed"], source)

    def test_graceful_stop_does_not_require_grace_elapsed(self):
        decision = tr.authorize_termination(
            _target(grace_elapsed=False), execution_id="exec-1", force=False)
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["action"], "TERMINATE_GRACEFUL")
        self.assertEqual(decision["reason_code"], "WHITELISTED_GRACEFUL_STOP")
        self.assertEqual(decision["command"]["windows"],
                         ["taskkill", "/PID", "4321", "/T"])

    def test_force_requires_grace_period(self):
        decision = tr.authorize_termination(
            _target(grace_elapsed=False), execution_id="exec-1", force=True)
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["reason_code"], "GRACE_NOT_ELAPSED")

    def test_desktop_and_bridged_clients_only_release_lease(self):
        for overrides in ({"is_desktop_client": True}, {"bridged_lease": True}):
            decision = tr.authorize_termination(
                _target(**overrides), execution_id="exec-1")
            self.assertFalse(decision["allowed"])
            self.assertEqual(decision["reason_code"], "DESKTOP_CLIENT_LEASE_ONLY")
            self.assertEqual(decision["action"], "RELEASE_LEASE_AND_HANDOVER")
        # Desktop check wins over ownership: a foreign desktop window is still
        # never killed, only handed over.
        decision = tr.authorize_termination(
            _target(is_desktop_client=True, execution_id="other",
                    created_by_current_execution=False),
            execution_id="exec-1")
        self.assertEqual(decision["reason_code"], "DESKTOP_CLIENT_LEASE_ONLY")

    def test_name_similarity_and_foreign_processes_denied(self):
        decision = tr.authorize_termination(
            _target(name_similarity_only=True, is_desktop_client=True),
            execution_id="exec-1")
        self.assertEqual(decision["reason_code"], "NAME_SIMILARITY_FORBIDDEN")
        for overrides in ({"execution_id": "other"},
                          {"created_by_current_execution": False},
                          {"execution_id": ""}):
            with self.subTest(overrides=overrides):
                denied = tr.authorize_termination(_target(**overrides),
                                                  execution_id="exec-1")
                self.assertFalse(denied["allowed"])
                self.assertEqual(denied["reason_code"],
                                 "NOT_CREATED_BY_THIS_EXECUTION")

    def test_missing_handle_denied(self):
        for source in ("", "none", "external", "name_match", "desktop_window"):
            denied = tr.authorize_termination(_target(handle_source=source),
                                              execution_id="exec-1")
            self.assertFalse(denied["allowed"], source)
            self.assertEqual(denied["reason_code"], "NO_HANDLE_HELD")

    def test_pid_reuse_identity_guard(self):
        unknown = tr.authorize_termination(_target(identity_verified=None),
                                           execution_id="exec-1")
        self.assertEqual(unknown["reason_code"], "PROCESS_IDENTITY_UNVERIFIED")
        missing = dict(_target())
        missing.pop("identity_verified")
        self.assertEqual(
            tr.authorize_termination(missing, execution_id="exec-1")["reason_code"],
            "PROCESS_IDENTITY_UNVERIFIED")
        mismatch = tr.authorize_termination(_target(identity_verified=False),
                                            execution_id="exec-1")
        self.assertEqual(mismatch["reason_code"], "PROCESS_IDENTITY_MISMATCH")

    def test_invalid_targets_denied(self):
        for bad in ({"pid": 0}, {"pid": True}, {"pid": "4321"}, {}):
            decision = tr.authorize_termination(_target(**bad) if bad else {},
                                                execution_id="exec-1")
            self.assertFalse(decision["allowed"])
            self.assertEqual(decision["reason_code"], "INVALID_TARGET")
        self.assertEqual(
            tr.authorize_termination("not-a-mapping", execution_id="exec-1")
            ["reason_code"], "INVALID_TARGET")

    def test_require_termination_authorized_raises_with_reason(self):
        with self.assertRaises(tr.TerminationDenied) as caught:
            tr.require_termination_authorized(
                _target(is_desktop_client=True), execution_id="exec-1")
        self.assertEqual(caught.exception.reason_code,
                         "DESKTOP_CLIENT_LEASE_ONLY")
        decision = tr.require_termination_authorized(_target(),
                                                     execution_id="exec-1")
        self.assertTrue(decision["allowed"])

    def test_termination_record_contains_required_audit_fields(self):
        target = _target()
        decision = tr.authorize_termination(target, execution_id="exec-1")
        record = tr.build_termination_record(
            target=target, decision=decision, at=LATER, exit_code=1,
            forced=True, wait_seconds=5.0)
        self.assertEqual(record["schema"], tr.TERMINATION_SCHEMA)
        self.assertEqual(record["pid"], 4321)
        self.assertEqual(record["ppid"], 4000)
        self.assertEqual(record["command_line"],
                         "python worker.py --task TASK-4")
        self.assertEqual(record["handle_source"], "supervisor_process_handle")
        self.assertEqual(record["at"], LATER)
        self.assertEqual(record["exit_code"], 1)
        self.assertTrue(record["forced"])
        self.assertTrue(record["authorized"])
        self.assertEqual(record["reason_code"],
                         "WHITELISTED_TREE_KILL_AFTER_GRACE")
        self.assertEqual(record["command"]["windows"],
                         ["taskkill", "/PID", "4321", "/T", "/F"])
        self.assertEqual(record["process_started_at"],
                         "2026-12-24T00:59:00.000000+00:00")
        self.assertEqual(tr.validate_termination_record(record), record)

    def test_termination_record_requires_allowed_decision(self):
        target = _target(is_desktop_client=True)
        decision = tr.authorize_termination(target, execution_id="exec-1")
        with self.assertRaises(tr.TerminationDenied):
            tr.build_termination_record(target=target, decision=decision, at=LATER)
        with self.assertRaises(tr.TimeoutRecoveryError) as caught:
            tr.build_termination_record(
                target=_target(), decision=tr.authorize_termination(
                    _target(), execution_id="exec-1"), at=LATER, exit_code="0")
        self.assertEqual(caught.exception.reason_code, "INVALID_EXIT_CODE")

    def test_validate_termination_record_fields(self):
        target = _target()
        decision = tr.authorize_termination(target, execution_id="exec-1")
        good = tr.build_termination_record(target=target, decision=decision,
                                           at=LATER)
        for key, reason in (("at", "MISSING_AT"), ("handle_source",
                                                    "MISSING_HANDLE_SOURCE"),
                            ("command_line", "MISSING_COMMAND_LINE"),
                            ("pid", "MISSING_PID")):
            with self.subTest(key=key):
                bad = dict(good)
                bad[key] = "" if key != "pid" else 0
                with self.assertRaises(tr.TimeoutRecoveryError) as caught:
                    tr.validate_termination_record(bad)
                self.assertEqual(caught.exception.reason_code, reason)
        unauthorized = dict(good, authorized=False)
        with self.assertRaises(tr.TimeoutRecoveryError) as caught2:
            tr.validate_termination_record(unauthorized)
        self.assertEqual(caught2.exception.reason_code, "NOT_AUTHORIZED")

    def test_record_termination_appends_only_in_timeout_states(self):
        target = _target()
        termination = tr.build_termination_record(
            target=target,
            decision=tr.authorize_termination(target, execution_id="exec-1"),
            at=LATER, exit_code=0)
        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
            now=LATER)
        updated = tr.record_termination(record, termination, now=LATER)
        self.assertEqual(len(updated["terminations"]), 1)
        self.assertEqual(record["terminations"], [])  # original untouched
        waiting = tr.conclude_reconciliation(record, termination_confirmed=False,
                                             handle_writable=True, now=LATER)
        self.assertEqual(
            len(tr.record_termination(waiting, termination, now=LATER)
                ["terminations"]), 1)

    def test_verify_target_identity_wraps_process_identity(self):
        token = process_identity.current_started_at()
        if token:
            self.assertTrue(tr.verify_target_identity(os.getpid(), token))
        self.assertFalse(tr.verify_target_identity(
            os.getpid(), "2000-01-01T00:00:00.000000+00:00"))
        self.assertIsNone(tr.verify_target_identity(os.getpid(), "not-a-time"))
        self.assertIsNone(tr.verify_target_identity(0, token))
        self.assertIsNone(tr.verify_target_identity(os.getpid(), None))


# --------------------------------------------------------------------------- #
# 5. fenced persistence
# --------------------------------------------------------------------------- #
class TestFencedPersistence(_TempCase):
    def test_write_record_with_valid_fence_persists_and_audits(self):
        record = _record()
        audit: list[dict] = []
        result = tr.write_record(
            self.root, record, fence=_fence(),
            snapshot_provider=lambda _root: _snapshot(), audit_sink=audit.append)
        self.assertTrue(result["written"])
        self.assertEqual(result["audit_tag"], "fence_verified")
        self.assertTrue(result["fence_checked"])
        self.assertEqual(Path(result["path"]),
                         tr.record_path(self.root, task_id="TASK-4",
                                        attempt_id="A1"))
        self.assertEqual(tr.read_record(self.root, task_id="TASK-4",
                                        attempt_id="A1"), record)
        self.assertEqual(audit[-1]["audit_tag"], "fence_verified")
        self.assertTrue(audit[-1]["written"])

    def test_stale_token_rejected_and_audited_without_writing(self):
        record = _record()
        audit: list[dict] = []
        snapshot = _snapshot(task_max_token={"TASK-4": 2})
        with self.assertRaises(StaleFencingToken):
            tr.write_record(self.root, record, fence=_fence(), audit_sink=audit.append,
                            snapshot_provider=lambda _root: snapshot)
        self.assertFalse(tr.record_path(self.root, task_id="TASK-4",
                                        attempt_id="A1").exists())
        self.assertEqual(audit[-1]["audit_tag"], "stale_fencing_token")
        self.assertFalse(audit[-1]["written"])

    def test_fence_record_mismatch_rejected_before_ledger(self):
        record = _record()
        calls: list[Path] = []

        def provider(root):
            calls.append(root)
            return _snapshot()

        for fence, marker in ((_fence(attempt_id="A2"), "FENCE_ATTEMPT_MISMATCH"),
                              (_fence(token=2), "FENCE_TOKEN_MISMATCH"),
                              (_fence(run_id="other-run"), "FENCE_RUN_MISMATCH"),
                              (_fence(task_id="TASK-9"), "FENCE_TASK_MISMATCH")):
            audit: list[dict] = []
            with self.subTest(marker=marker):
                with self.assertRaises(StaleFencingToken):
                    tr.write_record(self.root, record, fence=fence,
                                    snapshot_provider=provider,
                                    audit_sink=audit.append)
                self.assertIn(marker, audit[-1]["detail"])
                self.assertFalse(audit[-1]["written"])
        self.assertEqual(calls, [])

    def test_missing_fence_and_unverifiable_ledger_rejected(self):
        record = _record()
        audit: list[dict] = []
        with self.assertRaises(StaleExecutionFence):
            tr.write_record(self.root, record, fence=None, audit_sink=audit.append,
                            snapshot_provider=lambda _r: _snapshot())
        self.assertEqual(audit[-1]["audit_tag"], "stale_execution_fence")
        self.assertFalse(audit[-1]["written"])

        def broken(_root):
            raise OSError("ledger unreadable")

        audit2: list[dict] = []
        with self.assertRaises(FenceUnverifiable):
            tr.write_record(self.root, record, fence=_fence(),
                            snapshot_provider=broken, audit_sink=audit2.append)
        self.assertFalse(tr.record_path(self.root, task_id="TASK-4",
                                        attempt_id="A1").exists())
        self.assertEqual(audit2[-1]["audit_tag"], "fence_unverifiable")
        self.assertFalse(audit2[-1]["written"])

    def test_default_audit_sink_writes_recovery_audit_jsonl(self):
        result = tr.write_record(self.root, _record(), fence=_fence(),
                                 snapshot_provider=lambda _r: _snapshot())
        self.assertTrue(result["written"])
        rows = tr.read_audit(self.root)
        self.assertTrue(rows)
        self.assertEqual(rows[-1]["audit_tag"], "fence_verified")
        self.assertTrue(rows[-1]["written"])
        self.assertEqual(rows[-1]["domain"], "state")

    def test_require_cleanup_fence_verifies_and_rejects_stale(self):
        audit: list[dict] = []
        checked = tr.require_cleanup_fence(
            _fence(), root=self.root,
            snapshot_provider=lambda _r: _snapshot(), audit_sink=audit.append)
        self.assertEqual(checked["audit_tag"], "fence_verified")
        self.assertTrue(checked["fence_checked"])
        self.assertEqual(checked["fence"]["fencing_token"], 1)
        stale = _snapshot(task_max_token={"TASK-4": 2})
        with self.assertRaises(StaleFencingToken):
            tr.require_cleanup_fence(
                _fence(), root=self.root,
                snapshot_provider=lambda _r: stale, audit_sink=audit.append)
        self.assertEqual(audit[-1]["audit_tag"], "stale_fencing_token")
        self.assertFalse(audit[-1]["written"])
        with self.assertRaises(StaleExecutionFence):
            tr.require_cleanup_fence(None, root=self.root,
                                     snapshot_provider=lambda _r: _snapshot(),
                                     audit_sink=audit.append)

    def test_write_record_rejects_invalid_record(self):
        with self.assertRaises(tr.TimeoutRecoveryError) as caught:
            tr.write_record(self.root, {"schema": "wrong"}, fence=_fence(),
                            snapshot_provider=lambda _r: _snapshot())
        self.assertEqual(caught.exception.reason_code, "SCHEMA_MISMATCH")

    def test_real_ledger_new_attempt_fences_old_token(self):
        coord = self.workspace / "coordination"
        coord.mkdir(parents=True)
        ledger = Ledger(self.workspace)
        self.addCleanup(ledger.close)
        ledger.append(
            "task.created", actor=ACTOR, idem_key="task:TASK-4:created",
            data={"task_id": "TASK-4", "goal": "timeout recovery test",
                  "acceptance": "fenced writes pass", "budget": {"wall_clock_s": 60}})
        ledger.append(
            "attempt.started", actor=ACTOR, idem_key="attempt:A1:started",
            data={"attempt_id": "A1", "task_id": "TASK-4", "agent": "qodercli",
                  "transport": "cli", "session_id": "run-1", "fencing_token": 1})
        record1 = _record()
        first = tr.write_record(coord, record1, fence=_fence())
        self.assertTrue(first["written"])
        self.assertEqual(first["audit_tag"], "fence_verified")

        ledger.append(
            "attempt.started", actor=ACTOR, idem_key="attempt:A2:started",
            data={"attempt_id": "A2", "task_id": "TASK-4", "agent": "qodercli",
                  "transport": "cli", "session_id": "run-1", "fencing_token": 2})
        with self.assertRaises(state_store.ExecutionFenceError):
            tr.write_record(coord, record1, fence=_fence())
        rows = tr.read_audit(coord)
        self.assertFalse(rows[-1]["written"])
        self.assertIn(rows[-1]["audit_tag"], {"stale_fencing_token",
                                              "stale_execution_fence"})
        self.assertEqual(tr.read_record(coord, task_id="TASK-4",
                                        attempt_id="A1"), record1)

        record2 = _record(attempt_id="A2", fencing_token=2, generation=2)
        second = tr.write_record(
            coord, record2,
            fence=ExecutionFenceContext(task_id="TASK-4", attempt_id="A2",
                                        fencing_token=2, run_id="run-1"))
        self.assertTrue(second["written"])
        self.assertEqual(second["audit_tag"], "fence_verified")
        self.assertEqual(len(tr.list_records(coord, task_id="TASK-4")), 2)
        self.assertEqual(len(tr.list_records(coord)), 2)


# --------------------------------------------------------------------------- #
# 6. replacement dispatch / fencing monotonicity
# --------------------------------------------------------------------------- #
class TestReplacementDispatch(_TempCase):
    def _concluded(self, state=tr.TIMEOUT_WITH_ARTIFACTS):
        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
            now=LATER)
        harvest = _harvest(self.workspace)
        if state == tr.TIMEOUT_NO_ARTIFACTS:
            harvest = _harvest(self.workspace, artifact_paths=[])
        return tr.conclude_reconciliation(
            record, termination_confirmed=True, harvest=harvest, now=LATER)

    def test_isolated_conclusion_allows_replacement_with_greater_token(self):
        for state in (tr.TIMEOUT_WITH_ARTIFACTS, tr.TIMEOUT_NO_ARTIFACTS):
            record = self._concluded(state)
            self.assertEqual(record["state"], state)
            allowed = tr.can_dispatch_replacement(record, new_fencing_token=2,
                                                  new_generation=2)
            self.assertTrue(allowed["allowed"])
            self.assertEqual(allowed["reason_code"],
                             "OLD_EXECUTOR_TERMINATED_OR_UNWRITABLE")
            same = tr.can_dispatch_replacement(record, new_fencing_token=1,
                                               new_generation=1)
            self.assertFalse(same["allowed"])
            self.assertEqual(same["reason_code"], "FENCING_TOKEN_NOT_ADVANCED")

    def test_not_concluded_or_waiting_blocks_dispatch(self):
        reconciling = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
            now=LATER)
        self.assertEqual(
            tr.can_dispatch_replacement(reconciling, new_fencing_token=2)
            ["reason_code"], "RECOVERY_NOT_CONCLUDED")
        waiting = tr.conclude_reconciliation(reconciling,
                                             termination_confirmed=False,
                                             now=LATER)
        self.assertEqual(
            tr.can_dispatch_replacement(waiting, new_fencing_token=2)
            ["reason_code"], "OLD_EXECUTOR_NOT_ISOLATED")
        fenced = tr.require_fencing(waiting, now=LATER)
        self.assertEqual(
            tr.can_dispatch_replacement(fenced, new_fencing_token=2)
            ["reason_code"], "FENCING_NOT_ISSUED")

    def test_fencing_required_requires_strictly_monotonic_replacement_fence(self):
        waiting = tr.conclude_reconciliation(
            tr.begin_reconciliation(tr.detect_timeout(
                _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
                now=LATER), termination_confirmed=False, now=LATER)
        fenced = tr.require_fencing(waiting, now=LATER)
        with self.assertRaises(tr.ReplacementDenied) as same:
            tr.issue_replacement_fence(fenced, fencing_token=1, now=LATER)
        self.assertEqual(same.exception.reason_code, "FENCING_TOKEN_NOT_MONOTONIC")
        with self.assertRaises(tr.ReplacementDenied) as gen:
            tr.issue_replacement_fence(fenced, fencing_token=2, generation=1,
                                       now=LATER)
        self.assertEqual(gen.exception.reason_code, "GENERATION_NOT_MONOTONIC")
        issued = tr.issue_replacement_fence(fenced, fencing_token=2,
                                            generation=2, actor="operator",
                                            now=LATER)
        self.assertEqual(issued["state"], tr.FENCING_REQUIRED)
        self.assertEqual(issued["fencing_token"], 1)
        self.assertEqual(issued["generation"], 1)
        self.assertEqual(issued["replacement_fence"],
                         {"fencing_token": 2, "generation": 2, "at": LATER,
                          "actor": "operator"})
        self.assertEqual(len(issued["fencing_history"]), 1)
        again = tr.issue_replacement_fence(issued, fencing_token=2, generation=2,
                                           now=LATER)
        self.assertEqual(again["fencing_history"], issued["fencing_history"])
        checks = {
            (1, 2): "FENCING_TOKEN_NOT_ADVANCED",
            (2, 1): "GENERATION_NOT_ADVANCED",
            (2, 3): None,
            (3, 2): None,
            (3, 3): None,
        }
        for (token, generation), expected in checks.items():
            decision = tr.can_dispatch_replacement(
                issued, new_fencing_token=token, new_generation=generation)
            if expected is None:
                self.assertTrue(decision["allowed"], (token, generation))
                self.assertEqual(decision["reason_code"], "OLD_EXECUTOR_FENCED")
            else:
                self.assertFalse(decision["allowed"], (token, generation))
                self.assertEqual(decision["reason_code"], expected)

    def test_issue_replacement_fence_cannot_downgrade_existing_fence(self):
        waiting = tr.conclude_reconciliation(
            tr.begin_reconciliation(tr.detect_timeout(
                _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
                now=LATER), termination_confirmed=False, now=LATER)
        fenced = tr.require_fencing(waiting, now=LATER)
        issued = tr.issue_replacement_fence(fenced, fencing_token=5,
                                            generation=5, now=LATER)
        with self.assertRaises(tr.ReplacementDenied) as downgraded:
            tr.issue_replacement_fence(issued, fencing_token=3, generation=3,
                                       now=LATER)
        self.assertEqual(downgraded.exception.reason_code,
                         "FENCING_TOKEN_NOT_MONOTONIC")
        with self.assertRaises(tr.ReplacementDenied) as gen_lower:
            tr.issue_replacement_fence(issued, fencing_token=5, generation=3,
                                       now=LATER)
        self.assertEqual(gen_lower.exception.reason_code,
                         "GENERATION_NOT_MONOTONIC")
        self.assertEqual(issued["replacement_fence"]["fencing_token"], 5)
        self.assertEqual(len(issued["fencing_history"]), 1)
        advanced = tr.issue_replacement_fence(issued, fencing_token=6,
                                              generation=6, now=LATER)
        self.assertEqual(advanced["replacement_fence"]["fencing_token"], 6)
        self.assertEqual(len(advanced["fencing_history"]), 2)
        self.assertFalse(tr.can_dispatch_replacement(
            issued, new_fencing_token=4, new_generation=6)["allowed"])

    def test_issue_replacement_fence_requires_fencing_required_state(self):
        with self.assertRaises(tr.InvalidTransition):
            tr.issue_replacement_fence(self._concluded(), fencing_token=2,
                                       now=LATER)

    def test_next_attempt_token_is_strictly_greater(self):
        self.assertEqual(tr.next_attempt_token([]), 1)
        self.assertEqual(tr.next_attempt_token([1, 3, 2]), 4)
        self.assertEqual(tr.next_attempt_token(
            [_record(fencing_token=1), _record(attempt_id="A3", fencing_token=5)]), 6)
        self.assertEqual(tr.next_attempt_token([0, True, "x"]), 1)


# --------------------------------------------------------------------------- #
# 7. recovered result gating
# --------------------------------------------------------------------------- #
class TestRecoveredResultGate(_TempCase):
    def _with_artifacts(self):
        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
            now=LATER)
        return tr.conclude_reconciliation(
            record, termination_confirmed=True, harvest=_harvest(self.workspace),
            now=LATER)

    def test_no_artifacts_and_non_terminal_records_are_not_recoverable(self):
        no_artifacts = tr.conclude_reconciliation(
            tr.begin_reconciliation(tr.detect_timeout(
                _record(), timeout_kind=tr.AGENT_EXECUTION_TIMEOUT, now=LATER),
                now=LATER),
            termination_confirmed=True,
            harvest=_harvest(self.workspace, artifact_paths=[]), now=LATER)
        result = tr.evaluate_recovered_result(no_artifacts)
        self.assertFalse(result["eligible"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["reason_code"], "NO_COMPLETE_ARTIFACTS")
        running = tr.evaluate_recovered_result(_record())
        self.assertEqual(running["reason_code"],
                         "RECOVERY_NOT_CONCLUDED_WITH_ARTIFACTS")

    def test_with_artifacts_without_gate_is_only_pending(self):
        result = tr.evaluate_recovered_result(self._with_artifacts())
        self.assertTrue(result["eligible"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "PENDING_EVIDENCE_GATE")
        self.assertEqual(result["reason_code"], "EVIDENCE_GATE_REQUIRED")
        self.assertTrue(result["recovered_artifacts_are_not_success"])

    def test_untrusted_gate_is_rejected(self):
        record = self._with_artifacts()
        for gate in (_gate("INVALID"), _gate("UNKNOWN"), _gate("MISSING"),
                     _gate("VALID", legacy_exempt=True),
                     _gate("VALID", audit_tag="legacy_unverified"),
                     _gate("INDEPENDENCE_VIOLATION")):
            with self.subTest(gate=gate):
                result = tr.evaluate_recovered_result(record, evidence_gate=gate)
                self.assertFalse(result["eligible"])
                self.assertFalse(result["verified"])
                self.assertEqual(result["status"], "REJECTED")
                self.assertEqual(result["reason_code"], "EVIDENCE_GATE_NOT_VALID")

    def test_valid_gate_without_claim_still_not_verified(self):
        result = tr.evaluate_recovered_result(self._with_artifacts(),
                                              evidence_gate=_gate())
        self.assertTrue(result["eligible"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "EVIDENCE_VALID_PENDING_CLAIM")
        self.assertEqual(result["evidence_status"], "VALID")

    def test_timeout_execution_state_contradicts_success_claim(self):
        result = tr.evaluate_recovered_result(
            self._with_artifacts(), evidence_gate=_gate(), claim=_claim(),
            execution=_execution(state="TIMEOUT"))
        self.assertFalse(result["eligible"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "CLAIM_CONTRADICTED")
        self.assertEqual(result["reason_code"], "CLAIM_GATE_NOT_CONSISTENT")
        self.assertEqual(result["claim_verdict"]["verdict"], "CONTRADICTED")
        self.assertIn("EXECUTION_STATE_CONFLICT",
                      result["claim_verdict"]["conflicts"])

    def test_consistent_success_claim_with_valid_gate_verifies(self):
        result = tr.evaluate_recovered_result(
            self._with_artifacts(), evidence_gate=_gate(), claim=_claim(),
            execution=_execution())
        self.assertTrue(result["eligible"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["status"], "VERIFIED")
        self.assertEqual(result["reason_code"], "RECOVERED_ARTIFACTS_VERIFIED")
        self.assertEqual(result["claim_verdict"]["verdict"], "CONSISTENT")

    def test_claim_from_other_attempt_is_contradicted(self):
        result = tr.evaluate_recovered_result(
            self._with_artifacts(), evidence_gate=_gate(), claim=_claim(),
            execution=_execution(attempt_id="A2"))
        self.assertEqual(result["status"], "CLAIM_CONTRADICTED")
        self.assertIn("ATTEMPT_MISMATCH", result["claim_verdict"]["conflicts"])

    def test_non_success_claim_is_not_verified(self):
        result = tr.evaluate_recovered_result(
            self._with_artifacts(), evidence_gate=_gate(),
            claim=_claim(claimed_success=False), execution=_execution())
        self.assertTrue(result["eligible"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "NOT_A_SUCCESS_CLAIM")

    def test_claim_requires_execution_mapping(self):
        with self.assertRaises(tr.TimeoutRecoveryError) as caught:
            tr.evaluate_recovered_result(self._with_artifacts(),
                                         evidence_gate=_gate(), claim=_claim())
        self.assertEqual(caught.exception.reason_code,
                         "EXECUTION_REQUIRED_FOR_CLAIM")

    def test_subject_and_gate_association_mismatch_rejected(self):
        record = self._with_artifacts()
        mismatch = tr.evaluate_recovered_result(
            record, subject={"task_id": "TASK-4", "attempt_id": "A1",
                             "run_id": "other-run", "round_id": "TASK-4-R1"})
        self.assertEqual(mismatch["status"], "REJECTED")
        self.assertEqual(mismatch["reason_code"], "RESULT_ASSOCIATION_MISMATCH")
        ok = tr.evaluate_recovered_result(
            record, subject={"task_id": "TASK-4", "attempt_id": "A1",
                             "run_id": "run-1", "round_id": "TASK-4-R1"})
        self.assertEqual(ok["status"], "PENDING_EVIDENCE_GATE")
        gate_run = tr.evaluate_recovered_result(
            record, evidence_gate=_gate(run_id="other-run"))
        self.assertEqual(gate_run["reason_code"], "RESULT_ASSOCIATION_MISMATCH")
        self.assertEqual(gate_run["detail"], "GATE_RUN_ID_MISMATCH")
        gate_ref = tr.evaluate_recovered_result(
            record, evidence_gate=_gate(evidence_ref={"run_id": "other-run"}))
        self.assertEqual(gate_ref["reason_code"], "RESULT_ASSOCIATION_MISMATCH")
        self.assertEqual(gate_ref["detail"], "GATE_EVIDENCE_REF_RUN_MISMATCH")
        gate_ref_task = tr.evaluate_recovered_result(
            record, evidence_gate=_gate(evidence_ref={"task_id": "OTHER"}))
        self.assertEqual(gate_ref_task["detail"], "GATE_EVIDENCE_REF_TASK_MISMATCH")
        gate_ref_attempt = tr.evaluate_recovered_result(
            record, evidence_gate=_gate(evidence_ref={"attempt_id": "A9"}))
        self.assertEqual(gate_ref_attempt["detail"],
                         "GATE_EVIDENCE_REF_ATTEMPT_MISMATCH")

    def test_claim_and_execution_task_mismatch_rejected(self):
        record = self._with_artifacts()
        claim_other = tr.evaluate_recovered_result(
            record, evidence_gate=_gate(),
            claim=_claim(task_id="OTHER"), execution=_execution())
        self.assertEqual(claim_other["status"], "REJECTED")
        self.assertEqual(claim_other["reason_code"], "RESULT_ASSOCIATION_MISMATCH")
        self.assertEqual(claim_other["detail"], "CLAIM_TASK_MISMATCH")
        execution_other = tr.evaluate_recovered_result(
            record, evidence_gate=_gate(),
            claim=_claim(), execution=_execution(task_id="OTHER"))
        self.assertEqual(execution_other["status"], "REJECTED")
        self.assertEqual(execution_other["reason_code"],
                         "RESULT_ASSOCIATION_MISMATCH")
        self.assertEqual(execution_other["detail"], "EXECUTION_TASK_MISMATCH")

    def test_forged_history_transition_chain_rejected(self):
        record = self._with_artifacts()
        bad_jump = copy.deepcopy(record)
        bad_jump["history"] = [
            {"from": None, "to": tr.RUNNING, "at": NOW},
            {"from": tr.RUNNING, "to": tr.TIMEOUT_WITH_ARTIFACTS, "at": LATER},
        ]
        with self.assertRaises(tr.TimeoutRecoveryError) as jump:
            tr.validate_record(bad_jump)
        self.assertIn("HISTORY_INVALID_TRANSITION", jump.exception.problems)

        missing_kind = copy.deepcopy(record)
        missing_kind["timeout_kind"] = None
        with self.assertRaises(tr.TimeoutRecoveryError) as kind:
            tr.validate_record(missing_kind)
        self.assertIn("MISSING_TIMEOUT_KIND", kind.exception.problems)

        no_isolation_proof = copy.deepcopy(record)
        no_isolation_proof["termination_confirmed"] = False
        no_isolation_proof["handle_writable"] = True
        with self.assertRaises(tr.TimeoutRecoveryError) as proof:
            tr.validate_record(no_isolation_proof)
        self.assertIn("ISOLATION_PROOF_MISSING", proof.exception.problems)

        unexpected_isolation = copy.deepcopy(_record())
        unexpected_isolation["isolated"] = True
        with self.assertRaises(tr.TimeoutRecoveryError) as isolated:
            tr.validate_record(unexpected_isolation)
        self.assertIn("UNEXPECTED_ISOLATION", isolated.exception.problems)

    def test_harvest_flag_recomputation_does_not_grant_success_alone(self):
        """validate_harvest recomputes `complete` but never verifies on disk;
        disk verification is collect_harvest's job and VERIFIED additionally
        requires a trusted Evidence Gate plus a consistent success Claim Gate.
        """
        record = copy.deepcopy(self._with_artifacts())
        record["harvest"]["independent_verification"]["ok"] = False
        with self.assertRaises(tr.HarvestInvalid) as caught:
            tr.validate_harvest(record["harvest"], record=record)
        self.assertEqual(caught.exception.reason_code,
                         "HARVEST_COMPLETENESS_MISMATCH")
        # Even with a structurally complete harvest, recovered artifacts alone
        # never yield verified=True without the Evidence/Claim Gate chain.
        pending = tr.evaluate_recovered_result(self._with_artifacts())
        self.assertFalse(pending["verified"])
        self.assertEqual(pending["status"], "PENDING_EVIDENCE_GATE")
        pending_claim = tr.evaluate_recovered_result(
            self._with_artifacts(), evidence_gate=_gate())
        self.assertFalse(pending_claim["verified"])
        self.assertEqual(pending_claim["status"], "EVIDENCE_VALID_PENDING_CLAIM")

    def test_tampered_harvest_in_record_is_rejected(self):
        record = copy.deepcopy(self._with_artifacts())
        record["harvest"]["manifest"]["complete"] = False
        result = tr.evaluate_recovered_result(record, evidence_gate=_gate())
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["reason_code"], "HARVEST_INVALID")

    def test_late_recovered_result_for_another_round_is_rejected(self):
        record = self._with_artifacts()
        result = tr.evaluate_recovered_result(
            record, subject={"task_id": "TASK-4", "attempt_id": "A1",
                             "run_id": "run-1", "round_id": "TASK-4-R2"})
        self.assertFalse(result["eligible"])
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["reason_code"], "RESULT_ASSOCIATION_MISMATCH")

    def test_forged_record_state_or_harvest_is_rejected(self):
        record = self._with_artifacts()
        verified = copy.deepcopy(record)
        verified["verified"] = True
        with self.assertRaises(tr.TimeoutRecoveryError) as caught:
            tr.validate_record(verified)
        self.assertIn("TIMEOUT_STATE_CANNOT_BE_VERIFIED",
                      caught.exception.problems)
        broken_harvest = copy.deepcopy(record)
        broken_harvest["harvest"]["manifest"]["complete"] = False
        with self.assertRaises(tr.TimeoutRecoveryError) as caught2:
            tr.validate_record(broken_harvest)
        self.assertEqual(caught2.exception.reason_code, "HARVEST_INVALID")
        forged_state = copy.deepcopy(_record())
        forged_state["state"] = tr.TIMEOUT_WITH_ARTIFACTS
        with self.assertRaises(tr.TimeoutRecoveryError) as caught3:
            tr.validate_record(forged_state)
        self.assertIn("HISTORY_STATE_MISMATCH", caught3.exception.problems)
        self.assertIn("HARVEST_INVALID", caught3.exception.problems)
        # A forged record cannot be persisted through the fenced write path.
        with self.assertRaises(tr.TimeoutRecoveryError):
            tr.write_record(self.root, forged_state, fence=_fence(),
                            snapshot_provider=lambda _r: _snapshot())

    def test_side_effect_semantics_and_idempotency_key(self):
        record = self._with_artifacts()
        self.assertEqual(record["side_effect_semantics"], "NOT_EXACTLY_ONCE")
        result = tr.evaluate_recovered_result(record, evidence_gate=_gate())
        self.assertEqual(result["side_effect_semantics"], "NOT_EXACTLY_ONCE")
        key = tr.idempotency_key(task_id="TASK-4", round_id="TASK-4-R1",
                                 attempt_id="A1", run_id="run-1",
                                 action="cleanup", target="pid:4321")
        self.assertTrue(key.startswith("cleanup:"))
        self.assertEqual(key, tr.idempotency_key(
            task_id="TASK-4", round_id="TASK-4-R1", attempt_id="A1",
            run_id="run-1", action="cleanup", target="pid:4321"))
        self.assertNotEqual(key, tr.idempotency_key(
            task_id="TASK-4", round_id="TASK-4-R1", attempt_id="A1",
            run_id="run-1", action="cleanup", target="pid:9999"))
        self.assertNotEqual(key, tr.idempotency_key(
            task_id="TASK-4", round_id="TASK-4-R1", attempt_id="A1",
            run_id="run-1", action="harvest", target="pid:4321"))
        with self.assertRaises(tr.TimeoutRecoveryError) as caught:
            tr.idempotency_key(task_id="", attempt_id="A1", action="cleanup")
        self.assertEqual(caught.exception.reason_code,
                         "MISSING_IDEMPOTENCY_FIELDS")


class TestCliSurface(_TempCase):
    def _run(self, **kwargs):
        from types import SimpleNamespace
        from agent_evolution_protocol import cli

        args = SimpleNamespace(coord_root=self.root, action="list", source=None,
                               claim_timeout_seconds=None, task=None,
                               attempt_id=None)
        for key, value in kwargs.items():
            setattr(args, key, value)
        out = io.StringIO()
        original = __import__("sys").stdout
        __import__("sys").stdout = out
        try:
            code = cli.coord_timeout_recovery(args)
        finally:
            __import__("sys").stdout = original
        return code, json.loads(out.getvalue())

    def test_classify_show_and_list(self):
        from agent_evolution_protocol import cli

        code, payload = self._run(action="classify", source="adapter")
        self.assertEqual(code, 0)
        self.assertEqual(payload["timeout_kind"], "DELIVERY_TIMEOUT")
        self.assertEqual(payload["limit_seconds"], 60)
        self.assertFalse(payload["proves_subtask_ended"])
        code, payload = self._run(action="classify", source="claim",
                                  claim_timeout_seconds=5)
        self.assertEqual(payload["limit_seconds"], 30)

        record = tr.begin_reconciliation(tr.detect_timeout(
            _record(), timeout_kind=tr.DELIVERY_TIMEOUT, now=LATER), now=LATER)
        tr.write_record(self.root, record, fence=_fence(),
                        snapshot_provider=lambda _r: _snapshot())
        code, shown = self._run(action="show", task="TASK-4", attempt_id="A1")
        self.assertEqual(code, 0)
        self.assertTrue(shown["found"])
        self.assertEqual(shown["record"]["state"], tr.RECONCILING)
        code, missing = self._run(action="show", task="TASK-4",
                                  attempt_id="A404")
        self.assertFalse(missing["found"])
        code, listed = self._run(action="list", task="TASK-4")
        self.assertEqual(len(listed["records"]), 1)
        self.assertEqual(listed["records"][0]["attempt_id"], "A1")

    def test_invalid_cli_arguments_raise_protocol_error(self):
        from agent_evolution_protocol import cli

        for kwargs in ({"action": "classify"},
                       {"action": "classify", "source": "guess"},
                       {"action": "show", "task": "TASK-4"},
                       {"action": "bogus"}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(cli.ProtocolError):
                    self._run(**kwargs)

    def test_record_path_sanitization_avoids_collisions(self):
        first = tr.record_path(self.root, task_id="TASK 4", attempt_id="A/1")
        second = tr.record_path(self.root, task_id="TASK_4", attempt_id="A_1")
        self.assertNotEqual(first, second)


# --------------------------------------------------------------------------- #
# 8. runtime wiring (wake_daemon / coord_supervisor)
# --------------------------------------------------------------------------- #
class _Proc:
    def __init__(self, pid: int, *, ignore_terminate: bool = False):
        self.pid = pid
        self.returncode = None
        self.terminated = False
        self.killed = False
        self._ignore = ignore_terminate

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self._ignore:
            self.returncode = 0

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = 1


class _Popen:
    def __init__(self, *, ignore_terminate: bool = False):
        self.calls: list[list[str]] = []
        self.spawned: list[_Proc] = []
        self._ignore = ignore_terminate

    def __call__(self, cmd, **kwargs):
        proc = _Proc(5000 + len(self.calls), ignore_terminate=self._ignore)
        self.calls.append(list(cmd))
        self.spawned.append(proc)
        return proc


class _FakePopen(subprocess.Popen):
    """Popen-shaped test double to exercise real-Popen identity branches."""

    def __init__(self, pid: int, *, ignore_terminate: bool = False):
        self._child_created = False
        self.pid = pid
        self.returncode = None
        self.terminated = False
        self.killed = False
        self._ignore = ignore_terminate

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self._ignore:
            self.returncode = 0

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = 1


def _audit_rows(root: Path, event: str) -> list[dict]:
    path = coord_supervisor.audit_path(root)
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("event") == event:
            rows.append(row)
    return rows


class TestWiring(_TempCase):
    def test_wake_adapter_timeout_is_delivery_timeout_and_not_replayed(
            self, ):
        root = self.tmp / "coord-wake"
        (root / "messages").mkdir(parents=True)
        adapter = root / "wake_adapters" / "qoder.ps1"
        adapter.parent.mkdir(parents=True)
        adapter.write_text("# fake\n", encoding="utf-8")
        calls: list[list[str]] = []

        def boom(*args, **kwargs):
            calls.append(list(args[0]) if args else [])
            raise subprocess.TimeoutExpired(cmd="pwsh", timeout=60)

        original_adapter_for = wake_daemon.adapter_for
        original_which = wake_daemon.shutil.which
        original_run = wake_daemon.subprocess.run
        try:
            wake_daemon.adapter_for = lambda agent: adapter
            wake_daemon.shutil.which = lambda name: "pwsh"
            wake_daemon.subprocess.run = boom
            session_registry.register(root, agent="qoder", workspace=str(root),
                                      provider="uia", session_id="s1")
            transport = wake_daemon._adapter_transport(root, "qoder")
            result = wake_daemon.route_wake(
                root, agent="qoder", text="please continue",
                event_id="evt-timeout-1", transports=[transport],
                workspace=str(root))
            self.assertEqual(result["status"], "UNCERTAIN")
            attempt = result["attempts"][0]
            self.assertEqual(attempt["status"], "FAILED")
            self.assertEqual(attempt["timeout_kind"], "DELIVERY_TIMEOUT")
            self.assertEqual(attempt["timeout_seconds"], 60)
            self.assertTrue(attempt["delivery_call_ended"])
            self.assertFalse(attempt["subtask_ended"])
            self.assertEqual(attempt["error"], "TimeoutExpired")
            self.assertEqual(len(calls), 1)
            # A second route for the same event must not re-invoke the adapter.
            replay = wake_daemon.route_wake(
                root, agent="qoder", text="please continue",
                event_id="evt-timeout-1", transports=[transport],
                workspace=str(root))
            self.assertEqual(replay["status"], "UNCERTAIN")
            self.assertTrue(replay.get("already_recorded"))
            self.assertEqual(len(calls), 1)
        finally:
            wake_daemon.adapter_for = original_adapter_for
            wake_daemon.shutil.which = original_which
            wake_daemon.subprocess.run = original_run

    def test_claim_deadline_uses_shared_clamp(self):
        def delta(event):
            before = datetime.now(timezone.utc)
            parsed = datetime.fromisoformat(wake_daemon.claim_deadline(event))
            after = datetime.now(timezone.utc)
            return (parsed - before).total_seconds(), (parsed - after).total_seconds()

        low_before, low_after = delta({"claim_timeout_seconds": 5})
        self.assertLessEqual(low_before, 32)
        self.assertGreaterEqual(low_after, 28)
        high_before, high_after = delta({"claim_timeout_seconds": 999999})
        self.assertLessEqual(high_before, 86402)
        self.assertGreaterEqual(high_after, 86398)
        default_before, default_after = delta({})
        self.assertLessEqual(default_before, 602)
        self.assertGreaterEqual(default_after, 598)
        bad_before, bad_after = delta({"claim_timeout_seconds": "abc"})
        self.assertLessEqual(bad_before, 602)
        self.assertGreaterEqual(bad_after, 598)

    def test_wake_daemon_direct_source_loader_supports_claim_deadline(self):
        import importlib.util
        source = (Path(wake_daemon.__file__).resolve().parent / "wake_daemon.py")
        spec = importlib.util.spec_from_file_location(
            "wake_daemon_direct_loader_test", source)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        deadline = module.claim_deadline({"claim_timeout_seconds": 5})
        self.assertTrue(deadline)
        self.assertIn("T", deadline)

    def test_supervisor_records_identity_and_graceful_termination(self):
        root = self.tmp / "coord-sup"
        root.mkdir()
        popen = _Popen()
        supervisor = coord_supervisor.Supervisor(
            root, workspace=self.workspace, max_cycles=1, enable_cockpit=False,
            enable_evolution=False, grace_seconds=0.05, popen_factory=popen,
            stream=io.StringIO())
        self.assertEqual(supervisor.run(), 0)
        state = coord_supervisor.read_state(root)
        self.assertTrue(state["supervisor"]["execution_id"].startswith(
            "coord-supervisor:"))
        wake = state["components"]["wake"]
        self.assertEqual(wake["handle_source"], "supervisor_process_handle")
        self.assertIn("process_started_at", wake)
        self.assertTrue(wake["command_line"])
        started = _audit_rows(root, "component_started")[0]
        self.assertEqual(started["handle_source"], "supervisor_process_handle")
        self.assertIn("process_started_at", started)
        stopped = _audit_rows(root, "component_stopped")[0]
        self.assertFalse(stopped["forced"])
        termination = stopped["termination"]
        for key in ("pid", "ppid", "command_line", "handle_source", "at",
                    "exit_code"):
            self.assertIn(key, termination)
        self.assertEqual(termination["pid"], 5000)
        self.assertEqual(termination["ppid"], os.getpid())
        self.assertEqual(termination["handle_source"],
                         "supervisor_process_handle")
        self.assertTrue(termination["authorized"])
        self.assertEqual(termination["reason_code"], "WHITELISTED_GRACEFUL_STOP")
        self.assertFalse(termination["forced"])

    def test_supervisor_forced_kill_is_whitelisted_after_grace(self):
        root = self.tmp / "coord-sup-force"
        root.mkdir()
        stubborn = _Proc(5100, ignore_terminate=True)
        popen = _Popen(ignore_terminate=True)
        popen.spawned = [stubborn]
        popen.calls = [["wake"]]
        forced_calls: list[_Proc] = []

        original_force = coord_supervisor._force_kill

        def fake_force(proc):
            forced_calls.append(proc)
            proc.kill()
            return True

        try:
            coord_supervisor._force_kill = fake_force
            supervisor = coord_supervisor.Supervisor(
                root, workspace=self.workspace, max_cycles=1,
                enable_cockpit=False, enable_evolution=False, grace_seconds=0.05,
                popen_factory=lambda cmd, **kw: popen.spawned.pop(0),
                stream=io.StringIO())
            self.assertEqual(supervisor.run(), 0)
        finally:
            coord_supervisor._force_kill = original_force
        self.assertEqual(forced_calls, [stubborn])
        self.assertTrue(stubborn.killed)
        stopped = _audit_rows(root, "component_stopped")[0]
        self.assertTrue(stopped["forced"])
        termination = stopped["termination"]
        self.assertTrue(termination["authorized"])
        self.assertEqual(termination["reason_code"],
                         "WHITELISTED_TREE_KILL_AFTER_GRACE")
        self.assertEqual(termination["command"]["windows"],
                         ["taskkill", "/PID", "5100", "/T", "/F"])
        self.assertTrue(termination["forced"])
        self.assertEqual(termination["exit_code"], 1)

    def test_supervisor_unverifiable_identity_still_terminates_via_handle(self):
        root = self.tmp / "coord-sup-identity"
        root.mkdir()
        fake = _FakePopen(5300, ignore_terminate=False)
        popen = _Popen()
        popen.spawned = [fake]
        popen.calls = [["wake"]]
        original_token = coord_supervisor._process_started_token
        try:
            coord_supervisor._process_started_token = lambda _pid: ""
            supervisor = coord_supervisor.Supervisor(
                root, workspace=self.workspace, max_cycles=1,
                enable_cockpit=False, enable_evolution=False, grace_seconds=0.05,
                popen_factory=lambda cmd, **kw: popen.spawned.pop(0),
                stream=io.StringIO())
            self.assertEqual(supervisor.run(), 0)
        finally:
            coord_supervisor._process_started_token = original_token
        self.assertTrue(fake.terminated)
        self.assertFalse(fake.killed)
        stopped = _audit_rows(root, "component_stopped")[0]
        self.assertFalse(stopped["forced"])
        termination = stopped["termination"]
        self.assertFalse(termination["authorized"])
        self.assertEqual(termination["fallback"], "handle_terminate")
        self.assertIsInstance(termination["wait_seconds"], (int, float))
        self.assertLess(termination["wait_seconds"], 0.05)

    def test_supervisor_unverifiable_identity_falls_back_to_handle_kill(self):
        root = self.tmp / "coord-sup-identity-kill"
        root.mkdir()
        stubborn = _FakePopen(5400, ignore_terminate=True)
        popen = _Popen(ignore_terminate=True)
        popen.spawned = [stubborn]
        popen.calls = [["wake"]]
        force_calls: list[_FakePopen] = []
        original_force = coord_supervisor._force_kill
        original_token = coord_supervisor._process_started_token
        try:
            coord_supervisor._force_kill = lambda proc: force_calls.append(proc) or True
            coord_supervisor._process_started_token = lambda _pid: ""
            supervisor = coord_supervisor.Supervisor(
                root, workspace=self.workspace, max_cycles=1,
                enable_cockpit=False, enable_evolution=False, grace_seconds=0.05,
                popen_factory=lambda cmd, **kw: popen.spawned.pop(0),
                stream=io.StringIO())
            self.assertEqual(supervisor.run(), 0)
        finally:
            coord_supervisor._force_kill = original_force
            coord_supervisor._process_started_token = original_token
        self.assertTrue(stubborn.terminated)
        self.assertTrue(stubborn.killed)
        self.assertEqual(force_calls, [])
        stopped = _audit_rows(root, "component_stopped")[0]
        self.assertTrue(stopped["forced"])
        termination = stopped["termination"]
        self.assertFalse(termination["authorized"])
        self.assertTrue(termination["forced"])
        self.assertEqual(termination["fallback"], "handle_kill")


def test_wake_consume_timeout_is_delivery_timeout(tmp_path, monkeypatch):
    queue = tmp_path / "wake_queue"
    queue.mkdir()
    adapters = tmp_path / "wake_adapters"
    adapters.mkdir()
    (adapters / "qoder.ps1").write_text("", encoding="utf-8")
    monkeypatch.setattr(wake_daemon, "QUEUE", queue)
    monkeypatch.setattr(wake_daemon, "DONE", tmp_path / "wake_done")
    monkeypatch.setattr(wake_daemon, "FAILED", tmp_path / "wake_failed")
    monkeypatch.setattr(wake_daemon, "PENDING", tmp_path / "wake_pending")
    monkeypatch.setattr(wake_daemon, "LOG", tmp_path / "wake_log.jsonl")
    monkeypatch.setattr(wake_daemon, "ADAPTERS", adapters)
    monkeypatch.setattr(wake_daemon, "_DEFER_LOGGED", {})
    monkeypatch.setattr(wake_daemon.shutil, "which", lambda name: "pwsh.exe")

    def boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pwsh", timeout=60)

    monkeypatch.setattr(wake_daemon.subprocess, "run", boom)
    path = queue / "timeout.json"
    path.write_text(json.dumps({
        "id": "timeout", "type": "wake_request", "sender": "codex",
        "to": "qoder", "task": "T1", "reason": "check status",
    }), encoding="utf-8")
    assert wake_daemon.consume(path) == 3
    assert (tmp_path / "wake_failed" / "timeout.json").is_file()
    entries = [json.loads(line) for line in
               (tmp_path / "wake_log.jsonl").read_text(encoding="utf-8").splitlines()]
    last = entries[-1]
    assert last["status"] == "adapter-timeout"
    assert last["timeout_kind"] == "DELIVERY_TIMEOUT"
    assert last["timeout_seconds"] == 60
    assert last["delivery_call_ended"] is True
    assert last["subtask_ended"] is False


if __name__ == "__main__":
    unittest.main()
