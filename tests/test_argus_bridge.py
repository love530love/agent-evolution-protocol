"""Offline acceptance for the read-only Argus MCP bridge.

The fixture is a fake ``argus.exe``: a plain Python script named ``argus.exe``
that speaks line-delimited JSON-RPC 2.0 on stdin/stdout, exactly like the public
``argus.exe --mcp`` bridge.  On Windows a text file cannot be started directly
by CreateProcess, so the fixture passes ``[sys.executable, exe, "--mcp"]`` via
``command_factory``; the native command path ``[exe, "--mcp"]`` stays untouched
in production.  No Argus installation, GUI or named pipe is needed.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import argus_bridge as ab
from agent_evolution_protocol.coordination import process_identity

FAKE_ARGUS = r'''#!/usr/bin/env python3
"""Fake argus.exe --mcp: one JSON-RPC 2.0 message per line, read-only."""
import json
import os
import subprocess
import sys
import time

MODE = os.environ.get("FAKE_ARGUS_MODE", "ok")
COUNTER = os.environ.get("FAKE_ARGUS_COUNTER", "")
VERSION = os.environ.get("FAKE_ARGUS_VERSION", "0.9.2")
BUSY_TIMES = int(os.environ.get("FAKE_ARGUS_BUSY_TIMES", "2"))
MARKER = os.environ.get("FAKE_ARGUS_MARKER", "")
GRANDCHILD = os.environ.get("FAKE_ARGUS_GRANDCHILD", "")

ERRORS = {
    "not_running": "Argus is not running. Start Argus, then try again.",
    "ai_access_off": "AI access is turned off in Argus. Turn it on in Argus under Settings > AI access, then try again.",
    "busy": "Argus is busy answering another request. Try again.",
    "no_sample": "Argus has not taken its first sample yet. Try again shortly.",
    "sandbox": "Argus did not answer: it answers only programs of the same Windows user that are not sandboxed. Start the AI client as that user, outside any sandbox.",
    "version_mismatch": "Argus answered in a form this program cannot read: the two are different versions. Restart Argus.",
    "not_found": "No process with PID 999999 exists in the last sample.",
}

TOOLS = [
    {"name": name, "description": "read-only",
     "annotations": {"readOnlyHint": True, "destructiveHint": False,
                     "idempotentHint": True, "openWorldHint": False}}
    for name in ("get_overview", "list_processes", "get_process",
                 "get_history_series", "find_history_events")
]


def count(event):
    if COUNTER:
        with open(COUNTER, "a", encoding="utf-8") as handle:
            handle.write(event + "\n")


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def answer(rid, payload, is_error=False):
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    emit({"jsonrpc": "2.0", "id": rid,
          "result": {"content": [{"type": "text", "text": text}], "isError": is_error}})


def handle(message):
    rid = message.get("id")
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        count("initialize")
        emit({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "argus", "version": VERSION},
            "instructions": "read-only"}})
        return
    if method == "tools/list":
        count("tools/list")
        emit({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        return
    if method != "tools/call":
        emit({"jsonrpc": "2.0", "id": rid,
              "error": {"code": -32601, "message": "Method not found: " + str(method)}})
        return
    name = params.get("name")
    args = params.get("arguments") or {}
    count("tools/call:" + str(name))
    if MODE == "jsonrpc_error":
        emit({"jsonrpc": "2.0", "id": rid,
              "error": {"code": -32601, "message": "Method not found: " + str(name)}})
        return
    if MODE == "crash":
        sys.stdout.flush()
        os._exit(7)
    if MODE in ("timeout", "slow_answer"):
        time.sleep(30)
    if MODE == "truncated":
        sys.stdout.write("{" + "x" * (1024 * 1024 + 8192))
        sys.stdout.flush()
        time.sleep(30)
        return
    if MODE == "malformed":
        answer(rid, "not json at all")
        return
    if MODE == "spawn_grandchild" and GRANDCHILD:
        if not os.environ.get("FAKE_ARGUS_SPAWNED"):
            child = subprocess.Popen(
                [sys.executable, "-c",
                 "import sys,time; time.sleep(30); open(sys.argv[1],'w').write('survived')",
                 MARKER],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(GRANDCHILD, "w", encoding="utf-8") as handle:
                handle.write(str(child.pid))
            if os.environ.get("FAKE_ARGUS_SLOW"):
                time.sleep(30)
    if MODE in ERRORS:
        answer(rid, ERRORS[MODE], is_error=True)
        return
    if MODE == "busy_then_ok":
        with open(COUNTER, "r", encoding="utf-8") as handle:
            calls = sum(1 for line in handle if line.startswith("tools/call:"))
        if calls <= BUSY_TIMES:
            answer(rid, ERRORS["busy"], is_error=True)
            return
    if MODE == "busy":
        answer(rid, ERRORS["busy"], is_error=True)
        return
    if name == "get_process" and args.get("pid") == 999999:
        answer(rid, ERRORS["not_found"], is_error=True)
        return
    if name == "get_overview":
        payload = {
            "now": "2026-12-25T20:00:00+08:00",
            "sampledAt": "2026-12-25T19:59:59+08:00",
            "sampleAgeSeconds": 1.2,
            "cpu": {"usagePercent": 23.5},
            "memoryMiB": {"usedPercent": 61.0},
            "processes": {"count": 412, "threads": 5100, "handles": 90000},
            "perProcessNetwork": True,
            "suspectedLeaks": [],
            "history": {"recording": True, "from": "2026-11-25T00:00:00+08:00"},
        }
        if MODE == "large_reply":
            payload["note"] = "x" * 700 * 1024
        answer(rid, payload)
        return
    if name == "get_process":
        answer(rid, {"pid": args.get("pid"), "name": "python.exe",
                     "cpuPercent": 3.5, "privateMemoryMiB": 120.5,
                     "startedAt": "2026-12-25T19:00:00+08:00",
                     "threads": 12, "handles": 240})
        return
    answer(rid, {"rows": [{"pid": 4242, "name": "python.exe", "memoryMiB": 120.5}]})


for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    try:
        message = json.loads(line)
    except ValueError:
        continue
    if isinstance(message, dict):
        handle(message)
'''


def fake_command(exe: str) -> list[str]:
    return [sys.executable, str(exe), "--mcp"]


class FakeArgusFixture(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.root = Path(self._folder.name)
        self.exe = self.root / "argus.exe"
        self.exe.write_text(FAKE_ARGUS, encoding="utf-8")
        self.exe.chmod(0o755)
        self.counter = self.root / "calls.log"
        self.marker = self.root / "grandchild-survived.txt"
        self.grandchild = self.root / "grandchild.pid"
        self.env_patch = mock.patch.dict(os.environ, {
            "AEP_ARGUS_EXE": str(self.exe),
            "FAKE_ARGUS_COUNTER": str(self.counter),
            "FAKE_ARGUS_MARKER": str(self.marker),
            "FAKE_ARGUS_GRANDCHILD": str(self.grandchild),
        })
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self._folder.cleanup()

    def mode(self, name: str, **extra: str):
        patcher = mock.patch.dict(os.environ, {"FAKE_ARGUS_MODE": name, **extra})
        patcher.start()
        self.addCleanup(patcher.stop)

    def bridge(self, **kwargs):
        return ab.ArgusBridge(command_factory=fake_command, **kwargs)

    def calls(self, prefix: str = "tools/call:") -> int:
        if not self.counter.exists():
            return 0
        return sum(1 for line in self.counter.read_text(encoding="utf-8").splitlines()
                   if line.startswith(prefix))


class HandshakeAndNormalizationTests(FakeArgusFixture):
    def test_initialize_tools_list_and_overview_preserve_units_and_envelope(self):
        with self.bridge() as bridge:
            report = bridge.probe()
            self.assertEqual(report["status"], ab.OK)
            self.assertEqual(report["argusVersion"], "0.9.2")
            self.assertEqual(report["protocolVersion"], "2025-06-18")
            self.assertIn("get_overview", report["tools"])
            self.assertTrue(report["toolAnnotations"]["get_overview"]["readOnlyHint"])
            overview = report["overview"]
            self.assertEqual(overview["status"], ab.OK)
            self.assertEqual(overview["source"], "argus-mcp")
            self.assertEqual(overview["cpu"]["usagePercent"], 23.5)
            self.assertEqual(overview["sampleAgeSeconds"], 1.2)
            self.assertEqual(overview["freshness"], "OK")
            self.assertTrue(overview["queriedAt"])
            self.assertEqual(self.calls("initialize"), 1)
            self.assertEqual(self.calls("tools/list"), 1)

    def test_get_process_preserves_argus_fields_and_null_for_unknown(self):
        with self.bridge() as bridge:
            row = bridge.get_process(4242)
            self.assertEqual(row["status"], ab.OK)
            self.assertEqual(row["privateMemoryMiB"], 120.5)
            self.assertEqual(row["startedAt"], "2026-12-25T19:00:00+08:00")
            self.assertIsNone(row["sampledAt"])
            self.assertEqual(row["freshness"], "UNKNOWN")
            self.assertEqual(row["source"], "argus-mcp")

    def test_stale_sample_is_flagged_not_dropped(self):
        with mock.patch.dict(os.environ, {"FAKE_ARGUS_MODE": "ok"}):
            with self.bridge() as bridge:
                with mock.patch.object(ab, "STALE_AFTER_SECONDS", 1.0):
                    self.assertEqual(bridge.get_overview()["freshness"], "STALE")

    def test_discover_exe_priority_and_explicit_missing(self):
        self.assertEqual(ab.discover_exe(self.exe), str(self.exe))
        self.assertIsNone(ab.discover_exe(self.root / "does-not-exist.exe"))
        with mock.patch.dict(os.environ, {"AEP_ARGUS_EXE": str(self.exe)}):
            self.assertEqual(ab.discover_exe(), str(self.exe))


class ErrorMappingTests(FakeArgusFixture):
    EXPECTED = {
        "not_running": ab.ARGUS_NOT_RUNNING,
        "ai_access_off": ab.AI_ACCESS_OFF,
        "busy": ab.BUSY,
        "no_sample": ab.NO_SAMPLE_YET,
        "sandbox": ab.ACCESS_DENIED_USER_OR_SANDBOX,
        "version_mismatch": ab.VERSION_MISMATCH,
    }

    def test_every_documented_error_text_maps_to_its_status(self):
        for mode, expected in self.EXPECTED.items():
            with self.subTest(mode=mode):
                self.mode(mode)
                with self.bridge() as bridge:
                    result = bridge.get_overview()
                    self.assertEqual(result["status"], expected)
                    self.assertIsNone(result["data"])
                    self.assertIsNone(result["sampledAt"])
                    self.assertTrue(result["reason"])
                    self.assertEqual(result["source"], "argus-mcp")
                    probe = bridge.probe()
                    self.assertEqual(probe["status"], expected)

    def test_is_error_true_for_missing_pid_is_not_found(self):
        self.mode("ok")
        with self.bridge() as bridge:
            result = bridge.get_process(999999)
            self.assertEqual(result["status"], ab.NOT_FOUND)
            self.assertIsNone(result["data"])
            self.assertIn("999999", result["reason"])

    def test_malformed_answer_on_non_json_tool_text(self):
        self.mode("malformed")
        with self.bridge() as bridge:
            result = bridge.get_overview()
            self.assertEqual(result["status"], ab.MALFORMED_ANSWER)
            self.assertTrue(result["reason"])

    def test_jsonrpc_error_envelope_is_protocol_error(self):
        self.mode("jsonrpc_error")
        with self.bridge() as bridge:
            result = bridge.get_overview()
            self.assertEqual(result["status"], ab.PROTOCOL_ERROR)
            self.assertIn("Method not found", result["reason"])

    def test_timeout_is_explicit_and_session_recovers(self):
        self.mode("timeout")
        with self.bridge(timeout=0.25) as bridge:
            result = bridge.get_overview()
            self.assertEqual(result["status"], ab.TIMEOUT)
        self.mode("ok")
        with self.bridge(timeout=3.0) as bridge:
            self.assertEqual(bridge.get_overview()["status"], ab.OK)

    def test_child_crash_is_protocol_error_with_reason(self):
        self.mode("crash")
        with self.bridge() as bridge:
            result = bridge.get_overview()
            self.assertEqual(result["status"], ab.PROTOCOL_ERROR)
            self.assertIn("stdout", result["reason"])

    def test_large_reply_under_limit_and_truncation_over_limit(self):
        self.mode("large_reply")
        with self.bridge(timeout=5.0) as bridge:
            result = bridge.get_overview()
            self.assertEqual(result["status"], ab.OK)
            self.assertGreaterEqual(len(result["note"]), 700 * 1024)
        self.mode("truncated")
        with self.bridge(timeout=3.0) as bridge:
            result = bridge.get_overview()
            self.assertEqual(result["status"], ab.MALFORMED_ANSWER)
            self.assertIn("1 MiB", result["reason"])

    def test_not_installed_never_raises_and_fabricates_nothing(self):
        with self.bridge(exe=self.root / "missing.exe") as bridge:
            result = bridge.probe()
            self.assertEqual(result["status"], ab.NOT_INSTALLED)
            self.assertIsNone(result["argusVersion"])
            self.assertEqual(result["overview"]["status"], ab.NOT_INSTALLED)
            self.assertIsNone(result["overview"]["data"])
            self.assertEqual(bridge.get_overview()["status"], ab.NOT_INSTALLED)
        self.assertEqual(self.calls(), 0)


class CacheRetryAndSafetyTests(FakeArgusFixture):
    def test_ttl_cache_and_single_flight(self):
        self.mode("ok")
        with self.bridge(ttl=2.0) as bridge:
            first = bridge.get_overview()
            second = bridge.get_overview()
            self.assertFalse(first["cached"])
            self.assertTrue(second["cached"])
            self.assertEqual(second["attempts"], 0)
            self.assertEqual(self.calls("tools/call:get_overview"), 1)
            third = bridge.get_process(100)
            self.assertEqual(third["status"], ab.OK)
            self.assertEqual(self.calls("tools/call:get_process"), 1)
        sleeps: list[float] = []
        with self.bridge(ttl=0.01, sleep=sleeps.append) as bridge:
            self.assertFalse(bridge.get_overview()["cached"])
            time.sleep(0.02)
            self.assertFalse(bridge.get_overview()["cached"])
            self.assertEqual(self.calls("tools/call:get_overview"), 3)

    def test_busy_backoff_retries_but_never_storms(self):
        self.mode("busy_then_ok", FAKE_ARGUS_BUSY_TIMES="2")
        sleeps: list[float] = []
        with self.bridge(max_busy_attempts=3, sleep=sleeps.append) as bridge:
            result = bridge.get_overview()
            self.assertEqual(result["status"], ab.OK)
            self.assertEqual(result["attempts"], 3)
        self.assertEqual(self.calls("tools/call:get_overview"), 3)
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(all(0.5 <= value <= 2.0 for value in sleeps))

    def test_persistent_busy_stops_after_bounded_attempts(self):
        self.mode("busy")
        sleeps: list[float] = []
        with self.bridge(max_busy_attempts=3, sleep=sleeps.append) as bridge:
            result = bridge.get_overview()
            self.assertEqual(result["status"], ab.BUSY)
            self.assertEqual(result["attempts"], 3)
        self.assertEqual(self.calls("tools/call:get_overview"), 3)
        self.assertEqual(len(sleeps), 2)

    def test_only_read_only_tools_and_history_limits_are_accepted(self):
        self.mode("ok")
        with self.bridge() as bridge:
            rejected = bridge.call("end_process", {"pid": 1})
            self.assertEqual(rejected["status"], ab.PROTOCOL_ERROR)
            self.assertIn("read-only allowlist", rejected["reason"])
            self.assertEqual(bridge.call("get_history_series", {"keys": ["a"] * 9})["status"],
                             ab.PROTOCOL_ERROR)
            self.assertEqual(bridge.call("get_history_series", {"points": 201})["status"],
                             ab.PROTOCOL_ERROR)
            self.assertEqual(self.calls(), 0)

    def test_no_target_kill_verbs_in_bridge_source(self):
        source = Path(ab.__file__).read_text(encoding="utf-8")
        for forbidden in ("taskkill", "TerminateProcess", "os.kill(", "end_process", "kill_process"):
            self.assertNotIn(forbidden, source)


class CleanupAndCliTests(FakeArgusFixture):
    def test_child_tree_is_cleaned_up_on_normal_exit(self):
        self.mode("spawn_grandchild")
        with self.bridge() as bridge:
            result = bridge.get_overview()
            self.assertEqual(result["status"], ab.OK)
            pid = int(self.grandchild.read_text(encoding="utf-8").strip())
            session = bridge._session
            self.assertTrue(session.alive())
            reader = session._reader
        self.assertFalse(session.alive())
        self.assertFalse(reader.is_alive())
        self.assertIs(bridge._session, None)
        for _ in range(20):
            if process_identity.alive(pid) is False:
                break
            time.sleep(0.1)
        self.assertIs(process_identity.alive(pid), False)
        self.assertFalse(self.marker.exists())

    def test_child_tree_is_cleaned_up_on_timeout(self):
        self.mode("spawn_grandchild", FAKE_ARGUS_SLOW="1")
        with self.bridge(timeout=2.0) as bridge:
            self.assertEqual(bridge.get_overview()["status"], ab.TIMEOUT)
            pid = int(self.grandchild.read_text(encoding="utf-8").strip())
        for _ in range(20):
            if process_identity.alive(pid) is False:
                break
            time.sleep(0.1)
        self.assertIs(process_identity.alive(pid), False)

    def _run_cli(self, *args: str) -> dict:
        buffer = io.StringIO()
        with mock.patch.object(sys, "argv", ["aep", *args]), \
                contextlib.redirect_stdout(buffer):
            code = cli.main()
        self.assertEqual(code, 0, buffer.getvalue())
        return json.loads(buffer.getvalue())

    def test_cli_coord_argus_probe_overview_and_process(self):
        self.mode("ok")
        with mock.patch.object(ab, "default_command", fake_command):
            probed = self._run_cli("coord-argus", "probe")
            self.assertEqual(probed["status"], ab.OK)
            self.assertIn("get_overview", probed["tools"])
            overview = self._run_cli("coord-argus", "overview")
            self.assertEqual(overview["status"], ab.OK)
            self.assertEqual(overview["cpu"]["usagePercent"], 23.5)
            process = self._run_cli("coord-argus", "process", "--pid", "4242")
            self.assertEqual(process["status"], ab.OK)
            self.assertEqual(process["pid"], 4242)

    def test_cli_coord_argus_reports_not_installed_explicitly(self):
        with mock.patch.dict(os.environ, {"AEP_ARGUS_EXE": str(self.root / "absent.exe")}):
            result = self._run_cli("coord-argus", "probe")
            self.assertEqual(result["status"], ab.NOT_INSTALLED)
            self.assertIsNone(result["overview"]["data"])


if __name__ == "__main__":
    unittest.main()
