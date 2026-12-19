"""Default shared/roles.json scaffold and commander succession."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    live_channel, liveness_sentinel, roles_scaffold, shared_feed, wake_daemon,
)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _online(root: Path, agent: str, *, pid: int = 4242) -> None:
    live_channel.heartbeat(root, agent, state="serving", ttl_s=3600.0, pid=pid)


def _run_cli(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, json.loads(buffer.getvalue())


class TestScaffold:
    def test_build_scaffold_declares_pools_and_commander(self):
        payload = roles_scaffold.build_scaffold(
            agents=["qoder", "alpha", "workbuddyai"], commander="qoder")
        assert payload["schema"] == roles_scaffold.SCHEMA
        assert payload["roles"] == {"qoder": "commander"}
        assert payload["pools"]["commander"] == ["qoder"]
        assert payload["pools"]["executor"][0] == "qoder"
        assert "alpha" in payload["pools"]["executor"]
        assert "workbuddyai" in payload["pools"]["catfish"]
        assert payload["agents"]["qoder"]["role"] == "commander"

    def test_ensure_scaffold_writes_once_and_never_overwrites(self, tmp_path):
        root = _root(tmp_path)
        first = roles_scaffold.ensure_scaffold(root, agents=["qoder", "alpha"], commander="qoder")
        assert first["created"] is True
        path = Path(first["path"])
        assert path.is_file()
        assert liveness_sentinel.is_commander(root, "qoder") is True
        assert liveness_sentinel.is_commander(root, "alpha") is False

        # A hand edit must survive a second ensure call.
        edited = json.loads(path.read_text(encoding="utf-8"))
        edited["roles"]["alpha"] = "commander"
        path.write_text(json.dumps(edited, ensure_ascii=False), encoding="utf-8")
        second = roles_scaffold.ensure_scaffold(root, agents=["qoder"], commander="qoder")
        assert second["created"] is False
        assert liveness_sentinel.is_commander(root, "alpha") is True

    def test_commander_pool_orders_pool_then_roles(self, tmp_path):
        root = _root(tmp_path)
        (root / "shared").mkdir(parents=True)
        (root / "shared" / "roles.json").write_text(json.dumps({
            "schema": roles_scaffold.SCHEMA,
            "pools": {"commander": ["qoder", "alpha"]},
            "roles": {"workbuddyai": "commander"},
        }), encoding="utf-8")
        assert liveness_sentinel.commander_pool(root) == ["qoder", "alpha", "workbuddyai"]
        assert liveness_sentinel.is_commander(root, "alpha") is True
        assert liveness_sentinel.is_commander(root, "workbuddyai") is True
        assert liveness_sentinel.is_commander(root, "other") is False


class TestFailoverSuccession:
    def test_commander_failover_prefers_the_next_commander_pool_candidate(self, tmp_path):
        root = _root(tmp_path)
        (root / "shared").mkdir(parents=True)
        (root / "shared" / "roles.json").write_text(json.dumps({
            "schema": roles_scaffold.SCHEMA,
            "pools": {"commander": ["qoder", "alpha"]},
            "roles": {"qoder": "commander"},
        }), encoding="utf-8")
        _online(root, "qoder")
        _online(root, "alpha")
        _online(root, "zeta")
        result = liveness_sentinel.failover(
            root, agent="qoder", reason="quota_exhausted",
            process_alive=lambda pid: True, window_title=lambda pid: None)
        # qoder is auto-recognised as commander from roles.json (no --role).
        assert result["commander"] is True
        assert result["candidate"]["agent"] == "alpha"
        assert result["brief"]["role"] == "commander"
        assert result["brief"]["to_agent"] == "alpha"


class TestCliScaffold:
    def test_workspace_init_roles_scaffold(self, tmp_path, capsys):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        args = SimpleNamespace(
            workspace=str(workspace), coord_dir=None, kernel_dir=None,
            default_task=None, agents_md=False, roles_scaffold=True, commander="qoder")
        cli.workspace_init(args)
        payload = json.loads(capsys.readouterr().out)
        roles_path = Path(payload["roles_file"])
        assert roles_path.is_file()
        assert payload["roles_created"] is True
        assert json.loads(roles_path.read_text(encoding="utf-8"))["roles"] == {"qoder": "commander"}

    def test_coord_migrate_roles_scaffold_adds_third_write(self, tmp_path):
        root = _root(tmp_path)
        code, report = _run_cli([
            "--coord-root", str(root), "coord-migrate", "--source", "workbuddyai",
            "--apply", "--roles-scaffold", "--commander", "qoder"])
        assert code == 0
        assert report["writes_performed"] == 3
        assert report["roles_created"] is True
        roles = json.loads(Path(report["roles_path"]).read_text(encoding="utf-8"))
        assert roles["roles"] == {"qoder": "commander"}
        # Without the flag the migration stays at two writes.
        other = tmp_path / "coord2"
        (other / "messages").mkdir(parents=True)
        code, report = _run_cli([
            "--coord-root", str(other), "coord-migrate", "--source", "workbuddyai", "--apply"])
        assert code == 0
        assert report["writes_performed"] == 2
        assert report["roles_created"] is False
