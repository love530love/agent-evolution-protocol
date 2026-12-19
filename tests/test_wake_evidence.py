"""Structured wake evidence: before_probe/after_probe/marker -> DELIVERY_VERIFIED."""
from __future__ import annotations

import json
from pathlib import Path

from agent_evolution_protocol.coordination import (
    physical_delivery, session_registry, wake_daemon,
)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _probe(**overrides):
    base = dict(window_present=True, target_hwnd=7, foreground_hwnd=7,
                window_title="Chat", composer_text="", conversation_text="",
                clipboard_text=None)
    base.update(overrides)
    return base


class _Completed:
    def __init__(self, stdout: str, returncode: int = 0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


def _fake_adapter(monkeypatch, stdout: str, root: Path) -> Path:
    adapter = root / "wake_adapters" / "qoder.ps1"
    adapter.parent.mkdir(parents=True, exist_ok=True)
    adapter.write_text("# fake adapter\n", encoding="utf-8")
    monkeypatch.setattr(wake_daemon, "adapter_for", lambda agent: adapter)
    monkeypatch.setattr(wake_daemon.shutil, "which", lambda name: "pwsh")
    monkeypatch.setattr(wake_daemon.subprocess, "run",
                        lambda *args, **kwargs: _Completed(stdout))
    return adapter


class TestStructuredEvidenceParsing:
    def test_extracts_the_structured_line(self):
        stdout = "\n".join([
            "some log line",
            json.dumps({"status": "ok", "task_delivered": True}),
            json.dumps({"before_probe": _probe(), "after_probe": _probe(), "marker": "MARK-1"}),
        ])
        evidence = wake_daemon.structured_wake_evidence(stdout)
        assert evidence["marker"] == "MARK-1"
        assert "before_probe" in evidence

    def test_returns_none_without_all_three_keys(self):
        stdout = json.dumps({"status": "DELIVERED", "task_delivered": True})
        assert wake_daemon.structured_wake_evidence(stdout) is None
        assert wake_daemon.structured_wake_evidence("not json") is None


class TestAdapterTransportBridge:
    def test_verified_evidence_returns_delivered_and_feeds_the_router(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        marker = "MARK-20261220"
        evidence = {
            "action": "type", "dispatched": True, "marker": marker,
            "before_probe": _probe(conversation_text="old"),
            "after_probe": _probe(conversation_text=f"old\n{marker}"),
        }
        _fake_adapter(monkeypatch, json.dumps(evidence), root)
        session_registry.register(root, agent="qoder", workspace=str(root),
                                  provider="uia", session_id="s1")
        transport = wake_daemon._adapter_transport(root, "qoder")
        result = wake_daemon.route_wake(
            root, agent="qoder", text="please continue", event_id="evt-1",
            transports=[transport], workspace=str(root))
        assert result["status"] == "DELIVERED"
        attempt = result["attempts"][0]
        assert attempt["delivery"]["state"] == physical_delivery.DELIVERY_VERIFIED
        assert attempt["wake_evidence"]["state"] == physical_delivery.DELIVERY_VERIFIED
        assert session_registry.resolve(root, agent="qoder")["session"]["state"] == "delivered"

    def test_dispatched_without_conversation_evidence_is_only_input_submitted(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        marker = "MARK-20261220"
        evidence = {
            "action": "type", "dispatched": True, "marker": marker,
            "before_probe": _probe(),
            "after_probe": _probe(composer_text=marker),
        }
        _fake_adapter(monkeypatch, json.dumps(evidence), root)
        transport = wake_daemon._adapter_transport(root, "qoder")
        payload = {"event_id": "evt-2", "agent": "qoder", "text": "x",
                   "session": {"session_id": "s1"}}
        result = transport.send(payload)
        assert result["status"] == "INPUT_SUBMITTED"
        assert result["input_submitted"] is True
        assert result["delivery"]["state"] == physical_delivery.DISPATCHED
        assert result["delivery"]["reason"] == "content_in_composer_not_sent"

    def test_failed_evidence_is_failed(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        evidence = {
            "action": "type", "dispatched": False, "error": "DriverError", "marker": "MARK-20261220",
            "before_probe": _probe(), "after_probe": None,
        }
        _fake_adapter(monkeypatch, json.dumps(evidence), root)
        transport = wake_daemon._adapter_transport(root, "qoder")
        result = transport.send({"event_id": "evt-3", "agent": "qoder", "text": "x",
                                 "session": {"session_id": "s1"}})
        assert result["status"] == "FAILED"
        assert result["delivery"]["state"] == physical_delivery.FAILED

    def test_verified_evidence_prevents_the_three_failure_breaker(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        marker = "MARK-20261220"
        evidence = {
            "action": "type", "dispatched": True, "marker": marker,
            "before_probe": _probe(conversation_text="old"),
            "after_probe": _probe(conversation_text=f"old\n{marker}"),
        }
        _fake_adapter(monkeypatch, json.dumps(evidence), root)
        session_registry.register(root, agent="qoder", workspace=str(root),
                                  provider="uia", session_id="s1")
        # An ONLINE_IDLE agent with an unread user instruction.
        from agent_evolution_protocol.coordination import conversation_journal, live_channel

        live_channel.heartbeat(root, "qoder", state="serving", ttl_s=3600.0, pid=4242)
        conversation_journal.append_event(
            root, room="agent-legion", actor="user", source="user", kind="message",
            text="continue the task")
        transport = wake_daemon._adapter_transport(root, "qoder")

        def route(root, **kwargs):
            kwargs["workspace"] = str(root)
            return wake_daemon.route_wake(root, transports=[transport], **kwargs)

        summary = wake_daemon.watch_pass(
            root, workspace=str(root), now=1_800_000_000.0,
            probe=lambda root, workspace=None, now=None: {
                "agents": [{"agent": "qoder", "state": "ONLINE_IDLE", "blocked": False}]},
            route_fn=route)
        assert summary["woken"] == 1
        assert summary["blocked"] == 0
        row = summary["results"][0]
        assert row["action"] == "woken"
        assert row["status"] == "DELIVERED"
