"""Shared process plumbing for adapters (no console windows, kill the tree).

Hard rules from the host notes that this module encodes:

* every child process is started with ``CREATE_NO_WINDOW`` so an unattended
  run never pops a console or steals the foreground;
* a timeout kills the whole process tree (CLI shims spawn node children), not
  just the direct child, and drains the pipes afterwards;
* Windows ``.cmd`` shims are not parsed by ``cmd.exe`` when the shim can be
  resolved to its underlying ``node <script>`` entry: ``cmd`` expands
  ``%VAR%`` even inside quotes and drops newlines, which would silently
  corrupt a prompt.  Only an unresolvable shim falls back to quoted ``cmd``.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping, Protocol, Sequence

from ..runtime.ledger import RECEIPTS  # re-exported for adapters

__all__ = [
    "AdapterError",
    "AgentAdapter",
    "ProcessResult",
    "RECEIPTS",
    "run_process",
    "resolve_executable",
    "resolve_windows_shim",
    "normalize_path",
    "iso_from_timestamp",
    "now_iso",
    "snippet",
]

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_JS_ENTRY_RE = re.compile(r'"%(?:dp0%|~dp0)\\([^"]+\.(?:js|mjs|cjs))"', re.IGNORECASE)


class AdapterError(RuntimeError):
    """An adapter could not complete a transport-level operation."""


class AgentAdapter(Protocol):
    """The five-verb contract every transport adapter satisfies.

    Typing only: adapters are duck-typed at runtime, but the orchestrator and
    future ``mcp`` / ``acp`` / ``desktop`` rungs must keep the same shape so a
    new transport never forces a change in ``runtime/``.
    """

    name: str
    transport: str

    def probe(self, *, timeout: float = 20.0) -> dict: ...

    def list_sessions(self, cwd: str | os.PathLike | None = None) -> list[dict]: ...

    def resume(
        self,
        session_id: str | None,
        prompt: str,
        cwd: str | os.PathLike | None = None,
        timeout: float = 180.0,
    ) -> dict: ...

    def send(
        self,
        session_id: str,
        text: str,
        cwd: str | os.PathLike | None = None,
        timeout: float = 180.0,
    ) -> dict: ...

    def read(self, session_id: str) -> dict: ...

    def observe(self, session_id: str | None, cwd: str | os.PathLike | None = None) -> dict: ...


@dataclass(frozen=True)
class ProcessResult:
    argv: list[str]
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_s: float
    spawn_error: str | None = None


def resolve_executable(name_or_path: str | os.PathLike | None) -> str | None:
    """Resolve an explicit path or a PATH command to an existing file."""
    if not name_or_path:
        return None
    text = str(name_or_path)
    candidate = Path(text)
    if candidate.is_file():
        return str(candidate)
    if os.sep in text or (os.altsep and os.altsep in text):
        return None
    return shutil.which(text)


def resolve_windows_shim(executable: str | os.PathLike) -> list[str] | None:
    """Resolve an npm-style ``.cmd`` shim to ``[node, entry.js]``.

    Returns ``None`` when the shim does not contain a recognisable JS entry or
    no node executable can be found; callers then fall back to ``cmd.exe``.
    """
    path = Path(executable)
    if path.suffix.lower() not in (".cmd", ".bat") or not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _JS_ENTRY_RE.search(text)
    if match is None:
        return None
    relative = match.group(1).replace("\\", os.sep)
    entry = path.parent / relative
    if not entry.is_file():
        return None
    node = path.parent / "node.exe"
    if node.is_file():
        node_path = str(node)
    else:
        node_path = shutil.which("node")
    if not node_path:
        return None
    return [node_path, str(entry)]


def _quote_cmd_arg(arg: str) -> str:
    """Quote one argument for a ``cmd.exe`` command line.

    Every argument is wrapped in double quotes so ``& | < > ( )`` stay literal
    inside the quoted region; embedded quotes and trailing backslashes follow
    the MSVC argv rules so the target process receives the exact string.
    """
    out = ['"']
    backslashes = 0
    for char in arg:
        if char == "\\":
            backslashes += 1
        elif char == '"':
            out.append("\\" * (backslashes * 2 + 1))
            out.append('"')
            backslashes = 0
        else:
            if backslashes:
                out.append("\\" * backslashes)
                backslashes = 0
            out.append(char)
    if backslashes:
        out.append("\\" * (backslashes * 2))
    out.append('"')
    return "".join(out)


def _cmd_command_line(argv: Sequence[str]) -> str:
    comspec = os.environ.get("COMSPEC") or os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe"
    )
    inner = " ".join(_quote_cmd_arg(part) for part in argv)
    return f'"{comspec}" /d /s /c "{inner}"'


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        # ``taskkill /F /T`` hung for >15s on this host (observed 2026-12-18),
        # so enumerate descendants with toolhelp and terminate them directly.
        try:
            import ctypes
            from ctypes import wintypes

            from ..coordination.process_census import processes

            children: dict[int, list[int]] = {}
            for item in processes():
                children.setdefault(int(item["parent_pid"]), []).append(int(item["pid"]))
            descendants: list[int] = []
            stack = [int(proc.pid)]
            while stack:
                current = stack.pop()
                for child in children.get(current, []):
                    stack.append(child)
                    descendants.append(child)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            for pid in list(reversed(descendants)) + [int(proc.pid)]:
                handle = kernel32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
                if not handle:
                    continue
                try:
                    kernel32.TerminateProcess(handle, 1)
                finally:
                    kernel32.CloseHandle(handle)
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _start(argv: list[str], *, cwd: str | None, env: Mapping[str, str] | None) -> subprocess.Popen:
    if os.name == "nt" and argv and argv[0].lower().endswith((".cmd", ".bat")):
        resolved = resolve_windows_shim(argv[0])
        if resolved:
            argv = resolved + argv[1:]
        else:
            command_line = _cmd_command_line(argv)
            return subprocess.Popen(
                command_line,
                cwd=cwd,
                env=dict(env) if env is not None else None,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
        start_new_session=os.name != "nt",
    )


def run_process(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike | None = None,
    timeout: float = 120.0,
    env: Mapping[str, str] | None = None,
) -> ProcessResult:
    """Run *argv* without a window, killing the whole tree on timeout."""
    parts = [str(part) for part in argv]
    started = time.monotonic()
    try:
        proc = _start(parts, cwd=str(cwd) if cwd is not None else None, env=env)
    except OSError as exc:
        return ProcessResult(
            argv=parts,
            exit_code=None,
            stdout="",
            stderr="",
            timed_out=False,
            duration_s=time.monotonic() - started,
            spawn_error=str(exc),
        )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
            stdout, stderr = "", ""
    return ProcessResult(
        argv=parts,
        exit_code=None if timed_out else proc.returncode,
        stdout=stdout or "",
        stderr=stderr or "",
        timed_out=timed_out,
        duration_s=time.monotonic() - started,
    )


def normalize_path(path: str | os.PathLike | None) -> str:
    """Case-insensitive, separator-normalised absolute path for comparisons."""
    if path is None:
        return ""
    return os.path.normcase(os.path.abspath(str(path)))


def iso_from_timestamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def snippet(text: str | None, limit: int = 200) -> str:
    """One-line preview of stderr/stdout for error fields."""
    if not text:
        return ""
    collapsed = " ".join(part.strip() for part in text.splitlines() if part.strip())
    return collapsed[:limit]
