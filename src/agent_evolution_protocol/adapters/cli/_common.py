"""Small parsing helpers shared by the CLI adapters."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Mapping

_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

#: stderr lines that are noise on this host and must never be mistaken for a
#: failure: qodercli reports three invalid MCP servers on every invocation,
#: claude prints NODE_EXTRA_CA_CERTS warnings every time.
_NOISE_MARKERS = (
    "Skipped invalid MCP server",
    "NODE_EXTRA_CA_CERTS",
    "Warning: Ignoring extra certs",
    "256-color support not detected",
    "Ripgrep is not available",
    "MCP issues detected",
)

#: A CLI may exit 0 on failure (codebuddy) or non-zero with no structured
#: output (qodercli invalid session).  Only a recognised refusal line turns a
#: missing/ambiguous result into a definite FAILED; everything else is UNKNOWN.
_REFUSAL_MARKERS = (
    "Error resuming session",
    "Invalid session",
    "invalid session_id",
    "session not found",
    "Session not found",
    "No conversation found",
    "Authentication required",
    "not logged in",
    "Not logged in",
    "Unauthorized",
    "unauthorized",
    "Error loading remote session",
    "Invalid session identifier",
    "No previous sessions found",
    "Error when talking to Gemini API",
)


def build_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    if extra:
        env.update({str(key): str(value) for key, value in extra.items()})
    return env


def safe_session_id(session_id: str | None) -> bool:
    if not isinstance(session_id, str) or not session_id or ".." in session_id:
        return False
    return bool(_SAFE_SESSION_ID.match(session_id))


def parse_last_json_object(text: str) -> dict | None:
    """Parse a stdout that is a JSON object, or whose last JSON line is one."""
    stripped = (text or "").strip().lstrip("\ufeff")
    if not stripped:
        return None
    try:
        loaded = json.loads(stripped)
        return loaded if isinstance(loaded, dict) else None
    except json.JSONDecodeError:
        pass
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            loaded = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(loaded, dict):
            return loaded
    return None


def iter_json_lines(text: str):
    for line in (text or "").splitlines():
        candidate = line.strip().lstrip("\ufeff")
        if not candidate.startswith("{"):
            continue
        try:
            loaded = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(loaded, dict):
            yield loaded


def extract_text(value: Any) -> str:
    """Flatten assistant content: string, content-block list, or object."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "content", "result"):
            if key in value:
                return extract_text(value[key])
        return ""
    if isinstance(value, (list, tuple)):
        parts = [extract_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    return str(value)


def clean_stderr(text: str | None) -> str:
    lines = []
    for line in (text or "").splitlines():
        if any(marker in line for marker in _NOISE_MARKERS):
            continue
        if line.strip():
            lines.append(line.rstrip())
    return "\n".join(lines).strip()


def looks_like_refusal(text: str | None) -> str | None:
    """Return the first line carrying a known refusal marker, else ``None``."""
    for line in (text or "").splitlines():
        for marker in _REFUSAL_MARKERS:
            if marker in line:
                return line.strip()
    return None


def find_session_processes(session_id: str | None, *, exe_hints: tuple[str, ...]) -> list[int]:
    """PIDs whose command line mentions *session_id* and one of *exe_hints*.

    Best-effort liveness for request/response CLIs: there is no resident
    daemon per session, so a live process only exists while a call is running.
    """
    if not session_id:
        return []
    hints = tuple(hint.lower() for hint in exe_hints)
    pids: list[int] = []
    if os.name == "nt":
        try:
            from ...coordination.process_census import command_line, processes
        except Exception:
            return []
        for item in processes():
            exe = (item.get("exe") or "").lower()
            if not any(hint in exe for hint in hints):
                continue
            command = command_line(int(item["pid"]))
            if command and session_id in command:
                pids.append(int(item["pid"]))
    else:
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return []
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            command = raw.replace(b"\0", b" ").decode("utf-8", "replace")
            lowered = command.lower()
            if session_id in command and any(hint in lowered for hint in hints):
                pids.append(int(entry.name))
    return sorted(set(pids))
