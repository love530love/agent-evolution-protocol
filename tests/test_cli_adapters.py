"""CLI adapter contract tests (slice 0: qodercli + copilot + gemini).

Hermetic tests drive fake CLI executables through the real subprocess path
(``.cmd`` shim on Windows, shell script elsewhere) so parsing, receipt
classification, timeout kill-tree and argv quoting are exercised without
spending vendor credits.  The live marker round-trip tests at the bottom are
skipped unless ``AEP_LIVE_CLI_TESTS=1``.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_evolution_protocol.adapters.base import (
    AdapterError,
    resolve_windows_shim,
    run_process,
)
from agent_evolution_protocol.adapters.cli import (
    CopilotAdapter,
    GeminiAdapter,
    QoderCliAdapter,
    adapter_names,
    get_adapter,
)
from agent_evolution_protocol.adapters.cli._common import (
    clean_stderr,
    extract_text,
    looks_like_refusal,
    parse_last_json_object,
    safe_session_id,
)

FAKE_CLI = r'''
import json, os, sys, time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

args = sys.argv[1:]
kind = os.environ.get("FAKE_CLI_KIND", "qodercli")
scenario = os.environ.get("FAKE_CLI_SCENARIO", "success")
record = os.environ.get("FAKE_CLI_RECORD")
if record:
    Path(record).write_text(
        json.dumps({"argv": args, "cwd": os.getcwd()}, ensure_ascii=False),
        encoding="utf-8",
    )

MCP_NOISE = (
    'Skipped invalid MCP server "s1": type: Invalid enum value. Expected ...\n'
    'Skipped invalid MCP server "s2": type: Invalid enum value. Expected ...\n'
    'Skipped invalid MCP server "s3": type: Invalid enum value. Expected ...\n'
)


def sleep_forever():
    time.sleep(30)


if kind == "qodercli":
    if args and args[0] == "status":
        if scenario == "probe_timeout":
            sleep_forever()
        if scenario == "probe_garbage":
            print("not json")
            sys.exit(1)
        if scenario == "not_logged_in":
            print(json.dumps({"logged_in": False, "version": "1.1.80"}))
            sys.exit(0)
        print(json.dumps({"logged_in": True, "version": "1.1.80", "user_type": "personal_lite"}))
        sys.stderr.write(MCP_NOISE)
        sys.exit(0)
    if "--list-sessions" in args:
        if scenario == "list_fail":
            sys.stderr.write("list boom\n")
            sys.exit(3)
        sys.stderr.write(MCP_NOISE)
        print("")
        print("Available sessions for this project (2):")
        print("  1. Fix the ledger bug (2 days ago) [11111111-1111-1111-1111-111111111111]")
        print("  2. Empty conversation (17 days ago) [22222222-2222-2222-2222-222222222222]")
        sys.exit(0)
    if "-p" in args:
        if scenario == "timeout":
            sleep_forever()
        if scenario == "invalid_session":
            sys.stderr.write(MCP_NOISE)
            sys.stderr.write("Error resuming session: Invalid session ID\n")
            sys.exit(42)
        if scenario == "garbage":
            sys.stderr.write(MCP_NOISE)
            print("not json at all")
            sys.exit(0)
        if scenario == "error_json":
            print(json.dumps({
                "type": "result", "subtype": "error_during_execution", "is_error": True,
                "result": "boom", "session_id": "33333333-3333-3333-3333-333333333333",
            }))
            sys.exit(1)
        if scenario == "empty_text":
            print(json.dumps({
                "type": "result", "subtype": "success", "is_error": False, "result": "",
                "session_id": "33333333-3333-3333-3333-333333333333",
            }))
            sys.exit(0)
        sid = "33333333-3333-3333-3333-333333333333"
        if "--resume" in args:
            sid = args[args.index("--resume") + 1]
        prompt = args[-1]
        print(json.dumps({
            "type": "result", "subtype": "success", "is_error": False,
            "result": "echo:" + prompt, "session_id": sid,
            "total_credits": 0.5, "duration_ms": 12,
        }))
        sys.stderr.write(MCP_NOISE)
        sys.exit(0)
    print("unexpected args", args)
    sys.exit(2)

if kind == "copilot":
    if args and args[0] == "--version":
        if scenario == "probe_timeout":
            sleep_forever()
        if scenario == "probe_garbage":
            print("nope")
            sys.exit(1)
        print("GitHub Copilot CLI 1.0.124-3.")
        print("Run 'copilot update' to check for updates.")
        sys.exit(0)
    if "-p" in args:
        if scenario == "timeout":
            sleep_forever()
        if scenario == "garbage":
            print("garbage")
            sys.exit(0)
        if scenario == "refusal":
            sys.stderr.write("Authentication required. Please use /login command to sign in to your account\n")
            sys.exit(0)
        sid = "44444444-4444-4444-4444-444444444444"
        if "--resume" in args:
            sid = args[args.index("--resume") + 1]
        prompt = args[args.index("-p") + 1]
        if scenario not in ("empty_text", "error_exit"):
            print(json.dumps({"type": "session.start", "data": {"sessionId": sid, "context": {"cwd": os.getcwd()}}}))
        if scenario == "error_exit":
            print(json.dumps({"type": "assistant.message", "data": {"content": "echo:" + prompt}}))
            print(json.dumps({"type": "result", "sessionId": sid, "exitCode": 1}))
            sys.exit(1)
        if scenario == "empty_text":
            print(json.dumps({"type": "result", "sessionId": sid, "exitCode": 0}))
            sys.exit(0)
        if scenario == "no_result":
            print(json.dumps({"type": "assistant.message", "data": {"content": "echo:" + prompt}}))
            sys.exit(0)
        if scenario == "redacted_result":
            # copilot 1.0.124-3 redacts one character of result.sessionId with
            # six asterisks; that value is not a valid path component.
            print(json.dumps({"type": "assistant.message", "data": {"content": "echo:" + prompt}}))
            print(json.dumps({"type": "result", "sessionId": sid[:7] + "******" + sid[8:], "exitCode": 0}))
            sys.exit(0)
        if scenario == "redacted_text":
            print(json.dumps({"type": "assistant.message", "data": {"content": "secret QINGJIAO-73******9 done"}}))
            print(json.dumps({"type": "result", "sessionId": sid, "exitCode": 0}))
            sys.exit(0)
        print(json.dumps({"type": "assistant.message", "data": {"content": "echo:" + prompt}}))
        print(json.dumps({"type": "result", "sessionId": sid, "exitCode": 0}))
        sys.exit(0)
    print("unexpected args", args)
    sys.exit(2)

if kind == "gemini":
    if args and args[0] == "--version":
        if scenario == "probe_timeout":
            sleep_forever()
        if scenario == "probe_garbage":
            print("nope")
            sys.exit(1)
        print("0.74.1")
        sys.exit(0)
    if "--list-sessions" in args:
        if scenario == "list_fail":
            sys.stderr.write("list boom\n")
            sys.exit(3)
        if scenario == "list_empty":
            print("No previous sessions found for this project.")
            sys.exit(0)
        print("")
        print("Available sessions for this project (2):")
        print("  1. Fix the ledger bug (2 days ago) [11111111-1111-1111-1111-111111111111]")
        print("  2. Empty conversation (17 days ago, current) [22222222-2222-2222-2222-222222222222]")
        print("")
        sys.exit(0)
    if "-p" in args:
        if scenario == "timeout":
            sleep_forever()
        if scenario == "invalid_session":
            sys.stderr.write(
                "Warning: 256-color support not detected. Using a terminal with at least 256-color support is recommended.\n"
                "Error resuming session: Invalid session identifier \"00000000-0000-0000-0000-000000000000\".\n"
            )
            sys.exit(42)
        if scenario == "garbage":
            print("not json at all")
            sys.exit(0)
        if scenario == "error_json":
            print(json.dumps({
                "session_id": "33333333-3333-3333-3333-333333333333",
                "error": {"type": "ApiError", "message": "boom", "code": 503},
            }))
            sys.exit(1)
        if scenario == "empty_text":
            print(json.dumps({"session_id": "33333333-3333-3333-3333-333333333333", "response": "", "stats": {}}))
            sys.exit(0)
        if scenario == "refusal":
            sys.stderr.write(
                "MCP issues detected. Run /mcp list for status.\n"
                "Error when talking to Gemini API Full report available at: C:\\Temp\\report.\n"
            )
            sys.exit(1)
        sid = "33333333-3333-3333-3333-333333333333"
        if "--resume" in args:
            sid = args[args.index("--resume") + 1]
        prompt = args[args.index("-p") + 1]
        print(json.dumps({
            "session_id": sid,
            "response": "echo:" + prompt,
            "stats": {"models": {"gemini-2.5-flash": {"tokens": {"total": 123}}}},
        }))
        sys.stderr.write(
            "Warning: 256-color support not detected. Using a terminal with at least 256-color support is recommended.\n"
            "Ripgrep is not available. Falling back to GrepTool.\n"
            "MCP issues detected. Run /mcp list for status.\n"
        )
        sys.exit(0)
    print("unexpected args", args)
    sys.exit(2)
'''


def _make_fake_cli(tmp_path: Path, kind: str) -> Path:
    script = tmp_path / f"fake_{kind}.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_path / f"fake_{kind}.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
            encoding="ascii",
        )
        return wrapper
    wrapper = tmp_path / f"fake_{kind}.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


def _adapter(kind: str, tmp_path: Path, scenario: str = "success", record: Path | None = None):
    exe = _make_fake_cli(tmp_path, kind)
    env = {"FAKE_CLI_KIND": kind, "FAKE_CLI_SCENARIO": scenario}
    if record is not None:
        env["FAKE_CLI_RECORD"] = str(record)
    factory = {
        "qodercli": QoderCliAdapter,
        "copilot": CopilotAdapter,
        "gemini": GeminiAdapter,
    }[kind]
    return factory(executable=exe, home=tmp_path / "home", env=env)


def _write_qoder_session(home: Path, session_id: str, records: list[dict]) -> Path:
    path = home / ".qoder" / "projects" / "demo" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
        encoding="utf-8",
    )
    return path


def _write_copilot_session(home: Path, session_id: str, records: list[dict]) -> Path:
    path = home / ".copilot" / "session-state" / session_id / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
        encoding="utf-8",
    )
    return path


def _write_gemini_session(
    home: Path, session_id: str, records: list[dict], slug: str = "demo"
) -> Path:
    path = (
        home
        / ".gemini"
        / "tmp"
        / slug
        / "chats"
        / f"session-2026-12-18T15-07-{session_id[:8]}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# Shared helpers / base process runner
# ---------------------------------------------------------------------------


def test_common_helpers():
    assert extract_text([{"type": "text", "text": "a"}, {"type": "tool_use"}, {"text": "b"}]) == "a\nb"
    assert extract_text("plain") == "plain"
    assert parse_last_json_object("warning line\n{\"ok\": true}\n") == {"ok": True}
    assert parse_last_json_object("not json") is None
    assert clean_stderr("Skipped invalid MCP server \"x\"\nreal error\n\n").strip() == "real error"
    assert looks_like_refusal("Error resuming session: Invalid session ID") is not None
    assert looks_like_refusal("all fine") is None
    assert safe_session_id("11111111-1111-1111-1111-111111111111")
    assert not safe_session_id("../escape")
    assert not safe_session_id("a/b")
    assert not safe_session_id("")


def test_run_process_passes_special_arguments_exactly(tmp_path):
    script = tmp_path / "echo_argv.py"
    script.write_text(
        "import json, sys\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "print(json.dumps(sys.argv[1:], ensure_ascii=False))\n",
        encoding="utf-8",
    )
    args = ["Q&A", "a|b", "x>y", "100%", "line1\nline2", 'say "hi"', "trail\\", "空格 参数"]
    result = run_process([sys.executable, str(script)] + args, timeout=30)
    assert result.spawn_error is None
    assert result.timed_out is False
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == args


def test_run_process_timeout_kills_the_whole_tree(tmp_path):
    child_pid_file = tmp_path / "child.pid"
    script = tmp_path / "spawn_sleep.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "open(sys.argv[1], 'w').write(str(child.pid))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    result = run_process([sys.executable, str(script), str(child_pid_file)], timeout=1.0)
    assert result.timed_out is True
    assert result.exit_code is None
    assert result.duration_s < 15
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

    from agent_evolution_protocol.coordination.process_census import processes

    deadline = time.monotonic() + 5.0
    alive = True
    while time.monotonic() < deadline:
        pids = {item["pid"] for item in processes()} if os.name == "nt" else set()
        if os.name != "nt":
            alive = Path(f"/proc/{child_pid}").exists()
        else:
            alive = child_pid in pids
        if not alive:
            break
        time.sleep(0.1)
    assert alive is False, f"grandchild pid {child_pid} survived timeout kill"


@pytest.mark.skipif(os.name != "nt", reason="Windows shim resolution only")
def test_resolve_windows_shim_parses_npm_cmd(tmp_path):
    shim_dir = tmp_path / "npm"
    shim_dir.mkdir()
    (shim_dir / "node.exe").write_bytes(b"")
    entry = shim_dir / "node_modules" / "@scope" / "cli" / "bundle" / "cli.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("// fake\n", encoding="utf-8")
    shim = shim_dir / "fakecli.cmd"
    shim.write_text(
        "@ECHO off\r\n"
        'SET dp0=%~dp0\r\n'
        'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
        '"%dp0%\\node_modules\\@scope\\cli\\bundle\\cli.js" %*\r\n',
        encoding="ascii",
    )
    resolved = resolve_windows_shim(shim)
    assert resolved == [str(shim_dir / "node.exe"), str(entry)]

    plain = shim_dir / "plain.cmd"
    plain.write_text("@echo off\r\necho hi\r\n", encoding="ascii")
    assert resolve_windows_shim(plain) is None


@pytest.mark.skipif(os.name != "nt", reason="cmd quoting only on Windows")
def test_cmd_fallback_keeps_metacharacters_inside_quotes(tmp_path):
    script = tmp_path / "echo_argv.py"
    script.write_text(
        "import json, sys\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "print(json.dumps(sys.argv[1:], ensure_ascii=False))\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / "echo.cmd"
    wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="ascii")
    args = ["Q&A", "a|b", "x>y", "hello world", 'say "hi"', "trail\\"]
    result = run_process([str(wrapper)] + args, timeout=30)
    assert result.timed_out is False
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == args


# ---------------------------------------------------------------------------
# qodercli adapter
# ---------------------------------------------------------------------------


def test_qoder_probe_ready(tmp_path):
    probe = _adapter("qodercli", tmp_path).probe()
    assert probe["ok"] is True
    assert probe["status"] == "READY"
    assert probe["version"] == "1.1.80"
    assert probe["agent"] == "qodercli"
    assert probe["executable"]


def test_qoder_probe_not_installed(tmp_path):
    adapter = QoderCliAdapter(executable="definitely-not-a-real-cli-xyz", home=tmp_path)
    probe = adapter.probe()
    assert probe["ok"] is False
    assert probe["status"] == "BLOCKED_NOT_INSTALLED"


def test_qoder_probe_not_logged_in(tmp_path):
    probe = _adapter("qodercli", tmp_path, scenario="not_logged_in").probe()
    assert probe["ok"] is False
    assert probe["status"] == "BLOCKED_NOT_LOGGED_IN"


def test_qoder_probe_timeout(tmp_path):
    started = time.monotonic()
    probe = _adapter("qodercli", tmp_path, scenario="probe_timeout").probe(timeout=0.6)
    assert probe["ok"] is False
    assert probe["status"] == "BLOCKED_PROBE_TIMEOUT"
    assert time.monotonic() - started < 15


def test_qoder_probe_garbage_output(tmp_path):
    probe = _adapter("qodercli", tmp_path, scenario="probe_garbage").probe()
    assert probe["ok"] is False
    assert probe["status"] == "BLOCKED_PROBE_FAILED"


def test_qoder_list_sessions_parses_output_and_resolves_files(tmp_path):
    adapter = _adapter("qodercli", tmp_path)
    home = tmp_path / "home"
    first = _write_qoder_session(
        home,
        "11111111-1111-1111-1111-111111111111",
        [{"type": "workspace-directories", "directories": [str(tmp_path)]}],
    )
    _write_qoder_session(
        home,
        "22222222-2222-2222-2222-222222222222",
        [{"type": "workspace-directories", "directories": [str(tmp_path)]}],
    )
    sessions = adapter.list_sessions(cwd=tmp_path)
    assert [item["session_id"] for item in sessions] == [
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
    ]
    assert sessions[0]["title"] == "Fix the ledger bug"
    assert sessions[0]["when"] == "2 days ago"
    assert sessions[0]["updated_at"] is not None
    assert sessions[0]["updated_at"] == datetime.fromtimestamp(first.stat().st_mtime).astimezone().isoformat(
        timespec="seconds"
    )
    assert sessions[0]["source"] == "qodercli"
    assert sessions[1]["title"] == "Empty conversation"


def test_qoder_list_sessions_missing_cwd_and_failure(tmp_path):
    adapter = _adapter("qodercli", tmp_path)
    with pytest.raises(AdapterError):
        adapter.list_sessions(cwd=tmp_path / "does-not-exist")
    failing = _adapter("qodercli", tmp_path, scenario="list_fail")
    with pytest.raises(AdapterError) as excinfo:
        failing.list_sessions(cwd=tmp_path)
    assert "list boom" in str(excinfo.value)


def test_qoder_resume_new_session_success_and_argv(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("qodercli", tmp_path, record=record)
    prompt = "记住暗号 QINGJIAO-7319"
    result = adapter.resume(None, prompt, cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    assert result["text"] == f"echo:{prompt}"
    assert result["session_id"] == "33333333-3333-3333-3333-333333333333"
    assert result["exit_code"] == 0
    assert result["credits"] == 0.5
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert recorded["argv"] == ["-p", "--output-format", "json", prompt]
    assert Path(recorded["cwd"]).resolve() == tmp_path.resolve()


def test_qoder_resume_with_session_id_uses_resume_flag(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("qodercli", tmp_path, record=record)
    sid = "55555555-5555-5555-5555-555555555555"
    result = adapter.resume(sid, "暗号是什么？", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    assert result["session_id"] == sid
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert recorded["argv"] == ["-p", "--output-format", "json", "--resume", sid, "暗号是什么？"]


def test_qoder_send_is_synchronous_resume(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("qodercli", tmp_path, record=record)
    sid = "55555555-5555-5555-5555-555555555555"
    result = adapter.send(sid, "hello again", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert "--resume" in recorded["argv"]
    assert recorded["argv"][-1] == "hello again"


def test_qoder_resume_invalid_session_is_failed(tmp_path):
    adapter = _adapter("qodercli", tmp_path, scenario="invalid_session")
    result = adapter.resume("00000000-0000-0000-0000-000000000000", "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert result["exit_code"] == 42
    assert "Error resuming session" in result["error"]
    assert "Skipped invalid MCP server" not in result["error"]


def test_qoder_rejects_unresolvable_session_id_without_spawning(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("qodercli", tmp_path, record=record)
    result = adapter.resume("bad*id", "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert "invalid session id" in result["error"]
    assert not record.exists()


def test_qoder_resume_error_json_is_failed(tmp_path):
    adapter = _adapter("qodercli", tmp_path, scenario="error_json")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert result["error"] == "boom"


def test_qoder_resume_empty_text_is_delivered(tmp_path):
    adapter = _adapter("qodercli", tmp_path, scenario="empty_text")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "DELIVERED"
    assert result["text"] == ""


def test_qoder_resume_garbage_exit_zero_is_unknown(tmp_path):
    adapter = _adapter("qodercli", tmp_path, scenario="garbage")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "UNKNOWN"
    assert "do not auto-retry" in result["error"]


def test_qoder_resume_timeout_is_unknown_and_does_not_wait(tmp_path):
    adapter = _adapter("qodercli", tmp_path, scenario="timeout")
    started = time.monotonic()
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=0.6)
    assert result["receipt"] == "UNKNOWN"
    assert result["exit_code"] is None
    assert "timed out" in result["error"]
    assert time.monotonic() - started < 15


def test_qoder_read_and_observe_session_store(tmp_path):
    adapter = _adapter("qodercli", tmp_path)
    sid = "66666666-6666-6666-6666-666666666666"
    _write_qoder_session(
        tmp_path / "home",
        sid,
        [
            {"type": "user", "message": {"role": "user", "content": "hi"}},
            {
                "type": "assistant",
                "timestamp": "2026-12-18T07:38:23.882Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "first"}]},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-18T07:39:00.000Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "QINGJIAO-7319"}]},
            },
        ],
    )
    read = adapter.read(sid)
    assert read["found"] is True
    assert read["text"] == "QINGJIAO-7319"
    assert read["at"] == "2026-12-18T07:39:00.000Z"
    missing = adapter.read("77777777-7777-7777-7777-777777777777")
    assert missing == {"text": "", "at": None, "found": False}

    observe = adapter.observe(sid)
    assert observe["alive"] is False
    assert observe["state"] == "idle"
    assert observe["evidence"]["session_file"]
    assert adapter.observe("77777777-7777-7777-7777-777777777777")["state"] == "missing"


# ---------------------------------------------------------------------------
# copilot adapter
# ---------------------------------------------------------------------------


def test_copilot_probe_ready(tmp_path):
    probe = _adapter("copilot", tmp_path).probe()
    assert probe["ok"] is True
    assert probe["status"] == "READY"
    assert probe["version"] == "1.0.124-3"
    assert probe["agent"] == "copilot"


def test_copilot_probe_not_installed_and_failures(tmp_path):
    missing = CopilotAdapter(executable="definitely-not-a-real-cli-xyz", home=tmp_path).probe()
    assert missing["status"] == "BLOCKED_NOT_INSTALLED"
    garbage = _adapter("copilot", tmp_path, scenario="probe_garbage").probe()
    assert garbage["status"] == "BLOCKED_PROBE_FAILED"
    timeout = _adapter("copilot", tmp_path, scenario="probe_timeout").probe(timeout=0.6)
    assert timeout["status"] == "BLOCKED_PROBE_TIMEOUT"


def test_copilot_list_sessions_reads_store_and_filters_cwd(tmp_path):
    adapter = _adapter("copilot", tmp_path)
    home = tmp_path / "home"
    cwd_a = tmp_path / "project-a"
    cwd_b = tmp_path / "project-b"
    cwd_a.mkdir()
    cwd_b.mkdir()
    _write_copilot_session(
        home,
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        [
            {"type": "session.start", "data": {"sessionId": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "context": {"cwd": str(cwd_a)}}},
            {"type": "user.message", "data": {"content": "review README\nplease"}},
        ],
    )
    _write_copilot_session(
        home,
        "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        [
            {"type": "session.start", "data": {"sessionId": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "context": {"cwd": str(cwd_b)}}},
            {"type": "user.message", "data": {"content": "other project task"}},
        ],
    )
    filtered = adapter.list_sessions(cwd=cwd_a)
    assert len(filtered) == 1
    assert filtered[0]["session_id"] == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    assert filtered[0]["title"] == "review README please"
    assert filtered[0]["source"] == "copilot.session-state"
    assert filtered[0]["updated_at"]
    assert len(adapter.list_sessions()) == 2


def test_copilot_resume_new_session_parses_jsonl(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("copilot", tmp_path, record=record)
    prompt = "记住暗号 QINGJIAO-7319"
    result = adapter.resume(None, prompt, cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    assert result["text"] == f"echo:{prompt}"
    assert result["session_id"] == "44444444-4444-4444-4444-444444444444"
    assert result["exit_code"] == 0
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert recorded["argv"] == ["-p", prompt, "--allow-tool=read", "--output-format", "json"]


def test_copilot_resume_with_session_id_argv_order(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("copilot", tmp_path, record=record)
    sid = "88888888-8888-8888-8888-888888888888"
    result = adapter.resume(sid, "暗号是什么？", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    assert result["session_id"] == sid
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert recorded["argv"] == [
        "-p", "暗号是什么？", "--resume", sid, "--allow-tool=read", "--output-format", "json"
    ]


def test_copilot_allow_tool_default_and_env_override(tmp_path):
    """Non-interactive -p denies tools without a grant; read is the default."""
    record = tmp_path / "record.json"
    adapter = _adapter("copilot", tmp_path, record=record)
    adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    argv = json.loads(record.read_text(encoding="utf-8"))["argv"]
    assert argv.count("--allow-tool=read") == 1

    # env can widen the grant (comma separated rules, order preserved)
    env_adapter = CopilotAdapter(
        executable=adapter.executable(),
        home=tmp_path / "home",
        env={
            "FAKE_CLI_KIND": "copilot",
            "FAKE_CLI_SCENARIO": "success",
            "FAKE_CLI_RECORD": str(record),
            "AEP_COPILOT_ALLOW_TOOLS": "read, write,shell(git status)",
        },
    )
    env_adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    argv = json.loads(record.read_text(encoding="utf-8"))["argv"]
    assert [a for a in argv if a.startswith("--allow-tool")] == [
        "--allow-tool=read",
        "--allow-tool=write",
        "--allow-tool=shell(git status)",
    ]

    # "none" passes no grant at all (reproduces the deny-all behaviour)
    none_adapter = CopilotAdapter(
        executable=adapter.executable(),
        home=tmp_path / "home",
        env={
            "FAKE_CLI_KIND": "copilot",
            "FAKE_CLI_SCENARIO": "success",
            "FAKE_CLI_RECORD": str(record),
            "AEP_COPILOT_ALLOW_TOOLS": "none",
        },
    )
    none_adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    argv = json.loads(record.read_text(encoding="utf-8"))["argv"]
    assert not [a for a in argv if a.startswith("--allow-tool")]


def test_copilot_resume_error_exit_is_failed(tmp_path):
    adapter = _adapter("copilot", tmp_path, scenario="error_exit")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert "exitCode 1" in result["error"]


def test_copilot_resume_refusal_with_exit_zero_is_failed(tmp_path):
    adapter = _adapter("copilot", tmp_path, scenario="refusal")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert "Authentication required" in result["error"]


def test_copilot_resume_empty_text_is_delivered(tmp_path):
    adapter = _adapter("copilot", tmp_path, scenario="empty_text")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "DELIVERED"


def test_copilot_resume_message_without_result_is_visible(tmp_path):
    adapter = _adapter("copilot", tmp_path, scenario="no_result")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    assert result["text"] == "echo:hi"


def test_copilot_redacted_result_session_id_never_overrides_real_id(tmp_path):
    adapter = _adapter("copilot", tmp_path, scenario="redacted_result")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    assert result["session_id"] == "44444444-4444-4444-4444-444444444444"
    assert "*" not in result["session_id"]


def test_copilot_rejects_unresolvable_session_id_without_spawning(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("copilot", tmp_path, record=record)
    redacted = "4444444******4-4444-4444-4444-444444444444"
    result = adapter.resume(redacted, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert "invalid session id" in result["error"]
    assert not record.exists()


def test_copilot_resume_restores_redacted_text_from_session_store(tmp_path):
    adapter = _adapter("copilot", tmp_path, scenario="redacted_text")
    sid = "44444444-4444-4444-4444-444444444444"
    _write_copilot_session(
        tmp_path / "home",
        sid,
        [{"type": "assistant.message", "data": {"content": "secret QINGJIAO-7319 done"}}],
    )
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    assert result["text"] == "secret QINGJIAO-7319 done"


def test_copilot_resume_keeps_stream_text_when_store_does_not_match(tmp_path):
    adapter = _adapter("copilot", tmp_path, scenario="redacted_text")
    sid = "44444444-4444-4444-4444-444444444444"
    _write_copilot_session(
        tmp_path / "home",
        sid,
        [{"type": "assistant.message", "data": {"content": "an older answer"}}],
    )
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["text"] == "secret QINGJIAO-73******9 done"


def test_copilot_resume_garbage_and_timeout(tmp_path):
    garbage = _adapter("copilot", tmp_path, scenario="garbage").resume(None, "hi", cwd=tmp_path, timeout=30)
    assert garbage["receipt"] == "UNKNOWN"
    started = time.monotonic()
    timed = _adapter("copilot", tmp_path, scenario="timeout").resume(None, "hi", cwd=tmp_path, timeout=0.6)
    assert timed["receipt"] == "UNKNOWN"
    assert "timed out" in timed["error"]
    assert time.monotonic() - started < 15


def test_copilot_read_and_observe(tmp_path):
    adapter = _adapter("copilot", tmp_path)
    sid = "99999999-9999-9999-9999-999999999999"
    _write_copilot_session(
        tmp_path / "home",
        sid,
        [
            {"type": "session.start", "data": {"sessionId": sid, "context": {"cwd": str(tmp_path)}}},
            {"type": "assistant.message", "timestamp": "2026-12-18T07:40:00.000Z", "data": {"content": "first"}},
            {"type": "assistant.message", "timestamp": "2026-12-18T07:41:00.000Z", "data": {"content": "QINGJIAO-7319"}},
        ],
    )
    read = adapter.read(sid)
    assert read["found"] is True
    assert read["text"] == "QINGJIAO-7319"
    assert read["at"] == "2026-12-18T07:41:00.000Z"
    assert adapter.read("00000000-0000-0000-0000-000000000000")["found"] is False

    observe = adapter.observe(sid)
    assert observe["alive"] is False
    assert observe["state"] == "idle"
    assert adapter.observe("00000000-0000-0000-0000-000000000000")["state"] == "missing"


# ---------------------------------------------------------------------------
# gemini adapter
# ---------------------------------------------------------------------------


def test_gemini_probe_ready(tmp_path):
    probe = _adapter("gemini", tmp_path).probe()
    assert probe["ok"] is True
    assert probe["status"] == "READY"
    assert probe["version"] == "0.74.1"
    assert probe["agent"] == "gemini"


def test_gemini_probe_not_installed_and_failures(tmp_path):
    missing = GeminiAdapter(executable="definitely-not-a-real-cli-xyz", home=tmp_path).probe()
    assert missing["status"] == "BLOCKED_NOT_INSTALLED"
    garbage = _adapter("gemini", tmp_path, scenario="probe_garbage").probe()
    assert garbage["status"] == "BLOCKED_PROBE_FAILED"
    timeout = _adapter("gemini", tmp_path, scenario="probe_timeout").probe(timeout=0.6)
    assert timeout["status"] == "BLOCKED_PROBE_TIMEOUT"


def test_gemini_list_sessions_parses_output_and_resolves_files(tmp_path):
    adapter = _adapter("gemini", tmp_path)
    home = tmp_path / "home"
    first = _write_gemini_session(
        home,
        "11111111-1111-1111-1111-111111111111",
        [{"sessionId": "11111111-1111-1111-1111-111111111111", "projectHash": "abc", "kind": "main"}],
    )
    _write_gemini_session(
        home,
        "22222222-2222-2222-2222-222222222222",
        [{"sessionId": "22222222-2222-2222-2222-222222222222", "projectHash": "abc", "kind": "main"}],
    )
    sessions = adapter.list_sessions(cwd=tmp_path)
    assert [item["session_id"] for item in sessions] == [
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
    ]
    assert sessions[0]["title"] == "Fix the ledger bug"
    assert sessions[0]["when"] == "2 days ago"
    assert sessions[0]["current"] is False
    assert sessions[0]["updated_at"] == datetime.fromtimestamp(first.stat().st_mtime).astimezone().isoformat(
        timespec="seconds"
    )
    assert sessions[0]["source"] == "gemini"
    assert sessions[1]["title"] == "Empty conversation"
    assert sessions[1]["when"] == "17 days ago"
    assert sessions[1]["current"] is True


def test_gemini_list_sessions_missing_cwd_empty_and_failure(tmp_path):
    adapter = _adapter("gemini", tmp_path)
    with pytest.raises(AdapterError):
        adapter.list_sessions(cwd=tmp_path / "does-not-exist")
    assert _adapter("gemini", tmp_path, scenario="list_empty").list_sessions(cwd=tmp_path) == []
    failing = _adapter("gemini", tmp_path, scenario="list_fail")
    with pytest.raises(AdapterError) as excinfo:
        failing.list_sessions(cwd=tmp_path)
    assert "list boom" in str(excinfo.value)


def test_gemini_resume_new_session_success_and_argv(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("gemini", tmp_path, record=record)
    prompt = "记住暗号 QINGJIAO-7319"
    result = adapter.resume(None, prompt, cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    assert result["text"] == f"echo:{prompt}"
    assert result["session_id"] == "33333333-3333-3333-3333-333333333333"
    assert result["exit_code"] == 0
    assert result["tokens"] == 123
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert recorded["argv"] == ["-p", prompt, "--output-format", "json", "--skip-trust"]
    assert Path(recorded["cwd"]).resolve() == tmp_path.resolve()


def test_gemini_resume_with_session_id_argv_order(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("gemini", tmp_path, record=record)
    sid = "55555555-5555-5555-5555-555555555555"
    result = adapter.resume(sid, "暗号是什么？", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    assert result["session_id"] == sid
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert recorded["argv"] == [
        "-p", "暗号是什么？", "--output-format", "json", "--skip-trust", "--resume", sid
    ]


def test_gemini_model_flag_from_env(tmp_path):
    record = tmp_path / "record.json"
    exe = _make_fake_cli(tmp_path, "gemini")
    adapter = GeminiAdapter(
        executable=exe,
        home=tmp_path / "home",
        env={
            "FAKE_CLI_KIND": "gemini",
            "FAKE_CLI_SCENARIO": "success",
            "FAKE_CLI_RECORD": str(record),
            "AEP_GEMINI_MODEL": "gemini-2.5-flash",
        },
    )
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    argv = json.loads(record.read_text(encoding="utf-8"))["argv"]
    assert argv == ["-p", "hi", "--output-format", "json", "--skip-trust", "--model", "gemini-2.5-flash"]


def test_gemini_send_is_synchronous_resume(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("gemini", tmp_path, record=record)
    sid = "55555555-5555-5555-5555-555555555555"
    result = adapter.send(sid, "hello again", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "VISIBLE"
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert "--resume" in recorded["argv"]
    assert recorded["argv"][recorded["argv"].index("-p") + 1] == "hello again"


def test_gemini_resume_infers_cwd_from_projects_registry(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("gemini", tmp_path, record=record)
    home = tmp_path / "home"
    project_dir = tmp_path / "project-a"
    project_dir.mkdir()
    sid = "88888888-8888-8888-8888-888888888888"
    _write_gemini_session(
        home,
        sid,
        [{"sessionId": sid, "projectHash": "x", "kind": "main"}],
        slug="project-a",
    )
    (home / ".gemini" / "projects.json").write_text(
        json.dumps({"projects": {str(project_dir): "project-a"}}), encoding="utf-8"
    )
    result = adapter.resume(sid, "hi", timeout=30)
    assert result["receipt"] == "VISIBLE"
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert Path(recorded["cwd"]).resolve() == project_dir.resolve()


def test_gemini_resume_invalid_session_is_failed_and_noise_filtered(tmp_path):
    adapter = _adapter("gemini", tmp_path, scenario="invalid_session")
    result = adapter.resume("00000000-0000-0000-0000-000000000000", "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert result["exit_code"] == 42
    assert "Error resuming session" in result["error"]
    assert "256-color" not in result["error"]


def test_gemini_rejects_unresolvable_session_id_without_spawning(tmp_path):
    record = tmp_path / "record.json"
    adapter = _adapter("gemini", tmp_path, record=record)
    result = adapter.resume("bad*id", "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert "invalid session id" in result["error"]
    assert not record.exists()


def test_gemini_resume_error_json_is_failed(tmp_path):
    adapter = _adapter("gemini", tmp_path, scenario="error_json")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert result["error"] == "boom"


def test_gemini_resume_empty_text_is_delivered(tmp_path):
    adapter = _adapter("gemini", tmp_path, scenario="empty_text")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "DELIVERED"
    assert result["text"] == ""


def test_gemini_resume_garbage_exit_zero_is_unknown(tmp_path):
    adapter = _adapter("gemini", tmp_path, scenario="garbage")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "UNKNOWN"
    assert "do not auto-retry" in result["error"]


def test_gemini_resume_timeout_is_unknown_and_does_not_wait(tmp_path):
    adapter = _adapter("gemini", tmp_path, scenario="timeout")
    started = time.monotonic()
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=0.6)
    assert result["receipt"] == "UNKNOWN"
    assert result["exit_code"] is None
    assert "timed out" in result["error"]
    assert time.monotonic() - started < 15


def test_gemini_resume_api_error_text_is_failed(tmp_path):
    adapter = _adapter("gemini", tmp_path, scenario="refusal")
    result = adapter.resume(None, "hi", cwd=tmp_path, timeout=30)
    assert result["receipt"] == "FAILED"
    assert "Error when talking to Gemini API" in result["error"]
    assert "MCP issues" not in result["error"]


def test_gemini_read_and_observe_session_store(tmp_path):
    adapter = _adapter("gemini", tmp_path)
    sid = "66666666-6666-6666-6666-666666666666"
    _write_gemini_session(
        tmp_path / "home",
        sid,
        [
            {"sessionId": sid, "projectHash": "abc", "kind": "main"},
            {"id": "m1", "type": "user", "content": [{"text": "hi"}]},
            {"id": "m2", "type": "gemini", "timestamp": "2026-12-18T07:38:23.882Z", "content": "first"},
            {
                "$patch": {
                    "updates": [
                        {
                            "id": "m2",
                            "content": [
                                {"text": "thinking about the code word", "thought": True},
                                {"text": "QINGJIAO-7319"},
                            ],
                        }
                    ]
                }
            },
            {"id": "m3", "type": "user", "content": [{"text": "dropped by rewind"}]},
            {"$rewindTo": "m2"},
        ],
    )
    read = adapter.read(sid)
    assert read["found"] is True
    assert read["text"] == "QINGJIAO-7319"
    assert read["at"] == "2026-12-18T07:38:23.882Z"
    missing = adapter.read("77777777-7777-7777-7777-777777777777")
    assert missing == {"text": "", "at": None, "found": False}

    observe = adapter.observe(sid)
    assert observe["alive"] is False
    assert observe["state"] == "idle"
    assert observe["evidence"]["session_file"]
    assert adapter.observe("77777777-7777-7777-7777-777777777777")["state"] == "missing"


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_registry_names_and_unknown_adapter(tmp_path):
    assert adapter_names() == ["copilot", "gemini", "qodercli"]
    assert isinstance(get_adapter("qodercli", executable="x"), QoderCliAdapter)
    assert isinstance(get_adapter("Copilot", executable="x"), CopilotAdapter)
    assert isinstance(get_adapter("gemini", executable="x"), GeminiAdapter)
    with pytest.raises(AdapterError):
        get_adapter("no-such-agent")


# ---------------------------------------------------------------------------
# Live marker round-trip (opt-in: spends real vendor credits)
# ---------------------------------------------------------------------------

LIVE = os.environ.get("AEP_LIVE_CLI_TESTS") == "1"


@pytest.mark.skipif(not LIVE, reason="set AEP_LIVE_CLI_TESTS=1 to spend real CLI credits")
def test_live_qodercli_marker_roundtrip(tmp_path):
    adapter = QoderCliAdapter()
    probe = adapter.probe()
    assert probe["ok"], probe
    marker = "QINGJIAO-7319"
    first = adapter.resume(None, f"记住暗号 {marker}，只回复：OK", cwd=tmp_path, timeout=180)
    assert first["receipt"] == "VISIBLE", first
    session_id = first["session_id"]
    assert session_id
    second = adapter.resume(session_id, "暗号是什么？只回复暗号本身", cwd=tmp_path, timeout=180)
    assert second["receipt"] == "VISIBLE", second
    assert marker in second["text"], second["text"]


@pytest.mark.skipif(not LIVE, reason="set AEP_LIVE_CLI_TESTS=1 to spend real CLI credits")
def test_live_copilot_marker_roundtrip(tmp_path):
    adapter = CopilotAdapter()
    probe = adapter.probe()
    assert probe["ok"], probe
    marker = "QINGJIAO-7319"
    first = adapter.resume(None, f"记住暗号 {marker}，只回复：OK", cwd=tmp_path, timeout=180)
    assert first["receipt"] == "VISIBLE", first
    session_id = first["session_id"]
    assert session_id
    second = adapter.resume(session_id, "暗号是什么？只回复暗号本身", cwd=tmp_path, timeout=180)
    assert second["receipt"] == "VISIBLE", second
    assert marker in second["text"], second["text"]


@pytest.mark.skipif(not LIVE, reason="set AEP_LIVE_CLI_TESTS=1 to spend real CLI credits")
def test_live_gemini_marker_roundtrip(tmp_path):
    # The default ``auto`` model returns HTTP 503 far more often than
    # gemini-2.5-flash on this host; override with AEP_GEMINI_MODEL if needed.
    adapter = GeminiAdapter(model=os.environ.get("AEP_GEMINI_MODEL", "gemini-2.5-flash"))
    probe = adapter.probe()
    assert probe["ok"], probe
    marker = "QINGJIAO-7319"
    first = adapter.resume(None, f"记住暗号 {marker}，只回复：OK", cwd=tmp_path, timeout=180)
    assert first["receipt"] == "VISIBLE", first
    session_id = first["session_id"]
    assert session_id
    second = adapter.resume(session_id, "暗号是什么？只回复暗号本身", cwd=tmp_path, timeout=180)
    assert second["receipt"] == "VISIBLE", second
    assert marker in second["text"], second["text"]
    stored = adapter.read(session_id)
    assert stored["found"] is True
    assert marker in stored["text"], stored
