"""Static contracts for Core installation with an interactive tray dashboard."""

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALLER = (REPO_ROOT / "scripts" / "install-aep-service.ps1").read_text(encoding="utf-8")
UNINSTALLER = (REPO_ROOT / "scripts" / "uninstall-aep-service.ps1").read_text(encoding="utf-8")
TRAY = (REPO_ROOT / "scripts" / "aep-tray.ps1").read_text(encoding="utf-8")
VBS_LAUNCHER = (REPO_ROOT / "start-aep-tray.vbs").read_text(encoding="utf-8")
CMD_LAUNCHER = (REPO_ROOT / "start-aep-tray.cmd").read_text(encoding="utf-8")


def test_install_registers_and_requests_the_interactive_logon_tray_task():
    assert "[string]$TrayTaskName = 'AEP-Tray'" in INSTALLER
    assert "start-aep-tray.vbs" in INSTALLER
    assert "schtasks.exe /Create /TN $Name /TR $taskCommand /SC ONLOGON" in INSTALLER
    assert "/RL LIMITED /IT /F" in INSTALLER
    assert "schtasks.exe /Run /TN $Name" in INSTALLER
    assert "launch_requested = $true" in INSTALLER


def test_tray_stays_separate_from_the_system_core_host():
    assert "Session 0 Core Host must never own the desktop UI" in INSTALLER
    assert "interactive session" in INSTALLER
    assert "AEP-CoreHost" in INSTALLER


def test_uninstall_removes_core_and_tray_scheduled_tasks_with_native_schtasks():
    assert "$trayTaskName = 'AEP-Tray'" in UNINSTALLER
    assert "foreach ($name in @($taskName, $trayTaskName))" in UNINSTALLER
    assert "schtasks.exe /Delete /TN $name /F" in UNINSTALLER
    assert "Get-ScheduledTask" not in UNINSTALLER


def test_tray_launchers_request_sta_and_the_host_writes_a_diagnostic_receipt():
    assert "-Sta -NoLogo" in VBS_LAUNCHER
    assert "-Sta -NoLogo" in CMD_LAUNCHER
    assert "AEP tray requires an STA PowerShell host." in TRAY
    assert "aep-tray-startup.json" in TRAY
    assert "Write-TrayStartupReceipt -Status 'RUNNING'" in TRAY
    assert "Write-TrayStartupReceipt -Status 'FAILED'" in TRAY
    assert "[System.Drawing.Icon]::FromFile" not in TRAY
    assert "New-Object System.Drawing.Icon" in TRAY
