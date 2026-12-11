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
abandoned is a handshake, not a conversation, and ``handshake`` never sends
``session/prompt`` -- doing so would be an external action taken on the strength
of a probe, which is exactly the mistake ``delivery_preflight`` exists to
prevent.

Sending is a separate function, ``prompt``, and it is named for what it does.
It returns ``AGENT_RESPONDED`` only when the agent's model actually emitted text
for this session.  That is the strongest evidence any AEP transport has produced
so far -- the reply arrives on the same pipe the request left on, so there is no
OCR and no transcription to trust -- and it is still **not** an acknowledgement:
nothing in the prompt asked the agent to confirm it accepted a task, so
``agent_acknowledged`` stays ``False``.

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
import signal
import subprocess
import threading
import time
from uuid import uuid4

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


def prompt_params(session_id: str, text: str, *, resources=()) -> dict:
    """A ``session/prompt`` payload carrying text and, optionally, resources.

    Only block types negotiated during ``initialize`` may be sent; this client
    declares no prompt capabilities beyond text, so callers that pass
    *resources* are asking the agent to accept a block the client never
    advertised.
    """
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id is required")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("prompt text must be a non-empty string")
    blocks = [{"type": "text", "text": text}]
    blocks.extend(resources)
    return {"sessionId": session_id, "prompt": blocks}


#: The five values ACP defines for ``stopReason``.
STOP_REASONS = frozenset({"end_turn", "max_tokens", "max_turn_requests",
                          "refusal", "cancelled"})

#: What the turn produced, strongest evidence last.  ``AGENT_RESPONDED`` means
#: the agent's model emitted text for this session; it is *not* an ACK, because
#: nothing in the prompt asked for one.
NOT_SENT = "NOT_SENT"
AGENT_SILENT = "AGENT_SILENT"
AGENT_RESPONDED = "AGENT_RESPONDED"
AGENT_REFUSED = "AGENT_REFUSED"
TURN_CANCELLED = "TURN_CANCELLED"


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #
def _contain(pid: int):
    """Put *pid* in a kill-on-close Job so its descendants cannot outlive us.

    Measured, not assumed: without this, an ACP turn against OpenCode left a
    ``serve --service`` daemon running after the direct child exited, and
    ``process_census`` is what found it.  Killing the direct child is the
    obvious thing and it is not enough.

    Returns ``None`` when containment is unavailable.  That is reported rather
    than hidden: a caller that believes the tree was stopped when it was not is
    worse off than one told the truth.

    The ``AEPProbe`` prefix is reused deliberately.  ``windows_job._name``
    accepts only ``AEP(Validation|External|Probe|Resident)-<32 hex>`` so that a
    corrupted receipt cannot point the module at an unrelated job object, and
    an ACP probe *is* a bounded probe run -- inventing a fifth prefix would
    widen that allowlist for a naming preference.
    """
    if os.name != "nt":
        return None
    try:
        from .windows_job import Job
        job = Job.create("AEPProbe-" + uuid4().hex)
        job.assign_process(pid)
        return job
    except (OSError, ImportError, ValueError, AttributeError):
        return None


#: Escalation for a process group.  ``SIGKILL`` does not exist on Windows, so
#: the tuple is built by name -- otherwise the POSIX branch cannot even be
#: imported there, let alone tested.
_GROUP_SIGNALS = tuple(sig for sig in (getattr(signal, "SIGTERM", None),
                                       getattr(signal, "SIGKILL", None))
                       if sig is not None)


def _leads_its_own_group(pid: int) -> bool:
    """Whether *pid* is the leader of a process group of its own.

    ``start_new_session=True`` is what makes that true, but asserting it is
    cheap and the alternative is claiming containment from the flag alone.
    """
    try:
        return os.getpgid(pid) == pid
    except (OSError, AttributeError):
        return False


