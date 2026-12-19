"""Zero-damage end-to-end smoke demo: isolated root, every loop stage, CLI."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    approvals,
    evolution_loop,
    liveness_sentinel,
    roles_scaffold,
    shared_feed,
    smoke_demo,
)


def _run_cli(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


class TestDefaultTempRun:
    def test_runs_all_steps_in_temp_dir_and_cleans_up(self):
        report = smoke_demo.run_smoke()
        try:
            assert report["schema"] == "aep-smoke-demo-v1"
            assert report["ok"] is True
            assert report["temporary"] is True
            assert report["kept"] is False
            assert report["removed"] is True
            assert report["elapsed_ms"] < 5000
            assert [step["name"] for step in report["steps"]] == [
                "roles", "instruction", "approval", "failover", "evolution"]
            assert all(step["ok"] for step in report["steps"]), report["steps"]
            summary = report["summary"]
            assert summary["steps"] == 5
            assert summary["passed"] == 5
            assert summary["approval_id"]
            assert summary["failover_id"]
            assert summary["successor"] == "codex"
            assert summary["challenge_id"]
            assert summary["destruction_id"]
            # Temporary directory was removed after the run.
            assert not Path(report["coord_root"]).exists()
        finally:
            shutil.rmtree(report["coord_root"], ignore_errors=True)

    def test_render_text_lists_every_step_and_result(self):
        report = smoke_demo.run_smoke()
        text = smoke_demo.render_text(report)
        assert "RESULT: PASS (5/5 steps)" in text
        assert text.count("[OK]") == 5
        assert "failover=" in text and "successor=codex" in text
        assert "temporary=True kept=False" in text

    def test_keep_leaves_artifacts_for_inspection(self, tmp_path):
        report = smoke_demo.run_smoke(keep=True)
        root = Path(report["coord_root"])
        try:
            assert report["kept"] is True
            assert report["removed"] is False
            assert root.is_dir()
            assert roles_scaffold.roles_path(root).is_file()
            assert (root / "shared" / "roles.json").is_file()
            assert list((root / "private_conversations" / "events").glob("*.json"))
            assert list((root / "approvals").glob("*.json"))
            assert list((root / "task_states").glob("*.json"))
            assert (root / "liveness" / "audit.jsonl").is_file()
            assert list((root / "liveness" / "briefs").glob("*.json"))
            assert list((root / "evolution" / "destructions").glob("*.json"))
            assert list((root / "legion" / "challenges").glob("*.json"))
        finally:
            shutil.rmtree(root, ignore_errors=True)


class TestExplicitRoot:
    def test_explicit_empty_dir_keeps_everything_and_proves_loop_artifacts(self, tmp_path):
        root = tmp_path / "smoke-empty"
        report = smoke_demo.run_smoke(root)
        assert report["ok"] is True
        assert report["temporary"] is False
        assert report["kept"] is True
        assert report["removed"] is False
        assert Path(report["coord_root"]) == root.resolve()

        by_name = {step["name"]: step for step in report["steps"]}
        roles = roles_scaffold.read_roles(root)
        assert roles["pools"]["commander"] == ["qoder", "codex"]
        assert by_name["roles"]["ok"] is True

        feed = shared_feed.read_feed(root, viewer="qoder", categories=["user_instruction"])
        assert any(row.get("id") == by_name["instruction"]["evidence"]["event_id"]
                   for row in feed["events"])

        approval_id = by_name["approval"]["evidence"]["approval_id"]
        assert by_name["approval"]["evidence"]["task_phase_before"] == "blocked"
        assert by_name["approval"]["evidence"]["task_phase_after"] in ("ready", "in_progress")
        assert by_name["approval"]["evidence"]["token_status"] == approvals.CONSUMED
        assert by_name["approval"]["evidence"]["replay_blocked"] is True
        listed = approvals.list_approvals(root, include_decided=True)
        assert any(row["id"] == approval_id and row["status"] == approvals.CONSUMED
                   for row in listed["approvals"])
        assert (root / "approvals" / "consumed" / f"{approval_id}.json").is_file()

        failover_id = by_name["failover"]["evidence"]["failover_id"]
        brief_file = root / by_name["failover"]["evidence"]["brief_file"]
        brief = json.loads(brief_file.read_text(encoding="utf-8"))
        assert brief["role"] == "commander"
        assert brief["from_agent"] == "qoder"
        assert brief["to_agent"] == "codex"
        audit = liveness_sentinel.read_audit(root, limit=50)
        assert any(row.get("id") == failover_id and row.get("status") == "FAILED_OVER"
                   for row in audit)
        quota = json.loads((root / "liveness" / "quota" / "qoder.json").read_text(encoding="utf-8"))
        assert quota["state"] == "exhausted"

        challenge_id = by_name["evolution"]["evidence"]["challenge_id"]
        assert (root / "legion" / "challenges" / f"{challenge_id}.json").is_file()
        destruction_id = by_name["evolution"]["evidence"]["destruction_id"]
        destruction = json.loads(
            (root / "evolution" / "destructions" / f"{destruction_id}.json").read_text(encoding="utf-8"))
        assert destruction["handoff"]["subagent_fanout"]["required"] is True
        assert destruction["failed_agent"] == "qoder"
        assert destruction["new_candidate"] == "codex"

    def test_refuses_non_empty_coord_root(self, tmp_path):
        root = tmp_path / "occupied"
        root.mkdir()
        (root / "marker.txt").write_text("keep me", encoding="utf-8")
        with pytest.raises(ValueError):
            smoke_demo.run_smoke(root)
        assert (root / "marker.txt").read_text(encoding="utf-8") == "keep me"
        assert sorted(p.name for p in root.iterdir()) == ["marker.txt"]

    def test_refuses_file_path(self, tmp_path):
        target = tmp_path / "not-a-dir"
        target.write_text("x", encoding="utf-8")
        with pytest.raises(ValueError):
            smoke_demo.run_smoke(target)

    def test_does_not_write_into_repo_coordination(self):
        repo_coord = Path(__file__).resolve().parents[1] / "coordination"
        before = sorted(str(p.relative_to(repo_coord)) for p in repo_coord.rglob("*")
                        if p.is_file())
        report = smoke_demo.run_smoke()
        after = sorted(str(p.relative_to(repo_coord)) for p in repo_coord.rglob("*")
                       if p.is_file())
        assert report["ok"] is True
        assert Path(report["coord_root"]).resolve() != repo_coord.resolve()
        assert before == after


class TestCli:
    def test_cli_text_report_in_empty_coord_root(self, tmp_path):
        root = tmp_path / "cli-smoke"
        code, out = _run_cli(["--coord-root", str(root), "coord-smoke-demo"])
        assert code == 0
        assert "RESULT: PASS (5/5 steps)" in out
        assert out.count("[OK]") == 5
        assert "temporary=False kept=True" in out
        assert root.is_dir()

    def test_cli_json_report(self, tmp_path):
        root = tmp_path / "cli-smoke-json"
        code, out = _run_cli(["--coord-root", str(root), "coord-smoke-demo", "--json"])
        assert code == 0
        report = json.loads(out)
        assert report["schema"] == "aep-smoke-demo-v1"
        assert report["ok"] is True
        assert report["summary"]["passed"] == 5
        assert len(report["steps"]) == 5
        assert report["steps"][3]["evidence"]["successor"] == "codex"

    def test_cli_default_uses_temp_dir(self):
        code, out = _run_cli(["coord-smoke-demo"])
        assert code == 0
        assert "RESULT: PASS (5/5 steps)" in out
        assert "temporary=True kept=False" in out

    def test_cli_refuses_non_empty_coord_root(self, tmp_path):
        root = tmp_path / "occupied"
        root.mkdir()
        (root / "file.txt").write_text("x", encoding="utf-8")
        with pytest.raises(cli.ProtocolError):
            _run_cli(["--coord-root", str(root), "coord-smoke-demo"])
        assert sorted(p.name for p in root.iterdir()) == ["file.txt"]

    def test_cli_keep_flag_reports_artifacts_and_cleans_temp_in_test(self):
        code, out = _run_cli(["coord-smoke-demo", "--keep"])
        try:
            assert code == 0
            assert "artifacts kept at:" in out
            kept = Path(out.split("artifacts kept at:")[-1].strip())
            assert kept.is_dir()
        finally:
            for line in out.splitlines():
                if line.startswith("artifacts kept at:"):
                    shutil.rmtree(line.split("artifacts kept at:", 1)[1].strip(), ignore_errors=True)

    def test_cli_evolution_actions_carry_expected_types(self, tmp_path):
        root = tmp_path / "actions"
        report = smoke_demo.run_smoke(root)
        evidence = {step["name"]: step["evidence"] for step in report["steps"]}
        assert evidence["evolution"]["challenge_target"] in ("codex", "claude")
        assert evidence["evolution"]["challenge_target"] != "qoder"
        assert evidence["evolution"]["destruction_candidate"] in ("codex", "claude")
        assert evidence["evolution"]["destruction_candidate"] != "qoder"
        assert evidence["evolution"]["subagent_fanout"]["required"] is True
        assert evidence["evolution"]["handoff_role"]
        assert len(evidence["evolution"]["failure_event_ids"]) == 3
