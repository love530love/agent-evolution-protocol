"""Sub-Agent Fan-Out contract: brief injection, neutral safety, evolution-loop handoff."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    evolution_loop, role_contract, roles_scaffold, shared_feed,
)
from agent_evolution_protocol.federation import handoff_cli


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
        "updated_at": "2026-12-24T00:00:00+00:00",
        "roles": {name: "commander" for name in commander},
        "pools": {
            "commander": list(commander),
            "executor": list(executor),
            "catfish": list(catfish),
        },
        "agents": {name: {"role": "commander"} for name in commander},
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _walk_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from _walk_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk_strings(item)


class TestHandoffBriefFanout:
    def test_fanout_is_optional_and_omitted_by_default(self):
        brief = role_contract.handoff_brief(
            "builder", from_agent="qoder", to_agent="codex", reason="takeover")
        assert "subagent_fanout" not in brief
        assert brief["schema"] == role_contract.SCHEMA_BRIEF

    def test_bool_true_enables_the_default_role_split(self):
        brief = role_contract.handoff_brief(
            "builder", from_agent="qoder", to_agent="codex", reason="hard task",
            subagent_fanout=True)
        fanout = brief["subagent_fanout"]
        assert fanout["schema"] == role_contract.SCHEMA_FANOUT
        assert fanout["required"] is True
        assert [row["id"] for row in fanout["roles"]] == [
            "implementer", "verifier", "self_critic"]
        assert all(row["duty"] for row in fanout["roles"])
        assert fanout["min_proof"]["per_role"] == 1
        assert fanout["min_proof"]["kinds"] == [
            "command_output", "test_result", "file_diff"]
        assert "session sandbox" in fanout["note"]

    def test_bool_false_includes_the_contract_as_recommended(self):
        brief = role_contract.handoff_brief(
            "builder", from_agent="qoder", to_agent="codex", reason="normal task",
            subagent_fanout=False)
        assert brief["subagent_fanout"]["required"] is False
        assert [row["id"] for row in brief["subagent_fanout"]["roles"]] == [
            "implementer", "verifier", "self_critic"]

    def test_object_overrides_roles_and_min_proof(self):
        brief = role_contract.handoff_brief(
            "builder", from_agent="qoder", to_agent="codex", reason="rebuild",
            subagent_fanout={
                "required": True,
                "roles": [
                    "implementer",
                    {"id": "verifier", "duty": "boundary regression checks"},
                    {"id": "self_critic", "duty": "try to break the claim"},
                    {"id": "implementer", "duty": "duplicate is dropped"},
                ],
                "min_proof": {"per_role": 2, "kinds": ["test_result", "file_diff"],
                              "note": "two reproducible checks per subagent"},
            })
        fanout = brief["subagent_fanout"]
        assert fanout["required"] is True
        assert [row["id"] for row in fanout["roles"]] == [
            "implementer", "verifier", "self_critic"]
        assert fanout["roles"][1]["duty"] == "boundary regression checks"
        assert fanout["min_proof"] == {
            "per_role": 2, "kinds": ["test_result", "file_diff"],
            "note": "two reproducible checks per subagent"}

    def test_min_proof_string_becomes_the_note(self):
        fanout = role_contract.subagent_fanout_spec(True, min_proof="one check per role")
        assert fanout["required"] is True
        assert fanout["min_proof"]["note"] == "one check per role"
        assert fanout["min_proof"]["per_role"] == 1

    def test_every_default_string_is_neutral_prose(self):
        brief = role_contract.handoff_brief(
            "builder", from_agent="qoder", to_agent="codex", reason="rebuild",
            subagent_fanout={"required": True})
        strings = list(_walk_strings(brief["subagent_fanout"]))
        assert strings
        for text in strings:
            assert role_contract._neutral(text, "fanout") == text

    @pytest.mark.parametrize("bad", [
        {"roles": [{"id": "implementer", "duty": "/etc/passwd"}]},
        {"roles": [{"id": "implementer", "duty": "rm -rf cache"}]},
        {"roles": [{"id": "implementer", "duty": "run cmd; then stop"}]},
        {"roles": "implementer"},
        {"roles": []},
        {"roles": ["unknown_role"]},
        {"roles": ["Bad Role"]},
        {"roles": [123]},
        {"min_proof": True},
        {"min_proof": {"per_role": 0}},
        {"min_proof": {"per_role": True}},
        {"min_proof": {"kinds": []}},
        {"min_proof": {"kinds": ["../escape"]}},
        {"min_proof": {"note": "curl https://example.invalid"}},
        {"min_proof": 7},
    ])
    def test_unsafe_or_malformed_fanout_is_refused(self, bad):
        with pytest.raises(ValueError):
            role_contract.handoff_brief(
                "builder", from_agent="qoder", to_agent="codex", reason="rebuild",
                subagent_fanout=bad)

    def test_non_bool_non_object_fanout_is_refused(self):
        with pytest.raises(ValueError):
            role_contract.handoff_brief(
                "builder", from_agent="qoder", to_agent="codex", reason="rebuild",
                subagent_fanout="required")
        with pytest.raises(ValueError):
            role_contract.handoff_brief(
                "builder", from_agent="qoder", to_agent="codex", reason="rebuild",
                subagent_fanout=["implementer"])


class TestEvolutionLoopFanout:
    def test_creative_destruction_handoff_requires_fanout(self, tmp_path):
        root = _root(tmp_path)
        _roles(root, executor=("qoder", "codex"), catfish=("claude",))
        for index in range(3):
            evolution_loop.record_agent_result(
                root, task_id="T7", agent="qoder", verified=False,
                reason=f"attempt {index} failed")
        report = evolution_loop.process(root, apply=True, threshold=3,
                                        now="2026-12-24T01:00:00+00:00")
        action = report["actions"][-1]
        assert action["type"] == evolution_loop.DESTRUCTION_ACTION
        assert action["status"] == "DESTRUCTION_EXECUTED"
        handoff = action["handoff"]
        assert handoff["subagent_fanout"]["required"] is True
        assert [row["id"] for row in handoff["subagent_fanout"]["roles"]] == [
            "implementer", "verifier", "self_critic"]
        destruction_path = root / "evolution" / "destructions" / f"{action['destruction_id']}.json"
        record = json.loads(destruction_path.read_text(encoding="utf-8"))
        assert record["handoff"]["subagent_fanout"]["required"] is True

    def test_catfish_challenge_feed_event_carries_fanout(self, tmp_path):
        root = _root(tmp_path)
        _roles(root)
        evolution_loop.record_agent_result(
            root, task_id="T7", agent="qoder", verified=True, evidence=["pytest -q: ok"])
        report = evolution_loop.process(root, apply=True)
        action = report["actions"][-1]
        assert action["type"] == evolution_loop.CHALLENGE_ACTION
        assert action["status"] == "CHALLENGE_CREATED"
        feed = shared_feed.read_feed(root, viewer="codex", categories=["announcement"])
        notice = feed["events"][-1]
        assert notice["raw_hook"]["type"] == evolution_loop.CHALLENGE_ACTION
        fanout = notice["raw_hook"]["subagent_fanout"]
        assert fanout["schema"] == role_contract.SCHEMA_FANOUT
        assert fanout["required"] is True


class TestTemplatesAndCli:
    def test_natural_join_text_states_the_fanout_contract(self, tmp_path):
        text = cli.natural_join_text(tmp_path, tmp_path / "coordination", tmp_path / ".aep-kernel")
        assert "subagent_fanout" in text
        assert "implementer" in text and "verifier" in text and "self_critic" in text
        assert "agent_result" in text
        assert "never claim" in text

    def test_workspace_init_agents_md_block_states_the_fanout_contract(self, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            cli.workspace_init(SimpleNamespace(
                workspace=str(workspace), coord_dir=None, kernel_dir=None,
                default_task="T1", agents_md=True))
        agents = (workspace / "AGENTS.md").read_text(encoding="utf-8")
        join = (workspace / "AEP_JOIN.md").read_text(encoding="utf-8")
        assert "AEP_JOIN.md" in agents
        assert "subagent_fanout" in agents
        assert "self_critic" in agents
        assert "subagent_fanout" in join

    def test_handoff_cli_flags_add_fanout(self):
        base = ["brief", "--role", "builder", "--from", "qoder", "--to", "codex",
                "--reason", "takeover"]
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            assert handoff_cli.main(base) == 0
        assert "subagent_fanout" not in json.loads(buffer.getvalue())

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            assert handoff_cli.main([*base, "--fanout"]) == 0
        payload = json.loads(buffer.getvalue())
        assert payload["subagent_fanout"]["required"] is False

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            assert handoff_cli.main([*base, "--require-fanout"]) == 0
        payload = json.loads(buffer.getvalue())
        assert payload["subagent_fanout"]["required"] is True
        assert [row["id"] for row in payload["subagent_fanout"]["roles"]] == [
            "implementer", "verifier", "self_critic"]
