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
    # Tightened per ChatGPT R6 P0-C: root handle exit != Job tree cleanup when Job
    # membership cannot be verified after non-killing safe release. So overall
    # _shutdown() must report incomplete even though handle-bound terminate succeeded.
    assert clean_ok is False
    wake_row = sup._state["components"]["wake"]
    assert wake_row["root_process_exit_verified"] is True
    assert wake_row["job_tree_cleanup_verified"] is False
    assert wake_row["status"] != "stopped"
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
    # Force read-back failure (unknown flag state) -> fail closed, retry budget exhausted.
    monkeypatch.setattr(job, "_verify_no_kill_on_close", lambda: (False, 5))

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
    """Real Windows _ChildJob: non-inheritable handle, KILL_ON_JOB_CLOSE never armed, safe close."""
    if os.name != "nt":
        pytest.skip("Windows only")
    job = cs._ChildJob()
    assert job.handle, f"CreateJobObjectW failed: {job.assign_error}"
    assert job.inherit_disabled is True
    assert job.kill_on_close_armed is False
    ok, err = job._verify_no_kill_on_close()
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

    # Tightened per ChatGPT R6 P0-A: proc=None + leftover job must NOT close_job()
    # (which would kill members). It must release_without_kill(). When members are
    # still alive (or unknown), shutdown is incomplete rather than faking stopped.
    stray_closed = []
    stray_released = []
    stray_job = type("J", (), {
        "close_job": lambda s: stray_closed.append(1) or True,
        "release_without_kill": lambda s: stray_released.append(1) or True,
        "active_process_ids": lambda s: [424242],  # active member still inside Job
    })()
    sup._jobs["evolution"] = stray_job
    sup._procs.pop("evolution", None)
    assert sup._shutdown() is False
    assert stray_closed == [] and stray_released == [1] and "evolution" not in sup._jobs
    assert sup._state["components"]["evolution"]["status"] != "stopped"
    assert sup._state["components"]["evolution"]["job_tree_cleanup_verified"] is False

    # Same leftover job when pre-release query proves ZERO active members -> clean.
    stray2_closed, stray2_released = [], []
    sup._jobs["evolution"] = type("J2", (), {
        "close_job": lambda s: stray2_closed.append(1) or True,
        "release_without_kill": lambda s: stray2_released.append(1) or True,
        "active_process_ids": lambda s: [],
    })()
    assert sup._shutdown() is True
    assert stray2_closed == [] and stray2_released == [1]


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


# --------------------------------------------------------------------------- #
# 16-23: ChatGPT Round 6 REQUEST_CHANGES (P0-A..D, Job membership query, stop marker)
# --------------------------------------------------------------------------- #
import ctypes as _ctypes
import gc as _gc
import struct as _struct


class _MiniBasicLimit(_ctypes.Structure):
    # LimitFlags at byte offset 16 on x64 (two uint64 fields before DWORD)
    _fields_ = [("a", _ctypes.c_uint64), ("b", _ctypes.c_uint64),
                ("LimitFlags", _ctypes.c_uint32)]


class _MiniExtLimit(_ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _MiniBasicLimit),
                ("pad", _ctypes.c_byte * 80)]


