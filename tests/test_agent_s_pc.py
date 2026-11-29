from __future__ import annotations

import json
from pathlib import Path
import subprocess

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import agent_s_pc


def _bundle(root: Path) -> Path:
    bundle = root / "AgentS-Windows-x64"
    (bundle / "PcTools").mkdir(parents=True)
    (bundle / "DeepSeekRuntime").mkdir()
    (bundle / "AgentS.Windows.exe").write_bytes(b"agent-s")
    (bundle / "PcTools" / "pc.ps1").write_text(
        "\n".join((
            "SetProcessDPIAware",
            "'apps'",
            "'tree'",
            "'click'",
            "'type'",
            "'key'",
        )),
        encoding="utf-8",
    )
    (bundle / "DeepSeekRuntime" / "this-pc.patch.yml").write_text(
        "url: AGENT_S_PC_URL\nauthorization: AGENT_S_PC_AUTHORIZATION\n",
        encoding="utf-8",
    )
    return bundle


def test_inspect_is_static_and_describes_the_boundary(tmp_path):
    result = agent_s_pc.inspect_install(_bundle(tmp_path))
    assert result["status"] == "READY_FOR_READONLY_PROBE"
    assert result["desktop_input_performed"] is False
    assert result["delivery_verified"] is False
    assert result["mcp_endpoint_verified"] is False
    assert result["runtime_mcp_reference"]["environment_driven"] is True
    assert result["files"]["PcTools/pc.ps1"]["sha256"].startswith("sha256:")


def test_inspect_reports_an_incomplete_bundle_without_throwing(tmp_path):
    result = agent_s_pc.inspect_install(tmp_path / "missing")
    assert result["status"] == "INSTALL_INCOMPLETE"
    assert result["reason"] == "AGENT_S_ROOT_MISSING"
    assert result["probe_process_started"] is False


def test_probe_is_a_preview_until_apply_is_explicit(monkeypatch, tmp_path):
    bundle = _bundle(tmp_path)
    pwsh = tmp_path / "pwsh.exe"
    pwsh.write_bytes(b"pwsh")
    monkeypatch.setattr(agent_s_pc, "_is_windows", lambda: True)
    monkeypatch.setattr(agent_s_pc, "_resolve_pwsh", lambda _value: str(pwsh))
    called = []
    monkeypatch.setattr(agent_s_pc.subprocess, "run", lambda *args, **kwargs: called.append((args, kwargs)))
    digest = agent_s_pc.inspect_install(bundle)["script_sha256"]
    result = agent_s_pc.probe_apps(bundle, script_sha256=digest)
    assert result["status"] == "PREVIEW"
    assert result["reason"] == "READ_ONLY_APPS_PROBE_NOT_EXECUTED"
    assert result["probe_process_started"] is False
    assert called == []
    assert result["argv"][-1] == "apps"


def test_apply_runs_only_the_apps_verb_and_never_claims_delivery(monkeypatch, tmp_path):
    bundle = _bundle(tmp_path)
    pwsh = tmp_path / "pwsh.exe"
    pwsh.write_bytes(b"pwsh")
    monkeypatch.setattr(agent_s_pc, "_is_windows", lambda: True)
    monkeypatch.setattr(agent_s_pc, "_resolve_pwsh", lambda _value: str(pwsh))
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "Qoder (Qoder)\nCodeBuddy (CodeBuddy)\n", "")

    monkeypatch.setattr(agent_s_pc.subprocess, "run", fake_run)
    digest = agent_s_pc.inspect_install(bundle)["script_sha256"]
    result = agent_s_pc.probe_apps(bundle, apply=True, timeout=9, script_sha256=digest)
    assert result["status"] == "APPS_OBSERVED"
    assert result["windows"] == ["Qoder (Qoder)", "CodeBuddy (CodeBuddy)"]
    assert result["desktop_input_performed"] is False
    assert result["message_visible"] is False
    assert result["agent_ack"] is False
    assert result["delivery_verified"] is False
    assert calls[0][0][-1] == "apps"
    assert "powershell.exe" not in " ".join(calls[0][0]).casefold()
    assert Path(calls[0][0][-2]) != bundle / "PcTools" / "pc.ps1"
    assert result["executed_script_sha256"] == digest
    assert result["script_snapshot_removed"] is True


def test_nonzero_read_only_probe_is_not_promoted(monkeypatch, tmp_path):
    bundle = _bundle(tmp_path)
    pwsh = tmp_path / "pwsh.exe"
    pwsh.write_bytes(b"pwsh")
    monkeypatch.setattr(agent_s_pc, "_is_windows", lambda: True)
    monkeypatch.setattr(agent_s_pc, "_resolve_pwsh", lambda _value: str(pwsh))
    monkeypatch.setattr(
        agent_s_pc.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 2, "", "no desktop"),
    )
    result = agent_s_pc.probe_apps(
        bundle, apply=True, script_sha256=agent_s_pc.inspect_install(bundle)["script_sha256"])
    assert result["status"] == "APPS_PROBE_FAILED"
    assert result["reason"] == "PCTOOLS_APPS_NONZERO"
    assert result["delivery_verified"] is False


def test_probe_requires_an_explicit_fingerprint(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_s_pc, "_is_windows", lambda: True)
    result = agent_s_pc.probe_apps(_bundle(tmp_path))
    assert result["status"] == "SCRIPT_FINGERPRINT_REQUIRED"
    assert result["probe_process_started"] is False


