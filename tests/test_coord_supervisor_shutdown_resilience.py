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

@pytest.fixture(autouse=True)
def _verified_identity_default_for_test_doubles(monkeypatch):
    """Give fake PIDs a deterministic creation token and verified=True by default.

    Tests for mismatch/UNKNOWN override verify_target_identity explicitly inside
    their body; real-Popen tests keep real creation tokens via fallback.
    """
    orig_token = cs._process_started_token
    monkeypatch.setattr(cs, "_process_started_token",
                        lambda pid: orig_token(pid) or (f"fake-token-{pid}" if isinstance(pid, int) else ""))
    monkeypatch.setattr(
        "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
        lambda pid, tok: True)

def test_01_shutdown_cleans_children_when_l3_lock_busy(tmp_path, monkeypatch):
    root = _root(tmp_path)
    procs = [FakeProc(5201), FakeProc(5202), FakeProc(5203)]
    popen = FakePopen(list(procs))

    def always_busy(*args, **kwargs):
        # Simulate L3 lock busy during startup write, main-loop writes AND shutdown saves.
        raise LockTimeout("workspace lock busy: simulated L3 state/.lock")

    monkeypatch.setattr(cs.state_store, "write_json_state", always_busy)
    # Bounded run of 3 cycles so main-loop lock failures cannot loop forever; exits via max-cycles.
    sup = _make_sup(root, tmp_path, popen, max_cycles=3)
    rc = sup.run()  # must NOT escape with LockTimeout
    assert isinstance(rc, int)
    assert rc == 0, f"cleanup succeeded so rc should be 0, got {rc}"
    assert len(popen.spawned) == 3
    assert all(p.terminated or p.killed for p in procs), "children left running when state write failed"
    # WP1: lock diagnostics were recorded to an independent file without needing L3 lock.
    diag = root / "supervisor" / "lock_contention_diagnostics.jsonl"
    assert diag.is_file()
    rows = [json.loads(line) for line in diag.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("exit_path") in ("main_loop_save", "shutdown_final_state", "startup_save") for r in rows)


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
    monkeypatch.setattr(cs, "_process_started_token", lambda pid: "2026-12-25T00:00:00+00:00")
    monkeypatch.setattr("agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
                        lambda pid, started: False)
    fk_calls = []
    monkeypatch.setattr(cs, "_force_kill", lambda p: fk_calls.append(p) or True)
    sup = _make_sup(root, tmp_path, popen, enable_cockpit=False, enable_evolution=False, max_cycles=2)
    rc = sup.run()
    assert rc == cs.EXIT_SHUTDOWN_INCOMPLETE  # non-zero: refused to kill identity-mismatched target
    assert fk_calls == [], "PID tree kill invoked despite identity mismatch"
    # Tightened per round-4 ruling: identity=False forbids handle terminate/kill too.
    assert not stubborn.terminated and not stubborn.killed
    denied = [r for r in cs.read_audit(root, limit=500) if r.get("event") == "component_stop_denied"]
    assert denied, "missing component_stop_denied audit record"
    assert denied[0].get("reason_code") == "PROCESS_IDENTITY_MISMATCH"
    term = denied[0].get("termination") or {}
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


# --------------------------------------------------------------------------- #
# 9-11. Additional round-4 contracts: non-Popen identity, diag isolation, real Job tree
# --------------------------------------------------------------------------- #
def test_09_non_popen_identity_mismatch_not_bypassed_by_object_type(tmp_path, monkeypatch):
    root = _root(tmp_path)
    stubborn = FakeProc(5401, code=None)
    # Plain non-Popen test double (does NOT subclass Popen), but with known creation token.
    class PlainHandle:
        def __init__(self, inner):
            self.pid = inner.pid
            self._inner = inner
        def poll(self): return self._inner.poll()
        def terminate(self): self._inner.terminate()
        def kill(self): self._inner.kill()
        def wait(self, timeout=None): return self._inner.wait(timeout)

    plain = PlainHandle(stubborn)
    popen = FakePopen([plain])
    monkeypatch.setattr(cs, "_process_started_token", lambda pid: "2026-12-25T00:00:00+00:00")
    monkeypatch.setattr("agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
                        lambda pid, started: False)
    sup = _make_sup(root, tmp_path, popen, enable_cockpit=False, enable_evolution=False)
    sup._prepare_state()
    sup._state["supervisor"]["status"] = "running"
    for name, cmd in sup._commands().items():
        if cmd:
            sup._start_component(name, cmd, sup._clock())
    target = sup._termination_target("wake", plain, sup._state["components"]["wake"])
    assert target["identity_verified"] is False
    ok = sup._shutdown()
    assert ok is False
    assert not stubborn.terminated and not stubborn.killed