class _SimK32:
    """Kernel32 simulator for REAL _ChildJob methods with an in-memory handle 0xBEEF.

    close_calls records (handle, limit_flags_at_close_time) so tests can prove no
    CloseHandle ever ran while KILL_ON_JOB_CLOSE (0x2000) was still set.
    """

    def __init__(self, members=None, *, query_ok=True, close_ok=True,
                 clear_ok=True, readback_ok=True, truncate_list=False,
                 terminate_ok=True, terminate_clears_members=True):
        self.members = list(members if members is not None else [424242])
        self.query_ok = query_ok
        self.close_ok = close_ok
        self.clear_ok = clear_ok
        self.readback_ok = readback_ok
        self.truncate_list = truncate_list
        self.terminate_ok = terminate_ok
        self.terminate_clears_members = terminate_clears_members
        self.terminate_calls = []
        # R8: no KILL_ON_JOB_CLOSE is ever armed by _ChildJob.__init__.
        self.limit_flags = 0
        self.close_calls = []
        self.pid_query_sizes = []

    @staticmethod
    def _addr(buf_or_ref):
        return _ctypes.addressof(buf_or_ref._obj) if hasattr(buf_or_ref, "_obj") else _ctypes.addressof(buf_or_ref)

    def SetInformationJobObject(self, h, cls, ptr, size):
        if not self.clear_ok:
            return 0
        flags = _ctypes.c_uint32.from_address(self._addr(ptr) + 16).value
        self.limit_flags = flags
        return 1

    def TerminateJobObject(self, h, code):
        self.terminate_calls.append(int(code))
        if not self.terminate_ok:
            return 0
        if self.terminate_clears_members:
            self.members = []
        return 1

    def QueryInformationJobObject(self, h, cls, buf, size, needed_ptr):
        addr = self._addr(buf)
        if cls == 2:
            if not self.readback_ok:
                return 0
            _ctypes.c_uint32.from_address(addr + 16).value = self.limit_flags
            return 1
        if cls == 3:
            self.pid_query_sizes.append(int(size))
            if not self.query_ok:
                return 0
            size_i = int(size)
            cap = (size_i - 8) // 8
            n_total = len(self.members)
            n_write = min(n_total, max(0, cap))
            if self.truncate_list and n_write > 0:
                n_write -= 1
            # Use memmove on address to support both byref and array cleanly
            _ctypes.memmove(addr, _struct.pack("<II", n_total, n_write), 8)
            for i in range(n_write):
                _ctypes.memmove(addr + 8 + i * 8, _struct.pack("<Q", int(self.members[i])), 8)
            needed_ptr._obj.value = 8 + n_total * 8
            return 1
        return 0

    def CloseHandle(self, h):
        self.close_calls.append((h, self.limit_flags))
        return 1 if self.close_ok else 0


def _make_sim_job(**kw) -> cs._ChildJob:
    job = cs._ChildJob.__new__(cs._ChildJob)
    job.handle = 0xBEEF
    job.assign_ok = True
    job.assign_error = None
    job.close_error = None
    job.terminate_error = None
    job.kill_on_close_armed = False
    job.inherit_disabled = True
    job._keep_open_on_gc = False
    job._pid_query_min_bytes = 1024
    job._limit_cls = _MiniExtLimit
    job._basic_limit_cls = _MiniBasicLimit
    job._wintypes = __import__("ctypes").wintypes
    job._k32 = _SimK32(**kw)
    return job


def test_16_p0a_leftover_job_proc_none_never_closes_with_kill_on_close(tmp_path):
    root = _root(tmp_path)
    sup = _make_sup(root, tmp_path, FakePopen())
    sup._prepare_state()
    job = _make_sim_job(members=[90001, 90002])  # active members in leftover job, proc=None
    sup._jobs["evolution"] = job
    sup._procs.pop("evolution", None)

    ok = sup._shutdown()
    assert ok is False
    # Any CloseHandle that did happen MUST have happened AFTER flag clear (flags == 0).
    assert all((fl & 0x2000) == 0 for _h, fl in job._k32.close_calls)
    row = sup._state["components"]["evolution"]
    assert row["status"] != "stopped" and row["exit_verified"] is False
    assert row["job_tree_cleanup_verified"] is False
    assert row["job_safe_released"] is True  # flag cleared & handle closed safely
    job.__del__()
    assert all((fl & 0x2000) == 0 for _h, fl in job._k32.close_calls)

    # Clear flag failure: CloseHandle NEVER called, handle kept open & strong-ref'd.
    sup2 = _make_sup(_root(tmp_path / "s2"), tmp_path / "s2", FakePopen())
    sup2._prepare_state()
    job2 = _make_sim_job(members=[90011], readback_ok=False)
    sup2._jobs["evolution"] = job2
    sup2._procs.pop("evolution", None)
    assert sup2._shutdown() is False
    assert job2._k32.close_calls == []
    assert job2.handle == 0xBEEF and job2 in sup2._unclosed_safe_jobs
    assert sup2._state["components"]["evolution"]["job_safe_released"] is False
    job2.__del__()  # GC path also never closes
    assert job2._k32.close_calls == []


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration test")
def test_16b_p0a_leftover_job_real_win32_child_survives_and_reports_incomplete(tmp_path):
    """Real Win32 proof of P0-A: proc=None + leftover Job -> release_without_kill, NO kill, honest incomplete."""
    import sys as _sys
    import time as _time
    root = _root(tmp_path)
    sup = cs.Supervisor(root, workspace=tmp_path, enable_cockpit=False, enable_evolution=False,
                        grace_seconds=0.5, stream=io.StringIO(), python=_sys.executable)
    sup._prepare_state()
    sup._started_wall_ts = _time.time()
    try:
        sup._start_component("wake", [_sys.executable, "-B", "-c", "import time; time.sleep(60)"], sup._clock())
        proc = sup._procs["wake"]
        job = sup._jobs["wake"]
        assert job.assign_ok is True
        assert proc.pid in (job.active_process_ids() or [])
        # Simulate leftover Job with no corresponding Popen in _procs.
        sup._procs.pop("wake")

        ok = sup._shutdown()
        assert ok is False  # tree had an active member and was NOT killed -> must report incomplete
        assert proc.poll() is None, "P0-A regression: leftover Job with proc=None killed the live child"
        row = sup._state["components"]["wake"]
        assert row["status"] != "stopped" and row["job_tree_cleanup_verified"] is False
        assert row["job_safe_released"] is True and job.handle is None  # safely released flag & closed handle
    finally:
        # R7 hygiene fix: clean up via the locally held proc object unconditionally
        # (sup._procs no longer contains wake after the simulated leftover state).
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except Exception:
            pass


