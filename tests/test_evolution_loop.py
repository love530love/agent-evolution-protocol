"""Red Queen -> catfish -> creative destruction loop (read-only by default)."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    evolution_loop, roles_scaffold, shared_feed, wake_daemon,
)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _roles(root: Path, *, commander=("qoder",), executor=("qoder", "codex"),
           catfish=("codex",)) -> None:
    path = roles_scaffold.roles_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": roles_scaffold.SCHEMA,
        "updated_at": "2026-12-23T00:00:00+00:00",
        "roles": {name: "commander" for name in commander},
        "pools": {
            "commander": list(commander),
            "executor": list(executor),
            "catfish": list(catfish),
        },
        "agents": {name: {"role": "commander"} for name in commander},
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _claim(root: Path, task: str, agent: str) -> Path:
    folder = root / "claims" / task
    folder.mkdir(parents=True, exist_ok=True)
    owner = folder / "owner.json"
    owner.write_text(json.dumps({
        "task": task, "agent": agent, "at": "2026-12-23T00:00:00+00:00",
        "paths": [], "expires_at": "2999-01-01T00:00:00+00:00",
    }), encoding="utf-8")
    return owner


def _task_state(root: Path, task: str, **extra) -> Path:
    path = root / "task_states" / f"{task}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "task": task, "owner": "qoder", "phase": "in_progress",
        "goal": "ship the feature", "evidence": ["first attempt"],
        "at": "2026-12-23T00:00:00+00:00",
    }
    payload.update(extra)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _snapshot(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def _run_cli(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


class TestRecordAgentResult:
    def test_verified_result_is_an_agent_result_feed_event_with_evidence(self, tmp_path):
        root = _root(tmp_path)
        event = evolution_loop.record_agent_result(
            root, task_id="t7", agent="Qoder", verified=True,
            evidence=["pytest -q: 12 passed", "screenshot:after.png"],
            summary="[agent-result] T7 done")
        assert event["id"]
        feed = shared_feed.read_feed(root, viewer="codex", categories=["agent_result"])
        assert feed["events"][-1]["id"] == event["id"]
        hook = feed["events"][-1]["raw_hook"]
        assert hook["origin"] == "evolution-loop"
        assert hook["kind"] == "agent_result"
        assert hook["task"] == "T7"
        assert hook["agent"] == "qoder"
        assert hook["verified"] is True
        assert hook["outcome"] == "verified"
        assert hook["evidence"] == ["pytest -q: 12 passed", "screenshot:after.png"]

    def test_failed_result_carries_reason_and_negative_constraints(self, tmp_path):
        root = _root(tmp_path)
        event = evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=False,
            outcome="failed", reason="wrong selector; retry loop",
            constraints=["never use copy/paste fallback", "avoid selector_X"])
        hook = event["raw_hook"]
        assert hook["verified"] is False
        assert hook["outcome"] == "failed"
        assert hook["reason"] == "wrong selector; retry loop"
        assert hook["negative_constraints"] == ["never use copy/paste fallback", "avoid selector_X"]

    def test_verified_true_with_failed_outcome_counts_as_a_failure(self, tmp_path):
        root = _root(tmp_path)
        event = evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, outcome="refuted")
        assert event["raw_hook"]["verified"] is False
        assert event["raw_hook"]["outcome"] == "refuted"

    def test_invalid_agent_or_task_is_refused(self, tmp_path):
        root = _root(tmp_path)
        with pytest.raises(ValueError):
            evolution_loop.record_agent_result(root, task_id="T7", agent="Bad Agent")
        with pytest.raises(ValueError):
            evolution_loop.record_agent_result(root, task_id="bad task", agent="qoder")


class TestEvaluateReadOnly:
    def test_verified_result_projects_a_dry_run_catfish_challenge(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True,
            evidence=["pytest -q: 12 passed"])
        before = _snapshot(root)
        report = evolution_loop.evaluate(root, now="2026-12-23T01:00:00+00:00")
        assert _snapshot(root) == before
        assert not (root / "evolution").exists()
        assert not (root / "legion").exists()
        assert report["schema"] == evolution_loop.EVAL_SCHEMA
        assert report["read_only"] is True
        assert report["threshold"] == 3
        assert report["catfish_pool"] == ["codex"]
        assert report["executor_pool"] == ["qoder", "codex"]
        assert len(report["pending_results"]) == 1
        assert report["pending_results"][0]["verified"] is True
        assert report["actions"] == [{
            "type": evolution_loop.CHALLENGE_ACTION,
            "task": "T7", "source_agent": "qoder", "target": "codex",
            "status": "DRY_RUN",
        }]

    def test_three_failures_project_creative_destruction_without_writing(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        for index in range(3):
            evolution_loop.record_agent_result(
                root, task_id="T7", agent="qoder", verified=False,
                reason=f"attempt {index} failed")
        before = _snapshot(root)
        report = evolution_loop.evaluate(root, now="2026-12-23T01:00:00+00:00")
        assert _snapshot(root) == before
        assert not (root / "evolution").exists()
        assert report["tasks"]["T7"]["consecutive_failures"] == 0
        destruction = [row for row in report["actions"]
                       if row["type"] == evolution_loop.DESTRUCTION_ACTION]
        assert len(destruction) == 1
        row = destruction[0]
        assert row["task"] == "T7"
        assert row["failed_agent"] == "qoder"
        assert row["new_candidate"] == "codex"
        assert row["consecutive_failures"] == 3
        assert row["status"] == "DRY_RUN"

    def test_verified_result_resets_the_failure_streak(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        for _ in range(2):
            evolution_loop.record_agent_result(
                root, task_id="T7", agent="qoder", verified=False, reason="nope")
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, evidence=["green tests"])
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=False, reason="regression")
        report = evolution_loop.evaluate(root, threshold=3)
        assert report["tasks"]["T7"]["consecutive_failures"] == 1
        assert [row["type"] for row in report["actions"]] == [
            evolution_loop.CHALLENGE_ACTION]

    def test_catfish_pool_excludes_the_source_agent(self, tmp_path):
        root = _root(tmp_path)
        _roles(root, catfish=("qoder",))
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, evidence=["ok"])
        report = evolution_loop.evaluate(root)
        assert report["actions"][0]["target"] is None
        assert report["actions"][0]["status"] == "NO_CATFISH_CANDIDATE"

    def test_executor_pool_excluding_the_failed_agent_yields_no_candidate(self, tmp_path):
        root = _root(tmp_path)
        _roles(root, executor=("qoder",))
        for _ in range(3):
            evolution_loop.record_agent_result(
                root, task_id="T7", agent="qoder", verified=False, reason="nope")
        report = evolution_loop.evaluate(root)
        row = report["actions"][-1]
        assert row["type"] == evolution_loop.DESTRUCTION_ACTION
        assert row["new_candidate"] is None
        assert row["status"] == "NO_CANDIDATE"


class TestProcessDryRun:
    def test_default_process_is_read_only(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, evidence=["ok"])
        before = _snapshot(root)
        report = evolution_loop.process(root, now="2026-12-23T01:00:00+00:00")
        assert _snapshot(root) == before
        assert report["schema"] == evolution_loop.SCHEMA
        assert report["apply"] is False
        assert report["dry_run"] is True
        assert report["processed"] == 0
        assert report["actions"][0]["type"] == evolution_loop.CHALLENGE_ACTION
        assert report["actions"][0]["status"] == "DRY_RUN"
        assert not (root / "evolution" / "state.json").exists()
        assert not (root / "legion" / "challenges").exists()

    def test_threshold_below_one_is_refused(self, tmp_path):
        root = _root(tmp_path)
        with pytest.raises(ValueError):
            evolution_loop.process(root, threshold=0)


class TestProcessApplyChallenge:
    def test_verified_result_creates_a_targeted_catfish_challenge(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        event = evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True,
            evidence=["pytest -q: 12 passed"])
        report = evolution_loop.process(
            root, apply=True, now="2026-12-23T01:00:00+00:00")
        assert report["apply"] is True
        assert report["dry_run"] is False
        assert report["processed"] == 1
        action = report["actions"][0]
        assert action["type"] == evolution_loop.CHALLENGE_ACTION
        assert action["status"] == "CHALLENGE_CREATED"
        assert action["target"] == "codex"
        assert action["source_agent"] == "qoder"
        challenge_id = action["challenge_id"]
        challenge_path = root / "legion" / "challenges" / f"{challenge_id}.json"
        assert challenge_path.is_file()
        challenge = json.loads(challenge_path.read_text(encoding="utf-8"))
        assert challenge["kind"] == "catfish_challenge"
        assert challenge["target"] == "codex"
        assert challenge["task"] == "T7"
        assert challenge["evidence"] == ["pytest -q: 12 passed"]
        assert challenge["cheapest_test"]
        assert challenge["stop_condition"]

        feed = shared_feed.read_feed(root, viewer="codex", categories=["announcement"])
        notice = feed["events"][-1]
        assert notice["id"] == action["feed_event_id"]
        assert "[CATFISH_CHALLENGE]" in notice["text"]
        assert notice["raw_hook"]["type"] == evolution_loop.CHALLENGE_ACTION
        assert notice["raw_hook"]["target"] == "codex"
        assert notice["raw_hook"]["challenge_id"] == challenge_id

        # coord-watch sees the targeted catfish challenge for the catfish node.
        seen = wake_daemon.high_priority_events(root, "codex")
        assert any(item["kind"] == "challenge" and item["id"] == challenge_id
                   for item in seen)

        state = evolution_loop.load_state(root)
        assert state["processed_events"] == [event["id"]]
        assert state["tasks"]["T7"]["challenge_ids"] == [challenge_id]
        assert state["tasks"]["T7"]["consecutive_failures"] == 0

    def test_second_pass_does_not_duplicate_the_challenge(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, evidence=["ok"])
        first = evolution_loop.process(root, apply=True)
        assert first["processed"] == 1
        second = evolution_loop.process(root, apply=True)
        assert second["processed"] == 0
        assert second["actions"] == []
        challenges = list((root / "legion" / "challenges").glob("*.json"))
        assert len(challenges) == 1


class TestProcessApplyDestruction:
    def test_three_failures_trigger_creative_destruction(self, tmp_path):
        root = _root(tmp_path)
        _roles(root, executor=("qoder", "codex"), catfish=("claude",))
        _claim(root, "T7", "qoder")
        _task_state(root, "T7", owner="qoder", phase="in_progress")
        events = []
        for index in range(2):
            events.append(evolution_loop.record_agent_result(
                root, task_id="T7", agent="qoder", verified=False,
                reason=f"attempt {index} failed"))
        early = evolution_loop.process(root, apply=True, threshold=3)
        assert [row["type"] for row in early["actions"]] == ["FAILURE_RECORDED"] * 2
        assert early["tasks"]["T7"]["consecutive_failures"] == 2
        assert (root / "claims" / "T7" / "owner.json").is_file()
        assert not (root / "evolution" / "destructions").exists()

        events.append(evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=False,
            reason="wrong selector; retry loop",
            constraints=["never use copy/paste fallback", "avoid selector X"]))
        report = evolution_loop.process(root, apply=True, threshold=3,
                                        now="2026-12-23T01:00:00+00:00")
        assert report["processed"] == 1
        action = report["actions"][0]
        assert action["type"] == evolution_loop.DESTRUCTION_ACTION
        assert action["status"] == "DESTRUCTION_EXECUTED"
        assert action["task"] == "T7"
        assert action["failed_agent"] == "qoder"
        assert action["new_candidate"] == "codex"
        destruction_id = action["destruction_id"]
        assert destruction_id

        # 1. contaminated branch snapshot archived write-once
        archive_path = root / "evolution" / "archive" / "T7" / f"{destruction_id}.json"
        assert archive_path.is_file()
        archive = json.loads(archive_path.read_text(encoding="utf-8"))
        assert archive["schema"] == evolution_loop.ARCHIVE_SCHEMA
        assert archive["task"] == "T7"
        assert archive["failed_agent"] == "qoder"
        assert archive["claim"]["agent"] == "qoder"
        assert archive["task_state"]["goal"] == "ship the feature"
        assert len(archive["failures"]) == 3
        assert archive["negative_constraints"]

        # 2. the failed executor's claim is released (owner-checked)
        assert not (root / "claims" / "T7" / "owner.json").exists()
        assert action["released_claim"]["released"] is True
        assert action["released_claim"]["agent"] == "qoder"

        # 3. task state is reset for a new candidate with negative constraints
        state = json.loads((root / "task_states" / "T7.json").read_text(encoding="utf-8"))
        assert state["phase"] == "ready"
        assert state["owner"] == ""
        assert state["blocked_reason"] == f"CREATIVE_DESTRUCTION:{destruction_id}"
        assert state["destruction_id"] == destruction_id
        assert state["negative_constraints"]
        assert any("copy paste fallback" in item for item in state["negative_constraints"])
        assert any("wrong selector" in item for item in state["negative_constraints"])

        # 4. destruction record carries a handoff brief with negative constraints
        destruction_path = root / "evolution" / "destructions" / f"{destruction_id}.json"
        assert destruction_path.is_file()
        record = json.loads(destruction_path.read_text(encoding="utf-8"))
        assert record["schema"] == evolution_loop.DESTRUCTION_SCHEMA
        assert record["released_claim"]["released"] is True
        assert record["new_candidate"] == "codex"
        brief = record["handoff"]
        assert brief["to_agent"] == "codex"
        assert brief["from_agent"] == "qoder"
        assert brief["negative_constraints"] == state["negative_constraints"]
        assert any("--agent codex --task T7" in command
                   for command in record["next_commands"])

        # 5. shared feed announces the destruction and targets the new candidate
        feed = shared_feed.read_feed(root, viewer="codex", categories=["announcement"])
        notice = feed["events"][-1]
        assert notice["id"] == action["feed_event_id"]
        assert "[CREATIVE_DESTRUCTION]" in notice["text"]
        assert notice["raw_hook"]["type"] == evolution_loop.DESTRUCTION_ACTION
        assert notice["raw_hook"]["target"] == "codex"
        assert notice["raw_hook"]["destruction_id"] == destruction_id

        saved = evolution_loop.load_state(root)
        assert saved["tasks"]["T7"]["destructions"] == [destruction_id]
        assert saved["tasks"]["T7"]["consecutive_failures"] == 0
        assert event_id_in(saved, events[2]["id"])

        again = evolution_loop.process(root, apply=True, threshold=3)
        assert again["processed"] == 0
        assert again["actions"] == []

    def test_claim_owned_by_someone_else_is_not_released(self, tmp_path):
        root = _root(tmp_path)
        _roles(root, executor=("qoder", "codex"))
        _claim(root, "T7", "codex")
        for _ in range(3):
            evolution_loop.record_agent_result(
                root, task_id="T7", agent="qoder", verified=False, reason="nope")
        report = evolution_loop.process(root, apply=True, threshold=3)
        action = report["actions"][-1]
        assert action["type"] == evolution_loop.DESTRUCTION_ACTION
        assert action["released_claim"]["released"] is False
        assert action["released_claim"]["reason"] == "owner_mismatch"
        assert (root / "claims" / "T7" / "owner.json").is_file()

    def test_shell_words_in_a_failure_reason_do_not_break_the_handoff(self, tmp_path):
        root = _root(tmp_path)
        _roles(root, executor=("qoder", "codex"))
        for _ in range(3):
            evolution_loop.record_agent_result(
                root, task_id="T7", agent="qoder", verified=False,
                reason="tried rm -rf on the cache directory")
        report = evolution_loop.process(root, apply=True, threshold=3)
        action = report["actions"][-1]
        assert action["status"] == "DESTRUCTION_EXECUTED"
        record = json.loads(Path(root / action["destruction_file"]).read_text(encoding="utf-8"))
        brief = record["handoff"]
        assert brief["to_agent"] == "codex"
        assert "negative_constraints" not in brief
        assert record["negative_constraints"]

    def test_custom_threshold_is_honoured(self, tmp_path):
        root = _root(tmp_path)
        _roles(root, executor=("qoder", "codex"))
        for _ in range(2):
            evolution_loop.record_agent_result(
                root, task_id="T7", agent="qoder", verified=False, reason="nope")
        report = evolution_loop.process(root, apply=True, threshold=2)
        action = report["actions"][-1]
        assert action["type"] == evolution_loop.DESTRUCTION_ACTION
        assert action["threshold"] == 2

    def test_missing_task_result_is_ignored(self, tmp_path):
        root = _root(tmp_path)
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, evidence=["ok"])
        # Corrupt the raw hook so the task cannot be resolved.
        folder = root / "private_conversations" / "events"
        for path in folder.glob("*.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            data["raw_hook"]["task"] = ""
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        report = evolution_loop.process(root, apply=True)
        assert report["actions"][0]["type"] == "IGNORED"
        assert report["actions"][0]["status"] == "MISSING_TASK"
        assert report["processed"] == 1


def event_id_in(state: dict, event_id: str) -> bool:
    return event_id in state.get("processed_events", [])


class TestRunLoopAndCli:
    def test_run_loop_once_prints_a_json_report_and_writes_nothing(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, evidence=["ok"])
        before = _snapshot(root)
        stream = io.StringIO()
        code = evolution_loop.run_loop(root, apply=False, once=True, stream=stream)
        assert code == 0
        assert _snapshot(root) == before
        lines = [line for line in stream.getvalue().splitlines() if line.strip()]
        assert len(lines) == 1
        report = json.loads(lines[0])
        assert report["status"] == "EVOLUTION_PASS"
        assert report["dry_run"] is True
        assert report["actions"][0]["type"] == evolution_loop.CHALLENGE_ACTION

    def test_cli_default_is_read_only(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, evidence=["ok"])
        before = _snapshot(root)
        code, output = _run_cli(["--coord-root", str(root), "coord-evolution-loop"])
        assert code == 0
        assert _snapshot(root) == before
        report = json.loads(output.strip().splitlines()[-1])
        assert report["apply"] is False
        assert report["dry_run"] is True
        assert report["actions"][0]["status"] == "DRY_RUN"

    def test_cli_apply_creates_the_challenge(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, evidence=["ok"])
        code, output = _run_cli([
            "--coord-root", str(root), "coord-evolution-loop", "--once", "--apply"])
        assert code == 0
        report = json.loads(output.strip().splitlines()[-1])
        assert report["apply"] is True
        assert report["actions"][0]["status"] == "CHALLENGE_CREATED"
        assert len(list((root / "legion" / "challenges").glob("*.json"))) == 1

    def test_cli_rejects_a_zero_threshold(self, tmp_path):
        root = _root(tmp_path)
        with pytest.raises(cli.ProtocolError):
            _run_cli(["--coord-root", str(root), "coord-evolution-loop", "--threshold", "0"])
