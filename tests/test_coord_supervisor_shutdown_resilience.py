"""DEFECT-AEP-7303 / DEFECT-AEP-7304 supervisor shutdown resilience fault-injection tests.

Branch: feature/defect-7303-7304-supervisor-shutdown (baseline 2da61bf / v0.7.29).
Scope: independent fix-branch acceptance suite only. Does NOT change v0.7.29 runtime,
lock timeout (30s), safety_gate, fsync policy, or lock granularity.

These tests encode the 8 acceptance contracts from ChatGPT's round-3 ruling.
On the unmodified v0.7.29 baseline, tests that assert the missing decoupling FAIL on
purpose -- that failure is the reproducible defect evidence. None of the existing
tests is relaxed.
"""
from __future__ import annotations

import datetime as dt_mod
import io
import json
import os
import subprocess
from pathlib import Path

import pytest

from agent_evolution_protocol.coordination import coord_supervisor as cs
from agent_evolution_protocol.federation.locking import LockTimeout


class FakeProc(subprocess.Popen):
    """Handle-bound fake process subclassing Popen (without Popen.__init__) so
    _termination_target's isinstance(proc, subprocess.Popen) branch -- and thus
    real identity verification -- is exercised instead of the test-double bypass."""

    def __init__(self, pid: int, *, code: int | None = None, ignore_terminate: bool = False,
                 unstoppable: bool = False):
        self.pid = pid
        self.code = code
        self.ignore_terminate = ignore_terminate
        self.unstoppable = unstoppable
        self.terminated = False
        self.killed = False
        self.wait_timeouts: list[float | None] = []

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        if self.code is None and not self.ignore_terminate and not self.unstoppable:
            self.code = 0

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self.code is None:
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.code

    def kill(self):
        self.killed = True
        if not self.unstoppable:
            self.code = -9


class FakePopen:
    def __init__(self, procs: list[FakeProc] | None = None):
        self.procs = list(procs or [])
        self.calls: list[tuple[list[str], dict]] = []
        self.spawned: list[FakeProc] = []
        self._next_pid = 4000

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        if self.procs:
            proc = self.procs.pop(0)
        else:
            self._next_pid += 1
            proc = FakeProc(self._next_pid)
        self.spawned.append(proc)
        return proc


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _make_sup(root: Path, tmp_path: Path, popen: FakePopen, **kw) -> cs.Supervisor:
    return cs.Supervisor(root, workspace=tmp_path, poll_seconds=0.01, grace_seconds=0.05,
                         popen_factory=popen, stream=io.StringIO(), **kw)


def _spawned_all(root: Path, tmp_path: Path, monkeypatch) -> tuple[cs.Supervisor, list[FakeProc]]:
    """Prepare a Supervisor with 3 started children without running run() main loop."""
    procs = [FakeProc(5101), FakeProc(5102), FakeProc(5103)]
    popen = FakePopen(list(procs))
    sup = _make_sup(root, tmp_path, popen)
    sup._prepare_state()
    sup._state["supervisor"]["status"] = "running"
    for name, cmd in sup._commands().items():
        if cmd:
            sup._start_component(name, cmd, sup._clock())
    assert len(sup._procs) == 3
    return sup, procs


# --------------------------------------------------------------------------- #
# 1. Shutdown when L3 lock is busy still cleans children (7304 root mechanism)
# --------------------------------------------------------------------------- #
def test_01_shutdown_cleans_children_when_l3_lock_busy(tmp_path, monkeypatch):
    root = _root(tmp_path)
    procs = [FakeProc(5201), FakeProc(5202), FakeProc(5203)]
    popen = FakePopen(list(procs))
    real_write = cs.state_store.write_json_state
    calls = {"n": 0}

    def flaky_write(*args, **kwargs):
        calls["n"] += 1
        # Allow initial _prepare_state write, then simulate L3 lock contention on
        # subsequent state writes (main-loop save -> finally _shutdown save).
        if calls["n"] == 1:
            return real_write(*args, **kwargs)
        raise LockTimeout("workspace lock busy: simulated L3 state/.lock")

    monkeypatch.setattr(cs.state_store, "write_json_state", flaky_write)
    sup = _make_sup(root, tmp_path, popen)
    rc = sup.run()  # must NOT escape with LockTimeout
    assert isinstance(rc, int)
    assert len(popen.spawned) == 3
    assert all(p.terminated or p.killed for p in procs), "children left running when state write failed"