@pytest.mark.parametrize("fault_site", [
    "termination_target", "authorize_nonforce", "proc_poll_pre",
    "authorize_force", "proc_poll_final",
])
def test_17_p0b_stop_child_exceptions_never_unauthorized_close_or_gc_kill(tmp_path, monkeypatch, fault_site):
    root = _root(tmp_path)
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)
    # identity=None so Job must be safe-released (never close_job) and handle terminate allowed.
    monkeypatch.setattr(
        "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
        lambda pid, tok: None)
    job = _make_sim_job(members=[procs[0].pid, 91009])
    sup._jobs["wake"] = job

    from agent_evolution_protocol.coordination import timeout_recovery as tr
    orig_auth = tr.authorize_termination

    def raising_auth(target, *, execution_id, force=True):
        if (force and fault_site == "authorize_force") or (not force and fault_site == "authorize_nonforce"):
            raise RuntimeError(f"injected authorize failure ({fault_site})")
        return orig_auth(target, execution_id=execution_id, force=force)

    if fault_site == "termination_target":
        def boom_target(*a, **kw):
            raise RuntimeError("injected _termination_target failure")
        monkeypatch.setattr(sup, "_termination_target", boom_target)
    elif fault_site in ("authorize_nonforce", "authorize_force"):
        monkeypatch.setattr(tr, "authorize_termination", raising_auth)
    elif fault_site == "proc_poll_pre":
        def boom_poll():
            raise RuntimeError("injected poll failure")
        monkeypatch.setattr(procs[0], "poll", boom_poll)
    elif fault_site == "proc_poll_final":
        calls = {"n": 0}
        orig_poll = procs[0].poll

        def counting_poll():
            calls["n"] += 1
            if calls["n"] >= 3:
                raise RuntimeError("injected final poll failure")
            return None  # stay running until final poll

        monkeypatch.setattr(procs[0], "poll", counting_poll)
        procs[0].ignore_terminate = True  # ensure proc reaches final poll

    # _shutdown must isolate the exception, mark component incomplete, and never kill via Job close.
    assert sup._shutdown() is False
    close_calls_after_shutdown = list(job._k32.close_calls)
    assert all((fl & 0x2000) == 0 for _h, fl in close_calls_after_shutdown), (
        f"CloseHandle ran with KILL_ON_JOB_CLOSE still set: {close_calls_after_shutdown}")

    # GC / __del__ must never close a live handle afterwards either.
    _gc.collect()
    job.__del__()
    assert job._k32.close_calls == close_calls_after_shutdown

    # Drop an unclosed handle-carrying Job from local scope entirely -> GC must NOT CloseHandle.
    orphan = _make_sim_job(members=[12345])
    fk_orphan = orphan._k32
    del orphan
    _gc.collect()
    assert fk_orphan.close_calls == []
    row = sup._state["components"]["wake"]
    assert row["exit_verified"] is False and row["status"] != "stopped"
    wake_stopped = [r for r in cs.read_audit(root, limit=500)
                    if r.get("event") == "component_stopped" and r.get("component") == "wake"]
    assert wake_stopped == []


def test_18_p0c_active_process_ids_query_failure_distinct_from_empty():
    j_fail = _make_sim_job(query_ok=False, members=[1, 2])
    assert j_fail.active_process_ids() is None  # unknown, NOT []
    j_empty = _make_sim_job(query_ok=True, members=[])
    assert j_empty.active_process_ids() == []   # verified zero members
    j_closed = _make_sim_job(members=[1])
    j_closed.handle = None
    assert j_closed.active_process_ids() is None


