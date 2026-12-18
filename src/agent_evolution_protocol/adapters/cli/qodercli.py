"""qodercli CLI adapter (slice 0).

Verified on this host against qodercli 1.1.80 (2026-12-18):

* ``--list-sessions`` lists the current project's sessions as
  ``N. <title> (<relative time>) [<uuid>]``;
* ``-p --output-format json`` returns one JSON object with ``session_id`` and
  ``result``; ``--resume <id>`` continues that session;
* ``status -o json`` reports ``version`` and ``logged_in`` — ``--version``
  prints only the three invalid-MCP warnings and no version;
* an invalid session id exits 42 with no stdout and an
  ``Error resuming session`` line on stderr.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Mapping

from ..base import (
    AdapterError,
    iso_from_timestamp,
    now_iso,
    normalize_path,
    resolve_executable,
    run_process,
    snippet,
)
from ._common import (
    build_env,
    clean_stderr,
    extract_text,
    find_session_processes,
    looks_like_refusal,
    parse_last_json_object,
    safe_session_id,
)

_SESSION_LINE = re.compile(
    r"^\s*\d+\.\s+(?P<title>.+?)\s+\((?P<when>[^()]*)\)\s+\[(?P<sid>[0-9a-fA-F-]{36})\]\s*$"
)

#: stderr markers that identify a definite refusal (safe to classify FAILED).
_REFUSAL = ("Error resuming session", "Invalid session", "invalid session_id")


class QoderCliAdapter:
    name = "qodercli"
    transport = "cli"

    def __init__(
        self,
        executable: str | os.PathLike | None = None,
        home: str | os.PathLike | None = None,
        env: Mapping[str, str] | None = None,
    ):
        self._executable = str(executable) if executable is not None else None
        self._home = Path(home) if home is not None else Path.home()
        self._env = build_env(env)

    # -- discovery ---------------------------------------------------------

    @property
    def store_root(self) -> Path:
        return self._home / ".qoder"

    def executable(self) -> str | None:
        return resolve_executable(self._executable or "qodercli")

    def probe(self, *, timeout: float = 20.0) -> dict:
        exe = self.executable()
        if exe is None:
            return {
                "ok": False,
                "status": "BLOCKED_NOT_INSTALLED",
                "agent": self.name,
                "executable": None,
                "version": None,
                "detail": "qodercli not found on PATH",
            }
        result = run_process([exe, "status", "-o", "json"], timeout=timeout, env=self._env)
        if result.spawn_error:
            return {
                "ok": False,
                "status": "BLOCKED_PROBE_FAILED",
                "agent": self.name,
                "executable": exe,
                "version": None,
                "detail": f"could not start qodercli: {result.spawn_error}",
            }
        if result.timed_out:
            return {
                "ok": False,
                "status": "BLOCKED_PROBE_TIMEOUT",
                "agent": self.name,
                "executable": exe,
                "version": None,
                "detail": f"qodercli status timed out after {timeout}s",
            }
        data = parse_last_json_object(result.stdout)
        if data is None:
            return {
                "ok": False,
                "status": "BLOCKED_PROBE_FAILED",
                "agent": self.name,
                "executable": exe,
                "version": None,
                "detail": (
                    f"qodercli status did not return JSON (exit {result.exit_code}): "
                    f"{snippet(clean_stderr(result.stderr) or result.stdout)}"
                ),
            }
        if data.get("logged_in") is not True:
            return {
                "ok": False,
                "status": "BLOCKED_NOT_LOGGED_IN",
                "agent": self.name,
                "executable": exe,
                "version": data.get("version"),
                "detail": "qodercli is not logged in",
            }
        return {
            "ok": True,
            "status": "READY",
            "agent": self.name,
            "executable": exe,
            "version": data.get("version"),
            "user_type": data.get("user_type"),
            "detail": "logged in",
        }

    # -- session store -----------------------------------------------------

    def _session_file(self, session_id: str | None) -> Path | None:
        if not safe_session_id(session_id):
            return None
        projects = self.store_root / "projects"
        if not projects.is_dir():
            return None
        matches = list(projects.glob(f"*/{session_id}.jsonl"))
        if not matches:
            return None
        matches.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        return matches[0]

    def _session_cwd(self, session_id: str | None) -> str | None:
        path = self._session_file(session_id)
        if path is None:
            return None
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for _, line in zip(range(40), handle):
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if record.get("type") == "workspace-directories":
                        directories = record.get("directories") or []
                        if directories:
                            return str(directories[0])
                    if isinstance(record.get("cwd"), str):
                        return record["cwd"]
        except OSError:
            return None
        return None

    # -- five verbs --------------------------------------------------------

    def list_sessions(self, cwd: str | os.PathLike | None = None, *, timeout: float = 30.0) -> list[dict]:
        target = Path(cwd) if cwd is not None else Path.cwd()
        if not target.is_dir():
            raise AdapterError(f"cwd does not exist: {target}")
        exe = self.executable()
        if exe is None:
            raise AdapterError("qodercli not found on PATH")
        result = run_process([exe, "--list-sessions"], cwd=target, timeout=timeout, env=self._env)
        if result.spawn_error:
            raise AdapterError(f"could not start qodercli: {result.spawn_error}")
        if result.timed_out:
            raise AdapterError(f"qodercli --list-sessions timed out after {timeout}s")
        sessions: list[dict] = []
        for line in result.stdout.splitlines():
            match = _SESSION_LINE.match(line)
            if not match:
                continue
            session_id = match.group("sid")
            session_file = self._session_file(session_id)
            sessions.append(
                {
                    "session_id": session_id,
                    "title": match.group("title").strip(),
                    "when": match.group("when").strip(),
                    "updated_at": iso_from_timestamp(session_file.stat().st_mtime) if session_file else None,
                    "source": "qodercli",
                }
            )
        if not sessions and result.exit_code not in (0, None):
            detail = snippet(clean_stderr(result.stderr) or result.stdout)
            raise AdapterError(f"qodercli --list-sessions failed (exit {result.exit_code}): {detail}")
        return sessions

    def resume(
        self,
        session_id: str | None,
        prompt: str,
        cwd: str | os.PathLike | None = None,
        timeout: float = 180.0,
    ) -> dict:
        exe = self.executable()
        base = {
            "agent": self.name,
            "receipt": "FAILED",
            "text": "",
            "session_id": session_id,
            "exit_code": None,
            "duration_s": 0.0,
        }
        if exe is None:
            return {**base, "error": "qodercli not found on PATH"}
        if session_id is not None and not safe_session_id(session_id):
            return {
                **base,
                "error": (
                    "invalid session id: qodercli cannot resolve it; use the id "
                    "returned by the create call or list_sessions()"
                ),
            }
        if cwd is None:
            cwd = self._session_cwd(session_id) or str(Path.cwd())
        argv = [exe, "-p", "--output-format", "json"]
        if session_id:
            argv += ["--resume", session_id]
        argv.append(prompt)
        result = run_process(argv, cwd=cwd, timeout=timeout, env=self._env)
        base["exit_code"] = result.exit_code
        base["duration_s"] = round(result.duration_s, 3)
        if result.spawn_error:
            return {**base, "receipt": "FAILED", "error": f"could not start qodercli: {result.spawn_error}"}
        if result.timed_out:
            return {
                **base,
                "receipt": "UNKNOWN",
                "error": f"qodercli timed out after {timeout}s; outcome unknown, do not auto-retry",
            }
        data = parse_last_json_object(result.stdout)
        if data is not None:
            candidate = data.get("session_id")
            resolved_sid = (
                candidate
                if isinstance(candidate, str) and safe_session_id(candidate)
                else session_id
            )
            text = data.get("result")
            if not isinstance(text, str):
                text = extract_text(text)
            subtype = data.get("subtype")
            is_error = data.get("is_error") is True or subtype not in (None, "success")
            if is_error:
                error = text.strip() or str(data.get("error") or subtype or "qodercli reported an error")
                return {
                    **base,
                    "receipt": "FAILED",
                    "text": text,
                    "session_id": resolved_sid,
                    "error": error,
                }
            receipt = "VISIBLE" if text.strip() else "DELIVERED"
            out = {**base, "receipt": receipt, "text": text, "session_id": resolved_sid}
            if data.get("total_credits") is not None:
                out["credits"] = data["total_credits"]
            if data.get("duration_ms") is not None:
                out["cli_duration_ms"] = data["duration_ms"]
            return out
        stderr_clean = clean_stderr(result.stderr)
        combined = "\n".join(part for part in (stderr_clean, result.stdout.strip()) if part)
        refusal = looks_like_refusal(combined)
        if refusal:
            return {**base, "receipt": "FAILED", "error": snippet(refusal)}
        return {
            **base,
            "receipt": "UNKNOWN",
            "error": (
                f"qodercli returned no structured result (exit {result.exit_code}): "
                f"{snippet(combined)}; outcome unknown, do not auto-retry"
            ),
        }

    def send(
        self,
        session_id: str,
        text: str,
        cwd: str | os.PathLike | None = None,
        timeout: float = 180.0,
    ) -> dict:
        """qodercli has no queue primitive; send is a synchronous resume."""
        return self.resume(session_id, text, cwd=cwd, timeout=timeout)

    def read(self, session_id: str) -> dict:
        path = self._session_file(session_id)
        if path is None:
            return {"text": "", "at": None, "found": False}
        text = ""
        at: str | None = None
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if record.get("type") != "assistant":
                        continue
                    message = record.get("message")
                    if not isinstance(message, dict):
                        continue
                    candidate = extract_text(message.get("content"))
                    if candidate:
                        text = candidate
                        at = record.get("timestamp") or at
        except OSError:
            return {"text": "", "at": None, "found": False}
        return {"text": text, "at": at or iso_from_timestamp(path.stat().st_mtime), "found": True}

    def observe(self, session_id: str | None, cwd: str | os.PathLike | None = None) -> dict:
        path = self._session_file(session_id)
        pids = find_session_processes(session_id, exe_hints=("node", "qoder"))
        found = path is not None
        if pids:
            state = "running"
        elif found:
            state = "idle"
        else:
            state = "missing"
        return {
            "alive": bool(pids),
            "state": state,
            "evidence": {
                "session_file": str(path) if path else None,
                "pids": pids,
                "checked_at": now_iso(),
                "cwd": normalize_path(cwd) if cwd else None,
            },
        }
