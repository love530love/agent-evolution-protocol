"""Read-only Argus MCP bridge: optional telemetry over a public process boundary.

Argus is AGPL-3.0-or-later and AEP is Apache-2.0.  This module therefore never
links, imports, copies or bundles Argus code or binaries: it only starts the
user-installed ``argus.exe --mcp`` as an independent child and speaks standard
MCP JSON-RPC 2.0 over its stdin/stdout (one message per line).  The internal
named pipe used by that bridge is deliberately never touched.

Everything here is strictly read-only.  Only the documented read-only Argus
tools are allowed, and no method kills, suspends or reconfigures a *monitored*
process.  The child process launched by this module is contained in an AEP Job
Object (or its own POSIX process group) and stopped through that exact handle on
exit; that cleanup of our own bridge handle is the only use of process
termination, and it never sees a monitored PID.

Unavailability is a fact, not an empty answer: when Argus is not installed,
not running, has AI access off, is busy, or answers with a missing field, the
returned payload carries an explicit status / ``null`` + ``reason`` and never
fabricates ``0`` or ``[]``.  Process naming is never used as attribution.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
import queue
import random
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

SCHEMA = "aep-argus-bridge-v1"
SOURCE = "argus-mcp"
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
CLIENT_NAME = "aep-argus-bridge"

#: Argus's internal pipe caps a single request at 64 KiB and a reply at 1 MiB.
MAX_REQUEST_BYTES = 64 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_STDERR_CHARS = 4096

DEFAULT_TIMEOUT = 3.0
DEFAULT_TTL = 1.5
MAX_BUSY_ATTEMPTS = 3
BUSY_BACKOFF = (0.5, 1.0)
STALE_AFTER_SECONDS = 30.0

# Status codes.  These are the single vocabulary exposed by this module.
OK = "OK"
NOT_INSTALLED = "NOT_INSTALLED"
ARGUS_NOT_RUNNING = "ARGUS_NOT_RUNNING"
AI_ACCESS_OFF = "AI_ACCESS_OFF"
BUSY = "BUSY"
NO_SAMPLE_YET = "NO_SAMPLE_YET"
ACCESS_DENIED_USER_OR_SANDBOX = "ACCESS_DENIED_USER_OR_SANDBOX"
VERSION_MISMATCH = "VERSION_MISMATCH"
NOT_FOUND = "NOT_FOUND"
UNAVAILABLE = "UNAVAILABLE"
TIMEOUT = "TIMEOUT"
PROTOCOL_ERROR = "PROTOCOL_ERROR"
MALFORMED_ANSWER = "MALFORMED_ANSWER"

TRANSPORT_ERRORS = frozenset({TIMEOUT, PROTOCOL_ERROR, MALFORMED_ANSWER})

#: The documented read-only MCP surface.  An allowlist keeps a future or
#: spoofed bridge from slipping a mutating tool into this client.
READ_ONLY_TOOLS = frozenset({
    "get_overview", "list_processes", "get_process",
    "list_history_metrics", "get_history_series", "find_history_events",
    "get_history_processes", "get_process_history", "get_history_moment",
    "list_services", "list_startup_items",
})
CACHEABLE_TOOLS = frozenset({"get_overview", "get_process"})


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def map_error_text(text: str) -> str:
    """Map an Argus ``isError=true`` sentence to an explicit status code.

    The sentences are the public ones documented by Argus's AI-access guide;
    matching is on stable substrings so a trailing hint or locale note does not
    turn a known condition into an opaque failure.
    """
    value = str(text or "").lower()
    if "argus is not running" in value:
        return ARGUS_NOT_RUNNING
    if "ai access is turned off" in value:
        return AI_ACCESS_OFF
    if "busy answering another request" in value:
        return BUSY
    if "has not taken its first sample yet" in value:
        return NO_SAMPLE_YET
    if ("same windows user" in value or "not sandboxed" in value
            or "sandbox" in value or "integrity level" in value):
        return ACCESS_DENIED_USER_OR_SANDBOX
    if ("answered in a form this program cannot read" in value
            or "different versions" in value or "being updated" in value):
        return VERSION_MISMATCH
    if ("no process with pid" in value or "not found" in value
            or "no such process" in value or "does not exist" in value):
        return NOT_FOUND
    return UNAVAILABLE


def discover_exe(explicit: str | Path | None = None) -> str | None:
    """Find ``argus.exe`` without assuming it is installed.

    Priority: explicit argument / ``AEP_ARGUS_EXE`` -> ``%ProgramFiles%`` ->
    ``%LOCALAPPDATA%\\Programs\\Argus`` -> ``PATH``.  An explicit setting that
    does not resolve is reported as missing rather than silently falling back
    to another installation.
    """
    given = explicit if explicit is not None else os.environ.get("AEP_ARGUS_EXE")
    if given is not None and str(given).strip():
        raw = str(given).strip()
        candidate = Path(raw)
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(raw)
        return found if found and Path(found).is_file() else None
    program_files = os.environ.get("ProgramFiles") or r"C:\Program Files"
    local = os.environ.get("LOCALAPPDATA")
    candidates = [
        Path(program_files) / "Argus" / "argus.exe",
        *( [Path(local) / "Programs" / "Argus" / "argus.exe"] if local else [] ),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which("argus.exe")


def default_command(exe: str) -> list[str]:
    """The public Argus entrypoint.  No flags other than ``--mcp``."""
    return [exe, "--mcp"]


def _stamp() -> str:
    return utc_now()


def _freshness(age: Any) -> str:
    if not isinstance(age, (int, float)) or isinstance(age, bool) or age < 0:
        return "UNKNOWN"
    return "STALE" if age > STALE_AFTER_SECONDS else "OK"


class _Reader(threading.Thread):
    """Drain stdout line by line into a queue; never let the pipe block."""

    def __init__(self, stream, sink: Callable[[tuple[str, Any]], None]):
        super().__init__(daemon=True, name="argus-mcp-reader")
        self._stream, self._sink = stream, sink

    def run(self) -> None:
        try:
            while True:
                line = self._stream.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                self._sink(("line", line))
                if len(line) > MAX_LINE_BYTES or not line.endswith(b"\n"):
                    break
        except (OSError, ValueError):
            pass
        finally:
            self._sink(("eof", None))


class _Drain(threading.Thread):
    """Drain stderr into a bounded string for diagnostics."""

    def __init__(self, stream, sink: Callable[[str], None]):
        super().__init__(daemon=True, name="argus-mcp-stderr")
        self._stream, self._sink = stream, sink

    def run(self) -> None:
        chunks: list[str] = []
        total = 0
        try:
            while True:
                chunk = self._stream.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes) else chunk
                remaining = MAX_STDERR_CHARS - total
                if remaining > 0:
                    chunks.append(text[:remaining])
                    total += len(text[:remaining])
        except (OSError, ValueError):
            pass
        finally:
            self._sink("".join(chunks))


class _McpSession:
    """One ``argus.exe --mcp`` child, contained and cleaned up by exact handle."""

    def __init__(self, exe: str, timeout: float,
                 command_factory: Callable[[str], list[str]] = default_command):
        self.exe = exe
        self.timeout = timeout
        self.command = command_factory(exe)
        self.protocol_version: str | None = None
        self.server_info: dict = {}
        self.tools: list[dict] = []
        self.ready = False
        self._next_id = 1
        self._queue: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self._stderr = ""
        self._process: subprocess.Popen | None = None
        self._job = None
        self._reader: _Reader | None = None
        self._drain: _Drain | None = None
        self._start()

    def _start(self) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self._process = subprocess.Popen(
            self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0, shell=False,
            creationflags=flags, start_new_session=(os.name != "nt"),
        )
        if os.name == "nt":
            try:
                from . import windows_job
                job = windows_job.Job.create(f"AEPProbe-{uuid4().hex}")
                job.assign_process(self._process.pid)
                self._job = job
            except (OSError, ValueError):
                self._job = None
        self._reader = _Reader(self._process.stdout, self._queue.put)
        self._drain = _Drain(self._process.stderr, self._capture_stderr)
        self._reader.start()
        self._drain.start()

    def _capture_stderr(self, text: str) -> None:
        self._stderr = text

    def stderr_text(self) -> str:
        return self._stderr.strip()

    def alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _write(self, message: dict) -> tuple[bool, str]:
        try:
            raw = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(raw) > MAX_REQUEST_BYTES:
                return False, "request exceeds 64 KiB"
            assert self._process is not None and self._process.stdin is not None
            self._process.stdin.write(raw + b"\n")
            self._process.stdin.flush()
            return True, ""
        except (OSError, ValueError) as exc:
            return False, f"cannot write to argus bridge: {exc}"

    def notify(self, method: str, params: dict | None = None) -> None:
        message: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._write(message)

    def request(self, method: str, params: dict | None = None) -> tuple[dict | None, str, str]:
        """Return ``(result, status, reason)`` for one JSON-RPC request."""
        if not self.alive():
            return None, PROTOCOL_ERROR, f"argus bridge exited: {self.stderr_text() or 'no stderr'}"
        request_id = self._next_id
        self._next_id += 1
        message: dict = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        ok, reason = self._write(message)
        if not ok:
            return None, PROTOCOL_ERROR, reason
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, TIMEOUT, f"timed out after {self.timeout:.1f}s waiting for {method}"
            try:
                kind, payload = self._queue.get(timeout=remaining)
            except queue.Empty:
                return None, TIMEOUT, f"timed out after {self.timeout:.1f}s waiting for {method}"
            if kind == "eof":
                return None, PROTOCOL_ERROR, (
                    f"argus bridge closed stdout: {self.stderr_text() or 'unexpected EOF'}")
            if len(payload) > MAX_LINE_BYTES:
                return None, MALFORMED_ANSWER, "reply exceeds the 1 MiB limit"
            try:
                response = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                return None, MALFORMED_ANSWER, f"reply is not valid JSON: {exc}"
            if not isinstance(response, dict):
                return None, MALFORMED_ANSWER, "reply is not a JSON-RPC object"
            if response.get("id") != request_id:
                # A stray notification or a late response: keep waiting within
                # the same overall deadline, never start a second outstanding call.
                continue
            if "error" in response:
                error = response["error"]
                err_text = str(error.get("message") or "") if isinstance(error, dict) else str(error)
                # Argus reports its own availability as isError=true in a tool
                # result; a JSON-RPC error envelope is always a protocol error.
                return None, PROTOCOL_ERROR, (err_text or "JSON-RPC error")
            result = response.get("result")
            if not isinstance(result, dict):
                return None, PROTOCOL_ERROR, f"invalid result object for {method}"
            return result, OK, ""

    def close(self) -> None:
        """Stop the child tree, join the reader, then close the pipes.

        Only the exact child handle created by this session is involved: on
        Windows a Job Object with ``KILL_ON_JOB_CLOSE``; on POSIX its own
        process group.  No monitored process is ever addressed here.
        """
        process, self._process = self._process, None
        job, self._job = self._job, None
        if process is not None:
            if job is not None:
                try:
                    job.terminate()
                except OSError:
                    pass
            elif os.name != "nt":
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    pass
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                process.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if job is not None:
            try:
                job.close()
            except OSError:
                pass
        reader, self._reader = self._reader, None
        drain, self._drain = self._drain, None
        if reader is not None:
            reader.join(2.0)
        if drain is not None:
            drain.join(2.0)
        if process is not None:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass


class ArgusBridge:
    """Single-flight, cached, strictly read-only client for ``argus.exe --mcp``."""

    def __init__(self, *, exe: str | Path | None = None, timeout: float = DEFAULT_TIMEOUT,
                 ttl: float = DEFAULT_TTL, max_busy_attempts: int = MAX_BUSY_ATTEMPTS,
                 sleep: Callable[[float], None] = time.sleep,
                 command_factory: Callable[[str], list[str]] | None = None):
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 10:
            raise ValueError("timeout must be within (0, 10] seconds")
        if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl < 0:
            raise ValueError("ttl must be non-negative")
        self.exe = discover_exe(exe)
        self.timeout = float(timeout)
        self.ttl = float(ttl)
        self.max_busy_attempts = max(1, int(max_busy_attempts))
        self._sleep = sleep
        self._command_factory = command_factory or default_command
        self._lock = threading.RLock()
        self._session: _McpSession | None = None
        self._cache: dict[tuple[str, str], tuple[float, dict]] = {}

    def __enter__(self) -> "ArgusBridge":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            session, self._session = self._session, None
            self._cache.clear()
            if session is not None:
                session.close()

    def _reset_session(self) -> None:
        session, self._session = self._session, None
        self._cache.clear()
        if session is not None:
            session.close()

    def _ensure_ready(self) -> tuple[str, str]:
        """Open a session and complete initialize -> initialized -> tools/list."""
        if self.exe is None:
            return NOT_INSTALLED, "argus.exe not found (AEP_ARGUS_EXE / Program Files / LOCALAPPDATA / PATH)"
        if self._session is not None and self._session.ready and self._session.alive():
            return OK, ""
        self._reset_session()
        try:
            session = _McpSession(self.exe, self.timeout, self._command_factory)
        except (OSError, ValueError) as exc:
            return UNAVAILABLE, f"cannot start argus bridge: {exc}"
        self._session = session
        result, status, reason = session.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": CLIENT_NAME, "version": "1"},
        })
        if status != OK:
            self._reset_session()
            return status, reason
        negotiated = result.get("protocolVersion")
        if not isinstance(negotiated, str) or negotiated not in SUPPORTED_PROTOCOL_VERSIONS:
            self._reset_session()
            return VERSION_MISMATCH, f"unsupported MCP protocolVersion: {negotiated!r}"
        session.protocol_version = negotiated
        info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
        session.server_info = info
        session.notify("notifications/initialized", {})
        tools_result, status, reason = session.request("tools/list", {})
        if status != OK:
            self._reset_session()
            return status, reason
        tools = tools_result.get("tools")
        session.tools = [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []
        session.ready = True
        return OK, ""

    def _envelope(self, *, tool: str, arguments: dict, status: str, reason: str | None = None,
                  data: dict | None = None, attempts: int = 1, cached: bool = False) -> dict:
        session = self._session
        version = session.server_info.get("version") if session is not None else None
        protocol = session.protocol_version if session is not None else None
        sampled_at = data.get("sampledAt") if data is not None else None
        age = data.get("sampleAgeSeconds") if data is not None else None
        out: dict = dict(data) if data is not None else {"data": None}
        out.update({
            "schema": SCHEMA,
            "source": SOURCE,
            "tool": tool,
            "arguments": dict(arguments),
            "status": status,
            "argusVersion": version,
            "protocolVersion": protocol,
            "sampledAt": sampled_at,
            "sampleAgeSeconds": age,
            "queriedAt": _stamp(),
            "freshness": _freshness(age),
            "cached": cached,
            "attempts": attempts,
        })
        if reason:
            out["reason"] = reason
        return out

    def _reject(self, tool: str, arguments: dict, status: str, reason: str,
                attempts: int = 1) -> dict:
        return self._envelope(tool=tool, arguments=arguments, status=status,
                              reason=reason, attempts=attempts)

    def tools_list(self) -> dict:
        """Return the negotiated tool catalogue (name + annotations)."""
        with self._lock:
            status, reason = self._ensure_ready()
            if status != OK:
                return self._reject("tools/list", {}, status, reason)
            session = self._session
            assert session is not None
            tools = [{"name": t.get("name"), "annotations": t.get("annotations", {})}
                     for t in session.tools]
            return self._envelope(tool="tools/list", arguments={}, status=OK,
                                  data={"tools": tools})

    def call(self, tool: str, arguments: dict | None = None) -> dict:
        """Call one read-only Argus tool; never fabricate a value on failure."""
        args = dict(arguments or {})
        with self._lock:
            if tool not in READ_ONLY_TOOLS:
                return self._reject(tool, args, PROTOCOL_ERROR,
                                    f"tool {tool!r} is not in the read-only allowlist")
            if tool == "get_history_series":
                keys = args.get("keys")
                points = args.get("points")
                if isinstance(keys, list) and len(keys) > 8:
                    return self._reject(tool, args, PROTOCOL_ERROR,
                                        "get_history_series accepts at most 8 keys")
                if isinstance(points, int) and points > 200:
                    return self._reject(tool, args, PROTOCOL_ERROR,
                                        "get_history_series accepts at most 200 points")
            status, reason = self._ensure_ready()
            if status != OK:
                return self._reject(tool, args, status, reason)
            session = self._session
            if session is not None:
                for entry in session.tools:
                    if entry.get("name") == tool:
                        annotations = entry.get("annotations") or {}
                        if isinstance(annotations, dict) and annotations.get("readOnlyHint") is False:
                            return self._reject(tool, args, PROTOCOL_ERROR,
                                                "tool is not annotated readOnlyHint=true")
                        break
            key = (tool, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str))
            if tool in CACHEABLE_TOOLS and self.ttl > 0:
                cached = self._cache.get(key)
                if cached is not None and cached[0] > time.monotonic():
                    result = dict(cached[1])
                    result["cached"] = True
                    result["attempts"] = 0
                    return result
                if cached is not None:
                    self._cache.pop(key, None)
            for attempt in range(1, self.max_busy_attempts + 1):
                status, reason = self._ensure_ready()
                if status != OK:
                    return self._reject(tool, args, status, reason, attempts=attempt)
                session = self._session
                assert session is not None
                result, status, reason = session.request("tools/call", {
                    "name": tool, "arguments": args,
                })
                if status == OK:
                    parsed, status, reason = self._parse_tool_result(result)
                else:
                    parsed = None
                if status == BUSY and attempt < self.max_busy_attempts:
                    delay = BUSY_BACKOFF[min(attempt - 1, len(BUSY_BACKOFF) - 1)]
                    delay += random.uniform(0.0, 0.05)
                    self._sleep(delay)
                    continue
                if status in TRANSPORT_ERRORS:
                    self._reset_session()
                envelope = self._envelope(tool=tool, arguments=args, status=status,
                                          reason=reason, data=parsed, attempts=attempt)
                if status == OK and tool in CACHEABLE_TOOLS and self.ttl > 0:
                    self._cache[key] = (time.monotonic() + self.ttl, envelope)
                return envelope
            return self._reject(tool, args, BUSY, "BUSY persists after bounded retries",
                                attempts=self.max_busy_attempts)

    @staticmethod
    def _parse_tool_result(result: dict) -> tuple[dict | None, str, str]:
        content = result.get("content")
        is_error = bool(result.get("isError"))
        if not isinstance(content, list):
            return None, MALFORMED_ANSWER, "tools/call omitted content"
        text = "\n".join(
            item["text"] for item in content
            if isinstance(item, dict) and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        )
        if is_error:
            status = map_error_text(text)
            return None, status, text or "isError=true with no text"
        if not text.strip():
            return None, MALFORMED_ANSWER, "tools/call returned empty text"
        try:
            payload = json.loads(text)
        except ValueError as exc:
            return None, MALFORMED_ANSWER, f"tool answer is not JSON: {exc}"
        if not isinstance(payload, dict):
            return None, MALFORMED_ANSWER, "tool answer is not a JSON object"
        return payload, OK, ""

    def get_overview(self) -> dict:
        return self.call("get_overview")

    def get_process(self, pid: int) -> dict:
        return self.call("get_process", {"pid": int(pid)})

    def list_processes(self, **kwargs: Any) -> dict:
        return self.call("list_processes", kwargs)

    def probe(self) -> dict:
        """One read-only health check: initialize, tools/list, get_overview."""
        with self._lock:
            status, reason = self._ensure_ready()
            session = self._session
            version = session.server_info.get("version") if session is not None else None
            protocol = session.protocol_version if session is not None else None
            tools = [t.get("name") for t in session.tools if isinstance(t, dict)] if status == OK and session else []
            annotations = {
                t.get("name"): t.get("annotations", {})
                for t in session.tools if isinstance(t, dict) and t.get("name")
            } if status == OK and session else {}
            overview = self.get_overview() if status == OK else self._reject(
                "get_overview", {}, status, reason)
            overall_status = overview["status"]
            overall_reason = overview.get("reason")
            return {
                "schema": SCHEMA,
                "source": SOURCE,
                "status": overall_status,
                "reason": overall_reason,
                "exe": self.exe,
                "argusVersion": version,
                "protocolVersion": protocol,
                "tools": tools,
                "toolAnnotations": annotations,
                "overview": overview,
                "queriedAt": _stamp(),
            }


_DEFAULT_BRIDGE: ArgusBridge | None = None
_DEFAULT_LOCK = threading.Lock()


def default_bridge() -> ArgusBridge:
    """Process-wide single-flight bridge shared by CLI and graph snapshots."""
    global _DEFAULT_BRIDGE
    with _DEFAULT_LOCK:
        if _DEFAULT_BRIDGE is None:
            _DEFAULT_BRIDGE = ArgusBridge()
        return _DEFAULT_BRIDGE


def probe(*, exe: str | Path | None = None) -> dict:
    if exe is None:
        return default_bridge().probe()
    with ArgusBridge(exe=exe) as bridge:
        return bridge.probe()


def call(tool: str, arguments: dict | None = None, *, exe: str | Path | None = None) -> dict:
    if exe is None:
        return default_bridge().call(tool, arguments)
    with ArgusBridge(exe=exe) as bridge:
        return bridge.call(tool, arguments)