def test_19_p0c_active_process_ids_buffer_overflow_never_truncated():
    many = [30000 + i for i in range(300)]  # needs 2408 bytes > initial 1024 buffer
    job = _make_sim_job(members=many)
    pids = job.active_process_ids()
    assert pids == many
    assert len(job._k32.pid_query_sizes) >= 2  # proved it resized and re-queried

    # Simulated kernel consistently returning fewer in-list than assigned -> must yield None.
    j_trunc = _make_sim_job(members=[11, 22, 33], truncate_list=True)
    assert j_trunc.active_process_ids() is None


@pytest.mark.parametrize("member_mode", ["descendants_alive", "query_fails"])
def test_20_p0c_identity_none_root_exited_descendants_not_proven_gone(tmp_path, monkeypatch, member_mode):
    root = _root(tmp_path)
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)
    monkeypatch.setattr(
        "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
        lambda pid, tok: None)
    job = _make_sim_job(members=[procs[0].pid, 92022],
                        query_ok=(member_mode != "query_fails"))
    sup._jobs["wake"] = job

    ok = sup._shutdown()
    assert ok is False
    row = sup._state["components"]["wake"]
    # Root handle terminated (identity=None two-tier contract preserved), but tree unverified.
    assert row["root_process_exit_verified"] is True
    assert row["job_tree_cleanup_verified"] is False
    assert row["exit_verified"] is False and row["status"] != "stopped"
    assert row["job_safe_released"] is True
    assert all((fl & 0x2000) == 0 for _h, fl in job._k32.close_calls)
    audit = cs.read_audit(root, limit=500)
    assert not any(r.get("event") == "component_stopped" and r.get("component") == "wake" for r in audit)
    assert any(r.get("event") == "component_stop_unverified" and r.get("component") == "wake" for r in audit)


@pytest.mark.parametrize("already_exited", [False, True])
def test_21_p0d_close_job_false_return_never_reported_as_cleaned(tmp_path, monkeypatch, already_exited):
    root = _root(tmp_path)
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)
    # Default autouse fixture sets verify_target_identity -> True.
    monkeypatch.setattr(cs, "_force_kill", lambda p: True)
    job = _make_sim_job(members=[procs[0].pid], close_ok=False)
    sup._jobs["wake"] = job
    if already_exited:
        procs[0].code = 0  # root already exited before shutdown

    ok = sup._shutdown()
    assert ok is False, "CloseHandle returning False must not be treated as cleaned"
    row = sup._state["components"]["wake"]
    assert row["job_tree_cleanup_verified"] is False
    assert row["exit_verified"] is False and row["status"] != "stopped"
    assert job in sup._unclosed_safe_jobs  # live handle retained, never lost
    # R8: tree termination went through explicit authorized TerminateJobObject,
    # never through CloseHandle-with-kill-on-close (flag is 0 at every close).
    assert job._k32.terminate_calls == [1]
    assert all((fl & 0x2000) == 0 for _h, fl in job._k32.close_calls)