def test_fingerprint_mismatch_never_starts_the_probe(monkeypatch, tmp_path):
    bundle = _bundle(tmp_path)
    called = []
    monkeypatch.setattr(agent_s_pc, "_is_windows", lambda: True)
    monkeypatch.setattr(agent_s_pc.subprocess, "run", lambda *args, **kwargs: called.append((args, kwargs)))
    result = agent_s_pc.probe_apps(bundle, apply=True, script_sha256="sha256:" + "0" * 64)
    assert result["status"] == "SCRIPT_FINGERPRINT_MISMATCH"
    assert result["probe_process_started"] is False
    assert called == []


def test_non_windows_platform_is_rejected_before_running(monkeypatch, tmp_path):
    bundle = _bundle(tmp_path)
    monkeypatch.setattr(agent_s_pc, "_is_windows", lambda: False)
    result = agent_s_pc.probe_apps(
        bundle, apply=True, script_sha256=agent_s_pc.inspect_install(bundle)["script_sha256"])
    assert result["status"] == "PLATFORM_UNSUPPORTED"
    assert result["probe_process_started"] is False


def test_coord_desktop_exposes_preview_and_explicit_probe(monkeypatch, tmp_path, capsys):
    bundle = _bundle(tmp_path)
    inspect_args = cli.build_parser().parse_args([
        "--coord-root", str(tmp_path / "coordination"),
        "coord-desktop", "agent-s-inspect", "--agent-s-root", str(bundle),
    ])
    cli.coord_desktop(inspect_args)
    inspected = json.loads(capsys.readouterr().out)
    assert inspected["status"] == "READY_FOR_READONLY_PROBE"

    monkeypatch.setattr(
        cli.agent_s_pc,
        "probe_apps",
        lambda root, timeout, apply, script_sha256: {
            "status": "APPS_OBSERVED",
            "root": str(root),
            "timeout_seconds": timeout,
            "apply_requested": apply,
            "expected_script_sha256": script_sha256,
            "desktop_input_performed": False,
            "delivery_verified": False,
        },
    )
    probe_args = cli.build_parser().parse_args([
        "coord-desktop", "agent-s-probe", "--agent-s-root", str(bundle),
        "--timeout", "7", "--script-sha256",
        agent_s_pc.inspect_install(bundle)["script_sha256"], "--apply",
    ])
    cli.coord_desktop(probe_args)
    observed = json.loads(capsys.readouterr().out)
    assert observed["status"] == "APPS_OBSERVED"
    assert observed["apply_requested"] is True


def test_coord_desktop_rejects_apply_for_other_actions(tmp_path):
    args = cli.build_parser().parse_args([
        "coord-desktop", "inventory", "--apply",
    ])
    try:
        cli.coord_desktop(args)
    except cli.ProtocolError as exc:
        assert "--apply is only valid" in str(exc)
    else:
        raise AssertionError("unexpectedly accepted --apply for inventory")


def test_pin_persists_exact_bundle_identity_and_allows_only_pinned_probe(monkeypatch, tmp_path):
    bundle = _bundle(tmp_path)
    coord = tmp_path / "coordination"
    pwsh = tmp_path / "pwsh.exe"
    pwsh.write_bytes(b"pwsh")
    monkeypatch.setattr(agent_s_pc, "_is_windows", lambda: True)
    monkeypatch.setattr(agent_s_pc, "_resolve_pwsh", lambda _value: str(pwsh))
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "Qoder (Qoder)\n", "")

    monkeypatch.setattr(agent_s_pc.subprocess, "run", fake_run)
    pinned = agent_s_pc.pin_backend(coord, pin_id="agent-s-local", bundle_root=bundle)
    assert pinned["status"] == "PINNED"
    assert pinned["desktop_input_performed"] is False
    inspected = agent_s_pc.inspect_pin(coord, pin_id="agent-s-local")
    assert inspected["status"] == "PIN_READY"

    preview = agent_s_pc.probe_pinned_apps(coord, pin_id="agent-s-local")
    assert preview["status"] == "PREVIEW"
    assert preview["backend_pin_verified"] is True
    assert calls == []

    observed = agent_s_pc.probe_pinned_apps(coord, pin_id="agent-s-local", apply=True)
    assert observed["status"] == "APPS_OBSERVED"
    assert observed["backend_pin_verified"] is True
    assert observed["executed_from_snapshot"] is True
    assert calls[0][0][-1] == "apps"
    assert Path(calls[0][0][-2]) != bundle / "PcTools" / "pc.ps1"


def test_pinned_probe_refuses_changed_script_before_starting_process(monkeypatch, tmp_path):
    bundle = _bundle(tmp_path)
    coord = tmp_path / "coordination"
    monkeypatch.setattr(agent_s_pc, "_is_windows", lambda: True)
    assert agent_s_pc.pin_backend(coord, pin_id="agent-s-local", bundle_root=bundle)["status"] == "PINNED"
    script = bundle / "PcTools" / "pc.ps1"
    script.write_text(script.read_text(encoding="utf-8") + "\n# changed", encoding="utf-8")
    calls = []
    monkeypatch.setattr(agent_s_pc.subprocess, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    result = agent_s_pc.probe_pinned_apps(coord, pin_id="agent-s-local", apply=True)
    assert result["status"] == "BACKEND_PIN_MISMATCH"
    assert result["probe_process_started"] is False
    assert calls == []


def test_pin_id_is_immutable_and_conflicts_on_another_bundle(tmp_path):
    coord = tmp_path / "coordination"
    first = _bundle(tmp_path / "first")
    second = _bundle(tmp_path / "second")
    assert agent_s_pc.pin_backend(coord, pin_id="agent-s-local", bundle_root=first)["status"] == "PINNED"
    same = agent_s_pc.pin_backend(coord, pin_id="agent-s-local", bundle_root=first)
    assert same["status"] == "PIN_EXISTS"
    conflict = agent_s_pc.pin_backend(coord, pin_id="agent-s-local", bundle_root=second)
    assert conflict["status"] == "PIN_CONFLICT"
