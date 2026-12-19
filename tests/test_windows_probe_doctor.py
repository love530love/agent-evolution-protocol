"""Read-only Windows readiness probe for `aep doctor --windows-probe`."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import roles_scaffold, windows_probe_doctor


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _write_roles(root: Path, payload) -> Path:
    path = roles_scaffold.roles_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    return path


def _healthy_roles(root: Path, *, commander: str = "qoder") -> None:
    _write_roles(root, {
        "schema": roles_scaffold.SCHEMA,
        "updated_at": "2026-12-23T00:00:00+00:00",
        "roles": {commander: "commander"},
        "pools": {
            "commander": [commander],
            "executor": [commander, "codex"],
            "catfish": ["codex"],
        },
        "agents": {commander: {"role": "commander"}, "codex": {"role": "catfish"}},
    })


def _checks(**overrides):
    base = {
        "platform": "win32",
        "uia": lambda: {"ok": True, "detail": "uiautomation importable"},
        "ocr": lambda: {"ok": False, "detail": "rapidocr_onnxruntime not installed",
                        "fix": "pip install rapidocr_onnxruntime  # Layer 2 OCR fallback"},
        "screenshot": lambda: {"ok": True, "detail": "Pillow ImageGrab importable"},
        "clipboard": lambda: {"ok": True, "detail": "OpenClipboard succeeded"},
        "powershell_policy": lambda: {"ok": True, "detail": "ExecutionPolicy=RemoteSigned"},
    }
    base.update(overrides)
    return base


def _by_name(report: dict) -> dict:
    return {row["name"]: row for row in report["checks"]}


def _run_cli(argv):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


class TestProbeReady:
    def test_healthy_windows_with_uia_is_ready(self, tmp_path):
        root = _root(tmp_path)
        _healthy_roles(root)
        report = windows_probe_doctor.probe(
            root, now="2026-12-23T01:00:00+00:00", **_checks())
        assert report["schema"] == windows_probe_doctor.SCHEMA
        assert report["at"] == "2026-12-23T01:00:00+00:00"
        assert report["coord_root"] == str(root)
        assert report["platform"] == "win32"
        assert report["windows"] is True
        assert report["ok"] is True
        assert report["ready"] is True
        rows = _by_name(report)
        assert [row["name"] for row in report["checks"]] == [
            "platform", "uia", "ocr", "screenshot", "clipboard",
            "powershell_policy", "roles_json"]
        assert rows["platform"]["required"] is True
        assert rows["uia"]["required"] is False
        assert rows["ocr"]["required"] is False
        assert rows["clipboard"]["required"] is True
        assert rows["powershell_policy"]["required"] is True
        assert rows["roles_json"]["required"] is True
        assert rows["uia"]["status"] == "ok"
        assert rows["ocr"]["status"] == "missing"
        assert rows["ocr"]["fix"].startswith("pip install rapidocr_onnxruntime")
        assert rows["roles_json"]["ok"] is True
        assert rows["roles_json"]["detail"]["issues"] == []
        assert report["roles"]["status"] == "ok"
        # A missing optional OCR layer is reported with its fix as guidance.
        assert "pip install rapidocr_onnxruntime  # Layer 2 OCR fallback" in report["guidance"]

    def test_ocr_only_environment_is_ready_with_a_uia_hint(self, tmp_path):
        root = _root(tmp_path)
        _healthy_roles(root)
        report = windows_probe_doctor.probe(root, **_checks(
            uia=lambda: {"ok": False, "detail": "uiautomation not installed",
                         "fix": "pip install uiautomation  # Layer 1 composer/conversation text"},
            ocr=lambda: {"ok": True, "detail": "rapidocr_onnxruntime importable"}))
        assert report["ok"] is True
        assert report["ready"] is True
        rows = _by_name(report)
        assert rows["uia"]["ok"] is False
        assert rows["ocr"]["ok"] is True
        assert "pip install uiautomation  # Layer 1 composer/conversation text" in report["guidance"]
        assert not any("install uiautomation (preferred)" in line for line in report["guidance"])

    def test_without_uia_or_ocr_the_environment_is_not_ready(self, tmp_path):
        root = _root(tmp_path)
        _healthy_roles(root)
        report = windows_probe_doctor.probe(root, **_checks(
            uia=lambda: False,
            ocr=lambda: False,
            screenshot=lambda: {"ok": True, "detail": "Pillow ImageGrab importable"}))
        assert report["ok"] is True  # only required checks decide ok
        assert report["ready"] is False
        assert any("install uiautomation (preferred) or rapidocr_onnxruntime + pillow" in line
                   for line in report["guidance"])

    def test_all_green_yields_the_ready_guidance(self, tmp_path):
        root = _root(tmp_path)
        _healthy_roles(root)
        report = windows_probe_doctor.probe(root, **_checks(
            ocr=lambda: {"ok": True, "detail": "rapidocr_onnxruntime importable"}))
        assert report["ok"] is True
        assert report["ready"] is True
        assert report["guidance"] == [
            "environment looks ready: start coord-watch and coord-cockpit"]


class TestProbeNotReady:
    def test_non_windows_platform_fails_the_required_platform_check(self, tmp_path):
        root = _root(tmp_path)
        _healthy_roles(root)
        report = windows_probe_doctor.probe(root, **_checks(platform="linux"))
        assert report["windows"] is False
        assert report["ok"] is False
        assert report["ready"] is False
        rows = _by_name(report)
        assert rows["platform"]["ok"] is False
        assert rows["platform"]["status"] == "unsupported"
        assert "run on Windows 11" in rows["platform"]["fix"]
        assert any("run on Windows 11" in line for line in report["guidance"])

    def test_clipboard_failure_blocks_readiness_with_a_fix(self, tmp_path):
        root = _root(tmp_path)
        _healthy_roles(root)
        report = windows_probe_doctor.probe(root, **_checks(
            clipboard=lambda: {"ok": False, "detail": "OpenClipboard returned false",
                               "fix": "another process may hold the clipboard"}))
        assert report["ok"] is False
        assert report["ready"] is False
        row = _by_name(report)["clipboard"]
        assert row["status"] == "missing"
        assert "another process may hold the clipboard" in row["fix"]
        assert "another process may hold the clipboard" in report["guidance"]

    def test_restricted_powershell_policy_reports_the_fix(self, tmp_path):
        root = _root(tmp_path)
        _healthy_roles(root)
        report = windows_probe_doctor.probe(root, **_checks(
            powershell_policy=lambda: {
                "ok": False, "detail": "ExecutionPolicy=Restricted",
                "fix": "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned"}))
        assert report["ok"] is False
        row = _by_name(report)["powershell_policy"]
        assert row["ok"] is False
        assert "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned" in row["fix"]
        assert "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned" in report["guidance"]

    def test_probe_exception_becomes_a_missing_check_with_the_default_fix(self, tmp_path):
        root = _root(tmp_path)
        _healthy_roles(root)

        def boom():
            raise RuntimeError("no shell")

        report = windows_probe_doctor.probe(root, **_checks(powershell_policy=boom))
        row = _by_name(report)["powershell_policy"]
        assert row["ok"] is False
        assert row["detail"] == "error: RuntimeError"
        assert row["fix"] == "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned"

    def test_roles_callback_exception_is_reported_as_invalid(self, tmp_path):
        root = _root(tmp_path)
        def boom():
            raise RuntimeError("bad roles")
        report = windows_probe_doctor.probe(root, roles=boom, **_checks())
        row = _by_name(report)["roles_json"]
        assert row["ok"] is False
        assert row["status"] == "invalid"
        assert row["detail"]["issues"] == ["error: RuntimeError"]
        assert "roles-scaffold" in row["fix"]
        assert report["ok"] is False


class TestRolesHealth:
    def test_missing_roles_file_is_reported_with_the_scaffold_fix(self, tmp_path):
        root = _root(tmp_path)
        report = windows_probe_doctor.probe(root, **_checks())
        assert report["ok"] is False
        row = _by_name(report)["roles_json"]
        assert row["status"] == "missing"
        assert row["detail"]["issues"] == ["roles.json missing"]
        assert "--roles-scaffold" in row["fix"]
        assert report["roles"]["status"] == "missing"

    def test_unreadable_roles_file_is_invalid(self, tmp_path):
        root = _root(tmp_path)
        _write_roles(root, "{not json")
        report = windows_probe_doctor.probe(root, **_checks())
        row = _by_name(report)["roles_json"]
        assert row["ok"] is False
        assert row["status"] == "invalid"
        assert row["detail"]["issues"] == ["unreadable: JSONDecodeError"]
        assert "repair or regenerate" in row["fix"]

    def test_non_object_roles_file_is_invalid(self, tmp_path):
        root = _root(tmp_path)
        _write_roles(root, json.dumps(["not", "an", "object"]))
        report = windows_probe_doctor.probe(root, **_checks())
        row = _by_name(report)["roles_json"]
        assert row["status"] == "invalid"
        assert row["detail"]["issues"] == ["roles.json is not an object"]

    def test_incomplete_roles_lists_every_issue(self, tmp_path):
        root = _root(tmp_path)
        _write_roles(root, {
            "schema": roles_scaffold.SCHEMA,
            "roles": {},
            "pools": {},
            "agents": {},
        })
        report = windows_probe_doctor.probe(root, **_checks())
        row = _by_name(report)["roles_json"]
        assert row["ok"] is False
        assert row["status"] == "incomplete"
        issues = row["detail"]["issues"]
        assert "pools.commander is empty" in issues
        assert "pools.executor is empty" in issues
        assert "pools.catfish is empty" in issues
        assert "no commander declared in roles/pools" in issues
        assert "edit shared/roles.json" in row["fix"]
        assert report["ok"] is False

    def test_schema_mismatch_is_reported(self, tmp_path):
        root = _root(tmp_path)
        _write_roles(root, {
            "schema": "some-other-schema",
            "roles": {"qoder": "commander"},
            "pools": {"commander": ["qoder"], "executor": ["qoder"], "catfish": ["codex"]},
        })
        report = windows_probe_doctor.probe(root, **_checks())
        row = _by_name(report)["roles_json"]
        assert row["status"] == "incomplete"
        assert row["detail"]["issues"] == ["schema mismatch"]

    def test_commander_declaration_accepts_roles_map_or_commander_pool(self):
        declared = windows_probe_doctor.liveness_commander_declared
        assert declared({"roles": {"qoder": "commander"}, "pools": {}}) is True
        assert declared({"roles": {}, "pools": {"commander": ["qoder"]}}) is True
        assert declared({"roles": {"qoder": "executor"}, "pools": {"commander": []}}) is False
        assert declared({}) is False


class TestResultNormalisation:
    def test_bool_dict_and_text_values(self):
        assert windows_probe_doctor._result(True) == {"ok": True, "detail": "", "fix": ""}
        assert windows_probe_doctor._result(False) == {"ok": False, "detail": "", "fix": ""}
        assert windows_probe_doctor._result("oops") == {
            "ok": False, "detail": "oops", "fix": ""}
        assert windows_probe_doctor._result({"ok": 1, "detail": "d", "fix": "f"}) == {
            "ok": True, "detail": "d", "fix": "f"}


class TestDoctorCli:
    def test_doctor_parser_exposes_the_windows_probe_flag(self):
        args = cli.build_parser().parse_args(["doctor"])
        assert args.windows_probe is False
        args = cli.build_parser().parse_args(["doctor", "--windows-probe"])
        assert args.windows_probe is True

    def test_doctor_windows_probe_prints_the_probe_report(self, tmp_path, monkeypatch):
        root = _root(tmp_path)
        seen = {}

        def fake_probe(coord_root):
            seen["root"] = Path(coord_root)
            return {"schema": windows_probe_doctor.SCHEMA, "sentinel": True,
                    "coord_root": str(coord_root)}

        monkeypatch.setattr(windows_probe_doctor, "probe", fake_probe)
        code, output = _run_cli([
            "--coord-root", str(root), "doctor", "--windows-probe"])
        assert code is None
        assert seen["root"] == root
        assert json.loads(output) == {
            "schema": windows_probe_doctor.SCHEMA, "sentinel": True,
            "coord_root": str(root)}
