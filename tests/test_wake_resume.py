"""Approval auto-resume: approved tokens flow from the feed into handoff briefs."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_evolution_protocol.coordination import (
    approvals, liveness_sentinel, policy_executor, role_contract, shared_feed,
    vision_grounding, wake_daemon,
)

WINDOW = vision_grounding.Region(x=0, y=0, width=1280, height=720)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _claim(root: Path, task: str, agent: str) -> None:
    folder = root / "claims" / task
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "owner.json").write_text(json.dumps({
        "task": task, "agent": agent, "at": "2026-12-23T00:00:00+00:00",
        "paths": [], "expires_at": "2999-01-01T00:00:00+00:00",
    }), encoding="utf-8")


def _block(task: str = "T7") -> dict:
    return {
        "schema": policy_executor.CONFIRMATION_BLOCK_SCHEMA,
        "kind": "NEEDS_CONFIRMATION", "state": "SUSPENDED_AWAITING_HUMAN",
        "step_index": 0, "operation": "type", "reason": "multiline_type",
        "rule": "floor", "floor": True, "policy": "smart",
        "question": "Type this multiline text?", "allow_label": "Type",
        "task": task, "window": "Windows Terminal",
    }


def _suspend(root: Path, *, task: str = "T7", owner: str = "qoder") -> str:
    if owner:
        _claim(root, task, owner)
    record = policy_executor.suspend_confirmation(root, _block(task), task=task)
    return record["approval_id"]


def _approval_notice(root: Path) -> dict:
    feed = shared_feed.read_feed(root, viewer="qoder", categories=["announcement"])
    rows = [item for item in feed["events"] if item.get("resume_hint")]
    assert len(rows) == 1
    return rows[0]


class TestResumeHintOnFeed:
    def test_approve_publishes_a_structured_resume_hint(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root, task="T7", owner="qoder")
        result = approvals.approve(root, ident, actor="human", note="go ahead")
        hint = {"approval_id": ident, "task_id": "T7", "target_agent": "qoder"}
        assert result["resume_hint"] == hint

        notice = _approval_notice(root)
        assert notice["id"] == result["feed_event_id"]
        assert notice["resume_hint"] == hint
        assert notice["raw_hook"]["resume_hint"] == hint
        assert notice["raw_hook"]["decision"] == approvals.APPROVED

        # coord-watch sees the same structured hint on the high-priority event.
        seen = {item["id"]: item for item in wake_daemon.high_priority_events(root, "qoder")}
        assert seen[result["feed_event_id"]]["resume_hint"] == hint

    def test_reject_carries_no_resume_hint(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root)
        result = approvals.reject(root, ident, actor="human", note="unsafe")
        assert result["resume_hint"] is None
        feed = shared_feed.read_feed(root, viewer="qoder", categories=["announcement"])
        notice = feed["events"][-1]
        assert "resume_hint" not in notice
        assert notice["raw_hook"]["resume_hint"] is None
        seen = {item["id"]: item for item in wake_daemon.high_priority_events(root, "qoder")}
        assert "resume_hint" not in seen[result["feed_event_id"]]

    def test_ownerless_task_has_an_empty_target_agent(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root, task="T7", owner="")
        result = approvals.approve(root, ident, actor="human")
        assert result["resume_hint"] == {
            "approval_id": ident, "task_id": "T7", "target_agent": ""}


class TestResumeHintValidation:
    def test_hint_is_only_valid_while_approved_unconsumed_and_targeted(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root, task="T7", owner="qoder")
        event = {"id": "e1", "category": "announcement", "text": "approved"}
        # Before approval the hint is absent from the feed; validate the
        # underlying status gate directly.
        event["resume_hint"] = {"approval_id": ident, "task_id": "T7", "target_agent": "qoder"}
        assert wake_daemon.resume_hint_for(root, "qoder", event) is None

        approvals.approve(root, ident, actor="human")
        assert wake_daemon.resume_hint_for(root, "qoder", event) == {
            "approval_id": ident, "task_id": "T7", "target_agent": "qoder"}
        assert wake_daemon.resume_hint_for(root, "codex", event) is None
        assert wake_daemon.resume_hint_for(root, "qoder", {"id": "e2"}) is None
        assert wake_daemon.resume_hint_for(root, "qoder", {
            "resume_hint": {"approval_id": "missing-id-123", "task_id": "T7",
                            "target_agent": "qoder"}}) is None

        approvals.consume_token(root, ident, task="T7", step_index=0,
                                operation="type", rule="floor")
        assert wake_daemon.resume_hint_for(root, "qoder", event) is None

    def test_wake_text_appends_the_resume_marker(self):
        event = {"category": "announcement", "id": "e1", "text": "approved"}
        resume = {"approval_id": "20261223T000000000000Z-abcdef12", "task_id": "T7"}
        line = wake_daemon.wake_text("qoder", event, resume=resume)
        assert "[resume approval_id=20261223T000000000000Z-abcdef12 task=T7]" in line
        plain = wake_daemon.wake_text("qoder", event)
        assert "[resume" not in plain

    def test_handoff_for_resume_builds_a_one_time_token_brief(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root, task="T7", owner="qoder")
        resume = {"approval_id": ident, "task_id": "T7", "target_agent": "qoder"}
        brief = wake_daemon.handoff_for_resume(
            "qoder", resume, event={"actor": "user", "category": "announcement"})
        assert brief["schema"] == role_contract.SCHEMA_BRIEF
        assert brief["to_agent"] == "qoder"
        assert brief["from_agent"] == "user"
        assert brief["approval_id"] == ident
        assert brief["task_id"] == "T7"
        assert brief["resume"]["approval_id"] == ident
        assert brief["resume"]["one_time"] is True

        fallback = wake_daemon.handoff_for_resume("qoder", resume)
        assert fallback["from_agent"] == "commander"


class TestWatchPassAutoResume:
    def _setup(self, tmp_path: Path):
        root = _root(tmp_path)
        ident = _suspend(root, task="T7", owner="qoder")
        approvals.approve(root, ident, actor="human")
        notice = _approval_notice(root)
        feed = shared_feed.read_feed(root, viewer="qoder", categories=["announcement"])
        handled = [item["id"] for item in feed["events"]
                   if item["id"] != notice["id"]]
        state = {"schema": wake_daemon.WATCH_SCHEMA,
                 "agents": {"qoder": {"handled": handled}}}
        return root, ident, notice, state

    def test_wake_carries_the_approved_token_into_the_brief(self, tmp_path):
        root, ident, notice, state = self._setup(tmp_path)
        calls = []

        def route(root, *, agent, text, event_id, workspace=None):
            calls.append((agent, text, event_id))
            return {"status": "DELIVERED", "event_id": event_id}

        summary = wake_daemon.watch_pass(
            root, now=1_800_000_000.0, state=state, route_fn=route,
            probe=lambda root, workspace=None, now=None: {
                "agents": [{"agent": "qoder", "state": "ONLINE_IDLE", "blocked": False}]})
        assert summary["woken"] == 1
        row = summary["results"][0]
        assert row["action"] == "woken"
        assert row["event"] == notice["id"]
        assert row["resume_hint"] == {
            "approval_id": ident, "task_id": "T7", "target_agent": "qoder"}
        brief = row["handoff"]
        assert brief["approval_id"] == ident
        assert brief["task_id"] == "T7"
        assert brief["resume"]["one_time"] is True
        assert len(calls) == 1
        assert calls[0][0] == "qoder"
        assert f"approval_id={ident}" in calls[0][1]

        # The injected token is a real one-time approval token.
        consumed = approvals.consume_token(
            root, brief["approval_id"], task=brief["task_id"], step_index=0,
            operation="type", rule="floor")
        assert consumed["status"] == approvals.CONSUMED
        event = {"id": notice["id"], "resume_hint": row["resume_hint"]}
        assert wake_daemon.resume_hint_for(root, "qoder", event) is None

    def test_dry_run_reports_the_resume_hint_without_waking(self, tmp_path):
        root, ident, notice, state = self._setup(tmp_path)
        calls = []

        def route(root, **kwargs):
            calls.append(kwargs)
            return {"status": "DELIVERED"}

        summary = wake_daemon.watch_pass(
            root, now=1_800_000_000.0, dry_run=True, state=state, route_fn=route,
            probe=lambda root, workspace=None, now=None: {
                "agents": [{"agent": "qoder", "state": "ONLINE_IDLE", "blocked": False}]})
        assert calls == []
        row = summary["results"][0]
        assert row["action"] == "dry-run"
        assert row["resume_hint"]["approval_id"] == ident
        assert "handoff" not in row


class TestPolicyExecutorWithBriefToken:
    def _executor(self, root: Path, calls: list, approval_id: str):
        return policy_executor.PolicyExecutor(
            lambda op, args: calls.append(op) or {"ok": True}, window=WINDOW,
            verify=lambda step: True, managed=True, platform="windows",
            focus_window="Windows Terminal",
            on_confirmation=lambda block: policy_executor.suspend_confirmation(
                root, block, task="T8"),
            approval_root=root, approval_id=approval_id)

    def test_brief_token_resumes_the_blocked_step_once(self, tmp_path):
        root = _root(tmp_path)
        plan = [{"name": "keypress", "keys": "ctrl+c"}]
        calls: list = []
        first = self._executor(root, calls, "").run(
            policy_executor.ScriptedPolicy(plan), task="T8")
        ident = first["confirmation"]["suspension"]["approval_id"]
        approvals.approve(root, ident, actor="human")

        brief = wake_daemon.handoff_for_resume(
            "qoder", {"approval_id": ident, "task_id": "T8"})
        resumed = self._executor(root, calls, brief["approval_id"]).run(
            policy_executor.ScriptedPolicy(plan), task=brief["task_id"])
        assert resumed["state"] == "COMPLETED"
        assert calls == ["keys"]
        assert resumed["approval_consumed"]["approval_id"] == ident

        replay = self._executor(root, calls, brief["approval_id"]).run(
            policy_executor.ScriptedPolicy(plan), task=brief["task_id"])
        assert replay["stopped_because"] == "NEEDS_CONFIRMATION:terminal_input"
        assert calls == ["keys"]
        assert "APPROVAL_ALREADY_CONSUMED" in replay["confirmation"]["approval_error"]


class TestRoleContractBrief:
    def test_brief_attaches_the_token_and_negative_constraints(self, tmp_path):
        ident = "20261223T000000000000Z-abcdef12"
        brief = role_contract.handoff_brief(
            liveness_sentinel.SUCCESSOR_ROLE, from_agent="qoder", to_agent="codex",
            reason="approval approved resume", approval_id=ident,
            negative_constraints=["avoid selector X", "never use copy paste"])
        assert brief["approval_id"] == ident
        assert brief["resume"] == {
            "approval_id": ident, "one_time": True,
            "note": "pass approval_root/approval_id to PolicyExecutor; the token is spent once",
        }
        assert brief["negative_constraints"] == ["avoid selector X", "never use copy paste"]

    def test_brief_without_token_or_constraints_keeps_its_shape(self):
        brief = role_contract.handoff_brief(
            liveness_sentinel.SUCCESSOR_ROLE, from_agent="qoder", to_agent="codex",
            reason="plain handoff")
        assert "approval_id" not in brief
        assert "resume" not in brief
        assert "negative_constraints" not in brief

    def test_invalid_tokens_and_unsafe_constraints_are_refused(self):
        with pytest.raises(ValueError):
            role_contract.handoff_brief(
                liveness_sentinel.SUCCESSOR_ROLE, from_agent="qoder", to_agent="codex",
                reason="resume", approval_id="bad id!")
        with pytest.raises(ValueError):
            role_contract.handoff_brief(
                liveness_sentinel.SUCCESSOR_ROLE, from_agent="qoder", to_agent="codex",
                reason="resume", approval_id="abc")
        with pytest.raises(ValueError):
            role_contract.handoff_brief(
                liveness_sentinel.SUCCESSOR_ROLE, from_agent="qoder", to_agent="codex",
                reason="resume", negative_constraints=["/etc/passwd"])
