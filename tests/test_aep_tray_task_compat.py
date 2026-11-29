"""Static guardrails for tray/installer task-query compatibility.

These tests deliberately never register, start, stop, or query an OS task.
They protect the script contracts that must work in PowerShell 7 installations
where the ``ScheduledTasks`` module is unavailable.
"""

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
TRAY = (REPO_ROOT / "scripts" / "aep-tray.ps1").read_text(encoding="utf-8")
INSTALLER = (REPO_ROOT / "scripts" / "install-aep-service.ps1").read_text(encoding="utf-8")


def test_tray_uses_native_read_only_task_query_not_scheduledtasks_module():
    assert "function Test-ScheduledTaskRegistered" in TRAY
    assert "schtasks.exe /Query /TN $Name" in TRAY
    assert "Get-ScheduledTask" not in TRAY
    assert "CORE_HEALTHY" in TRAY
    assert "CORE_STALE" in TRAY


def test_tray_rejects_future_heartbeat_as_fresh():
    assert "$ageSeconds -ge 0" in TRAY
    assert "$ageSeconds -le $maxAgeSeconds" in TRAY


def test_installer_has_schtasks_fallback_and_does_not_overwrite_existing_receipt_when_unelevated():
    assert "function Get-AepTaskEvidence" in INSTALLER
    assert "query_backend = 'schtasks.exe'" in INSTALLER
    assert "schtasks.exe /Query /TN $Name" in INSTALLER
    refusal = INSTALLER.split("if (-not $isAdmin)", 1)[1].split("$result =", 1)[0]
    assert "-not (Test-Path -LiteralPath $receipt -PathType Leaf)" in refusal
    assert "status = 'NOT_ELEVATED'" in refusal


def test_installer_does_not_call_task_registered_a_running_or_delivered_service():
    assert "$result.status = 'TASK_REGISTERED'" in INSTALLER
    assert "fresh identity-bound heartbeat" in INSTALLER
    assert "$result.status = 'INSTALLED'" not in INSTALLER
