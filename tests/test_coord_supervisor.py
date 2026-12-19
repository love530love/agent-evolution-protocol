"""One-process watchdog: single-instance lock, crash self-healing, cascade shutdown, status."""
from __future__ import annotations

import contextlib
import io
import json
import threading
import time
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import coord_supervisor, wake_daemon


class FakeProc:
    """Minimal Popen stand-in: exit code, terminate/wait/kill bookkeeping."""

    def __init__(self, pid: int, *, code: int | None = None, ignore_terminate: bool = False):
        self.pid = pid
        self.code = code
        self.ignore_terminate = ignore_terminate
        self.terminated = False
        self.killed = False
        self.wait_timeouts: list[float | None] = []

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        if self.code is None and not self.ignore_terminate:
            self.code = 0

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if self.code is None:
            raise coord_supervisor.subprocess.TimeoutExpired("fake", timeout)
        return self.code

    def kill(self):
        self.killed = True
        self.code = -9


class FakePopen:
    """Records every spawned argv and hands out scripted processes."""

    def __init__(self, procs: list[FakeProc] | None = None):
        self.calls: list[tuple[list[str], dict]] = []
        self.procs = list(procs or [])
        self.spawned: list[FakeProc] = []
        self._next_pid = 4000

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        if self.procs:
            proc = self.procs.pop(0)
        else:
            self._next_pid += 1
            proc = FakeProc(self._next_pid, code=None)
        self.spawned.append(proc)
        return proc


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _run_cli(argv: list[str]):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _audit_events(root: Path, name: str) -> list[dict]:
    return [row for row in coord_supervisor.read_audit(root, limit=500)
            if row.get("event") == name]


class TestBuildCommands:
    def test_default_three_component_argv(self, tmp_path):
        root = _root(tmp_path)
        workspace = tmp_path / "ws"
        workspace.mkdir()
        commands = coord_supervisor.build_commands(
            root, workspace=workspace, interval=1.5, port=8799, token="tok",
            threshold=4, evolution_apply=True, python="PY")
        assert set(commands) == {"wake", "evolution", "cockpit"}
        prefix = ["PY", "-m", "agent_evolution_protocol", "--coord-root", str(root.resolve())]
        assert commands["wake"][: len(prefix)] == prefix
        assert commands["wake"][len(prefix):] == [
            "coord-watch", "--workspace", str(workspace.resolve()), "--interval", "1.5"]
        assert "coord-evolution-loop" in commands["evolution"]
        assert "--watch" in commands["evolution"]
        assert "--apply" in commands["evolution"]
        assert "--threshold" in commands["evolution"]
        assert commands["evolution"][commands["evolution"].index("--threshold") + 1] == "4"
        assert "coord-cockpit" in commands["cockpit"]
        assert commands["cockpit"][commands["cockpit"].index("--port") + 1] == "8799"
        assert commands["cockpit"][commands["cockpit"].index("--token") + 1] == "tok"
        assert commands["cockpit"][commands["cockpit"].index("--host") + 1] == "127.0.0.1"

    def test_disabled_components_are_omitted(self, tmp_path):
        root = _root(tmp_path)
        commands = coord_supervisor.build_commands(
            root, workspace=tmp_path, enable_cockpit=False, enable_evolution=False)
        assert set(commands) == {"wake"}
        commands = coord_supervisor.build_commands(root, workspace=tmp_path, enable_cockpit=False)
        assert set(commands) == {"wake", "evolution"}
        commands = coord_supervisor.build_commands(root, workspace=tmp_path, enable_evolution=False)
        assert set(commands) == {"wake", "cockpit"}
        assert "--token" not in commands["cockpit"]


