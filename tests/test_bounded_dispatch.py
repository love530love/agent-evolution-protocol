"""TASK-010 / TASK-010B: bounded proactive dispatch and optional tray notice."""
from __future__ import annotations

from pathlib import Path

import pytest

from agent_evolution_protocol.coordination import bounded_dispatch, tray_notification


def _decision(event_id: str = "E-BOUND", *, candidates=None) -> dict:
    return {
        "schema": "aep-quota-failover-decision-v1",
        "event_id": event_id,
        "classification": "QUOTA_EXHAUSTED",
        "yield_reason": "quota_exhausted",
        "candidates": candidates if candidates is not None else ["codex", "qoder", "workbuddyai"],
        "failover": {"failover_id": "F1", "checkpoint_file": "liveness/checkpoints/F1.json"},
    }


def test_dispatch_is_bounded_per_event_candidates_and_window(tmp_path):
    root = tmp_path / "coord"
    root.mkdir()
    calls = []
    dispatcher = bounded_dispatch.BoundedDispatcher(
        root, max_per_event=1, max_candidates=2, max_per_window=3,
        sink=lambda plan: calls.append(plan["event_id"]))

    first = dispatcher.dispatch_from_decision(_decision("E1"), now=1000.0)
    assert first["status"] == "DISPATCHED"
    assert first["dispatch_count"] == 1
    assert first["candidates"] == ["codex", "qoder"]
    assert calls == ["E1"]

    dup = dispatcher.dispatch_from_decision(_decision("E1"), now=1001.0)
    assert dup["status"] == "EVENT_CAP_REACHED"
    assert calls == ["E1"]

    second = dispatcher.dispatch_from_decision(_decision("E2"), now=1002.0)
    third = dispatcher.dispatch_from_decision(_decision("E3"), now=1003.0)
    fourth = dispatcher.dispatch_from_decision(_decision("E4"), now=1004.0)
    assert fourth["status"] == "WINDOW_CAP_REACHED"
    assert calls == ["E1", "E2", "E3"]


def test_dispatch_refuses_without_checkpoint(tmp_path):
    root = tmp_path / "coord"
    root.mkdir()
    dispatcher = bounded_dispatch.BoundedDispatcher(root)
    bad = _decision()
    bad["failover"] = {"failover_id": "F1", "checkpoint_file": ""}
    with pytest.raises(ValueError, match="checkpoint"):
        dispatcher.dispatch_from_decision(bad)


def test_dispatch_default_sink_is_inert(tmp_path):
    root = tmp_path / "coord"
    root.mkdir()
    outcome = bounded_dispatch.BoundedDispatcher(root).dispatch_from_decision(_decision())
    assert outcome["sink_outcome"] == {"sink": "record_only", "event_id": "E-BOUND", "executed": False}
    assert (root / "bounded-dispatch" / "E-BOUND.json").is_file()


def test_010b_tray_notification_degrades_without_affecting_dispatch(tmp_path, monkeypatch):
    root = tmp_path / "coord"
    root.mkdir()
    calls = []

    def _failing_notify(_plan):
        calls.append("tray")
        raise RuntimeError("tray hidden / no desktop session")

    dispatcher = bounded_dispatch.BoundedDispatcher(
        root, sink=lambda plan: calls.append("sink"), tray_notify=_failing_notify)
    outcome = dispatcher.dispatch_from_decision(_decision("E-TRAY"))
    assert outcome["status"] == "DISPATCHED"
    assert outcome["tray"]["ok"] is False
    assert outcome["tray"]["degraded"] is True
    assert "tray hidden" in outcome["tray"]["error"]
    assert calls == ["sink", "tray"]


