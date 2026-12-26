"""WP2a/b/c acceptance tests: exit-3 singleton lock semantics, interpreter PID, state lock tolerance, console flags.

All process evidence is injected through read-only fakes; no live process is
queried, signaled or terminated, and no online coordination file is touched.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    coord_supervisor as cs,
    coord_supervisor_identity as ident,
    process_census,
    process_identity,
)
from agent_evolution_protocol.federation.locking import LockTimeout

UTC = dt.timezone.utc
LAUNCHER_STARTED = dt.datetime(2026, 12, 25, 13, 47, 2, 711866, tzinfo=UTC)
INTERPRETER_STARTED = dt.datetime(2026, 12, 25, 13, 47, 2, 783786, tzinfo=UTC)
LAUNCHER_PID = 79720
INTERPRETER_PID = 77364
SUPERVISOR_PID = 58392
VENV_PYTHON = r"K:\PythonProjects5\AEP-v0729\.tools\agent-runtime\Scripts\python.exe"


class FakeProc:
    def __init__(self, pid: int = 90000, *, code: int | None = None):
        self.pid = pid
        self.code = code
        self.terminated = False
        self.killed = False
        self.wait_timeouts: list[float | None] = []

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        if self.code is None:
            self.code = 0

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self.code is None:
            raise cs.subprocess.TimeoutExpired("fake", timeout)
        return self.code

    def kill(self):
        self.killed = True
        self.code = -9


class FakePopen:
    def __init__(self, procs: list[FakeProc] | None = None):
        self.procs = list(procs or [])
        self.calls: list[tuple[list[str], dict]] = []
        self.spawned: list[FakeProc] = []
        self._next_pid = 90000

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        proc = self.procs.pop(0) if self.procs else FakeProc(self._next_pid)
        self._next_pid += 1
        self.spawned.append(proc)
        return proc


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _supervisor(root: Path, tmp_path: Path, popen: FakePopen, **kw) -> cs.Supervisor:
    return cs.Supervisor(
        root, workspace=tmp_path, python=VENV_PYTHON,
        enable_cockpit=False, enable_evolution=False,
        poll_seconds=0.01, popen_factory=popen, stream=io.StringIO(), **kw)


def _audit_events(root: Path, event: str) -> list[dict]:
    return [row for row in cs.read_audit(root, limit=500) if row.get("event") == event]


def _inject_evidence(monkeypatch, *, command_line: str,
                     listing: list[dict] | None = None,
                     started: dict[int, dt.datetime] | None = None,
                     alive: dict[int, bool | None] | None = None,
                     cmdlines: dict[int, str | None] | None = None,
                     rm_holders: list[int] | None = None):
    """Inject the exact read-only evidence surface used by the identity module."""
    rows = listing if listing is not None else [
        {"pid": SUPERVISOR_PID, "parent_pid": 66156, "exe": "python.exe"},
        {"pid": LAUNCHER_PID, "parent_pid": SUPERVISOR_PID, "exe": "python.exe"},
        {"pid": INTERPRETER_PID, "parent_pid": LAUNCHER_PID, "exe": "python.exe"},
    ]
    starts = started if started is not None else {
        LAUNCHER_PID: LAUNCHER_STARTED,
        INTERPRETER_PID: INTERPRETER_STARTED,
    }
    lines = cmdlines if cmdlines is not None else {
        LAUNCHER_PID: command_line,
        INTERPRETER_PID: command_line,
    }
    liveness = alive if alive is not None else {
        LAUNCHER_PID: True,
        INTERPRETER_PID: True,
    }
    monkeypatch.setattr(process_census, "processes", lambda: list(rows))
    # Toolhelp32 snapshot wrapper is Windows-only (returns None on os.name != 'nt');
    # route it through the patched read-only census so the state machine is exercised cross-platform.
    monkeypatch.setattr(ident, "process_snapshot", lambda: process_census.processes())
    monkeypatch.setattr(process_census, "command_line", lambda pid: lines.get(pid))
    monkeypatch.setattr(process_identity, "started_at", lambda pid: starts.get(pid))
    monkeypatch.setattr(process_identity, "alive", lambda pid: liveness.get(pid))
    monkeypatch.setattr(ident, "restart_manager_lock_holders", lambda _p: rm_holders)


def _expected_wake_cmd(root: Path, tmp_path: Path) -> str:
    sup = _supervisor(root, tmp_path, FakePopen())
    return cs._command_line(sup._commands()["wake"])


# --------------------------------------------------------------------------- #
# T1 / T3: healthy external/same-component holder on EXIT_ALREADY_RUNNING
# --------------------------------------------------------------------------- #
def test_exit3_healthy_holder_recognized_without_failure_or_backoff(tmp_path, monkeypatch):
    root = _root(tmp_path)
    (root / "wake_daemon.lock").write_bytes(b"0")
    cmd = _expected_wake_cmd(root, tmp_path)
    _inject_evidence(monkeypatch, command_line=cmd, rm_holders=[INTERPRETER_PID])
    exit3_proc = FakeProc(LAUNCHER_PID, code=cs.EXIT_ALREADY_RUNNING)
    popen = FakePopen([exit3_proc])
    monkeypatch.setattr(cs, "_force_kill", lambda *_a, **_kw: pytest.fail("no kill on exit3"))

    sup = _supervisor(root, tmp_path, popen, max_cycles=4)
    assert sup.run() == 0

    assert len(popen.calls) == 1, "recognized holder must not trigger repeated spawns"
    assert exit3_proc.terminated is False and exit3_proc.killed is False
    recognized = _audit_events(root, "already_running_recognized")
    assert len(recognized) == 1
    rec = recognized[0]
    assert rec["recognition_reason"] == "component_healthy_external_lock"
    assert rec["holder_pid"] == LAUNCHER_PID
    assert rec["holder_started_at"] == LAUNCHER_STARTED.isoformat(timespec="microseconds")
    assert rec["interpreter_pid"] == INTERPRETER_PID
    assert rec["interpreter_started_at"] == INTERPRETER_STARTED.isoformat(timespec="microseconds")
    assert rec["lock_present"] is True
    assert rec["restart_manager_holders"] == [INTERPRETER_PID]
    assert rec["failures"] == 0 and rec["restarts"] == 0
    assert _audit_events(root, "component_exited") == []
    assert _audit_events(root, "exit3_holder_unknown") == []

    row = cs.read_state(root)["components"]["wake"]
    assert row["already_running_recognized"] is True
    assert row["exit3_holder_verification"] == "CONFIRMED"
    assert row["interpreter_pid"] == INTERPRETER_PID
    assert row["failures"] == 0 and row["restarts"] == 0
    assert not row["next_restart_at"]


def test_recognized_holder_gone_defers_then_allows_next_cycle_start(tmp_path, monkeypatch):
    root = _root(tmp_path)
    (root / "wake_daemon.lock").write_bytes(b"0")
    cmd = _expected_wake_cmd(root, tmp_path)
    _inject_evidence(monkeypatch, command_line=cmd, rm_holders=[INTERPRETER_PID])
    popen = FakePopen([FakeProc(LAUNCHER_PID, code=3), FakeProc(90001, code=None)])
    sup = _supervisor(root, tmp_path, popen, max_cycles=4)

    # cycle1 spawn -> cycle2 exit3 recognition -> cycle3 holder gone -> cycle4 spawn.
    original = sup._poll_component
    cycles = [0]

    def poll_once(name, now):
        cycles[0] += 1
        if cycles[0] == 3:
            monkeypatch.setattr(process_identity, "alive", lambda _pid: False)
        return original(name, now)

    monkeypatch.setattr(sup, "_poll_component", poll_once)
    assert sup.run() == 0
    assert len(popen.calls) == 2
    gone = _audit_events(root, "already_running_holder_gone")
    assert len(gone) == 1 and gone[0]["holder_pid"] == LAUNCHER_PID


# --------------------------------------------------------------------------- #
# T2: UNKNOWN must fail closed with bounded backoff and no termination
# --------------------------------------------------------------------------- #
def test_exit3_unknown_fail_closed_with_bounded_backoff(tmp_path, monkeypatch):
    root = _root(tmp_path)
    (root / "wake_daemon.lock").write_bytes(b"0")
    cmd = _expected_wake_cmd(root, tmp_path)
    # Command line unreadable -> no evidence, never an orphan guess.
    _inject_evidence(monkeypatch, command_line=cmd, cmdlines={LAUNCHER_PID: None})
    exit3_proc = FakeProc(LAUNCHER_PID, code=3)
    popen = FakePopen([exit3_proc])
    monkeypatch.setattr(cs, "_force_kill", lambda *_a, **_kw: pytest.fail("no kill on UNKNOWN"))

    sup = _supervisor(root, tmp_path, popen, max_cycles=2, backoff_base=1.0)
    assert sup.run() == 0
    unknown = _audit_events(root, "exit3_holder_unknown")
    assert len(unknown) == 1
    assert unknown[0]["reason_code"] == "no_verified_matching_holder"
    exited = _audit_events(root, "component_exited")
    assert len(exited) == 1
    assert exited[0]["exit_code"] == 3
    assert exited[0]["exit3_holder_verification"] == "UNKNOWN"
    assert exited[0]["backoff_seconds"] == 1.0
    assert exited[0]["failures"] == 1
    assert _audit_events(root, "already_running_recognized") == []
    assert exit3_proc.terminated is False and exit3_proc.killed is False
    row = cs.read_state(root)["components"]["wake"]
    assert row["exit3_holder_verification"] == "UNKNOWN"
    assert row["already_running_recognized"] is False

    # Repeated UNKNOWN exits stay capped (finite backoff, no unbounded failure streak).
    sup._prepare_state()
    for _ in range(12):
        sup._record_exit("wake", 3, 1000.0, uptime=0.1,
                         max_failures=cs.EXIT3_UNKNOWN_MAX_FAILURES)
    assert sup._state["components"]["wake"]["failures"] == cs.EXIT3_UNKNOWN_MAX_FAILURES


def test_exit3_ambiguous_multiple_instances_is_unknown(tmp_path, monkeypatch):
    root = _root(tmp_path)
    (root / "wake_daemon.lock").write_bytes(b"0")
    cmd = _expected_wake_cmd(root, tmp_path)
    rows = [
        {"pid": 71001, "parent_pid": 58392, "exe": "python.exe"},
        {"pid": 71002, "parent_pid": 58392, "exe": "python.exe"},
    ]
    lines = {71001: cmd, 71002: cmd}
    starts = {71001: LAUNCHER_STARTED, 71002: LAUNCHER_STARTED}
    alive = {71001: True, 71002: True}
    _inject_evidence(monkeypatch, command_line=cmd, listing=rows, started=starts,
                     alive=alive, cmdlines=lines, rm_holders=None)
    popen = FakePopen([FakeProc(71001, code=3)])
    sup = _supervisor(root, tmp_path, popen, max_cycles=2)
    assert sup.run() == 0
    unknown = _audit_events(root, "exit3_holder_unknown")
    assert unknown and unknown[0]["reason_code"] == "ambiguous_multiple_instances"
    assert _audit_events(root, "already_running_recognized") == []


# --------------------------------------------------------------------------- #
# T4 / T5: real interpreter PID (read-only evidence)
# --------------------------------------------------------------------------- #
def test_interpreter_pid_recorded_by_parent_chain_time_and_command_line(tmp_path, monkeypatch):
    root = _root(tmp_path)
    expected = cs._command_line(_supervisor(root, tmp_path, FakePopen())._commands()["wake"])
    _inject_evidence(monkeypatch, command_line=expected, rm_holders=[INTERPRETER_PID])
    popen = FakePopen([FakeProc(LAUNCHER_PID, code=None)])
    sup = _supervisor(root, tmp_path, popen)
    sup._prepare_state()
    sup._state["supervisor"]["status"] = "running"
    sup._poll_component("wake", 100.0)
    sup._save_state()
    row = cs.read_state(root)["components"]["wake"]
    assert row["pid"] == LAUNCHER_PID  # existing pid semantics unchanged
    assert row["process_started_at"] == LAUNCHER_STARTED.isoformat(timespec="microseconds")
    assert row["interpreter_pid"] == INTERPRETER_PID
    assert row["interpreter_started_at"] == INTERPRETER_STARTED.isoformat(timespec="microseconds")
    started = _audit_events(root, "component_started")
    assert len(started) == 1
    assert started[0]["pid"] == LAUNCHER_PID
    assert started[0]["interpreter_pid"] == INTERPRETER_PID
    assert started[0]["interpreter_started_at"] == INTERPRETER_STARTED.isoformat(timespec="microseconds")
    assert sup._shutdown() is True


def test_interpreter_pid_unconfirmed_when_creation_time_outside_window(tmp_path, monkeypatch):
    root = _root(tmp_path)
    expected = cs._command_line(_supervisor(root, tmp_path, FakePopen())._commands()["wake"])
    _inject_evidence(monkeypatch, command_line=expected,
                     started={LAUNCHER_PID: LAUNCHER_STARTED,
                              INTERPRETER_PID: LAUNCHER_STARTED + dt.timedelta(seconds=30)},
                     rm_holders=None)
    popen = FakePopen([FakeProc(LAUNCHER_PID, code=None)])
    sup = _supervisor(root, tmp_path, popen)
    sup._prepare_state()
    sup._state["supervisor"]["status"] = "running"
    sup._poll_component("wake", 100.0)
    sup._save_state()
    row = cs.read_state(root)["components"]["wake"]
    assert row["pid"] == LAUNCHER_PID
    assert row["interpreter_pid"] is None
    assert row["interpreter_started_at"] == ""
    assert sup._shutdown() is True


# --------------------------------------------------------------------------- #
# T6: periodic state.json LockTimeout tolerance (30s default / fsync untouched)
# --------------------------------------------------------------------------- #
def test_periodic_state_write_locktimeout_is_tolerated(tmp_path, monkeypatch):
    root = _root(tmp_path)
    monkeypatch.setattr(cs.state_store, "write_json_state",
                        lambda *_a, **_kw: (_ for _ in ()).throw(
                            LockTimeout("workspace lock busy: simulated state/.lock")))
    popen = FakePopen([FakeProc(), FakeProc(), FakeProc()])
    sup = _supervisor(root, tmp_path, popen, max_cycles=3)
    assert sup.run() == 0
    assert len(popen.spawned) == 1
    assert all(p.terminated or p.killed for p in popen.spawned)

    diag = (cs.supervisor_dir(root) / cs.LOCK_DIAG_NAME).read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in diag if line.strip()]
    cycle_rows = [r for r in rows if r.get("exit_path") == "main_loop_save"]
    assert len(cycle_rows) == 3
    assert all(r["kind"] == "lock_timeout" and r["skipped_cycle"] is True for r in cycle_rows)
    assert all("LockTimeout" in r["error"] for r in cycle_rows)
    failed = [r for r in _audit_events(root, "state_persist_failed")
              if r.get("exit_path") == "main_loop_save"]
    assert len(failed) == 3
    assert all(r["skipped_cycle"] is True for r in failed)


# --------------------------------------------------------------------------- #
# T7: creationflags default / opt-in detached / no cmd wrapper shell
# --------------------------------------------------------------------------- #
def test_creationflags_default_new_process_group_and_recorded(tmp_path):
    root = _root(tmp_path)
    popen = FakePopen([FakeProc()])
    sup = _supervisor(root, tmp_path, popen, max_cycles=1)
    assert sup.run() == 0
    _cmd, kwargs = popen.calls[0]
    assert "cmd.exe" not in " ".join(_cmd).lower()
    if os.name == "nt":
        assert kwargs["creationflags"] == 0x200
    else:
        assert kwargs["start_new_session"] is True
    row = cs.read_state(root)["components"]["wake"]
    assert row["console_isolation"] == "new_process_group"
    assert row["creationflags"] == (0x200 if os.name == "nt" else 0)
    iso = cs.read_state(root)["console_isolation"]
    assert iso["default"] == "new_process_group"
    assert iso["effective"] == "new_process_group"
    assert iso["detached_opt_in"] is False
    started = _audit_events(root, "component_started")[0]
    assert started["console_isolation"] == "new_process_group"
    assert started["creationflags"] == row["creationflags"]


def test_creationflags_detached_opt_in_and_cli_wiring(tmp_path, monkeypatch):
    assert cs.child_creationflags(os_name="nt") == 0x200
    assert cs.child_creationflags(os_name="nt", console_isolation="detached") == 0x8
    assert cs.child_creationflags(os_name="posix") == 0
    with pytest.raises(ValueError):
        cs.child_creationflags(os_name="nt", console_isolation="invalid")

    root = _root(tmp_path)
    popen = FakePopen([FakeProc()])
    sup = _supervisor(root, tmp_path, popen, max_cycles=1,
                      console_isolation=cs.CONSOLE_ISOLATION_DETACHED)
    assert sup.run() == 0
    _cmd, kwargs = popen.calls[0]
    if os.name == "nt":
        assert kwargs["creationflags"] == 0x8
    state = cs.read_state(root)
    assert state["components"]["wake"]["console_isolation"] == "detached"
    assert state["components"]["wake"]["creationflags"] == (0x8 if os.name == "nt" else 0)
    assert state["console_isolation"]["detached_opt_in"] is True

    captured = {}
    monkeypatch.setattr(cs, "run_supervisor", lambda _root, **kw: captured.update(kw) or 0)
    args = cli.build_parser().parse_args(["--coord-root", str(root),
                                          "coord-supervisor", "--detached-process"])
    assert args.func(args) == 0
    assert captured["console_isolation"] == "detached"
    args_default = cli.build_parser().parse_args(["--coord-root", str(root), "coord-supervisor"])
    assert args_default.func(args_default) == 0
    assert captured["console_isolation"] == "new_process_group"


# --------------------------------------------------------------------------- #
# T8: read-only discipline (no kill verbs in attribution module)
# --------------------------------------------------------------------------- #
def test_identity_module_has_no_termination_verbs():
    source = Path(ident.__file__).read_text(encoding="utf-8")
    for forbidden in (".kill(", "terminate(", "taskkill", "os.kill",
                      "GenerateConsoleCtrlEvent", "TerminateProcess"):
        assert forbidden not in source
