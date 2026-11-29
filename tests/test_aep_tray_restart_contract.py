"""Static guardrails for the repository-bound, non-destructive tray restart.

These tests intentionally do not launch WSH, PowerShell, a tray process, or a
scheduled task.  They protect the contract that an old tray is never located
through WMI or terminated by a broad process-name/command-line match.
"""
from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = (ROOT / "start-aep-tray.vbs").read_text(encoding="utf-8")
RESTART = (ROOT / "restart-aep-tray.cmd").read_text(encoding="utf-8")


def test_launcher_resolves_pwsh_without_a_hardcoded_program_files_path():
    assert "Function ResolvePwsh" in LAUNCHER
    assert "%AEP_PWSH%" in LAUNCHER
    assert "%LOCALAPPDATA%" in LAUNCHER
    assert 'C:\\Program Files\\PowerShell\\7\\pwsh.exe' not in LAUNCHER


def test_restart_never_uses_wmi_or_a_broad_process_kill():
    forbidden = ("Get-CimInstance", "Win32_Process", "Stop-Process", "taskkill", "wmic")
    assert all(token not in RESTART for token in forbidden)
    assert "AEP-Tray-Controller-SingleInstance" in RESTART
    assert "SAFE_RESTART_REFUSED" in RESTART
    assert "No process was killed" in RESTART
    assert "AEP_PWSH_OVERRIDE=%AEP_PWSH%" in RESTART


def test_restart_launches_only_the_repository_relative_vbs_launcher():
    assert 'wscript.exe "%~dp0start-aep-tray.vbs"' in RESTART
    assert "LAUNCH_REQUESTED" in RESTART
    assert "This proves neither Core health nor desktop message delivery" in RESTART
