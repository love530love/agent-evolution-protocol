"""TASK-005: convergence of remaining coordination task-state RMW writes.

All ``task_states/<TASK>.json`` writes now go through the single authoritative
``state_store.update_task_state`` / ``state_store.write_json_state`` entry point
(L3 ``state`` lock + ``write_json_atomic`` + Windows transient retry), with no
second lock system and no changes to ``runtime/ledger.py``.  Migrated call sites:

* ``approvals._update_task_state``
* ``evolution_loop._update_task_state_for_destruction``
* ``policy_executor.suspend_confirmation``
* ``bridge`` ``task-state`` command
* ``cli.coord_task_state`` (already migrated in TASK-001A commit 2)
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    approvals,
    bridge,
    evolution_loop,
    policy_executor,
    state_store,
)
from agent_evolution_protocol.coordination.state_store import (
    ExecutionFenceContext,
    StaleExecutionFence,
)

WORKTREE = Path(__file__).resolve().parents[1]

_CONCURRENT_TASK_STATE_WORKER = """
import sys
from pathlib import Path
from agent_evolution_protocol.coordination import state_store

root, task, worker, rounds = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
for _ in range(rounds):
    def _mutate(data):
        state = data if isinstance(data, dict) else {"task": task, "hits": 0}
        state["hits"] = int(state.get("hits", 0)) + 1
        state.setdefault("workers", []).append(worker)
        return state
    state_store.update_task_state(root, task, _mutate)