class TestSingleInstance:
    def test_second_instance_exits_3_without_spawning(self, tmp_path):
        root = _root(tmp_path)
        lock = wake_daemon.SingleInstanceLock(coord_supervisor.lock_path(root))
        assert lock.acquire() is True
        popen = FakePopen()
        stream = io.StringIO()
        try:
            supervisor = coord_supervisor.Supervisor(
                root, workspace=tmp_path, max_cycles=1,
                popen_factory=popen, stream=stream)
            code = supervisor.run()
        finally:
            lock.release()
        assert code == coord_supervisor.EXIT_ALREADY_RUNNING
        payload = json.loads(stream.getvalue())
        assert payload["schema"] == coord_supervisor.SCHEMA
        assert payload["status"] == "ALREADY_RUNNING"
        assert popen.calls == []
        assert not coord_supervisor.state_path(root).exists()

    def test_lock_is_released_after_shutdown(self, tmp_path):
        root = _root(tmp_path)
        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, max_cycles=1, enable_cockpit=False,
            enable_evolution=False, popen_factory=FakePopen(), stream=io.StringIO())
        assert supervisor.run() == 0
        lock = wake_daemon.SingleInstanceLock(coord_supervisor.lock_path(root))
        assert lock.acquire() is True
        lock.release()


class TestLifecycle:
    def test_starts_all_components_writes_state_and_audit(self, tmp_path):
        root = _root(tmp_path)
        popen = FakePopen()
        stream = io.StringIO()
        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, max_cycles=1, token="fixed-token",
            popen_factory=popen, stream=stream)
        assert supervisor.run() == 0
        assert len(popen.calls) == 3
        subcommands = [cmd[5] for cmd, _ in popen.calls]
        assert subcommands == ["coord-watch", "coord-evolution-loop", "coord-cockpit"]
        for _cmd, kwargs in popen.calls:
            assert kwargs["stdin"] == coord_supervisor.subprocess.DEVNULL
            assert kwargs["stderr"] == coord_supervisor.subprocess.STDOUT
            assert kwargs["env"] is not None
        events = [row["event"] for row in coord_supervisor.read_audit(root, limit=100)]
        assert events[0] == "supervisor_started"
        assert events.count("component_started") == 3
        assert events.count("component_stopping") == 3
        assert events.count("component_stopped") == 3
        assert events[-1] == "supervisor_stopped"
        state = coord_supervisor.read_state(root)
        assert state["schema"] == coord_supervisor.STATE_SCHEMA
        assert state["supervisor"]["status"] == "stopped"
        assert state["supervisor"]["stop_reason"] == "max-cycles"
        assert state["cockpit"]["token"] == "fixed-token"
        assert state["cockpit"]["port"] == 8765
        assert state["cockpit"]["url"] == "http://127.0.0.1:8765/"
        for name in coord_supervisor.COMPONENTS:
            row = state["components"][name]
            assert row["enabled"] is True
            assert row["status"] == "stopped"
            assert row["pid"] is None
            assert row["restarts"] == 0
            assert coord_supervisor.log_path(root, name).is_file()
        assert not coord_supervisor.stop_path(root).exists()

    def test_no_cockpit_and_no_evolution_disable_components(self, tmp_path):
        root = _root(tmp_path)
        popen = FakePopen()
        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, max_cycles=1,
            enable_cockpit=False, enable_evolution=False,
            popen_factory=popen, stream=io.StringIO())
        assert supervisor.run() == 0
        assert len(popen.calls) == 1
        assert popen.calls[0][0][5] == "coord-watch"
        state = coord_supervisor.read_state(root)
        assert state["components"]["wake"]["enabled"] is True
        assert state["components"]["evolution"]["status"] == "disabled"
        assert state["components"]["cockpit"]["status"] == "disabled"
        assert state["cockpit"]["enabled"] is False
        started = _audit_events(root, "component_started")
        assert [row["component"] for row in started] == ["wake"]

    def test_spawn_failure_is_recorded_as_crash(self, tmp_path):
        root = _root(tmp_path)

        def broken(cmd, **kwargs):
            raise OSError("no such executable")

        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, max_cycles=1, enable_cockpit=False,
            enable_evolution=False, popen_factory=broken, stream=io.StringIO())
        assert supervisor.run() == 0
        exited = _audit_events(root, "component_exited")
        assert len(exited) == 1
        assert exited[0]["component"] == "wake"
        assert exited[0]["error"] == "spawn_failed:OSError"
        assert exited[0]["failures"] == 1
        state = coord_supervisor.read_state(root)
        assert state["components"]["wake"]["failures"] == 1
        assert state["components"]["wake"]["last_error"] == "spawn_failed:OSError"


