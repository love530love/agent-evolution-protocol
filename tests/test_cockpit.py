"""Zero-dependency local cockpit: read-only aggregates, token-guarded actions, global hold."""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    approvals, cockpit_server, live_channel, liveness_sentinel, policy_executor,
    wake_daemon,
)

TOKEN = "cockpit-test-token"


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _block(task: str) -> dict:
    return {
        "schema": policy_executor.CONFIRMATION_BLOCK_SCHEMA,
        "kind": "NEEDS_CONFIRMATION", "state": "SUSPENDED_AWAITING_HUMAN",
        "step_index": 0, "operation": "type", "reason": "multiline_type",
        "rule": "floor", "floor": True, "policy": "smart",
        "question": "Type this multiline text?", "allow_label": "Type",
        "task": task, "window": "Windows Terminal",
    }


def _suspend(root: Path, task: str, owner: str = "qoder") -> str:
    folder = root / "claims" / task
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "owner.json").write_text(json.dumps({
        "task": task, "agent": owner, "at": "2026-12-23T00:00:00+00:00",
        "paths": [], "expires_at": "2999-01-01T00:00:00+00:00",
    }), encoding="utf-8")
    record = policy_executor.suspend_confirmation(root, _block(task), task=task)
    return record["approval_id"]


def _snapshot(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


@contextmanager
def _server(root: Path, token: str = TOKEN):
    server = cockpit_server.create_server(
        root, host="127.0.0.1", port=0, token=token)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server, int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _request(port: int, method: str, path: str, *, token: str | None = None,
             body=None, raw_body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {}
    data = None
    if raw_body is not None:
        data = raw_body
        headers["Content-Type"] = "application/json"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["X-Cockpit-Token"] = token
    conn.request(method, path, body=data, headers=headers)
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response.status, payload


def _json(payload: bytes) -> dict:
    return json.loads(payload.decode("utf-8"))


def _run_cli(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


class TestCollectState:
    def test_aggregates_liveness_feed_tasks_claims_approvals_and_hold_read_only(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root, "T7", owner="qoder")
        liveness = {
            "schema": liveness_sentinel.SCHEMA,
            "agents": [
                {"agent": "qoder", "state": liveness_sentinel.ONLINE_IDLE,
                 "reason": "serving_heartbeat", "blocked": False, "commander": True,
                 "active_claims": ["T7"],
                 "process": {"pid": 4242, "alive": True, "window_title": "Chat"}},
                {"agent": "codex", "state": liveness_sentinel.QUOTA_EXHAUSTED,
                 "reason": "quota_exhausted:usage_limit", "blocked": False,
                 "commander": False, "active_claims": [],
                 "process": {"pid": 5151, "alive": True, "window_title": "Chat"}},
            ],
            "summary": {"online_idle": 1, "quota_exhausted": 1},
        }
        before = _snapshot(root)
        state = cockpit_server.collect_state(
            root, now="2026-12-23T01:00:00+00:00", liveness=liveness)
        assert _snapshot(root) == before
        assert state["schema"] == cockpit_server.STATE_SCHEMA
        assert state["at"] == "2026-12-23T01:00:00+00:00"
        assert state["coord_root"] == str(root)
        assert [row["agent"] for row in state["liveness"]["agents"]] == ["qoder", "codex"]
        assert state["summary"] == {
            "agents": 2, "online_idle": 1, "quota_exhausted": 1,
            "tasks": 1, "claims": 1, "pending_approvals": 1,
            "feed_events": len(state["feed"]["events"]), "held": False,
        }
        assert state["approval_count"] == 1
        assert state["approvals"][0]["id"] == ident
        assert state["approvals"][0]["question"] == "Type this multiline text?"
        assert state["tasks"][0]["task"] == "T7"
        assert state["tasks"][0]["phase"] == "blocked"
        assert state["claims"][0]["agent"] == "qoder"
        assert state["hold"]["held"] is False
        assert "roles" in state and "commander_pool" in state
        assert state["feed"]["counts"]["by_category"]["announcement"] >= 1

    def test_missing_root_yields_an_empty_but_valid_snapshot(self, tmp_path):
        root = tmp_path / "absent"
        state = cockpit_server.collect_state(root, liveness={"agents": [], "summary": {}})
        assert state["schema"] == cockpit_server.STATE_SCHEMA
        assert state["tasks"] == []
        assert state["claims"] == []
        assert state["approvals"] == []
        assert state["summary"]["agents"] == 0
        assert state["summary"]["pending_approvals"] == 0


class TestGlobalHold:
    def test_hold_and_resume_are_audited(self, tmp_path):
        root = _root(tmp_path)
        engaged = cockpit_server.set_hold(
            root, True, actor="human", reason="maintenance",
            now="2026-12-23T01:00:00+00:00")
        assert engaged["schema"] == cockpit_server.HOLD_SCHEMA
        assert engaged["held"] is True
        assert engaged["actor"] == "human"
        assert engaged["reason"] == "maintenance"
        assert cockpit_server.hold_path(root).is_file()
        assert cockpit_server.is_held(root) is True
        assert cockpit_server.read_hold(root)["held"] is True

        released = cockpit_server.set_hold(
            root, False, actor="human", reason="done",
            now="2026-12-23T01:05:00+00:00")
        assert released["held"] is False
        assert cockpit_server.is_held(root) is False

        audit_path = root / "cockpit" / "hold_audit.jsonl"
        lines = [json.loads(line) for line in
                 audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert [line["action"] for line in lines] == ["HOLD", "RESUME"]
        assert [line["reason"] for line in lines] == ["maintenance", "done"]
        assert all(line["schema"] == "aep-global-hold-audit-v1" for line in lines)

    def test_missing_hold_file_reads_as_not_held(self, tmp_path):
        root = _root(tmp_path)
        assert cockpit_server.read_hold(root) == {
            "schema": cockpit_server.HOLD_SCHEMA, "held": False,
            "actor": "", "reason": "", "at": ""}
        assert cockpit_server.is_held(root) is False


class TestCreateServer:
    def test_refuses_any_bind_address_other_than_loopback(self, tmp_path):
        root = _root(tmp_path)
        for host in ("0.0.0.0", "192.168.1.10", "localhost", ""):
            with pytest.raises(ValueError):
                cockpit_server.create_server(root, host=host, port=0)

    def test_render_page_embeds_the_token_as_a_js_string(self):
        page = cockpit_server.render_page('a"b')
        assert 'const TOKEN = "a\\"b";' in page
        assert "__COCKPIT_TOKEN__" not in page
        assert "AEP Cockpit" in page


class TestHttpApi:
    def test_index_and_health_and_read_only_state(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root, "T7")
        with _server(root) as (server, port):
            assert server.cockpit_token == TOKEN
            status, body = _request(port, "GET", "/")
            assert status == 200
            page = body.decode("utf-8")
            assert "AEP Cockpit" in page
            assert f'"{TOKEN}"' in page
            assert "http://" not in page and "https://" not in page
            assert "cdn" not in page.lower()

            before = _snapshot(root)
            status, body = _request(port, "GET", "/api/state")
            assert status == 200
            state = _json(body)
            assert state["schema"] == cockpit_server.STATE_SCHEMA
            assert [row["id"] for row in state["approvals"]] == [ident]
            assert _snapshot(root) == before

            status, body = _request(port, "GET", "/api/health")
            assert status == 200
            assert _json(body) == {"schema": cockpit_server.SCHEMA, "ok": True}

            status, body = _request(port, "GET", "/api/nope")
            assert status == 404
            assert _json(body)["error"] == "NOT_FOUND"

    def test_post_without_or_with_wrong_token_is_forbidden(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root, "T7")
        with _server(root) as (_, port):
            for token in (None, "wrong-token"):
                status, body = _request(port, "POST", "/api/hold",
                                        token=token, body={"actor": "human"})
                assert status == 403
                assert _json(body)["error"] == "FORBIDDEN"
            assert cockpit_server.is_held(root) is False
            assert not cockpit_server.hold_path(root).exists()

            status, body = _request(
                port, "POST", f"/api/approvals/{ident}/approve",
                token=None, body={"actor": "human"})
            assert status == 403
            assert approvals.status(root, ident)["status"] == approvals.AWAITING

    def test_approve_reject_and_conflict_transitions(self, tmp_path):
        root = _root(tmp_path)
        first = _suspend(root, "T1", owner="qoder")
        second = _suspend(root, "T2", owner="codex")
        with _server(root) as (_, port):
            status, body = _request(
                port, "POST", f"/api/approvals/{first}/approve", token=TOKEN,
                body={"actor": "human", "note": "looks safe"})
            assert status == 200
            result = _json(body)
            assert result["status"] == approvals.APPROVED
            assert result["task_state_phase"] == "in_progress"
            assert result["resume_hint"]["approval_id"] == first
            decision = root / "approvals" / "decided" / f"{first}.json"
            assert decision.is_file()
            assert json.loads(decision.read_text(encoding="utf-8"))["actor"] == "human"

            status, body = _request(
                port, "POST", f"/api/approvals/{first}/approve", token=TOKEN,
                body={"actor": "human"})
            assert status == 409
            assert _json(body)["error"] == "ALREADY_DECIDED"

            status, body = _request(
                port, "POST", f"/api/approvals/{second}/reject", token=TOKEN,
                body={"actor": "human", "note": "too risky"})
            assert status == 200
            assert _json(body)["status"] == approvals.REJECTED
            task_state = json.loads(
                (root / "task_states" / "T2.json").read_text(encoding="utf-8"))
            assert task_state["phase"] == "blocked"
            assert task_state["blocked_reason"] == "APPROVAL_REJECTED:too risky"

            status, body = _request(
                port, "POST", "/api/approvals/unknown-id-999/approve", token=TOKEN,
                body={"actor": "human"})
            assert status == 400
            assert _json(body)["error"] == "APPROVAL_ERROR"

            status, body = _request(
                port, "POST", f"/api/approvals/{second}/frobnicate", token=TOKEN,
                body={"actor": "human"})
            assert status == 404

            status, body = _request(port, "GET", "/api/state")
            assert _json(body)["approvals"] == []
            assert _json(body)["summary"]["pending_approvals"] == 0

    def test_hold_and_resume_over_http(self, tmp_path):
        root = _root(tmp_path)
        with _server(root) as (_, port):
            status, body = _request(
                port, "POST", "/api/hold", token=TOKEN,
                body={"actor": "human", "reason": "freeze the fleet"})
            assert status == 200
            assert _json(body)["held"] is True
            assert cockpit_server.is_held(root) is True
            status, body = _request(port, "GET", "/api/state")
            assert _json(body)["hold"]["held"] is True
            assert _json(body)["summary"]["held"] is True

            status, body = _request(
                port, "POST", "/api/resume", token=TOKEN,
                body={"actor": "human", "reason": "continue"})
            assert status == 200
            assert _json(body)["held"] is False
            assert cockpit_server.is_held(root) is False
            audit = (root / "cockpit" / "hold_audit.jsonl").read_text(encoding="utf-8")
            assert audit.count("\n") == 2

    def test_malformed_body_returns_400(self, tmp_path):
        root = _root(tmp_path)
        with _server(root) as (_, port):
            status, body = _request(
                port, "POST", "/api/hold", token=TOKEN, raw_body=b"not-json")
            assert status == 400
            assert _json(body)["error"] == "BAD_REQUEST"
            assert cockpit_server.is_held(root) is False


class TestWatchHonoursGlobalHold:
    def test_held_breaker_skips_every_wake_and_writes_no_state(self, tmp_path):
        root = _root(tmp_path)
        live_channel.heartbeat(root, "qoder", state="serving", ttl_s=3600.0, pid=4242)
        from agent_evolution_protocol.coordination import conversation_journal

        conversation_journal.append_event(
            root, room="agent-legion", actor="user", source="user", kind="message",
            text="please continue")
        cockpit_server.set_hold(root, True, actor="human", reason="freeze")
        calls = []

        def route(root, **kwargs):
            calls.append(kwargs)
            return {"status": "DELIVERED"}

        probe = lambda root, workspace=None, now=None: {
            "agents": [{"agent": "qoder", "state": liveness_sentinel.ONLINE_IDLE,
                        "blocked": False}]}
        summary = wake_daemon.watch_pass(
            root, now=1_800_000_000.0, probe=probe, route_fn=route)
        assert summary["held"] is True
        assert summary["woken"] == 0
        assert summary["blocked"] == 0
        assert summary["skipped"] == 1
        assert summary["results"] == [
            {"agent": "qoder", "action": "skipped", "reason": "global-hold"}]
        assert calls == []
        assert not wake_daemon.state_path(root).exists()

        cockpit_server.set_hold(root, False, actor="human", reason="resume")
        summary = wake_daemon.watch_pass(
            root, now=1_800_000_000.0, probe=probe, route_fn=route)
        assert "held" not in summary
        assert summary["woken"] == 1
        assert len(calls) == 1


class TestCockpitCli:
    def test_state_only_prints_one_read_only_snapshot(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root, "T7")
        before = _snapshot(root)
        code, output = _run_cli([
            "--coord-root", str(root), "coord-cockpit", "--state-only",
            "--workspace", str(tmp_path)])
        assert code == 0
        assert _snapshot(root) == before
        state = json.loads(output)
        assert state["schema"] == cockpit_server.STATE_SCHEMA
        assert [row["id"] for row in state["approvals"]] == [ident]

    def test_serve_prints_the_listening_line_and_closes_the_server(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        events = {"closed": False, "poll": None}

        class _FakeServer:
            server_address = ("127.0.0.1", 9999)
            cockpit_token = "fixed-token"

            def serve_forever(self, poll_interval=0.5):
                events["poll"] = poll_interval
                raise KeyboardInterrupt

            def server_close(self):
                events["closed"] = True

        monkeypatch.setattr(cockpit_server, "create_server",
                            lambda *args, **kwargs: _FakeServer())
        stream = io.StringIO()
        code = cockpit_server.serve(root, stream=stream)
        assert code == 0
        assert events["closed"] is True
        assert events["poll"] == 0.2
        lines = [json.loads(line) for line in stream.getvalue().splitlines() if line]
        assert lines[0]["status"] == "LISTENING"
        assert lines[0]["url"] == "http://127.0.0.1:9999/"
        assert lines[0]["token"] == "fixed-token"
        assert lines[0]["host"] == "127.0.0.1"
