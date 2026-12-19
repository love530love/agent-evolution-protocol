"""Static contracts for the tray <-> coord-supervisor linkage (v0.7.25)."""
from __future__ import annotations

import json
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
TRAY = (REPO_ROOT / "scripts" / "aep-tray.ps1").read_text(encoding="utf-8")
STRINGS = json.loads(
    (REPO_ROOT / "scripts" / "aep-tray.strings.json").read_text(encoding="utf-8"))
AEP_PS1 = (REPO_ROOT / "aep.ps1").read_text(encoding="utf-8")


def test_tray_script_stays_ascii_only():
    assert all(ord(ch) < 128 for ch in TRAY)


def test_tray_reads_supervisor_status_json_via_portable_runtime():
    assert "function Get-AepPythonPath" in TRAY
    assert "runtime" in TRAY and "python-runtime.json" in TRAY
    assert "function Invoke-AepCli" in TRAY
    assert "'coord-supervisor', 'status', '--json'" in TRAY
    assert "aep-coord-supervisor-v1" in TRAY
    assert "function Get-SupervisorStatus" in TRAY
    assert "WaitForExit($TimeoutMs)" in TRAY
    assert "-WindowStyle Hidden" in TRAY


def test_tray_can_start_and_gracefully_stop_supervisor():
    assert "function Start-SupervisorProcess" in TRAY
    assert "'coord-supervisor', 'run', '--workspace', $repoRoot" in TRAY
    assert "'coord-supervisor', 'stop', '--reason', 'tray-stop'" in TRAY
    assert "$UI.menu_supervisor_start" in TRAY
    assert "$UI.menu_supervisor_stop" in TRAY
    assert "$supervisorStartItem.Add_Click" in TRAY
    assert "$supervisorStopItem.Add_Click" in TRAY


def test_tray_opens_cockpit_url_from_status_report():
    assert "function Get-CockpitUrl" in TRAY
    assert "report.cockpit.url" in TRAY
    assert "http://127.0.0.1:8765/" in TRAY
    assert "$UI.menu_open_cockpit" in TRAY
    assert "$cockpitItem.Add_Click" in TRAY
    assert "Start-Process -FilePath $sup.cockpit_url" in TRAY
    assert "cockpit.token_hint" in TRAY
    assert "cockpit.enabled" in TRAY


def test_tray_merges_supervisor_state_into_status_and_tooltip():
    assert "function Get-SupervisorSummary" in TRAY
    assert "SUPERVISOR_RUNNING" in TRAY
    assert "SUPERVISOR_STOPPED" in TRAY
    assert "SUPERVISOR_UNKNOWN" in TRAY
    assert "$supervisorItem.Text = \"$($UI.menu_supervisor_status): $($sup.text)\"" in TRAY
    assert "$icon.Text = \"$($UI.title) - $($s.label) / $($sup.text)\"" in TRAY
    assert "$sup.detail" in TRAY


def test_tray_keeps_existing_core_host_contract():
    assert "function Test-ScheduledTaskRegistered" in TRAY
    assert "schtasks.exe /Query /TN $Name" in TRAY
    assert "Get-ScheduledTask" not in TRAY
    assert "CORE_HEALTHY" in TRAY
    assert "CORE_STALE" in TRAY
    assert "AEP tray requires an STA PowerShell host." in TRAY
    assert "aep-tray-startup.json" in TRAY
    assert "Write-TrayStartupReceipt -Status 'RUNNING'" in TRAY
    assert "Write-TrayStartupReceipt -Status 'FAILED'" in TRAY
    assert "New-Object System.Drawing.Icon" in TRAY
    assert "[System.Drawing.Icon]::FromFile" not in TRAY


def test_strings_sidecar_carries_supervisor_and_cockpit_labels():
    for key in (
        "title", "version", "menu_status", "menu_install", "menu_stop",
        "menu_receipt", "menu_about", "menu_exit", "label_prefix",
        "detail_live", "detail_stale", "detail_missing", "balloon_started",
        "msg_install", "msg_stop", "msg_no_receipt", "msg_about",
        "menu_supervisor_status", "menu_supervisor_start", "menu_supervisor_stop",
        "menu_open_cockpit", "label_supervisor_running", "label_supervisor_stopped",
        "label_supervisor_unknown", "cockpit_url_label", "cockpit_token_label",
        "msg_supervisor_started", "msg_supervisor_start_failed",
        "msg_supervisor_stop", "msg_supervisor_stop_failed",
        "msg_supervisor_unknown", "msg_cockpit_unavailable",
    ):
        assert key in STRINGS, key
        assert isinstance(STRINGS[key], str) and STRINGS[key].strip(), key
    assert "{0}" in STRINGS["msg_supervisor_started"]
    assert "{0}" in STRINGS["msg_supervisor_stop"]


def test_aep_launcher_forwards_all_arguments_to_the_package():
    assert "-m agent_evolution_protocol @args" in AEP_PS1
    assert "Get-AepRuntimeSpec" in AEP_PS1
