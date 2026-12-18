"""coord-live: serve / ask / wait / who / log and the mailbox integration.

Each test names the production change that would make it fail:
- a server that does not answer with a real mailbox reply + ACK + metrics (test 1)
- fabricating reply text when the adapter returns FAILED (test 2)
- ask not returning the reply it waited for, or losing the round trip (test 3)
- ask hanging for the full timeout when the target is not live (test 4)
- wait not waking on a concurrent publish or not acking with --ack (test 5)
- who not separating live presence from mailboxes nobody is listening to (test 6)
- coord-send not publishing to the live bus (test 7)
- missing required flags being accepted silently (test 8)
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_evolution_protocol.cli import ProtocolError, build_parser, coord_send
from agent_evolution_protocol.coordination import inbox_gate, live_channel
from agent_evolution_protocol.runtime import agent_server
from test_runtime_do import FakeAdapter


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


def start_serve(root: Path, adapter, **overrides):
    """Start ``agent_server.serve`` in a thread and wait for fresh presence."""
    kwargs = dict(
        agent="qoder", adapter_name="qodercli", workspace=root.parent,
        adapter_factory=lambda name: adapter, idle_timeout=10.0, max_messages=1,
        message_timeout=5.0, heartbeat_interval=0.05, ttl_s=2.0, poll_interval=0.02,
    )
    kwargs.update(overrides)
    box: dict = {}

    def target():
        try:
            box["summary"] = agent_server.serve(root, **kwargs)
        except BaseException as exc:  # surfaced by the caller
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        row = live_channel.presence_of(root, kwargs["agent"])
        if row and row["fresh"]:
            return thread, box
        time.sleep(0.02)
    raise AssertionError("serve did not register a fresh presence in time")


def finish(thread, box, timeout: float = 15.0) -> dict:
    thread.join(timeout=timeout)
    assert not thread.is_alive(), "serve thread did not exit"
    assert "error" not in box, box.get("error")
    return box["summary"]


def send_live(root: Path, *, sender="codex", receiver="qoder", topic="T-LIVE", text="在吗？"):
    message = live_channel.write_message(root, sender=sender, receiver=receiver,
                                         topic=topic, kind="question", text=text)
    event = live_channel.publish_message(root, message)
    return message, event


def test_serve_answers_a_live_message_with_mailbox_reply_ack_and_metrics(tmp_path, capsys):
    root = make_root(tmp_path)
    adapter = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": "这是即时回复"}])
    thread, box = start_serve(root, adapter)

    message, _ = send_live(root, text="现在几点？")
    summary = finish(thread, box)

    assert summary["processed"] == 1 and summary["exit_reason"] == "max_messages"
    prompt = adapter.resume_calls[0]["prompt"]
    assert "即时消息" in prompt and "现在几点？" in prompt and "codex" in prompt

    replies = list((root / "messages" / "codex").glob("*.json"))
    assert len(replies) == 1
    reply = json.loads(replies[0].read_text(encoding="utf-8"))
    assert reply["sender"] == "qoder" and reply["to"] == "codex"
    assert reply["kind"] == "result" and reply["in_reply_to"] == message["id"]
    assert reply["text"] == "这是即时回复"

    events = live_channel.read_events(root)
    reply_events = [e for e in events if e["kind"] == "reply"]
    assert len(reply_events) == 1
    assert reply_events[0]["to"] == "codex"
    assert reply_events[0]["in_reply_to"] == message["id"]
    assert reply_events[0]["message_id"] == reply["id"]
    assert reply_events[0]["receipt"] == "VISIBLE"

    ack = json.loads((root / "acks" / "qoder" / f"{message['id']}.json").read_text(encoding="utf-8"))
    assert ack["via"] == "coord-live serve"
    assert "VISIBLE" in ack["disposition"]
    assert ack["execution_proven"] is False
    assert inbox_gate.scan(root, "qoder")["unread"] == []

    metric = live_channel.last_metrics(root)["qoder"]
    assert metric["receipt"] == "VISIBLE"
    assert metric["in_reply_to"] == message["id"]
    assert metric["reply_chars"] == len("这是即时回复")
    assert metric["transport_latency_s"] is not None and metric["transport_latency_s"] >= 0
    assert metric["total_s"] >= metric["agent_latency_s"] >= 0

    presence = live_channel.presence_of(root, "qoder")
    assert presence["fresh"] is False and presence["state"] == "offline"


def test_serve_reports_failed_receipt_without_fabricating_a_reply(tmp_path):
    root = make_root(tmp_path)
    adapter = FakeAdapter("qodercli", replies=[{"receipt": "FAILED", "text": "", "error": "boom"}])
    thread, box = start_serve(root, adapter)

    message, _ = send_live(root, text="答一下")
    summary = finish(thread, box)

    assert summary["processed"] == 1
    assert summary["messages"][0]["receipt"] == "FAILED"
    reply_events = [e for e in live_channel.read_events(root) if e["kind"] == "reply"]
    assert len(reply_events) == 1
    assert reply_events[0]["receipt"] == "FAILED"
    assert reply_events[0]["error"] == "boom"
    assert reply_events[0]["text"] == ""
    assert reply_events[0]["message_id"] == ""
    assert list((root / "messages" / "codex").glob("*.json")) == []
    ack = json.loads((root / "acks" / "qoder" / f"{message['id']}.json").read_text(encoding="utf-8"))
    assert "FAILED" in ack["disposition"]
    assert live_channel.last_metrics(root)["qoder"]["reply_chars"] == 0


def test_ask_waits_for_reply_and_returns_it_with_latency(tmp_path, capsys):
    root = make_root(tmp_path)
    adapter = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": "OK-42"}])
    thread, box = start_serve(root, adapter)

    code, out = run_cli(
        capsys, "--coord-root", str(root), "coord-live", "ask",
        "--from", "codex", "--to", "qoder", "--topic", "T-ASK",
        "--text", "回我 OK", "--timeout", "10")

    assert code == 0
    assert out["replied"] is True and out["timed_out"] is False
    assert out["reply"]["text"] == "OK-42"
    assert out["reply"]["in_reply_to"] == out["message_id"]
    assert out["target"]["live"] is True
    assert out["waited_s"] < 10
    finish(thread, box)

    replies = list((root / "messages" / "codex").glob("*.json"))
    assert len(replies) == 1
    reply = json.loads(replies[0].read_text(encoding="utf-8"))
    assert reply["in_reply_to"] == out["message_id"] and reply["text"] == "OK-42"


def test_ask_fails_fast_when_the_target_is_not_live(tmp_path, capsys):
    root = make_root(tmp_path)
    code, out = run_cli(
        capsys, "--coord-root", str(root), "coord-live", "ask",
        "--from", "codex", "--to", "qoder", "--text", "有人吗")
    assert code == 4
    assert out["replied"] is False and out["timed_out"] is True
    assert out["target"]["live"] is False
    assert "coord-live serve" in out["target"]["hint"]
    assert out["waited_s"] < 1.5

    code, out = run_cli(
        capsys, "--coord-root", str(root), "coord-live", "ask",
        "--from", "codex", "--to", "qoder", "--text", "再等一下", "--timeout", "0.3")
    assert code == 4
    assert out["waited_s"] >= 0.25


def test_wait_wakes_on_a_publish_and_ack_flag_writes_receipts(tmp_path, capsys):
    root = make_root(tmp_path)

    def writer():
        time.sleep(0.2)
        send_live(root, text="醒醒")

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    code, out = run_cli(
        capsys, "--coord-root", str(root), "coord-live", "wait",
        "--agent", "qoder", "--timeout", "5", "--ack")
    thread.join(timeout=5)

    assert code == 0
    assert out["timed_out"] is False
    assert [e["text"] for e in out["events"]] == ["醒醒"]
    assert out["waited_s"] < 4
    message_id = out["events"][0]["message_id"]
    assert (root / "acks" / "qoder" / f"{message_id}.json").is_file()
    assert out["acked"] == [{"id": message_id, "written": True}]
    assert inbox_gate.scan(root, "qoder")["unread"] == []


def test_who_separates_live_presence_from_waiting_mailboxes(tmp_path, capsys):
    root = make_root(tmp_path)
    live_channel.heartbeat(root, "qoder", adapter="qodercli", ttl_s=5.0)
    live_channel.write_message(root, sender="codex", receiver="workbuddy3",
                               topic="T-OLD", kind="update", text="很久没人看")

    code, out = run_cli(capsys, "--coord-root", str(root), "coord-live", "who")
    assert code == 0
    rows = {row["agent"]: row for row in out["agents"]}
    assert rows["qoder"]["fresh"] is True and rows["qoder"]["adapter"] == "qodercli"
    assert rows["qoder"]["unread_count"] == 0
    assert isinstance(rows["qoder"]["wake_route"], bool)
    waiting = {row["agent"]: row for row in out["waiting"]}
    assert waiting["workbuddy3"]["unread_count"] == 1
    assert waiting["workbuddy3"]["presence"] == "unknown"
    assert out["summary"]["live"] == 1 and out["summary"]["waiting"] == 1

    live_channel.clear_presence(root, "qoder")
    code, out = run_cli(capsys, "--coord-root", str(root), "coord-live", "who")
    assert out["summary"]["live"] == 0 and out["summary"]["stale"] == 1
    rows = {row["agent"]: row for row in out["agents"]}
    assert rows["qoder"]["fresh"] is False and rows["qoder"]["state"] == "offline"
    # waiting means unread mail and nobody listening: qoder has no mail left
    assert {row["agent"] for row in out["waiting"]} == {"workbuddy3"}


def test_log_tails_events_and_coord_send_publishes_to_the_live_bus(tmp_path, capsys):
    root = make_root(tmp_path)
    args = build_parser().parse_args([
        "--coord-root", str(root), "coord-send",
        "--from", "codex", "--to", "qoder", "--topic", "T-SEND",
        "--kind", "update", "--text", "hello live",
    ])
    coord_send(args)
    sent = json.loads(capsys.readouterr().out)
    events = live_channel.read_events(root)
    assert len(events) == 1
    assert events[0]["kind"] == "message"
    assert events[0]["message_id"] == sent["id"]
    assert events[0]["text"] == "hello live"
    assert events[0]["sender"] == "codex" and events[0]["to"] == "qoder"

    live_channel.publish(root, kind="note", sender="qoder", to="codex", text="n1")
    live_channel.publish(root, kind="note", sender="qoder", to="codex", text="n2")
    code, out = run_cli(capsys, "--coord-root", str(root), "coord-live", "log", "--limit", "2")
    assert code == 0 and out["count"] == 2
    assert [e["text"] for e in out["events"]] == ["n1", "n2"]


def test_serve_keeps_a_sticky_session_across_two_messages(tmp_path):
    root = make_root(tmp_path)
    adapter = FakeAdapter("qodercli", replies=[
        {"receipt": "VISIBLE", "text": "first", "session_id": "sess-sticky-1"},
        {"receipt": "VISIBLE", "text": "second", "session_id": "sess-sticky-1"},
    ])
    thread, box = start_serve(root, adapter, max_messages=2, session_policy="sticky")

    first, _ = send_live(root, text="第一问")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not list((root / "messages" / "codex").glob("*.json")):
        time.sleep(0.02)
    second, _ = send_live(root, text="第二问")
    summary = finish(thread, box)

    assert summary["processed"] == 2
    assert adapter.resume_calls[0]["session_id"] is None
    assert adapter.resume_calls[1]["session_id"] == "sess-sticky-1"
    assert [row["message_id"] for row in summary["messages"]] == [first["id"], second["id"]]


def test_missing_required_flags_and_bad_roots_are_refused(tmp_path, capsys):
    root = make_root(tmp_path)
    with pytest.raises(ProtocolError):
        run_cli(capsys, "--coord-root", str(root), "coord-live", "serve", "--agent", "qoder")
    with pytest.raises(ProtocolError):
        run_cli(capsys, "--coord-root", str(root), "coord-live", "serve", "--adapter", "qodercli")
    with pytest.raises(ProtocolError):
        run_cli(capsys, "--coord-root", str(root), "coord-live", "ask", "--from", "codex", "--to", "qoder")
    with pytest.raises(ProtocolError):
        run_cli(capsys, "--coord-root", str(root), "coord-live", "ask",
                "--from", "qoder", "--to", "qoder", "--text", "self")
    with pytest.raises(ProtocolError):
        run_cli(capsys, "--coord-root", str(root), "coord-live", "wait")
    adapter = FakeAdapter("qodercli")
    with pytest.raises(ValueError):
        agent_server.serve(tmp_path / "not-a-root", agent="qoder", adapter_name="qodercli",
                           adapter_factory=lambda name: adapter)