def test_22_execution_scoped_stop_requests_and_legacy_binding(tmp_path):
    root = _root(tmp_path)
    sup = _make_sup(root, tmp_path, FakePopen())
    sup._prepare_state()
    sup._started_wall_ts = cs.time.time() - 10.0
    now_dt = dt_mod.datetime.fromtimestamp(sup._clock(), dt_mod.timezone.utc)

    # (a) Request targeting ANOTHER execution_id lives in its own file and survives our shutdown.
    other_eid = "coord-supervisor:1:other-eid"
    rec_other = cs.request_stop(root, actor="other", reason="target other", now=now_dt,
                                target_execution_id=other_eid)
    other_path = cs.execution_stop_path(root, other_eid)
    assert other_path.is_file() and not stop_path_exists(root)
    assert cs.read_execution_stop(root, other_eid) == rec_other
    assert sup._shutdown() is True
    assert other_path.is_file(), "another execution's request file must never be removed"
    assert cs.read_execution_stop(root, sup._execution_id) is None

    # (b) Exclusive-create: a second request for the same execution_id must NOT overwrite.
    own_rec = cs.request_stop(root, actor="self", reason="target self", now=now_dt,
                              target_execution_id=sup._execution_id)
    with pytest.raises(FileExistsError):
        cs.request_stop(root, actor="attacker", reason="overwrite", now=now_dt,
                        target_execution_id=sup._execution_id)
    assert cs.read_execution_stop(root, sup._execution_id) == own_rec
    assert own_rec.get("actor") == "self"

    # (c) A different execution instance (sup2) must NOT consume/clear sup's request file.
    sup2 = _make_sup(root, tmp_path, FakePopen())
    sup2._prepare_state()
    assert sup2._shutdown() is True
    assert cs.execution_stop_path(root, sup._execution_id).is_file()
    # Only the owning execution clears its own file.
    sup._clear_consumed_stop_marker()
    assert not cs.execution_stop_path(root, sup._execution_id).is_file()

    # (d) R9 collision regression: ':'->'_' mapping is gone; full SHA-256 injective paths.
    p_colon = cs.execution_stop_path(root, "worker:01")
    p_under = cs.execution_stop_path(root, "worker_01")
    assert p_colon != p_under
    assert p_colon.name.startswith("execution_") and p_colon.suffix == ".json"
    cs.request_stop(root, actor="c1", reason="r1", now=now_dt, target_execution_id="worker:01")
    cs.request_stop(root, actor="c2", reason="r2", now=now_dt, target_execution_id="worker_01")
    assert p_colon.is_file() and p_under.is_file()
    # Clearing one leaves the other intact (no cross-id deletion).
    assert cs.clear_execution_stop(root, "worker:01") is True
    assert not p_colon.is_file() and p_under.is_file()
    assert cs.clear_execution_stop(root, "worker_01") is True
    assert not p_under.is_file()

    # (e) clear_execution_stop re-verifies file's target_execution_id before unlink (R9).
    cs.request_stop(root, actor="self", reason="tamper", now=now_dt,
                    target_execution_id=sup._execution_id)
    own_path = cs.execution_stop_path(root, sup._execution_id)
    cs._atomic_write(own_path, {"schema": cs.STOP_SCHEMA, "actor": "other",
                                "reason": "mismatch", "at": cs._iso(now_dt),
                                "target_execution_id": "someone-else"})
    assert cs.clear_execution_stop(root, sup._execution_id) is False
    assert own_path.is_file(), "mismatched target file must NOT be unlinked"
    cs._atomic_write(own_path, own_rec)
    assert cs.clear_execution_stop(root, sup._execution_id) is True

    # (f) Legacy stop.json fresh but never consumed -> shutdown does NOT touch it.
    cs.request_stop(root, actor="legacy", reason="fresh", now=now_dt)
    sup._clear_consumed_stop_marker()
    assert cs.stop_requested(root) is not None
    # Main-loop consumption under cooperative stop.lock removes it atomically.
    consumed = sup._consume_legacy_stop_marker()
    assert consumed is not None and consumed.get("actor") == "legacy"
    assert cs.stop_requested(root) is None
    assert consumed.get("_consumed_sha256")

    # (g) Cooperative cross-process lock: a writer blocks while lock is held, then proceeds.
    import threading as _th
    order = []
    done = _th.Event()
    with cs.stop_file_lock(root):
        def writer():
            order.append("start")
            cs.request_stop(root, actor="locked-writer", reason="after-lock", now=now_dt)
            order.append("done")
            done.set()
        t = _th.Thread(target=writer, daemon=True)
        t.start()
        assert not done.wait(timeout=0.3), "request_stop did not honor stop_file_lock"
        assert order == ["start"]
    assert done.wait(timeout=5.0), "request_stop did not proceed after lock release"
    t.join(timeout=5.0)
    assert order == ["start", "done"]
    assert cs.stop_requested(root)["actor"] == "locked-writer"

    # (h) Path traversal in execution_id is hashed into stop_requests/ safely.
    weird = cs.execution_stop_path(root, "../../evil:../x")
    assert weird.parent == cs.stop_requests_dir(root)
    assert weird.name.startswith("execution_") and weird.suffix == ".json"


