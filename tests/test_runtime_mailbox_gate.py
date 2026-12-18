"""``aep do`` mailbox gate: unread letters ride with the task and must be ACKed.

Each test names the production change that would make it fail:
- dropping the in-band injection from the prompt (test 1)
- writing a read receipt without an ``ACK <id>`` line in the reply (test 2)
- marking mail read from file presence instead of from the reply (test 3)
- silently accepting a mailbox agent with no coordination root (test 4)
- dropping the unreadable-letter report (test 5)
- accepting ``--mailbox-root`` without ``--mailbox-agent`` (tests 4, 6)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_evolution_protocol.cli import build_parser, run_do
from agent_evolution_protocol.runtime.do_runner import run_task
from test_runtime_do import ACCEPTANCE, CRITERIA, GOAL, GOOD_REPLY, FakeAdapter, _factory

MAIL_A = "20261218T143823341227Z-2f748fd9"
MAIL_B = "20261217T010203040506Z-0a1b2c3d"


def make_coord(base: Path, agent: str = "qoder", *message_ids: str) -> Path:
    coord = base / "coordination"
    (coord / "messages" / agent).mkdir(parents=True, exist_ok=True)
    (coord / "acks" / agent).mkdir(parents=True, exist_ok=True)
    for message_id in message_ids:
        (coord / "messages" / agent / f"{message_id}.json").write_text(
            json.dumps({
                "id": message_id, "at": "2026-12-18T14:00:00Z", "sender": "codex",
                "to": agent, "topic": "T-MAIL", "kind": "proposal",
                "text": "请评审这个方案并给出结论",
            }, ensure_ascii=False),
            encoding="utf-8",
        )
    return coord


def _run(workspace: Path, adapters: dict, **overrides) -> dict:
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


def _events(workspace: Path) -> list[dict]:
    path = workspace / "runtime" / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_unread_letters_are_injected_and_acked_from_the_reply(tmp_path):
    coord = make_coord(tmp_path, "qoder", MAIL_A, MAIL_B)
    reply = GOOD_REPLY + f"\nACK {MAIL_A} | 已读，采纳\n- **ACK {MAIL_B}**: 已读，转交"
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": reply}])
    summary = _run(tmp_path, {"qodercli": qoder}, mailbox_agent="qoder")

    assert summary["state"] == "verified"
    prompt = qoder.resume_calls[0]["prompt"]
    assert "未读信箱" in prompt and MAIL_A in prompt and MAIL_B in prompt
    assert prompt.index(MAIL_A) < prompt.index("任务目标")
    assert "ACK <信件id> | <一句话处置>" in prompt

    attempt_id = summary["attempts"][0]["attempt_id"]
    mailbox = summary["attempts"][0]["mailbox"]
    assert mailbox == {"agent": "qoder", "injected": [MAIL_B, MAIL_A],
                       "acked": [MAIL_B, MAIL_A], "missing": []}
    for message_id in (MAIL_A, MAIL_B):
        ack = json.loads((coord / "acks" / "qoder" / f"{message_id}.json").read_text(encoding="utf-8"))
        assert ack["via"] == "aep do"
        assert ack["task_id"] == summary["task_id"]
        assert ack["attempt_id"] == attempt_id
        assert ack["reply_sha256"] == summary["attempts"][0]["text_sha256"]
        assert ack["execution_proven"] is False
        assert ack["disposition"]

    events = _events(tmp_path)
    mail_evidence = [e for e in events if e["type"] == "evidence.recorded"
                     and e["data"]["kind"] == "mail.ack"]
    assert len(mail_evidence) == 1
    assert mail_evidence[0]["data"]["verdict"] == "AGENT_ACK"
    assert mail_evidence[0]["data"]["evidence_id"] == f"{attempt_id}-mail"
    decisions = [e["data"] for e in events if e["type"] == "decision.recorded"
                 and e["data"]["kind"] == "mailbox"]
    assert decisions and decisions[0]["outcome"] == "acked"

    # acked letters are no longer injected into the next task
    second = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    again = _run(tmp_path, {"qodercli": second}, mailbox_agent="qoder", task_id="T-NEXT")
    assert again["state"] == "verified"
    assert "未读信箱" not in second.resume_calls[0]["prompt"]


def test_reply_without_ack_fails_the_task_and_leaves_letters_unread(tmp_path):
    coord = make_coord(tmp_path, "qoder", MAIL_A)
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder}, mailbox_agent="qoder")

    assert summary["state"] == "failed"
    assert summary["exit_code"] == 1
    assert summary["attempts"][0]["acceptance"]["passed"] is False
    assert any("mailbox: unread mail not acknowledged" in f
               for f in summary["attempts"][0]["acceptance"]["failures"])
    assert summary["attempts"][0]["mailbox"]["missing"] == [MAIL_A]
    assert list((coord / "acks" / "qoder").glob("*.json")) == []

    events = _events(tmp_path)
    mail_evidence = [e for e in events if e["type"] == "evidence.recorded"
                     and e["data"]["kind"] == "mail.ack"]
    assert mail_evidence and mail_evidence[0]["data"]["verdict"] == "UNVERIFIED"
    decisions = [e["data"] for e in events if e["type"] == "decision.recorded"
                 and e["data"]["kind"] == "mailbox"]
    assert decisions and decisions[0]["outcome"] == "unacked"


def test_retry_reinjects_the_still_unread_letter_until_acked(tmp_path):
    coord = make_coord(tmp_path, "qoder", MAIL_A)
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    copilot = FakeAdapter(
        "copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY + f"\nACK {MAIL_A} | 已读，采纳"}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot}, mailbox_agent="qoder")

    assert summary["state"] == "verified"
    assert [a["outcome"] for a in summary["attempts"]] == ["failed", "succeeded"]
    # both attempts were shown the same still-unread letter
    assert MAIL_A in qoder.resume_calls[0]["prompt"]
    assert MAIL_A in copilot.resume_calls[0]["prompt"]
    assert summary["attempts"][0]["mailbox"]["missing"] == [MAIL_A]
    assert summary["attempts"][1]["mailbox"]["acked"] == [MAIL_A]

    ack_files = list((coord / "acks" / "qoder").glob("*.json"))
    assert len(ack_files) == 1
    ack = json.loads(ack_files[0].read_text(encoding="utf-8"))
    assert ack["attempt_id"] == summary["attempts"][1]["attempt_id"]


def test_mailbox_agent_without_a_coordination_root_is_a_loud_error(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    with pytest.raises(ValueError, match="no coordination root"):
        _run(tmp_path, {"qodercli": qoder}, mailbox_agent="qoder")
    coord = make_coord(tmp_path / "elsewhere", "qoder", MAIL_A)
    with pytest.raises(ValueError, match="requires --mailbox-agent"):
        _run(tmp_path, {"qodercli": qoder}, mailbox_roots=[coord])


def test_explicit_mailbox_root_and_unreadable_letter_report(tmp_path):
    coord = make_coord(tmp_path / "elsewhere", "qoder", MAIL_A)
    (coord / "messages" / "qoder" / "20261216T000000000000Z-deadbeef.json").write_text(
        "{broken", encoding="utf-8")
    reply = GOOD_REPLY + f"\nACK {MAIL_A} | 已读"
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": reply}])
    summary = _run(tmp_path, {"qodercli": qoder}, mailbox_agent="qoder", mailbox_roots=[coord])
    assert summary["state"] == "verified"
    prompt = qoder.resume_calls[0]["prompt"]
    assert "1 封信件无法解析" in prompt
    assert summary["mailbox"] == {"agent": "qoder", "roots": [str(coord)]}
    assert (coord / "acks" / "qoder" / f"{MAIL_A}.json").is_file()


def test_cli_flags_reach_the_gate_and_errors_exit_2(tmp_path, capsys):
    parser = build_parser()
    args = parser.parse_args([
        "do", "--goal", "g", "--acceptance", "a", "--agents", "qodercli",
        "--workspace", str(tmp_path), "--mailbox-agent", "qoder",
    ])
    assert args.mailbox_agent == "qoder"
    assert args.mailbox_root == []
    assert run_do(args) == 2
    assert "no coordination root" in capsys.readouterr().err