class TestCrashSelfHealing:
    def test_crashed_child_is_restarted_after_backoff(self, tmp_path):
        root = _root(tmp_path)
        crashing = FakeProc(4001, code=1)
        healthy = FakeProc(4002, code=None)
        popen = FakePopen([crashing, healthy])
        now = [1000.0]
        sleeps: list[float] = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, max_cycles=5, poll_seconds=1.0,
            backoff_base=1.0, backoff_max=30.0, healthy_seconds=60.0,
            enable_cockpit=False, enable_evolution=False,
            popen_factory=popen, clock=lambda: now[0], sleep=fake_sleep,
            stream=io.StringIO())
        assert supervisor.run() == 0
        assert len(popen.calls) == 2
        exited = _audit_events(root, "component_exited")
        assert len(exited) == 1
        assert exited[0]["exit_code"] == 1
        assert exited[0]["failures"] == 1
        assert exited[0]["backoff_seconds"] == 1.0
        assert exited[0]["next_restart_at"].startswith("1970-01-01T00:16:42")
        started = _audit_events(root, "component_started")
        assert [row["restart"] for row in started] == [False, True]
        state = coord_supervisor.read_state(root)
        wake = state["components"]["wake"]
        assert wake["restarts"] == 1
        assert wake["failures"] == 1
        assert wake["last_exit_code"] == 1
        assert crashing.terminated is False  # already dead; only the healthy one is stopped
        assert healthy.terminated is True

    def test_failure_streak_escalates_and_resets_after_healthy_run(self, tmp_path):
        root = _root(tmp_path)
        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, enable_cockpit=False, enable_evolution=False,
            backoff_base=1.0, backoff_max=30.0, healthy_seconds=60.0,
            stream=io.StringIO())
        supervisor._prepare_state()
        supervisor._record_exit("wake", 1, 100.0, uptime=1.0)
        row = supervisor._state["components"]["wake"]
        assert row["failures"] == 1
        assert row["next_restart_at"].startswith("1970-01-01T00:01:41")
        supervisor._record_exit("wake", 1, 200.0, uptime=1.0)
        assert row["failures"] == 2
        assert row["next_restart_at"].startswith("1970-01-01T00:03:22")  # +2s
        supervisor._record_exit("wake", 1, 300.0, uptime=1.0)
        assert row["failures"] == 3
        assert row["next_restart_at"].startswith("1970-01-01T00:05:04")  # +4s
        # A child that ran at least healthy_seconds before dying resets the streak.
        supervisor._record_exit("wake", 1, 400.0, uptime=60.0)
        assert row["failures"] == 1
        assert row["next_restart_at"].startswith("1970-01-01T00:06:41")  # +1s
        # Backoff is capped.
        supervisor._record_exit("wake", 1, 500.0, uptime=0.1)
        supervisor._record_exit("wake", 1, 600.0, uptime=0.1)
        assert row["failures"] == 3
        supervisor._record_exit("wake", 1, 700.0, uptime=0.1)
        assert row["failures"] == 4
        supervisor._record_exit("wake", 1, 800.0, uptime=0.1)
        assert row["failures"] == 5
        supervisor._record_exit("wake", 1, 900.0, uptime=0.1)
        assert row["failures"] == 6  # 32s would exceed cap -> 30s
        assert row["next_restart_at"].startswith("1970-01-01T00:15:30")  # 900 + 30 = 930s

    def test_backoff_holds_restart_until_due(self, tmp_path):
        root = _root(tmp_path)
        popen = FakePopen([FakeProc(4001, code=2)])
        now = [2000.0]

        def fake_sleep(seconds):
            now[0] += seconds

        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, max_cycles=3, poll_seconds=0.25,
            backoff_base=10.0, enable_cockpit=False, enable_evolution=False,
            popen_factory=popen, clock=lambda: now[0], sleep=fake_sleep,
            stream=io.StringIO())
        assert supervisor.run() == 0
        # cycle1 start, cycle2 exit (backoff 10s), cycle3 still waiting -> no second start
        assert len(popen.calls) == 1
        state = coord_supervisor.read_state(root)
        assert state["components"]["wake"]["failures"] == 1
        assert state["components"]["wake"]["status"] == "stopped"  # after shutdown


