"""Real liveness probing and quota-exhausted failover (aep-liveness-v1)."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import time

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import live_channel, liveness_sentinel, shared_feed


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _presence(root: Path, agent: str, *, state: str = "serving", ttl: float = 30.0,
              pid: int = 4242) -> None:
    live_channel.heartbeat(root, agent, state=state, ttl_s=ttl, pid=pid)


def _claim(root: Path, task: str, agent: str, *,
           expires: str = "2999-01-01T00:00:00+00:00") -> None:
    folder = root / "claims" / task
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "owner.json").write_text(json.dumps({
        "task": task, "agent": agent, "at": "2026-12-20T00:00:00+00:00",
        "paths": ["src/a.py"], "expires_at": expires,
    }), encoding="utf-8")


def _run(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


def _alive(pid):
    return True


class TestProbeStates:
    def test_serving_heartbeat_with_live_process_is_online_idle(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        report = liveness_sentinel.probe(root, process_alive=_alive,
                                         window_title=lambda pid: "Qoder")
        row = report["agents"][0]
        assert report["schema"] == "aep-liveness-v1"
        assert report["read_only"] is True
        assert row["state"] == liveness_sentinel.ONLINE_IDLE
        assert row["reason"] == "serving_heartbeat"
        assert row["process"] == {"pid": 4242, "alive": True, "window_title": "Qoder"}
        assert row["available"] is True

    def test_working_heartbeat_is_busy_generating(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder", state="working")
        row = liveness_sentinel.probe(root, process_alive=_alive, agents=["qoder"])["agents"][0]
        assert row["state"] == liveness_sentinel.BUSY_GENERATING
        assert row["reason"] == "working_heartbeat"

    def test_expired_heartbeat_is_offline_stale(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder", ttl=1.0)
        row = liveness_sentinel.probe(root, now=time.time() + 60, process_alive=_alive,
                                      agents=["qoder"])["agents"][0]
        assert row["state"] == liveness_sentinel.OFFLINE_STALE
        assert row["reason"] == "heartbeat_expired"

    def test_dead_pid_with_fresh_heartbeat_is_offline_stale(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        row = liveness_sentinel.probe(root, process_alive=lambda pid: False,
                                      agents=["qoder"])["agents"][0]
        assert row["state"] == liveness_sentinel.OFFLINE_STALE
        assert row["reason"] == "process_gone"
        assert row["process"]["alive"] is False

    def test_missing_presence_is_offline_stale(self, tmp_path):
        root = _root(tmp_path)
        (root / "sessions").mkdir()
        (root / "sessions" / "qoder.json").write_text("{}", encoding="utf-8")
        row = liveness_sentinel.probe(root, process_alive=_alive)["agents"][0]
        assert row["state"] == liveness_sentinel.OFFLINE_STALE
        assert row["reason"] == "no_live_presence"

    def test_quota_record_wins_over_serving_heartbeat(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        quota_dir = root / "liveness" / "quota"
        quota_dir.mkdir(parents=True)
        future = time.time() + 100
        (quota_dir / "qoder.json").write_text(json.dumps({
            "agent": "qoder", "state": "exhausted", "reason": "quota_exhausted",
            "at": liveness_sentinel._iso(future),
        }), encoding="utf-8")
        row = liveness_sentinel.probe(root, process_alive=_alive, agents=["qoder"])["agents"][0]
        assert row["state"] == liveness_sentinel.QUOTA_EXHAUSTED

    def test_ledger_quota_signal_is_read_without_creating_lock_file(self, tmp_path):
        workspace = tmp_path / "ws"
        (workspace / "runtime").mkdir(parents=True)
        (workspace / "runtime" / "events.jsonl").write_text(json.dumps({
            "v": 1, "id": "e1", "ts": "2026-12-20T00:00:00+00:00", "type": "quota.signal",
            "actor": "qoder", "idem_key": "k",
            "data": {"agent": "qoder", "state": "exhausted", "source": "adapter_error"},
        }) + "\n", encoding="utf-8")
        root = _root(tmp_path)
        report = liveness_sentinel.probe(root, workspace=workspace,
                                         now="2026-12-20T01:00:00+00:00")
        assert report["agents"][0]["state"] == liveness_sentinel.QUOTA_EXHAUSTED
        assert not (workspace / "runtime" / "ledger.lock").exists()
        assert not (workspace / "runtime" / "index.sqlite").exists()

    def test_open_attempt_makes_serving_agent_busy(self, tmp_path):
        workspace = tmp_path / "ws"
        (workspace / "runtime").mkdir(parents=True)
        (workspace / "runtime" / "events.jsonl").write_text(json.dumps({
            "v": 1, "id": "e1", "ts": "2026-12-20T00:00:00+00:00", "type": "attempt.started",
            "actor": "qoder", "idem_key": "k",
            "data": {"attempt_id": "a1", "task_id": "T1", "agent": "qoder", "transport": "cli"},
        }) + "\n", encoding="utf-8")
        root = _root(tmp_path)
        _presence(root, "qoder")
        report = liveness_sentinel.probe(root, workspace=workspace, now=time.time(),
                                         process_alive=_alive, agents=["qoder"])
        row = report["agents"][0]
        assert row["state"] == liveness_sentinel.BUSY_GENERATING
        assert row["reason"] == "open_attempt"

    def test_fresh_heartbeat_after_quota_clears_exhaustion(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        quota_dir = root / "liveness" / "quota"
        quota_dir.mkdir(parents=True)
        past = time.time() - 100
        (quota_dir / "qoder.json").write_text(json.dumps({
            "agent": "qoder", "state": "exhausted", "reason": "quota_exhausted",
            "at": liveness_sentinel._iso(past),
        }), encoding="utf-8")
        row = liveness_sentinel.probe(root, process_alive=_alive, agents=["qoder"])["agents"][0]
        assert row["state"] == liveness_sentinel.ONLINE_IDLE

    def test_quota_reset_at_in_the_past_is_expired(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        quota_dir = root / "liveness" / "quota"
        quota_dir.mkdir(parents=True)
        now = time.time()
        (quota_dir / "qoder.json").write_text(json.dumps({
            "agent": "qoder", "state": "exhausted", "reason": "quota_exhausted",
            "at": liveness_sentinel._iso(now + 10),
            "reset_at": liveness_sentinel._iso(now - 10),
        }), encoding="utf-8")
        row = liveness_sentinel.probe(root, now=now, process_alive=_alive,
                                      agents=["qoder"])["agents"][0]
        assert row["state"] == liveness_sentinel.ONLINE_IDLE

    def test_probe_is_read_only(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        before = sorted(str(path.relative_to(root)) for path in root.rglob("*"))
        liveness_sentinel.probe(root, process_alive=_alive, window_title=lambda pid: None)
        after = sorted(str(path.relative_to(root)) for path in root.rglob("*"))
        assert before == after

    def test_candidates_are_online_idle_and_least_loaded_first(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _presence(root, "codex")
        _presence(root, "busy", state="working")
        _claim(root, "T1", "codex")
        report = liveness_sentinel.probe(root, process_alive=_alive)
        assert [row["agent"] for row in report["candidates"]] == ["qoder", "codex"]
        assert report["summary"]["ONLINE_IDLE"] == 2
        assert report["summary"]["BUSY_GENERATING"] == 1

    def test_blocked_agent_is_not_a_candidate(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _presence(root, "codex")
        liveness_sentinel.mark_blocked(root, "qoder", reason="wake_failed_3x")
        report = liveness_sentinel.probe(root, process_alive=_alive)
        assert [row["agent"] for row in report["candidates"]] == ["codex"]
        assert report["summary"]["blocked"] == 1

    def test_commander_role_is_read_from_shared_roles(self, tmp_path):
        root = _root(tmp_path)
        (root / "shared").mkdir()
        (root / "shared" / "roles.json").write_text(json.dumps({
            "roles": {"qoder": "commander"}}), encoding="utf-8")
        _presence(root, "qoder")
        row = liveness_sentinel.probe(root, process_alive=_alive, agents=["qoder"])["agents"][0]
        assert row["commander"] is True


class TestFailover:
    def test_quota_failover_releases_claims_and_writes_audit_checkpoint_brief(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _presence(root, "codex")
        _claim(root, "T1", "qoder")
        _claim(root, "T2", "qoder")
        result = liveness_sentinel.failover(
            root, agent="qoder", reason="quota_exhausted", process_alive=_alive,
            window_title=lambda pid: None)
        assert result["schema"] == "aep-failover-v1"
        assert result["status"] == "FAILED_OVER"
        assert sorted(result["released_tasks"]) == ["T1", "T2"]
        assert not (root / "claims" / "T1" / "owner.json").exists()
        assert not (root / "claims" / "T2").exists()
        assert result["candidate"]["agent"] == "codex"
        assert result["brief"]["to_agent"] == "codex"
        assert result["brief"]["handoff"]["schema"] == "aep-role-handoff-brief-v1"
        assert (root / result["checkpoint_file"]).is_file()
        assert (root / result["brief_file"]).is_file()
        assert result["checkpoint"]["schema"] == "aep-failover-checkpoint-v1"
        audit = liveness_sentinel.read_audit(root)
        assert len(audit) == 1
        assert audit[0]["agent"] == "qoder"
        assert audit[0]["reason"] == "quota_exhausted"
        assert audit[0]["released_tasks"] == ["T1", "T2"]
        row = liveness_sentinel.probe(root, process_alive=_alive,
                                      agents=["qoder"])["agents"][0]
        assert row["state"] == liveness_sentinel.QUOTA_EXHAUSTED

    def test_audit_is_append_only_and_hash_chained(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        first = liveness_sentinel.failover(root, agent="qoder", reason="quota_exhausted",
                                           process_alive=_alive)
        path = root / "liveness" / "audit.jsonl"
        first_line = path.read_text(encoding="utf-8").splitlines()[0]
        second = liveness_sentinel.failover(root, agent="qoder", reason="quota_exhausted",
                                            process_alive=_alive)
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert lines[0] == first_line
        assert json.loads(lines[1])["prev_sha256"] == json.loads(lines[0])["event_sha256"]
        assert first["failover_id"] != second["failover_id"]

    def test_commander_without_claim_still_gets_brief(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _presence(root, "codex")
        (root / "shared").mkdir()
        (root / "shared" / "roles.json").write_text(json.dumps({
            "roles": {"qoder": "commander"}}), encoding="utf-8")
        result = liveness_sentinel.failover(root, agent="qoder", reason="quota_exhausted",
                                            process_alive=_alive)
        assert result["commander"] is True
        assert result["brief"]["role"] == "commander"
        assert result["status"] == "FAILED_OVER"

    def test_no_lease_does_not_touch_other_owners_claims(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _presence(root, "codex")
        _claim(root, "T9", "codex")
        result = liveness_sentinel.failover(root, agent="qoder", reason="quota_exhausted",
                                            process_alive=_alive)
        assert result["released_tasks"] == []
        assert (root / "claims" / "T9" / "owner.json").is_file()
        assert len(liveness_sentinel.read_audit(root)) == 1
        assert result["status"] in ("BRIEFED", "NO_CANDIDATE")

    def test_no_candidate_still_releases_and_audits(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _claim(root, "T1", "qoder")
        result = liveness_sentinel.failover(root, agent="qoder", reason="quota_exhausted",
                                            process_alive=_alive)
        assert result["candidate"] is None
        assert result["brief"] is None
        assert result["status"] == "FAILED_OVER"
        assert result["released_tasks"] == ["T1"]
        assert len(liveness_sentinel.read_audit(root)) == 1

    def test_unknown_reason_is_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="unknown failover reason"):
            liveness_sentinel.failover(_root(tmp_path), agent="qoder", reason="because")

    def test_write_once_checkpoint_is_never_overwritten(self, tmp_path):
        path = tmp_path / "once.json"
        liveness_sentinel._write_once(path, {"a": 1})
        with pytest.raises(FileExistsError):
            liveness_sentinel._write_once(path, {"a": 2})
        assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}

    def test_wake_failed_reason_does_not_mark_quota_exhausted(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        result = liveness_sentinel.failover(root, agent="qoder", reason="wake_failed_3x",
                                            process_alive=_alive)
        assert result["quota_recorded"] is False
        row = liveness_sentinel.probe(root, process_alive=_alive,
                                      agents=["qoder"])["agents"][0]
        assert row["state"] == liveness_sentinel.ONLINE_IDLE


class TestCli:
    def test_coord_liveness_is_read_only_and_reports_state(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        workspace = tmp_path / "ws"
        workspace.mkdir()
        before = sorted(str(path.relative_to(root)) for path in root.rglob("*"))
        code, out = _run(["--coord-root", str(root), "coord-liveness", "--workspace",
                          str(workspace), "--agent", "qoder", "--json"])
        assert code == 0
        payload = json.loads(out)
        assert payload["schema"] == "aep-liveness-v1"
        assert payload["agents"][0]["agent"] == "qoder"
        assert payload["read_only"] is True
        after = sorted(str(path.relative_to(root)) for path in root.rglob("*"))
        assert before == after

    def test_coord_failover_releases_claim_and_prints_audit(self, tmp_path):
        root = _root(tmp_path)
        _presence(root, "qoder")
        _presence(root, "codex")
        _claim(root, "T1", "qoder")
        workspace = tmp_path / "ws"
        workspace.mkdir()
        code, out = _run(["--coord-root", str(root), "coord-failover", "--workspace",
                          str(workspace), "--agent", "qoder", "--reason", "quota_exhausted"])
        assert code == 0
        payload = json.loads(out)
        assert payload["status"] == "FAILED_OVER"
        assert payload["released_tasks"] == ["T1"]
        assert not (root / "claims" / "T1").exists()
        assert payload["audit"]["schema"] == "aep-failover-audit-v1"

    def test_coord_failover_rejects_unknown_agent(self, tmp_path):
        root = _root(tmp_path)
        workspace = tmp_path / "ws"
        workspace.mkdir()
        with pytest.raises(cli.ProtocolError):
            _run(["--coord-root", str(root), "coord-failover", "--workspace", str(workspace),
                  "--agent", "Bad Agent!", "--reason", "quota_exhausted"])
