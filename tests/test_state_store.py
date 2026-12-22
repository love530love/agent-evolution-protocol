"""Tests for ``coordination.state_store`` (TASK-001A).

Covers multi-process read-modify-write, atomic-write guarantees, the lock
registry/hierarchy assertion, advisory execution-fence checks against the real
read-only ledger snapshot API, and bounded retry of transient Windows errors.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from agent_evolution_protocol.coordination import state_store
from agent_evolution_protocol.coordination.foundation.errors import StorageError
from agent_evolution_protocol.coordination.state_store import (
    ExecutionFenceContext,
    FenceUnverifiable,
    LockOrderViolation,
    RetryExhausted,
    StaleExecutionFence,
    StaleFencingToken,
    current_levels,
    evaluate_fence,
    held_domains,
    lock_path_for,
    read_json,
    reset_lock_stack,
    resolve_ledger_root,
    state_lock,
    update_json,
    write_json_state,
)
from agent_evolution_protocol.federation.locking import LockTimeout
from agent_evolution_protocol.runtime.ledger import FencedError, Ledger

ACTOR = "workbuddyai"


def _winerror_error(winerror: int, message: str = "transient windows error") -> OSError:
    error = OSError(winerror, message)
    error.winerror = winerror
    return error


class _TempRootCase(unittest.TestCase):
    def setUp(self) -> None:
        reset_lock_stack()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "coord"
        self.root.mkdir()

    def tearDown(self) -> None:
        reset_lock_stack()


# --------------------------------------------------------------------------- #
# Multi-process RMW
# --------------------------------------------------------------------------- #
_MULTIPROC_WORKER = """
import json, sys
from agent_evolution_protocol.coordination.state_store import update_json

target, root, count = sys.argv[1], sys.argv[2], int(sys.argv[3])

def bump(data):
    data["count"] = int(data.get("count", 0)) + 1
    return data

for _ in range(count):
    update_json(target, bump, root=root)