def test_10_diagnostic_sink_failure_never_blocks_cleanup(tmp_path, monkeypatch):
    from pathlib import Path as _P
    root = _root(tmp_path)
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)
    monkeypatch.setattr(cs.state_store, "write_json_state",
                        lambda *a, **kw: (_ for _ in ()).throw(LockTimeout("workspace lock busy: diag test")))

    real_open = _P.open
    def fail_diag_open(self, *args, **kwargs):
        if str(self.name).endswith("lock_contention_diagnostics.jsonl"):
            raise OSError("simulated storage failure on diagnostics file")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(_P, "open", fail_diag_open)
    ok = sup._shutdown()
    assert ok is True
    assert all(p.terminated or p.killed for p in procs)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration test")
def test_11_windows_job_object_cleans_real_shim_grandchild_tree(tmp_path):
    """Real Windows Job Object test: outer Python spawns inner Python; closing Job kills both."""
    root = _root(tmp_path)
    pid_file = tmp_path / "grandchild.pid"
    inner_code = "import time; time.sleep(60)"
    outer_code = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', {inner_code!r}])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    import sys as _sys
    import time as _time
    popen = FakePopen([])  # unused: use real Popen for integration verification
    sup = cs.Supervisor(root, workspace=tmp_path, enable_cockpit=False, enable_evolution=False,
                        grace_seconds=1.0, stream=io.StringIO(), python=_sys.executable)
    sup._prepare_state()
    sup._state["supervisor"]["status"] = "running"
    cmd = [_sys.executable, "-B", "-c", outer_code]
    try:
        sup._start_component("wake", cmd, sup._clock())
        proc = sup._procs.get("wake")
        assert isinstance(proc, subprocess.Popen)
        deadline = _time.time() + 10.0
        while _time.time() < deadline and not pid_file.exists():
            _time.sleep(0.05)
        assert pid_file.exists(), "outer test process failed to spawn grandchild"
        grand_pid = int(pid_file.read_text().strip())
        assert _pid_alive_toolhelp(grand_pid), "grandchild not alive before shutdown"

        job = sup._jobs.get("wake")
        assert job is not None and job.handle, "Job Object was not created for real Popen on Windows"
        assert job.assign_ok is True, f"Job assignment failed: {job.assign_error}"
        active = job.active_process_ids() or []
        assert proc.pid in active and grand_pid in active, (
            f"Job member list must contain BOTH outer and grandchild pids, got {active} vs {proc.pid}/{grand_pid}")

        ok = sup._shutdown()
        assert ok is True
        _time.sleep(0.2)
        assert proc.poll() is not None, "outer process still alive after shutdown"
        assert not _pid_alive_toolhelp(grand_pid), "inner grandchild (shim child) survived Job cleanup"
    finally:
        # Best-effort safety cleanup of any test-owned leftovers by exact PIDs spawned above.
        for nm, pr in list(sup._procs.items()):
            try:
                pr.kill()
            except Exception:
                pass


def _pid_alive_toolhelp(pid: int) -> bool:
    if os.name != "nt":
        return False
    import ctypes
    import ctypes.wintypes as wt

    class PE32(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wt.DWORD),
                    ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                    ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(2, 0)
    if not snap or snap == -1:
        return False
    try:
        pe = PE32()
        pe.dwSize = ctypes.sizeof(PE32)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if int(pe.th32ProcessID) == pid:
                return True
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return False


