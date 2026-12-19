"""Desktop bridge reference implementation: dry-run, gate, approvals, receipts."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    approvals,
    desktop_bridge_runner,
    physical_delivery,
    policy_executor,
    safety_gate,
    wake_daemon,
)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _snap(*, hwnd=100, fg=100, title="Qoder", composer="", conversation="old",
          clipboard=None, window_present=True):
    return physical_delivery.snapshot(
        window_present=window_present, target_hwnd=hwnd, foreground_hwnd=fg,
        window_title=title, composer_text=composer,
        conversation_text=conversation, clipboard_text=clipboard)


def _sequence_observer(before, after):
    calls = {"n": 0}

    def observe():
        calls["n"] += 1
        if calls["n"] == 1:
            return before
        if calls["n"] == 2:
            return after
        return after

    return observe, calls


class Drivers:
    """Records every side effect in order; each call returns True unless scripted."""

    def __init__(self, *, clipboard=True, focus=True, paste=True, enter=True,
                 clipboard_exc=False):
        self.calls: list[tuple] = []
        self.results = {"clipboard": clipboard, "focus": focus,
                        "paste": paste, "enter": enter}
        self.clipboard_exc = clipboard_exc
        self.texts: list[str] = []

    def clipboard(self, text):
        self.calls.append(("clipboard", text))
        self.texts.append(text)
        if self.clipboard_exc:
            raise RuntimeError("clipboard unavailable")
        return self.results["clipboard"]

    def focus(self, hwnd, window):
        self.calls.append(("focus", hwnd, window))
        return self.results["focus"]

    def paste(self):
        self.calls.append(("paste",))
        return self.results["paste"]

    def enter(self):
        self.calls.append(("enter",))
        return self.results["enter"]

    def sleep(self, seconds):
        self.calls.append(("sleep", seconds))
        return None


def _run_cli(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


class TestDryRun:
    def test_default_is_dry_run_and_touches_nothing(self, tmp_path):
        root = _root(tmp_path)
        before = _snap()
        drivers = Drivers()
        observer, calls = _sequence_observer(before, _snap(conversation="old\nAEP-WAKE-1"))

        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello AEP-WAKE-1", marker="AEP-WAKE-1",
            expected_hwnd=100, observer=observer, clipboard=drivers.clipboard,
            focus=drivers.focus, paste=drivers.paste, send_key=drivers.enter,
            sleep=drivers.sleep)

        assert report["schema"] == "aep-desktop-bridge-v1"
        assert report["dry_run"] is True
        assert report["status"] == "DRY_RUN"
        assert report["dispatched"] is False
        assert report["before_probe"] == before
        assert report["after_probe"] is None
        assert report["marker"] == "AEP-WAKE-1"
        assert report["expected_hwnd"] == 100
        assert report["safety"]["action"] == "allow"
        assert report["planned"] == ["clipboard", "focus", "paste", "enter"]
        assert drivers.calls == []
        assert calls["n"] == 1  # only before_probe observed
        # Nothing written to disk either (no approval consumed).
        assert not (root / "approvals").exists()

    def test_marker_defaults_to_payload_text(self, tmp_path):
        root = _root(tmp_path)
        observer, _ = _sequence_observer(_snap(), _snap())
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="  payload marker  ", observer=observer,
            clipboard=lambda _t: pytest.fail("dry run must not write"),
            focus=lambda *a: pytest.fail("dry run must not focus"),
            paste=lambda: pytest.fail("dry run must not paste"),
            send_key=lambda: pytest.fail("dry run must not press"),
            sleep=lambda _s: pytest.fail("dry run must not sleep"))
        assert report["marker"] == "payload marker"
        assert report["status"] == "DRY_RUN"

    def test_confirm_in_dry_run_reports_confirmation_without_consuming(self, tmp_path):
        root = _root(tmp_path)
        observer, _ = _sequence_observer(_snap(), _snap())
        drivers = Drivers()
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello terminal", window="Windows Terminal",
            apply=False, observer=observer, clipboard=drivers.clipboard,
            focus=drivers.focus, paste=drivers.paste, send_key=drivers.enter,
            sleep=drivers.sleep)
        assert report["status"] == "NEEDS_CONFIRMATION"
        assert report["would_require_confirmation"] is True
        assert report["dispatched"] is False
        assert report["confirmation"]["schema"] == "aep-confirmation-block-v1"
        assert report["confirmation"]["reason"] == "terminal_input"
        assert drivers.calls == []


class TestApplyAllow:
    def test_apply_delivers_and_grades_verified(self, tmp_path):
        root = _root(tmp_path)
        before = _snap(conversation="old")
        after = _snap(conversation="old\nhello AEP-WAKE-1234", composer="")
        observer, calls = _sequence_observer(before, after)
        drivers = Drivers()

        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello AEP-WAKE-1234",
            marker="AEP-WAKE-1234", expected_hwnd=100, window="Qoder",
            apply=True, settle_seconds=0.25, observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)

        assert drivers.calls == [
            ("clipboard", "hello AEP-WAKE-1234"),
            ("focus", 100, "Qoder"),
            ("paste",),
            ("enter",),
            ("sleep", 0.25),
        ]
        assert calls["n"] == 2
        assert report["dry_run"] is False
        assert report["dispatched"] is True
        assert report["error"] == ""
        assert report["status"] == "DELIVERY_VERIFIED"
        assert report["before_probe"] == before
        assert report["after_probe"] == after
        assert report["delivery"]["schema"] == "aep-physical-delivery-v1"
        assert report["delivery"]["state"] == "DELIVERY_VERIFIED"
        assert report["delivery"]["verified"] is True
        assert report["delivery"]["reason"] == "marker_visible_in_conversation"
        assert report["delivery"]["checks"]["marker_in_conversation"] is True

    def test_apply_without_marker_in_conversation_is_dispatched_only(self, tmp_path):
        root = _root(tmp_path)
        observer, _ = _sequence_observer(
            _snap(composer=""), _snap(composer="hello AEP-WAKE-9", conversation="old"))
        drivers = Drivers()
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello AEP-WAKE-9", marker="AEP-WAKE-9",
            expected_hwnd=100, apply=True, settle_seconds=0, observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)
        assert report["dispatched"] is True
        assert report["status"] == "DISPATCHED"
        assert report["delivery"]["state"] == "DISPATCHED"
        assert report["delivery"]["reason"] == "content_in_composer_not_sent"
        assert report["delivery"]["verified"] is False

    def test_missing_after_observation_stays_dispatched(self, tmp_path):
        root = _root(tmp_path)
        calls = {"n": 0}

        def observer():
            calls["n"] += 1
            if calls["n"] == 1:
                return _snap()
            raise RuntimeError("observer crashed")

        drivers = Drivers()
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello MARK-1", marker="MARK-1",
            apply=True, settle_seconds=0, observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)
        assert report["dispatched"] is True
        assert report["after_probe"] is None
        assert report["delivery"]["state"] == "DISPATCHED"
        assert report["delivery"]["reason"] == "no_after_observation"

    def test_enter_failure_keeps_dispatch_with_error(self, tmp_path):
        root = _root(tmp_path)
        observer, _ = _sequence_observer(
            _snap(composer=""), _snap(composer="hello MARK-2"))
        drivers = Drivers(enter=False)
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello MARK-2", marker="MARK-2",
            apply=True, settle_seconds=0, observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)
        assert report["dispatched"] is True
        assert report["error"] == "SEND_KEY_FAILED"
        assert report["delivery"]["state"] == "DISPATCHED"


class TestApplyFailures:
    def test_clipboard_exception_fails_closed(self, tmp_path):
        root = _root(tmp_path)
        observer, calls = _sequence_observer(_snap(), _snap())
        drivers = Drivers(clipboard_exc=True)
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello MARK-3", marker="MARK-3",
            apply=True, settle_seconds=0, observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)
        assert report["dispatched"] is False
        assert report["status"] == "FAILED"
        assert report["error"] == "CLIPBOARD_FAILED"
        assert report["after_probe"] is None
        assert report["delivery"]["state"] == "FAILED"
        assert drivers.calls == [("clipboard", "hello MARK-3")]
        assert calls["n"] == 1

    def test_focus_false_stops_before_paste(self, tmp_path):
        root = _root(tmp_path)
        observer, _ = _sequence_observer(_snap(), _snap())
        drivers = Drivers(focus=False)
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello MARK-4", marker="MARK-4",
            apply=True, settle_seconds=0, observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)
        assert report["dispatched"] is False
        assert report["error"] == "FOCUS_FAILED"
        assert [call[0] for call in drivers.calls] == ["clipboard", "focus"]
        assert report["delivery"]["state"] == "FAILED"

    def test_paste_false_stops_before_enter(self, tmp_path):
        root = _root(tmp_path)
        observer, _ = _sequence_observer(_snap(), _snap())
        drivers = Drivers(paste=False)
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello MARK-5", marker="MARK-5",
            apply=True, settle_seconds=0, observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)
        assert report["dispatched"] is False
        assert report["error"] == "PASTE_FAILED"
        assert [call[0] for call in drivers.calls] == ["clipboard", "focus", "paste"]
        assert report["delivery"]["state"] == "FAILED"


class TestSafetyGate:
    def test_deny_never_dispatches_even_with_apply_and_approval(self, tmp_path):
        root = _root(tmp_path)
        observer, calls = _sequence_observer(_snap(), _snap())
        drivers = Drivers()
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="rm -rf /", marker="rm -rf /",
            apply=True, approval_id="does-not-matter", observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)
        assert report["status"] == "SAFETY_DENY"
        assert report["dispatched"] is False
        assert report["error"].startswith("SAFETY_DENY:")
        assert report["safety"]["action"] == "deny"
        assert report["delivery"]["state"] == "FAILED"
        assert report["before_probe"] is not None
        assert report["after_probe"] is None
        assert drivers.calls == []
        assert calls["n"] == 1

    def test_confirm_apply_without_approval_stops(self, tmp_path):
        root = _root(tmp_path)
        observer, _ = _sequence_observer(_snap(), _snap())
        drivers = Drivers()
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello terminal", window="Windows Terminal",
            apply=True, observer=observer, clipboard=drivers.clipboard,
            focus=drivers.focus, paste=drivers.paste, send_key=drivers.enter,
            sleep=drivers.sleep)
        assert report["status"] == "NEEDS_CONFIRMATION"
        assert report["error"] == "NEEDS_CONFIRMATION:terminal_input"
        assert report["dispatched"] is False
        assert report["confirmation"]["floor"] is True
        assert drivers.calls == []

    def _approved_terminal_token(self, root: Path, task: str = "T-SMOKE"):
        decision = safety_gate.evaluate_plan_step(
            "type", {"text": "hello terminal"}, policy="smart",
            platform="windows", window="Windows Terminal")
        assert decision["action"] == safety_gate.CONFIRM
        step = policy_executor.Step(
            index=0, action="type", operation="type",
            arguments={"text": "hello terminal"})
        block = policy_executor.confirmation_block(
            step, decision, task=task, window="Windows Terminal")
        suspended = policy_executor.suspend_confirmation(root, block, task=task)
        approvals.approve(root, suspended["approval_id"], actor="human", note="test")
        return suspended["approval_id"], decision

    def test_confirm_with_approved_token_dispatches_once_then_replay_is_denied(self, tmp_path):
        root = _root(tmp_path)
        approval_id, decision = self._approved_terminal_token(root)
        drivers = Drivers()
        observer, _ = _sequence_observer(
            _snap(conversation="old"), _snap(conversation="old\nhello terminal"))
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello terminal", window="Windows Terminal",
            task="T-SMOKE", apply=True, settle_seconds=0,
            approval_id=approval_id, observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)
        assert report["dispatched"] is True
        assert report["status"] == "DELIVERY_VERIFIED"
        assert report["approval_consumed"]["approval_id"] == approval_id
        assert report["approval_consumed"]["status"] == approvals.CONSUMED
        assert report["approval_consumed"]["rule"] == decision["rule"]
        assert [call[0] for call in drivers.calls] == [
            "clipboard", "focus", "paste", "enter", "sleep"]

        # Replay of the same token: blocked, nothing dispatched.
        replay_drivers = Drivers()
        replay = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello terminal", window="Windows Terminal",
            task="T-SMOKE", apply=True, approval_id=approval_id,
            observer=lambda: _snap(), clipboard=replay_drivers.clipboard,
            focus=replay_drivers.focus, paste=replay_drivers.paste,
            send_key=replay_drivers.enter, sleep=replay_drivers.sleep)
        assert replay["status"] == "NEEDS_CONFIRMATION"
        assert replay["dispatched"] is False
        assert "APPROVAL_ALREADY_CONSUMED" in replay["approval_error"]
        assert replay_drivers.calls == []

    def test_wrong_task_token_is_rejected(self, tmp_path):
        root = _root(tmp_path)
        approval_id, _ = self._approved_terminal_token(root, task="T-OTHER")
        drivers = Drivers()
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello terminal", window="Windows Terminal",
            task="T-SMOKE", apply=True, approval_id=approval_id,
            observer=lambda: _snap(), clipboard=drivers.clipboard,
            focus=drivers.focus, paste=drivers.paste,
            send_key=drivers.enter, sleep=drivers.sleep)
        assert report["status"] == "NEEDS_CONFIRMATION"
        assert report["dispatched"] is False
        assert "APPROVAL_SCOPE_MISMATCH" in report["approval_error"]
        assert drivers.calls == []


class TestValidationAndWiring:
    def test_validation_errors(self, tmp_path):
        root = _root(tmp_path)
        with pytest.raises(ValueError):
            desktop_bridge_runner.run_bridge(root, agent="", text="hi")
        with pytest.raises(ValueError):
            desktop_bridge_runner.run_bridge(root, agent="qoder", text="   ")
        with pytest.raises(ValueError):
            desktop_bridge_runner.run_bridge(root, agent="qoder", text="hi", policy="turbo")
        with pytest.raises(ValueError):
            desktop_bridge_runner.run_bridge(root, agent="qoder", text="hi", settle_seconds=-1)
        with pytest.raises(ValueError):
            desktop_bridge_runner.run_bridge(root, agent="qoder", text="hi", expected_hwnd=0)
        with pytest.raises(ValueError):
            desktop_bridge_runner.run_bridge(root, agent="qoder", text="hi", expected_hwnd=True)

    def test_receipt_is_parseable_by_wake_daemon_and_graded(self, tmp_path):
        root = _root(tmp_path)
        before = _snap(conversation="old")
        after = _snap(conversation="old\nAEP-WAKE-42")
        observer, _ = _sequence_observer(before, after)
        drivers = Drivers()
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="deliver AEP-WAKE-42", marker="AEP-WAKE-42",
            expected_hwnd=100, apply=True, settle_seconds=0, observer=observer,
            clipboard=drivers.clipboard, focus=drivers.focus,
            paste=drivers.paste, send_key=drivers.enter, sleep=drivers.sleep)
        stdout = "noise line\n" + json.dumps(report, ensure_ascii=False) + "\n"
        evidence = wake_daemon.structured_wake_evidence(stdout)
        assert evidence is not None
        assert evidence["marker"] == "AEP-WAKE-42"
        assert evidence["before_probe"]["conversation_text"] == "old"
        assert evidence["after_probe"]["conversation_text"] == "old\nAEP-WAKE-42"
        assert evidence["action"] == "type"
        assert evidence["dispatched"] is True
        receipt = physical_delivery.build_receipt(
            action=evidence.get("action") or "type",
            dispatched=bool(evidence.get("dispatched", True)),
            error=evidence.get("error") or "",
            before=evidence.get("before_probe"), after=evidence.get("after_probe"),
            marker=evidence.get("marker") or "",
            expected_hwnd=evidence.get("expected_hwnd"))
        assert receipt["state"] == physical_delivery.DELIVERY_VERIFIED

    def test_failed_report_is_also_structured_evidence(self, tmp_path):
        root = _root(tmp_path)
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="rm -rf /", marker="MARK-DENY",
            apply=True, observer=lambda: _snap())
        evidence = wake_daemon.structured_wake_evidence(json.dumps(report))
        assert evidence is not None
        assert evidence["dispatched"] is False
        assert evidence["marker"] == "MARK-DENY"
        assert evidence["after_probe"] is None
        receipt = physical_delivery.build_receipt(
            action=evidence["action"], dispatched=evidence["dispatched"],
            error=evidence["error"], before=evidence["before_probe"],
            after=evidence["after_probe"], marker=evidence["marker"],
            expected_hwnd=evidence["expected_hwnd"])
        assert receipt["state"] == physical_delivery.FAILED

    def test_render_text_summarises(self, tmp_path):
        root = _root(tmp_path)
        report = desktop_bridge_runner.run_bridge(
            root, agent="qoder", text="hello MARK-R", marker="MARK-R",
            observer=lambda: _snap())
        text = desktop_bridge_runner.render_text(report)
        assert "DRY_RUN" in text
        assert "MARK-R" in text
        assert "allow" in text


class TestCli:
    def test_cli_default_dry_run_prints_single_line_json(self, tmp_path):
        root = _root(tmp_path)
        code, out = _run_cli([
            "--coord-root", str(root), "coord-bridge-deliver",
            "--agent", "qoder", "--text", "hello AEP-WAKE-CLI",
            "--marker", "AEP-WAKE-CLI"])
        assert code == 0
        lines = [line for line in out.splitlines() if line.strip()]
        assert len(lines) == 1
        report = json.loads(lines[0])
        assert report["schema"] == "aep-desktop-bridge-v1"
        assert report["dry_run"] is True
        assert report["dispatched"] is False
        assert report["marker"] == "AEP-WAKE-CLI"
        assert "before_probe" in report
        assert "after_probe" in report
        assert report["after_probe"] is None
        assert "planned" in report

    def test_cli_apply_denied_payload_has_no_side_effects(self, tmp_path):
        root = _root(tmp_path)
        code, out = _run_cli([
            "--coord-root", str(root), "coord-bridge-deliver",
            "--agent", "qoder", "--text", "rm -rf /", "--apply"])
        assert code == 0
        report = json.loads(out.strip().splitlines()[-1])
        assert report["status"] == "SAFETY_DENY"
        assert report["dispatched"] is False
        assert report["dry_run"] is False

    def test_cli_apply_and_dry_run_are_mutually_exclusive(self, tmp_path):
        root = _root(tmp_path)
        with pytest.raises(cli.ProtocolError):
            _run_cli([
                "--coord-root", str(root), "coord-bridge-deliver",
                "--agent", "qoder", "--text", "hello", "--apply", "--dry-run"])

    def test_cli_rejects_turbo_policy(self, tmp_path):
        root = _root(tmp_path)
        with pytest.raises(SystemExit):
            _run_cli([
                "--coord-root", str(root), "coord-bridge-deliver",
                "--agent", "qoder", "--text", "hello", "--policy", "turbo"])

    def test_adapter_template_contract(self):
        template = (Path(__file__).resolve().parents[1] / "templates" /
                    "wake_bridge_adapter.ps1")
        text = template.read_text(encoding="utf-8")
        assert all(ord(ch) < 128 for ch in text)
        for needle in ("-WakeFile", "coord-bridge-deliver", "--apply", "--dry-run",
                       "before_probe", "after_probe", "marker", "AEP-WAKE-",
                       "ConvertFrom-Json", "deliver_text", "ProcessStartInfo",
                       "ArgumentList"):
            assert needle in text, needle
        assert "Write-FailureReceipt" in text
        assert "exit 1" in text

    @pytest.mark.skipif(os.name == "nt", reason="default primitives touch the real desktop on Windows")
    def test_default_primitives_fail_closed_off_windows(self):
        assert desktop_bridge_runner._write_clipboard("x") is False
        assert desktop_bridge_runner._focus_window(1, "Qoder") is False
        assert desktop_bridge_runner._paste() is False
        assert desktop_bridge_runner._press_enter() is False
