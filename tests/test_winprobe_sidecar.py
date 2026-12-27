"""Tests for the optional read-only Rust ``aep-winprobe`` sidecar adapter.

Fault-injection tests run everywhere (mocking ``_execute_sidecar`` / ``Popen``
and the ``_locked_hash`` handle-lock context).  Real-binary golden, file-lock
TOCTOU and Restart Manager tests are skipped automatically when the binary has
not been built or the platform is not Windows.
"""
from __future__ import annotations

import ast
import contextlib
import inspect
import io
import json
import os
import re
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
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


def _locked_hash_cm(sha: str):
    @contextlib.contextmanager
    def _cm(_exe):
        yield sha
    return _cm


def _exec_cm_returning(rc: int, payload: bytes):
    def _fake(argv, timeout_s):
        return rc, payload
    return _fake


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
                with mock.patch.object(winprobe, "_locked_hash", _locked_hash_cm(sha)):
                    if run_side_effect is not None:
                        def _exec_adapter(argv, timeout_s):
                            res = run_side_effect(argv, timeout=timeout_s)
                            return res.returncode, res.stdout
                        with mock.patch.object(winprobe, "_execute_sidecar", side_effect=_exec_adapter):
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
        payload = json.dumps(_envelope()).encode()

        class FakePopen:
            def __init__(self, cmd, **kwargs):
                captured["cmd"] = cmd
                captured.update(kwargs)
                captured["check"] = kwargs.get("check", False)
                self.stdout = io.BytesIO(payload)
                self.stderr = io.BytesIO(b"")
                self.returncode = 0

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        with mock.patch.object(winprobe, "WIN32_PLATFORM", True), \
                mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")), \
                mock.patch.object(winprobe, "_locked_hash", _locked_hash_cm("a" * 64)), \
                mock.patch.object(winprobe.subprocess, "Popen", FakePopen):
            out = winprobe.snapshot_processes(sha256="a" * 64)
        self.assertEqual(out["source"], "winprobe")
        self.assertIs(captured["shell"], False)
        self.assertIs(captured["check"], False)
        self.assertIs(captured["stdout"], subprocess.PIPE)
        self.assertIs(captured["stderr"], subprocess.PIPE)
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
                mock.patch.object(winprobe, "_locked_hash", _locked_hash_cm("a" * 64)):
            with mock.patch.object(
                winprobe, "_execute_sidecar", side_effect=_exec_cm_returning(0, json.dumps(d).encode()),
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
                with mock.patch.object(winprobe, "_locked_hash", _locked_hash_cm("a" * 64)):
                    with mock.patch.object(
                        winprobe, "_execute_sidecar", side_effect=_exec_cm_returning(0, json.dumps(payload).encode()),
                    ):
                        with self.assertRaises(winprobe.WinprobeError) as ctx:
                            winprobe.restart_manager_locks(r"C:\some\file.lock", sha256="a" * 64)
                        self.assertEqual(ctx.exception.reason, "restart_manager_failed")

    def test_rm_nonzero_exit_raises(self):
        with mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")):
            with mock.patch.object(winprobe, "_locked_hash", _locked_hash_cm("a" * 64)):
                with mock.patch.object(
                    winprobe, "_execute_sidecar", side_effect=_exec_cm_returning(1, b""),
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
        # R16 dual-approved scope: the ONLY permitted process-kill call in the
        # adapter is proc.kill() on the owned Popen handle inside
        # _kill_own_sidecar (reaping our own sidecar on timeout/overflow).
        # Every target/external process termination API stays hard-banned.
        src_path = Path(winprobe.__file__)
        text = src_path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        parents = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent

        def enclosing_func(node):
            cur = parents.get(node)
            while cur is not None and not isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                cur = parents.get(cur)
            return cur.name if cur is not None else None

        banned_imports = {"socket", "urllib", "http", "requests", "ftplib", "smtplib", "asyncio"}
        always_banned_calls = {"terminate", "send_signal", "TerminateProcess", "killpg", "system", "popen"}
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
                self.assertNotIn(name, always_banned_calls)
                if name == "kill":
                    self.assertEqual(enclosing_func(node), "_kill_own_sidecar")
                    self.assertIsInstance(func, ast.Attribute)
                    self.assertIsInstance(func.value, ast.Name)
                    self.assertEqual(func.value.id, "proc")
                    self.assertEqual(node.args, [])
                    self.assertEqual(node.keywords, [])
                if name == "_kill_own_sidecar":
                    self.assertEqual(enclosing_func(node), "_execute_sidecar")
                    self.assertEqual(len(node.args), 1)
                    self.assertIsInstance(node.args[0], ast.Name)
                    self.assertEqual(node.args[0].id, "proc")
                if name == "Popen":
                    self.assertEqual(enclosing_func(node), "_execute_sidecar")
                    kw = {k.arg: k.value for k in node.keywords}
                    self.assertIsInstance(kw.get("shell"), ast.Constant)
                    self.assertIs(kw["shell"].value, False)
        # Popen may ONLY be invoked from _execute_sidecar; subprocess.run banned.
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "run" and isinstance(node.value, ast.Name):
                self.assertNotEqual(node.value.id, "subprocess")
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
            with mock.patch.object(winprobe, "_execute_sidecar", wraps=winprobe._execute_sidecar) as spy:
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
                with mock.patch.object(winprobe, "_execute_sidecar", wraps=winprobe._execute_sidecar) as spy:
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
                with mock.patch.object(winprobe, "_locked_hash", _locked_hash_cm("a" * 64)):
                    with mock.patch.object(
                        winprobe, "_execute_sidecar", side_effect=_exec_cm_returning(0, json.dumps(d).encode()),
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

class R16VersionAndProvenanceTests(unittest.TestCase):
    def test_tool_version_three_way_sync_and_schema_unchanged(self):
        main_rs = (CRATE_DIR / "src" / "main.rs").read_text(encoding="utf-8")
        cargo_toml = (CRATE_DIR / "Cargo.toml").read_text(encoding="utf-8")
        cargo_lock = (CRATE_DIR / "Cargo.lock").read_text(encoding="utf-8")
        toolchain = (CRATE_DIR / "rust-toolchain.toml").read_text(encoding="utf-8")
        m_rust = re.search(r'const\s+TOOL_VERSION:\s*&str\s*=\s*"([^"]+)"', main_rs)
        self.assertIsNotNone(m_rust)
        self.assertEqual(m_rust.group(1), winprobe.EXPECTED_TOOL_VERSION)
        self.assertEqual(winprobe.EXPECTED_TOOL_VERSION, "0.2.0")
        if tomllib is not None:
            self.assertEqual(tomllib.loads(cargo_toml)["package"]["version"], winprobe.EXPECTED_TOOL_VERSION)
        else:
            m_cargo = re.search(r'(?m)^version\s*=\s*"([^"]+)"', cargo_toml)
            self.assertIsNotNone(m_cargo)
            self.assertEqual(m_cargo.group(1), winprobe.EXPECTED_TOOL_VERSION)
        self.assertIn(f'name = "aep-winprobe"\nversion = "{winprobe.EXPECTED_TOOL_VERSION}"', cargo_lock)
        self.assertIn('channel = "1.101.0"', toolchain)
        self.assertEqual(winprobe.SCHEMA, "aep-winprobe-v1")
        self.assertIn('const SCHEMA: &str = "aep-winprobe-v1"', main_rs)

    def test_main_rs_uses_effective_return_len_not_min_clamp(self):
        main_rs = (CRATE_DIR / "src" / "main.rs").read_text(encoding="utf-8")
        self.assertIn("fn effective_return_len(ret_len: u32, buf_len: usize) -> Option<usize>", main_rs)
        self.assertIn("cmd_string_offset(effective_len, length, max_length, ptr_addr, base)", main_rs)
        fn_body = main_rs.split("fn effective_return_len", 1)[1].split("\n}", 1)[0]
        self.assertIn("reported > buf_len", fn_body)
        self.assertIn("effective < 16", fn_body)
        self.assertNotIn(".min(", fn_body)
        self.assertIn("let effective = if reported == 0 { buf_len } else { reported };", fn_body)

    def test_verify_script_hash_sum_and_tamper_detection(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "verify_winprobe_release", REPO_ROOT / "scripts" / "verify_winprobe_release.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        report = mod.check_versions(REPO_ROOT)
        self.assertEqual(report["schema"], "aep-winprobe-v1")
        self.assertEqual(report["rust_channel"], "1.101.0")
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
            exe = Path(td) / "aep-winprobe.exe"
            exe.write_bytes(b"MZ fake binary for hash test" * 100)
            sums_path = Path(td) / "SHA256SUMS"
            digest = mod.write_and_verify_sums(exe, sums_path)
            self.assertEqual(digest, winprobe.sha256_file(exe))
            # Exact LF bytes (cross-platform `sha256sum -c` compatible, zero CR bytes).
            self.assertEqual(sums_path.read_bytes(), f"{digest}  aep-winprobe.exe\n".encode("ascii"))
            self.assertNotIn(b"\r", sums_path.read_bytes())
            self.assertEqual(mod.main(["--repo-root", str(REPO_ROOT), "--exe", str(exe)]), 0)
            # CRLF checksum file must be rejected by strict verification (never masked by universal newlines).
            sums_path.write_bytes(f"{digest}  aep-winprobe.exe\r\n".encode("ascii"))
            with self.assertRaises(SystemExit):
                mod.main(["--repo-root", str(REPO_ROOT), "--exe", str(exe)])
            mod.write_and_verify_sums(exe, sums_path)
            exe.write_bytes(exe.read_bytes() + b"tampered")
            with self.assertRaises(SystemExit):
                mod.main(["--repo-root", str(REPO_ROOT), "--exe", str(exe)])
            # Rewriting sums fixes legitimately rebuilt file, and --expect-sha256 mismatch fails closed.
            mod.write_and_verify_sums(exe, Path(td) / "SHA256SUMS")
            with self.assertRaises(SystemExit):
                mod.main(["--repo-root", str(REPO_ROOT), "--exe", str(exe), "--expect-sha256", "0" * 64])

    def test_workflow_pins_actions_and_attests_exact_binary(self):
        wf = (REPO_ROOT / ".github" / "workflows" / "winprobe-sidecar-release.yml").read_text(encoding="utf-8")
        self.assertIn("actions/checkout@11d5960a326750d5838078e36cf38b85af677262", wf)
        self.assertIn("actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6", wf)
        self.assertIn("actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02", wf)
        self.assertNotRegex(wf, r"uses:\s*[^\s]+@v\d")
        self.assertIn("attestations: write", wf)
        self.assertIn("id-token: write", wf)
        self.assertRegex(wf, r"(?m)^permissions:\n  contents: read$")
        self.assertIn("subject-path: native/aep-winprobe/target/x86_64-pc-windows-msvc/release/aep-winprobe.exe", wf)
        self.assertIn("cargo +1.101.0 build --release --locked --offline", wf)
        self.assertIn("--signer-workflow", wf)
        self.assertIn("--source-digest", wf)
        # Existing general test workflow must NOT gain attestation/id-token scopes.
        test_wf = (REPO_ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
        self.assertNotIn("attestations: write", test_wf)
        self.assertNotIn("id-token: write", test_wf)


class BoundedOutputUnitTests(unittest.TestCase):
    """T1-T6 bounded pipe reader tests (run cross-platform via fake Popen)."""

    class _FakePopen:
        def __init__(self, out=b"", err=b"", rc=0, hang=False, out_stream=None,
                     running_until_kill=False):
            self.stdout = out_stream if out_stream is not None else io.BytesIO(out)
            self.stderr = io.BytesIO(err)
            self.returncode = rc
            self._hang = hang
            self._running_until_kill = running_until_kill
            self._killed = False
            self.kill_calls = 0
            self.wait_timeouts = []

        def poll(self):
            if (self._hang or self._running_until_kill) and not self._killed:
                return None
            return self.returncode

        def wait(self, timeout=None):
            self.wait_timeouts.append(timeout)
            if self._hang and not self._killed:
                raise subprocess.TimeoutExpired("fake", timeout)
            return self.returncode

        def kill(self):
            self.kill_calls += 1
            self._killed = True

    def _run_with_fake(self, fake, timeout=2.0):
        with mock.patch.object(winprobe.subprocess, "Popen", return_value=fake):
            return winprobe._execute_sidecar(["fake-sidecar"], timeout)

    def test_t1_normal_json_via_run_winprobe(self):
        fake = self._FakePopen(out=json.dumps(_envelope()).encode())
        with mock.patch.object(winprobe, "WIN32_PLATFORM", True), \
                mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")), \
                mock.patch.object(winprobe, "_locked_hash", _locked_hash_cm("a" * 64)), \
                mock.patch.object(winprobe.subprocess, "Popen", return_value=fake):
            out = winprobe.run_winprobe(["process-snapshot"], sha256="a" * 64)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["tool_version"], winprobe.EXPECTED_TOOL_VERSION)
        self.assertEqual(fake.kill_calls, 0)

    def test_t2_exact_stdout_and_stderr_limits_pass(self):
        out_payload = b"A" * winprobe.MAX_STDOUT_BYTES
        fake = self._FakePopen(out=out_payload, err=b"E" * winprobe.MAX_STDERR_BYTES)
        rc, got = self._run_with_fake(fake)
        self.assertEqual(rc, 0)
        self.assertEqual(len(got), winprobe.MAX_STDOUT_BYTES)
        self.assertEqual(fake.kill_calls, 0)

    def test_t3_stdout_limit_plus_one_overflow_kills_own_proc_once(self):
        # Model an actively running writer (not yet exited) so kill on overflow is exercised.
        fake = self._FakePopen(out=b"A" * (winprobe.MAX_STDOUT_BYTES + 1), running_until_kill=True)
        t0 = time.monotonic()
        with self.assertRaises(winprobe.WinprobeError) as ctx:
            self._run_with_fake(fake, timeout=5.0)
        elapsed = time.monotonic() - t0
        self.assertEqual(ctx.exception.reason, "output_too_large")
        self.assertEqual(ctx.exception.detail, "stdout")
        self.assertEqual(fake.kill_calls, 1)
        self.assertLess(elapsed, 4.0)
        self.assertTrue(fake.wait_timeouts and fake.wait_timeouts[0] <= 2.0)

    def test_t3b_already_exited_overflow_still_fails_closed(self):
        # Process already exited (poll() returns rc immediately): reason must STILL be
        # output_too_large (never normal exit / nonzero_exit), kill is only needed if alive.
        for rc in (0, 3):
            fake = self._FakePopen(out=b"A" * (winprobe.MAX_STDOUT_BYTES + 1), rc=rc)
            with self.assertRaises(winprobe.WinprobeError) as ctx:
                self._run_with_fake(fake, timeout=5.0)
            self.assertEqual(ctx.exception.reason, "output_too_large")
            self.assertIn(fake.kill_calls, (0, 1))

    def test_t4_stderr_overflow_and_priority_over_nonzero_exit(self):
        fake_err = self._FakePopen(err=b"E" * (winprobe.MAX_STDERR_BYTES + 1), running_until_kill=True)
        with self.assertRaises(winprobe.WinprobeError) as ctx:
            self._run_with_fake(fake_err)
        self.assertEqual(ctx.exception.reason, "output_too_large")
        self.assertEqual(ctx.exception.detail, "stderr")
        self.assertEqual(fake_err.kill_calls, 1)

        # Overflow must beat nonzero_exit (child exits rc=3 and output exceeds cap).
        fake_rc3 = self._FakePopen(out=b"A" * (winprobe.MAX_STDOUT_BYTES + 1), rc=3)
        with mock.patch.object(winprobe, "WIN32_PLATFORM", True), \
                mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")), \
                mock.patch.object(winprobe, "_locked_hash", _locked_hash_cm("a" * 64)), \
                mock.patch.object(winprobe.subprocess, "Popen", return_value=fake_rc3):
            with self.assertRaises(winprobe.WinprobeError) as ctx2:
                winprobe.run_winprobe(["process-snapshot"], sha256="a" * 64)
        self.assertEqual(ctx2.exception.reason, "output_too_large")

    def test_t5_wall_timeout_kills_own_proc_and_reports_timeout(self):
        fake = self._FakePopen(hang=True)
        t0 = time.monotonic()
        with self.assertRaises(winprobe.WinprobeError) as ctx:
            self._run_with_fake(fake, timeout=0.25)
        self.assertEqual(ctx.exception.reason, "timeout")
        self.assertEqual(fake.kill_calls, 1)
        self.assertLess(time.monotonic() - t0, 3.0)

        fake2 = self._FakePopen(hang=True)
        with mock.patch.object(winprobe, "WIN32_PLATFORM", True), \
                mock.patch.object(winprobe, "find_binary", return_value=Path("fake.exe")), \
                mock.patch.object(winprobe, "_snapshot_via_ctypes", side_effect=lambda: _envelope()), \
                mock.patch.object(winprobe, "_locked_hash", _locked_hash_cm("a" * 64)), \
                mock.patch.object(winprobe.subprocess, "Popen", return_value=fake2):
            res = winprobe.snapshot_processes(sha256="a" * 64)
            self.assertEqual(res["source"], "ctypes")
            self.assertEqual(res["fallback_reason"], "timeout")

    def test_t6_inherited_pipe_delayed_eof_never_deadlocks_or_reports_success(self):
        release = threading.Event()

        class BlockingStream:
            def read(self, _n=-1):
                release.wait(timeout=30)
                return b""

            def close(self):
                pass

        fake = self._FakePopen(rc=0, out_stream=BlockingStream())
        try:
            t0 = time.monotonic()
            with self.assertRaises(winprobe.WinprobeError) as ctx:
                self._run_with_fake(fake, timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(ctx.exception.reason, "reader_timeout")
            self.assertLess(elapsed, 4.0, f"delayed EOF blocked too long: {elapsed:.2f}s")
            self.assertEqual(fake.kill_calls, 0)
        finally:
            release.set()
            time.sleep(0.05)

    def test_nonfinite_and_nonpositive_timeouts_never_bypass_deadline(self):
        # R16 review P1-01: NaN / +/-inf must not defeat wall deadline.
        for bad in (float("nan"), float("inf"), float("-inf"), "nan", "inf", 1e309):
            fake = self._FakePopen(hang=True)
            with mock.patch.object(winprobe, "DEFAULT_TIMEOUT", 0.2):
                t0 = time.monotonic()
                with self.assertRaises(winprobe.WinprobeError) as ctx:
                    self._run_with_fake(fake, timeout=bad)
            self.assertEqual(ctx.exception.reason, "timeout", repr(bad))
            self.assertEqual(fake.kill_calls, 1, repr(bad))
            self.assertLess(time.monotonic() - t0, 2.0, repr(bad))
        for nonpos in (0, -3.5):
            fake = self._FakePopen(hang=True)
            t0 = time.monotonic()
            with self.assertRaises(winprobe.WinprobeError) as ctx:
                self._run_with_fake(fake, timeout=nonpos)
            self.assertEqual(ctx.exception.reason, "timeout")
            self.assertEqual(fake.kill_calls, 1)
            self.assertLess(time.monotonic() - t0, 1.5)

    def test_module_has_no_subprocess_run_call_and_only_one_popen_site(self):
        tree = ast.parse(Path(winprobe.__file__).read_text(encoding="utf-8"))
        popen_calls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "Popen":
                    popen_calls.append(node)
                if node.func.attr == "run" and isinstance(node.func.value, ast.Name):
                    self.assertNotEqual(node.func.value.id, "subprocess")
        self.assertEqual(len(popen_calls), 1)


@unittest.skipUnless(IS_WIN and HAS_BINARY, "requires built binary on Windows")
class WindowsLockAndRealPipeIntegrationTests(unittest.TestCase):
    def test_real_v020_sidecar_and_toctou_handle_lock_rename_delete_block(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            copy_exe = tmp / "probe-copy.exe"
            moved_exe = tmp / "probe-moved.exe"
            shutil.copy2(EXE_PATH, copy_exe)
            sha = winprobe.sha256_file(copy_exe)

            with winprobe._locked_hash(copy_exe) as locked_sha:
                self.assertEqual(locked_sha, sha)
                # T2: rename while lock held must fail (sharing violation WinError 32).
                with self.assertRaises(OSError):
                    os.rename(str(copy_exe), str(moved_exe))
                # T3: delete while lock held must fail.
                with self.assertRaises(OSError):
                    os.remove(str(copy_exe))
                # T1: real Rust sidecar spawns and runs while lock handle is open.
                out = winprobe.run_winprobe(["process-snapshot", "--format", "json"],
                                            binary=copy_exe, sha256=sha)
                self.assertEqual(out["tool_version"], "0.2.0")
                self.assertEqual(out["schema"], "aep-winprobe-v1")
                self.assertEqual(out["status"], "ok")
                self.assertGreater(out["process_count"], 0)

            # Handle released: rename and delete now succeed (no handle leak).
            self.assertTrue(copy_exe.is_file())
            os.rename(str(copy_exe), str(moved_exe))
            self.assertTrue(moved_exe.is_file())
            os.remove(str(moved_exe))
            self.assertFalse(moved_exe.exists())

    def test_real_child_timeout_overflow_and_inherited_pipe_reaped(self):
        t0 = time.monotonic()
        with self.assertRaises(winprobe.WinprobeError) as ctx:
            winprobe._execute_sidecar(
                [sys.executable, "-I", "-B", "-c", "import time; time.sleep(30)"], 0.4
            )
        self.assertEqual(ctx.exception.reason, "timeout")
        self.assertLess(time.monotonic() - t0, 6.0)

        code_out = "import sys; sys.stdout.buffer.write(b'A'*(18*1024*1024)); sys.stdout.flush()"
        t0 = time.monotonic()
        with self.assertRaises(winprobe.WinprobeError) as ctx2:
            winprobe._execute_sidecar([sys.executable, "-I", "-B", "-c", code_out], 15.0)
        self.assertEqual(ctx2.exception.reason, "output_too_large")
        self.assertEqual(ctx2.exception.detail, "stdout")
        self.assertLess(time.monotonic() - t0, 12.0)

        code_err = "import sys; sys.stderr.buffer.write(b'B'*(70*1024)); sys.stderr.flush()"
        with self.assertRaises(winprobe.WinprobeError) as ctx3:
            winprobe._execute_sidecar([sys.executable, "-I", "-B", "-c", code_err], 15.0)
        self.assertEqual(ctx3.exception.reason, "output_too_large")
        self.assertEqual(ctx3.exception.detail, "stderr")


if __name__ == "__main__":
    unittest.main()
