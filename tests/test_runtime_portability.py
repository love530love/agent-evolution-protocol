"""The self-sufficiency verdict must be decidable from the filesystem alone.

These tests build synthetic interpreters instead of reading the machine's real
one, because the whole point of the check is that it reports an inconvenient
truth: a developer machine with a host interpreter must produce a failing
verdict, not a passing one.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from agent_evolution_protocol.coordination import runtime_portability


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class ProcessVerdictTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="aep portability ")
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name).resolve()

    def test_an_in_repo_interpreter_with_no_base_outside_is_self_sufficient(self):
        exe = _write(self.repo / ".tools/portable-python/python-3.13.12-win-amd64/python.exe")
        report = runtime_portability.inspect_process(
            self.repo, executable=str(exe), prefix=str(exe.parent), sys_path=[str(exe.parent)])
        self.assertEqual(report["verdict"], runtime_portability.VERDICT_SELF_SUFFICIENT)
        self.assertTrue(report["self_sufficient"])
        self.assertTrue(report["stdlib_only"])
        self.assertEqual(report["interpreter"]["pyvenv_home"], "")

    def test_a_venv_whose_home_points_outside_is_reported_as_a_host_base(self):
        venv = self.repo / ".tools/agent-runtime"
        exe = _write(venv / "Scripts/python.exe")
        _write(venv / "pyvenv.cfg", "home = D:\\A\ninclude-system-site-packages = false\nversion = 3.13.9\n")
        report = runtime_portability.inspect_process(
            self.repo, executable=str(exe), prefix=str(venv),
            sys_path=[str(venv / "Lib/site-packages")])
        self.assertEqual(report["verdict"], runtime_portability.VERDICT_HOST_BASE)
        self.assertFalse(report["self_sufficient"])
        self.assertEqual(report["interpreter"]["pyvenv_home"], "D:\\A")
        self.assertEqual(report["checks"]["base_install_inside_repo"]["code"],
                         "BASE_INSTALL_OUTSIDE_REPO")
        # The interpreter itself is still in the repository: the failure is the
        # base install, and saying so is the whole value of the distinction.
        self.assertTrue(report["checks"]["interpreter_inside_repo"]["ok"])

    def test_an_interpreter_outside_the_repository_is_the_worst_verdict(self):
        outside = _write(self.repo.parent / "elsewhere/python.exe")
        report = runtime_portability.inspect_process(
            self.repo, executable=str(outside), prefix=str(outside.parent), sys_path=[])
        self.assertEqual(report["verdict"], runtime_portability.VERDICT_HOST)
        self.assertFalse(report["self_sufficient"])

    def test_the_console_launcher_is_reported_separately_from_reproducibility(self):
        console = _write(self.repo / "rt/python.exe")
        report = runtime_portability.inspect_process(
            self.repo, executable=str(console), prefix=str(console.parent), sys_path=[])
        self.assertTrue(report["interpreter"]["console_launcher"])
        self.assertEqual(report["checks"]["console_launcher"]["code"], "CONSOLE_LAUNCHER")
        # A console window is an experience defect, not a reproducibility one.
        self.assertTrue(report["self_sufficient"])

        headless = _write(self.repo / "rt/pythonw.exe")
        report = runtime_portability.inspect_process(
            self.repo, executable=str(headless), prefix=str(headless.parent), sys_path=[])
        self.assertFalse(report["interpreter"]["console_launcher"])
        self.assertEqual(report["checks"]["console_launcher"]["code"], "HEADLESS_LAUNCHER")

    def test_third_party_packages_are_listed_and_are_not_packaging_tools(self):
        site = self.repo / ".tools/agent-runtime/Lib/site-packages"
        _write(site / "pywinauto/__init__.py")
        _write(site / "psutil.py")
        _write(site / "pip/__init__.py")
        _write(site / "pytest-8.0.0.dist-info/METADATA")
        _write(site / "__pycache__/x.pyc")
        exe = _write(self.repo / ".tools/agent-runtime/Scripts/python.exe")
        report = runtime_portability.inspect_process(
            self.repo, executable=str(exe), prefix=str(exe.parent), sys_path=[str(site)])
        self.assertEqual(report["third_party"], ["psutil", "pywinauto"])
        self.assertFalse(report["stdlib_only"])

    def test_site_packages_outside_the_repository_breaks_self_sufficiency(self):
        exe = _write(self.repo / "rt/python.exe")
        report = runtime_portability.inspect_process(
            self.repo, executable=str(exe), prefix=str(exe.parent),
            sys_path=[str(self.repo.parent / "foreign/site-packages")])
        self.assertEqual(report["checks"]["third_party_outside_repo"]["code"],
                         "SITE_PACKAGES_OUTSIDE_REPO")

    def test_the_report_is_json_and_carries_no_absolute_path_inside_the_repo(self):
        exe = _write(self.repo / "rt/python.exe")
        report = runtime_portability.inspect_process(
            self.repo, executable=str(exe), prefix=str(exe.parent), sys_path=[])
        self.assertEqual(json.loads(json.dumps(report))["schema"], runtime_portability.SCHEMA)
        self.assertEqual(report["interpreter"]["executable_relative"], "rt/python.exe")


class RuntimeDirVerdictTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="aep portability dir ")
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name).resolve()
        self.runtime = self.repo / ".tools/portable-python/python-3.13.12-win-amd64"

    def _install(self, *, headless=True, receipt=True, pth="python313.zip\n.\n..\\..\\..\\src\n"):
        _write(self.runtime / "python.exe")
        if headless:
            _write(self.runtime / "pythonw.exe")
        _write(self.runtime / "python313.zip")
        _write(self.runtime / "python313._pth", pth)
        if receipt:
            _write(self.runtime / "aep-runtime.json",
                   json.dumps({"version": "3.13.12", "archive_sha256": "0" * 64, "files": []}))
        _write(self.repo / "runtime/python-runtime.json",
               json.dumps({"schema": 1, "version": "3.13.12", "directory": self.runtime.name,
                           "pth": "python313._pth", "stdlib": "python313.zip",
                           "profile": "core-stdlib-only"}))

    def test_a_shipped_runtime_is_self_sufficient_without_running_it(self):
        self._install()
        report = runtime_portability.inspect_runtime_dir(self.repo)
        self.assertEqual(report["verdict"], runtime_portability.VERDICT_SELF_SUFFICIENT)
        self.assertTrue(report["runtime"]["headless_launcher"])
        self.assertTrue(report["capability_layer"]["present"] is False)

    def test_a_missing_receipt_is_unverified_rather_than_merely_incomplete(self):
        self._install(receipt=False)
        report = runtime_portability.inspect_runtime_dir(self.repo)
        self.assertEqual(report["verdict"], runtime_portability.VERDICT_UNVERIFIED)
        self.assertEqual(report["checks"]["runtime_receipt"]["code"], "RUNTIME_RECEIPT_MISSING")

    def test_a_runtime_without_pythonw_is_flagged_even_though_it_is_in_repo(self):
        self._install(headless=False)
        report = runtime_portability.inspect_runtime_dir(self.repo)
        self.assertTrue(report["self_sufficient"])
        self.assertEqual(report["checks"]["headless_launcher"]["code"], "NO_HEADLESS_LAUNCHER")

    def test_a_capability_layer_is_reported_with_its_packages(self):
        self._install()
        _write(self.runtime / "Lib/site-packages/pywinauto/__init__.py")
        _write(self.runtime / "Lib/site-packages/psutil.py")
        report = runtime_portability.inspect_runtime_dir(self.repo)
        self.assertTrue(report["capability_layer"]["present"])
        self.assertEqual(report["capability_layer"]["packages"], ["psutil", "pywinauto"])
        self.assertFalse(report["stdlib_only"])

    def test_pth_lines_are_reported_so_a_missing_layer_path_is_visible(self):
        self._install()
        report = runtime_portability.inspect_runtime_dir(self.repo)
        self.assertIn("..\\..\\..\\src", report["runtime"]["pth_lines"])

    def test_inspection_writes_nothing(self):
        self._install()
        before = sorted(str(path) for path in self.repo.rglob("*"))
        runtime_portability.inspect_runtime_dir(self.repo)
        after = sorted(str(path) for path in self.repo.rglob("*"))
        self.assertEqual(before, after)


class CommandLineTests(unittest.TestCase):
    def test_the_command_is_registered_and_read_only(self):
        from agent_evolution_protocol.cli import build_parser
        from agent_evolution_protocol.coordination import skill_manifest
        names = set(skill_manifest._subparsers(build_parser()).choices)
        self.assertIn("coord-runtime", names)
        self.assertEqual(skill_manifest.risk_of("coord-runtime"), skill_manifest.READ_ONLY)

    def test_strict_mode_exits_non_zero_for_a_host_interpreter(self):
        with tempfile.TemporaryDirectory(prefix="aep portability cli ") as directory:
            repo = Path(directory).resolve()
            _write(repo / "runtime/python-runtime.json", json.dumps({"schema": 1, "version": "0"}))
            code = runtime_portability.main(["--workspace", str(repo)])
            # No runtime on disk and this process is not in the repository.
            self.assertEqual(code, 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
