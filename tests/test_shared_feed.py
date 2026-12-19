"""Shared feed and migration tests.

Covers the answer to "can every agent in the coordination zone see the same
user instructions, model replies, announcements, progress and rooms, and take
over at any time":

* ``read_feed`` merges the conversation journal and live rooms into one
  chronological stream with per-agent unread counts (test 1);
* ``ack_feed`` advances the journal cursor and every room cursor, never
  backwards (test 2);
* category / room filters and validation (test 3);
* ``coord-feed`` CLI reads and acknowledges, and refuses ``--ack`` without an
  agent (test 4);
* ``discover_agents`` / ``roster`` find every trace and skip roles and proxies
  (test 5);
* ``migrate`` is a read-only dry run by default and writes exactly two things
  with ``apply=True`` (test 6);
* ``coord-migrate`` CLI applies and refreshes ``AEP_JOIN.md`` (test 7);
* ``coord-situation`` embeds the feed and roster and reports the viewer's
  unread breakdown (test 8).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_evolution_protocol.cli import ProtocolError, build_parser
from agent_evolution_protocol.coordination import (
    conversation_journal,
    live_channel,
    shared_feed,
)
from agent_evolution_protocol.runtime import situation


def make_root(tmp_path: Path) -> Path:
    root = tmp_path / "coordination"
    for folder in ("messages", "acks", "sessions"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    return root


def run_cli(capsys, *argv: str) -> tuple[int, dict | None]:
    args = build_parser().parse_args(list(argv))
    code = args.func(args)
    captured = capsys.readouterr()
    payload = json.loads(captured.out) if captured.out.strip() else None
    return (code if isinstance(code, int) else 0), payload


def _seed_journal(root: Path) -> dict:
    user = conversation_journal.append_event(
        root, room="agent-legion", actor="user", source="workbuddyai",
        kind="message", text="用户指令：所有 agent 都能看到这条指令")
    assistant = conversation_journal.append_event(
        root, room="agent-legion", actor="assistant", source="workbuddyai",
        kind="result", text="模型回复：已记录用户指令")
    notice = conversation_journal.append_event(
        root, room="agent-legion", actor="qoder", source="qoder",
        kind="message", text="【通报】新 Agent 加入")
    status = conversation_journal.append_event(
        root, room="agent-legion", actor="presence", source="presence-roster",
        kind="status", text="online")
    ack = conversation_journal.append_event(
        root, room="agent-legion", actor="qoder", source="qoder",
        kind="ack", text="ACK")
    return {"user": user, "assistant": assistant, "notice": notice,
            "status": status, "ack": ack}


def test_feed_merges_journal_and_rooms_with_categories(tmp_path):
    root = make_root(tmp_path)
    seeded = _seed_journal(root)
    live_channel.post_room(root, "dev", sender="copilot", text="@workbuddyai 方案 A 我来补测试")

    feed = shared_feed.read_feed(root, viewer="workbuddyai", limit=50)
    assert feed["schema"] == "aep-shared-feed-v1"
    assert feed["viewer"] == "workbuddyai"
    events = feed["events"]
    assert len(events) == 6
    by_category = {item["category"] for item in events}
    assert by_category == {"user_instruction", "assistant_reply", "announcement",
                           "status", "ack", "room_message"}
    user = next(item for item in events if item["category"] == "user_instruction")
    assert user["stream"] == "journal" and user["role"] == "user"
    assert user["id"] == seeded["user"]["id"]
    assert user["text"] == "用户指令：所有 agent 都能看到这条指令"
    assistant = next(item for item in events if item["category"] == "assistant_reply")
    assert assistant["role"] == "assistant"
    room = next(item for item in events if item["stream"] == "room")
    assert room["seq"] == 1 and room["actor"] == "copilot"
    assert room["mentions"] == ["workbuddyai"]

    assert feed["counts"]["total"] == 6
    assert feed["counts"]["returned"] == 6
    assert feed["counts"]["by_category"]["user_instruction"] == 1
    assert feed["counts"]["by_category"]["room_message"] == 1
    assert feed["unread"]["total"] == 6
    assert feed["unread"]["by_category"]["user_instruction"] == 1
    assert feed["unread"]["by_category"]["room_message"] == 1
    # chronological order: every timestamp is non-decreasing
    stamps = [item["at"] for item in events]
    assert stamps == sorted(stamps)
    # no viewer: unread is null, never invented as 0
    anonymous = shared_feed.read_feed(root)
    assert anonymous["viewer"] is None and anonymous["unread"] is None
    assert all("unread" not in item for item in anonymous["events"])


def test_feed_unread_and_ack_advance_journal_and_room_cursors(tmp_path):
    root = make_root(tmp_path)
    seeded = _seed_journal(root)
    live_channel.post_room(root, "dev", sender="copilot", text="第一条")
    live_channel.post_room(root, "dev", sender="qoder", text="第二条")

    feed = shared_feed.read_feed(root, viewer="workbuddyai", limit=50)
    assert feed["unread"]["total"] == 7

    receipt = shared_feed.ack_from_feed(root, "workbuddyai", feed)
    assert receipt["journal"]["through"] == seeded["ack"]["id"]
    assert receipt["journal"]["advanced"] is True
    assert len(receipt["rooms"]) == 1
    assert receipt["rooms"][0]["room"] == "dev"
    assert receipt["rooms"][0]["read_seq"] == 2
    assert receipt["rooms"][0]["advanced"] is True

    after = shared_feed.read_feed(root, viewer="workbuddyai", limit=50)
    assert after["unread"]["total"] == 0
    assert all(item["unread"] is False for item in after["events"])

    # the cursor never moves backwards
    stale = shared_feed.ack_feed(root, agent="workbuddyai",
                                 journal_through=seeded["user"]["id"])
    assert stale["journal"]["advanced"] is False
    assert stale["journal"]["through"] == seeded["ack"]["id"]
    assert conversation_journal.cursor_for(root, "workbuddyai") == seeded["ack"]["id"]


def test_feed_filters_category_room_and_validation(tmp_path):
    root = make_root(tmp_path)
    _seed_journal(root)
    live_channel.post_room(root, "dev", sender="copilot", text="dev 消息")
    live_channel.post_room(root, "ops", sender="qoder", text="ops 消息")

    only_user = shared_feed.read_feed(root, categories=["user_instruction"])
    assert [item["category"] for item in only_user["events"]] == ["user_instruction"]
    # counts stay global even when the view is filtered
    assert only_user["counts"]["total"] == 7
    assert only_user["counts"]["returned"] == 1

    dev = shared_feed.read_feed(root, room="dev")
    assert {item["room"] for item in dev["events"]} == {"dev"}
    assert len(dev["events"]) == 1

    journal_only = shared_feed.read_feed(root, include_rooms=False)
    assert all(item["stream"] == "journal" for item in journal_only["events"])
    assert journal_only["counts"]["by_category"]["room_message"] == 0

    limited = shared_feed.read_feed(root, limit=2)
    assert len(limited["events"]) == 2 and limited["counts"]["returned"] == 2

    with pytest.raises(ValueError, match="unknown category"):
        shared_feed.read_feed(root, categories=["bogus"])
    with pytest.raises(ValueError, match="limit"):
        shared_feed.read_feed(root, limit=0)
    with pytest.raises(ValueError, match="invalid room name"):
        shared_feed.read_feed(root, room="../escape")
    with pytest.raises(ValueError, match="invalid agent name"):
        shared_feed.read_feed(root, viewer="Not An Agent")


def test_coord_feed_cli_reads_and_acks(tmp_path, capsys):
    root = make_root(tmp_path)
    seeded = _seed_journal(root)
    live_channel.post_room(root, "dev", sender="copilot", text="room 消息")

    code, payload = run_cli(capsys, "--coord-root", str(root), "coord-feed",
                            "--agent", "qoder", "--limit", "2")
    assert code == 0
    assert payload["schema"] == "aep-shared-feed-v1"
    assert payload["viewer"] == "qoder"
    assert len(payload["events"]) == 2
    assert payload["acked"] is None
    assert payload["unread"]["total"] == 6

    with pytest.raises(ProtocolError, match="requires --agent"):
        run_cli(capsys, "--coord-root", str(root), "coord-feed", "--ack")

    code, payload = run_cli(capsys, "--coord-root", str(root), "coord-feed",
                            "--agent", "qoder", "--ack")
    assert code == 0
    assert payload["acked"]["journal"]["through"] == seeded["ack"]["id"]
    assert payload["acked"]["rooms"][0]["read_seq"] == 1
    assert "positional" in payload["ack_note"]

    code, payload = run_cli(capsys, "--coord-root", str(root), "coord-feed",
                            "--agent", "qoder", "--category", "user_instruction")
    assert code == 0
    assert [item["category"] for item in payload["events"]] == ["user_instruction"]
    assert payload["unread"]["total"] == 0


def test_discover_agents_and_roster_find_traces_and_skip_roles(tmp_path):
    root = make_root(tmp_path)
    (root / "sessions" / "qoder.json").write_text('{"agent": "qoder"}', encoding="utf-8")
    (root / "messages" / "codex").mkdir()
    (root / "messages" / "all").mkdir()
    (root / "task_states").mkdir()
    (root / "task_states" / "T-1.json").write_text(
        json.dumps({"task": "T-1", "owner": "doubao", "phase": "working"}), encoding="utf-8")
    (root / "claims" / "T-2").mkdir(parents=True)
    (root / "claims" / "T-2" / "owner.json").write_text(
        json.dumps({"task": "T-2", "agent": "workbuddyai"}), encoding="utf-8")
    (root / "presence" / "agents").mkdir(parents=True)
    (root / "presence" / "agents" / "codex.json").write_text(
        json.dumps({"agent": "codex", "state": "online"}), encoding="utf-8")
    (root / "presence" / "agents" / "proxy-codex.json").write_text(
        json.dumps({"agent": "proxy-codex", "state": "online"}), encoding="utf-8")
    conversation_journal.append_event(
        root, room="agent-legion", actor="user", source="workbuddyai",
        kind="message", text="用户指令")
    conversation_journal.append_event(
        root, room="agent-legion", actor="assistant", source="workbuddyai",
        kind="result", text="模型回复")
    conversation_journal.append_event(
        root, room="agent-legion", actor="hal", source="hal",
        kind="message", text="hal 通报")
    live_channel.post_room(root, "dev", sender="copilot", text="room 发言")

    discovered = shared_feed.discover_agents(root)
    assert discovered["qoder"] == ["session"]
    assert discovered["codex"] == ["mailbox", "presence"]
    assert discovered["doubao"] == ["task_state"]
    assert discovered["workbuddyai"] == ["claim", "journal"]
    assert discovered["hal"] == ["journal"]
    assert discovered["copilot"] == ["room"]
    # roles, the broadcast mailbox and presence proxies are not agents
    for name in ("user", "assistant", "presence", "all", "proxy-codex"):
        assert name not in discovered

    roster = {row["agent"]: row for row in shared_feed.roster(root)}
    assert roster["qoder"]["has_session"] is True
    assert roster["codex"]["has_mailbox"] is True
    assert roster["codex"]["presence"] == "online"
    assert roster["qoder"]["presence"] == "unknown"
    assert roster["qoder"]["unread_feed"] == 4  # 3 journal events + 1 room message, no cursor yet
    assert roster["qoder"]["situation_command"].endswith("coord-situation --agent qoder")
    assert roster["qoder"]["feed_command"].endswith("coord-feed --agent qoder")


def test_migrate_is_read_only_dry_run_and_apply_writes_two_things(tmp_path):
    root = make_root(tmp_path)
    (root / "sessions" / "qoder.json").write_text('{"agent": "qoder"}', encoding="utf-8")
    (root / "messages" / "codex").mkdir()
    seeded = _seed_journal(root)
    before_events = sorted(p.name for p in (root / "private_conversations" / "events").glob("*.json"))

    report = shared_feed.migrate(root, source="workbuddyai")
    assert report["verdict"] == "DRY_RUN"
    assert report["applied"] is False
    assert report["writes_performed"] == 0
    assert report["announcement"] is None
    assert not (root / "shared").exists()
    after_dry = sorted(p.name for p in (root / "private_conversations" / "events").glob("*.json"))
    assert after_dry == before_events
    assert {row["agent"] for row in report["agents"]} == {"codex", "qoder", "workbuddyai"}

    applied = shared_feed.migrate(root, apply=True, source="workbuddyai")
    assert applied["verdict"] == "ENROLLED"
    assert applied["applied"] is True
    assert applied["writes_performed"] == 2
    enrollment_path = root / "shared" / "enrollment.json"
    assert enrollment_path.is_file()
    enrollment = json.loads(enrollment_path.read_text(encoding="utf-8"))
    assert enrollment["schema"] == "aep-enrollment-v1"
    assert set(enrollment["agents"]) == {"codex", "qoder", "workbuddyai"}
    assert enrollment["shared_room"] == "agent-legion"
    event_id = applied["announcement"]["event_id"]
    assert enrollment["announcement_event_id"] == event_id
    event_file = root / "private_conversations" / "events" / f"{event_id}.json"
    assert event_file.is_file()
    event = json.loads(event_file.read_text(encoding="utf-8"))
    assert event["room"] == "agent-legion"
    assert event["actor"] == "workbuddyai" and event["kind"] == "message"
    assert "coord-situation" in event["text"] and "coord-feed" in event["text"]
    after_apply = sorted(p.name for p in (root / "private_conversations" / "events").glob("*.json"))
    assert len(after_apply) == len(before_events) + 1

    # the announcement is visible in the feed as an announcement
    feed = shared_feed.read_feed(root, viewer="codex")
    announcement = next(item for item in feed["events"] if item["id"] == event_id)
    assert announcement["category"] == "announcement"
    assert announcement["unread"] is True

    custom = shared_feed.migrate(root, apply=True, source="workbuddyai", text="自定义迁移通报")
    custom_event = json.loads(
        (root / "private_conversations" / "events" / f"{custom['announcement']['event_id']}.json")
        .read_text(encoding="utf-8"))
    assert custom_event["text"] == "自定义迁移通报"

    with pytest.raises(ValueError, match="text is empty"):
        shared_feed.migrate(root, apply=True, text="   ")
    with pytest.raises(ValueError, match="invalid agent name"):
        shared_feed.migrate(root, source="Not An Agent")


def test_coord_migrate_cli_apply_and_refresh_join(tmp_path, capsys):
    workspace = tmp_path / "ws"
    root = make_root(tmp_path)
    workspace.mkdir()
    (root / "sessions" / "qoder.json").write_text('{"agent": "qoder"}', encoding="utf-8")
    (workspace / ".aep").mkdir()
    (workspace / ".aep" / "workspace.json").write_text(json.dumps({
        "schema": "agent-evolution-workspace-v1",
        "workspace": str(workspace),
        "coord_root": str(root),
        "kernel_root": str(workspace / ".aep-kernel"),
        "default_task": "T-DEMO",
        "join_file": "AEP_JOIN.md",
    }), encoding="utf-8")
    (workspace / "AEP_JOIN.md").write_text("stale join file\n", encoding="utf-8")

    code, payload = run_cli(capsys, "--coord-root", str(root), "coord-migrate",
                            "--workspace", str(workspace), "--source", "workbuddyai")
    assert code == 0
    assert payload["verdict"] == "DRY_RUN"
    assert not (root / "shared").exists()
    assert (workspace / "AEP_JOIN.md").read_text(encoding="utf-8") == "stale join file\n"

    code, payload = run_cli(capsys, "--coord-root", str(root), "coord-migrate",
                            "--workspace", str(workspace), "--source", "workbuddyai",
                            "--apply", "--refresh-join")
    assert code == 0
    assert payload["verdict"] == "ENROLLED"
    assert payload["writes_performed"] == 2
    assert payload["join_file"] == str((workspace / "AEP_JOIN.md").resolve())
    join_text = (workspace / "AEP_JOIN.md").read_text(encoding="utf-8")
    assert "coord-feed" in join_text and "coord-situation" in join_text
    assert "stale join file" not in join_text
    assert "T-DEMO" in join_text
    assert (root / "shared" / "enrollment.json").is_file()


def test_situation_includes_feed_roster_and_viewer_unread_breakdown(tmp_path):
    workspace = tmp_path / "ws"
    root = make_root(tmp_path)
    seeded = _seed_journal(root)
    live_channel.post_room(root, "dev", sender="copilot", text="room 消息")
    (root / "sessions" / "qoder.json").write_text('{"agent": "qoder"}', encoding="utf-8")

    board = situation.build_situation(workspace, root, viewer="workbuddyai", limit=10)
    assert board["schema"] == "aep-situation-v1"
    assert [item["category"] for item in board["feed"]["events"]] == [
        "user_instruction", "assistant_reply", "announcement", "status", "ack", "room_message"]
    assert board["feed"]["counts"]["by_category"]["user_instruction"] == 1
    assert board["viewer"]["unread_feed"] == 6
    assert board["viewer"]["unread_user_instructions"] == 1
    assert board["viewer"]["unread_assistant_replies"] == 1
    assert board["viewer"]["unread_announcements"] == 1
    assert board["viewer"]["unread_room_messages"] == 1
    assert board["summary"]["agents"] == len(board["roster"])
    assert board["summary"]["feed_events"] == 6
    assert board["summary"]["unread_feed"] == 6
    roster = {row["agent"]: row for row in board["roster"]}
    assert "qoder" in roster and roster["qoder"]["has_session"] is True

    shared_feed.ack_feed(root, agent="workbuddyai",
                         journal_through=seeded["ack"]["id"], room_through={"dev": 1})
    board = situation.build_situation(workspace, root, viewer="workbuddyai", limit=10)
    assert board["viewer"]["unread_feed"] == 0
    assert board["viewer"]["unread_user_instructions"] == 0
    assert board["summary"]["unread_feed"] == 0

    # empty workspace: feed and roster are empty, and the board stays read-only
    empty_ws = tmp_path / "empty"
    empty_ws.mkdir()
    empty_board = situation.build_situation(empty_ws, empty_ws / "coordination",
                                            viewer="workbuddyai")
    assert empty_board["feed"]["events"] == []
    assert empty_board["roster"] == []
    assert empty_board["viewer"]["unread_feed"] == 0
    assert not (empty_ws / "runtime").exists()
