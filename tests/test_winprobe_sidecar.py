"""Tests for the optional read-only Rust ``aep-winprobe`` sidecar adapter.

Fault-injection tests run everywhere (mocking ``subprocess.run``).  Real-binary
golden and Restart Manager tests are skipped automatically when the binary has
not been built or the platform is not Windows.
"""
from __future__ import annotations

import ast
import inspect
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 has no stdlib tomllib
    tomllib = None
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
        sha = sha256 or ("a" * 64)
        fake_ctypes = lambda: _envelope()  # noqa: E731
        with mock.patch.dict(os.environ, {winprobe.ENV_SHA256: ""}), \
                mock.patch.object(winprobe, "WIN32_PLATFORM", True), \
                mock.patch.object(winprobe, "_snapshot_via_ctypes", side_effect=fake_ctypes):
            with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
                with mock.patch.object(winprobe, "sha256_file", return_value=sha):
                    if run_side_effect is not None:
                        with mock.patch.object(winprobe.subprocess, "run", side_effect=run_side_effect):
                            result = winprobe.snapshot_processes(binary=binary, sha256=sha)
                            with self.assertRaises(winprobe.WinprobeError) as ctx:
                                winprobe.snapshot_processes(binary=binary, sha256=sha, fallback=False)
                            self.assertEqual(ctx.exception.reason, reason)
                    else:
                        result = winprobe.snapshot_processes(binary=binary, sha256=sha)
        self.assertEqual(result["source"], "ctypes")
        self.assertEqual(result["fallback_reason"], reason)
        self.assertGreater(result["process_count"], 0)
        for item in result["processes"]:
            if item["command_line_status"] != "ok":
                self.assertIsNone(item["command_line"])

    def test_missing_binary_falls_back_and_strict_raises(self):
        if not IS_WIN:
            self.skipTest("Windows only")
        result = winprobe.snapshot_processes(binary="missing_probe_abc.exe", sha256="a" * 64)
        self.assertEqual(result["source"], "ctypes")
        self.assertEqual(result["fallback_reason"], "binary_not_found")
        with self.assertRaises(winprobe.WinprobeError) as ctx:
            winprobe.snapshot_processes(binary="missing_probe_abc.exe", sha256="a" * 64, fallback=False)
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

        with mock.patch.object(winprobe, "WIN32_PLATFORM", True),                 mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")),                 mock.patch.object(winprobe, "sha256_file", return_value="a" * 64):
            with mock.patch.object(winprobe.subprocess, "run", side_effect=fake_run):
                out = winprobe.snapshot_processes(sha256="a" * 64)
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
        with mock.patch.object(winprobe, "WIN32_PLATFORM", True), \
                mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")), \
                mock.patch.object(winprobe, "sha256_file", return_value="a" * 64):
            with mock.patch.object(
                winprobe.subprocess, "run",
                return_value=subprocess.CompletedProcess(["x"], 0, stdout=json.dumps(d).encode(), stderr=b""),
            ):
                out = winprobe.snapshot_processes(sha256="a" * 64)
        self.assertEqual(out["source"], "winprobe")
        p = out["processes"][0]
        self.assertIsNone(p["command_line"])
        self.assertEqual(p["command_line_status"], "access_denied")


class RestartManagerTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(winprobe, "WIN32_PLATFORM", True)
        p.start()
        self.addCleanup(p.stop)

    def test_rm_error_status_never_reported_as_empty_holders(self):
        for payload in (
            _envelope(command="restart-manager-locks", status="error", holders=[],
                      restart_manager_status=32, error="sharing violation"),
            _envelope(command="restart-manager-locks", status="ok", holders=[],
                      restart_manager_status=5, error=None),
        ):
            with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
                with mock.patch.object(winprobe, "sha256_file", return_value="a" * 64):
                    with mock.patch.object(
                        winprobe.subprocess, "run",
                        return_value=subprocess.CompletedProcess(["x"], 0, stdout=json.dumps(payload).encode(), stderr=b""),
                    ):
                        with self.assertRaises(winprobe.WinprobeError) as ctx:
                            winprobe.restart_manager_locks(r"C:\some\file.lock", sha256="a" * 64)
                        self.assertEqual(ctx.exception.reason, "restart_manager_failed")

    def test_rm_nonzero_exit_raises(self):
        with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
            with mock.patch.object(winprobe, "sha256_file", return_value="a" * 64):
                with mock.patch.object(
                    winprobe.subprocess, "run",
                    return_value=subprocess.CompletedProcess(["x"], 1, stdout=b"", stderr=b"bad"),
                ):
                    with self.assertRaises(winprobe.WinprobeError) as ctx:
                        winprobe.restart_manager_locks(r"C:\some\file.lock", sha256="a" * 64)
                    self.assertEqual(ctx.exception.reason, "nonzero_exit")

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
                sha = winprobe.sha256_file(EXE_PATH)
                while time.monotonic() < deadline:
                    rm = winprobe.restart_manager_locks(str(target), sha256=sha)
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
            released = winprobe.restart_manager_locks(str(target), sha256=sha)
            self.assertEqual(released["holders"], [])


@unittest.skipUnless(HAS_BINARY, "requires built binary on Windows")
class GoldenComparisonTests(unittest.TestCase):
    def _sha(self) -> str:
        return winprobe.sha256_file(EXE_PATH)

    def test_self_process_present_and_consistent(self):
        out = winprobe.snapshot_processes(sha256=self._sha())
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
        rust_out = winprobe.snapshot_processes(sha256=self._sha())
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
        cargo_text = (CRATE_DIR / "Cargo.toml").read_text(encoding="utf-8")
        if tomllib is not None:
            cargo = tomllib.loads(cargo_text)
            self.assertEqual(cargo.get("dependencies", {}), {})
        else:
            m = re.search(r"(?ms)^\[dependencies\]\s*(.*?)(?=^\[|\Z)", cargo_text)
            self.assertIsNotNone(m, "Cargo.toml missing [dependencies] section")
            entries = [ln.strip() for ln in m.group(1).splitlines()
                       if ln.strip() and not ln.strip().startswith("#")]
            self.assertEqual(entries, [])
        rs_text = (CRATE_DIR / "src" / "win32.rs").read_text(encoding="utf-8")
        main_rs = (CRATE_DIR / "src" / "main.rs").read_text(encoding="utf-8")
        for token in ("TerminateProcess", "WriteProcessMemory", "VirtualAllocEx",
                      "RmShutdown", "RmRestart", "CreateRemoteThread", "std::net"):
            self.assertNotIn(token, rs_text)
            self.assertNotIn(token, main_rs)

    def test_pyproject_wheel_excludes_native_target(self):
        pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        if tomllib is not None:
            self.assertEqual(tomllib.loads(pyproject_text)["project"]["name"], "agent-evolution-protocol")
        # Native crate lives outside src/ and is never packaged into the core wheel.
        self.assertFalse(str(CRATE_DIR).startswith(str(REPO_ROOT / "src")))


