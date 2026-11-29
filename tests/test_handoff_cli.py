"""Tests for the read-only ``python -m`` handoff CLI.

Every filesystem case uses a throwaway temp directory; no real collaboration
area, command-surface file or other agent's WIP is touched.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_evolution_protocol.coordination import role_contract
from agent_evolution_protocol.federation import command_handoff
from agent_evolution_protocol.federation.handoff_cli import main


REPO = Path(__file__).resolve().parents[1]
DOC = REPO / "docs" / "HANDOFF_UNDER_QUOTA.zh-CN.md"

BRIEF_ARGS = [
    "brief", "--role", "commander", "--from", "agent-a", "--to", "agent-b",
    "--reason", "quota exhausted",
]


def _stdout_json(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def test_cli_status_prints_json(tmp_path: Path, capsys):
    root = tmp_path / "coordination"

    code = main(["status", "--root", str(root)])
    report = _stdout_json(capsys)

    assert code == 0
    assert report["schema"] == command_handoff.SCHEMA
    assert report["seq"] == 0
    assert report["chain_valid"] is True
    assert set(report["roles"]) >= {"commander", "scout", "github", "builder"}
    assert report["roles"]["commander"]["state"] == "STANDBY"


def test_cli_brief_prints_structured_json(capsys):
    code = main(BRIEF_ARGS)
    brief = _stdout_json(capsys)

    assert code == 0
    assert brief["schema"] == role_contract.SCHEMA_BRIEF
    assert brief["role"] == "commander"
    assert brief["from_agent"] == "agent-a"
    assert brief["to_agent"] == "agent-b"
    assert brief["reason"] == "quota exhausted"
    assert brief["evidence_required"]
    assert "不构成授权" in brief["note"]
    assert brief == role_contract.handoff_brief(
        "commander", from_agent="agent-a", to_agent="agent-b",
        reason="quota exhausted")


def test_cli_missing_arguments_exits_with_error(capsys):
    with pytest.raises(SystemExit) as missing_option:
        main(["brief", "--role", "commander"])
    assert missing_option.value.code == 2
    assert "required" in capsys.readouterr().err

    with pytest.raises(SystemExit) as no_subcommand:
        main([])
    assert no_subcommand.value.code == 2


@pytest.mark.parametrize("field,value", [
    ("--from", "C:/Users/some-agent"),
    ("--to", "\\\\host\\share\\agent"),
    ("--reason", "/tmp/quota exhausted"),
])
def test_cli_brief_rejects_absolute_paths(field: str, value: str, capsys):
    argv = list(BRIEF_ARGS)
    argv[argv.index(field) + 1] = value

    with pytest.raises(SystemExit) as rejected:
        main(argv)

    assert rejected.value.code == 2
    assert "neutral text" in capsys.readouterr().err


def test_design_doc_contains_key_sections():
    text = DOC.read_text(encoding="utf-8")
    for token in (
        "为什么需要跨厂商指挥权接力",
        "额度信号 → 状态机 → 接手的完整链路",
        "大赛四角色实战映射表",
        "fail-closed 边界",
        "最小可复算命令",
        "能力卡（可照做）",
        "尚未真实落地的部分",
        "quota_exhausted",
        "credit_warning",
        "chain_valid",
    ):
        assert token in text, token


def test_cli_is_read_only_and_creates_nothing(tmp_path: Path, capsys):
    root = tmp_path / "coordination"

    assert main(["status", "--root", str(root)]) == 0
    assert main(BRIEF_ARGS) == 0
    capsys.readouterr()

    assert not root.exists(), "the CLI must not create or write a collaboration area"


def test_cli_corrupt_state_fails_closed(tmp_path: Path, capsys):
    state_dir = tmp_path / "coordination" / "command_handoff"
    state_dir.mkdir(parents=True)
    (state_dir / "state.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(SystemExit) as rejected:
        main(["status", "--root", str(tmp_path / "coordination")])

    assert rejected.value.code == 2
    assert "CORRUPT_STATE" in capsys.readouterr().err