def test_23_marker_optimistic_recheck_and_archive_permission_safety(tmp_path, monkeypatch):
    root = _root(tmp_path)
    sup = _make_sup(root, tmp_path, FakePopen())
    sup._prepare_state()
    sup._started_wall_ts = cs.time.time() - 10.0
    now_dt = dt_mod.datetime.fromtimestamp(sup._clock(), dt_mod.timezone.utc)
    cs.request_stop(root, actor="legacy", reason="legacy", now=now_dt)

    # Part A (legacy consumption under lock): non-cooperative byte change -> skip & keep file.
    real_read_bytes = Path.read_bytes
    state = {"n": 0}

    def changing_read_bytes(self):
        if self.name == cs.STOP_NAME:
            state["n"] += 1
            if state["n"] >= 2:
                return b'{"schema":"other-writer"}'
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", changing_read_bytes)
    assert sup._consume_legacy_stop_marker() is None
    skipped = [r for r in cs.read_audit(root, limit=500)
               if r.get("event") == "stop_marker_clear_skipped"
               and r.get("reason") == "legacy_marker_changed_inside_lock"]
    assert skipped
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)
    assert stop_path_exists(root) is True

    # Part B: archive auto-creates stale_stop_archive and preserves bytes.
    raw_old = cs.stop_path(root).read_bytes()
    assert sup._archive_stale_stop_marker({"at": cs._iso(sup._started_wall_ts - 50)}) is True
    assert not stop_path_exists(root)
    archived = list((cs.supervisor_dir(root) / "stale_stop_archive").glob("*.json"))
    assert len(archived) == 1 and archived[0].read_bytes() == raw_old
    doc = cs.Supervisor._archive_stale_stop_marker.__doc__
    assert "stop.lock" in doc and "not a kernel" in doc

    # Part C: PermissionError during archive_dir.mkdir -> returns False, never raises, stale marker intact.
    stale_rec = {"schema": cs.STOP_SCHEMA, "actor": "old", "reason": "stale",
                 "at": cs._iso(sup._started_wall_ts - 50.0)}
    cs._atomic_write(cs.stop_path(root), stale_rec)
    real_mkdir = Path.mkdir

    def denied_mkdir(self, *a, **kw):
        if self.name == "stale_stop_archive":
            raise PermissionError(13, "Access is denied (simulated)")
        return real_mkdir(self, *a, **kw)

    monkeypatch.setattr(Path, "mkdir", denied_mkdir)
    assert sup._archive_stale_stop_marker(stale_rec) is False
    assert sup._stop_marker_for_this_instance(stale_rec) is False
    assert stop_path_exists(root) is True
    monkeypatch.setattr(Path, "mkdir", real_mkdir)

    # Part D: concurrent writer replaces stop.json during archive -> skip archive, keep file.
    seq = {"n": 0}

    def racing_read_bytes(self):
        if self.name == cs.STOP_NAME:
            seq["n"] += 1
            if seq["n"] == 2:
                return b'{"schema":"new-concurrent-marker"}'
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", racing_read_bytes)
    assert sup._archive_stale_stop_marker({}) is False
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)
    assert stop_path_exists(root) is True


def stop_path_exists(root: Path) -> bool:
    return cs.stop_path(root).is_file()


