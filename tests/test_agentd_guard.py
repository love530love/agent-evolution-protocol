"""The guard decides one thing: revive agentd or leave it alone.

Every branch is driven from files and one injected launcher, so no test needs a
real socket or a real child process.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from agent_evolution_protocol.coordination import agentd_guard


def _iso(seconds_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _beat(root: Path, *, age: float, status: str = "SERVING") -> None:
    target = root / "agentd" / "heartbeat.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"schema": "aep-agentd-heartbeat-v1", "status": status,
                                  "at": _iso(age)}), encoding="utf-8")


def _restarts(root: Path, count: int, *, age: float = 0.0) -> None:
    target = root / "agentd" / "restarts.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).timestamp() - age
    target.write_text("".join(
        json.dumps({"at": stamp, "pid": 1000 + index, "run": f"r{index}"}) + "\n"
        for index in range(count)), encoding="utf-8")


class _Process:
    pid = 4242


def test_disabled_guard_touches_nothing(tmp_path):
    spawn = _Exploding()
    with patch.object(agentd_guard, "_port_open", return_value=False):
        state = agentd_guard.ensure(tmp_path, spawn=spawn, enabled=False)
    assert state["status"] == "DISABLED"
    assert spawn.calls == 0
    assert not (tmp_path / "agentd" / "restarts.jsonl").exists()


def test_a_fresh_heartbeat_means_alive_without_spawning(tmp_path):
    _beat(tmp_path, age=5)
    spawn = _Exploding()
    with patch.object(agentd_guard, "_port_open", return_value=True):
        state = agentd_guard.ensure(tmp_path, spawn=spawn)
    assert state["status"] == "ALIVE"
    assert state["fresh"] is True
    assert spawn.calls == 0


def test_an_expired_heartbeat_with_a_listening_port_is_external(tmp_path):
    _beat(tmp_path, age=agentd_guard.STALE_AFTER + 60)
    spawn = _Exploding()
    with patch.object(agentd_guard, "_port_open", return_value=True):
        state = agentd_guard.ensure(tmp_path, spawn=spawn)
    assert state["status"] == "EXTERNAL_ALIVE"
    assert spawn.calls == 0


def test_a_recent_heartbeat_without_a_listening_port_is_a_corpse(tmp_path):
    # A killed process leaves a recent beat behind; the port is what proves life.
    _beat(tmp_path, age=5)
    with patch.object(agentd_guard, "_port_open", return_value=False):
        state = agentd_guard.ensure(tmp_path, spawn=lambda root: _Process())
    assert state["status"] == "STARTED"


def test_a_just_started_service_gets_one_tick_to_bind(tmp_path):
    _restarts(tmp_path, 1, age=3)
    spawn = _Exploding()
    with patch.object(agentd_guard, "_port_open", return_value=False):
        state = agentd_guard.ensure(tmp_path, spawn=spawn)
    assert state["status"] == "STARTING"
    assert state["restart_age_seconds"] < agentd_guard.GRACE_SECONDS
    assert spawn.calls == 0


def test_a_stopped_heartbeat_is_not_fresh_even_when_recent(tmp_path):
    _beat(tmp_path, age=1, status="STOPPED")
    with patch.object(agentd_guard, "_port_open", return_value=False):
        state = agentd_guard.status(tmp_path)
    assert state["fresh"] is False


def test_a_missing_service_is_started_and_recorded(tmp_path):
    with patch.object(agentd_guard, "_port_open", return_value=False):
        state = agentd_guard.ensure(tmp_path, spawn=lambda root: _Process())
    assert state["status"] == "STARTED"
    assert state["pid"] == _Process.pid
    rows = [json.loads(line) for line
            in (tmp_path / "agentd" / "restarts.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["pid"] == _Process.pid


def test_the_restart_budget_stops_a_crash_loop(tmp_path):
    _restarts(tmp_path, agentd_guard.BUDGET)
    spawn = _Exploding()
    with patch.object(agentd_guard, "_port_open", return_value=False):
        state = agentd_guard.ensure(tmp_path, spawn=spawn)
    assert state["status"] == "BUDGET_EXHAUSTED"
    assert state["restarts_in_window"] == agentd_guard.BUDGET
    assert spawn.calls == 0


def test_restarts_outside_the_window_do_not_count(tmp_path):
    _restarts(tmp_path, agentd_guard.BUDGET, age=agentd_guard.WINDOW_SECONDS + 60)
    with patch.object(agentd_guard, "_port_open", return_value=False):
        state = agentd_guard.ensure(tmp_path, spawn=lambda root: _Process())
    assert state["status"] == "STARTED"


def test_a_launcher_failure_is_reported_not_raised(tmp_path):
    def broken(root):
        raise OSError("no interpreter")

    with patch.object(agentd_guard, "_port_open", return_value=False):
        state = agentd_guard.ensure(tmp_path, spawn=broken)
    assert state["status"] == "SPAWN_FAILED"
    assert "no interpreter" in state["error"]


class _Exploding:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, root):  # pragma: no cover - only reached on a bug
        self.calls += 1
        raise AssertionError("the guard must not spawn here")
