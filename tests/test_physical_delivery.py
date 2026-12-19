"""Physical delivery receipts and the managed safety-gate / confirmation loop."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import physical_delivery, policy_executor, shared_feed
from agent_evolution_protocol.coordination.policy_executor import PolicyExecutor, ScriptedPolicy
from agent_evolution_protocol.coordination.vision_grounding import Region

WINDOW = Region(x=0, y=0, width=1920, height=1080)
MARKER = "hello-world-1234"


def _snap(**kwargs):
    return physical_delivery.snapshot(**kwargs)


class TestPhysicalReceipt:
    def test_dispatch_without_after_observation_is_only_dispatched(self):
        receipt = physical_delivery.build_receipt(
            action="type", dispatched=True, marker=MARKER,
            before=_snap(composer_text=""), after=None)
        assert receipt["state"] == physical_delivery.DISPATCHED
        assert receipt["dispatched"] is True
        assert receipt["verified"] is False
        assert receipt["reason"] == "no_after_observation"
        assert receipt["checks"]["after_observed"] is False

    def test_a_keypress_with_no_error_is_not_delivery(self):
        # Driver returned ok and the before/after state is identical: nothing
        # proves the text reached the conversation.
        before = _snap(window_present=True, target_hwnd=100, foreground_hwnd=100,
                       composer_text="", conversation_text="old")
        after = _snap(window_present=True, target_hwnd=100, foreground_hwnd=100,
                      composer_text="", conversation_text="old")
        receipt = physical_delivery.build_receipt(
            action="keys", dispatched=True, marker=MARKER, before=before, after=after)
        assert receipt["state"] == physical_delivery.DISPATCHED
        assert receipt["verified"] is False
        assert receipt["reason"] in ("content_in_composer_not_sent", "marker_not_visible",
                                     "no_conversation_observation")

    def test_text_in_composer_only_is_not_delivered(self):
        before = _snap(window_present=True, target_hwnd=100, foreground_hwnd=100,
                       composer_text="", conversation_text="")
        after = _snap(window_present=True, target_hwnd=100, foreground_hwnd=100,
                      composer_text=MARKER, conversation_text="")
        receipt = physical_delivery.build_receipt(
            action="type", dispatched=True, marker=MARKER, before=before, after=after)
        assert receipt["state"] == physical_delivery.DISPATCHED
        assert receipt["verified"] is False
        assert receipt["reason"] == "content_in_composer_not_sent"
        assert receipt["checks"]["marker_in_composer"] is True
        assert receipt["checks"]["composer_changed"] is True
        assert receipt["checks"]["marker_in_conversation"] is False

    def test_marker_in_conversation_with_target_in_front_is_verified(self):
        before = _snap(window_present=True, target_hwnd=100, foreground_hwnd=100,
                       composer_text="", conversation_text="old")
        after = _snap(window_present=True, target_hwnd=100, foreground_hwnd=100,
                      composer_text="", conversation_text=f"agent: {MARKER}")
        receipt = physical_delivery.build_receipt(
            action="type", dispatched=True, marker=MARKER, before=before, after=after)
        assert receipt["state"] == physical_delivery.DELIVERY_VERIFIED
        assert receipt["verified"] is True
        assert receipt["reason"] == "marker_visible_in_conversation"
        assert receipt["checks"]["marker_in_conversation"] is True
        assert receipt["checks"]["foreground_on_target"] is True

    def test_marker_visible_but_foreground_moved_is_not_verified(self):
        before = _snap(window_present=True, target_hwnd=100, foreground_hwnd=100,
                       conversation_text="old")
        after = _snap(window_present=True, target_hwnd=100, foreground_hwnd=999,
                      conversation_text=MARKER)
        receipt = physical_delivery.build_receipt(
            action="type", dispatched=True, marker=MARKER, before=before, after=after)
        assert receipt["state"] == physical_delivery.DISPATCHED
        assert receipt["verified"] is False
        assert receipt["reason"] == "window_or_foreground_mismatch"
        assert receipt["checks"]["foreground_on_target"] is False

    def test_expected_hwnd_mismatch_is_not_verified(self):
        after = _snap(window_present=True, target_hwnd=200, foreground_hwnd=200,
                      conversation_text=MARKER)
        receipt = physical_delivery.build_receipt(
            action="type", dispatched=True, marker=MARKER, after=after, expected_hwnd=100)
        assert receipt["verified"] is False
        assert receipt["checks"]["target_window_present"] is False

    def test_short_marker_cannot_verify_delivery(self):
        after = _snap(window_present=True, target_hwnd=100, foreground_hwnd=100,
                      conversation_text="hi")
        receipt = physical_delivery.build_receipt(
            action="type", dispatched=True, marker="hi", after=after)
        assert receipt["state"] == physical_delivery.DISPATCHED
        assert receipt["verified"] is False
        assert receipt["reason"] == "marker_unverifiable"
        assert receipt["marker_verifiable"] is False

    def test_failed_dispatch_is_failed_not_dispatched(self):
        receipt = physical_delivery.build_receipt(
            action="type", dispatched=False, error="OSError", marker=MARKER)
        assert receipt["state"] == physical_delivery.FAILED
        assert receipt["dispatched"] is False
        assert receipt["verified"] is False
        assert receipt["reason"] == "OSError"

    def test_deliver_observes_before_and_after_and_grades_receipt(self):
        states = iter([
            _snap(window_present=True, target_hwnd=7, foreground_hwnd=7,
                  composer_text="", conversation_text="old"),
            _snap(window_present=True, target_hwnd=7, foreground_hwnd=7,
                  composer_text="", conversation_text=MARKER),
        ])
        outcome = physical_delivery.deliver(
            lambda: {"ok": True}, probe=lambda: next(states), marker=MARKER)
        assert outcome["result"] == {"ok": True}
        assert outcome["receipt"]["state"] == physical_delivery.DELIVERY_VERIFIED

    def test_deliver_with_failing_send_is_failed(self):
        def boom():
            raise OSError("driver gone")

        outcome = physical_delivery.deliver(boom, probe=lambda: _snap(), marker=MARKER)
        assert outcome["receipt"]["state"] == physical_delivery.FAILED
        assert outcome["receipt"]["reason"] == "OSError"


class TestManagedPolicyExecutor:
    def test_managed_mode_defaults_to_smart_and_stops_a_denied_text(self):
        calls = []
        executor = PolicyExecutor(lambda op, args: calls.append(op) or {"ok": True},
                                  window=WINDOW, verify=lambda step: True, managed=True,
                                  platform="windows")
        assert executor.safety_policy == policy_executor.RECOMMENDED_SAFETY_POLICY == "smart"
        result = executor.run(ScriptedPolicy([{"name": "type", "text": "rm -rf /"}]))
        assert result["stopped_because"] == "SAFETY_DENY:rm_recursive_force"
        assert calls == []
        assert result["confirmation"] is None

    def test_needs_confirmation_stops_and_builds_a_block_without_echoing_text(self):
        calls = []
        seen = []
        executor = PolicyExecutor(lambda op, args: calls.append(op) or {"ok": True},
                                  window=WINDOW, verify=lambda step: True, managed=True,
                                  platform="windows", on_confirmation=seen.append)
        result = executor.run(ScriptedPolicy([{"name": "type", "text": "line1\nline2"}]),
                              task="T1")
        assert result["stopped_because"] == "NEEDS_CONFIRMATION:multiline_type"
        assert calls == []
        block = result["confirmation"]
        assert block["schema"] == policy_executor.CONFIRMATION_BLOCK_SCHEMA
        assert block["state"] == "SUSPENDED_AWAITING_HUMAN"
        assert block["reason"] == "multiline_type"
        assert block["question"] == "Type this text?"
        assert block["task"] == "T1"
        assert "line1" not in json.dumps(block)
        assert seen and seen[0]["reason"] == "multiline_type"

    def test_a_failing_suspension_callback_never_un_stops_the_run(self):
        calls = []
        executor = PolicyExecutor(lambda op, args: calls.append(op) or {"ok": True},
                                  window=WINDOW, verify=lambda step: True, managed=True,
                                  platform="windows",
                                  on_confirmation=lambda block: (_ for _ in ()).throw(OSError("disk")))
        result = executor.run(ScriptedPolicy([{"name": "type", "text": "line1\nline2"}]))
        assert result["stopped_because"] == "NEEDS_CONFIRMATION:multiline_type"
        assert calls == []
        assert result["confirmation"]["suspension_error"] == "OSError"

    def test_suspend_confirmation_writes_approval_blocked_task_and_feed_notice(self, tmp_path):
        root = tmp_path / "coord"
        (root / "messages").mkdir(parents=True)
        block = {
            "schema": policy_executor.CONFIRMATION_BLOCK_SCHEMA,
            "kind": "NEEDS_CONFIRMATION", "state": "SUSPENDED_AWAITING_HUMAN",
            "step_index": 0, "operation": "keys", "reason": "system",
            "rule": "floor", "floor": True, "policy": "smart",
            "question": "Press this key combination?", "allow_label": "Allow",
            "task": "T7", "window": "Windows Terminal",
        }
        record = policy_executor.suspend_confirmation(root, block, task="T7")
        assert record["status"] == "AWAITING_HUMAN"
        approval = json.loads(Path(record["approval_file"]).read_text(encoding="utf-8"))
        assert approval["schema"] == "aep-approval-request-v1"
        assert approval["status"] == "AWAITING_HUMAN"
        state = json.loads((root / "task_states" / "T7.json").read_text(encoding="utf-8"))
        assert state["phase"] == "blocked"
        assert state["human_required"] is True
        assert "NEEDS_CONFIRMATION:system" in state["blocked_reason"]
        feed = shared_feed.read_feed(root, viewer="qoder", categories=["announcement"])
        assert feed["unread"]["by_category"]["announcement"] == 1
        notice = feed["events"][-1]
        assert "等待人工审批" in notice["text"]
        assert "T7" in notice["text"]

    def test_executor_with_suspend_callback_auto_suspends_on_confirmation(self, tmp_path):
        root = tmp_path / "coord"
        (root / "messages").mkdir(parents=True)
        executor = PolicyExecutor(lambda op, args: {"ok": True}, window=WINDOW,
                                  verify=lambda step: True, managed=True, platform="windows",
                                  focus_window="Windows Terminal",
                                  on_confirmation=lambda block: policy_executor.suspend_confirmation(
                                      root, block, task="T8"))
        result = executor.run(ScriptedPolicy([{"name": "keypress", "keys": "ctrl+c"}]), task="T8")
        assert result["stopped_because"] == "NEEDS_CONFIRMATION:terminal_input"
        assert result["confirmation"]["suspension"]["status"] == "AWAITING_HUMAN"
        assert (root / "approvals").is_dir()
        assert json.loads((root / "task_states" / "T8.json").read_text(encoding="utf-8"))["phase"] == "blocked"

    def test_probe_attaches_physical_delivery_receipt_to_the_step(self):
        snapshots = iter([
            _snap(window_present=True, target_hwnd=5, foreground_hwnd=5,
                  composer_text="", conversation_text="old"),
            _snap(window_present=True, target_hwnd=5, foreground_hwnd=5,
                  composer_text="", conversation_text=MARKER),
        ])
        executor = PolicyExecutor(lambda op, args: {"ok": True}, window=WINDOW,
                                  verify=lambda step: True, managed=True, platform="windows",
                                  probe=lambda: next(snapshots))
        result = executor.run(ScriptedPolicy([{"name": "type", "text": MARKER}]))
        step = result["steps"][0]
        assert step["delivery"]["state"] == physical_delivery.DELIVERY_VERIFIED
        assert step["delivery"]["verified"] is True

    def test_probe_without_conversation_change_stays_dispatched(self):
        snap = _snap(window_present=True, target_hwnd=5, foreground_hwnd=5,
                     composer_text="", conversation_text="old")
        executor = PolicyExecutor(lambda op, args: {"ok": True}, window=WINDOW,
                                  verify=lambda step: True, managed=True, platform="windows",
                                  probe=lambda: snap)
        result = executor.run(ScriptedPolicy([{"name": "type", "text": MARKER}]))
        step = result["steps"][0]
        assert step["delivery"]["state"] == physical_delivery.DISPATCHED
        assert step["delivery"]["verified"] is False

    def test_legacy_executor_without_managed_or_policy_is_unchanged(self):
        calls = []
        executor = PolicyExecutor(lambda op, args: calls.append(op) or {"ok": True},
                                  window=WINDOW, verify=lambda step: True)
        assert executor.safety_policy is None
        result = executor.run(ScriptedPolicy([{"name": "type", "text": "hello"}]))
        assert result["state"] == "COMPLETED"
        assert calls == ["type"]
        assert result["confirmation"] is None


def _run(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        args.func(args)
    return json.loads(buffer.getvalue())


class TestCli:
    def test_coord_policy_managed_defaults_to_smart(self, tmp_path):
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps([{"name": "type", "text": "rm -rf /"}]), encoding="utf-8")
        payload = _run(["coord-policy", "validate", "--plan", str(plan),
                        "--window", "1920x1080", "--managed", "--platform", "linux"])
        assert payload["managed"] is True
        assert payload["safety_policy"] == "smart"
        assert payload["stopped_because"] == "SAFETY_DENY:rm_recursive_force"

    def test_coord_policy_suspend_root_writes_approval_and_feed_notice(self, tmp_path):
        root = tmp_path / "coord"
        (root / "messages").mkdir(parents=True)
        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps([{"name": "type", "text": "line1\nline2"}]), encoding="utf-8")
        payload = _run(["coord-policy", "validate", "--plan", str(plan),
                        "--window", "1920x1080", "--managed", "--platform", "linux",
                        "--suspend-root", str(root), "--task", "T3"])
        assert payload["stopped_because"] == "NEEDS_CONFIRMATION:multiline_type"
        assert payload["confirmation"]["suspension"]["status"] == "AWAITING_HUMAN"
        assert (root / "approvals").is_dir()
        feed = shared_feed.read_feed(root, viewer="qoder", categories=["announcement"])
        assert feed["unread"]["by_category"]["announcement"] == 1
        assert "T3" in feed["events"][-1]["text"]
