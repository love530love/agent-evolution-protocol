"""Event-driven wake watcher: shared feed, cooldown, backoff, 3-failure failover."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import threading
import time

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    conversation_journal, live_channel, liveness_sentinel, wake_daemon,
)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _presence(root: Path, agent: str, *, state: str = "serving", pid: int = 4242) -> None:
    live_channel.heartbeat(root, agent, state=state, ttl_s=3600.0, pid=pid)


def _user_event(root: Path, text: str = "please continue") -> dict:
    return conversation_journal.append_event(
        root, room="agent-legion", actor="user", source="user", kind="message", text=text)


def _claim(root: Path, task: str, agent: str) -> None:
    folder = root / "claims" / task
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "owner.json").write_text(json.dumps({
        "task": task, "agent": agent, "at": "2026-12-20T00:00:00+00:00",
        "paths": [], "expires_at": "2999-01-01T00:00:00+00:00",
    }), encoding="utf-8")


def _alive(pid):
    return True


def _no_title(pid):
    return None


def _run_cli(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


class TestSingleInstanceAndFingerprint:
    def test_single_instance_lock_refuses_a_second_holder(self, tmp_path):
        path = tmp_path / "wake_daemon.lock"
        first = wake_daemon.SingleInstanceLock(path)
        assert first.acquire() is True
        second = wake_daemon.SingleInstanceLock(path)
        assert second.acquire() is False
        first.release()
        assert second.acquire() is True
        second.release()
        assert second.acquired is False

    def test_feed_fingerprint_changes_when_a_journal_event_is_written(self, tmp_path):
        root = _root(tmp_path)
        before = wake_daemon.feed_fingerprint(root)
        _user_event(root, "new instruction")
        after = wake_daemon.feed_fingerprint(root)
        assert before != after

    def test_fingerprint_changes_when_a_room_file_grows(self, tmp_path):
        root = _root(tmp_path)
        rooms = root / "live" / "rooms"
        rooms.mkdir(parents=True)
        room = rooms / "agent-legion.jsonl"
        room.write_text("", encoding="utf-8")
        before = wake_daemon.feed_fingerprint(root)
        room.write_text('{"seq":1,"text":"hello"}\n', encoding="utf-8")
        after = wake_daemon.feed_fingerprint(root)
        assert before != after

    def test_wait_for_change_returns_true_on_change_and_false_on_timeout(self):
        stop = threading.Event()
        values = iter(["a", "b"])
        assert wake_daemon._wait_for_change(
            Path("."), "a", timeout=1.0, stop_event=stop,
            fingerprint_fn=lambda root: next(values)) is True
        assert wake_daemon._wait_for_change(
            Path("."), "a", timeout=0.05, stop_event=threading.Event(),
            poll_interval=0.01, fingerprint_fn=lambda root: "a") is False


class TestWatchPass:
    def test_wakes_idle_agents_then_honours_cooldown_and_handled_events(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _presence(root, "codex")
        event = _user_event(root, "please pick up T1")
        calls = []

        def route(root, *, agent, text, event_id, workspace=None):
            calls.append((agent, event_id, text))
            return {"status": "DELIVERED", "event_id": event_id}

        base = time.time()
        kwargs = dict(route_fn=route, process_alive=_alive, window_title=_no_title)
        summary = wake_daemon.watch_pass(root, now=base, **kwargs)
        assert summary["schema"] == "aep-wake-watch-v1"
        assert summary["woken"] == 2
        assert sorted(call[0] for call in calls) == ["codex", "qoder"]
        assert all(event["id"] in call[1] for call in calls)
        state = wake_daemon.load_state(root)
        assert event["id"] in state["agents"]["qoder"]["handled"]
        assert state["agents"]["qoder"]["cooldown_until"] == base + wake_daemon.COOLDOWN_SECONDS

        calls.clear()
        cooled = wake_daemon.watch_pass(root, now=base + 1, **kwargs)
        assert cooled["woken"] == 0
        assert cooled["skipped"] == 2
        assert calls == []

        handled = wake_daemon.watch_pass(root, now=base + 31, **kwargs)
        assert handled["woken"] == 0
        assert calls == []

        _user_event(root, "second instruction")
        again = wake_daemon.watch_pass(root, now=base + 32, **kwargs)
        assert again["woken"] == 2
        assert len(calls) == 2

    def test_busy_and_offline_agents_are_not_woken(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder", state="working")
        _presence(root, "codex")
        (root / "sessions").mkdir()
        (root / "sessions" / "offline.json").write_text("{}", encoding="utf-8")
        _user_event(root, "instruction")
        calls = []
        summary = wake_daemon.watch_pass(
            root, now=time.time(),
            route_fn=lambda root, *, agent, text, event_id, workspace=None: (
                calls.append(agent) or {"status": "DELIVERED", "event_id": event_id}),
            process_alive=_alive, window_title=_no_title)
        assert calls == ["codex"]
        assert summary["woken"] == 1

    def test_assistant_reply_does_not_wake(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        conversation_journal.append_event(
            root, room="agent-legion", actor="assistant", source="assistant",
            kind="message", text="just a reply")
        calls = []
        summary = wake_daemon.watch_pass(
            root, now=time.time(),
            route_fn=lambda *a, **k: calls.append(1) or {"status": "DELIVERED"},
            process_alive=_alive, window_title=_no_title)
        assert summary["woken"] == 0
        assert calls == []

    def test_announcement_wakes_idle_agent(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        conversation_journal.append_event(
            root, room="agent-legion", actor="system", source="system",
            kind="message", text="shared announcement")
        calls = []
        wake_daemon.watch_pass(
            root, now=time.time(),
            route_fn=lambda root, *, agent, text, event_id, workspace=None: (
                calls.append(text) or {"status": "ACKNOWLEDGED", "event_id": event_id}),
            process_alive=_alive, window_title=_no_title)
        assert len(calls) == 1
        assert "announcement" in calls[0]

    def test_catfish_challenge_wakes_only_its_target(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _presence(root, "codex")
        folder = root / "legion" / "challenges"
        folder.mkdir(parents=True)
        (folder / "c1.json").write_text(json.dumps({
            "id": "c1", "kind": "catfish_challenge", "target": "codex",
            "reason": "prove the alternative with a cheap test",
            "at": "2026-12-20T00:00:00+00:00",
        }), encoding="utf-8")
        calls = []
        wake_daemon.watch_pass(
            root, now=time.time(),
            route_fn=lambda root, *, agent, text, event_id, workspace=None: (
                calls.append((agent, text)) or {"status": "DELIVERED", "event_id": event_id}),
            process_alive=_alive, window_title=_no_title)
        assert [call[0] for call in calls] == ["codex"]
        assert "catfish_challenge" in calls[0][1]

    def test_dry_run_does_not_route_or_write_state(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _user_event(root, "instruction")
        calls = []
        summary = wake_daemon.watch_pass(
            root, now=time.time(), dry_run=True,
            route_fn=lambda *a, **k: calls.append(1) or {"status": "DELIVERED"},
            process_alive=_alive, window_title=_no_title)
        assert summary["dry_run"] is True
        assert any(row["action"] == "dry-run" for row in summary["results"])
        assert calls == []
        assert not wake_daemon.state_path(root).exists()

    def test_three_failures_backoff_block_and_failover(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _presence(root, "codex")
        _claim(root, "T1", "qoder")
        _user_event(root, "do T1")
        calls = []

        def route(root, *, agent, text, event_id, workspace=None):
            calls.append(agent)
            if agent == "qoder":
                return {"status": "FAILED", "event_id": event_id}
            return {"status": "DELIVERED", "event_id": event_id}

        base = time.time()
        kwargs = dict(route_fn=route, process_alive=_alive, window_title=_no_title)

        first = wake_daemon.watch_pass(root, now=base, **kwargs)
        state = wake_daemon.load_state(root)
        assert state["agents"]["qoder"]["failures"] == 1
        assert state["agents"]["qoder"]["next_attempt_at"] == base + 30
        assert (root / "claims" / "T1" / "owner.json").is_file()
        assert any(row["agent"] == "qoder" and row["action"] == "wake-failed"
                   for row in first["results"])

        backed_off = wake_daemon.watch_pass(root, now=base + 1, **kwargs)
        assert any(row["agent"] == "qoder" and row["reason"] == "backoff"
                   for row in backed_off["results"])
        assert wake_daemon.load_state(root)["agents"]["qoder"]["failures"] == 1

        wake_daemon.watch_pass(root, now=base + 30, **kwargs)
        state = wake_daemon.load_state(root)
        assert state["agents"]["qoder"]["failures"] == 2
        assert state["agents"]["qoder"]["next_attempt_at"] == base + 30 + 60
        assert (root / "claims" / "T1" / "owner.json").is_file()

        third = wake_daemon.watch_pass(root, now=base + 90, **kwargs)
        state = wake_daemon.load_state(root)
        assert state["agents"]["qoder"]["blocked"] is True
        assert state["agents"]["qoder"]["failures"] == 3
        assert not (root / "claims" / "T1").exists()
        blocked = next(row for row in third["results"]
                       if row["agent"] == "qoder" and row["action"] == "blocked")
        assert blocked["failover"]["status"] == "FAILED_OVER"
        assert blocked["failover"]["released_tasks"] == ["T1"]
        assert blocked["failover"]["candidate"]["agent"] == "codex"
        audit = liveness_sentinel.read_audit(root)
        assert any(row["agent"] == "qoder" and row["reason"] == "wake_failed_3x"
                   for row in audit)
        assert (root / "liveness" / "blocked" / "qoder.json").is_file()

        calls.clear()
        wake_daemon.watch_pass(root, now=base + 200, **kwargs)
        assert "qoder" not in calls

    def test_handled_events_are_not_returned_again(self, tmp_path):
        root = _root(tmp_path)
        event = _user_event(root, "instruction")
        assert wake_daemon.high_priority_events(root, "qoder")[0]["id"] == event["id"]
        assert wake_daemon.high_priority_events(
            root, "qoder", state_row={"handled": [event["id"]]}) == []


class TestRunWatch:
    def test_run_watch_once_prints_summary_and_releases_lock(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        workspace = tmp_path / "ws"
        workspace.mkdir()
        buffer = io.StringIO()
        code = wake_daemon.run_watch(root, once=True, dry_run=True,
                                     workspace=str(workspace), stream=buffer)
        assert code == 0
        payload = json.loads(buffer.getvalue().strip().splitlines()[-1])
        assert payload["status"] == "WATCHED"
        assert payload["schema"] == "aep-wake-watch-v1"
        lock = wake_daemon.SingleInstanceLock(root / wake_daemon.DAEMON_LOCK_NAME)
        assert lock.acquire() is True
        lock.release()

    def test_second_instance_exits_with_already_running(self, tmp_path):
        root = _root(tmp_path)
        workspace = tmp_path / "ws"
        workspace.mkdir()
        holder = wake_daemon.SingleInstanceLock(root / wake_daemon.DAEMON_LOCK_NAME)
        assert holder.acquire() is True
        buffer = io.StringIO()
        code = wake_daemon.run_watch(root, once=True, dry_run=True,
                                     workspace=str(workspace), stream=buffer)
        holder.release()
        assert code == wake_daemon.EXIT_ALREADY_RUNNING
        assert json.loads(buffer.getvalue())["status"] == "ALREADY_RUNNING"

    def test_run_watch_exits_gracefully_when_stop_event_is_set(self, tmp_path):
        root = _root(tmp_path)
        workspace = tmp_path / "ws"
        workspace.mkdir()
        stop = threading.Event()
        stop.set()
        code = wake_daemon.run_watch(root, once=False, dry_run=True,
                                     workspace=str(workspace), stop_event=stop,
                                     stream=io.StringIO(), interval=0.01)
        assert code == 0
        lock = wake_daemon.SingleInstanceLock(root / wake_daemon.DAEMON_LOCK_NAME)
        assert lock.acquire() is True
        lock.release()

    def test_coord_watch_once_dry_run_cli(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        workspace = tmp_path / "ws"
        workspace.mkdir()
        code, out = _run_cli(["--coord-root", str(root), "coord-watch", "--workspace",
                              str(workspace), "--once", "--dry-run"])
        assert code == 0
        payload = json.loads(out.strip().splitlines()[-1])
        assert payload["status"] == "WATCHED"
        assert payload["dry_run"] is True