# --------------------------------------------------------------------------- #
# 12-15: ChatGPT Round 5 REQUEST_CHANGES P0 verification tests
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("mode", ["none_from_verify", "non_bool_from_verify", "missing_key", "non_bool_key"])
def test_12_identity_unknown_or_non_bool_never_tree_kills(tmp_path, monkeypatch, mode):
    """identity=None / missing / non-bool never escalates to PID tree kill or Job kill.

    Also verifies non-bool truthy values are normalized to None (not True), and
    Job handle is released WITHOUT closing KILL_ON_JOB_CLOSE on unverified targets.
    Existing repo contract (test_timeout_recovery.py) for handle-bound terminate on
    held Popen handles is preserved and cross-checked here.
    """
    root = _root(tmp_path)
    target_proc = FakeProc(5601)
    popen = FakePopen([target_proc, FakeProc(5602), FakeProc(5603)])
    fk_calls = []
    monkeypatch.setattr(cs, "_force_kill", lambda p: fk_calls.append(p) or True)

    if mode == "none_from_verify":
        monkeypatch.setattr(
            "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
            lambda pid, tok: None)
    elif mode == "non_bool_from_verify":
        monkeypatch.setattr(
            "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
            lambda pid, tok: "yes-truthy-string")

    sup = _make_sup(root, tmp_path, popen)
    sup._prepare_state()
    for name, cmd in sup._commands().items():
        if cmd:
            sup._start_component(name, cmd, sup._clock())

    if mode in ("missing_key", "non_bool_key"):
        real_target = sup._termination_target

        def tampered(name_, proc_, row_):
            d = real_target(name_, proc_, row_)
            if mode == "missing_key":
                d.pop("identity_verified", None)
            else:
                d["identity_verified"] = 1  # non-bool truthy int
            return d

        monkeypatch.setattr(sup, "_termination_target", tampered)

    # Attach a spy Job to the target component to prove Job tree-kill handle is NOT closed.
    rel_calls = []
    job_obj = type("J", (), {
        "release_without_kill": lambda s: rel_calls.append(1) or True,
        "close_job": lambda s: (_ for _ in ()).throw(AssertionError("close_job called on unverified identity")),
    })()
    sup._jobs["wake"] = job_obj

    clean_ok = sup._shutdown()
    assert clean_ok is True  # target handle-bound process exited (poll() code observed)
    assert fk_calls == [], "PID tree kill forbidden when identity is not strictly True"
    assert rel_calls == [1], "unverified target Job must be released_without_kill, never close_job"
    assert target_proc.terminated or target_proc.killed  # held-handle path per repo TASK-004

    rows = cs.read_audit(root, limit=500)
    comp_rows = [r for r in rows if r.get("component") == "wake"]
    assert not any(r.get("event") == "component_stop_denied" and r.get("reason_code") == "PROCESS_IDENTITY_MISMATCH" for r in comp_rows)
    term_recs = [r["termination"] for r in comp_rows if isinstance(r.get("termination"), dict)]
    assert term_recs, "expected termination record for wake"
    assert all(t.get("authorized") is False for t in term_recs)


def test_13_job_flag_clear_failure_keeps_handle_open_and_never_kills(tmp_path, monkeypatch):
    """When KILL_ON_JOB_CLOSE clear fails, CloseHandle must NOT run and GC must not close."""
    root = _root(tmp_path)
    p1 = FakeProc(5701)
    popen = FakePopen([p1, FakeProc(5702), FakeProc(5703)])
    monkeypatch.setattr(
        "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
        lambda pid, tok: False)  # identity mismatch -> release_without_kill path

    sup = _make_sup(root, tmp_path, popen)
    sup._prepare_state()
    for name, cmd in sup._commands().items():
        if cmd:
            sup._start_component(name, cmd, sup._clock())

    job = cs._ChildJob.__new__(cs._ChildJob)
    job.handle = 0xBEEF  # sentinel non-zero handle value; we never touch real OS with it
    job.assign_ok = True
    job.assign_error = None
    job.close_error = None
    job.inherit_disabled = True
    job._keep_open_on_gc = False
    job._limit_cls = object  # dummy so release_without_kill passes handle check
    job._basic_limit_cls = None

    class FakeK32:
        def __init__(self):
            self.close_calls = []

        def CloseHandle(self, h):
            self.close_calls.append(h)
            return 0

    fk = FakeK32()
    job._k32 = fk
    # Force flag clear failure (both SetInformationJobObject fail and retry budget exhausted).
    monkeypatch.setattr(job, "_clear_kill_on_close", lambda: (False, 5))

    sup._jobs["wake"] = job
    assert sup._shutdown() is False

    # CloseHandle NEVER called on un-cleared job; handle retained and strong ref held by sup.
    assert fk.close_calls == []
    assert job.handle == 0xBEEF
    assert job._keep_open_on_gc is True
    assert job in sup._unclosed_safe_jobs
    assert not p1.terminated and not p1.killed
    denials = [r for r in cs.read_audit(root, limit=500) if r.get("event") == "component_stop_denied"]
    assert denials and denials[0]["job_safe_released"] is False

    # __del__ must also refuse to close this handle when GC runs at end of scope.
    job.__del__()
    assert fk.close_calls == [] and job.handle == 0xBEEF