print(json.dumps({"ok": True}))
"""


class TestMultiprocessReadModifyWrite(_TempRootCase):
    def test_three_processes_increment_counter_without_lost_updates(self) -> None:
        worktree = Path(__file__).resolve().parents[1]
        target = self.root / "task_states" / "T1.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        increments = 20
        process_count = 3
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        processes = [
            subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", _MULTIPROC_WORKER,
                 str(target), str(self.root), str(increments)],
                cwd=str(worktree), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(process_count)
        ]
        for process in processes:
            stdout, stderr = process.communicate(timeout=60)
            self.assertEqual(
                process.returncode, 0,
                f"worker failed: stdout={stdout!r} stderr={stderr!r}")

        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(payload["count"], increments * process_count)
        leftovers = [p.name for p in target.parent.iterdir()
                     if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])


# --------------------------------------------------------------------------- #
# Atomic write guarantees
# --------------------------------------------------------------------------- #
class TestAtomicWrites(_TempRootCase):
    def test_unique_tmp_does_not_collide_with_fixed_tmp_file(self) -> None:
        target = self.root / "task_states" / "T1.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        fixed_tmp = target.with_name(target.name + ".tmp")
        fixed_tmp.write_text("foreign fixed-tmp sentinel", encoding="utf-8")

        result = write_json_state(target, {"count": 1}, root=self.root)

        self.assertTrue(result.written)
        self.assertEqual(fixed_tmp.read_text(encoding="utf-8"),
                         "foreign fixed-tmp sentinel")
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"count": 1})
        self.assertEqual(
            sorted(p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")),
            [target.name + ".tmp"],
        )

    def test_mutator_raising_leaves_file_unchanged(self) -> None:
        target = self.root / "task_states" / "T1.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"count": 5}), encoding="utf-8")

        def broken(data):
            data["count"] = 99
            raise RuntimeError("mutator exploded")

        with self.assertRaises(RuntimeError):
            update_json(target, broken, root=self.root)

        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"count": 5})
        leftovers = [p.name for p in target.parent.iterdir()
                     if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_failed_replace_leaves_original_intact_and_no_tmp(self) -> None:
        target = self.root / "task_states" / "T1.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"value": "original"}), encoding="utf-8")

        with mock.patch(
            "agent_evolution_protocol.coordination.foundation.io.os.replace",
            side_effect=OSError("replace failed"),
        ):
            with self.assertRaises(StorageError):
                write_json_state(target, {"value": "new"}, root=self.root,
                                 attempts=1, backoff=0)

        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"value": "original"})
        leftovers = [p.name for p in target.parent.iterdir()
                     if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_temp_cleanup_error_does_not_mask_primary_exception(self) -> None:
        target = self.root / "task_states" / "T1.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"value": "original"}), encoding="utf-8")

        with mock.patch(
            "agent_evolution_protocol.coordination.foundation.io.os.replace",
            side_effect=OSError("primary replace failure"),
        ):
            with mock.patch.object(
                Path, "unlink", side_effect=OSError("cleanup failure")
            ):
                with self.assertRaises(StorageError) as caught:
                    write_json_state(target, {"value": "new"}, root=self.root,
                                     attempts=1, backoff=0)

        self.assertIn("primary replace failure", str(caught.exception))
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"value": "original"})

    def test_read_json_returns_default_for_missing_and_corrupt(self) -> None:
        missing = self.root / "nope.json"
        self.assertEqual(read_json(missing, default={"d": 1}), {"d": 1})
        corrupt = self.root / "corrupt.json"
        corrupt.write_text("{not json", encoding="utf-8")
        self.assertEqual(read_json(corrupt, default={}), {})


# --------------------------------------------------------------------------- #
# Lock hierarchy
# --------------------------------------------------------------------------- #
class TestLockHierarchy(_TempRootCase):
    def test_registry_paths(self) -> None:
        self.assertEqual(lock_path_for(self.root, "claims"),
                         self.root / "claims" / ".lock")
        self.assertEqual(lock_path_for(self.root, "evolution"),
                         self.root / "evolution" / ".lock")
        self.assertEqual(lock_path_for(self.root, "liveness"),
                         self.root / "liveness" / ".lock")
        self.assertEqual(lock_path_for(self.root, "state"),
                         self.root / "state" / ".lock")

    def test_top_level_acquisition_allowed_for_every_registered_domain(self) -> None:
        for domain, level in (("claims", 0), ("evolution", 1),
                              ("liveness", 2), ("state", 3)):
            with state_lock(self.root, domain):
                self.assertEqual(current_levels(), (level,))
                self.assertEqual(held_domains(), (domain,))
            self.assertEqual(current_levels(), ())

    def test_existing_l1_to_l2_nesting_allowed(self) -> None:
        # Mirrors evolution_loop.process holding evolution/.lock and calling
        # liveness_sentinel.release_claim, which takes the liveness lock.
        with state_lock(self.root, "evolution"):
            with state_lock(self.root, "liveness"):
                self.assertEqual(current_levels(), (1, 2))
                self.assertEqual(held_domains(), ("evolution", "liveness"))
            self.assertEqual(current_levels(), (1,))
        self.assertEqual(current_levels(), ())

    def test_l1_to_l3_without_l2_allowed(self) -> None:
        with state_lock(self.root, "evolution"):
            with state_lock(self.root, "state"):
                self.assertEqual(current_levels(), (1, 3))
            self.assertEqual(current_levels(), (1,))
        self.assertEqual(current_levels(), ())

    def test_l1_to_l2_to_l3_allowed(self) -> None:
        with state_lock(self.root, "evolution"):
            with state_lock(self.root, "liveness"):
                with state_lock(self.root, "state"):
                    self.assertEqual(current_levels(), (1, 2, 3))
        self.assertEqual(current_levels(), ())

    def test_reentrant_same_domain_allowed_and_refcounted(self) -> None:
        with state_lock(self.root, "state"):
            with state_lock(self.root, "state"):
                self.assertEqual(current_levels(), (3,))
            self.assertEqual(current_levels(), (3,))
        self.assertEqual(current_levels(), ())

    def test_rejected_nestings(self) -> None:
        cases = [
            (("state",), "evolution"),
            (("state",), "liveness"),
            (("liveness",), "evolution"),
            (("liveness",), "state"),
            (("liveness",), "claims"),
            (("claims",), "evolution"),
            (("claims",), "liveness"),
            (("claims",), "state"),
            (("evolution",), "claims"),
            (("evolution", "state"), "liveness"),
        ]
        for held, attempted in cases:
            with self.subTest(held=held, attempted=attempted):
                with contextlib.ExitStack() as stack:
                    for domain in held:
                        stack.enter_context(state_lock(self.root, domain))
                    expected = tuple(
                        state_store.LOCK_REGISTRY[d].level for d in held)
                    self.assertEqual(current_levels(), expected)
                    with self.assertRaises(LockOrderViolation):
                        with state_lock(self.root, attempted):
                            pass
                    self.assertEqual(current_levels(), expected)
                self.assertEqual(current_levels(), ())

    def test_l1_l3_l2_rejected_and_stack_clean_after_error(self) -> None:
        with state_lock(self.root, "evolution"):
            with state_lock(self.root, "state"):
                with self.assertRaises(LockOrderViolation):
                    with state_lock(self.root, "liveness"):
                        pass
                self.assertEqual(current_levels(), (1, 3))
            self.assertEqual(current_levels(), (1,))
        self.assertEqual(current_levels(), ())

    def test_stack_resets_after_body_exception(self) -> None:
        with self.assertRaises(ValueError):
            with state_lock(self.root, "evolution"):
                self.assertEqual(current_levels(), (1,))
                raise ValueError("body failed")
        self.assertEqual(current_levels(), ())
        with state_lock(self.root, "state"):
            self.assertEqual(current_levels(), (3,))
        self.assertEqual(current_levels(), ())

    def test_lock_timeout_raises_and_leaves_stack_clean(self) -> None:
        acquired = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with state_lock(self.root, "state"):
                acquired.set()
                release.wait(10)

        thread = threading.Thread(target=holder)
        thread.start()
        try:
            self.assertTrue(acquired.wait(10))
            with self.assertRaises(LockTimeout):
                with state_lock(self.root, "state", timeout=0.05):
                    pass
            self.assertEqual(current_levels(), ())
        finally:
            release.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())


# --------------------------------------------------------------------------- #
# Execution fence
# --------------------------------------------------------------------------- #
class _FenceCase(_TempRootCase):
    def _make_ledger(self):
        workspace = self.tmp / "ws"
        coord = workspace / "coordination"
        coord.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(workspace)
        self.addCleanup(ledger.close)
        ledger.append(
            "task.created", actor=ACTOR, idem_key="task:T1:created",
            data={
                "task_id": "T1",
                "goal": "fence test task",
                "acceptance": "fence checks pass",
                "budget": {"wall_clock_s": 60},
            },
        )
        return workspace, coord, ledger

    def _start_attempt(self, ledger: Ledger, attempt_id: str, *, task_id: str = "T1",
                       token: int = 1, session_id: str | None = "run-1") -> None:
        ledger.append(
            "attempt.started", actor=ACTOR,
            idem_key=f"attempt:{attempt_id}:started",
            data={
                "attempt_id": attempt_id,
                "task_id": task_id,
                "agent": "qodercli",
                "transport": "cli",
                "session_id": session_id,
                "fencing_token": token,
            },
        )

    @staticmethod
    def _fence(task_id: str = "T1", attempt_id: str = "A1", token: int = 1,
               run_id: str = "run-1") -> ExecutionFenceContext:
        return ExecutionFenceContext(
            task_id=task_id, attempt_id=attempt_id,
            fencing_token=token, run_id=run_id)


class TestExecutionFence(_FenceCase):
    def test_current_token_passes_with_real_ledger_snapshot(self) -> None:
        workspace, coord, ledger = self._make_ledger()
        self._start_attempt(ledger, "A1", token=1)
        target = coord / "task_states" / "T1.json"
        audit: list[dict] = []

        self.assertEqual(resolve_ledger_root(coord), workspace / "runtime")
        result = update_json(
            target, lambda data: {**data, "n": data.get("n", 0) + 1},
            root=coord, fence=self._fence(), mode="enforced",
            audit_sink=audit.append)

        self.assertTrue(result.written)
        self.assertEqual(result.audit_tag, "fence_verified")
        self.assertTrue(result.fence_checked)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"n": 1})
        self.assertEqual(audit[-1]["audit_tag"], "fence_verified")
        self.assertTrue(audit[-1]["written"])

    def test_stale_token_rejected_in_both_modes(self) -> None:
        _, coord, ledger = self._make_ledger()
        self._start_attempt(ledger, "A1", token=1)
        self._start_attempt(ledger, "A2", token=2)  # fences A1
        target = coord / "task_states" / "T1.json"

        for mode in ("compat", "enforced"):
            with self.subTest(mode=mode):
                with self.assertRaises(StaleFencingToken) as caught:
                    update_json(target, lambda data: {"n": 1}, root=coord,
                                fence=self._fence("T1", "A1", 1), mode=mode)
                self.assertEqual(caught.exception.code, "STALE_FENCING_TOKEN")
                self.assertIn("STALE_FENCING_TOKEN", str(caught.exception))
                self.assertFalse(target.exists())

    def test_token_mismatch_against_current_attempt_rejected(self) -> None:
        _, coord, ledger = self._make_ledger()
        self._start_attempt(ledger, "A1", token=2)
        target = coord / "task_states" / "T1.json"

        with self.assertRaises(StaleFencingToken) as caught:
            update_json(target, lambda data: {"n": 1}, root=coord,
                        fence=self._fence("T1", "A1", 1), mode="compat")
        self.assertEqual(caught.exception.code, "STALE_FENCING_TOKEN")

        result = write_json_state(target, {"n": 1}, root=coord,
                                  fence=self._fence("T1", "A1", 2), mode="compat")
        self.assertTrue(result.written)

    def test_wrong_task_and_unknown_attempt_rejected(self) -> None:
        _, coord, ledger = self._make_ledger()
        self._start_attempt(ledger, "A1", token=1)
        target = coord / "task_states" / "T1.json"

        with self.assertRaises(StaleExecutionFence) as caught:
            write_json_state(target, {"n": 1}, root=coord,
                             fence=self._fence("T2", "A1", 1), mode="compat")
        self.assertEqual(caught.exception.code, "STALE_EXECUTION_FENCE")

        with self.assertRaises(StaleExecutionFence):
            write_json_state(target, {"n": 1}, root=coord,
                             fence=self._fence("T1", "A999", 1), mode="compat")
        self.assertFalse(target.exists())

    def test_ended_attempt_and_run_mismatch_rejected(self) -> None:
        _, coord, ledger = self._make_ledger()
        self._start_attempt(ledger, "A1", token=1, session_id="run-1")
        target = coord / "task_states" / "T1.json"

        with self.assertRaises(StaleExecutionFence):
            write_json_state(target, {"n": 1}, root=coord,
                             fence=self._fence("T1", "A1", 1, "other-run"),
                             mode="compat")

        ledger.append(
            "attempt.ended", actor=ACTOR, idem_key="attempt:A1:ended",
            data={"attempt_id": "A1", "outcome": "succeeded",
                  "fencing_token": 1},
        )
        with self.assertRaises(StaleExecutionFence):
            write_json_state(target, {"n": 1}, root=coord,
                             fence=self._fence(), mode="compat")
        self.assertFalse(target.exists())

    def test_missing_fence_compat_allows_with_legacy_tag(self) -> None:
        _, coord, _ = self._make_ledger()
        target = coord / "task_states" / "T1.json"
        audit: list[dict] = []

        result = write_json_state(target, {"legacy": True}, root=coord,
                                  fence=None, mode="compat",
                                  audit_sink=audit.append)

        self.assertTrue(result.written)
        self.assertEqual(result.audit_tag, "legacy_unfenced")
        self.assertFalse(result.fence_checked)
        self.assertEqual(audit[-1]["audit_tag"], "legacy_unfenced")
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"legacy": True})

    def test_missing_fence_enforced_rejects(self) -> None:
        _, coord, _ = self._make_ledger()
        target = coord / "task_states" / "T1.json"
        audit: list[dict] = []

        with self.assertRaises(StaleExecutionFence) as caught:
            write_json_state(target, {"legacy": True}, root=coord,
                             fence=None, mode="enforced",
                             audit_sink=audit.append)
        self.assertEqual(caught.exception.code, "STALE_EXECUTION_FENCE")
        self.assertFalse(target.exists())
        self.assertEqual(audit[-1]["audit_tag"], "stale_execution_fence")
        self.assertFalse(audit[-1]["written"])

    def test_missing_ledger_is_unverifiable(self) -> None:
        coord = self.tmp / "bare" / "coordination"
        coord.mkdir(parents=True)
        target = coord / "task_states" / "T1.json"
        self.assertIsNone(resolve_ledger_root(coord))

        with self.assertRaises(FenceUnverifiable) as caught:
            write_json_state(target, {"n": 1}, root=coord,
                             fence=self._fence(), mode="enforced")
        self.assertEqual(caught.exception.code, "FENCE_UNVERIFIABLE")
        self.assertFalse(target.exists())

        audit: list[dict] = []
        result = write_json_state(target, {"n": 1}, root=coord,
                                  fence=self._fence(), mode="compat",
                                  audit_sink=audit.append)
        self.assertTrue(result.written)
        self.assertEqual(result.audit_tag, "legacy_unfenced")
        self.assertFalse(result.fence_checked)
        self.assertEqual(audit[-1]["audit_tag"], "legacy_unfenced")

    def test_snapshot_provider_errors_and_malformed_snapshots_are_unverifiable(self) -> None:
        target = self.root / "task_states" / "T1.json"

        def broken_provider(_root):
            raise OSError("ledger unreadable")

        with self.assertRaises(FenceUnverifiable):
            write_json_state(target, {"n": 1}, root=self.root,
                             fence=self._fence(), mode="enforced",
                             snapshot_provider=broken_provider)
        result = write_json_state(target, {"n": 1}, root=self.root,
                                  fence=self._fence(), mode="compat",
                                  snapshot_provider=broken_provider)
        self.assertEqual(result.audit_tag, "legacy_unfenced")

        for bad_snapshot in (None, {"attempts": "not-a-dict"},
                             {"attempts": {"A1": {"task_id": "T1",
                                                  "fencing_token": "1"}}}):
            with self.subTest(snapshot=bad_snapshot):
                with self.assertRaises(FenceUnverifiable):
                    evaluate_fence(self._fence(), root=self.root, mode="enforced",
                                   snapshot_provider=lambda _r, s=bad_snapshot: s)

    def test_snapshot_provider_called_once_and_token_derived_without_max_field(self) -> None:
        snapshot = {
            "attempts": {
                "A1": {
                    "id": "A1", "task_id": "T1", "fencing_token": 1,
                    "fenced": False, "session_id": "run-1",
                    "outcome": None, "ended_ts": None,
                },
            },
        }
        calls: list[Path] = []

        def provider(root):
            calls.append(root)
            return snapshot

        target = self.root / "task_states" / "T1.json"
        result = write_json_state(target, {"n": 1}, root=self.root,
                                  fence=self._fence(), mode="enforced",
                                  snapshot_provider=provider)
        self.assertTrue(result.written)
        self.assertEqual(len(calls), 1)

        stale_snapshot = dict(snapshot, task_max_token={"T1": 2})
        with self.assertRaises(StaleFencingToken):
            evaluate_fence(self._fence(), root=self.root, mode="compat",
                           snapshot_provider=lambda _r: stale_snapshot)

    def test_advisory_window_and_ledger_write_time_rejection(self) -> None:
        _, coord, ledger = self._make_ledger()
        self._start_attempt(ledger, "A1", token=1)
        target = coord / "task_states" / "T1.json"

        # A read-only snapshot captured while A1 was current still passes the
        # advisory bridge even after A2 advances the ledger.
        captured = ledger.snapshot()
        self._start_attempt(ledger, "A2", token=2)
        tag, verified = evaluate_fence(
            self._fence("T1", "A1", 1), root=coord, mode="enforced",
            snapshot_provider=lambda _r: captured)
        self.assertEqual(tag, "fence_verified")
        self.assertTrue(verified)

        # The authoritative ledger write path rejects the stale attempt.
        with self.assertRaises(FencedError):
            ledger.append(
                "attempt.ended", actor=ACTOR, idem_key="attempt:A1:ended",
                data={"attempt_id": "A1", "outcome": "succeeded",
                      "fencing_token": 1},
            )

        # Coordination does not re-validate after the mutator/write: a ledger
        # advance inside the mutator is written anyway, proving the residual
        # advisory window.  A subsequent call with the stale fence is rejected.
        workspace2 = self.tmp / "ws2"
        coord2 = workspace2 / "coordination"
        coord2.mkdir(parents=True)
        ledger2 = Ledger(workspace2)
        self.addCleanup(ledger2.close)
        ledger2.append(
            "task.created", actor=ACTOR, idem_key="task:T1:created",
            data={"task_id": "T1", "goal": "g", "acceptance": "a",
                  "budget": {"wall_clock_s": 60}},
        )
        self._start_attempt(ledger2, "A1", token=1)
        target2 = coord2 / "task_states" / "T1.json"

        def advance_then_write(data):
            self._start_attempt(ledger2, "A2", token=2)
            return {**data, "n": data.get("n", 0) + 1}

        first = update_json(target2, advance_then_write, root=coord2,
                            fence=self._fence("T1", "A1", 1), mode="enforced")
        self.assertTrue(first.written)
        self.assertEqual(json.loads(target2.read_text(encoding="utf-8")), {"n": 1})

        with self.assertRaises(StaleFencingToken):
            update_json(target2, lambda data: {**data, "n": 99}, root=coord2,
                        fence=self._fence("T1", "A1", 1), mode="enforced")
        self.assertEqual(json.loads(target2.read_text(encoding="utf-8")), {"n": 1})


# --------------------------------------------------------------------------- #
# Retry / backoff
# --------------------------------------------------------------------------- #
class TestRetryAndBackoff(_TempRootCase):
    def test_transient_errors_retry_then_succeed(self) -> None:
        target = self.root / "task_states" / "T1.json"
        real_write = state_store.write_json_atomic
        calls = {"count": 0}

        def flaky(path, payload, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise PermissionError("access denied")
            if calls["count"] == 2:
                raise _winerror_error(32, "sharing violation")
            return real_write(path, payload, **kwargs)

        with mock.patch.object(state_store, "write_json_atomic", side_effect=flaky):
            result = write_json_state(target, {"ok": True}, root=self.root,
                                      attempts=4, backoff=0.001)

        self.assertTrue(result.written)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(calls["count"], 3)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"ok": True})
        leftovers = [p.name for p in target.parent.iterdir()
                     if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_update_json_retries_with_fresh_read_and_single_increment(self) -> None:
        target = self.root / "task_states" / "T1.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"count": 4}), encoding="utf-8")
        real_write = state_store.write_json_atomic
        write_calls = {"count": 0}
        mutator_calls = {"count": 0}

        def flaky(path, payload, **kwargs):
            write_calls["count"] += 1
            if write_calls["count"] == 1:
                raise _winerror_error(33, "lock violation")
            return real_write(path, payload, **kwargs)

        def bump(data):
            mutator_calls["count"] += 1
            return {**data, "count": data["count"] + 1}

        with mock.patch.object(state_store, "write_json_atomic", side_effect=flaky):
            result = update_json(target, bump, root=self.root,
                                 attempts=4, backoff=0.001)

        self.assertTrue(result.written)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(write_calls["count"], 2)
        self.assertEqual(mutator_calls["count"], 2)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"count": 5})

    def test_retry_exhaustion_raises_explicit_error(self) -> None:
        target = self.root / "task_states" / "T1.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"keep": True}), encoding="utf-8")
        calls = {"count": 0}

        def always_transient(path, payload, **kwargs):
            calls["count"] += 1
            raise _winerror_error(32, "sharing violation")

        with mock.patch.object(state_store, "write_json_atomic",
                               side_effect=always_transient):
            with self.assertRaises(RetryExhausted) as caught:
                write_json_state(target, {"keep": False}, root=self.root,
                                 attempts=3, backoff=0.001)

        self.assertEqual(caught.exception.attempts, 3)
        self.assertEqual(calls["count"], 3)
        self.assertIsInstance(caught.exception, StorageError)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"keep": True})
        leftovers = [p.name for p in target.parent.iterdir()
                     if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_non_transient_error_is_not_retried(self) -> None:
        target = self.root / "task_states" / "T1.json"
        calls = {"count": 0}

        def hard_failure(path, payload, **kwargs):
            calls["count"] += 1
            raise StorageError("disk full")

        with mock.patch.object(state_store, "write_json_atomic",
                               side_effect=hard_failure):
            with self.assertRaises(StorageError) as caught:
                write_json_state(target, {"x": 1}, root=self.root,
                                 attempts=4, backoff=0.001)

        self.assertNotIsInstance(caught.exception, RetryExhausted)
        self.assertEqual(calls["count"], 1)
        self.assertFalse(target.exists())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
