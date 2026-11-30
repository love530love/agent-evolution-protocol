"""The daemon treats a deferral as scheduled work: queued, audible, not sent."""
import json
from pathlib import Path
import subprocess

from agent_evolution_protocol.coordination import wake_daemon


def _setup(tmp_path, monkeypatch, event: dict) -> Path:
    queue = tmp_path / "wake_queue"
    queue.mkdir()
    adapters = tmp_path / "wake_adapters"
    adapters.mkdir()
    (adapters / "qoder.ps1").write_text("", encoding="utf-8")
    (adapters / "ui_fallback.ps1").write_text("", encoding="utf-8")
    monkeypatch.setattr(wake_daemon, "QUEUE", queue)
    monkeypatch.setattr(wake_daemon, "DONE", tmp_path / "wake_done")
    monkeypatch.setattr(wake_daemon, "FAILED", tmp_path / "wake_failed")
    monkeypatch.setattr(wake_daemon, "PENDING", tmp_path / "wake_pending")
    monkeypatch.setattr(wake_daemon, "LOG", tmp_path / "wake_log.jsonl")
    monkeypatch.setattr(wake_daemon, "ADAPTERS", adapters)
    monkeypatch.setattr(wake_daemon, "_DEFER_LOGGED", {})
    path = queue / "defer.json"
    payload = {"id": "defer", "type": "wake_request", "sender": "codex", "to": "qoder",
               "task": "T1", "reason": "check status"}
    payload.update(event)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _log_entries(tmp_path) -> list[dict]:
    return [json.loads(line) for line in
            (tmp_path / "wake_log.jsonl").read_text(encoding="utf-8").splitlines()]


def test_future_deferral_stays_queued_and_adapter_never_runs(tmp_path, monkeypatch):
    wake = _setup(tmp_path, monkeypatch, {"defer_until": "2099-01-01T00:00:00+00:00"})
    calls = []
    monkeypatch.setattr(wake_daemon.subprocess, "run", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(wake_daemon.shutil, "which", lambda name: "pwsh.exe")

    assert wake_daemon.consume(wake) == 0
    assert calls == []
    assert wake.is_file()
    assert _log_entries(tmp_path)[-1]["status"] == "deferred-until"

    # The throttle keeps a watch loop from writing one line per tick.
    assert wake_daemon.consume(wake) == 0
    assert [entry["status"] for entry in _log_entries(tmp_path)].count("deferred-until") == 1


def test_invalid_deferral_is_quarantined_not_run(tmp_path, monkeypatch):
    wake = _setup(tmp_path, monkeypatch, {"defer_until": "when quota resets"})
    calls = []
    monkeypatch.setattr(wake_daemon.subprocess, "run", lambda *a, **k: calls.append((a, k)))

    assert wake_daemon.consume(wake) == 1
    assert calls == []
    assert (tmp_path / "wake_failed" / "defer.json").is_file()
    assert _log_entries(tmp_path)[-1]["status"] == "invalid-defer-until"


def test_passed_deferral_dispatches_normally(tmp_path, monkeypatch):
    wake = _setup(tmp_path, monkeypatch, {"defer_until": "2020-01-01T00:00:00+00:00"})
    (tmp_path / "wake_adapters" / "qoder.ps1").write_text("", encoding="utf-8")
    report = json.dumps({"status": "window-focused-no-delivery", "task_delivered": False})
    monkeypatch.setattr(wake_daemon.shutil, "which", lambda name: "pwsh.exe")
    monkeypatch.setattr(wake_daemon.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, report, ""))

    assert wake_daemon.consume(wake) == 0
    assert (tmp_path / "wake_done" / "defer.json").is_file()
    assert _log_entries(tmp_path)[-1]["status"] == "adapter-executed"
