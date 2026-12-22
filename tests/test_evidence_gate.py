"""Evidence Gate runtime integration tests (TASK-002B, v0.7.26).

Covers the three layers sharing one validator: entry fail-fast in
``record_agent_result``, the authoritative gate inside ``process()`` under
``evolution/.lock`` (atomic with ``processed_events``) and the consumer
``_event_verified`` recheck used by both ``process()`` and ``evaluate()``.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from agent_evolution_protocol.coordination import (
    conversation_journal, evolution_loop, roles_scaffold, shared_feed,
    state_store, subagent_evidence,
)
from agent_evolution_protocol.coordination.subagent_evidence import (
    ROLES, SCHEMA_VERSION, compute_evidence_sha256, evidence_root_for,
    run_dir, write_manifest,
)
from agent_evolution_protocol.federation import locking

T0 = "2026-12-21T10:00:00Z"
T1 = "2026-12-21T10:05:00Z"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lock_busy(path, *, timeout: float = 0.15) -> bool:
    """True when a sibling thread cannot take ``path`` right now.

    ``workspace_lock`` is re-entrant for the owning thread but exclusive
    across threads and processes, so a short-timeout probe from another
    thread is behavioural proof that the calling thread currently holds it.
    """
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


class _GateCase(unittest.TestCase):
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
                "executor": ["qoder", "codex"],
                "catfish": list(catfish),
            },
            "agents": {"qoder": {"role": "commander"}},
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _create_run(self, run_id: str, role_id: str, *, provider_id: str,
                    provider_session_id: str | None,
                    context_lineage: list[str] | None = None,
                    output_content: bytes = b"ok\n",
                    raw_content: bytes = b"log\n",
                    input_content: bytes = b"brief") -> dict:
        rd = run_dir(self.evidence_root, self.task, run_id)
        for sub in ("input", "output", "raw", "verification"):
            (rd / sub).mkdir(parents=True, exist_ok=True)
        (rd / "input" / "brief.txt").write_bytes(input_content)
        (rd / "output" / "result.txt").write_bytes(output_content)
        (rd / "raw.log").write_bytes(raw_content)
        lineage = (["parent-run-1"] if context_lineage is None
                   else list(context_lineage))
        data = {
            "schema_version": SCHEMA_VERSION,
            "task_id": self.task,
            "run_id": run_id,
            "attempt_id": f"attempt-{run_id}",
            "fencing_token": 1,
            "role_id": role_id,
            "provider_id": provider_id,
            "provider_session_id": provider_session_id,
            "parent_run_id": "parent-run-1",
            "context_lineage": lineage,
            "input_manifest": {"ref": "input/brief.txt",
                               "sha256": _sha(input_content)},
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

    def _three_roles(self, *, verifier_lineage: list[str] | None = None,
                     verifier_session: str | None = "sess-ver") -> dict[str, dict]:
        impl = self._create_run(
            "run-impl", "implementer", provider_id="provider-a",
            provider_session_id="sess-impl")
        ver = self._create_run(
            "run-ver", "verifier", provider_id="provider-b",
            provider_session_id=verifier_session,
            context_lineage=verifier_lineage)
        crit = self._create_run(
            "run-crit", "self_critic", provider_id="provider-c",
            provider_session_id="sess-crit")
        return {
            "implementer": {"run_id": impl["run_id"],
                            "manifest_sha256": impl["evidence_sha256"]},
            "verifier": {"run_id": ver["run_id"],
                         "manifest_sha256": ver["evidence_sha256"]},
            "self_critic": {"run_id": crit["run_id"],
                            "manifest_sha256": crit["evidence_sha256"]},
        }

    def _evidence_ref(self, refs: dict[str, dict]) -> dict:
        return {
            "run_id": refs["implementer"]["run_id"],
            "manifest_sha256": refs["implementer"]["manifest_sha256"],
            "runs": refs,
        }

    def _record(self, *, mode: str = "compat", evidence_ref: dict | None = None,
                evidence_root: Path | None = None) -> dict:
        return evolution_loop.record_agent_result(
            self.root, task_id=self.task, agent="qoder", verified=True,
            evidence=["pytest -q: 12 passed"], evidence_ref=evidence_ref,
            evidence_root=str(evidence_root or self.evidence_root),
            evidence_mode=mode)

    def _challenges(self) -> list[Path]:
        folder = self.root / "legion" / "challenges"
        return list(folder.glob("*.json")) if folder.exists() else []


class TestEnforcedEntryGate(_GateCase):
    def test_rejects_verified_without_manifest_ref_and_appends_no_journal_event(self):
        with self.assertRaises(evolution_loop.EvidenceGateRejected) as ctx:
            evolution_loop.record_agent_result(
                self.root, task_id=self.task, agent="qoder", verified=True,
                evidence=["pytest -q: 12 passed"], evidence_mode="enforced")
        self.assertEqual(ctx.exception.status, "MISSING")
        self.assertEqual(ctx.exception.reason_code, "MISSING_SUBAGENT_EVIDENCE")
        events = shared_feed.read_feed(
            self.root, categories=["agent_result"])["events"]
        self.assertEqual(events, [])
        self.assertFalse((self.root / "evolution" / "state.json").exists())

    def test_rejects_incomplete_evidence_ref(self):
        with self.assertRaises(evolution_loop.EvidenceGateRejected) as ctx:
            self._record(mode="enforced",
                         evidence_ref={"run_id": "run-impl"})
        self.assertEqual(ctx.exception.reason_code, "MISSING_SUBAGENT_EVIDENCE")
        self.assertEqual(
            shared_feed.read_feed(self.root, categories=["agent_result"])["events"],
            [])

    def test_state_config_mode_enforced_and_mode_switch_audited(self):
        with self.assertRaises(ValueError):
            evolution_loop.set_evidence_mode(
                self.root, "enforced", actor="", reason="release policy")
        changed = evolution_loop.set_evidence_mode(
            self.root, "enforced", actor="qoder", reason="release policy",
            now="2026-12-23T00:00:00+00:00")
        self.assertEqual(changed["before"], "compat")
        self.assertEqual(changed["after"], "enforced")
        state = evolution_loop.load_state(self.root)
        self.assertEqual(state["subagent_evidence"]["mode"], "enforced")
        audit = state["evidence_mode_audit"][-1]
        self.assertEqual(audit["actor"], "qoder")
        self.assertEqual(audit["reason"], "release policy")
        self.assertEqual(audit["rule"], "evolution.subagent_evidence.mode")
        with self.assertRaises(evolution_loop.EvidenceGateRejected):
            evolution_loop.record_agent_result(
                self.root, task_id=self.task, agent="qoder", verified=True,
                evidence=["ok"])


class TestAuthoritativeGate(_GateCase):
    def test_valid_three_role_manifests_records_valid_and_derives_challenge(self):
        refs = self._three_roles()
        ref = self._evidence_ref(refs)
        event = self._record(mode="enforced", evidence_ref=ref)
        self.assertEqual(event["raw_hook"]["evidence_status"], "VALID")
        self.assertEqual(event["raw_hook"]["audit_tag"], "VALID")
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced",
            now="2026-12-23T01:00:00+00:00")
        action = report["actions"][0]
        self.assertEqual(action["type"], evolution_loop.CHALLENGE_ACTION)
        self.assertEqual(action["status"], "CHALLENGE_CREATED")
        self.assertEqual(action["target"], "codex")
        state = evolution_loop.load_state(self.root)
        gate = state["evidence_gates"][event["id"]]
        self.assertEqual(gate["status"], "VALID")
        self.assertEqual(gate["reason_code"], "EVIDENCE_VALID")
        self.assertEqual(gate["mode"], "enforced")
        self.assertEqual(gate["checked_at"], "2026-12-23T01:00:00+00:00")
        self.assertEqual(gate["manifest_sha256"],
                         refs["implementer"]["manifest_sha256"])
        self.assertEqual(set(gate["manifest_sha256_by_role"]), set(ROLES))
        self.assertEqual(state["processed_events"], [event["id"]])
        self.assertEqual(state["tasks"][self.task]["challenge_ids"],
                         [action["challenge_id"]])
        self.assertEqual(state["supervisor_review"], [])

    def test_missing_manifest_records_missing_and_derives_no_challenge(self):
        ref = {"run_id": "run-missing", "manifest_sha256": "a" * 64}
        event = self._record(mode="compat", evidence_ref=ref)
        self.assertEqual(event["raw_hook"]["evidence_status"], "MISSING")
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced")
        action = report["actions"][0]
        self.assertEqual(action["type"], "EVIDENCE_GATE")
        self.assertEqual(action["status"], "MISSING_SUBAGENT_EVIDENCE")
        self.assertEqual(action["reason_code"], "MISSING_SUBAGENT_EVIDENCE")
        self.assertEqual(self._challenges(), [])
        state = evolution_loop.load_state(self.root)
        gate = state["evidence_gates"][event["id"]]
        self.assertEqual(gate["status"], "MISSING")
        self.assertEqual(gate["reason_code"], "MISSING_SUBAGENT_EVIDENCE")
        self.assertEqual(state["tasks"][self.task]["challenge_ids"], [])
        self.assertEqual(state["supervisor_review"], [])

    def test_tampered_manifest_or_hash_records_invalid_supervisor_review(self):
        refs = self._three_roles()
        event = self._record(mode="compat", evidence_ref=self._evidence_ref(refs))
        self.assertEqual(event["raw_hook"]["evidence_status"], "VALID")
        output = (run_dir(self.evidence_root, self.task, "run-impl")
                  / "output" / "result.txt")
        output.write_bytes(b"tampered")
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced")
        action = report["actions"][0]
        self.assertEqual(action["status"], "SUPERVISOR_REVIEW")
        self.assertEqual(action["evidence_status"], "INVALID")
        self.assertEqual(action["reason_code"], "OUTPUT_HASH_MISMATCH")
        self.assertEqual(self._challenges(), [])
        state = evolution_loop.load_state(self.root)
        gate = state["evidence_gates"][event["id"]]
        self.assertEqual(gate["status"], "INVALID")
        self.assertEqual(gate["disposition"], "SUPERVISOR_REVIEW")
        self.assertEqual(len(state["supervisor_review"]), 1)
        self.assertEqual(state["supervisor_review"][0]["status"], "INVALID")
        self.assertEqual(state["tasks"][self.task]["challenge_ids"], [])

    def test_manifest_sha256_mismatch_is_invalid(self):
        refs = self._three_roles()
        bad = {role: dict(ref) for role, ref in refs.items()}
        bad["verifier"]["manifest_sha256"] = "b" * 64
        event = self._record(mode="compat", evidence_ref=self._evidence_ref(bad))
        self.assertEqual(event["raw_hook"]["evidence_status"], "INVALID")
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced")
        self.assertEqual(report["actions"][0]["status"], "SUPERVISOR_REVIEW")
        self.assertEqual(report["actions"][0]["reason_code"],
                         "MANIFEST_SHA256_MISMATCH")
        self.assertEqual(self._challenges(), [])
        state = evolution_loop.load_state(self.root)
        self.assertEqual(state["evidence_gates"][event["id"]]["status"], "INVALID")

    def test_chain_derived_verifier_is_independence_violation_supervisor_review(self):
        refs = self._three_roles(verifier_lineage=["run-impl"])
        event = self._record(mode="compat", evidence_ref=self._evidence_ref(refs))
        self.assertEqual(event["raw_hook"]["evidence_status"],
                         "INDEPENDENCE_VIOLATION")
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced")
        action = report["actions"][0]
        self.assertEqual(action["status"], "SUPERVISOR_REVIEW")
        self.assertEqual(action["evidence_status"], "INDEPENDENCE_VIOLATION")
        self.assertEqual(action["reason_code"], "CHAIN_DERIVATION")
        self.assertEqual(self._challenges(), [])
        state = evolution_loop.load_state(self.root)
        gate = state["evidence_gates"][event["id"]]
        self.assertEqual(gate["status"], "INDEPENDENCE_VIOLATION")
        self.assertEqual(gate["disposition"], "SUPERVISOR_REVIEW")
        self.assertEqual(state["supervisor_review"][0]["status"],
                         "INDEPENDENCE_VIOLATION")
        self.assertEqual(state["tasks"][self.task]["challenge_ids"], [])

    def test_missing_session_credential_is_unknown_never_verified(self):
        refs = self._three_roles(verifier_session=None)
        event = self._record(mode="compat", evidence_ref=self._evidence_ref(refs))
        self.assertEqual(event["raw_hook"]["evidence_status"], "UNKNOWN")
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced")
        action = report["actions"][0]
        self.assertEqual(action["status"], "SUPERVISOR_REVIEW")
        self.assertEqual(action["evidence_status"], "UNKNOWN")
        self.assertEqual(action["reason_code"], "SESSION_CREDENTIAL_UNAVAILABLE")
        self.assertEqual(self._challenges(), [])
        state = evolution_loop.load_state(self.root)
        gate = state["evidence_gates"][event["id"]]
        self.assertEqual(gate["status"], "UNKNOWN")
        self.assertEqual(state["supervisor_review"][0]["reason_code"],
                         "SESSION_CREDENTIAL_UNAVAILABLE")
        self.assertEqual(state["tasks"][self.task]["challenge_ids"], [])


class TestCompatAndConsumer(_GateCase):
    def test_compat_legacy_verified_without_manifest_is_tagged_and_exempt(self):
        event = evolution_loop.record_agent_result(
            self.root, task_id=self.task, agent="qoder", verified=True,
            evidence=["pytest -q: 12 passed"])
        hook = event["raw_hook"]
        self.assertEqual(hook["evidence_status"], "UNKNOWN")
        self.assertEqual(hook["audit_tag"], "legacy_unverified")
        self.assertEqual(hook["gate"]["status"], "UNKNOWN")
        report = evolution_loop.evaluate(self.root)
        self.assertIs(report["pending_results"][0]["verified"], True)
        self.assertEqual(report["actions"][0]["type"],
                         evolution_loop.CHALLENGE_ACTION)
        applied = evolution_loop.process(self.root, apply=True)
        self.assertEqual(applied["actions"][0]["type"],
                         evolution_loop.CHALLENGE_ACTION)
        state = evolution_loop.load_state(self.root)
        gate = state["evidence_gates"][event["id"]]
        self.assertEqual(gate["status"], "UNKNOWN")
        self.assertEqual(gate["audit_tag"], "legacy_unverified")
        self.assertEqual(gate["reason_code"], "LEGACY_UNVERIFIED")
        self.assertTrue(gate["legacy_exempt"])
        self.assertEqual(len(self._challenges()), 1)

    def test_evidence_and_verification_dicts_are_never_verified(self):
        event = conversation_journal.append_event(
            self.root, room=shared_feed.SHARED_ROOM, actor="qoder",
            source="qoder", kind="result", text="claim",
            raw_hook={"origin": "evolution-loop", "kind": "agent_result",
                      "task": self.task, "agent": "qoder",
                      "evidence": {}, "verification": {}})
        self.assertFalse(evolution_loop._event_verified(event, base=self.root))
        event2 = conversation_journal.append_event(
            self.root, room=shared_feed.SHARED_ROOM, actor="qoder",
            source="qoder", kind="result", text="claim2",
            raw_hook={"origin": "evolution-loop", "kind": "agent_result",
                      "task": self.task, "agent": "qoder",
                      "evidence": {"pytest": "ok"},
                      "verification": {"ok": True}})
        self.assertFalse(evolution_loop._event_verified(event2, base=self.root))
        self.assertIs(evolution_loop._event_outcome(event2), "")
        report = evolution_loop.process(self.root, apply=True)
        self.assertEqual(
            [row for row in report["actions"]
             if row["type"] == evolution_loop.CHALLENGE_ACTION], [])
        self.assertEqual(self._challenges(), [])

    def test_event_verified_recomputes_from_manifest_and_fails_on_tamper(self):
        refs = self._three_roles()
        event = self._record(mode="compat", evidence_ref=self._evidence_ref(refs))
        self.assertIs(evolution_loop._event_verified(event, base=self.root), True)
        output = (run_dir(self.evidence_root, self.task, "run-impl")
                  / "output" / "result.txt")
        output.write_bytes(b"tampered")
        self.assertIs(evolution_loop._event_verified(event, base=self.root), False)
        # evaluate() consumes _event_verified and must fail closed too.
        evaluated = evolution_loop.evaluate(self.root, evidence_mode="enforced")
        self.assertIs(evaluated["pending_results"][0]["verified"], False)
        self.assertEqual(evaluated["actions"], [])
        # process() recomputes authoritatively under evolution/.lock.
        applied = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced")
        self.assertEqual(applied["actions"][0]["type"], "EVIDENCE_GATE")
        self.assertEqual(applied["actions"][0]["status"], "SUPERVISOR_REVIEW")
        self.assertEqual(self._challenges(), [])

    def test_event_verified_returns_false_when_manifest_missing_or_enforced_legacy(self):
        refs = self._three_roles()
        event = self._record(mode="compat", evidence_ref=self._evidence_ref(refs))
        (run_dir(self.evidence_root, self.task, "run-ver")
         / "manifest.json").unlink()
        self.assertIs(evolution_loop._event_verified(event, base=self.root), False)
        legacy = evolution_loop.record_agent_result(
            self.root, task_id="TASK-2", agent="qoder", verified=True,
            evidence=["pytest -q: 12 passed"])
        self.assertIs(evolution_loop._event_verified(
            legacy, base=self.root, mode="enforced"), False)
        evaluated = evolution_loop.evaluate(self.root, evidence_mode="enforced")
        self.assertTrue(all(row["verified"] is False
                            for row in evaluated["pending_results"]))
        self.assertEqual(
            [row for row in evaluated["actions"]
             if row["type"] == evolution_loop.CHALLENGE_ACTION], [])


class TestAtomicityAndLockOrder(_GateCase):
    def test_gate_conclusion_persists_atomically_with_processed_events(self):
        refs = self._three_roles()
        event = self._record(mode="compat", evidence_ref=self._evidence_ref(refs))
        with mock.patch.object(evolution_loop, "_issue_challenge",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                evolution_loop.process(
                    self.root, apply=True, evidence_mode="enforced")
        # No partial state: neither processed_events nor the gate conclusion.
        self.assertFalse((self.root / "evolution" / "state.json").exists())
        report = evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced",
            now="2026-12-23T01:00:00+00:00")
        self.assertEqual(report["actions"][0]["status"], "CHALLENGE_CREATED")
        state = evolution_loop.load_state(self.root)
        self.assertIn(event["id"], state["processed_events"])
        gate = state["evidence_gates"][event["id"]]
        self.assertEqual(gate["status"], "VALID")
        self.assertEqual(gate["reason_code"], "EVIDENCE_VALID")
        self.assertEqual(gate["checked_at"], "2026-12-23T01:00:00+00:00")
        self.assertEqual(gate["mode"], "enforced")
        self.assertEqual(gate["manifest_sha256"],
                         refs["implementer"]["manifest_sha256"])

    def test_process_gate_does_not_acquire_forbidden_locks(self):
        refs = self._three_roles()
        self._record(mode="compat", evidence_ref=self._evidence_ref(refs))
        lock_path = evolution_loop._lock_path(self.root)
        observed: list[tuple[tuple[str, ...], bool]] = []
        original = evolution_loop._evaluate_evidence_gate

        def spy(*args, **kwargs):
            # The gate itself takes no state_store lock (no L0/L2/L3); the
            # enclosing process() transaction holds evolution/.lock (L1).
            observed.append((state_store.held_domains(),
                             _lock_busy(lock_path)))
            return original(*args, **kwargs)

        with mock.patch.object(evolution_loop, "_evaluate_evidence_gate",
                               side_effect=spy):
            report = evolution_loop.process(
                self.root, apply=True, evidence_mode="enforced")
        self.assertTrue(observed)
        for domains, busy in observed:
            self.assertEqual(domains, ())
            self.assertTrue(busy)
        self.assertEqual(state_store.current_levels(), ())
        self.assertEqual(report["actions"][0]["status"], "CHALLENGE_CREATED")


class TestRequiredRolesCannotBeNarrowed(_GateCase):
    def test_caller_required_roles_cannot_narrow_three_role_gate(self):
        impl = self._create_run(
            "run-impl", "implementer", provider_id="provider-a",
            provider_session_id="sess-impl")
        refs = {"implementer": {"run_id": impl["run_id"],
                                "manifest_sha256": impl["evidence_sha256"]}}
        ref = self._evidence_ref(refs)
        ref["required_roles"] = ["implementer"]
        with self.assertRaises(evolution_loop.EvidenceGateRejected):
            self._record(mode="enforced", evidence_ref=ref)
        # Even if an event carrying the narrowed ref is accepted in compat,
        # the authoritative layer still requires all three roles.
        event = self._record(mode="compat", evidence_ref=ref)
        evolution_loop.process(
            self.root, apply=True, evidence_mode="enforced",
            now="2026-12-23T01:00:00+00:00")
        state = evolution_loop.load_state(self.root)
        gate = state["evidence_gates"][event["id"]]
        self.assertEqual(gate["status"], "MISSING")
        self.assertNotEqual(gate["status"], "VALID")
        self.assertEqual(self._challenges(), [])


class TestLockProofAndAtomicCommit(_GateCase):
    """Direct evidence for ChatGPT's three merge conditions on TASK-002.

    1. ``process()`` really acquires ``evolution/.lock`` and holds it while
       the gate is evaluated and while the state is committed.
    2. Gate conclusion and ``processed_events`` land in ONE ``save_state``.
    3. A lock failure or a failed atomic replace leaves no half-committed
       state and no leaked lock reservation / temp file.
    """

    def test_process_holds_evolution_lock_for_gate_eval_and_single_save(self):
        refs = self._three_roles()
        event = self._record(mode="compat", evidence_ref=self._evidence_ref(refs))
        lock_path = evolution_loop._lock_path(self.root)
        real_lock = locking.workspace_lock
        real_gate = evolution_loop._evaluate_evidence_gate
        real_save = evolution_loop.save_state
        transitions: list[tuple[str, str]] = []
        gate_checks: list[bool] = []
        saves: list[dict] = []

        class SpyLock:
            def __init__(self, path, *, timeout=None):
                self._path = Path(path)
                self._inner = real_lock(path, timeout=timeout)

            def __enter__(self):
                transitions.append(("enter", str(self._path)))
                return self._inner.__enter__()

            def __exit__(self, *exc_info):
                transitions.append(("exit", str(self._path)))
                return self._inner.__exit__(*exc_info)

        def spy_gate(*args, **kwargs):
            gate_checks.append(_lock_busy(lock_path))
            return real_gate(*args, **kwargs)

        def spy_save(root, state):
            saves.append({
                "lock_busy": _lock_busy(lock_path),
                "processed": list(state.get("processed_events", [])),
                "gates": copy.deepcopy(state.get("evidence_gates", {})),
            })
            return real_save(root, state)

        with mock.patch.object(evolution_loop, "workspace_lock", SpyLock), \
                mock.patch.object(evolution_loop, "_evaluate_evidence_gate",
                                  spy_gate), \
                mock.patch.object(evolution_loop, "save_state", spy_save):
            report = evolution_loop.process(
                self.root, apply=True, evidence_mode="enforced",
                now="2026-12-23T02:00:00+00:00")

        # Acquired exactly once around the whole transaction, then released.
        self.assertEqual(transitions, [("enter", str(lock_path)),
                                       ("exit", str(lock_path))])
        # Gate evaluated once, inside the critical section.
        self.assertEqual(gate_checks, [True])
        # Exactly one save_state, still under the lock, carrying BOTH the
        # gate conclusion and processed_events.
        self.assertEqual(len(saves), 1)
        commit = saves[0]
        self.assertTrue(commit["lock_busy"])
        self.assertIn(event["id"], commit["processed"])
        gate = commit["gates"][event["id"]]
        self.assertEqual(gate["status"], "VALID")
        self.assertEqual(gate["reason_code"], "EVIDENCE_VALID")
        self.assertEqual(gate["manifest_sha256"],
                         refs["implementer"]["manifest_sha256"])
        self.assertEqual(report["actions"][0]["status"], "CHALLENGE_CREATED")
        self.assertEqual(state_store.current_levels(), ())
        self.assertFalse(_lock_busy(lock_path))

    def test_lock_acquisition_failure_leaves_no_partial_state(self):
        refs = self._three_roles()
        self._record(mode="compat", evidence_ref=self._evidence_ref(refs))
        lock_path = evolution_loop._lock_path(self.root)

        class BusyLock:
            def __init__(self, path, *, timeout=None):
                self.path = Path(path)

            def __enter__(self):
                raise locking.LockTimeout(f"simulated busy: {self.path}")

            def __exit__(self, *exc_info):
                return False

        with mock.patch.object(evolution_loop, "workspace_lock", BusyLock):
            with self.assertRaises(locking.LockTimeout):
                evolution_loop.process(
                    self.root, apply=True, evidence_mode="enforced")
        self.assertFalse(evolution_loop.state_path(self.root).exists())
        self.assertEqual(self._challenges(), [])
        # No leaked reservation: the real lock is immediately acquirable.
        self.assertFalse(_lock_busy(lock_path))
        with locking.workspace_lock(lock_path, timeout=0.5):
            pass

    def test_failed_atomic_replace_keeps_previous_state_and_no_temp_file(self):
        state_file = evolution_loop.state_path(self.root)
        base_state = {"schema": evolution_loop.STATE_SCHEMA,
                      "processed_events": ["evt-1"], "tasks": {}}
        evolution_loop.save_state(self.root, base_state)
        before = state_file.read_bytes()
        updated = dict(base_state, processed_events=["evt-1", "evt-2"])
        with mock.patch("os.replace",
                        side_effect=OSError("simulated replace failure")):
            with self.assertRaises(OSError):
                evolution_loop.save_state(self.root, updated)
        self.assertEqual(state_file.read_bytes(), before)
        self.assertEqual(list(state_file.parent.glob("state.json.*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