class TestCascadeShutdown:
    def test_stop_marker_terminates_all_children(self, tmp_path):
        root = _root(tmp_path)
        popen = FakePopen()
        stream = io.StringIO()
        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, poll_seconds=0.01, grace_seconds=1.0,
            popen_factory=popen, stream=stream)
        result: dict = {}

        def runner():
            result["code"] = supervisor.run()

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if len(popen.calls) == 3 and coord_supervisor.state_path(root).is_file():
                break
            time.sleep(0.01)
        assert len(popen.calls) == 3
        marker = coord_supervisor.request_stop(root, actor="tester", reason="maintenance")
        assert marker["schema"] == coord_supervisor.STOP_SCHEMA
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert result["code"] == 0
        assert len(popen.spawned) == 3
        assert all(proc.terminated for proc in popen.spawned)
        assert all(not proc.killed for proc in popen.spawned)
        # every spawned child was terminated gracefully
        started = _audit_events(root, "component_started")
        stopped = _audit_events(root, "component_stopped")
        assert len(started) == 3 and len(stopped) == 3
        assert all(row["forced"] is False for row in stopped)
        consumed = _audit_events(root, "stop_marker_consumed")
        assert len(consumed) == 1
        assert consumed[0]["actor"] == "tester"
        assert consumed[0]["reason"] == "maintenance"
        state = coord_supervisor.read_state(root)
        assert state["supervisor"]["stop_reason"] == "stop-file"
        assert state["supervisor"]["status"] == "stopped"
        assert not coord_supervisor.stop_path(root).exists()
        assert _audit_events(root, "supervisor_stopped")[0]["reason"] == "stop-file"

    def test_child_ignoring_terminate_is_force_killed(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        stubborn = FakeProc(4100, code=None, ignore_terminate=True)
        popen = FakePopen([stubborn])
        calls: list[FakeProc] = []

        def fake_force_kill(proc):
            calls.append(proc)
            proc.kill()
            return True

        monkeypatch.setattr(coord_supervisor, "_force_kill", fake_force_kill)
        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, max_cycles=1, enable_cockpit=False,
            enable_evolution=False, grace_seconds=0.05, popen_factory=popen,
            stream=io.StringIO())
        assert supervisor.run() == 0
        assert calls == [stubborn]
        assert stubborn.terminated is True
        assert stubborn.killed is True
        stopped = _audit_events(root, "component_stopped")
        assert stopped[0]["component"] == "wake"
        assert stopped[0]["forced"] is True

    def test_stop_event_breaks_loop(self, tmp_path):
        root = _root(tmp_path)
        event = threading.Event()
        event.set()
        popen = FakePopen()
        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, stop_event=event,
            popen_factory=popen, stream=io.StringIO())
        assert supervisor.run() == 0
        assert popen.calls == []
        state = coord_supervisor.read_state(root)
        assert state["supervisor"]["stop_reason"] == "stop-event"


