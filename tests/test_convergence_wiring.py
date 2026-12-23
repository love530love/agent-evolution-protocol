"""Convergence Gate runtime wiring tests (TASK-003B, v0.7.26).

Covers the TASK-003B acceptance matrix agreed with ChatGPT / Google AI:

* explicit persisted ``challenge_result`` projection only from a current-round
  agent_result event whose TASK-002 Evidence Gate is VALID;
* challenge file / task / round / identity / heterogeneity validation;
* old-round late events never reopen or pollute the current round;
* duplicate event / duplicate challenge idempotency;
* convergence criteria (target_met, blockers, blocking challenge, independence);
* human override is audit-only (never forges VERIFIED/CONVERGED_DONE);
* ``--force-round`` opens a brand-new round and preserves old history;
* one atomic ``save_state`` commits rounds + challenge_results + evidence_gates
  + processed_events, and a failed save leaves no half-commit;
* two concurrent processes on the same task round lose no update and converge
  exactly once.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    convergence_gate, evolution_loop, roles_scaffold, state_store,
)
from agent_evolution_protocol.coordination.subagent_evidence import (
    SCHEMA_VERSION, compute_evidence_sha256, run_dir, write_manifest,
)
from agent_evolution_protocol.federation import locking

T0 = "2026-12-21T10:00:00Z"
T1 = "2026-12-21T10:05:00Z"
NOW = "2026-12-23T01:00:00+00:00"
NOW2 = "2026-12-23T01:05:00+00:00"
NOW3 = "2026-12-23T01:10:00+00:00"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lock_busy(path, *, timeout: float = 0.15) -> bool:
    outcome: dict[str, bool] = {}

    def probe() -> None:
        try:
            with locking.workspace_lock(path, timeout=timeout):
                outcome["busy"] = False
        except locking.LockTimeout:
            outcome["busy"] = True

    worker = threading.Thread(target=probe, daemon=True)
    worker.start()
    worker.join(5.0)
    return outcome.get("busy", True)


def _run_cli(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


class _WiringCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "coord"
        (self.root / "messages").mkdir(parents=True)
        self.evidence_root = self.tmp / "evidence"
        self.task = "TASK-1"
        self._roles()
        state_store.reset_lock_stack()

    def _roles(self, *, catfish=("codex",)) -> None:
        path = roles_scaffold.roles_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema": roles_scaffold.SCHEMA,
            "updated_at": "2026-12-23T00:00:00+00:00",
            "roles": {"qoder": "commander"},
            "pools": {
                "commander": ["qoder"],
                "executor": ["qoder", "codex", "claude"],
                "catfish": list(catfish),
            },
            "agents": {
                "qoder": {"role": "commander"},
                "codex": {"role": "catfish"},
                "claude": {"role": "executor"},
            },
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _task_state(self, *, task=None, **extra) -> Path:
        task = task or self.task
        path = self.root / "task_states" / f"{task}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "task": task,
            "phase": "in_progress",
            "goal": "ship the feature",
            "owner": "qoder",
            "evidence": [],
        }
        payload.update(extra)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        return path

    def _create_run(self, run_id: str, role_id: str, *, task=None,
                    provider_id: str = "provider-a",
                    provider_session_id: str = "sess",
                    output_content: bytes = b"ok\n") -> dict:
        task = task or self.task
        rd = run_dir(self.evidence_root, task, run_id)
        for sub in ("input", "output", "raw", "verification"):
            (rd / sub).mkdir(parents=True, exist_ok=True)
        (rd / "input" / "brief.txt").write_bytes(b"brief")
        (rd / "output" / "result.txt").write_bytes(output_content)
        (rd / "raw.log").write_bytes(b"log\n")
        data = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task,
            "run_id": run_id,
            "attempt_id": f"attempt-{run_id}",
            "fencing_token": 1,
            "role_id": role_id,
            "provider_id": provider_id,
            "provider_session_id": provider_session_id,
            "parent_run_id": "parent-run-1",
            "context_lineage": ["parent-run-1"],
            "input_manifest": {"ref": "input/brief.txt",
                               "sha256": _sha(b"brief")},
            "output_manifest": [{
                "path": "output/result.txt",
                "sha256": _sha(output_content),
                "bytes": len(output_content),
            }],
            "started_at": T0,
            "finished_at": T1,
            "exit_code": 0,
            "raw_log_ref": "raw.log",
            "evidence_sha256": "",
        }
        data["evidence_sha256"] = compute_evidence_sha256(data)
        write_manifest(self.evidence_root, data)
        return data

    def _evidence_ref(self, prefix: str = "run", *, task=None,
                      output_content: bytes = b"ok\n") -> dict:
        task = task or self.task
        impl = self._create_run(
            f"{prefix}-impl", "implementer", task=task,
            provider_id="provider-a", provider_session_id="sess-impl",
            output_content=output_content)
        ver = self._create_run(
            f"{prefix}-ver", "verifier", task=task,
            provider_id="provider-b", provider_session_id="sess-ver",
            output_content=output_content)
        crit = self._create_run(
            f"{prefix}-crit", "self_critic", task=task,
            provider_id="provider-c", provider_session_id="sess-crit",
            output_content=output_content)
        refs = {
            "implementer": {"run_id": impl["run_id"],
                            "manifest_sha256": impl["evidence_sha256"]},
            "verifier": {"run_id": ver["run_id"],
                         "manifest_sha256": ver["evidence_sha256"]},
            "self_critic": {"run_id": crit["run_id"],
                            "manifest_sha256": crit["evidence_sha256"]},
        }
        return {
            "run_id": refs["implementer"]["run_id"],
            "manifest_sha256": refs["implementer"]["manifest_sha256"],
            "runs": refs,
        }

    def _record(self, *, agent: str = "qoder", task=None, challenge_id=None,
                round_id=None, run_id=None, attempt_id=None,
                challenge_blocking=None, evidence_ref=None,
                mode: str = "enforced", verified: bool = True,
                outcome: str = "", now: str = NOW) -> dict:
        return evolution_loop.record_agent_result(
            self.root, task_id=task or self.task, agent=agent,
            verified=verified, outcome=outcome,
            evidence=["pytest -q: 12 passed"],
            evidence_ref=evidence_ref, evidence_root=str(self.evidence_root),
            evidence_mode=mode, challenge_id=challenge_id, round_id=round_id,
            run_id=run_id, attempt_id=attempt_id,
            challenge_blocking=challenge_blocking, now=now)

    def _legacy_event(self, *, agent: str = "qoder", task=None,
                      now: str = NOW) -> dict:
        return evolution_loop.record_agent_result(
            self.root, task_id=task or self.task, agent=agent, verified=True,
            evidence=["legacy evidence"], now=now)

    def _new_challenge(self, *, agent: str = "qoder", task=None,
                       now: str = NOW) -> tuple[str, str]:
        """Create one challenge via the compat loop; returns (challenge_id, round_id)."""
        self._legacy_event(agent=agent, task=task, now=now)
        report = evolution_loop.process(self.root, apply=True, now=now)
        actions = [row for row in report["actions"]
                   if row["type"] == evolution_loop.CHALLENGE_ACTION]
        self.assertTrue(actions, report["actions"])
        challenge_id = actions[-1]["challenge_id"]
        state = evolution_loop.load_state(self.root)
        return challenge_id, state["rounds"][task or self.task]["round_id"]

    def _response(self, *, challenge_id: str, agent: str = "claude",
                  task=None, prefix: str = "resp", challenge_blocking=None,
                  round_id=None, mode: str = "enforced",
                  now: str = NOW2) -> dict:
        task = task or self.task
        ref = self._evidence_ref(prefix=prefix, task=task)
        return self._record(
            agent=agent, task=task, challenge_id=challenge_id,
            round_id=round_id, run_id=ref["run_id"],
            attempt_id=f"attempt-{ref['run_id']}",
            challenge_blocking=challenge_blocking, evidence_ref=ref,
            mode=mode, now=now)

    def _state(self) -> dict:
        return evolution_loop.load_state(self.root)

    def _challenge_files(self) -> list[Path]:
        folder = self.root / "legion" / "challenges"
        return list(folder.glob("*.json")) if folder.exists() else []

    def _audit_entries(self, state: dict, kind: str) -> list[dict]:
        return [row for row in state.get("round_audit") or []
                if isinstance(row, dict) and row.get("kind") == kind]


class TestChallengeResultProjection(_WiringCase):
    def test_valid_heterogeneous_response_projects_verified_and_converges(self):
        self._task_state(phase="done")
        challenge_id, round_id = self._new_challenge()
        self.assertEqual(round_id, "TASK-1-R1")
        self.assertEqual(self._state()["rounds"][self.task]["status"],
                         convergence_gate.NEEDS_CHALLENGE)
        event = self._response(challenge_id=challenge_id, agent="claude",
                               prefix="r1")
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced", now=NOW2)

        state = self._state()
        record = state["challenge_results"][challenge_id]
        self.assertEqual(record["schema"], evolution_loop.CHALLENGE_RESULT_SCHEMA)
        self.assertEqual(record["challenge_id"], challenge_id)
        self.assertEqual(record["task_id"], self.task)
        self.assertEqual(record["round_id"], round_id)
        self.assertEqual(record["challenger"], "codex")
        self.assertEqual(record["responder"], "claude")
        self.assertEqual(record["event_id"], event["id"])
        self.assertEqual(record["run_id"], "r1-impl")
        self.assertEqual(record["attempt_id"], "attempt-r1-impl")
        self.assertEqual(record["evidence_gate"], "VALID")
        self.assertEqual(record["status"], convergence_gate.CHALLENGE_VERIFIED)
        self.assertIs(record["heterogeneous"], True)
        self.assertIs(record["blocking"], False)
        self.assertEqual(record["verified_at"], NOW2)

        round_record = state["rounds"][self.task]
        self.assertEqual(round_record["status"],
                         convergence_gate.CONVERGED_DONE)
        self.assertIs(round_record["auto_evolution"], False)
        self.assertEqual(round_record["convergence_reason"],
                         "CONVERGENCE_CRITERIA_MET")
        self.assertEqual(round_record["converged_at"], NOW2)

        convergence_actions = [row for row in report["actions"]
                               if row["type"] == evolution_loop.CONVERGENCE_GATE_ACTION]
        self.assertEqual(len(convergence_actions), 1)
        self.assertEqual(convergence_actions[0]["status"],
                         convergence_gate.CONVERGED_DONE)
        self.assertEqual(convergence_actions[0]["reason_code"],
                         "CONVERGENCE_CRITERIA_MET")
        # The converging response did not derive a second challenge.
        self.assertEqual(
            [row for row in report["actions"]
             if row["type"] == evolution_loop.CHALLENGE_ACTION], [])
        self.assertEqual(len(self._challenge_files()), 1)
        self.assertEqual(
            len(self._audit_entries(state, "convergence_transition")), 1)
        self.assertEqual(
            [row["status"] for row in self._audit_entries(state, "challenge_result")],
            ["PROJECTED"])

    def test_evidence_gate_not_valid_never_produces_verified_challenge_result(self):
        self._task_state(phase="done")
        challenge_id, round_id = self._new_challenge()

        # 1) compat legacy event carrying challenge_id: gate UNKNOWN legacy.
        legacy = evolution_loop.record_agent_result(
            self.root, task_id=self.task, agent="claude", verified=True,
            evidence=["legacy"], challenge_id=challenge_id, now=NOW2)
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="compat", now=NOW2)
        state = self._state()
        self.assertNotIn(challenge_id, state.get("challenge_results") or {})
        self.assertNotEqual(state["rounds"][self.task]["status"],
                            convergence_gate.CONVERGED_DONE)
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "EVIDENCE_GATE_NOT_VALID"
                            and row["event_id"] == legacy["id"]
                            for row in rejections), rejections)
        self.assertTrue(report["actions"])

        # 2) enforced event with a missing manifest: consumer layer refuses it.
        bad_ref = {"run_id": "run-missing", "manifest_sha256": "a" * 64}
        missing = self._record(agent="claude", challenge_id=challenge_id,
                               evidence_ref=bad_ref, mode="compat", now=NOW3)
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced", now=NOW3)
        state = self._state()
        self.assertEqual(report["actions"][0]["type"], "EVIDENCE_GATE")
        self.assertEqual(report["actions"][0]["evidence_status"], "MISSING")
        self.assertNotIn(challenge_id, state.get("challenge_results") or {})
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "EVIDENCE_GATE_NOT_VALID"
                            and row["event_id"] == missing["id"]
                            for row in rejections), rejections)
        self.assertNotEqual(state["rounds"][self.task]["status"],
                            convergence_gate.CONVERGED_DONE)

    def test_missing_challenge_file_is_rejected(self):
        self._task_state(phase="done")
        self._new_challenge()
        ghost = "20261223T000000000000Z-deadbeef"
        event = self._response(challenge_id=ghost, agent="claude", prefix="g1")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        self.assertNotEqual(state["rounds"][self.task]["status"],
                            convergence_gate.CONVERGED_DONE)
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertEqual(rejections[-1]["reason_code"], "CHALLENGE_NOT_FOUND")
        self.assertEqual(rejections[-1]["event_id"], event["id"])

    def test_challenge_task_mismatch_is_rejected(self):
        self._task_state(phase="done")
        self._task_state(task="TASK-2", phase="done")
        challenge_id, _round_id = self._new_challenge()
        other = self._response(challenge_id=challenge_id, agent="claude",
                               task="TASK-2", prefix="t2")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        self.assertNotEqual(state["rounds"]["TASK-2"]["status"],
                            convergence_gate.CONVERGED_DONE)
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "CHALLENGE_TASK_MISMATCH"
                            and row["event_id"] == other["id"]
                            for row in rejections), rejections)

    def test_self_response_is_not_heterogeneous_and_does_not_converge(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        # The challenge target (challenger) is "codex"; codex answering its
        # own challenge must not count as a heterogeneous verification.
        event = self._response(challenge_id=challenge_id, agent="codex",
                               prefix="self")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        self.assertNotEqual(state["rounds"][self.task]["status"],
                            convergence_gate.CONVERGED_DONE)
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "CHALLENGE_NOT_HETEROGENEOUS"
                            and row["event_id"] == event["id"]
                            and row["challenger"] == "codex"
                            and row["responder"] == "codex"
                            for row in rejections), rejections)

    def test_unknown_responder_identity_is_rejected(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        event = self._response(challenge_id=challenge_id, agent="rogue",
                               prefix="rogue")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "INVALID_RESPONDER"
                            and row["event_id"] == event["id"]
                            for row in rejections), rejections)

    def test_duplicate_event_id_is_idempotent(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        self._response(challenge_id=challenge_id, agent="claude", prefix="dup")
        first = evolution_loop.process(self.root, apply=True,
                                       evidence_mode="enforced", now=NOW2)
        self.assertEqual(first["processed"], 1)
        before = json.loads(json.dumps(self._state()))

        second = evolution_loop.process(self.root, apply=True,
                                        evidence_mode="enforced", now=NOW3)
        self.assertEqual(second["processed"], 0)
        self.assertEqual(second["actions"], [])
        after = self._state()
        self.assertEqual(after["challenge_results"], before["challenge_results"])
        self.assertEqual(after["rounds"], before["rounds"])
        self.assertEqual(len(self._audit_entries(after, "convergence_transition")), 1)
        self.assertEqual(len(self._challenge_files()), 1)

    def test_duplicate_challenge_id_does_not_double_count(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        original = self._response(challenge_id=challenge_id, agent="claude",
                                  prefix="first")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        first_record = dict(self._state()["challenge_results"][challenge_id])
        self.assertEqual(first_record["event_id"], original["id"])

        # A second distinct verified event answers the same challenge_id.
        self._response(challenge_id=challenge_id, agent="qoder", prefix="second",
                       now=NOW3)
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW3)
        state = self._state()
        self.assertEqual(len(state["challenge_results"]), 1)
        self.assertEqual(state["challenge_results"][challenge_id], first_record)
        self.assertEqual(state["rounds"][self.task]["status"],
                         convergence_gate.CONVERGED_DONE)
        self.assertEqual(len(self._audit_entries(state, "convergence_transition")), 1)
        statuses = [row["status"] for row in self._audit_entries(state, "challenge_result")]
        self.assertEqual(statuses.count("PROJECTED"), 1)
        self.assertIn("DUPLICATE", statuses)

    def test_forged_unregistered_challenge_file_is_rejected(self):
        self._task_state(phase="done")
        _challenge_id, round_id = self._new_challenge()
        forged_id = "forged-challenge-0001"
        folder = self.root / "legion" / "challenges"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{forged_id}.json").write_text(json.dumps({
            "id": forged_id, "kind": "catfish_challenge", "task": self.task,
            "round_id": round_id, "target": "codex",
        }), encoding="utf-8")
        event = self._response(challenge_id=forged_id, agent="claude",
                               prefix="forged")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        self.assertNotIn(forged_id, state.get("challenge_results") or {})
        self.assertNotEqual(state["rounds"][self.task]["status"],
                            convergence_gate.CONVERGED_DONE)
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "CHALLENGE_NOT_ISSUED_BY_LOOP"
                            and row["event_id"] == event["id"]
                            for row in rejections), rejections)

    def test_tampered_challenge_file_round_or_target_is_rejected(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        path = self.root / "legion" / "challenges" / f"{challenge_id}.json"
        original = json.loads(path.read_text(encoding="utf-8"))

        path.write_text(json.dumps(dict(original, round_id="TASK-1-R9")),
                        encoding="utf-8")
        ev_round = self._response(challenge_id=challenge_id, agent="claude",
                                  prefix="tamper-round", now=NOW2)
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "CHALLENGE_DEFINITION_MISMATCH"
                            and row["event_id"] == ev_round["id"]
                            for row in rejections), rejections)

        path.write_text(json.dumps(dict(original, target="claude")),
                        encoding="utf-8")
        ev_target = self._response(challenge_id=challenge_id, agent="claude",
                                   prefix="tamper-target", now=NOW3)
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW3)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        self.assertNotEqual(state["rounds"][self.task]["status"],
                            convergence_gate.CONVERGED_DONE)
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "CHALLENGE_DEFINITION_MISMATCH"
                            and row["event_id"] == ev_target["id"]
                            for row in rejections), rejections)

    def test_legacy_identity_cannot_impersonate_independent_responder(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        # A roles scaffold exists, so legacy roster-only names are not
        # effective identities of this collaboration.
        self.assertFalse(evolution_loop._effective_identity(self.root, "autoclaw"))
        event = self._response(challenge_id=challenge_id, agent="autoclaw",
                               prefix="legacy")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "INVALID_RESPONDER"
                            and row["event_id"] == event["id"]
                            for row in rejections), rejections)
        # Without any scaffold the legacy bridge roster remains the fallback.
        roles_scaffold.roles_path(self.root).unlink()
        self.assertTrue(evolution_loop._effective_identity(self.root, "autoclaw"))

    def test_hook_agent_mismatching_event_actor_is_rejected(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        event = self._response(challenge_id=challenge_id, agent="claude",
                               prefix="mismatch")
        forged = json.loads(json.dumps(event))
        forged["actor"] = "qoder"
        with mock.patch.object(evolution_loop, "_agent_result_events",
                               return_value=[forged]):
            evolution_loop.process(self.root, apply=True,
                                   evidence_mode="enforced", now=NOW2)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        rejections = [row for row in self._audit_entries(state, "challenge_result")
                      if row.get("status") == "REJECTED"]
        self.assertTrue(any(row["reason_code"] == "RESPONDER_IDENTITY_MISMATCH"
                            and row["event_id"] == event["id"]
                            for row in rejections), rejections)


class TestRoundStalenessAndForceRound(_WiringCase):
    def test_old_round_late_response_does_not_pollute_new_round(self):
        self._task_state(phase="done")
        challenge_id, old_round = self._new_challenge()
        forced = evolution_loop.force_round(
            self.root, self.task, actor="operator",
            reason="start a clean convergence round", now=NOW2)
        self.assertEqual(forced["round_id"], "TASK-1-R2")
        self.assertEqual(forced["previous_round_id"], old_round)
        self.assertIs(forced["inherits_verified"], False)
        self.assertEqual(forced["status"], "OPEN")
        self.assertEqual(forced["history"], [old_round])
        state = self._state()
        self.assertEqual(state["rounds"][self.task]["round_id"], "TASK-1-R2")
        self.assertEqual(len(state["round_history"][self.task]), 1)
        old_snapshot = state["round_history"][self.task][0]
        self.assertEqual(old_snapshot["round_id"], old_round)
        self.assertEqual(old_snapshot["status"], convergence_gate.NEEDS_CHALLENGE)

        # Late response for the old-round challenge arrives without round_id.
        late = self._response(challenge_id=challenge_id, agent="claude",
                              prefix="late", now=NOW3)
        report = evolution_loop.process(self.root, apply=True,
                                        evidence_mode="enforced", now=NOW3)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        self.assertEqual(state["rounds"][self.task]["status"], "OPEN")
        self.assertEqual(len(self._audit_entries(state, "convergence_transition")), 0)
        stale = state["stale_round_events"]
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["event_id"], late["id"])
        self.assertEqual(stale[0]["round_id"], old_round)
        self.assertEqual(stale[0]["current_round_id"], "TASK-1-R2")
        self.assertEqual(stale[0]["reason_code"], "STALE_ROUND_EVENT")
        self.assertIn(late["id"], state["processed_events"])
        self.assertEqual(report["actions"][0]["status"], "STALE_ROUND_EVENT")
        # Old round evidence untouched, new round has no challenge results.
        self.assertEqual(state["round_history"][self.task][0], old_snapshot)

        # An event explicitly stamped with the old round id is also stale.
        explicit = self._record(agent="claude", round_id=old_round,
                                evidence_ref=self._evidence_ref(prefix="explicit"),
                                mode="enforced", now=NOW3)
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW3)
        state = self._state()
        self.assertEqual(state["rounds"][self.task]["status"], "OPEN")
        self.assertEqual(len(state["stale_round_events"]), 2)
        self.assertEqual(state["stale_round_events"][-1]["event_id"], explicit["id"])
        self.assertEqual(len(self._challenge_files()), 1)

    def test_old_round_challenge_with_current_round_id_is_still_stale(self):
        self._task_state(phase="done")
        challenge_id, old_round = self._new_challenge()
        evolution_loop.force_round(
            self.root, self.task, actor="operator",
            reason="start a clean convergence round", now=NOW2)
        # The event claims the *current* round id but answers an old-round
        # challenge: the loop's issue registry must still mark it stale.
        late = self._response(challenge_id=challenge_id, agent="claude",
                              round_id="TASK-1-R2", prefix="liar", now=NOW3)
        report = evolution_loop.process(self.root, apply=True,
                                        evidence_mode="enforced", now=NOW3)
        state = self._state()
        self.assertEqual(state.get("challenge_results"), {})
        self.assertEqual(state["rounds"][self.task]["status"], "OPEN")
        self.assertEqual(len(state["stale_round_events"]), 1)
        self.assertEqual(state["stale_round_events"][0]["event_id"], late["id"])
        self.assertEqual(report["actions"][0]["status"], "STALE_ROUND_EVENT")
        self.assertEqual(len(self._challenge_files()), 1)

    def test_stale_failed_event_does_not_count_or_trigger_destruction(self):
        self._task_state(phase="in_progress")
        _challenge_id, old_round = self._new_challenge()
        evolution_loop.force_round(
            self.root, self.task, actor="operator",
            reason="start a clean convergence round", now=NOW2)
        failed = evolution_loop.record_agent_result(
            self.root, task_id=self.task, agent="qoder", verified=False,
            outcome="failed", evidence=["boom"], round_id=old_round, now=NOW3)
        report = evolution_loop.process(self.root, apply=True, threshold=1,
                                        evidence_mode="enforced", now=NOW3)
        state = self._state()
        self.assertEqual(report["actions"][0]["status"], "STALE_ROUND_EVENT")
        self.assertEqual(report["actions"][0]["event_id"], failed["id"])
        self.assertEqual(
            int((state["tasks"].get(self.task) or {}).get("consecutive_failures") or 0),
            0)
        self.assertEqual(
            [row for row in report["actions"]
             if row["type"] == evolution_loop.DESTRUCTION_ACTION], [])
        self.assertEqual(len(state["stale_round_events"]), 1)
        self.assertEqual(state["rounds"][self.task]["status"], "OPEN")

    def test_stale_event_does_not_write_gates_or_supervisor_review(self):
        self._task_state(phase="done")
        _challenge_id, old_round = self._new_challenge()
        evolution_loop.force_round(
            self.root, self.task, actor="operator",
            reason="start a clean convergence round", now=NOW2)
        stale = evolution_loop.record_agent_result(
            self.root, task_id=self.task, agent="claude", verified=True,
            evidence=["legacy"], evidence_mode="compat",
            round_id=old_round, now=NOW3)
        report = evolution_loop.process(self.root, apply=True,
                                        evidence_mode="enforced", now=NOW3)
        state = self._state()
        self.assertEqual(report["actions"][0]["status"], "STALE_ROUND_EVENT")
        self.assertEqual(report["actions"][0]["event_id"], stale["id"])
        self.assertNotIn(stale["id"], state.get("evidence_gates") or {})
        self.assertEqual(state.get("supervisor_review"), [])
        self.assertEqual(state["rounds"][self.task]["round_id"], "TASK-1-R2")
        self.assertEqual(len(state["round_history"][self.task]), 1)

    def test_evaluate_reports_stale_event_and_blocks_derivation(self):
        self._task_state(phase="done")
        challenge_id, old_round = self._new_challenge()
        evolution_loop.force_round(
            self.root, self.task, actor="operator",
            reason="start a clean convergence round", now=NOW2)
        self._response(challenge_id=challenge_id, agent="claude",
                       prefix="dry-stale", now=NOW3)
        state_file = evolution_loop.state_path(self.root)
        before = state_file.read_bytes()
        evaluated = evolution_loop.evaluate(self.root, evidence_mode="enforced",
                                            now=NOW3)
        self.assertEqual(state_file.read_bytes(), before)
        self.assertEqual(evaluated["actions"][0]["type"],
                         evolution_loop.CONVERGENCE_GATE_ACTION)
        self.assertEqual(evaluated["actions"][0]["status"], "STALE_ROUND_EVENT")
        self.assertEqual(
            [row for row in evaluated["actions"]
             if row["type"] == evolution_loop.CHALLENGE_ACTION], [])

    def test_force_round_on_fresh_task_opens_first_clean_round(self):
        forced = evolution_loop.force_round(
            self.root, "TASK-FRESH", actor="operator", reason="open round",
            now=NOW2)
        self.assertEqual(forced["round_id"], "TASK-FRESH-R1")
        self.assertIsNone(forced["previous_round_id"])
        self.assertIs(forced["inherits_verified"], False)
        self.assertEqual(forced["status"], "OPEN")
        state = self._state()
        self.assertEqual(state["rounds"]["TASK-FRESH"]["round_id"],
                         "TASK-FRESH-R1")
        self.assertNotIn("round_history", state)

    def test_force_round_requires_actor_and_reason(self):
        self._new_challenge()
        with self.assertRaises(ValueError):
            evolution_loop.force_round(self.root, self.task, actor="",
                                       reason="missing actor", now=NOW2)
        with self.assertRaises(ValueError):
            evolution_loop.force_round(self.root, self.task, actor="operator",
                                       reason="", now=NOW2)
        self.assertEqual(self._state()["rounds"][self.task]["round_id"],
                         "TASK-1-R1")

    def test_force_round_preserves_old_evidence_and_overrides(self):
        challenge_id, old_round = self._new_challenge()
        override = evolution_loop.record_override(
            self.root, task=self.task, round_id=old_round, actor="operator",
            reason="risk accepted for now", rule="HUMAN_EXCEPTION",
            before="NEEDS_CHALLENGE", after="HUMAN_EXCEPTION", now=NOW2)
        self.assertEqual(override["round_status"], "NEEDS_CHALLENGE")
        forced = evolution_loop.force_round(
            self.root, self.task, actor="operator", reason="fresh round",
            now=NOW3)
        state = self._state()
        old_snapshot = state["round_history"][self.task][0]
        self.assertEqual(old_snapshot["round_id"], old_round)
        self.assertEqual(len(old_snapshot["overrides"]), 1)
        self.assertEqual(old_snapshot["overrides"][0]["override_id"],
                         override["override"]["override_id"])
        self.assertIs(old_snapshot["auto_evolution"], False)
        self.assertEqual(state["rounds"][self.task]["round_id"],
                         forced["round_id"])
        self.assertEqual(state["rounds"][self.task]["overrides"], [])
        self.assertIs(state["rounds"][self.task]["auto_evolution"], True)
        self.assertIn(challenge_id, state["challenge_rounds"])
        self.assertEqual(state["challenge_rounds"][challenge_id]["round_id"],
                         old_round)
        audit = [row for row in self._audit_entries(state, "force_round")]
        self.assertEqual(audit[-1]["actor"], "operator")
        self.assertEqual(audit[-1]["reason"], "fresh round")
        self.assertIs(audit[-1]["inherits_verified"], False)


class TestConvergenceCriteria(_WiringCase):
    def test_single_verified_challenge_with_target_not_met_does_not_converge(self):
        self._task_state(phase="in_progress")
        challenge_id, _round_id = self._new_challenge()
        self._response(challenge_id=challenge_id, agent="claude", prefix="t")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        self.assertIn(challenge_id, state["challenge_results"])
        self.assertEqual(state["challenge_results"][challenge_id]["status"],
                         convergence_gate.CHALLENGE_VERIFIED)
        round_record = state["rounds"][self.task]
        self.assertEqual(round_record["status"], convergence_gate.NEEDS_CHALLENGE)
        self.assertEqual(round_record["last_convergence_reason"], "TARGET_NOT_MET")

    def test_blockers_prevent_convergence(self):
        challenge_id, _round_id = self._new_challenge()
        self._task_state(phase="done", blockers=["awaiting human signoff"])
        self._response(challenge_id=challenge_id, agent="claude", prefix="b")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        round_record = state["rounds"][self.task]
        self.assertEqual(round_record["status"], convergence_gate.NEEDS_CHALLENGE)
        self.assertEqual(round_record["last_convergence_reason"],
                         "UNRESOLVED_BLOCKERS")

    def test_blocking_challenge_result_prevents_convergence(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        self._response(challenge_id=challenge_id, agent="claude", prefix="blk",
                       challenge_blocking=True)
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        state = self._state()
        self.assertIs(state["challenge_results"][challenge_id]["blocking"], True)
        round_record = state["rounds"][self.task]
        self.assertEqual(round_record["status"], convergence_gate.NEEDS_CHALLENGE)
        self.assertEqual(round_record["last_convergence_reason"],
                         "CHALLENGE_BLOCKING")

    def test_independence_violation_prevents_convergence_and_auto_evolution(self):
        challenge_id, _round_id = self._new_challenge()
        self._task_state(phase="done", independence_violation=True)
        challenges_before = len(self._challenge_files())
        self._response(challenge_id=challenge_id, agent="claude", prefix="ind")
        report = evolution_loop.process(self.root, apply=True,
                                        evidence_mode="enforced", now=NOW2)
        state = self._state()
        round_record = state["rounds"][self.task]
        self.assertEqual(round_record["status"], convergence_gate.NEEDS_CHALLENGE)
        self.assertEqual(round_record["last_convergence_reason"],
                         "INDEPENDENCE_VIOLATION")
        # auto_evolution is false for independence violations: no new challenge.
        self.assertEqual(len(self._challenge_files()), challenges_before)
        blocked = [row for row in report["actions"]
                   if row["type"] == evolution_loop.CONVERGENCE_GATE_ACTION
                   and row["status"] == "DERIVATION_BLOCKED"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason_code"], "INDEPENDENCE_VIOLATION")

    def test_converged_round_is_sticky_and_blocks_further_derivation(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        self._response(challenge_id=challenge_id, agent="claude", prefix="c1")
        evolution_loop.process(self.root, apply=True, evidence_mode="enforced",
                               now=NOW2)
        challenges_before = len(self._challenge_files())
        # A new verified result arrives after convergence.
        self._record(agent="qoder", evidence_ref=self._evidence_ref(prefix="late2"),
                     mode="enforced", now=NOW3)
        report = evolution_loop.process(self.root, apply=True,
                                        evidence_mode="enforced", now=NOW3)
        state = self._state()
        self.assertEqual(state["rounds"][self.task]["status"],
                         convergence_gate.CONVERGED_DONE)
        self.assertEqual(len(self._challenge_files()), challenges_before)
        self.assertEqual(len(self._audit_entries(state, "convergence_transition")), 1)
        blocked = [row for row in report["actions"]
                   if row["type"] == evolution_loop.CONVERGENCE_GATE_ACTION]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason_code"], "ROUND_ALREADY_CONVERGED")


class TestOverrideAudit(_WiringCase):
    def test_human_exception_is_audit_only_and_not_verified(self):
        self._task_state(phase="in_progress")
        challenge_id, round_id = self._new_challenge()
        result = evolution_loop.record_override(
            self.root, task=self.task, round_id=round_id, actor="operator",
            reason="accept residual risk", rule="HUMAN_EXCEPTION",
            before="NEEDS_CHALLENGE", after="HUMAN_EXCEPTION", now=NOW2)
        self.assertEqual(result["round_status"], convergence_gate.NEEDS_CHALLENGE)
        self.assertIs(result["auto_evolution"], False)
        override = result["override"]
        self.assertEqual(override["after"], "HUMAN_EXCEPTION")
        self.assertEqual(override["actor"], "operator")
        self.assertIs(override["modifies_evidence"], False)
        self.assertNotEqual(override["after"], "VERIFIED")

        state = self._state()
        self.assertEqual(state["rounds"][self.task]["status"],
                         convergence_gate.NEEDS_CHALLENGE)
        self.assertEqual(len(state["rounds"][self.task]["overrides"]), 1)
        self.assertEqual(state.get("challenge_results"), {})
        self.assertEqual(len(self._audit_entries(state, "override")), 1)

        # Default override does not continue auto evolution: a new verified
        # result must not derive a new challenge.
        challenges_before = len(self._challenge_files())
        self._record(agent="claude", evidence_ref=self._evidence_ref(prefix="ov"),
                     mode="enforced", now=NOW3)
        report = evolution_loop.process(self.root, apply=True,
                                        evidence_mode="enforced", now=NOW3)
        state = self._state()
        self.assertEqual(len(self._challenge_files()), challenges_before)
        blocked = [row for row in report["actions"]
                   if row["type"] == evolution_loop.CONVERGENCE_GATE_ACTION
                   and row["status"] == "DERIVATION_BLOCKED"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason_code"], "AUTO_EVOLUTION_DISABLED")
        self.assertNotIn(challenge_id, state.get("challenge_results") or {})

    def test_override_cannot_forge_verified_or_converged_done(self):
        self._task_state(phase="done")
        challenge_id, round_id = self._new_challenge()
        with self.assertRaises(convergence_gate.OverrideRejected) as ctx:
            evolution_loop.record_override(
                self.root, task=self.task, round_id=round_id, actor="operator",
                reason="forge", rule="HUMAN_EXCEPTION", before="NEEDS_CHALLENGE",
                after="VERIFIED", now=NOW2)
        self.assertEqual(ctx.exception.reason_code,
                         "OVERRIDE_CANNOT_FORGE_VERIFICATION")
        with self.assertRaises(convergence_gate.OverrideRejected) as ctx:
            evolution_loop.record_override(
                self.root, task=self.task, round_id=round_id, actor="operator",
                reason="forge", rule="HUMAN_EXCEPTION", before="NEEDS_CHALLENGE",
                after="CONVERGED_DONE", now=NOW2)
        self.assertEqual(ctx.exception.reason_code,
                         "OVERRIDE_CANNOT_FORGE_CONVERGENCE")
        state = self._state()
        self.assertEqual(state["rounds"][self.task]["overrides"], [])
        self.assertEqual(state["rounds"][self.task]["status"],
                         convergence_gate.NEEDS_CHALLENGE)
        self.assertEqual(state.get("challenge_results"), {})

    def test_override_round_mismatch_and_unknown_round_rejected(self):
        self._task_state(phase="in_progress")
        _challenge_id, round_id = self._new_challenge()
        with self.assertRaises(convergence_gate.OverrideRejected) as ctx:
            evolution_loop.record_override(
                self.root, task=self.task, round_id="TASK-1-R9",
                actor="operator", reason="wrong round", rule="HUMAN_EXCEPTION",
                before="NEEDS_CHALLENGE", after="HUMAN_EXCEPTION", now=NOW2)
        self.assertEqual(ctx.exception.reason_code, "ROUND_MISMATCH")
        with self.assertRaises(convergence_gate.OverrideRejected) as ctx:
            evolution_loop.record_override(
                self.root, task="TASK-404", round_id=None, actor="operator",
                reason="no round", rule="HUMAN_EXCEPTION",
                before="NEEDS_CHALLENGE", after="HUMAN_EXCEPTION", now=NOW2)
        self.assertEqual(ctx.exception.reason_code, "ROUND_NOT_FOUND")
        self.assertEqual(self._state()["rounds"][self.task]["round_id"], round_id)

    def test_override_continue_auto_evolution_requires_authorization(self):
        self._task_state(phase="in_progress")
        _challenge_id, round_id = self._new_challenge()
        with self.assertRaises(convergence_gate.OverrideRejected) as ctx:
            evolution_loop.record_override(
                self.root, task=self.task, round_id=round_id, actor="operator",
                reason="keep going", rule="HUMAN_EXCEPTION",
                before="NEEDS_CHALLENGE", after="HUMAN_EXCEPTION",
                continue_auto_evolution=True, now=NOW2)
        self.assertEqual(ctx.exception.reason_code, "MISSING_AUTHORIZATION_SOURCE")
        result = evolution_loop.record_override(
            self.root, task=self.task, round_id=round_id, actor="operator",
            reason="keep going", rule="HUMAN_EXCEPTION",
            before="NEEDS_CHALLENGE", after="HUMAN_EXCEPTION",
            continue_auto_evolution=True, authorization_source="user-approval-1",
            now=NOW2)
        self.assertIs(result["auto_evolution"], True)
        self.assertEqual(result["override"]["authorization_source"],
                         "user-approval-1")
        self.assertEqual(result["round_status"], convergence_gate.NEEDS_CHALLENGE)

    def test_override_retention_archives_overflow_without_losing_audit(self):
        self._task_state(phase="in_progress")
        _challenge_id, round_id = self._new_challenge()
        ids: list[str] = []
        with mock.patch.object(evolution_loop, "MAX_ROUND_OVERRIDES", 2):
            for index in range(3):
                result = evolution_loop.record_override(
                    self.root, task=self.task, round_id=round_id,
                    actor="operator", reason=f"ruling {index}",
                    rule="HUMAN_EXCEPTION", before="NEEDS_CHALLENGE",
                    after="HUMAN_EXCEPTION",
                    now=f"2026-12-23T02:0{index}:00+00:00")
                ids.append(result["override"]["override_id"])
        state = self._state()
        kept = [row["override_id"]
                for row in state["rounds"][self.task]["overrides"]]
        self.assertEqual(kept, ids[-2:])
        archive = (self.root / "evolution" / "audit" / "rounds.jsonl")
        self.assertTrue(archive.is_file())
        archived_ids: list[str] = []
        for line in archive.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            record = row.get("record")
            if row.get("kind") == "round_overrides" and isinstance(record, dict):
                archived_ids.append(record.get("override_id"))
        self.assertIn(ids[0], archived_ids)
        self.assertEqual(set(kept) | set(archived_ids), set(ids))

    def test_override_cannot_forge_tokens_in_rule_or_before(self):
        self._task_state(phase="in_progress")
        _challenge_id, round_id = self._new_challenge()
        cases = [
            ({"rule": "VERIFIED"}, "OVERRIDE_CANNOT_FORGE_VERIFICATION"),
            ({"rule": "CONVERGED_DONE"}, "OVERRIDE_CANNOT_FORGE_CONVERGENCE"),
            ({"rule": "status=VERIFIED"}, "OVERRIDE_CANNOT_FORGE_VERIFICATION"),
            ({"before": "VALID"}, "OVERRIDE_CANNOT_FORGE_VERIFICATION"),
            ({"before": "VERIFIED / HUMAN_EXCEPTION"},
             "OVERRIDE_CANNOT_FORGE_VERIFICATION"),
            ({"before": "CONVERGED_DONE"}, "OVERRIDE_CANNOT_FORGE_CONVERGENCE"),
        ]
        for patch_kwargs, expected in cases:
            kwargs = dict(actor="operator", reason="forge",
                          rule="HUMAN_EXCEPTION", before="NEEDS_CHALLENGE",
                          after="HUMAN_EXCEPTION")
            kwargs.update(patch_kwargs)
            with self.subTest(**patch_kwargs):
                with self.assertRaises(convergence_gate.OverrideRejected) as ctx:
                    evolution_loop.record_override(
                        self.root, task=self.task, round_id=round_id,
                        now=NOW2, **kwargs)
                self.assertEqual(ctx.exception.reason_code, expected)
        self.assertEqual(self._state()["rounds"][self.task]["overrides"], [])


class TestRetentionAndArchiveSafety(_WiringCase):
    def test_bounded_retention_keeps_current_round_and_blocking_results(self):
        state = {
            "rounds": {"TASK-1": {"round_id": "TASK-1-R1"}},
            "challenge_results": {
                "keep-current": {"task_id": "TASK-1", "round_id": "TASK-1-R1",
                                 "blocking": False,
                                 "verified_at": "2026-12-23T03:00:00Z"},
                "keep-blocking": {"task_id": "TASK-2", "round_id": "TASK-2-R1",
                                  "blocking": True,
                                  "verified_at": "2026-12-23T01:00:00Z"},
                "old-1": {"task_id": "TASK-3", "round_id": "TASK-3-R1",
                          "blocking": False,
                          "verified_at": "2026-12-23T01:10:00Z"},
                "old-2": {"task_id": "TASK-4", "round_id": "TASK-4-R1",
                          "blocking": False,
                          "verified_at": "2026-12-23T01:20:00Z"},
            },
            "challenge_rounds": {
                "keep-current": {"task_id": "TASK-1", "round_id": "TASK-1-R1",
                                 "created_at": "2026-12-23T03:00:00Z"},
                "old-a": {"task_id": "TASK-3", "round_id": "TASK-3-R1",
                          "created_at": "2026-12-23T01:00:00Z"},
                "old-b": {"task_id": "TASK-4", "round_id": "TASK-4-R1",
                          "created_at": "2026-12-23T01:05:00Z"},
            },
        }
        with mock.patch.object(evolution_loop, "MAX_CHALLENGE_RESULTS", 2):
            archives = evolution_loop._bound_round_state(state)
        self.assertEqual(set(state["challenge_results"]),
                         {"keep-current", "keep-blocking"})
        self.assertEqual(set(state["challenge_rounds"]),
                         {"keep-current", "old-b"})
        kinds = [kind for kind, _ in archives]
        self.assertEqual(kinds.count("challenge_results"), 1)
        self.assertEqual(kinds.count("challenge_rounds"), 1)

    def test_save_state_failure_does_not_write_audit_archive(self):
        self._task_state(phase="in_progress")
        _challenge_id, round_id = self._new_challenge()
        archive = self.root / "evolution" / "audit" / "rounds.jsonl"
        with mock.patch.object(evolution_loop, "MAX_ROUND_OVERRIDES", 1):
            evolution_loop.record_override(
                self.root, task=self.task, round_id=round_id,
                actor="operator", reason="first ruling",
                rule="HUMAN_EXCEPTION", before="NEEDS_CHALLENGE",
                after="HUMAN_EXCEPTION", now=NOW2)
            self.assertFalse(archive.exists())
            with mock.patch.object(evolution_loop, "save_state",
                                   side_effect=OSError("simulated disk full")):
                with self.assertRaises(OSError):
                    evolution_loop.record_override(
                        self.root, task=self.task, round_id=round_id,
                        actor="operator", reason="second ruling",
                        rule="HUMAN_EXCEPTION", before="NEEDS_CHALLENGE",
                        after="HUMAN_EXCEPTION", now=NOW3)
            # The failed commit left no archive rows and kept the old state.
            self.assertFalse(archive.exists())
            self.assertEqual(
                len(self._state()["rounds"][self.task]["overrides"]), 1)
            # A successful retry archives the overflow exactly once.
            evolution_loop.record_override(
                self.root, task=self.task, round_id=round_id,
                actor="operator", reason="second ruling",
                rule="HUMAN_EXCEPTION", before="NEEDS_CHALLENGE",
                after="HUMAN_EXCEPTION", now=NOW3)
            rows = [json.loads(line) for line in
                    archive.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "round_overrides")
            self.assertEqual(
                len(self._state()["rounds"][self.task]["overrides"]), 1)


class TestTransactionAtomicityAndConcurrency(_WiringCase):
    def test_single_save_contains_rounds_challenge_results_evidence_gates_processed_events(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        event = self._response(challenge_id=challenge_id, agent="claude",
                               prefix="tx")
        lock_path = evolution_loop._lock_path(self.root)
        real_save = evolution_loop.save_state
        saves: list[dict] = []

        def spy_save(root, state):
            saves.append({
                "lock_busy": _lock_busy(lock_path),
                "processed": list(state.get("processed_events", [])),
                "gates": json.loads(json.dumps(state.get("evidence_gates", {}))),
                "rounds": json.loads(json.dumps(state.get("rounds", {}))),
                "results": json.loads(json.dumps(
                    state.get("challenge_results", {}))),
            })
            return real_save(root, state)

        with mock.patch.object(evolution_loop, "save_state", spy_save):
            evolution_loop.process(self.root, apply=True,
                                   evidence_mode="enforced", now=NOW2)
        self.assertEqual(len(saves), 1)
        commit = saves[0]
        self.assertIs(commit["lock_busy"], True)
        self.assertIn(event["id"], commit["processed"])
        self.assertEqual(commit["gates"][event["id"]]["status"], "VALID")
        self.assertEqual(commit["rounds"][self.task]["status"],
                         convergence_gate.CONVERGED_DONE)
        self.assertEqual(commit["results"][challenge_id]["status"],
                         convergence_gate.CHALLENGE_VERIFIED)
        self.assertEqual(commit["results"][challenge_id]["event_id"], event["id"])
        self.assertFalse(_lock_busy(lock_path))
        self.assertEqual(state_store.current_levels(), ())

    def test_save_state_failure_leaves_no_half_committed_round_or_processed_event(self):
        self._task_state(phase="done")
        challenge_id, _round_id = self._new_challenge()
        state_file = evolution_loop.state_path(self.root)
        before = state_file.read_bytes()
        before_state = self._state()
        event = self._response(challenge_id=challenge_id, agent="claude",
                               prefix="fail")
        lock_path = evolution_loop._lock_path(self.root)
        with mock.patch.object(evolution_loop, "save_state",
                               side_effect=OSError("simulated disk full")):
            with self.assertRaises(OSError):
                evolution_loop.process(self.root, apply=True,
                                       evidence_mode="enforced", now=NOW2)
        self.assertEqual(state_file.read_bytes(), before)
        state = self._state()
        self.assertNotIn(event["id"], state.get("processed_events", []))
        self.assertEqual(state.get("challenge_results"), {})
        self.assertEqual(state["rounds"][self.task]["status"],
                         before_state["rounds"][self.task]["status"])
        self.assertNotEqual(state["rounds"][self.task]["status"],
                            convergence_gate.CONVERGED_DONE)
        self.assertFalse(_lock_busy(lock_path))

    def test_save_state_failure_leaves_no_orphan_challenge_or_feed_notice(self):
        self._task_state(phase="in_progress")
        self._legacy_event(agent="qoder", now=NOW)
        state_file = evolution_loop.state_path(self.root)
        with mock.patch.object(evolution_loop, "save_state",
                               side_effect=OSError("simulated disk full")):
            with self.assertRaises(OSError):
                evolution_loop.process(self.root, apply=True,
                                       evidence_mode="compat", now=NOW2)
        # No half-committed state, no challenge file, no feed announcement.
        self.assertFalse(state_file.exists())
        self.assertEqual(self._challenge_files(), [])
        feed = evolution_loop.shared_feed.read_feed(self.root, limit=500)
        texts = [str(row.get("text") or "") for row in feed.get("events") or []]
        self.assertFalse(any("[CATFISH_CHALLENGE]" in text for text in texts))
        # Retrying issues exactly one challenge (no duplicate file/feed).
        report = evolution_loop.process(self.root, apply=True,
                                        evidence_mode="compat", now=NOW2)
        created = [row for row in report["actions"]
                   if row["type"] == evolution_loop.CHALLENGE_ACTION]
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]["status"], "CHALLENGE_CREATED")
        self.assertTrue(created[0].get("feed_event_id"))
        self.assertEqual(len(self._challenge_files()), 1)
        feed = evolution_loop.shared_feed.read_feed(self.root, limit=500)
        notices = [row for row in feed.get("events") or []
                   if "[CATFISH_CHALLENGE]" in str(row.get("text") or "")]
        self.assertEqual(len(notices), 1)
        self.assertEqual(len(self._state()["challenge_rounds"]), 1)

    def test_two_concurrent_processes_do_not_lose_updates_or_double_converge(self):
        self._task_state(phase="done")
        cid1, round1 = self._new_challenge()
        cid2, round2 = self._new_challenge()
        self.assertEqual(round1, round2)
        self.assertNotEqual(cid1, cid2)
        ev1 = self._response(challenge_id=cid1, agent="claude", prefix="ca")
        ev2 = self._response(challenge_id=cid2, agent="qoder", prefix="cb")

        barrier = threading.Barrier(2)
        reports: list[dict] = []
        errors: list[BaseException] = []
        guard = threading.Lock()

        def worker() -> None:
            barrier.wait(timeout=10)
            try:
                report = evolution_loop.process(
                    self.root, apply=True, evidence_mode="enforced", now=NOW3)
            except BaseException as exc:  # noqa: BLE001 - recorded for assertion
                with guard:
                    errors.append(exc)
                return
            with guard:
                reports.append(report)

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30.0)
        self.assertEqual(errors, [])
        self.assertEqual(len(reports), 2)
        # Each event is processed exactly once across both concurrent passes.
        self.assertEqual(sum(row["processed"] for row in reports), 2)
        state = self._state()
        for event in (ev1, ev2):
            self.assertEqual(state["processed_events"].count(event["id"]), 1)
        self.assertEqual(set(state["challenge_results"]), {cid1, cid2})
        self.assertEqual(state["challenge_results"][cid1]["event_id"], ev1["id"])
        self.assertEqual(state["challenge_results"][cid2]["event_id"], ev2["id"])
        self.assertEqual(state["rounds"][self.task]["status"],
                         convergence_gate.CONVERGED_DONE)
        self.assertEqual(len(self._audit_entries(state, "convergence_transition")), 1)
        transitions = [
            row for report in reports for row in report["actions"]
            if row["type"] == evolution_loop.CONVERGENCE_GATE_ACTION
            and row.get("status") == convergence_gate.CONVERGED_DONE]
        self.assertEqual(len(transitions), 1)
        # No duplicate challenge derivation from the concurrent passes.
        self.assertEqual(len(self._challenge_files()), 2)


class TestConvergenceCli(_WiringCase):
    def test_cli_force_round_creates_new_round_and_keeps_history(self):
        self._task_state(phase="in_progress")
        _challenge_id, old_round = self._new_challenge()
        code, output = _run_cli([
            "--coord-root", str(self.root), "coord-evolution-loop",
            "--force-round", self.task, "--force-actor", "operator",
            "--force-reason", "start a new convergence round",
        ])
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["round_id"], "TASK-1-R2")
        self.assertEqual(payload["previous_round_id"], old_round)
        self.assertIs(payload["inherits_verified"], False)
        self.assertEqual(payload["status"], "OPEN")
        self.assertEqual(payload["actor"], "operator")
        state = self._state()
        self.assertEqual(state["rounds"][self.task]["round_id"], "TASK-1-R2")
        self.assertEqual(len(state["round_history"][self.task]), 1)

    def test_cli_force_round_requires_actor_and_reason(self):
        self._new_challenge()
        with self.assertRaises(cli.ProtocolError):
            _run_cli([
                "--coord-root", str(self.root), "coord-evolution-loop",
                "--force-round", self.task, "--force-reason", "no actor",
            ])
        with self.assertRaises(cli.ProtocolError):
            _run_cli([
                "--coord-root", str(self.root), "coord-evolution-loop",
                "--force-round", self.task, "--force-actor", "operator",
            ])
        self.assertEqual(self._state()["rounds"][self.task]["round_id"],
                         "TASK-1-R1")

    def test_cli_convergence_override_records_audit_ruling(self):
        self._task_state(phase="in_progress")
        _challenge_id, round_id = self._new_challenge()
        code, output = _run_cli([
            "--coord-root", str(self.root), "coord-convergence-override",
            "--task", self.task, "--round-id", round_id,
            "--actor", "operator", "--reason", "accept residual risk",
            "--rule", "HUMAN_EXCEPTION", "--before", "NEEDS_CHALLENGE",
            "--after", "HUMAN_EXCEPTION",
        ])
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["kind"], "override")
        self.assertEqual(payload["round_id"], round_id)
        self.assertEqual(payload["round_status"], "NEEDS_CHALLENGE")
        self.assertIs(payload["auto_evolution"], False)
        self.assertEqual(payload["override"]["after"], "HUMAN_EXCEPTION")
        state = self._state()
        self.assertEqual(len(state["rounds"][self.task]["overrides"]), 1)
        self.assertEqual(state["rounds"][self.task]["status"],
                         convergence_gate.NEEDS_CHALLENGE)

        with self.assertRaises(cli.ProtocolError):
            _run_cli([
                "--coord-root", str(self.root), "coord-convergence-override",
                "--task", self.task, "--round-id", round_id,
                "--actor", "operator", "--reason", "forge",
                "--rule", "HUMAN_EXCEPTION", "--before", "NEEDS_CHALLENGE",
                "--after", "VERIFIED",
            ])
        self.assertEqual(len(self._state()["rounds"][self.task]["overrides"]), 1)

    def test_cli_convergence_override_requires_core_arguments(self):
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args([
                "--coord-root", str(self.root), "coord-convergence-override",
                "--task", self.task, "--reason", "x", "--rule", "R",
                "--before", "A", "--after", "B",
            ])


if __name__ == "__main__":
    unittest.main()