def test_010b_file_request_and_balloon_failure_are_non_blocking(tmp_path, monkeypatch):
    root = tmp_path / "coord"
    root.mkdir()
    plan = {"event_id": "E-NOTICE", "yield_reason": "quota_exhausted", "candidates": ["codex"]}
    ok = tray_notification.notify(plan, coord_root=root)
    assert ok["ok"] is True and ok["mode"] == "file_request"
    assert len(tray_notification.read_pending(root)) == 1

    monkeypatch.setattr(tray_notification.subprocess, "run",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no desktop")))
    degraded = tray_notification.notify(plan, coord_root=root, use_balloon=True, timeout_s=1.0)
    assert degraded["ok"] is False and degraded["degraded"] is True


def test_010_exhausted_candidates_and_repeated_tick_never_wake(tmp_path):
    root = tmp_path / "coord"
    root.mkdir()
    wakes = []
    dispatcher = bounded_dispatch.BoundedDispatcher(root, sink=lambda p: wakes.append(p))
    decision = _decision("E-EMPTY", candidates=[])
    first = dispatcher.dispatch_from_decision(decision, now=1000.0)
    assert first["status"] == "NEEDS_HUMAN_ATTENTION"
    assert first["fire_stopped"] is True
    assert wakes == []
    for tick in range(3):
        again = dispatcher.dispatch_from_decision(decision, now=1001.0 + tick)
        assert again["status"] == "EVENT_CAP_REACHED"
    assert wakes == []


def test_010b_duplicate_notification_and_failure_are_single_and_non_blocking(tmp_path, monkeypatch):
    root = tmp_path / "coord"
    root.mkdir()
    plan = {"event_id": "E-SINGLE-NOTICE", "yield_reason": "quota_exhausted", "candidates": ["codex"]}
    first = tray_notification.notify(plan, coord_root=root)
    second = tray_notification.notify(plan, coord_root=root)
    assert first["ok"] is True and second["ok"] is True
    assert first["path"] == second["path"]
    assert len(tray_notification.read_pending(root)) == 1

    def _boom(*_a, **_kw):
        raise RuntimeError("balloon unavailable")

    monkeypatch.setattr(tray_notification.subprocess, "run", _boom)
    degraded = tray_notification.notify(plan, coord_root=root, use_balloon=True)
    assert degraded["ok"] is False and degraded["degraded"] is True
    assert len(tray_notification.read_pending(root)) == 1


def test_fi07_wake_timeout_and_multi_tick_fire_stopped_without_infinite_retry(tmp_path):
    root = tmp_path / "coord"
    root.mkdir()
    attempts = []

    def _timeout_sink(_plan):
        attempts.append("wake")
        raise TimeoutError("wake timed out")

    dispatcher = bounded_dispatch.BoundedDispatcher(root, sink=_timeout_sink)
    decision = _decision("E-FI07")
    first = dispatcher.dispatch_from_decision(decision, now=1000.0)
    assert first["status"] == "NEEDS_HUMAN_ATTENTION"
    assert first["fire_stopped"] is True
    assert first["sink_outcome"]["status"] == "OUTCOME_UNKNOWN"
    for tick in range(5):
        result = dispatcher.dispatch_from_decision(decision, now=1001.0 + tick)
        assert result["fire_stopped"] is True
        assert result["status"] == "EVENT_CAP_REACHED"
    assert len(attempts) == 1


def test_fi08_notification_failure_does_not_rollback_or_redispatch(tmp_path):
    root = tmp_path / "coord"
    root.mkdir()
    notices = []
    state_file = root / "task_states" / "TASK-8.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text('{"owner": "commander-b"}', encoding="utf-8")
    before = state_file.read_bytes()

    def _notify(_plan):
        notices.append("notice")
        raise RuntimeError("tray unavailable")

    dispatcher = bounded_dispatch.BoundedDispatcher(
        root, sink=lambda _p: {"ok": True}, tray_notify=_notify)
    outcome = dispatcher.dispatch_from_decision(_decision("E-FI08"))
    assert outcome["status"] == "DISPATCHED"
    assert outcome["tray"]["degraded"] is True
    assert state_file.read_bytes() == before
    again = dispatcher.dispatch_from_decision(_decision("E-FI08"), now=1001.0)
    assert again["status"] == "EVENT_CAP_REACHED"
    assert notices == ["notice"]


def test_fi09_capability_mismatch_candidates_are_skipped(tmp_path):
    root = tmp_path / "coord"
    root.mkdir()
    wakes = []
    dispatcher = bounded_dispatch.BoundedDispatcher(root, sink=lambda p: wakes.append(p["candidates"]))
    decision = _decision("E-FI09", candidates=[
        {"agent": "qoder", "capabilities": ["build"]},
        {"agent": "codex", "capabilities": ["compile", "scout"]},
    ])
    decision["required_capability"] = "compile"
    outcome = dispatcher.dispatch_from_decision(decision)
    assert outcome["candidates"] == ["codex"]
    assert outcome["skipped_capability"] == ["qoder"]
    assert wakes == [["codex"]]

    dispatcher2 = bounded_dispatch.BoundedDispatcher(root, sink=lambda p: wakes.append(p["candidates"]))
    decision2 = _decision("E-FI09B", candidates=["qoder", "codex"])
    decision2["required_capability"] = "compile"
    decision2["candidate_capabilities"] = {"qoder": ["build"], "codex": ["compile"]}
    outcome2 = dispatcher2.dispatch_from_decision(decision2)
    assert outcome2["candidates"] == ["codex"]
    assert outcome2["skipped_capability"] == ["qoder"]


def test_b_stage_wake_sink_requires_allowlist_and_single_dispatch(tmp_path, monkeypatch):
    from agent_evolution_protocol.coordination import bounded_dispatch as bd

    root = tmp_path / "coord"
    root.mkdir()
    routed = []
    monkeypatch.setattr(
        "agent_evolution_protocol.coordination.wake_daemon.route_wake",
        lambda _root, **kw: routed.append(kw) or {"status": "DELIVERED"})

    with pytest.raises(ValueError, match="allowed_agents"):
        bd.wake_daemon_sink(root)
    with pytest.raises(ValueError, match="allowed_agents"):
        bd.wake_daemon_sink(root, allowed_agents=set())

    sink = bd.wake_daemon_sink(root, allowed_agents={"codex"})
    dispatcher = bd.BoundedDispatcher(root, sink=sink)
    with pytest.raises(ValueError, match="checkpoint"):
        dispatcher.dispatch_from_decision({**_decision("E-NO-CKPT"), "failover": {}})
    assert routed == []

    denied = dispatcher.dispatch_from_decision(
        {**_decision("E-DENY"), "candidates": ["unlisted"]})
    assert denied["status"] == "NEEDS_HUMAN_ATTENTION"
    assert denied["sink_outcome"]["status"] == "DENIED"
    assert routed == []

    allowed = dispatcher.dispatch_from_decision(
        {**_decision("E-ALLOW"), "candidates": ["codex"]})
    assert allowed["status"] == "DISPATCHED"
    assert allowed["sink_outcome"]["ok"] is True
    assert len(routed) == 1 and routed[0]["agent"] == "codex"
    assert dispatcher.dispatch_from_decision(
        {**_decision("E-ALLOW"), "candidates": ["codex"]})["status"] == "EVENT_CAP_REACHED"
    assert len(routed) == 1