# --------------------------------------------------------------------------- #
# 2. State write failure never blocks cleanup (direct _shutdown with total write failure)
# --------------------------------------------------------------------------- #
def test_02_state_write_failure_never_blocks_process_cleanup(tmp_path, monkeypatch):
    root = _root(tmp_path)
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)

    def always_busy(*args, **kwargs):
        raise LockTimeout("workspace lock busy: simulated L3 state/.lock")

    monkeypatch.setattr(cs.state_store, "write_json_state", always_busy)
    sup._shutdown()  # must complete cleanup without raising LockTimeout
    assert all(p.terminated or p.killed for p in procs)
    assert sup._procs == {}
    assert sup._handles == {}


# --------------------------------------------------------------------------- #
# 3. Audit write failure neither skips process cleanup nor expands kill authority
# --------------------------------------------------------------------------- #
def test_03_audit_write_failure_neither_skips_stop_nor_expands_kill(tmp_path, monkeypatch):
    root = _root(tmp_path)
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)
    monkeypatch.setattr(cs, "append_audit",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("simulated audit fsync failure")))
    force_kill_calls = []
    monkeypatch.setattr(cs, "_force_kill", lambda p: force_kill_calls.append(p) or True)

    sup._shutdown()
    assert all(p.terminated or p.killed for p in procs), "audit failure skipped terminate()"
    assert force_kill_calls == [], "audit failure expanded kill authority to tree kill"


# --------------------------------------------------------------------------- #
# 4. Identity verification failure -> no taskkill/PID tree kill, no name-based kill
# --------------------------------------------------------------------------- #
def test_04_identity_mismatch_no_pid_tree_kill_and_keeps_denial_reason(tmp_path, monkeypatch):
    root = _root(tmp_path)
    stubborn = FakeProc(5301, code=None, ignore_terminate=True)
    popen = FakePopen([stubborn])
    monkeypatch.setattr("agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
                        lambda pid, started: False)
    fk_calls = []
    monkeypatch.setattr(cs, "_force_kill", lambda p: fk_calls.append(p) or True)
    sup = _make_sup(root, tmp_path, popen, enable_cockpit=False, enable_evolution=False, max_cycles=2)
    assert sup.run() == 0
    assert fk_calls == [], "PID tree kill invoked despite identity mismatch"
    stopped = [r for r in cs.read_audit(root, limit=500) if r.get("event") == "component_stopped"]
    assert stopped, "missing component_stopped audit record"
    term = stopped[0].get("termination") or {}
    assert term.get("authorized") is False
    assert term.get("reason_code") == "PROCESS_IDENTITY_MISMATCH"


# --------------------------------------------------------------------------- #
# 5. Killed mid-shutdown -> next start detects unclean previous shutdown / leftovers
# --------------------------------------------------------------------------- #
def test_05_killed_mid_shutdown_next_start_records_unclean_predecessor(tmp_path, monkeypatch):
    root = _root(tmp_path)
    # Pre-existing state from a predecessor that died inside _shutdown():
    # status stuck at 'stopping', components still claim running.
    stale_state = cs._empty_state(root, workspace=str(tmp_path))
    stale_state["supervisor"].update({
        "pid": 99999999, "execution_id": "coord-supervisor:99999999:deadbeef",
        "status": "stopping", "stop_reason": "", "started_at": cs._iso(cs.time.time() - 300),
        "updated_at": cs._iso(cs.time.time() - 120),
    })
    for name in ("wake", "evolution", "cockpit"):
        stale_state["components"][name].update({"enabled": True, "status": "running", "pid": 88888888 + len(name)})
    cs._atomic_write(cs.state_path(root), stale_state)

    stop_ev = cs.threading.Event()
    stop_ev.set()  # new instance starts and immediately stops without spawning
    sup = _make_sup(root, tmp_path, FakePopen(), stop_event=stop_ev)
    sup.run()

    events = cs.read_audit(root, limit=500)
    unclean_evidence = [e for e in events
                        if e.get("event") in ("prior_unclean_shutdown", "residual_children_detected")
                        or (e.get("event") == "supervisor_started" and (
                            e.get("prior_unclean_exit") or e.get("prior_shutdown_incomplete")))]
    assert unclean_evidence, "new instance silently overwrote predecessor's unclean state without evidence"