class R13SecurityHardeningTests(unittest.TestCase):
    """Regression tests for Round 13 reviewer findings (P1-1, P2-1..P2-4)."""

    def setUp(self):
        p1 = mock.patch.object(winprobe, "WIN32_PLATFORM", True)
        p2 = mock.patch.object(winprobe, "_snapshot_via_ctypes", side_effect=lambda: _envelope())
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def test_missing_sha256_never_executes_binary(self):
        clean_env = {k: v for k, v in os.environ.items() if k != winprobe.ENV_SHA256}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with mock.patch.object(winprobe.subprocess, "run", wraps=winprobe.subprocess.run) as spy:
                res = winprobe.snapshot_processes(binary=str(EXE_PATH) if HAS_BINARY else "x.exe")
                self.assertEqual(res["source"], "ctypes")
                self.assertEqual(res["fallback_reason"], "sha256_required")
                spy.assert_not_called()
            with self.assertRaises(winprobe.WinprobeError) as ctx:
                winprobe.restart_manager_locks(r"C:\some\file.lock")
            self.assertEqual(ctx.exception.reason, "sha256_required")
            with self.assertRaises(winprobe.WinprobeError):
                winprobe.snapshot_processes(fallback=False)

    def test_path_decoy_binary_is_never_discovered_or_started(self):
        with tempfile.TemporaryDirectory() as td:
            decoy_dir = Path(td)
            decoy = decoy_dir / "aep-winprobe.exe"
            decoy.write_bytes(b"MZ decoy not a real binary")
            clean_env = {k: v for k, v in os.environ.items() if k not in (winprobe.ENV_BINARY, winprobe.ENV_SHA256)}
            clean_env["PATH"] = str(decoy_dir) + os.pathsep + clean_env.get("PATH", "")
            with mock.patch.dict(os.environ, clean_env, clear=True):
                found = winprobe.find_binary()
                if found is not None:
                    self.assertNotEqual(found, decoy.resolve())
                # Even explicit decoy path is never executed when hash is missing/wrong.
                with mock.patch.object(winprobe.subprocess, "run", wraps=winprobe.subprocess.run) as spy:
                    r1 = winprobe.snapshot_processes(binary=str(decoy))
                    r2 = winprobe.snapshot_processes(binary=str(decoy), sha256="0" * 64)
                    self.assertEqual(r1["source"], "ctypes")
                    self.assertEqual(r2["source"], "ctypes")
                    self.assertEqual(r2["fallback_reason"], "sha256_mismatch")
                    spy.assert_not_called()

    def test_explicit_empty_binary_string_never_falls_through(self):
        with mock.patch.dict(os.environ, {winprobe.ENV_BINARY: str(EXE_PATH)}):
            self.assertIsNone(winprobe.find_binary(""))
            self.assertIsNone(winprobe.find_binary("   "))
        res = winprobe.snapshot_processes(binary="", sha256="a" * 64)
        self.assertEqual(res["source"], "ctypes")
        self.assertEqual(res["fallback_reason"], "binary_not_found")

    def test_unhashable_or_wrong_type_status_fields_fall_back_not_typeerror(self):
        for field, bad_val in (
            ("status", []), ("status", {}), ("status", None), ("status", 123),
            ("command_line_status", []), ("command_line_status", {}),
            ("command_line_status", None),
        ):
            item = dict(_envelope()["processes"][0])
            item[field] = bad_val
            if field == "status":
                # keep other fields consistent so only status type is wrong
                pass
            d = _envelope(processes=[item])
            with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
                with mock.patch.object(winprobe, "sha256_file", return_value="a" * 64):
                    with mock.patch.object(
                        winprobe.subprocess, "run",
                        return_value=subprocess.CompletedProcess(["x"], 0, stdout=json.dumps(d).encode(), stderr=b""),
                    ):
                        res = winprobe.snapshot_processes(sha256="a" * 64)
                        self.assertEqual(res["source"], "ctypes", (field, bad_val))
                        with self.assertRaises(winprobe.WinprobeError) as ctx:
                            winprobe.snapshot_processes(sha256="a" * 64, fallback=False)
                        self.assertEqual(ctx.exception.reason, "invalid_process_entry")

    def test_cmd_string_offset_bounds_rules(self):
        base = 0x10000
        self.assertEqual(winprobe._cmd_string_offset(256, 4, 4, base + 16, base), (16, "ok"))
        for off in (0, 8, 14, 255):
            got_off, status = winprobe._cmd_string_offset(256, 4, 4, base + off, base)
            self.assertIsNone(got_off)
            self.assertEqual(status, "invalid_string")
        self.assertEqual(winprobe._cmd_string_offset(256, 3, 4, base + 16, base)[1], "invalid_string")
        self.assertEqual(winprobe._cmd_string_offset(256, 4, 2, base + 16, base)[1], "invalid_string")
        self.assertEqual(winprobe._cmd_string_offset(256, 0, 0, base + 16, base)[1], "empty")

    def test_tree_long_chain_and_long_cycle_linear_stress(self):
        n = 10000
        chain = [{"pid": i, "ppid": i - 1, "creation_time_filetime": 1000 + i} for i in range(1, n + 1)]
        t0 = time.perf_counter()
        out = winprobe.verify_process_tree(chain)
        elapsed = time.perf_counter() - t0
        self.assertEqual(out["valid_parent_links"], n - 1)
        self.assertEqual(out["broken_parent_links"], [])
        self.assertEqual(out["roots"], [1])
        self.assertLess(elapsed, 3.0, f"chain tree verification too slow: {elapsed:.3f}s")
        # Long cycle (3000 nodes pointing in a ring): must be O(n), no recursion error.
        m = 3000
        ring = [{"pid": i, "ppid": (i % m) + 1, "creation_time_filetime": 5000} for i in range(1, m + 1)]
        out_ring = winprobe.verify_process_tree(ring)
        self.assertEqual(out_ring["valid_parent_links"], 0)
        self.assertEqual(len(out_ring["broken_parent_links"]), m)
        # Multiple children sharing one parent (diamond-like fan-out) all valid.
        fan = [{"pid": 1, "ppid": 0, "creation_time_filetime": 1}] + [
            {"pid": i, "ppid": 1, "creation_time_filetime": 2} for i in range(2, 50)
        ]
        out_fan = winprobe.verify_process_tree(fan)
        self.assertEqual(out_fan["valid_parent_links"], 48)
        self.assertEqual(len(out_fan["children"][1]), 48)


