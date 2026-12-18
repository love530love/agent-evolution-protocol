"""``aep do`` orchestration tests (slice 0 D8-D10).

Everything here runs against an in-process fake adapter, so the full event
chain (task -> attempt -> message -> evidence -> verdict) is exercised without
spending vendor credits; the real CLIs are covered by the opt-in live tests in
``test_cli_adapters.py``.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_evolution_protocol.adapters import AdapterError
from agent_evolution_protocol.cli import build_parser, run_do, run_runtime_status
from agent_evolution_protocol.runtime.do_runner import (
    build_prompt,
    evaluate_criteria,
    parse_criteria,
    parse_duration,
    run_task,
    runtime_status,
)
from agent_evolution_protocol.runtime.ledger import Ledger

GOAL = "只读评审 README.md 并给出三条结论"
ACCEPTANCE = "给出三条结论，每条一行"
CRITERIA = ["min_lines:3", "contains:结论"]
GOOD_REPLY = "结论一：结构清晰\n结论二：缺少安装步骤\n结论三：示例可复现"


class FakeAdapter:
    """Duck-typed adapter: five verbs + probe, scripted replies."""

    def __init__(self, name, *, probe=None, replies=None):
        self.name = name
        self.transport = "cli"
        self._probe = dict(
            probe or {"ok": True, "status": "READY", "agent": name, "version": "fake-1.0", "detail": "fake"}
        )
        self._replies = list(replies or [])
        self.probe_calls = 0
        self.resume_calls: list[dict] = []
        self.sessions: dict[str, str] = {}
        self._seq = 0

    def probe(self, *, timeout=20.0):
        self.probe_calls += 1
        return dict(self._probe)

    def list_sessions(self, cwd=None):
        return []

    def resume(self, session_id, prompt, cwd=None, timeout=180.0):
        self.resume_calls.append(
            {
                "session_id": session_id,
                "prompt": prompt,
                "cwd": None if cwd is None else str(cwd),
                "timeout": timeout,
            }
        )
        reply = self._replies.pop(0) if self._replies else {"receipt": "FAILED", "text": "", "error": "no scripted reply"}
        self._seq += 1
        sid = reply.get("session_id") or f"sess-{self.name}-{self._seq}"
        self.sessions[sid] = reply.get("text", "")
        out = {
            "agent": self.name,
            "receipt": reply["receipt"],
            "text": reply.get("text", ""),
            "session_id": sid,
            "exit_code": reply.get("exit_code", 0),
            "duration_s": 0.01,
        }
        if "error" in reply:
            out["error"] = reply["error"]
        return out

    def send(self, session_id, text, cwd=None, timeout=180.0):
        return self.resume(session_id, text, cwd=cwd, timeout=timeout)

    def read(self, session_id):
        if session_id not in self.sessions:
            return {"text": "", "at": None, "found": False}
        return {"text": self.sessions[session_id], "at": "2026-12-18T00:00:00+08:00", "found": True}

    def observe(self, session_id, cwd=None):
        state = "idle" if session_id in self.sessions else "missing"
        return {"alive": False, "state": state, "evidence": {}}


def _factory(adapters: dict[str, FakeAdapter]):
    def factory(agent, **kwargs):
        key = str(agent).strip().lower()
        if key not in adapters:
            raise AdapterError(f"unknown cli adapter {agent!r}")
        return adapters[key]

    return factory


def _events(workspace: Path) -> list[dict]:
    path = workspace / "runtime" / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _types(events: list[dict]) -> list[str]:
    return [event["type"] for event in events]


def _run(workspace: Path, adapters: dict[str, FakeAdapter], **overrides) -> dict:
    kwargs = dict(
        goal=GOAL,
        acceptance=ACCEPTANCE,
        agents=list(adapters),
        budget="5m",
        criteria=list(CRITERIA),
        actor="workbuddyai",
        attempt_timeout=60.0,
        adapter_factory=_factory(adapters),
    )
    kwargs.update(overrides)
    return run_task(workspace, **kwargs)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_parse_duration_units_and_rejections():
    assert parse_duration("90s") == 90.0
    assert parse_duration("20m") == 1200.0
    assert parse_duration("1h") == 3600.0
    assert parse_duration("45") == 45.0
    assert parse_duration(12.5) == 12.5
    for bad in ("", "0s", "-5m", "20x", "abc", True, 0):
        with pytest.raises(ValueError):
            parse_duration(bad)


def test_criteria_dsl_validation_and_evaluation():
    parsed = parse_criteria(["contains:结论", "not_contains:ERROR", "regex:^结论[一二三]", "min_lines:3", "min_chars:10", "nonempty", "not_refusal"])
    ok, failures = evaluate_criteria(GOOD_REPLY, parsed)
    assert ok is True and failures == []

    ok, failures = evaluate_criteria("一行结论", parsed)
    assert ok is False
    assert any(item.startswith("min_lines") for item in failures)
    assert any(item.startswith("regex") for item in failures)
    assert any(item.startswith("min_chars") for item in failures)

    ok, failures = evaluate_criteria("", parse_criteria(["nonempty"]))
    assert ok is False and failures == ["nonempty: reply is empty"]

    ok, failures = evaluate_criteria("I'm sorry, but I can't help with that.", parse_criteria(["not_refusal"]))
    assert ok is False and failures[0].startswith("not_refusal")

    with pytest.raises(ValueError):
        parse_criteria(["bogus:x"])
    with pytest.raises(ValueError):
        parse_criteria(["regex:("])
    with pytest.raises(ValueError):
        parse_criteria(["min_lines:many"])
    with pytest.raises(ValueError):
        parse_criteria(["contains:"])


def test_build_prompt_carries_goal_acceptance_and_takeover_note():
    plain = build_prompt(GOAL, ACCEPTANCE)
    assert GOAL in plain and ACCEPTANCE in plain
    assert "接管" not in plain
    takeover = build_prompt(GOAL, ACCEPTANCE, takeover_from="qodercli")
    assert "接管说明" in takeover and "qodercli" in takeover
    assert GOAL in takeover and ACCEPTANCE in takeover


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_verified_on_first_attempt_writes_full_event_chain(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder})

    assert summary["state"] == "verified"
    assert summary["exit_code"] == 0
    assert summary["task_id"].startswith("T-")
    assert summary["attempts"][0]["outcome"] == "succeeded"
    assert summary["attempts"][0]["acceptance"] == {"passed": True, "failures": []}
    assert qoder.resume_calls[0]["session_id"] is None
    assert qoder.resume_calls[0]["cwd"] == str(tmp_path)
    assert GOAL in qoder.resume_calls[0]["prompt"]

    events = _events(tmp_path)
    kinds = _types(events)
    expected_prefix = [
        "task.created",
        "task.state",
        "decision.recorded",
        "decision.recorded",
        "attempt.started",
        "task.state",
        "message.queued",
        "message.delivered",
        "evidence.recorded",
        "evidence.recorded",
        "decision.recorded",
        "attempt.ended",
        "task.state",
    ]
    assert kinds == expected_prefix
    assert events[1]["data"]["state"] == "ready"
    assert events[4]["data"]["fencing_token"] == 1
    assert events[5]["data"]["state"] == "dispatched"
    assert events[7]["data"]["receipt"] == "VISIBLE"
    assert events[8]["data"]["verdict"] == "AGENT_ACK"
    assert events[9]["data"]["verdict"] == "VERIFIED"
    assert events[11]["data"]["outcome"] == "succeeded"
    assert events[12]["data"]["state"] == "verified"

    with Ledger(tmp_path) as ledger:
        projection = ledger.snapshot()
        assert projection["tasks"][summary["task_id"]]["state"] == "verified"
        assert projection["diagnostics"] == []
        attempt = next(iter(projection["attempts"].values()))
        assert attempt["outcome"] == "succeeded"
        assert attempt["fencing_token"] == 1
        assert attempt["fenced"] is False
        assert attempt["session_id"] == "sess-qodercli-1"
        verdicts = {item["kind"]: item["verdict"] for item in projection["evidence"].values()}
        assert verdicts == {"cli.reply": "AGENT_ACK", "acceptance.check": "VERIFIED"}


def test_task_created_records_criteria_and_acceptance_policy(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder})
    events = _events(tmp_path)
    created = events[0]["data"]
    assert created["criteria"] == CRITERIA
    assert created["agents"] == ["qodercli"]
    assert created["budget"] == {"wall_clock_s": 300.0}
    policy = events[2]["data"]
    assert policy["kind"] == "acceptance_policy"
    assert policy["outcome"] == "declared_criteria"
    with Ledger(tmp_path) as ledger:
        assert ledger.snapshot()["tasks"][summary["task_id"]]["criteria"] == CRITERIA


# ---------------------------------------------------------------------------
# Handover / retry semantics
# ---------------------------------------------------------------------------


def test_acceptance_failure_hands_over_to_second_agent(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": "只有一行结论"}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})

    assert summary["state"] == "verified"
    assert [item["agent"] for item in summary["attempts"]] == ["qodercli", "copilot"]
    assert summary["attempts"][0]["outcome"] == "failed"
    assert summary["attempts"][0]["acceptance"]["passed"] is False
    assert summary["attempts"][1]["outcome"] == "succeeded"
    assert copilot.resume_calls[0]["session_id"] is None
    assert "接管说明" in copilot.resume_calls[0]["prompt"]

    events = _events(tmp_path)
    started = [event for event in events if event["type"] == "attempt.started"]
    assert [event["data"]["fencing_token"] for event in started] == [1, 2]
    retries = [event for event in events if event["type"] == "decision.recorded" and event["data"]["kind"] == "retry"]
    assert len(retries) == 1
    assert retries[0]["data"]["outcome"] == "qodercli -> copilot"

    with Ledger(tmp_path) as ledger:
        projection = ledger.snapshot()
        attempts = sorted(projection["attempts"].values(), key=lambda item: item["fencing_token"])
        assert [item["outcome"] for item in attempts] == ["failed", "succeeded"]
        assert attempts[0]["fenced"] is True  # superseded by token 2
        assert attempts[1]["fenced"] is False


def test_failed_receipt_retries_with_next_agent(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "FAILED", "text": "", "error": "Error resuming session"}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})
    assert summary["state"] == "verified"
    assert summary["attempts"][0]["receipt"] == "FAILED"
    assert summary["attempts"][1]["outcome"] == "succeeded"
    events = _events(tmp_path)
    delivered = [event["data"] for event in events if event["type"] == "message.delivered"]
    assert [item["receipt"] for item in delivered] == ["FAILED", "VISIBLE"]


def test_unknown_receipt_blocks_when_no_other_agent(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "UNKNOWN", "text": "", "error": "timed out"}])
    summary = _run(tmp_path, {"qodercli": qoder})
    assert summary["state"] == "blocked"
    assert summary["exit_code"] == 3
    assert len(qoder.resume_calls) == 1  # UNKNOWN never retries the same agent
    events = _events(tmp_path)
    kinds = [event["data"]["kind"] for event in events if event["type"] == "decision.recorded"]
    assert "human_required" in kinds
    states = [event["data"] for event in events if event["type"] == "task.state"]
    assert states[-1]["state"] == "blocked"
    assert "unknown" in states[-1]["reason"]


def test_unknown_takeover_uses_fresh_session_and_different_agent(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "UNKNOWN", "text": "", "error": "killed"}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})
    assert summary["state"] == "verified"
    assert qoder.resume_calls[0]["session_id"] is None
    assert copilot.resume_calls[0]["session_id"] is None
    events = _events(tmp_path)
    takeovers = [
        event for event in events if event["type"] == "decision.recorded" and event["data"]["kind"] == "takeover_after_unknown"
    ]
    assert len(takeovers) == 1
    assert takeovers[0]["data"]["outcome"] == "qodercli -> copilot"
    with Ledger(tmp_path) as ledger:
        attempts = sorted(ledger.snapshot()["attempts"].values(), key=lambda item: item["fencing_token"])
        assert [item["outcome"] for item in attempts] == ["unknown", "succeeded"]
        assert attempts[0]["fenced"] is True


# ---------------------------------------------------------------------------
# Probe / quota / budget gates
# ---------------------------------------------------------------------------


def test_quota_exhausted_agent_is_skipped_before_probe(tmp_path):
    with Ledger(tmp_path) as ledger:
        ledger.append(
            "quota.signal",
            actor="workbuddyai",
            idem_key="test:quota:qodercli",
            data={"agent": "qodercli", "state": "exhausted", "detail": "injected", "source": "test"},
        )
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})
    assert summary["state"] == "verified"
    assert qoder.probe_calls == 0
    assert qoder.resume_calls == []
    assert summary["probes"]["qodercli"]["status"] == "BLOCKED_QUOTA_EXHAUSTED"
    events = _events(tmp_path)
    skips = [event for event in events if event["type"] == "decision.recorded" and event["data"]["kind"] == "quota_skip"]
    assert len(skips) == 1 and skips[0]["data"]["subject"] == "qodercli"


def test_quota_like_failure_emits_quota_signal_and_takeover(tmp_path):
    qoder = FakeAdapter(
        "qodercli", replies=[{"receipt": "FAILED", "text": "", "error": "429 Too Many Requests: usage limit reached"}]
    )
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})
    assert summary["state"] == "verified"
    with Ledger(tmp_path) as ledger:
        projection = ledger.snapshot()
        assert projection["quota"]["qodercli"]["state"] == "exhausted"
        assert projection["quota"]["qodercli"]["source"] == "adapter_error"
    events = _events(tmp_path)
    assert any(event["type"] == "quota.signal" and event["data"]["agent"] == "qodercli" for event in events)


def test_no_agent_ready_blocks_task(tmp_path):
    qoder = FakeAdapter(
        "qodercli", probe={"ok": False, "status": "BLOCKED_NOT_INSTALLED", "detail": "missing"}, replies=[]
    )
    copilot = FakeAdapter(
        "copilot", probe={"ok": False, "status": "BLOCKED_NOT_LOGGED_IN", "detail": "login"}, replies=[]
    )
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})
    assert summary["state"] == "blocked"
    assert summary["exit_code"] == 3
    assert qoder.resume_calls == [] and copilot.resume_calls == []
    assert summary["probes"]["qodercli"]["status"] == "BLOCKED_NOT_INSTALLED"
    events = _events(tmp_path)
    probes = [event["data"] for event in events if event["type"] == "decision.recorded" and event["data"]["kind"] == "probe"]
    assert [item["outcome"] for item in probes] == ["BLOCKED_NOT_INSTALLED", "BLOCKED_NOT_LOGGED_IN"]


def test_budget_exhausted_blocks_before_dispatch(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder}, budget="0.001")
    assert summary["state"] == "blocked"
    assert summary["exit_code"] == 3
    assert qoder.resume_calls == []
    events = _events(tmp_path)
    states = [event["data"] for event in events if event["type"] == "task.state"]
    assert states[-1]["state"] == "blocked"
    assert "budget exhausted" in states[-1]["reason"]


# ---------------------------------------------------------------------------
# Recovery: re-running with --task-id resumes a non-terminal task
# ---------------------------------------------------------------------------


def test_resume_continues_blocked_task_with_remaining_agent(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "UNKNOWN", "text": "", "error": "killed"}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    first = _run(tmp_path, {"qodercli": qoder, "copilot": copilot}, max_attempts=1)
    assert first["state"] == "blocked"
    task_id = first["task_id"]

    second = _run(tmp_path, {"qodercli": qoder, "copilot": copilot}, task_id=task_id)
    assert second["state"] == "verified"
    assert second["exit_code"] == 0
    assert second["criteria"] == CRITERIA  # restored from the ledger
    assert qoder.probe_calls == 1  # already attempted -> not probed again
    assert len(qoder.resume_calls) == 1
    assert len(copilot.resume_calls) == 1
    with Ledger(tmp_path) as ledger:
        projection = ledger.snapshot()
        attempts = sorted(projection["attempts"].values(), key=lambda item: item["fencing_token"])
        assert [item["agent"] for item in attempts] == ["qodercli", "copilot"]
        assert [item["outcome"] for item in attempts] == ["unknown", "succeeded"]
        assert [item["fencing_token"] for item in attempts] == [1, 2]
    events = _events(tmp_path)
    recover = [event for event in events if event["type"] == "decision.recorded" and event["data"]["kind"] == "recover"]
    assert len(recover) == 1
    assert "qodercli" in recover[0]["data"]["rationale"]


def test_resume_closes_abandoned_attempt_after_driver_loss(tmp_path):
    with Ledger(tmp_path) as ledger:
        ledger.append(
            "task.created",
            actor="workbuddyai",
            idem_key="task:T-DEAD:created",
            data={
                "task_id": "T-DEAD",
                "goal": GOAL,
                "acceptance": ACCEPTANCE,
                "budget": {"wall_clock_s": 300.0},
                "agents": ["qodercli", "copilot"],
                "criteria": CRITERIA,
            },
        )
        ledger.append("task.state", actor="workbuddyai", idem_key="task:T-DEAD:ready",
                      data={"task_id": "T-DEAD", "state": "ready"})
        ledger.append(
            "attempt.started",
            actor="workbuddyai",
            idem_key="task:T-DEAD:attempt:1:started",
            data={"attempt_id": "T-DEAD-a1", "task_id": "T-DEAD", "agent": "qodercli", "transport": "cli",
                  "session_id": None, "fencing_token": 1},
        )
        ledger.append("task.state", actor="workbuddyai", idem_key="task:T-DEAD:dispatched",
                      data={"task_id": "T-DEAD", "state": "dispatched", "attempt_id": "T-DEAD-a1"})
        ledger.append("message.queued", actor="workbuddyai", idem_key="task:T-DEAD:m1",
                      data={"message_id": "T-DEAD-m1", "task_id": "T-DEAD", "attempt_id": "T-DEAD-a1",
                            "agent": "qodercli", "text": build_prompt(GOAL, ACCEPTANCE)})

    qoder = FakeAdapter("qodercli", replies=[])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot}, task_id="T-DEAD")

    assert summary["state"] == "verified"
    assert qoder.resume_calls == []  # never re-sends to the abandoned attempt's agent
    assert len(copilot.resume_calls) == 1
    with Ledger(tmp_path) as ledger:
        projection = ledger.snapshot()
        abandoned = projection["attempts"]["T-DEAD-a1"]
        assert abandoned["outcome"] == "unknown"
        assert abandoned["fenced"] is True
        assert "recovering driver" in abandoned["detail"]
        attempts = sorted(projection["attempts"].values(), key=lambda item: item["fencing_token"])
        assert [(a["agent"], a["fencing_token"], a["outcome"]) for a in attempts] == [
            ("qodercli", 1, "unknown"),
            ("copilot", 2, "succeeded"),
        ]
        assert projection["tasks"]["T-DEAD"]["state"] == "verified"


def test_resume_refuses_terminal_task_and_mismatched_arguments(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder})
    task_id = summary["task_id"]
    with pytest.raises(ValueError, match="already terminal"):
        _run(tmp_path, {"qodercli": qoder}, task_id=task_id)

    # a non-terminal task (blocked after UNKNOWN) is the one that can be resumed
    stuck = FakeAdapter("qodercli", replies=[{"receipt": "UNKNOWN", "text": ""}])
    first = _run(tmp_path, {"qodercli": stuck}, task_id="T-OTHER")
    assert first["state"] == "blocked"
    with pytest.raises(ValueError, match="different goal"):
        _run(tmp_path, {"qodercli": stuck}, task_id="T-OTHER", goal="another goal")
    with pytest.raises(ValueError, match="created with agents"):
        _run(tmp_path, {"qodercli": stuck, "copilot": FakeAdapter("copilot")}, task_id="T-OTHER")
    with pytest.raises(ValueError, match="created with criteria"):
        _run(tmp_path, {"qodercli": stuck}, task_id="T-OTHER", criteria=["contains:别的"])
    with pytest.raises(ValueError, match="not a directory"):
        run_task(
            tmp_path / "missing",
            goal=GOAL,
            acceptance=ACCEPTANCE,
            agents=["qodercli"],
            budget="5m",
            criteria=list(CRITERIA),
            adapter_factory=_factory({"qodercli": stuck}),
        )


# ---------------------------------------------------------------------------
# Ledger durability / reporting / CLI wiring
# ---------------------------------------------------------------------------


def test_ledger_replay_matches_index_after_run(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": "一行"}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})
    assert summary["state"] == "verified"

    with Ledger(tmp_path) as ledger:
        before = ledger.snapshot()
        index = ledger.index_path
    index.unlink()
    with Ledger(tmp_path) as ledger:
        after = ledger.snapshot()
        assert ledger.index_matches_log() is True
        assert ledger.replay_from_log() == after
    assert after == before


def test_runtime_status_reports_tasks_attempts_and_evidence(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": "一行"}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})
    report = runtime_status(tmp_path)
    assert report["schema"] == "aep-runtime-status-v1"
    task = report["tasks"][summary["task_id"]]
    assert task["state"] == "verified"
    assert [item["agent"] for item in task["attempts"]] == ["qodercli", "copilot"]
    assert [item["outcome"] for item in task["attempts"]] == ["failed", "succeeded"]
    assert {item["kind"] for item in task["evidence"]} == {"cli.reply", "acceptance.check"}
    assert report["diagnostics"] == []


def test_cli_parser_registers_do_and_runtime_status(tmp_path):
    parser = build_parser()
    args = parser.parse_args(
        [
            "do",
            "--goal", GOAL,
            "--acceptance", ACCEPTANCE,
            "--agents", "qodercli,copilot",
            "--budget", "20m",
            "--workspace", str(tmp_path),
            "--criteria", "min_lines:3",
            "--criteria", "contains:结论",
            "--task-id", "T1",
        ]
    )
    assert args.func is run_do
    assert args.agents == ["qodercli,copilot"]
    assert args.criteria == ["min_lines:3", "contains:结论"]
    assert args.task_id == "T1"
    assert args.budget == "20m"

    status_args = parser.parse_args(["runtime-status", "--workspace", str(tmp_path)])
    assert status_args.func is run_runtime_status


def test_cli_run_do_reports_invalid_arguments_as_exit_two(tmp_path, capsys):
    parser = build_parser()
    args = parser.parse_args(
        ["do", "--goal", "g", "--acceptance", "a", "--agents", "no-such-agent", "--workspace", str(tmp_path)]
    )
    code = run_do(args)
    assert code == 2
    captured = capsys.readouterr()
    assert "no-such-agent" in captured.err
    assert not (tmp_path / "runtime" / "events.jsonl").exists()


def test_cli_runtime_status_prints_json(tmp_path, capsys):
    parser = build_parser()
    args = parser.parse_args(["runtime-status", "--workspace", str(tmp_path)])
    assert run_runtime_status(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "aep-runtime-status-v1"
    assert payload["tasks"] == {}
