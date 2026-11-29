"""Regression tests for the relay-closure fixes (2026-11-22).

Two real defects found by an all-agent dispatch drill:
  1. relay_drill did not pass the sender's self-reported session_id to
     team_dispatch.create, so any sender with a session id was rejected with
     SENDER_SESSION_MISMATCH.
  2. handoff_worker inbox/accept only looked under the source package's
     messages directory, but team_dispatch writes the mailbox projection under
     the workspace coordination root, so a real handoff was invisible to a
     low-capability receiving agent.

These tests lock the fixes without fabricating any ACK or presence.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from agent_evolution_protocol.coordination import handoff_worker, relay_drill


def test_sender_session_read_from_own_presence(tmp_path):
    (tmp_path / "presence" / "agents").mkdir(parents=True)
    (tmp_path / "presence" / "agents" / "workbuddy.json").write_text(
        json.dumps({"agent": "workbuddy", "session_id": "wb-session-1"}), encoding="utf-8")
    assert relay_drill._sender_session(tmp_path, "workbuddy") == "wb-session-1"
    # No presence record -> empty, never invented.
    assert relay_drill._sender_session(tmp_path, "unknown") == ""


def test_build_legs_carries_sender_session(tmp_path):
    (tmp_path / "presence" / "agents").mkdir(parents=True)
    (tmp_path / "presence" / "agents" / "a.json").write_text(
        json.dumps({"agent": "a", "session_id": "sess-a"}), encoding="utf-8")
    (tmp_path / "presence" / "agents" / "b.json").write_text(
        json.dumps({"agent": "b"}), encoding="utf-8")
    legs = relay_drill.build_legs(["a", "b"], datetime.now(timezone.utc), root=tmp_path)
    by_sender = {leg["sender"]: leg for leg in legs}
    assert by_sender["a"]["session_id"] == "sess-a"
    assert by_sender["b"]["session_id"] == ""
    assert by_sender["a"]["target"] == "b" and by_sender["b"]["target"] == "a"


def test_inbox_finds_workspace_mailbox_projection(tmp_path):
    bridge_root = tmp_path / "src" / "pkg" / "coordination"
    bridge_root.mkdir(parents=True)
    (bridge_root / "messages" / "receiver").mkdir(parents=True)
    workspace_msgs = tmp_path / "coordination" / "messages" / "receiver"
    workspace_msgs.mkdir(parents=True)
    event_id = "D20261122T000000000000Z-abcdef123456"
    (workspace_msgs / f"{event_id}.json").write_text(json.dumps({
        "id": event_id, "kind": "delegation", "to": "receiver", "sender": "sender",
        "topic": "T", "text": "real work",
    }), encoding="utf-8")
    receipts = tmp_path / "coordination" / "delegation" / "receipts"
    receipts.mkdir(parents=True)
    (receipts / f"{event_id}.json").write_text(json.dumps({
        "id": event_id, "state": "MAILBOX_ONLY",
    }), encoding="utf-8")
    pending = handoff_worker.inbox(tmp_path / "coordination", bridge_root, agent="receiver")
    assert any(row["event_id"] == event_id for row in pending)


def test_accept_finds_workspace_mailbox_projection(tmp_path, monkeypatch):
    """accept() must see a mailbox written under the workspace root.

    We stub team_dispatch.acknowledge / presence.signal so this test asserts
    only the path fallback, never fabricating a real ACK in the workspace.
    """
    bridge_root = tmp_path / "src" / "pkg" / "coordination"
    bridge_root.mkdir(parents=True)
    (bridge_root / "messages" / "receiver").mkdir(parents=True)
    event_id = "D20261122T000000000001Z-abcdef123456"
    workspace_msgs = tmp_path / "coordination" / "messages" / "receiver"
    workspace_msgs.mkdir(parents=True)
    (workspace_msgs / f"{event_id}.json").write_text(json.dumps({
        "id": event_id, "kind": "delegation", "to": "receiver", "sender": "sender",
        "text": f"协作请求 {event_id}", "topic": "T",
    }), encoding="utf-8")
    inbox_dir = tmp_path / "coordination" / "delegation" / "inbox"
    inbox_dir.mkdir(parents=True)
    (inbox_dir / f"{event_id}.json").write_text(json.dumps({
        "id": event_id, "from": "sender", "to": "receiver", "task": "T",
        "priority": "normal", "reply_due_at": "2026-11-22T09:00:00+00:00",
    }), encoding="utf-8")
    analysis = tmp_path / "analysis.md"
    analysis.write_text("real analysis content", encoding="utf-8")

    monkeypatch.setattr(handoff_worker.presence, "signal", lambda *a, **k: None)
    monkeypatch.setattr(
        handoff_worker.team_dispatch, "acknowledge",
        lambda *a, **k: {"state": "AGENT_ACK", "reply": "stubbed"},
    )
    result = handoff_worker.accept_and_reply(
        tmp_path / "coordination", bridge_root, event_id=event_id, agent="receiver",
        session_id="sess-r", analysis_file=analysis,
    )
    assert result["state"] == "AGENT_ACK"
    assert len(result["sha256"]) == 64
