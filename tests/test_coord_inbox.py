"""coord-inbox: the command a dispatched agent runs to drain its mailbox.

Each test names the production change that would make it fail:
- listing mail without printing the full body (test 1)
- writing receipts from a plain read instead of ``--ack`` (test 1)
- acking without provenance or losing the other letters (tests 2, 3)
- ``--check`` never failing a non-clean mailbox (test 4)
- silently accepting an unknown id or a non-coordination root (test 5)
- the desktop block pointing at a command line that does not parse (test 6)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_evolution_protocol.cli import ProtocolError, build_parser, coord_inbox
from agent_evolution_protocol.coordination import inbox_gate

MAIL_A = "20261218T143823341227Z-2f748fd9"
MAIL_B = "20261217T010203040506Z-0a1b2c3d"


def make_root(base: Path, name: str = "coordination") -> Path:
    root = base / name
    for folder in ("messages", "acks", "sessions"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    return root


def write_mail(root: Path, agent: str, message_id: str, *, text: str, topic: str = "T-MAIL") -> None:
    folder = root / "messages" / agent
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{message_id}.json").write_text(json.dumps({
        "id": message_id, "at": "2026-12-18T14:00:00Z", "sender": "codex",
        "to": agent, "topic": topic, "kind": "proposal", "text": text,
    }, ensure_ascii=False), encoding="utf-8")


def run(capsys, *argv: str) -> tuple[int, dict]:
    args = build_parser().parse_args(["coord-inbox", *argv])
    code = coord_inbox(args)
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def test_listing_prints_every_unread_letter_in_full_and_writes_no_receipt(tmp_path, capsys):
    root = make_root(tmp_path)
    body = "请评审方案；关键结论在第三段：" + "很长的正文" * 30
    write_mail(root, "qoder", MAIL_A, text=body)
    write_mail(root, "qoder", MAIL_B, text="第二封")

    code, report = run(capsys, "--agent", "qoder", "--root", str(root))

    assert code == 0
    assert report["unread_count"] == 2
    assert [item["id"] for item in report["unread"]] == [MAIL_B, MAIL_A]
    assert report["unread"][1]["text"] == body  # full body, not the clipped prompt preview
    assert report["acked"] == []
    assert report["remaining"] == 2
    assert report["clean"] is False
    assert list((root / "acks" / "qoder").glob("*.json")) == []


def test_ack_writes_receipts_with_provenance_and_second_run_is_clean(tmp_path, capsys):
    root = make_root(tmp_path)
    write_mail(root, "qoder", MAIL_A, text="第一封", topic="T-A")
    write_mail(root, "qoder", MAIL_B, text="第二封", topic="T-B")

    code, report = run(capsys, "--agent", "qoder", "--root", str(root),
                       "--ack", "--disposition", "已读，按结论执行")

    assert code == 0
    assert [row["id"] for row in report["acked"]] == [MAIL_B, MAIL_A]
    assert all(row["written"] for row in report["acked"])
    assert report["remaining"] == 0
    assert report["clean"] is True
    for message_id, topic in ((MAIL_A, "T-A"), (MAIL_B, "T-B")):
        ack = json.loads((root / "acks" / "qoder" / f"{message_id}.json").read_text(encoding="utf-8"))
        assert ack["via"] == "coord-inbox --ack"
        assert ack["topic"] == topic
        assert ack["disposition"] == "已读，按结论执行"
        assert ack["execution_proven"] is False

    code, second = run(capsys, "--agent", "qoder", "--root", str(root))
    assert code == 0
    assert second["unread_count"] == 0 and second["clean"] is True


def test_ack_with_id_only_clears_the_named_letter(tmp_path, capsys):
    root = make_root(tmp_path)
    write_mail(root, "qoder", MAIL_A, text="第一封")
    write_mail(root, "qoder", MAIL_B, text="第二封")

    code, report = run(capsys, "--agent", "qoder", "--root", str(root), "--id", MAIL_A, "--ack")

    assert code == 0
    assert [row["id"] for row in report["acked"]] == [MAIL_A]
    assert report["remaining"] == 1
    assert (root / "acks" / "qoder" / f"{MAIL_A}.json").is_file()
    assert not (root / "acks" / "qoder" / f"{MAIL_B}.json").exists()


def test_check_exits_3_while_mail_is_waiting_and_0_when_clean(tmp_path, capsys):
    root = make_root(tmp_path)
    write_mail(root, "qoder", MAIL_A, text="待处理")

    code, report = run(capsys, "--agent", "qoder", "--root", str(root), "--check")
    assert code == 3 and report["clean"] is False

    code, report = run(capsys, "--agent", "qoder", "--root", str(root), "--ack", "--check")
    assert code == 0 and report["clean"] is True

    # a corrupt letter is not "clean" either
    (root / "messages" / "qoder" / f"{MAIL_B}.json").write_text("{not json", encoding="utf-8")
    code, report = run(capsys, "--agent", "qoder", "--root", str(root), "--check")
    assert code == 3
    assert len(report["unreadable"]) == 1
    assert report["unread_count"] == 0


def test_unknown_id_and_non_coordination_root_are_refused(tmp_path, capsys):
    root = make_root(tmp_path)
    write_mail(root, "qoder", MAIL_A, text="待处理")
    with pytest.raises(ProtocolError):
        run(capsys, "--agent", "qoder", "--root", str(root), "--id", MAIL_B, "--ack")
    with pytest.raises(ProtocolError):
        run(capsys, "--agent", "qoder", "--root", str(root), "--id", "not-an-id")
    with pytest.raises(ProtocolError):
        run(capsys, "--agent", "qoder", "--root", str(tmp_path / "nowhere"))


def test_desktop_block_instruction_parses_and_clears_the_mailbox(tmp_path, capsys):
    root = make_root(tmp_path)
    write_mail(root, "qoder", MAIL_A, text="请处理")
    items = inbox_gate.collect_unread([root], "qoder")
    block = inbox_gate.render_block(items, agent="qoder", mode="desktop", root=root)
    # the rendered instruction is the literal argv an agent is expected to run
    assert f"coord-inbox --agent qoder --ack" in block
    args = build_parser().parse_args(["--coord-root", str(root), "coord-inbox", "--agent", "qoder", "--ack"])
    assert coord_inbox(args) == 0
    capsys.readouterr()
    assert inbox_gate.collect_unread([root], "qoder") == []
