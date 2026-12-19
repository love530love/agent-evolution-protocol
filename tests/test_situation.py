"""Situation board and takeover tests.

Covers the answer to "can another agent see the whole board and take over at
any time":

* ``aep do`` writes a ``working`` presence heartbeat while an attempt is in
  flight and clears only its own attempt row when it ends;
* ``coord-situation`` merges runtime tasks, live presence, unread mail and
  legacy task states into one read-only board, and emits the exact
  ``aep do --task-id ...`` argv for each open task;
* a live worker is protected: resuming its task is refused unless
  ``--force-takeover`` is passed;
* a dead driver's task can be taken over with the emitted argv, and the
  mailbox identity recorded at task creation is reused on resume.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import agent_evolution_protocol.adapters as adapters_module
from agent_evolution_protocol.cli import build_parser, run_do
from agent_evolution_protocol.coordination import live_channel
from agent_evolution_protocol.runtime import situation
from agent_evolution_protocol.runtime.do_runner import run_task
from agent_evolution_protocol.runtime.ledger import Ledger

GOAL = "只读评审 README.md 并给出三条结论"
ACCEPTANCE = "给出三条结论，每条一行"
CRITERIA = ["min_lines:3", "contains:结论"]
GOOD_REPLY = "结论一：结构清晰\n结论二：缺少安装步骤\n结论三：示例可复现"


class FakeAdapter:
    def __init__(self, name, *, replies=None, on_resume=None):
        self.name = name
        self.transport = "cli"
        self._replies = list(replies or [])
        self._on_resume = on_resume
        self.resume_calls: list[dict] = []
        self.seen_presence: list[dict | None] = []
        self._seq = 0

    def probe(self, *, timeout=20.0):
        return {"ok": True, "status": "READY", "agent": self.name, "version": "fake-1.0", "detail": "fake"}

    def list_sessions(self, cwd=None):
        return []

    def resume(self, session_id, prompt, cwd=None, timeout=180.0):
        self.resume_calls.append({"session_id": session_id, "prompt": prompt,
                                  "cwd": None if cwd is None else str(cwd), "timeout": timeout})
        if self._on_resume is not None:
            self.seen_presence.append(self._on_resume())
        reply = self._replies.pop(0) if self._replies else {"receipt": "FAILED", "text": "", "error": "no scripted reply"}
        self._seq += 1
        sid = reply.get("session_id") or f"sess-{self.name}-{self._seq}"
        out = {"agent": self.name, "receipt": reply["receipt"], "text": reply.get("text", ""),
               "session_id": sid, "exit_code": 0, "duration_s": 0.01}
        if "error" in reply:
            out["error"] = reply["error"]
        return out

    def send(self, session_id, text, cwd=None, timeout=180.0):
        return self.resume(session_id, text, cwd=cwd, timeout=timeout)

    def read(self, session_id):
        return {"text": "", "at": None, "found": False}

    def observe(self, session_id, cwd=None):
        return {"alive": False, "state": "idle", "evidence": {}}


def _factory(adapters: dict[str, FakeAdapter]):
    def factory(agent, **kwargs):
        key = str(agent).strip().lower()
        if key not in adapters:
            raise ValueError(f"unknown cli adapter {agent!r}")
        return adapters[key]

    return factory


def _workspace(tmp_path: Path) -> tuple[Path, Path]:
    workspace = tmp_path / "ws"
    coord = workspace / "coordination"
    (coord / "messages").mkdir(parents=True)
    return workspace, coord


def _run(workspace: Path, adapters: dict[str, FakeAdapter], **overrides) -> dict:
    kwargs = dict(
        goal=GOAL,
        acceptance=ACCEPTANCE,
        agents=list(adapters),
        budget="5m",
        criteria=list(CRITERIA),
        adapter_factory=_factory(adapters),
    )
    kwargs.update(overrides)
    return run_task(workspace, **kwargs)


def _seed_dispatched(workspace: Path, task_id: str, *, mailbox_agent: str | None = None) -> None:
    """A task whose driver died mid-attempt: dispatched state, open attempt."""
    with Ledger(workspace) as ledger:
        created = {
            "task_id": task_id,
            "goal": GOAL,
            "acceptance": ACCEPTANCE,
            "budget": {"wall_clock_s": 300.0},
            "agents": ["qodercli", "copilot"],
            "criteria": CRITERIA,
        }
        if mailbox_agent:
            created["mailbox_agent"] = mailbox_agent
        ledger.append("task.created", actor="workbuddyai", idem_key=f"task:{task_id}:created", data=created)
        ledger.append("task.state", actor="workbuddyai", idem_key=f"task:{task_id}:ready",
                      data={"task_id": task_id, "state": "ready"})
        ledger.append(
            "attempt.started", actor="workbuddyai", idem_key=f"task:{task_id}:attempt:1:started",
            data={"attempt_id": f"{task_id}-a1", "task_id": task_id, "agent": "qodercli",
                  "transport": "cli", "session_id": None, "fencing_token": 1},
        )
        ledger.append("task.state", actor="workbuddyai", idem_key=f"task:{task_id}:dispatched",
                      data={"task_id": task_id, "state": "dispatched", "attempt_id": f"{task_id}-a1"})
        ledger.append(
            "message.queued", actor="workbuddyai", idem_key=f"task:{task_id}:m1",
            data={"message_id": f"{task_id}-m1", "task_id": task_id, "attempt_id": f"{task_id}-a1",
                  "agent": "qodercli", "text": "prompt"},
        )


def _task(board: dict, task_id: str) -> dict:
    return next(item for item in board["runtime"]["tasks"] if item["task_id"] == task_id)


# ---------------------------------------------------------------------------
# Board basics
# ---------------------------------------------------------------------------


def test_situation_on_empty_workspace_is_read_only(tmp_path):
    workspace, coord = _workspace(tmp_path)
    board = situation.build_situation(workspace, coord, viewer="workbuddyai")

    assert board["schema"] == "aep-situation-v1"
    assert board["runtime"]["present"] is False
    assert board["runtime"]["tasks"] == []
    assert board["summary"]["tasks"] == 0
    assert board["next"] == []
    assert board["viewer"] == {"agent": "workbuddyai", "unread_count": 0,
                               "unreadable_count": 0, "oldest_unread_at": "",
                               "unread_room_messages": 0, "unread_feed": 0,
                               "unread_user_instructions": 0,
                               "unread_assistant_replies": 0,
                               "unread_announcements": 0}
    assert board["feed"]["events"] == []
    assert board["roster"] == []
    # read-only: building the board must not create a ledger directory
    assert not (workspace / "runtime").exists()


def test_situation_reports_terminal_task_as_done(tmp_path):
    workspace, coord = _workspace(tmp_path)
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(workspace, {"qodercli": qoder})

    board = situation.build_situation(workspace, coord)
    row = _task(board, summary["task_id"])
    assert row["state"] == "verified"
    assert row["action"] == "done"
    assert row["needs_attention"] is False
    assert row["alive"] is False
    assert row["takeover_argv"] is None
    assert board["summary"]["terminal"] == 1
    assert board["next"] == []


# ---------------------------------------------------------------------------
# Working heartbeat during an attempt
# ---------------------------------------------------------------------------


def test_working_heartbeat_is_visible_during_attempt_and_cleared_after(tmp_path):
    workspace, coord = _workspace(tmp_path)
    seen: list[dict | None] = []
    qoder = FakeAdapter(
        "qodercli",
        replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}],
        on_resume=lambda: live_channel.presence_of(coord, "qoder"),
    )
    summary = _run(workspace, {"qodercli": qoder}, mailbox_agent="qoder", mailbox_roots=[coord])
    assert summary["state"] == "verified"

    attempt_id = summary["attempts"][0]["attempt_id"]
    row = qoder.seen_presence[0]
    assert row is not None
    assert row["state"] == "working"
    assert row["working"] is True
    assert row["alive"] is True
    assert row["fresh"] is False  # working is not "listening for asks"
    assert row["attempt_id"] == attempt_id
    assert row["task"] == summary["task_id"]
    assert row["adapter"] == "qodercli"

    after = live_channel.presence_of(coord, "qoder")
    assert after["state"] == "offline"
    assert after["alive"] is False


def test_stale_working_heartbeat_expires(tmp_path):
    workspace, coord = _workspace(tmp_path)
    live_channel.heartbeat(coord, "qoder", state="working", task="T-STALE",
                           attempt_id="T-STALE-a1", ttl_s=0.05)
    time.sleep(0.15)
    row = live_channel.presence_of(coord, "qoder")
    assert row["state"] == "working"
    assert row["working"] is False
    assert row["alive"] is False


# ---------------------------------------------------------------------------
# Live worker protection and forced takeover
# ---------------------------------------------------------------------------


def test_situation_marks_live_worker_wait_and_refuses_silent_takeover(tmp_path):
    workspace, coord = _workspace(tmp_path)
    _seed_dispatched(workspace, "T-LIVE", mailbox_agent="qoder")
    live_channel.heartbeat(coord, "qoder", state="working", adapter="qodercli",
                           task="T-LIVE", attempt_id="T-LIVE-a1", ttl_s=60.0)

    board = situation.build_situation(workspace, coord, viewer="workbuddyai")
    row = _task(board, "T-LIVE")
    assert row["alive"] is True
    assert row["action"] == "wait"
    assert row["requires_force"] is True
    assert row["needs_attention"] is True
    assert row["live"]["attempt_id"] == "T-LIVE-a1"
    argv = row["takeover_argv"]
    assert argv[:3] == ["aep", "do", "--workspace"]
    assert "--force-takeover" in argv
    assert argv[argv.index("--task-id") + 1] == "T-LIVE"
    assert argv[argv.index("--goal") + 1] == GOAL
    assert argv[argv.index("--acceptance") + 1] == ACCEPTANCE
    assert argv[argv.index("--agents") + 1] == "qodercli,copilot"
    assert argv[argv.index("--mailbox-agent") + 1] == "qoder"
    assert argv[argv.index("--mailbox-root") + 1] == str(coord)
    assert argv[argv.index("--actor") + 1] == "workbuddyai"
    assert board["next"][0]["action"] == "wait"
    assert board["next"][0]["requires_force"] is True

    # silent takeover of a live worker is refused before any attempt is opened
    qoder = FakeAdapter("qodercli")
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    with pytest.raises(ValueError, match="still alive"):
        _run(workspace, {"qodercli": qoder, "copilot": copilot}, task_id="T-LIVE")
    assert qoder.resume_calls == [] and copilot.resume_calls == []

    # explicit --force-takeover fences the live attempt and proceeds
    forced = _run(workspace, {"qodercli": qoder, "copilot": copilot}, task_id="T-LIVE",
                  force_takeover=True)
    assert forced["state"] == "verified"
    assert forced["forced_takeover"] == ["T-LIVE-a1"]
    assert qoder.resume_calls == []
    assert len(copilot.resume_calls) == 1
    with Ledger(workspace) as ledger:
        projection = ledger.snapshot()
        assert projection["attempts"]["T-LIVE-a1"]["outcome"] == "unknown"
        assert projection["attempts"]["T-LIVE-a1"]["fenced"] is True
        assert projection["tasks"]["T-LIVE"]["state"] == "verified"


# ---------------------------------------------------------------------------
# Dead driver: board emits an executable takeover command
# ---------------------------------------------------------------------------


def test_situation_emits_executable_takeover_for_dead_driver(tmp_path, capsys, monkeypatch):
    workspace, coord = _workspace(tmp_path)
    _seed_dispatched(workspace, "T-DEAD", mailbox_agent="qoder")
    # a stale working heartbeat must not count as alive
    live_channel.heartbeat(coord, "qoder", state="working", task="T-DEAD",
                           attempt_id="T-DEAD-a1", ttl_s=0.05)
    time.sleep(0.15)

    board = situation.build_situation(workspace, coord)
    row = _task(board, "T-DEAD")
    assert row["alive"] is False
    assert row["action"] == "takeover"
    assert row["requires_force"] is False
    argv = row["takeover_argv"]
    assert "--force-takeover" not in argv
    assert "--actor" not in argv  # no viewer given
    assert row["runnable_agents"] == ["copilot"]
    assert row["attempted_agents"] == ["qodercli"]

    # the emitted argv is accepted by the real parser and resumes the task
    qoder = FakeAdapter("qodercli")
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    fakes = {"qodercli": qoder, "copilot": copilot}
    monkeypatch.setattr(adapters_module, "get_adapter", lambda name, **kw: fakes[str(name).strip().lower()])
    parsed = build_parser().parse_args(argv[1:])
    exit_code = run_do(parsed)
    assert exit_code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["task_id"] == "T-DEAD"
    assert result["state"] == "verified"
    assert result["forced_takeover"] == []
    assert result["mailbox"]["agent"] == "qoder"
    assert qoder.resume_calls == []
    assert len(copilot.resume_calls) == 1


# ---------------------------------------------------------------------------
# Mailbox identity reuse on resume
# ---------------------------------------------------------------------------


def test_resume_reuses_recorded_mailbox_identity(tmp_path):
    workspace, coord = _workspace(tmp_path)
    stuck = FakeAdapter("qodercli", replies=[{"receipt": "UNKNOWN", "text": ""}])
    first = _run(workspace, {"qodercli": stuck, "copilot": FakeAdapter("copilot")},
                 mailbox_agent="qoder", mailbox_roots=[coord], max_attempts=1, task_id="T-MAIL")
    assert first["state"] == "blocked"
    assert first["mailbox"]["agent"] == "qoder"

    letter = live_channel.write_message(coord, sender="copilot", receiver="qoder",
                                        topic="handoff", kind="question", text="请确认接手范围")
    mid = letter["id"]
    copilot = FakeAdapter(
        "copilot",
        replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY + f"\nACK {mid} | 已确认接手范围"}],
    )
    # no mailbox_agent passed: the identity is recovered from task.created
    resumed = _run(workspace, {"qodercli": stuck, "copilot": copilot},
                   mailbox_roots=[coord], max_attempts=1, task_id="T-MAIL")
    assert resumed["state"] == "verified"
    assert resumed["mailbox"]["agent"] == "qoder"
    attempt = resumed["attempts"][0]
    assert attempt["agent"] == "copilot"
    assert attempt["mailbox"]["agent"] == "qoder"
    assert attempt["mailbox"]["injected"] == [mid]
    assert attempt["mailbox"]["acked"] == [mid]
    assert "请确认接手范围" in copilot.resume_calls[0]["prompt"]
    assert (coord / "acks" / "qoder" / f"{mid}.json").is_file()


# ---------------------------------------------------------------------------
# Legacy task states, unread mail and the CLI
# ---------------------------------------------------------------------------


def test_situation_includes_legacy_tasks_and_waiting_mailboxes(tmp_path):
    workspace, coord = _workspace(tmp_path)
    task_dir = coord / "task_states"
    task_dir.mkdir()
    (task_dir / "T-OLD.json").write_text(json.dumps({
        "task": "T-OLD",
        "owner": "qoder",
        "phase": "needs-review",
        "goal": "old task",
        "next_action": "等 qoder 复核",
        "human_required": False,
        "at": "2026-01-01T00:00:00Z",
        "stale_after_hours": 12,
    }, ensure_ascii=False), encoding="utf-8")
    letter = live_channel.write_message(coord, sender="workbuddyai", receiver="copilot",
                                        topic="question", kind="question", text="有人吗")
    board = situation.build_situation(workspace, coord, viewer="copilot")

    assert len(board["legacy_tasks"]) == 1
    legacy = board["legacy_tasks"][0]
    assert legacy["task"] == "T-OLD" and legacy["stale"] is True
    assert legacy["age_hours"] > 12

    assert board["viewer"]["unread_count"] == 1
    assert board["inbox"]["by_agent"]["copilot"]["unread"] == 1
    waiting = {item["agent"]: item for item in board["live"]["waiting"]}
    assert waiting["copilot"]["unread_count"] == 1
    assert waiting["copilot"]["presence"] == "unknown"

    next_legacy = [item for item in board["next"] if item["kind"] == "task_state"]
    assert len(next_legacy) == 1
    assert next_legacy[0]["action"] == "triage"
    assert next_legacy[0]["argv"] == ["aep", "--coord-root", str(coord), "coord-triage", "--agent", "qoder"]
    assert board["summary"]["legacy_open"] == 1
    assert board["summary"]["legacy_stale"] == 1
    assert board["summary"]["unread_total"] == 1
    assert waiting["copilot"]["oldest_unread_at"] == letter["at"]


def test_coord_situation_cli_prints_board(tmp_path, capsys):
    workspace, coord = _workspace(tmp_path)
    _seed_dispatched(workspace, "T-CLI")
    args = build_parser().parse_args([
        "--coord-root", str(coord), "coord-situation",
        "--workspace", str(workspace), "--agent", "workbuddyai", "--limit", "3",
    ])
    assert args.func(args) == 0
    board = json.loads(capsys.readouterr().out)
    assert board["schema"] == "aep-situation-v1"
    assert board["viewer"]["agent"] == "workbuddyai"
    assert board["runtime"]["present"] is True
    row = _task(board, "T-CLI")
    assert row["action"] == "takeover"
    assert row["takeover_argv"][row["takeover_argv"].index("--actor") + 1] == "workbuddyai"


def test_situation_lists_working_agent_in_live_block(tmp_path):
    workspace, coord = _workspace(tmp_path)
    _seed_dispatched(workspace, "T-WORK")
    live_channel.heartbeat(coord, "qoder", state="working", adapter="qodercli",
                           task="T-WORK", attempt_id="T-WORK-a1", ttl_s=60.0)
    board = situation.build_situation(workspace, coord)
    agents = {row["agent"]: row for row in board["live"]["agents"]}
    assert agents["qoder"]["alive"] is True
    assert agents["qoder"]["working"] is True
    assert agents["qoder"]["serving"] is False
    assert agents["qoder"]["task"] == "T-WORK"
    assert board["summary"]["working_agents"] == 1
    assert board["summary"]["alive_workers"] == 1