def test_13b_childjob_real_win32_clear_verify_and_noninherit(tmp_path):
    """Real Windows _ChildJob: non-inheritable handle and verified flag clear/close."""
    if os.name != "nt":
        pytest.skip("Windows only")
    job = cs._ChildJob()
    assert job.handle, f"CreateJobObjectW failed: {job.assign_error}"
    assert job.inherit_disabled is True
    ok, err = job._clear_kill_on_close()
    assert ok is True and err == 0
    assert job.release_without_kill() is True
    assert job.handle is None


def test_14_polled_exit_and_assign_failure_close_job_handles(tmp_path):
    """Jobs for naturally exited or overwritten components are closed, never leaked."""
    root = _root(tmp_path)
    p1 = FakeProc(5801, code=1)
    popen = FakePopen([p1])
    sup = _make_sup(root, tmp_path, popen)
    sup._procs["wake"] = p1
    closed = []

    class FakeJob:
        assign_ok = True

        def close_job(self):
            closed.append(1)
            return True

    sup._jobs["wake"] = FakeJob()
    sup._poll_component("wake", sup._clock())
    assert closed == [1]
    assert "wake" not in sup._jobs and "wake" not in sup._procs

    # _shutdown with proc=None and stray job entry in _jobs also closes it (no dead pass leak).
    stray_closed = []
    sup._jobs["evolution"] = type("J", (), {"close_job": lambda s: stray_closed.append(1) or True})()
    sup._procs.pop("evolution", None)
    assert sup._shutdown() is True
    assert stray_closed == [1] and "evolution" not in sup._jobs


def test_15_real_cross_thread_l3_lock_contention_cleanup_and_diagnostics(tmp_path):
    """Real OS-backed L3 lock held by another thread -> real LockTimeout -> cleanup + WP1 log."""
    import threading
    root = _root(tmp_path)
    procs = [FakeProc(5901), FakeProc(5902), FakeProc(5903)]
    popen = FakePopen(list(procs))
    sup = _make_sup(root, tmp_path, popen, shutdown_state_write_timeout=0.25)
    sup._prepare_state()
    for name, cmd in sup._commands().items():
        if cmd:
            sup._start_component(name, cmd, sup._clock())
    assert len(sup._procs) == 3

    held = threading.Event()
    release_holder = threading.Event()
    holder_errors = []

    def lock_holder():
        try:
            with cs.state_store.state_lock(root, domain="state", timeout=5.0):
                held.set()
                release_holder.wait(timeout=15.0)
        except Exception as exc:  # pragma: no cover - diagnostic only
            holder_errors.append(exc)
            held.set()

    t = threading.Thread(target=lock_holder, name="test-l3-holder", daemon=True)
    t.start()
    try:
        assert held.wait(timeout=10.0)
        # Direct real _save_state with short timeout must genuinely hit LockTimeout.
        with pytest.raises(Exception) as ei:
            sup._save_state(timeout=0.2)
        assert "LockTimeout" in type(ei.value).__name__ or "busy" in str(ei.value)
        # Full _shutdown with L3 lock still held must clean children and write diagnostics.
        assert sup._shutdown() is True
    finally:
        release_holder.set()
        t.join(timeout=10.0)
    assert holder_errors == []
    assert all(p.terminated or p.killed for p in procs)

    diag = root / "supervisor" / "lock_contention_diagnostics.jsonl"
    assert diag.is_file()
    rows = [json.loads(ln) for ln in diag.read_text(encoding="utf-8").splitlines() if ln.strip()]
    lock_rows = [r for r in rows if r.get("kind") == "lock_timeout"]
    assert lock_rows, "expected real lock_timeout diagnostic rows"
    last = lock_rows[-1]
    assert last.get("external_holder") == "UNKNOWN"
    assert last.get("holder_identity_verified") is False
    assert last.get("diagnostic_completeness") == "IN_PROCESS_ONLY"
    # Holder thread held state lock in this process -> _HELD observed its TID in-process.
    in_proc = last.get("in_process_holder") or {}
    if in_proc.get("present_in_process"):
        assert in_proc.get("owner_thread_id") == t.ident