# --------------------------------------------------------------------------- #
# 24-28: ChatGPT Round 7 REQUEST_CHANGES (R8 structural fixes)
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration test")
def test_24_r8_identity_true_tree_termination_verified_real_win32(tmp_path):
    """R8 P0-C: identity=True explicit TerminateJobObject + member verification."""
    import sys as _sys
    import time as _time
    root = _root(tmp_path)
    go_file = tmp_path / "go.flag"
    inner_pid_file = tmp_path / "inner.pid"
    outer_code = (
        "import os, subprocess, sys, time\n"
        f"while not os.path.exists({str(go_file)!r}): time.sleep(0.02)\n"
        "p = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(inner_pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    sup = cs.Supervisor(root, workspace=tmp_path, enable_cockpit=False, enable_evolution=False,
                        grace_seconds=0.5, stream=io.StringIO(), python=_sys.executable)
    sup._prepare_state()
    sup._started_wall_ts = _time.time()
    try:
        sup._start_component("wake", [_sys.executable, "-B", "-c", outer_code], sup._clock())
        proc = sup._procs["wake"]
        job = sup._jobs["wake"]
        assert job.assign_ok is True and job.kill_on_close_armed is False
        go_file.write_text("go", encoding="utf-8")
        deadline = _time.time() + 10.0
        while _time.time() < deadline and not inner_pid_file.exists():
            _time.sleep(0.05)
        assert inner_pid_file.exists(), "outer failed to spawn inner"
        inner_pid = int(inner_pid_file.read_text().strip())
        assert inner_pid in (job.active_process_ids() or [])

        ok = sup._shutdown()
        assert ok is True, f"identity=True tree cleanup should verify complete, row={sup._state['components']['wake']}"
        row = sup._state["components"]["wake"]
        assert row["root_process_exit_verified"] is True
        assert row["job_tree_cleanup_verified"] is True
        assert row["status"] == "stopped"
        _time.sleep(0.2)
        assert proc.poll() is not None
        assert not _pid_alive_toolhelp(inner_pid), "inner grandchild survived explicit Job termination"
        audit = cs.read_audit(root, limit=500)
        jt = [r for r in audit if r.get("event") == "job_tree_cleanup" and r.get("component") == "wake"]
        assert jt and jt[-1].get("job_terminated") is True and jt[-1].get("job_tree_cleanup_verified") is True
        assert jt[-1].get("members_after") == []
    finally:
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except Exception:
            pass
        try:
            inner_pid = locals().get("inner_pid")
            if isinstance(inner_pid, int) and _pid_alive_toolhelp(inner_pid):
                subprocess.run(["taskkill", "/PID", str(inner_pid), "/F"], capture_output=True)
        except Exception:
            pass


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration test")
def test_25_r8_real_win32_multi_member_query_resize_and_explicit_terminate(tmp_path):
    """R8: real Win32 query with initial buffer (24B) smaller than member list (4) grows & returns all."""
    import json as _json
    import sys as _sys
    import time as _time
    go_file = tmp_path / "go2.flag"
    kids_file = tmp_path / "kids.json"
    root_code = (
        "import json, os, subprocess, sys, time\n"
        f"while not os.path.exists({str(go_file)!r}): time.sleep(0.02)\n"
        "kids = [subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)']) for _ in range(3)]\n"
        f"open({str(kids_file)!r}, 'w').write(json.dumps([p.pid for p in kids]))\n"
        "time.sleep(60)\n"
    )
    job = cs._ChildJob()
    assert job.handle and job.kill_on_close_armed is False
    ok_flag, err_flag = job._verify_no_kill_on_close()
    assert ok_flag is True and err_flag == 0
    root = subprocess.Popen([_sys.executable, "-B", "-c", root_code])
    try:
        assert job.assign(root) is True
        go_file.write_text("go", encoding="utf-8")
        deadline = _time.time() + 10.0
        while _time.time() < deadline and not kids_file.exists():
            _time.sleep(0.05)
        assert kids_file.exists(), "root failed to spawn children"
        kid_pids = _json.loads(kids_file.read_text())
        assert len(kid_pids) == 3
        # Force initial buffer = 24 bytes -> capacity 2 PIDs; >=4 members force real resize.
        # Note: a venv launcher/conhost wrapper may add extra descendant members, so assert
        # all expected PIDs are present and count exceeds the un-resized capacity of 2.
        job._pid_query_min_bytes = 24
        members = job.active_process_ids()
        assert members is not None, "real Win32 multi-member query returned None"
        assert len(members) > 2, f"buffer growth not exercised; got {members}"
        assert {root.pid, *kid_pids}.issubset(set(members)), (
            f"expected root+3 kids in members, got {members}")

        assert job.terminate_tree() is True
        verified, after = job.wait_members_exit(timeout=5.0)
        assert verified is True and after == []
        assert job.close_job() is True
        _time.sleep(0.2)
        assert root.poll() is not None
        assert all(not _pid_alive_toolhelp(k) for k in kid_pids)
    finally:
        if root.poll() is None:
            root.kill()
        for k in (locals().get("kid_pids") or []):
            if _pid_alive_toolhelp(k):
                subprocess.run(["taskkill", "/PID", str(k), "/F"], capture_output=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration test")
def test_26_r8_owner_process_exit_with_open_job_handle_never_kills_members(tmp_path):
    """R8 P0-A structural proof: owner exits WITHOUT closing Job handle -> member stays alive.

    Because KILL_ON_JOB_CLOSE is never armed (read-back verified 0), OS handle
    reclamation on Supervisor exit/crash/kill cannot terminate Job members.
    """
    import sys as _sys
    import time as _time
    src_dir = str(Path(cs.__file__).resolve().parents[2])
    pid_file = tmp_path / "helper_child.pid"
    helper_code = (
        "import os, subprocess, sys\n"
        "from agent_evolution_protocol.coordination import coord_supervisor as cs\n"
        "job = cs._ChildJob()\n"
        "assert job.handle and job.kill_on_close_armed is False\n"
        "child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'],\n"
        "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "assert job.assign(child) is True\n"
        "ok, err = job._verify_no_kill_on_close()\n"
        "assert ok is True and err == 0\n"
        "open(sys.argv[1], 'w').write(str(child.pid))\n"
        "os._exit(0)\n"  # intentionally exit WITHOUT closing job handle
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    helper = subprocess.run([_sys.executable, "-B", "-c", helper_code, str(pid_file)],
                            capture_output=True, text=True, timeout=20, env=env)
    assert helper.returncode == 0, f"helper failed: {helper.stderr}"
    child_pid = int(pid_file.read_text().strip())
    try:
        _time.sleep(0.5)
        assert _pid_alive_toolhelp(child_pid), (
            "R8 regression: OS reclaiming owner's Job handle killed the member (KILL_ON_JOB_CLOSE must never be armed)")
    finally:
        if _pid_alive_toolhelp(child_pid):
            subprocess.run(["taskkill", "/PID", str(child_pid), "/F"], capture_output=True)


@pytest.mark.parametrize("identity_mode", ["false", "none"])
def test_26b_r8_identity_false_none_release_verify_failure_never_arms_kill(tmp_path, monkeypatch, identity_mode):
    """R8: verify failure keeps handle open/strong-ref, no TerminateJobObject, no kill-on-close flag."""
    root = _root(tmp_path)
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)
    if identity_mode == "false":
        monkeypatch.setattr(
            "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
            lambda pid, tok: False)
    else:
        monkeypatch.setattr(
            "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
            lambda pid, tok: None)
    job = _make_sim_job(members=[procs[0].pid, 93001], readback_ok=False)
    sup._jobs["wake"] = job

    assert sup._shutdown() is False
    row = sup._state["components"]["wake"]
    assert row["job_tree_cleanup_verified"] is False
    assert job._k32.terminate_calls == [], "no authorized tree termination for identity=False/None"
    assert job._k32.close_calls == [], "read-back failure keeps handle open"
    assert job in sup._unclosed_safe_jobs
    assert job.kill_on_close_armed is False and job._k32.limit_flags == 0
    if identity_mode == "false":
        assert not procs[0].terminated and not procs[0].killed
    else:
        assert procs[0].terminated or procs[0].killed  # held-handle path only


def test_27_r8_close_handle_exception_does_not_block_other_components(tmp_path, monkeypatch):
    root = _root(tmp_path)
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)
    real_close = sup._close_handle
    calls = []

    def flaky_close(name):
        calls.append(name)
        if name == "wake":
            raise RuntimeError("injected _close_handle failure")
        return real_close(name)

    monkeypatch.setattr(sup, "_close_handle", flaky_close)
    ok = sup._shutdown()  # must not raise
    assert ok is True
    assert all(p.terminated or p.killed for p in procs), "later components were skipped after close_handle exception"
    assert set(calls) == {"wake", "evolution", "cockpit"}
    diag = root / "supervisor" / "lock_contention_diagnostics.jsonl"
    rows = [json.loads(ln) for ln in diag.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(r.get("kind") == "close_handle_exception" and r.get("component") == "wake" for r in rows)


def test_28_r8_safe_release_exception_keeps_strong_ref_and_no_terminate(tmp_path, monkeypatch):
    root = _root(tmp_path)
    sup, procs = _spawned_all(root, tmp_path, monkeypatch)
    monkeypatch.setattr(
        "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
        lambda pid, tok: None)

    class RaisingJob:
        kill_on_close_armed = False
        terminate_calls = 0

        def release_without_kill(self):
            raise RuntimeError("injected release failure")

        def terminate_tree(self):
            RaisingJob.terminate_calls += 1
            return True

        def close_job(self):
            raise AssertionError("close_job must never be called for identity=None")

    rjob = RaisingJob()
    sup._jobs["wake"] = rjob
    assert sup._shutdown() is False
    assert rjob in sup._unclosed_safe_jobs
    assert RaisingJob.terminate_calls == 0
    assert sup._state["components"]["wake"]["exit_verified"] is False

    # Also fault _termination_target so the wrapper's own exception path must safe-release.
    root2 = _root(tmp_path / "s2")
    sup2, procs2 = _spawned_all(root2, tmp_path / "s2", monkeypatch)
    monkeypatch.setattr(
        "agent_evolution_protocol.coordination.timeout_recovery.verify_target_identity",
        lambda pid, tok: None)
    rjob2 = RaisingJob()
    sup2._jobs["wake"] = rjob2
    monkeypatch.setattr(sup2, "_termination_target",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("injected target failure")))
    assert sup2._shutdown() is False
    assert rjob2 in sup2._unclosed_safe_jobs
    assert RaisingJob.terminate_calls == 0
