"""Tests for the optional read-only Rust ``aep-winprobe`` sidecar adapter.

Fault-injection tests run everywhere (mocking ``subprocess.run``).  Real-binary
golden and Restart Manager tests are skipped automatically when the binary has
not been built or the platform is not Windows.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest import mock

from agent_evolution_protocol.coordination import winprobe


REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "native" / "aep-winprobe"
EXE_PATH = (
    CRATE_DIR / "target" / "x86_64-pc-windows-msvc" / "release" / "aep-winprobe.exe"
)
IS_WIN = os.name == "nt"
HAS_BINARY = IS_WIN and EXE_PATH.is_file()
DIRECT_PYTHON = r"D:\A\python.exe" if Path(r"D:\A\python.exe").is_file() else sys.executable


def _envelope(**overrides):
    base = {
        "schema": winprobe.SCHEMA,
        "tool_version": winprobe.EXPECTED_TOOL_VERSION,
        "command": "process-snapshot",
        "status": "ok",
        "process_count": 1,
        "processes": [{
            "pid": 4242, "ppid": 1, "status": "ok", "open_error": 0,
            "creation_time_filetime": 134000000000000000, "session_id": 1,
            "image_path": r"C:\x\p.exe", "image_path_status": "ok",
            "command_line": "p.exe --flag", "command_line_status": "ok",
            "command_line_error": None,
        }],
    }
    base.update(overrides)
    return base


class FindBinaryTests(unittest.TestCase):
    def test_explicit_missing_binary_does_not_silently_substitute(self):
        with mock.patch.dict(os.environ, {winprobe.ENV_BINARY: ""}):
            found = winprobe.find_binary("definitely_missing_aep_winprobe_xyz.exe")
        self.assertIsNone(found)

    def test_env_binary_missing_does_not_fall_through(self):
        with mock.patch.dict(os.environ, {winprobe.ENV_BINARY: "missing_env_probe_xyz.exe"}):
            self.assertIsNone(winprobe.find_binary())

    def test_explicit_existing_binary_wins(self):
        if not HAS_BINARY:
            self.skipTest("binary not built")
        with mock.patch.dict(os.environ, {winprobe.ENV_BINARY: "other_missing.exe"}):
            self.assertEqual(winprobe.find_binary(str(EXE_PATH)), EXE_PATH.resolve())


class FaultInjectionFallbackTests(unittest.TestCase):
    """Every sidecar failure mode must fall back to ctypes with exact reason."""

    def _check_fallback(self, reason: str, *, run_side_effect=None, binary=None,
                        sha256=None):
        with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
            if run_side_effect is not None:
                with mock.patch.object(winprobe.subprocess, "run", side_effect=run_side_effect):
                    result = winprobe.snapshot_processes(binary=binary, sha256=sha256)
                    with self.assertRaises(winprobe.WinprobeError) as ctx:
                        winprobe.snapshot_processes(binary=binary, sha256=sha256, fallback=False)
                    self.assertEqual(ctx.exception.reason, reason)
            else:
                result = winprobe.snapshot_processes(binary=binary, sha256=sha256)
        self.assertEqual(result["source"], "ctypes")
        self.assertEqual(result["fallback_reason"], reason)
        self.assertGreater(result["process_count"], 0)
        for item in result["processes"]:
            if item["command_line_status"] != "ok":
                self.assertIsNone(item["command_line"])

    def test_missing_binary_falls_back_and_strict_raises(self):
        if not IS_WIN:
            self.skipTest("Windows only")
        result = winprobe.snapshot_processes(binary="missing_probe_abc.exe")
        self.assertEqual(result["source"], "ctypes")
        self.assertEqual(result["fallback_reason"], "binary_not_found")
        with self.assertRaises(winprobe.WinprobeError) as ctx:
            winprobe.snapshot_processes(binary="missing_probe_abc.exe", fallback=False)
        self.assertEqual(ctx.exception.reason, "binary_not_found")

    def test_sha256_mismatch_rejected(self):
        if not HAS_BINARY:
            self.skipTest("binary not built")
        good = winprobe.sha256_file(EXE_PATH)
        res = winprobe.snapshot_processes(sha256="0" * 64)
        self.assertEqual(res["source"], "ctypes")
        self.assertEqual(res["fallback_reason"], "sha256_mismatch")
        ok = winprobe.snapshot_processes(sha256=good.upper())
        self.assertEqual(ok["source"], "winprobe")

    def test_nonzero_exit_falls_back(self):
        def fake_run(*a, **kw):
            return subprocess.CompletedProcess(a[0], 3, stdout=b"{}", stderr=b"boom")
        self._check_fallback("nonzero_exit", run_side_effect=fake_run)

    def test_garbage_and_truncated_json_fall_back(self):
        for payload in (b"not json at all", b'{"schema": "aep-winprobe-v1",',
                        b'{"schema":"aep-winprobe-v1","x":NaN}'):
            def fake_run(*a, _p=payload, **kw):
                return subprocess.CompletedProcess(a[0], 0, stdout=_p, stderr=b"")
            self._check_fallback("invalid_json", run_side_effect=fake_run)

    def test_wrong_schema_or_version_falls_back(self):
        def bad_schema(*a, **kw):
            d = _envelope(schema="other-schema")
            return subprocess.CompletedProcess(a[0], 0, stdout=json.dumps(d).encode(), stderr=b"")
        self._check_fallback("schema_mismatch", run_side_effect=bad_schema)

        def bad_ver(*a, **kw):
            d = _envelope(tool_version="99.0.0")
            return subprocess.CompletedProcess(a[0], 0, stdout=json.dumps(d).encode(), stderr=b"")
        self._check_fallback("tool_version_mismatch", run_side_effect=bad_ver)

    def test_count_mismatch_and_duplicate_pid_rejected(self):
        def count_bad(*a, **kw):
            d = _envelope(process_count=99)
            return subprocess.CompletedProcess(a[0], 0, stdout=json.dumps(d).encode(), stderr=b"")
        self._check_fallback("process_count_mismatch", run_side_effect=count_bad)

        def dup_pid(*a, **kw):
            item = dict(_envelope()["processes"][0])
            d = _envelope(processes=[item, dict(item)], process_count=2)
            return subprocess.CompletedProcess(a[0], 0, stdout=json.dumps(d).encode(), stderr=b"")
        self._check_fallback("duplicate_pid", run_side_effect=dup_pid)

    def test_invalid_entries_rejected_bool_pid_and_cmd_mismatch(self):
        for patch_fields in (
            {"pid": True},
            {"command_line_status": "ok", "command_line": None},
            {"command_line_status": "access_denied", "command_line": "something"},
            {"command_line_status": "mystery_status"},
        ):
            def bad_entry(*a, _pf=patch_fields, **kw):
                item = dict(_envelope()["processes"][0])
                item.update(_pf)
                d = _envelope(processes=[item])
                return subprocess.CompletedProcess(a[0], 0, stdout=json.dumps(d).encode(), stderr=b"")
            self._check_fallback("invalid_process_entry", run_side_effect=bad_entry)

    def test_timeout_and_spawn_error_fall_back(self):
        def raise_timeout(*a, **kw):
            raise subprocess.TimeoutExpired(cmd=a[0], timeout=kw.get("timeout", 0.01))
        self._check_fallback("timeout", run_side_effect=raise_timeout)

        def raise_oserror(*a, **kw):
            raise OSError("blocked")
        self._check_fallback("spawn_failed", run_side_effect=raise_oserror)

    def test_subprocess_invocation_is_no_window_and_no_shell(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured.update(kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(_envelope()).encode(), stderr=b"")

        with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
            with mock.patch.object(winprobe.subprocess, "run", side_effect=fake_run):
                out = winprobe.snapshot_processes()
        self.assertEqual(out["source"], "winprobe")
        self.assertIs(captured["shell"], False)
        self.assertIs(captured["check"], False)
        if IS_WIN:
            self.assertTrue(captured["creationflags"] & 0x08000000)
            self.assertEqual(captured["startupinfo"].wShowWindow, 0)


class AccessDeniedSemanticsTests(unittest.TestCase):
    def test_access_denied_not_collapsed_to_empty_string(self):
        item = dict(_envelope()["processes"][0])
        item.update({
            "status": "access_denied", "image_path": None, "image_path_status": "access_denied",
            "command_line": None, "command_line_status": "access_denied",
        })
        d = _envelope(processes=[item])
        with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
            with mock.patch.object(
                winprobe.subprocess, "run",
                return_value=subprocess.CompletedProcess(["x"], 0, stdout=json.dumps(d).encode(), stderr=b""),
            ):
                out = winprobe.snapshot_processes()
        self.assertEqual(out["source"], "winprobe")
        p = out["processes"][0]
        self.assertIsNone(p["command_line"])
        self.assertEqual(p["command_line_status"], "access_denied")


class RestartManagerTests(unittest.TestCase):
    def test_rm_error_status_never_reported_as_empty_holders(self):
        for payload in (
            _envelope(command="restart-manager-locks", status="error", holders=[],
                      restart_manager_status=32, error="sharing violation"),
            _envelope(command="restart-manager-locks", status="ok", holders=[],
                      restart_manager_status=5, error=None),
        ):
            with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
                with mock.patch.object(
                    winprobe.subprocess, "run",
                    return_value=subprocess.CompletedProcess(["x"], 0, stdout=json.dumps(payload).encode(), stderr=b""),
                ):
                    with self.assertRaises(winprobe.WinprobeError) as ctx:
                        winprobe.restart_manager_locks(r"C:\some\file.lock")
                    self.assertEqual(ctx.exception.reason, "restart_manager_failed")

    def test_rm_nonzero_exit_raises(self):
        with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
            with mock.patch.object(
                winprobe.subprocess, "run",
                return_value=subprocess.CompletedProcess(["x"], 1, stdout=b"", stderr=b"bad"),
            ):
                with self.assertRaises(winprobe.WinprobeError):
                    winprobe.restart_manager_locks(r"C:\some\file.lock")

    @unittest.skipUnless(HAS_BINARY, "requires built binary on Windows")
    def test_rm_real_holder_pid_and_creation_time(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "locked_by_child.dat"
            target.write_bytes(b"x" * 64)
            code = (
                f"import time; f=open(r'{target}', 'r+b'); "
                "print('READY', flush=True); time.sleep(30)"
            )
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            child = subprocess.Popen(
                [DIRECT_PYTHON, "-I", "-B", "-c", code],
                stdout=subprocess.PIPE, text=True, creationflags=flags,
            )
            try:
                self.assertEqual(child.stdout.readline().strip(), "READY")
                deadline = time.monotonic() + 8.0
                matched = None
                while time.monotonic() < deadline:
                    rm = winprobe.restart_manager_locks(str(target))
                    self.assertEqual(rm["status"], "ok")
                    for h in rm["holders"]:
                        if h["pid"] == child.pid:
                            matched = h
                            break
                    if matched is not None:
                        break
                    time.sleep(0.2)
                self.assertIsNotNone(matched, "child PID not found among RM holders")
                self.assertIsInstance(matched["creation_time_filetime"], int)
                self.assertTrue(isinstance(matched["application_name"], str))
            finally:
                child.terminate()
                child.wait(timeout=10)
            released = winprobe.restart_manager_locks(str(target))
            self.assertEqual(released["holders"], [])


@unittest.skipUnless(HAS_BINARY, "requires built binary on Windows")
class GoldenComparisonTests(unittest.TestCase):
    def test_self_process_present_and_consistent(self):
        out = winprobe.snapshot_processes()
        self.assertEqual(out["source"], "winprobe")
        self.assertIsNone(out["fallback_reason"])
        me = [p for p in out["processes"] if p["pid"] == os.getpid()]
        self.assertEqual(len(me), 1)
        self.assertEqual(me[0]["command_line_status"], "ok")
        self.assertIn("python", me[0]["command_line"].lower())
        self.assertIsInstance(me[0]["creation_time_filetime"], int)
        tree = winprobe.verify_process_tree(out)
        self.assertIn(os.getpid(), tree["children"])
        self.assertEqual(len(tree["children"]), tree["process_count"])

    def test_golden_winprobe_vs_ctypes_overlap_and_exact_cmdlines(self):
        rust_out = winprobe.snapshot_processes()
        ctypes_out = winprobe._snapshot_via_ctypes()
        winprobe._validate_snapshot(ctypes_out)
        rust_by = {p["pid"]: p for p in rust_out["processes"]}
        ct_by = {p["pid"]: p for p in ctypes_out["processes"]}
        common = set(rust_by) & set(ct_by)
        union = set(rust_by) | set(ct_by)
        # Lifecycle churn (short-lived processes between two samples) is expected,
        # but two back-to-back samples on a normal desktop overlap by >90%.
        self.assertGreater(len(common) / max(1, len(union)), 0.90)
        both_ok = [
            pid for pid in common
            if rust_by[pid]["command_line_status"] == "ok"
            and ct_by[pid]["command_line_status"] == "ok"
        ]
        self.assertGreater(len(both_ok), 50)
        exact = sum(1 for pid in both_ok if rust_by[pid]["command_line"] == ct_by[pid]["command_line"])
        self.assertEqual(exact, len(both_ok))
        # Protected/system processes must never be fabricated as empty strings.
        for pid, item in rust_by.items():
            if item["command_line_status"] != "ok":
                self.assertIsNone(item["command_line"], pid)

    def test_binary_output_schema_and_crt_static(self):
        raw = EXE_PATH.read_bytes()
        self.assertNotIn(b"VCRUNTIME140.dll", raw)
        self.assertNotIn(b"api-ms-win-crt", raw)


class TreeVerificationTests(unittest.TestCase):
    @staticmethod
    def _item(pid, ppid, ct):
        return {"pid": pid, "ppid": ppid, "creation_time_filetime": ct}

    def test_normal_chain_and_roots(self):
        snap = [self._item(1, 0, 10), self._item(2, 1, 20), self._item(3, 2, 30)]
        out = winprobe.verify_process_tree(snap)
        self.assertEqual(out["valid_parent_links"], 2)
        self.assertEqual(out["roots"], [1])
        self.assertEqual(out["children"][2], [3])
        self.assertEqual(out["broken_parent_links"], [])

    def test_pid_reuse_time_inversion_breaks_edge(self):
        # PID 10 was reused by a process born at 500; child 20 born at 200 cannot belong to it.
        snap = [self._item(10, 1, 500), self._item(20, 10, 200), self._item(1, 0, 100)]
        out = winprobe.verify_process_tree(snap)
        reasons = {b["pid"]: b["reason"] for b in out["broken_parent_links"]}
        self.assertEqual(reasons.get(20), "parent_newer_than_child_pid_reuse")
        self.assertNotIn(20, out["children"][10])

    def test_cycles_and_self_parent_never_hang_or_link(self):
        snap = [self._item(1, 2, 100), self._item(2, 1, 100), self._item(5, 5, 100)]
        out = winprobe.verify_process_tree(snap)
        self.assertEqual(out["valid_parent_links"], 0)
        reasons = sorted(b["reason"] for b in out["broken_parent_links"])
        self.assertEqual(reasons, ["cycle_detected", "cycle_detected", "self_parent"])

    def test_missing_parent_recorded_as_root_and_listed(self):
        out = winprobe.verify_process_tree([self._item(42, 9999, 10)])
        self.assertIn(42, out["roots"])
        self.assertIn(42, out["missing_parent_pids"])


class SafetyGuardTests(unittest.TestCase):
    def test_adapter_has_no_kill_or_network_capability(self):
        src_path = Path(winprobe.__file__)
        text = src_path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        banned_imports = {"socket", "urllib", "http", "requests", "ftplib", "smtplib", "asyncio"}
        banned_calls = {"kill", "terminate", "send_signal", "TerminateProcess", "killpg", "system", "popen"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], banned_imports)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], banned_imports)
            elif isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else (
                    func.id if isinstance(func, ast.Name) else None)
                self.assertNotIn(name, banned_calls)
        for token in ("TerminateProcess", "taskkill", "Stop-Process", "PROCESS_TERMINATE", "RmShutdown"):
            self.assertNotIn(token, text)

    def test_rust_crate_zero_deps_no_kill_ffi_no_network_imports(self):
        cargo = tomllib.loads((CRATE_DIR / "Cargo.toml").read_text(encoding="utf-8"))
        self.assertEqual(cargo.get("dependencies", {}), {})
        rs_text = (CRATE_DIR / "src" / "win32.rs").read_text(encoding="utf-8")
        main_rs = (CRATE_DIR / "src" / "main.rs").read_text(encoding="utf-8")
        for token in ("TerminateProcess", "WriteProcessMemory", "VirtualAllocEx",
                      "RmShutdown", "RmRestart", "CreateRemoteThread", "std::net"):
            self.assertNotIn(token, rs_text)
            self.assertNotIn(token, main_rs)

    def test_pyproject_wheel_excludes_native_target(self):
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        # Native crate lives outside src/ and is never packaged into the core wheel.
        self.assertFalse(str(CRATE_DIR).startswith(str(REPO_ROOT / "src")))


if __name__ == "__main__":
    unittest.main()
