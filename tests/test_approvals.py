"""Approval consumption loop: list, approve/reject, write-once receipts, one-time token."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    approvals, physical_delivery, policy_executor, shared_feed, vision_grounding,
)

WINDOW = vision_grounding.Region(x=0, y=0, width=1280, height=720)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _block(*, task: str = "T7", step_index: int = 0, operation: str = "type",
           rule: str = "floor", reason: str = "multiline_type") -> dict:
    return {
        "schema": policy_executor.CONFIRMATION_BLOCK_SCHEMA,
        "kind": "NEEDS_CONFIRMATION", "state": "SUSPENDED_AWAITING_HUMAN",
        "step_index": step_index, "operation": operation, "reason": reason,
        "rule": rule, "floor": True, "policy": "smart",
        "question": "Type this multiline text?", "allow_label": "Type",
        "task": task, "window": "Windows Terminal",
    }


def _suspend(root: Path, *, task: str = "T7", step_index: int = 0,
             operation: str = "type", rule: str = "floor",
             reason: str = "multiline_type") -> str:
    record = policy_executor.suspend_confirmation(
        root, _block(task=task, step_index=step_index, operation=operation,
                     rule=rule, reason=reason), task=task)
    return record["approval_id"]


def _run_cli(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, json.loads(buffer.getvalue())


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestList:
    def test_list_is_read_only_and_reports_pending_fields(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root)
        before = sorted(str(p.relative_to(root)) for p in root.rglob("*"))
        report = approvals.list_approvals(root)
        after = sorted(str(p.relative_to(root)) for p in root.rglob("*"))
        assert before == after
        assert report["schema"] == approvals.SCHEMA
        assert report["count"] == 1
        assert report["pending"] == [ident]
        row = report["approvals"][0]
        assert row["id"] == ident
        assert row["task_id"] == "T7"
        assert row["rule"] == "floor"
        assert row["reason"] == "multiline_type"
        assert row["question"] == "Type this multiline text?"
        assert row["allow_label"] == "Type"
        assert row["created_at"]
        assert row["status"] == approvals.AWAITING

    def test_decided_requests_leave_the_pending_list(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root)
        approvals.approve(root, ident, actor="human")
        assert approvals.list_approvals(root)["count"] == 0
        every = approvals.list_approvals(root, include_decided=True)
        assert every["count"] == 1
        assert every["approvals"][0]["status"] == approvals.APPROVED
        assert every["approvals"][0]["decided_by"] == "human"


class TestApprove:
    def test_approve_unblocks_task_and_announces_on_the_shared_feed(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root)
        request_path = root / "approvals" / f"{ident}.json"
        request_hash = _sha256_file(request_path)

        result = approvals.approve(root, ident, actor="human", note="ok to type")

        assert result["status"] == approvals.APPROVED
        assert result["decision"] == approvals.APPROVED
        assert result["task"] == "T7"
        assert result["task_state_updated"] is True
        assert result["task_state_phase"] == "ready"
        # The request record is immutable; the decision is a separate file.
        assert _sha256_file(request_path) == request_hash
        decision = json.loads(Path(result["decision_file"]).read_text(encoding="utf-8"))
        assert decision["schema"] == approvals.DECISION_SCHEMA
        assert decision["decision"] == approvals.APPROVED
        assert decision["actor"] == "human"
        assert decision["note"] == "ok to type"

        state = json.loads((root / "task_states" / "T7.json").read_text(encoding="utf-8"))
        assert state["phase"] == "ready"
        assert state["human_required"] is False
        assert "blocked_reason" not in state
        assert state["approval_id"] == ident
        assert state["approval_status"] == "APPROVED"

        feed = shared_feed.read_feed(root, viewer="qoder", categories=["announcement"])
        assert feed["unread"]["by_category"]["announcement"] == 2  # block notice + approval notice
        notice = feed["events"][-1]
        assert ident in notice["text"]
        assert "审批通过" in notice["text"]
        assert "T7" in notice["text"]
        assert notice["id"] == result["feed_event_id"]
        # coord-watch sees the approval notice as an unread high-priority event.
        from agent_evolution_protocol.coordination import wake_daemon

        seen = wake_daemon.high_priority_events(root, "qoder")
        assert result["feed_event_id"] in {item["id"] for item in seen}

    def test_approved_task_with_an_owner_resumes_as_in_progress(self, tmp_path):
        root = _root(tmp_path)
        claim = root / "claims" / "T7"
        claim.mkdir(parents=True)
        (claim / "owner.json").write_text(json.dumps({
            "task": "T7", "agent": "qoder", "at": "2026-12-20T00:00:00+00:00",
            "paths": [], "expires_at": "2999-01-01T00:00:00+00:00",
        }), encoding="utf-8")
        ident = _suspend(root)
        result = approvals.approve(root, ident, actor="human")
        assert result["task_state_phase"] == "in_progress"
        state = json.loads((root / "task_states" / "T7.json").read_text(encoding="utf-8"))
        assert state["phase"] == "in_progress"
        assert state["owner"] == "qoder"

    def test_a_second_decision_is_refused_and_never_overwrites(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root)
        approvals.approve(root, ident, actor="human", note="first")
        decision_path = root / "approvals" / "decided" / f"{ident}.json"
        before = _sha256_file(decision_path)
        with pytest.raises(approvals.ApprovalError) as caught:
            approvals.reject(root, ident, actor="other", note="second")
        assert "ALREADY_DECIDED" in str(caught.value)
        with pytest.raises(approvals.ApprovalError) as again:
            approvals.approve(root, ident, actor="other")
        assert "ALREADY_DECIDED" in str(again.value)
        assert _sha256_file(decision_path) == before

    def test_audit_is_a_hash_chain(self, tmp_path):
        root = _root(tmp_path)
        first = _suspend(root, task="T7")
        second = _suspend(root, task="T8")
        approvals.approve(root, first, actor="human")
        approvals.reject(root, second, actor="human", note="no")
        rows = approvals.read_audit(root)
        assert [row["decision"] for row in rows] == [approvals.APPROVED, approvals.REJECTED]
        assert rows[0]["prev_sha256"] == ""
        assert rows[1]["prev_sha256"] == rows[0]["event_sha256"]
        for row in rows:
            payload = {key: value for key, value in row.items() if key != "event_sha256"}
            source = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            assert hashlib.sha256(source.encode("utf-8")).hexdigest() == row["event_sha256"]


class TestReject:
    def test_reject_keeps_the_task_blocked_and_blocks_token_use(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root)
        result = approvals.reject(root, ident, actor="human", note="unsafe")
        assert result["status"] == approvals.REJECTED
        assert result["task_state_phase"] == "blocked"
        state = json.loads((root / "task_states" / "T7.json").read_text(encoding="utf-8"))
        assert state["phase"] == "blocked"
        assert state["human_required"] is False
        assert state["blocked_reason"] == "APPROVAL_REJECTED:unsafe"
        assert state["approval_status"] == approvals.REJECTED
        feed = shared_feed.read_feed(root, viewer="qoder", categories=["announcement"])
        assert "审批被拒绝" in feed["events"][-1]["text"]
        with pytest.raises(approvals.ApprovalError) as caught:
            approvals.consume_token(root, ident, task="T7", step_index=0,
                                    operation="type", rule="floor")
        assert "NOT_APPROVED" in str(caught.value)


class TestConsumeToken:
    def test_token_is_one_time_and_scoped(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root, task="T7", step_index=0, operation="type", rule="floor")
        approvals.approve(root, ident, actor="human")

        with pytest.raises(approvals.ApprovalError) as wrong_task:
            approvals.consume_token(root, ident, task="OTHER", step_index=0,
                                    operation="type", rule="floor")
        assert "SCOPE_MISMATCH" in str(wrong_task.value)
        with pytest.raises(approvals.ApprovalError) as wrong_step:
            approvals.consume_token(root, ident, task="T7", step_index=1,
                                    operation="type", rule="floor")
        assert "SCOPE_MISMATCH" in str(wrong_step.value)

        consumed = approvals.consume_token(root, ident, task="T7", step_index=0,
                                           operation="type", rule="floor")
        assert consumed["status"] == approvals.CONSUMED
        assert (root / "approvals" / "consumed" / f"{ident}.json").is_file()
        with pytest.raises(approvals.ApprovalError) as replay:
            approvals.consume_token(root, ident, task="T7", step_index=0,
                                    operation="type", rule="floor")
        assert "APPROVAL_ALREADY_CONSUMED" in str(replay.value)
        assert approvals.status(root, ident)["status"] == approvals.CONSUMED
        decisions = [row["decision"] for row in approvals.read_audit(root)]
        assert decisions == [approvals.APPROVED, approvals.CONSUMED]

    def test_unapproved_token_cannot_be_consumed(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root)
        with pytest.raises(approvals.ApprovalError) as caught:
            approvals.consume_token(root, ident, task="T7", step_index=0,
                                    operation="type", rule="floor")
        assert "NOT_APPROVED" in str(caught.value)


class TestPolicyExecutorToken:
    def _executor(self, root: Path, calls: list, approval_id: str) -> policy_executor.PolicyExecutor:
        return policy_executor.PolicyExecutor(
            lambda op, args: calls.append(op) or {"ok": True}, window=WINDOW,
            verify=lambda step: True, managed=True, platform="windows",
            focus_window="Windows Terminal",
            on_confirmation=lambda block: policy_executor.suspend_confirmation(
                root, block, task="T8"),
            approval_root=root, approval_id=approval_id)

    def test_approved_token_allows_the_exact_step_once_and_replay_blocks_again(self, tmp_path):
        root = _root(tmp_path)
        plan = [{"name": "keypress", "keys": "ctrl+c"}]
        calls: list = []
        first = self._executor(root, calls, "").run(
            policy_executor.ScriptedPolicy(plan), task="T8")
        assert first["stopped_because"] == "NEEDS_CONFIRMATION:terminal_input"
        ident = first["confirmation"]["suspension"]["approval_id"]
        approvals.approve(root, ident, actor="human")

        second = self._executor(root, calls, ident).run(
            policy_executor.ScriptedPolicy(plan), task="T8")
        assert second["state"] == "COMPLETED"
        assert second["stopped_because"] == "policy-finished"
        assert calls == ["keys"]
        assert second["approval_consumed"]["approval_id"] == ident
        assert "approved once" in second["steps"][0]["note"]

        # The same approval id is spent: a replay is a normal confirmation stop.
        replay = self._executor(root, calls, ident).run(
            policy_executor.ScriptedPolicy(plan), task="T8")
        assert replay["stopped_because"] == "NEEDS_CONFIRMATION:terminal_input"
        assert calls == ["keys"]
        assert "APPROVAL_ALREADY_CONSUMED" in replay["confirmation"]["approval_error"]

    def test_token_for_another_task_does_not_waive_the_rule(self, tmp_path):
        root = _root(tmp_path)
        plan = [{"name": "keypress", "keys": "ctrl+c"}]
        calls: list = []
        first = self._executor(root, calls, "").run(
            policy_executor.ScriptedPolicy(plan), task="T8")
        ident = first["confirmation"]["suspension"]["approval_id"]
        approvals.approve(root, ident, actor="human")
        other = self._executor(root, calls, ident).run(
            policy_executor.ScriptedPolicy(plan), task="T9")
        assert other["stopped_because"] == "NEEDS_CONFIRMATION:terminal_input"
        assert calls == []
        assert "SCOPE_MISMATCH" in other["confirmation"]["approval_error"]


class TestCli:
    def test_cli_list_approve_and_reject(self, tmp_path):
        root = _root(tmp_path)
        first = _suspend(root, task="T1")
        second = _suspend(root, task="T2")

        code, listed = _run_cli(["--coord-root", str(root), "coord-approvals", "list", "--json"])
        assert code == 0
        assert {row["id"] for row in listed["approvals"]} == {first, second}

        code, approved = _run_cli([
            "--coord-root", str(root), "coord-approvals", "approve",
            "--id", first, "--actor", "human", "--note", "go ahead"])
        assert code == 0
        assert approved["status"] == "APPROVED"
        assert approved["task_state_phase"] == "ready"

        code, rejected = _run_cli([
            "--coord-root", str(root), "coord-approvals", "reject",
            "--id", second, "--actor", "human"])
        assert code == 0
        assert rejected["status"] == "REJECTED"

        code, listed = _run_cli(["--coord-root", str(root), "coord-approvals", "list", "--all"])
        assert code == 0
        assert {row["status"] for row in listed["approvals"]} == {"APPROVED", "REJECTED"}

    def test_cli_refuses_a_second_decision(self, tmp_path):
        root = _root(tmp_path)
        ident = _suspend(root)
        _run_cli(["--coord-root", str(root), "coord-approvals", "approve",
                  "--id", ident, "--actor", "human"])
        with pytest.raises(cli.ProtocolError) as caught:
            _run_cli(["--coord-root", str(root), "coord-approvals", "reject",
                      "--id", ident, "--actor", "human"])
        assert "ALREADY_DECIDED" in str(caught.value)
