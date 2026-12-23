"""TASK-007 / FI-01: strict PowerShell 7 resolution with no 5.1 fallback."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    commander_uia,
    deploy_check,
    powershell7,
    transcript_patrol,
    wake_daemon,
)
from agent_evolution_protocol.coordination import ui_fallback
from agent_evolution_protocol.relay import duty


def test_resolves_pwsh_from_path_verbatim(tmp_path, monkeypatch):
    executable = tmp_path / "pwsh.exe"
    executable.write_bytes(b"")
    monkeypatch.setattr(
        powershell7.shutil, "which",
        lambda name, path=None: str(executable) if name == "pwsh.exe" else None,
    )
    assert powershell7.resolve_pwsh7(env={"PATH": str(tmp_path)}) == str(executable)


def test_resolves_standard_install_when_path_is_stale(tmp_path, monkeypatch):
    install = tmp_path / "PowerShell" / "7" / "pwsh.exe"
    install.parent.mkdir(parents=True)
    install.write_bytes(b"")
    env = {"PATH": str(tmp_path / "empty"), "ProgramFiles": str(tmp_path)}
    monkeypatch.setattr(powershell7.shutil, "which", lambda name, path=None: None)
    assert powershell7.resolve_pwsh7(env=env) == str(install)


def test_fi01_fail_closed_when_only_windows_powershell_51_exists(tmp_path, monkeypatch):
    """Hide pwsh.exe, leave only powershell.exe (5.1): no silent degradation."""
    legacy = tmp_path / "powershell.exe"
    legacy.write_bytes(b"")
    env = {"PATH": str(tmp_path), "ProgramFiles": str(tmp_path / "no-pwsh")}
    monkeypatch.setattr(powershell7, "_STANDARD_ROOTS", (str(tmp_path / "no-pwsh"),))
    monkeypatch.setattr(
        powershell7.shutil, "which",
        lambda name, path=None: str(legacy) if name == "powershell.exe" else None,
    )
    with pytest.raises(powershell7.PowerShell7Missing) as exc:
        powershell7.resolve_pwsh7(env=env)
    assert powershell7.DIAGNOSTIC_CODE in str(exc.value)
    assert "5.1 is not an accepted fallback" in str(exc.value)


def test_no_caller_retains_a_51_fallback():
    assert "powershell.exe" not in cli._pwsh.__code__.co_consts
    source = Path(cli.__file__).read_text(encoding="utf-8")
    assert 'shutil.which("powershell.exe") or "powershell.exe"' not in source


def test_callers_fail_closed_when_pwsh7_missing(tmp_path, monkeypatch):
    def _missing(**_kwargs):
        raise powershell7.PowerShell7Missing()

    monkeypatch.setattr(powershell7, "resolve_pwsh7", _missing)
    assert duty._pwsh_path() == ""
    captured = transcript_patrol.capture({"agent": "a", "process": "p"}, tmp_path / "out.txt")
    assert captured["reason"] == "pwsh_missing"
    assert captured["diagnostic_code"] == powershell7.DIAGNOSTIC_CODE
    with pytest.raises(powershell7.PowerShell7Missing):
        cli._pwsh()


def test_fi01_call_site_coverage_audit_is_clean():
    """No Python source bypasses the unified resolver with a direct 5.1 launch."""
    root = Path(cli.__file__).resolve().parents[2]
    report = powershell7.audit_call_sites(root / "agent_evolution_protocol", repo_root=root)
    assert report["clean"], report["unexpected_python_hits"]
    assert report["documented_legacy_islands"]


def test_verify_pwsh7_checks_real_major_version(tmp_path, monkeypatch):
    exe = tmp_path / "pwsh.exe"
    exe.write_bytes(b"")
    calls = []

    def _run(argv, **_kwargs):
        calls.append(argv)
        return type("R", (), {"returncode": 0, "stdout": "7\n", "stderr": ""})()

    monkeypatch.setattr(powershell7.subprocess, "run", _run)
    ok = powershell7.verify_pwsh7(str(exe))
    assert ok["ok"] is True and ok["major"] == 7 and ok["diagnostic_code"] == ""
    assert "$PSVersionTable.PSVersion.Major" in calls[0][-1]

    monkeypatch.setattr(
        powershell7.subprocess, "run",
        lambda argv, **_kwargs: type("R", (), {"returncode": 0, "stdout": "5\n", "stderr": ""})())
    bad = powershell7.verify_pwsh7(str(exe))
    assert bad["ok"] is False and bad["major"] == 5
    assert bad["diagnostic_code"] == "PWSH7_VERSION_MISMATCH"


def test_verify_pwsh7_timeout_returns_diagnostic_not_exception(tmp_path, monkeypatch):
    exe = tmp_path / "pwsh.exe"
    exe.write_bytes(b"")

    def _timeout(*_args, **_kwargs):
        raise powershell7.subprocess.TimeoutExpired("pwsh.exe", 15)

    monkeypatch.setattr(powershell7.subprocess, "run", _timeout)
    verdict = powershell7.verify_pwsh7(str(exe), timeout=15)
    assert verdict["ok"] is False
    assert verdict["diagnostic_code"] == "PWSH7_EXEC_VERIFY_FAILED"
