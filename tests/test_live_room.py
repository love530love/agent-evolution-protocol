"""Shared rooms: group chat beside the point-to-point mailbox.

Each test names the property that would break without it:
- room posts are durable, ordered and carry parsed @mentions (tests 1-2)
- reading is cursor-based and tolerates corrupt lines (test 3)
- read cursors are per agent and never move backwards (test 4)
- a room is a communication surface, not a mailbox or live-bus event, and it
  does not wake ``coord-live wait`` (test 5)
- the CLI posts, reads (with --ack), truncates and lists rooms (tests 6-7)
- ``coord-situation`` reports rooms and the viewer's unread room messages (test 8)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_evolution_protocol.cli import ProtocolError, build_parser
from agent_evolution_protocol.coordination import live_channel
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


def test_post_room_appends_ordered_messages_with_mentions(tmp_path):
    root = make_root(tmp_path)
    first = live_channel.post_room(root, "DEV", sender="Qoder", text="大家好 @workbuddyai 请看一下")
    second = live_channel.post_room(root, "dev", sender="copilot", text="@qoder @Copilot 收到；抄送 a@b.com")

    assert first["seq"] == 1 and second["seq"] == 2
    assert first["room"] == "dev" and second["room"] == "dev"
    assert first["sender"] == "qoder"
    assert first["mentions"] == ["workbuddyai"]
    assert second["mentions"] == ["qoder", "copilot"]  # e-mail-like a@b.com ignored
    assert first["id"].startswith("dev-00000001-")
    assert live_channel.read_room(root, "dev") == [first, second]


def test_post_room_rejects_bad_room_sender_and_empty_text(tmp_path):
    root = make_root(tmp_path)
    for bad in ("", "../escape", "bad name", "-leading", "a/b"):
        with pytest.raises(ValueError, match="invalid room name"):
            live_channel.normalize_room(bad)
    with pytest.raises(ValueError, match="body is empty"):
        live_channel.post_room(root, "dev", sender="qoder", text="   ")
    with pytest.raises(ValueError):
        live_channel.post_room(root, "dev", sender="Not An Agent", text="hi")
    assert not (root / "live" / "rooms").exists()


def test_read_room_after_cursor_and_corrupt_lines(tmp_path):
    root = make_root(tmp_path)
    for index in range(1, 4):
        live_channel.post_room(root, "dev", sender="qoder", text=f"m{index}")

    newer = live_channel.read_room(root, "dev", after_seq=1)
    assert [item["seq"] for item in newer] == [2, 3]
    assert live_channel.read_room(root, "missing") == []

    path = live_channel.room_path(root, "dev")
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write("{not json\n")
    messages, corrupt = live_channel.scan_room(root, "dev", 0)
    assert corrupt == 1
    assert [item["seq"] for item in messages] == [1, 2, 3]


def test_room_cursors_are_per_agent_and_never_move_backwards(tmp_path):
    root = make_root(tmp_path)
    live_channel.post_room(root, "dev", sender="qoder", text="m1")
    live_channel.post_room(root, "dev", sender="qoder", text="m2")

    overview = {row["room"]: row for row in live_channel.room_overview(root, viewer="workbuddyai")}
    assert overview["dev"]["messages"] == 2
    assert overview["dev"]["unread"] == 2
    assert overview["dev"]["read_seq"] == 0

    acked = live_channel.room_ack(root, "dev", "workbuddyai")
    assert acked["read_seq"] == 2 and acked["previous_seq"] == 0
    assert live_channel.room_cursor(root, "dev", "workbuddyai") == 2
    assert live_channel.room_cursor(root, "dev", "copilot") == 0

    backwards = live_channel.room_ack(root, "dev", "workbuddyai", upto=1)
    assert backwards["read_seq"] == 2  # never moves backwards

    live_channel.post_room(root, "dev", sender="qoder", text="m3")
    overview = {row["room"]: row for row in live_channel.room_overview(root, viewer="workbuddyai")}
    assert overview["dev"]["unread"] == 1
    assert overview["dev"]["last_text"] == "m3"
    assert overview["dev"]["last_sender"] == "qoder"


def test_room_is_not_a_mailbox_letter_and_does_not_wake_wait(tmp_path):
    root = make_root(tmp_path)
    live_channel.post_room(root, "dev", sender="qoder", text="@copilot 讨论一下")

    assert list((root / "messages").rglob("*")) == []
    assert live_channel.last_seq(root) == 0
    waited = live_channel.wait(root, "copilot", after_seq=0, timeout=0.1, poll_interval=0.02)
    assert waited["timed_out"] is True
    assert waited["events"] == []


def test_coord_live_room_cli_posts_reads_acks_and_lists(tmp_path, capsys):
    root = make_root(tmp_path)
    code, out = run_cli(
        capsys, "--coord-root", str(root), "coord-live", "room",
        "--room", "dev", "--from", "qoder", "--text", "@workbuddyai 请看一下方案")
    assert code == 0
    assert out["subaction"] == "post"
    assert out["message"]["seq"] == 1
    assert out["message"]["mentions"] == ["workbuddyai"]

    code, out = run_cli(
        capsys, "--coord-root", str(root), "coord-live", "room",
        "--room", "dev", "--agent", "workbuddyai", "--ack")
    assert code == 0
    assert out["subaction"] == "read"
    assert out["after"] == 0 and out["next"] == 1
    assert [m["text"] for m in out["messages"]] == ["@workbuddyai 请看一下方案"]
    assert out["acked"]["read_seq"] == 1

    # second read starts from the stored cursor: nothing new
    code, out = run_cli(
        capsys, "--coord-root", str(root), "coord-live", "room",
        "--room", "dev", "--agent", "workbuddyai")
    assert out["after"] == 1 and out["count"] == 0

    code, out = run_cli(
        capsys, "--coord-root", str(root), "coord-live", "room",
        "--agent", "workbuddyai")
    assert out["subaction"] == "list"
    assert out["summary"] == {"rooms": 1, "messages": 1, "unread": 0}
    assert out["rooms"][0]["room"] == "dev"

    code, out = run_cli(capsys, "--coord-root", str(root), "coord-live", "room")
    assert out["rooms"][0]["unread"] is None


def test_coord_live_room_cli_errors_and_limit(tmp_path, capsys):
    root = make_root(tmp_path)
    for index in range(1, 6):
        run_cli(capsys, "--coord-root", str(root), "coord-live", "room",
                "--room", "dev", "--from", "qoder", "--text", f"m{index}")

    code, out = run_cli(
        capsys, "--coord-root", str(root), "coord-live", "room",
        "--room", "dev", "--agent", "copilot", "--limit", "2")
    assert out["count"] == 2 and out["total"] == 5 and out["truncated"] is True
    assert [m["seq"] for m in out["messages"]] == [4, 5]
    assert out["next"] == 5

    with pytest.raises(ProtocolError, match="invalid room name"):
        run_cli(capsys, "--coord-root", str(root), "coord-live", "room",
                "--room", "../bad", "--agent", "copilot")
    with pytest.raises(ProtocolError, match="requires --from"):
        run_cli(capsys, "--coord-root", str(root), "coord-live", "room",
                "--room", "dev", "--text", "hello")
    with pytest.raises(ProtocolError, match="requires --agent"):
        run_cli(capsys, "--coord-root", str(root), "coord-live", "room",
                "--room", "dev", "--ack")


def test_situation_reports_rooms_and_viewer_unread(tmp_path):
    workspace = tmp_path / "ws"
    coord = workspace / "coordination"
    (coord / "messages").mkdir(parents=True)
    live_channel.post_room(coord, "dev", sender="qoder", text="@workbuddyai 先看方案 A")
    live_channel.post_room(coord, "dev", sender="copilot", text="我同意方案 A")
    live_channel.post_room(coord, "ops", sender="qoder", text="部署窗口 22:00")

    board = situation.build_situation(workspace, coord, viewer="workbuddyai")
    rooms = {row["room"]: row for row in board["rooms"]}
    assert set(rooms) == {"dev", "ops"}
    assert rooms["dev"]["messages"] == 2
    assert rooms["dev"]["unread"] == 2
    assert rooms["dev"]["last_sender"] == "copilot"
    assert board["viewer"]["unread_room_messages"] == 3
    assert board["summary"]["rooms"] == 2
    assert board["summary"]["unread_room_messages"] == 3

    live_channel.room_ack(coord, "dev", "workbuddyai")
    board = situation.build_situation(workspace, coord, viewer="workbuddyai")
    rooms = {row["room"]: row for row in board["rooms"]}
    assert rooms["dev"]["unread"] == 0
    assert rooms["ops"]["unread"] == 1
    assert board["summary"]["unread_room_messages"] == 1

    # no viewer: counts are reported as None, never invented as 0
    board = situation.build_situation(workspace, coord)
    assert all(row["unread"] is None for row in board["rooms"])
    assert board["summary"]["unread_room_messages"] == 0