# --------------------------------------------------------------------------- #
# 6. Partial exit verified individually -> never fake 'all stopped'
# --------------------------------------------------------------------------- #
def test_06_partial_exit_verified_individually_no_fake_all_stopped(tmp_path, monkeypatch):
    root = _root(tmp_path)
    ok1, ok2 = FakeProc(5401), FakeProc(5402)
    stubborn = FakeProc(5403, code=None, unstoppable=True)  # survives terminate AND kill
    popen = FakePopen([ok1, ok2, stubborn])
    monkeypatch.setattr(cs, "_force_kill", lambda p: False)
    # Also neutralize handle fallback kill success on the stubborn process
    orig_kill = FakeProc.kill
    def safe_kill(self):
        self.killed = True
        if not self.unstoppable:
            orig_kill(self)
    monkeypatch.setattr(FakeProc, "kill", safe_kill)
    sup = _make_sup(root, tmp_path, popen, max_cycles=2)
    sup.run()

    assert ok1.terminated and ok2.terminated
    stopped_events = [r["component"] for r in cs.read_audit(root, limit=500)
                      if r.get("event") == "component_stopped"]
    assert "wake" in stopped_events
    # Find which component name corresponded to stubborn (3rd component in _enabled order)
    enabled_names = [n for n in cs.COMPONENTS if n in sup._enabled and sup._enabled[n]]
    stubborn_name = enabled_names[2]
    assert stubborn_name not in stopped_events, "unconfirmed exit was reported as component_stopped"
    state = cs.read_state(root)
    assert state["components"][stubborn_name]["status"] not in ("stopped",)
    final_audit = [r for r in cs.read_audit(root, limit=500) if r.get("event") == "supervisor_stopped"]
    if final_audit:
        assert final_audit[-1].get("cleanup_incomplete") is True or all(
            p.poll() is not None for p in (ok1, ok2))


# --------------------------------------------------------------------------- #
# 7. Stale stop marker left by crashed predecessor must not kill a fresh instance
# --------------------------------------------------------------------------- #
def test_07_stale_stop_marker_does_not_self_shutdown(tmp_path, monkeypatch):
    root = _root(tmp_path)
    old_ts = cs.time.time() - 3600.0
    marker = cs.request_stop(root, actor="old-session", reason="stale stop before crash",
                             now=dt_mod.datetime.fromtimestamp(old_ts, dt_mod.timezone.utc))
    assert marker["schema"] == cs.STOP_SCHEMA
    popen = FakePopen()
    sup = _make_sup(root, tmp_path, popen, max_cycles=2, max_seconds=5.0)
    sup.run()
    # A marker older than this supervisor's start is stale: must not be consumed as its stop signal.
    assert sup._stop_reason != "stop-file", "stale pre-start stop marker killed the new supervisor"
    assert len(popen.spawned) >= 3, "children were not allowed to run due to stale stop marker"


# --------------------------------------------------------------------------- #
# 8. Overlapping old/new supervisor -> no double takeover, kill scoped to own handles
# --------------------------------------------------------------------------- #
def test_08_overlapping_supervisor_no_double_takeover_and_scoped_cleanup(tmp_path, monkeypatch):
    root = _root(tmp_path)
    # (a) Single-instance lock held by running instance: second run exits ALREADY_RUNNING without spawning.
    lock = cs.wake_daemon.SingleInstanceLock(cs.lock_path(root))
    assert lock.acquire()
    try:
        popen2 = FakePopen()
        second = _make_sup(root, tmp_path, popen2)
        assert second.run() == cs.EXIT_ALREADY_RUNNING
        assert popen2.calls == []
        assert popen2.spawned == []
    finally:
        lock.release()

    # (b) Even if state rows reference other pids, shutdown only touches handles in self._procs.
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)
    external_pid = os.getpid()  # test runner itself: must NEVER be touched
    sup._state["components"]["wake"]["pid"] = external_pid
    killed_or_terminated_external = []
    real_tk = cs._force_kill
    monkeypatch.setattr(cs, "_force_kill", lambda p: killed_or_terminated_external.append(p.pid) or False)
    sup._shutdown()
    assert external_pid not in killed_or_terminated_external
    assert all(p.terminated or p.killed for p in procs)