print("ok")
"""


class _ConvergenceCase(unittest.TestCase):
    def setUp(self) -> None:
        state_store.reset_lock_stack()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "coord"
        self.root.mkdir()

    def tearDown(self) -> None:
        state_store.reset_lock_stack()

    def _seed_task(self, task: str = "T-CONV", **extra) -> Path:
        path = state_store.task_state_path(self.root, task)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"task": task, "owner": "codex", "phase": "blocked",
                "goal": "original", "evidence": ["e1"], "stale_after_hours": 12}
        data.update(extra)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _approval_request(self, task: str = "T-CONV", ident: str = "APR-1") -> dict:
        path = self.root / "approvals" / f"{ident}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        request = {
            "schema": "aep-approval-request-v1",
            "approval_id": ident, "status": "AWAITING_HUMAN",
            "task": task, "step_index": 0, "operation": "type",
            "reason": "safety", "rule": "allow", "floor": False,
            "question": "proceed?", "allow_label": "yes",
            "created_at": "2026-12-23T00:00:00+00:00",
        }
        path.write_text(json.dumps(request), encoding="utf-8")
        return request


class TestUnifiedTaskStateEntryPoint(_ConvergenceCase):
    def test_task_state_path_validates_and_normalizes(self):
        self.assertEqual(state_store.task_state_path(self.root, "t-conv"),
                         self.root / "task_states" / "T-CONV.json")
        for bad in ("", "../escape", "CON", "NUL", "COM1", "A" * 65, "A/B"):
            with self.assertRaises(ValueError, msg=bad):
                state_store.task_state_path(self.root, bad)

    def test_update_task_state_is_atomic_under_l3_lock(self):
        self._seed_task()
        seen = []

        def _mutate(data):
            seen.append(state_store.current_levels())
            return {**data, "goal": "updated", "evidence": [*data["evidence"], "e2"]}

        result = state_store.update_task_state(self.root, "T-CONV", _mutate)
        self.assertTrue(result.written)
        self.assertEqual(result.audit_tag, "legacy_unfenced")
        self.assertEqual(seen, [(3,)])
        self.assertEqual(state_store.current_levels(), ())
        saved = json.loads(state_store.task_state_path(self.root, "T-CONV").read_text(encoding="utf-8"))
        self.assertEqual(saved["goal"], "updated")
        self.assertEqual(saved["evidence"], ["e1", "e2"])
        self.assertEqual(list((self.root / "task_states").glob("*.tmp")), [])

    def test_mutator_raising_leaves_state_unchanged(self):
        path = self._seed_task()

        def _mutate(_data):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            state_store.update_task_state(self.root, "T-CONV", _mutate)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["goal"], "original")

    def test_enforced_fence_blocks_stale_write_before_mutator(self):
        self._seed_task()
        called = []

        def _mutate(data):
            called.append(True)
            return {**data, "goal": "stale"}

        with self.assertRaises(StaleExecutionFence):
            state_store.update_task_state(
                self.root, "T-CONV", _mutate, mode="enforced",
                snapshot_provider=lambda _r: {"attempts": {}})
        self.assertEqual(called, [])
        self.assertEqual(json.loads(
            state_store.task_state_path(self.root, "T-CONV").read_text(encoding="utf-8"))["goal"],
            "original")

    def test_l3_nests_under_l1_evolution_lock(self):
        self._seed_task()
        with state_store.state_lock(self.root, "evolution"):
            self.assertEqual(state_store.current_levels(), (1,))
            state_store.update_task_state(
                self.root, "T-CONV", lambda data: {**data, "phase": "ready"})
            self.assertEqual(state_store.current_levels(), (1,))
        self.assertEqual(state_store.current_levels(), ())
        self.assertEqual(json.loads(
            state_store.task_state_path(self.root, "T-CONV").read_text(encoding="utf-8"))["phase"],
            "ready")


class TestMigratedCallSites(_ConvergenceCase):
    def test_approvals_uses_unified_task_state_path(self):
        self._seed_task()
        self._approval_request()
        with mock.patch.object(
                state_store, "update_task_state",
                wraps=state_store.update_task_state) as spy:
            result = approvals.decide(self.root, "APR-1",
                                      decision="APPROVED", actor="human")
        self.assertEqual(result["decision"], "APPROVED")
        self.assertEqual(spy.call_count, 1)
        saved = json.loads(state_store.task_state_path(self.root, "T-CONV").read_text(encoding="utf-8"))
        self.assertEqual(saved["phase"], "in_progress")
        self.assertEqual(saved["approval_status"], "APPROVED")

    def test_evolution_destruction_uses_unified_task_state_path(self):
        self._seed_task()
        with mock.patch.object(
                state_store, "update_task_state",
                wraps=state_store.update_task_state) as spy:
            evolution_loop._update_task_state_for_destruction(
                self.root, "T-CONV", destruction_id="D-1",
                constraints=["no-x"], moment="2026-12-23T01:00:00+00:00")
        self.assertEqual(spy.call_count, 1)
        saved = json.loads(state_store.task_state_path(self.root, "T-CONV").read_text(encoding="utf-8"))
        self.assertEqual(saved["phase"], "ready")
        self.assertEqual(saved["destruction_id"], "D-1")
        self.assertEqual(saved["negative_constraints"], ["no-x"])

    def test_policy_executor_suspension_uses_unified_task_state_path(self):
        self._seed_task()
        with mock.patch.object(
                state_store, "update_task_state",
                wraps=state_store.update_task_state) as spy:
            policy_executor.suspend_confirmation(
                self.root, {"reason": "unsafe", "question": "ok?", "step_index": 1},
                task="T-CONV")
        self.assertEqual(spy.call_count, 1)
        saved = json.loads(state_store.task_state_path(self.root, "T-CONV").read_text(encoding="utf-8"))
        self.assertEqual(saved["phase"], "blocked")
        self.assertTrue(saved["human_required"])
        self.assertEqual(saved["blocked_reason"], "NEEDS_CONFIRMATION:unsafe")

    def test_cli_task_state_uses_state_lock_and_unified_path(self):
        from types import SimpleNamespace
        args = SimpleNamespace(
            coord_root=self.root, agent="codex", task="T-CONV", phase="working",
            goal="cli", evidence=[], blocked_reason="", next_action="",
            wake_phrase="", human_required=False, stale_after_hours=12)
        with mock.patch.object(
                state_store, "state_lock", wraps=state_store.state_lock) as spy:
            with contextlib.redirect_stdout(io.StringIO()):
                cli.coord_task_state(args)
        self.assertTrue(spy.called)
        saved = json.loads(state_store.task_state_path(self.root, "T-CONV").read_text(encoding="utf-8"))
        self.assertEqual(saved["goal"], "cli")

    def test_legacy_bridge_task_state_uses_state_store(self):
        # bridge.ROOT points at the package coordination dir; verify the helper
        # wiring without mutating the source tree by patching ROOT to tmp.
        with mock.patch.object(bridge, "ROOT", self.root), \
                mock.patch.object(bridge, "clear_wake_pending"), \
                mock.patch.object(bridge, "mirror"):
            with mock.patch.object(
                    state_store, "write_json_state",
                    wraps=state_store.write_json_state) as spy, \
                    mock.patch.object(
                        sys, "argv",
                        ["bridge", "task-state", "--task", "T89",
                         "--agent", "codex", "--phase", "working",
                         "--goal", "from-bridge"]):
                bridge.main()
        self.assertEqual(spy.call_count, 1)
        saved = json.loads(state_store.task_state_path(self.root, "T89").read_text(encoding="utf-8"))
        self.assertEqual(saved["goal"], "from-bridge")

    def test_concurrent_l3_lock_has_no_lost_updates(self):
        """4 processes contend directly on L3 state/.lock (no approvals/.lock)."""
        self._seed_task()
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        workers, rounds = 4, 6
        processes = [
            subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", _CONCURRENT_TASK_STATE_WORKER,
                 str(self.root), "T-CONV", str(worker), str(rounds)],
                cwd=str(WORKTREE), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for worker in range(workers)
        ]
        for process in processes:
            stdout, stderr = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0,
                             f"worker failed: stdout={stdout!r} stderr={stderr!r}")
        saved = json.loads(state_store.task_state_path(self.root, "T-CONV").read_text(encoding="utf-8"))
        self.assertEqual(saved["hits"], workers * rounds)
        self.assertEqual(sorted(saved["workers"]), [w for w in range(workers) for _ in range(rounds)])
        self.assertEqual(list((self.root / "task_states").glob("*.tmp")), [])

    def test_approvals_vanished_task_state_is_not_fabricated(self):
        self._seed_task()
        self._approval_request()
        target = state_store.task_state_path(self.root, "T-CONV")
        real_update = state_store.update_task_state

        def _vanish(root, task, mutator, **kwargs):
            target.unlink(missing_ok=True)
            return real_update(root, task, mutator, **kwargs)

        with mock.patch.object(state_store, "update_task_state", side_effect=_vanish):
            result = approvals.decide(self.root, "APR-1",
                                      decision="APPROVED", actor="human")
        self.assertEqual(result["task_state_updated"], False)
        self.assertFalse(target.exists())

    def test_approval_reserved_task_name_does_not_raise_or_write(self):
        self._approval_request(task="CON", ident="APR-RES")
        result = approvals.decide(self.root, "APR-RES",
                                  decision="APPROVED", actor="human")
        self.assertEqual(result["status"], "APPROVED")
        self.assertFalse(result["task_state_updated"])
        self.assertEqual(list((self.root / "task_states").glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