class TestStatusAndStop:
    def test_status_report_is_read_only_and_exposes_cockpit(self, tmp_path):
        root = _root(tmp_path)
        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, max_cycles=1, token="tok-123",
            popen_factory=FakePopen(), stream=io.StringIO())
        assert supervisor.run() == 0
        before = _snapshot(root)
        report = coord_supervisor.status_report(root)
        assert _snapshot(root) == before
        assert report["schema"] == coord_supervisor.SCHEMA
        assert report["coord_root"] == str(root)
        assert report["running"] is False
        assert report["supervisor"]["status"] == "stopped"
        # The recorded pid is this test process (alive), yet a stopped supervisor
        # is never reported as running: both status and pid liveness must agree.
        assert report["supervisor"]["pid_alive"] is True
        assert set(report["components"]) == set(coord_supervisor.COMPONENTS)
        for row in report["components"].values():
            assert "alive" in row
        assert report["cockpit"]["url"] == "http://127.0.0.1:8765/"
        assert report["cockpit"]["token"] == "tok-123"
        assert "X-Cockpit-Token" in report["cockpit"]["token_hint"]
        assert isinstance(report["audit_tail"], list) and report["audit_tail"]
        text = coord_supervisor.render_status(report)
        assert "STOPPED" in text
        assert "cockpit: http://127.0.0.1:8765/" in text
        assert "tok-123" in text
        assert "X-Cockpit-Token" in text

    def test_status_report_running_uses_live_pid_check(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        state = coord_supervisor.read_state(root)
        state["supervisor"].update({"pid": 4321, "status": "running"})
        state["components"]["wake"].update({"pid": 4322, "status": "running"})
        state["cockpit"].update({"enabled": True, "port": 9001, "url": ""})
        coord_supervisor._atomic_write(coord_supervisor.state_path(root), state)
        monkeypatch.setattr(coord_supervisor, "_pid_alive", lambda pid: pid in (4321, 4322))
        report = coord_supervisor.status_report(root)
        assert report["running"] is True
        assert report["supervisor"]["pid_alive"] is True
        assert report["components"]["wake"]["alive"] is True
        assert report["components"]["cockpit"]["alive"] is None
        assert report["cockpit"]["url"] == "http://127.0.0.1:9001/"

    def test_stop_request_and_clear(self, tmp_path):
        root = _root(tmp_path)
        assert coord_supervisor.stop_requested(root) is None
        record = coord_supervisor.request_stop(root, actor="human", reason="maintenance",
                                              now="2026-12-24T00:00:00+00:00")
        assert record == {
            "schema": coord_supervisor.STOP_SCHEMA, "actor": "human",
            "reason": "maintenance", "at": "2026-12-24T00:00:00+00:00"}
        assert coord_supervisor.stop_requested(root) == record
        assert coord_supervisor.clear_stop(root) is True
        assert coord_supervisor.clear_stop(root) is False
        assert coord_supervisor.stop_requested(root) is None

    def test_audit_append_and_read_limit(self, tmp_path):
        root = _root(tmp_path)
        for index in range(4):
            coord_supervisor.append_audit(root, {"event": "probe", "index": index}, now=100.0 + index)
        rows = coord_supervisor.read_audit(root, limit=2)
        assert [row["index"] for row in rows] == [2, 3]
        assert all(row["schema"] == coord_supervisor.AUDIT_SCHEMA for row in rows)

    def test_cli_status_json_text_and_stop(self, tmp_path):
        root = _root(tmp_path)
        supervisor = coord_supervisor.Supervisor(
            root, workspace=tmp_path, max_cycles=1, token="cli-token",
            popen_factory=FakePopen(), stream=io.StringIO())
        assert supervisor.run() == 0
        code, output = _run_cli(["--coord-root", str(root), "coord-supervisor", "status", "--json"])
        assert code == 0
        payload = json.loads(output)
        assert payload["schema"] == coord_supervisor.SCHEMA
        assert payload["cockpit"]["token"] == "cli-token"
        code, text = _run_cli(["--coord-root", str(root), "coord-supervisor", "status"])
        assert code == 0
        assert "AEP coordinator supervisor: STOPPED" in text
        assert "cli-token" in text
        code, output = _run_cli(["--coord-root", str(root), "coord-supervisor", "stop",
                                 "--reason", "maintenance"])
        assert code == 0
        payload = json.loads(output)
        assert payload["status"] == "STOP_REQUESTED"
        assert payload["stop"]["schema"] == coord_supervisor.STOP_SCHEMA
        assert payload["stop"]["actor"] == "cli"
        assert payload["stop"]["reason"] == "maintenance"
        assert coord_supervisor.stop_requested(root)["reason"] == "maintenance"