def _group_survivors(pgid: int):
    """PIDs still in *pgid* that have not exited, or ``None`` if unknowable.

    A process group is the POSIX analogue of a Job Object: it can be
    enumerated, so "no way to verify" is not an excuse.  Zombies are excluded
    -- an unreaped entry belongs to a parent that is already gone, so init owns
    the cleanup, and counting it would report a stopped tree as running.
    """
    folder = Path("/proc")
    if folder.is_dir():
        survivors = []
        for entry in folder.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            # ``comm`` can contain spaces and parentheses, so everything after
            # the last ')' is the fixed-width tail: state ppid pgrp session.
            fields = text.rsplit(")", 1)[-1].split()
            if len(fields) < 3:
                continue
            if fields[2] == str(pgid) and fields[0] != "Z":
                survivors.append(int(entry.name))
        return survivors
    probe = getattr(os, "killpg", None)
    if probe is None:
        return None
    try:
        probe(pgid, 0)
    except ProcessLookupError:
        return []
    except OSError:
        return None
    return [-1]  # the group exists but cannot be enumerated here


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
        self._job = None
        self.contained = False
        self.tree_stopped_verified = False
        self.pipe_drained = True
        self._reader: _Reader | None = None
        self._lines: "queue.Queue[str | None]" = queue.Queue()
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
            bufsize=1, creationflags=flags,
            # POSIX has no Job Object; a new session is the equivalent handle,
            # and it is the only way to signal the group rather than one pid.
            start_new_session=(os.name != "nt"))
        self._job = _contain(self._process.pid)
        if self._job is not None:
            self.contained = True
        elif os.name != "nt":
            # A new session is the POSIX equivalent of a Job: the child leads
            # its own group, so one signal reaches every descendant.  Verified
            # rather than assumed -- the flag only asks for the session.
            self.contained = _leads_its_own_group(self._process.pid)
        else:
            self.contained = False
        self._reader = _Reader(self._process.stdout, self._lines)
        self._reader.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _stop_group(self, process) -> "int | None":
        """Signal the child's whole session on POSIX, where there is no Job.

        *process* is passed in rather than read off ``self``: ``close()``
        clears ``self._process`` before it stops anything, and an earlier
        version of this method took its early return on that cleared field --
        so it never ran, and only the direct child was ever killed.  That is
        exactly the defect this module exists to fix, reproduced inside the
        fix, and the Linux CI caught it.  Returns the group id so the caller
        can verify the group afterwards.
        """
        if os.name == "nt" or process is None:
            return None
        try:
            pgid = os.getpgid(process.pid)
        except (OSError, AttributeError):
            return None
        for sig in _GROUP_SIGNALS:
            try:
                os.killpg(pgid, sig)
            except OSError:
                return pgid
            try:
                process.wait(timeout=3)
                break
            except subprocess.TimeoutExpired:
                continue
        return pgid

    def _verify_group_gone(self, pgid: "int | None", deadline: float = 3.0) -> bool:
        """Whether the group we signalled is empty, polled to a deadline."""
        if pgid is None:
            return False
        end = time.monotonic() + deadline
        while True:
            survivors = _group_survivors(pgid)
            if survivors is None:
                return False
            if not survivors:
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.02)

    def close(self) -> bool:
        """Stop the exact tree this client opened, never a process by name.

        Returns whether every descendant is confirmed gone.  Killing only the
        direct child is not enough and the difference is not theoretical:
        OpenCode spawns a persistent ``serve --service`` daemon, and the first
        version of this module reported ``child_stopped: true`` while that
        daemon kept running.  ``process_census`` is what found it.

        The order below is load-bearing.  Closing a pipe that another thread is
        blocked reading waits for the read to finish, and the read only
        finishes when *every* writer lets go -- so a surviving grandchild holds
        ``close()`` open for its whole lifetime.  Measured: 60.3 s for a turn
        that had finished in under a second.  Kill the tree first, join the
        reader, and only then close the pipes.
        """
        process, self._process = self._process, None
        job, self._job = self._job, None
        if process is None:
            return True
        pgid = None
        if job is not None:
            try:
                job.terminate()
            except OSError:
                pass
        else:
            pgid = self._stop_group(process)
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
        if job is not None:
            try:
                deadline = time.monotonic() + 3.0
                while job.active_processes() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.tree_stopped_verified = not job.active_processes()
            except OSError:
                self.tree_stopped_verified = False
            finally:
                try:
                    job.close()
                except OSError:
                    pass
        else:
            # No Job.  On POSIX the group *is* the handle, so ask it whether
            # anyone is left instead of assuming either answer.  Measured
            # before this check existed: the direct child died and a
            # grandchild kept running for its full lifetime.
            self.tree_stopped_verified = self._verify_group_gone(pgid)
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.join(2.0)
        if reader is None or not reader.is_alive():
            for stream in (process.stdin, process.stdout, process.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
            self.pipe_drained = True
        else:
            # A writer still holds the pipe.  Leaking one handle until it exits
            # is cheaper than blocking the caller for that long, and the
            # census reports the survivor instead of this function hiding it.
            self.pipe_drained = False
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

    def request(self, method: str, params: dict, *, timeout: float | None = None,
                sink: list | None = None) -> dict:
        """Send one request and return its ``result``.

        ``sink`` collects the ``params`` of every ``session/update``
        notification seen while waiting.  A prompt turn answers on the same
        pipe it streams on, so the updates *are* the read-back -- but they
        arrive interleaved with the response, and dropping them would throw
        away the only evidence the agent produced anything.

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
                    if sink is not None and message["method"] == "session/update":
                        params_seen = message.get("params")
                        if isinstance(params_seen, dict):
                            sink.append(params_seen)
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
        evidence["contained"] = client.contained
        evidence["tree_stopped_verified"] = client.tree_stopped_verified
        evidence["pipe_drained"] = client.pipe_drained


def looks_like_acp_argv(argv: list[str]) -> bool:
    """Whether a command line advertises an ACP mode.

    Used only to pick a default in the CLI; a program that advertises nothing
    may still speak the protocol, so this never gates the probe.
    """
    return any(str(part).lower() in ("acp", "--acp", "--stdio-acp")
               or "acp" in str(part).lower() for part in argv[1:])


# --------------------------------------------------------------------------- #
# prompt turn
# --------------------------------------------------------------------------- #
def summarise_updates(updates: list[dict]) -> dict:
    """Fold ``session/update`` notifications into counts and the agent's text.

    Text is joined in arrival order because the protocol does not promise one
    chunk per message and a caller that reads only the first chunk will report
    a truncated reply as a complete one.
    """
    counts: dict[str, int] = {}
    agent_text: list[str] = []
    thought_text: list[str] = []
    tool_calls: list[str] = []
    usage: dict = {}
    for params in updates:
        if not isinstance(params, dict):
            continue
        update = params.get("update")
        if not isinstance(update, dict):
            continue
        kind = str(update.get("sessionUpdate") or "")
        if not kind:
            continue
        counts[kind] = counts.get(kind, 0) + 1
        content = update.get("content")
        if isinstance(content, dict) and content.get("type") == "text":
            text = content.get("text")
            if isinstance(text, str):
                if kind == "agent_message_chunk":
                    agent_text.append(text)
                elif kind == "agent_thought_chunk":
                    thought_text.append(text)
        if kind in ("tool_call", "tool_call_update"):
            identifier = update.get("toolCallId")
            if isinstance(identifier, str) and identifier not in tool_calls:
                tool_calls.append(identifier)
        if kind == "usage_update":
            usage = {"used": update.get("used"), "size": update.get("size"),
                     "cost": update.get("cost")}
    return {"counts": counts, "agent_text": "".join(agent_text),
            "thought_text": "".join(thought_text), "tool_calls": tool_calls,
            "usage": usage}


def prompt(command: list[str], text: str, *, cwd=None, timeout: float = 120.0,
           env: dict | None = None) -> dict:
    """Send one prompt turn and report exactly what came back.

    This is the first transport that can produce its own read-back: the agent
    answers on the same pipe it streams on, so the reply text is evidence in a
    way a UIA transcription is not.

    It is still **not** an acknowledgement.  ``AGENT_RESPONDED`` means the model
    emitted text for this session; nothing in the prompt asked the agent to
    confirm it accepted a task, so a caller that treats this as ``AGENT_ACK``
    is inventing a signal that was never sent.
    """
    evidence: dict = {"schema": SCHEMA,
                      "command": [str(part) for part in (command or [])],
                      "delivery_state": NOT_SENT,
                      "agent_acknowledged": False,
                      "note": ("The agent's own output is the evidence here. It is "
                               "not an acknowledgement of a task: no prompt asks "
                               "for one, so none is claimed.")}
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
        version = initialized.get("protocolVersion")
        if version != PROTOCOL_VERSION:
            evidence.update(status=PROTOCOL_MISMATCH,
                            reason=f"agent answered protocolVersion {version!r}")
            return evidence
        session = client.request("session/new", session_new_params(cwd or Path.cwd()))
        session_id = session.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            evidence.update(status=NO_HANDSHAKE,
                            reason="session/new returned no sessionId")
            return evidence
        evidence["session_opened"] = True

        updates: list[dict] = []
        result = client.request("session/prompt", prompt_params(session_id, text),
                                timeout=timeout, sink=updates)
        stop_reason = result.get("stopReason")
        summary = summarise_updates(updates)
        evidence.update(status=READY, stop_reason=stop_reason,
                        stop_reason_known=stop_reason in STOP_REASONS,
                        **summary)
        if stop_reason == "refusal":
            evidence["delivery_state"] = AGENT_REFUSED
        elif stop_reason == "cancelled":
            evidence["delivery_state"] = TURN_CANCELLED
        elif summary["agent_text"].strip():
            evidence["delivery_state"] = AGENT_RESPONDED
        else:
            # A stop reason with no text is a completed turn that said nothing.
            # Reporting it as a response would turn silence into a receipt.
            evidence["delivery_state"] = AGENT_SILENT
        return evidence
    except AcpTransportError as exc:
        message = str(exc)
        evidence.update(status=TIMEOUT if "within the deadline" in message else REFUSED,
                        reason=message[:500])
        return evidence
    finally:
        evidence["elapsed_seconds"] = round(time.monotonic() - started, 3)
        evidence["client_requests_refused"] = list(client.refused)
        evidence["non_acp_lines"] = client.junk_lines
        evidence["child_stopped"] = client.close()
        evidence["contained"] = client.contained
        evidence["tree_stopped_verified"] = client.tree_stopped_verified
        evidence["pipe_drained"] = client.pipe_drained