class CrossPlatformGuardTests(unittest.TestCase):
    """Non-Windows platform guard must raise typed WinprobeError, never AttributeError."""

    def test_non_windows_guard_raises_unsupported_platform_domain_error(self):
        with mock.patch.object(winprobe, "WIN32_PLATFORM", False):
            with self.assertRaises(winprobe.WinprobeError) as c1:
                winprobe.run_winprobe(["process-snapshot"], sha256="a" * 64)
            self.assertEqual(c1.exception.reason, "unsupported_platform")
            with self.assertRaises(winprobe.WinprobeError) as c2:
                winprobe.snapshot_processes(sha256="a" * 64)
            self.assertEqual(c2.exception.reason, "unsupported_platform")
            with self.assertRaises(winprobe.WinprobeError) as c3:
                winprobe._ctypes_apis()
            self.assertEqual(c3.exception.reason, "unsupported_platform")

class GoogleP2ClosureTests(unittest.TestCase):
    """Google Round 13 object A P2 suggestions closure."""

    def test_diamond_deep_ancestor_tree_all_valid(self):
        # 1 -> 2 -> 4, 1 -> 3 -> 4 (deep shared ancestor, wide fanout too)
        # Shared deep ancestor with multi-level fanout (single-parent links per node).
        procs = [
            {"pid": 1, "ppid": 0, "creation_time_filetime": 1000},
            {"pid": 2, "ppid": 1, "creation_time_filetime": 2000},
            {"pid": 3, "ppid": 1, "creation_time_filetime": 2000},
            {"pid": 4, "ppid": 1, "creation_time_filetime": 2000},
            {"pid": 5, "ppid": 2, "creation_time_filetime": 3000},
            {"pid": 6, "ppid": 2, "creation_time_filetime": 3000},
            {"pid": 7, "ppid": 5, "creation_time_filetime": 4000},
        ]
        res = winprobe.verify_process_tree(procs)
        self.assertEqual(res["process_count"], 7)
        self.assertEqual(res["valid_parent_links"], 6)
        self.assertEqual(res["roots"], [1])
        self.assertEqual(res["broken_parent_links"], [])
        self.assertEqual(res["missing_parent_pids"], [])
        self.assertEqual(res["children"][1], [2, 3, 4])
        self.assertEqual(res["children"][2], [5, 6])
        self.assertEqual(res["children"][5], [7])

    def test_ctypes_session_id_failure_returns_none_not_zero(self):
        src = inspect.getsource(winprobe._snapshot_via_ctypes)
        self.assertIn("else None", src)
        self.assertNotIn("ProcessIdToSessionId(pid, ctypes.byref(sid)) else 0", src)

if __name__ == "__main__":
    unittest.main()
