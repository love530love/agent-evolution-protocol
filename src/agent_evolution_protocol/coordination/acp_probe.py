"""Ask a program whether it speaks ACP -- and refuse to assume the answer.

Every dispatch channel AEP has today goes through a window: UIA to type, OCR to
read back.  That works, and it is also the reason a locked screen, a minimised
window or a higher integrity level can stop the whole system.  ACP is the way
out of that: JSON-RPC over the child's stdin/stdout, no window, no focus, no
OCR.  Whether any given agent actually implements it is an empirical question,
so this module only answers the question and never acts on the answer.

**What a successful probe proves, and what it does not**

``READY`` means: the program started, answered ``initialize`` with a matching
protocol version, and answered ``session/new`` with a session id.  It does
**not** mean a message was delivered.  A session that was created and then
abandoned is a handshake, not a conversation, and this module never sends
``session/prompt`` -- sending one would be an external action taken on the
strength of a probe, which is exactly the mistake ``delivery_preflight``
exists to prevent.

**Wire format**

Messages are UTF-8 JSON, one object per line, no embedded newlines (ACP v1
stdio transport).  The probe reads on a thread rather than with ``select``
because Windows pipes are not selectable, and it answers agent-to-client
requests instead of stalling: a client that ignores ``session/request_permission``
looks identical to a hung agent from the other side.

**Why the child is not stamped**

``process_census`` stamps argv where AEP owns the whole argv.  Here it does
not: the command belongs to a third-party program, and appending
``--aep-owner=...`` to ``qoder --acp`` would make qoder exit on an unknown
flag.  The probe therefore holds its own ``Popen`` handle and kills by that
handle, never by name.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

SCHEMA = "aep-acp-probe-v1"

#: The only protocol version this client implements.  A peer that answers with
#: a different number is reported as a mismatch rather than silently accepted:
#: guessing a future schema is how a "successful" handshake produces garbage.
PROTOCOL_VERSION = 1

CLIENT_NAME = "agent-evolution-protocol"
CLIENT_VERSION = "1"

#: Nothing here is offered to the agent.  A probe that advertises file-system
#: and terminal access is asking a stranger to drive the machine.
CLIENT_CAPABILITIES = {
    "fs": {"readTextFile": False, "writeTextFile": False},
    "terminal": False,
}

READY = "READY"
NO_HANDSHAKE = "NO_HANDSHAKE"
PROTOCOL_MISMATCH = "PROTOCOL_MISMATCH"
REFUSED = "REFUSED"
TIMEOUT = "TIMEOUT"
UNAVAILABLE = "UNAVAILABLE"

#: JSON-RPC codes used when the agent asks the client for something.
METHOD_NOT_FOUND = -32601
INVALID_REQUEST = -32600

MAX_LINE_BYTES = 4 * 1024 * 1024


class AcpTransportError(RuntimeError):
    """The child is not speaking the protocol; carries why, not just that."""


# --------------------------------------------------------------------------- #
# codec
# --------------------------------------------------------------------------- #
def encode(message: dict) -> bytes:
    """Serialise one message as a single line.

    ``json.dumps`` already escapes every control character, so the assertion
    below cannot fire today -- it is a post-condition, kept so that a future
    hand-rolled serialiser cannot silently start emitting two messages where
    the peer expects one.
    """
    if not isinstance(message, dict):
        raise ValueError("an ACP message must be a JSON object")
    text = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    if "\n" in text or "\r" in text:  # pragma: no cover - defensive
        raise ValueError("an ACP message must not contain a newline")
    return (text + "\n").encode("utf-8")


def decode(line: str) -> dict | None:
    """Parse one line, or ``None`` when it is not a JSON-RPC object.

    ``None`` is a fact about the program ("it printed something that is not
    ACP"), not an error to raise: a chatty agent writing a banner to stdout is
    common, and the census of such lines is itself evidence.
    """
    if not isinstance(line, str):
        return None
    stripped = line.strip()
    if not stripped or len(stripped) > MAX_LINE_BYTES:
        return None
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def initialize_params(*, client_name: str = CLIENT_NAME) -> dict:
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "clientCapabilities": dict(CLIENT_CAPABILITIES),
        "clientInfo": {"name": client_name, "title": "AEP ACP probe",
                       "version": CLIENT_VERSION},
    }


def initialize_request(request_id: int = 0, *, client_name: str = CLIENT_NAME) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": "initialize",
            "params": initialize_params(client_name=client_name)}


def session_new_params(cwd, *, mcp_servers=()) -> dict:
    """``cwd`` must be absolute; ACP requires it and a relative path is refused."""
    resolved = Path(cwd).resolve()
    if not resolved.is_absolute():  # pragma: no cover - resolve() always is
        raise ValueError("cwd must be an absolute path")
    return {"cwd": str(resolved), "mcpServers": list(mcp_servers)}


def session_new_request(request_id: int, cwd, *, mcp_servers=()) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": "session/new",
            "params": session_new_params(cwd, mcp_servers=mcp_servers)}


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #
class _Reader(threading.Thread):
    """Drain the child's stdout into a queue.

    A thread rather than ``select``: Windows pipes cannot be selected, and the
    probe must not block forever on a silent peer.
    """

    def __init__(self, stream, sink: "queue.Queue[str | None]"):
        super().__init__(daemon=True)
        self.stream = stream
        self.sink = sink

    def run(self) -> None:
        try:
            for line in self.stream:
                self.sink.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self.sink.put(None)  # EOF sentinel


class Client:
    """One short-lived ACP conversation with a child process."""

    def __init__(self, command: list[str], *, cwd=None, timeout: float = 20.0,
                 env: dict | None = None):
        if not isinstance(command, (list, tuple)) or not command:
            raise ValueError("command must be a non-empty list")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("timeout must be positive")
        self.command = [str(part) for part in command]
        self.cwd = str(Path(cwd).resolve()) if cwd else None
        self.timeout = float(timeout)
        self._env = env
        self._process: subprocess.Popen | None = None
        self._lines: "queue.Queue[str | None]" = queue.Queue()
        self._reader: _Reader | None = None
        self._next_id = 1
        self.notifications: list[str] = []
        self.junk_lines = 0
        self.refused: list[str] = []

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self) -> "Client":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self._process = subprocess.Popen(
            self.command, cwd=self.cwd, env=self._env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            shell=False, text=True, encoding="utf-8", errors="replace",
            bufsize=1, creationflags=flags)
        self._reader = _Reader(self._process.stdout, self._lines)
        self._reader.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> bool:
        """Stop the exact handle this client opened, never a process by name.

        Returns whether the child is confirmed gone.  ``terminate()`` returning
        without error says nothing about the process state, so the exit code is
        the only thing trusted here.
        """
        process, self._process = self._process, None
        if process is None:
            return True
        for step in (process.terminate, process.kill):
            if process.poll() is not None:
                break
            try:
                step()
            except OSError:
                break
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                continue
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        return process.poll() is not None

    # -- messaging ---------------------------------------------------------
    def _send(self, message: dict) -> None:
        if self._process is None or self._process.stdin is None:
            raise AcpTransportError("the child is not running")
        try:
            self._process.stdin.write(encode(message).decode("utf-8"))
            self._process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise AcpTransportError(f"the child closed its input: {exc}") from exc

    def _answer(self, message: dict) -> None:
        """Refuse whatever the agent asks for, explicitly, so it does not hang."""
        method = str(message.get("method", ""))
        self.refused.append(method)
        if method == "session/request_permission":
            # A permission prompt has no safe default.  ``cancelled`` is the
            # protocol's own way of saying "nobody answered", which is true.
            reply = {"jsonrpc": "2.0", "id": message.get("id"),
                     "result": {"outcome": {"outcome": "cancelled"}}}
        else:
            reply = {"jsonrpc": "2.0", "id": message.get("id"),
                     "error": {"code": METHOD_NOT_FOUND,
                               "message": f"this client does not offer {method}"}}
        try:
            self._send(reply)
        except AcpTransportError:
            pass

    def request(self, method: str, params: dict, *, timeout: float | None = None) -> dict:
        """Send one request and return its ``result``.

        Raises ``AcpTransportError`` on a JSON-RPC error, a timeout, or EOF --
        the three ways a peer can fail to answer.
        """
        request_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method,
                    "params": params})
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AcpTransportError(f"no response to {method} within the deadline")
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise AcpTransportError(f"no response to {method} within the deadline")
            if line is None:
                raise AcpTransportError(f"the child exited before answering {method}")
            message = decode(line)
            if message is None:
                self.junk_lines += 1
                continue
            if "method" in message:
                if message.get("id") is not None:
                    self._answer(message)
                else:
                    self.notifications.append(str(message["method"]))
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                error = message.get("error") or {}
                raise AcpTransportError(
                    f"{method} returned JSON-RPC error "
                    f"{error.get('code')}: {error.get('message')}")
            result = message.get("result")
            if not isinstance(result, dict):
                raise AcpTransportError(f"{method} returned no result object")
            return result


# --------------------------------------------------------------------------- #
# probe
# --------------------------------------------------------------------------- #
def _missing_executable(command) -> str | None:
    """A path-shaped command must exist; a bare name is left to PATH lookup."""
    if not isinstance(command, (list, tuple)) or not command:
        return "command must be a non-empty list"
    executable = str(command[0])
    separators = [sep for sep in (os.sep, os.altsep) if sep]
    if any(sep in executable for sep in separators) and not Path(executable).is_file():
        return f"executable not found: {executable}"
    return None


def handshake(command: list[str], *, cwd=None, timeout: float = 20.0,
              open_session: bool = True, env: dict | None = None) -> dict:
    """Run initialize (+ session/new) against *command* and report the evidence.

    ``open_session=False`` stops after ``initialize``, which is enough to learn
    whether a program speaks the protocol at all without asking it to allocate
    anything.
    """
    evidence: dict = {"schema": SCHEMA,
                      "command": [str(part) for part in (command or [])],
                      "protocol_version_requested": PROTOCOL_VERSION,
                      "delivery": False,
                      "note": ("A handshake is not a delivery. No prompt was sent; "
                               "the session, if any, was abandoned unread.")}
    missing = _missing_executable(command)
    if missing is not None:
        evidence.update(status=UNAVAILABLE, reason=missing)
        return evidence

    started = time.monotonic()
    client = Client(command, cwd=cwd, timeout=timeout, env=env)
    try:
        client.__enter__()
    except (OSError, ValueError) as exc:
        evidence.update(status=UNAVAILABLE, reason=f"{type(exc).__name__}: {exc}")
        return evidence

    try:
        initialized = client.request("initialize", initialize_params())
        evidence["agent_info"] = initialized.get("agentInfo")
        evidence["agent_capabilities"] = initialized.get("agentCapabilities")
        version = initialized.get("protocolVersion")
        evidence["protocol_version_answered"] = version
        if version != PROTOCOL_VERSION:
            evidence.update(status=PROTOCOL_MISMATCH,
                            reason=f"agent answered protocolVersion {version!r}, "
                                   f"this client speaks {PROTOCOL_VERSION}")
            return evidence
        if not open_session:
            evidence.update(status=READY, session_opened=False)
            return evidence
        session = client.request("session/new", session_new_params(cwd or Path.cwd()))
        session_id = session.get("sessionId")
        evidence["session_opened"] = True
        evidence["session_id_present"] = isinstance(session_id, str) and bool(session_id)
        if not evidence["session_id_present"]:
            evidence.update(status=NO_HANDSHAKE,
                            reason="session/new returned no sessionId")
            return evidence
        evidence.update(status=READY)
        return evidence
    except AcpTransportError as exc:
        message = str(exc)
        status = TIMEOUT if "within the deadline" in message else (
            REFUSED if "JSON-RPC error" in message else NO_HANDSHAKE)
        evidence.update(status=status, reason=message[:500])
        return evidence
    finally:
        evidence["elapsed_seconds"] = round(time.monotonic() - started, 3)
        evidence["notifications_seen"] = list(client.notifications)
        evidence["client_requests_refused"] = list(client.refused)
        evidence["non_acp_lines"] = client.junk_lines
        evidence["child_stopped"] = client.close()


def looks_like_acp_argv(argv: list[str]) -> bool:
    """Whether a command line advertises an ACP mode.

    Used only to pick a default in the CLI; a program that advertises nothing
    may still speak the protocol, so this never gates the probe.
    """
    return any(str(part).lower() in ("acp", "--acp", "--stdio-acp")
               or "acp" in str(part).lower() for part in argv[1:])
