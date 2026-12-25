"""gemini CLI adapter (slice 0).

Verified on this host against @google/gemini-cli 0.74.1 (2026-12-18):

* ``--version`` prints the bare version string (``0.74.1``);
* ``--list-sessions`` prints ``Available sessions for this project (N):`` and
  one line per session formatted ``  <index>. <title> (<relative time>[,
  current]) [<uuid>]``; with no sessions it prints ``No previous sessions
  found for this project.`` and exits 0;
* ``-p "<prompt>" --output-format json`` prints one JSON object with
  ``session_id``, ``response`` and ``stats``; failures carry an ``error``
  object (``{"type", "message", "code"}``);
* ``--resume <uuid>`` continues the session (the CLI also accepts ``latest``
  and 1-based indexes, but only a UUID is a stable identity);
* ``--skip-trust`` is required for a headless run inside a workspace that is
  not yet trusted, otherwise the CLI prompts and the call hangs;
* sessions live in ``~/.gemini/tmp/<project-slug>/chats/session-<ts>-<uuid8>.
  jsonl`` where the slug maps back to the cwd through ``~/.gemini/projects.
  json``; the JSONL stream is a header line, message records
  (``{"type": "user"|"gemini", "content": str|[{"text", "thought"?}]}``) and
  control lines (``$set`` / ``$patch`` / ``$rewindTo``).  ``$patch`` replaces
  a message's content (it adds the ``thought: true`` reasoning parts), so the
  reducer has to apply patches before reading the answer back.

The API is flaky under load (HTTP 503 "high demand"); the CLI retries with
backoff, so a timeout means the outcome is unknown, never "no answer".
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Mapping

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

_VERSION_RE = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+[0-9A-Za-z.\-]*)")

_MODEL_ENV = "AEP_GEMINI_MODEL"


class GeminiAdapter:
    name = "gemini"
    transport = "cli"

    def __init__(
        self,
        executable: str | os.PathLike | None = None,
        home: str | os.PathLike | None = None,
        env: Mapping[str, str] | None = None,
        model: str | None = None,
    ):
        self._executable = str(executable) if executable is not None else None
        self._home = Path(home) if home is not None else Path.home()
        self._env = build_env(env)
        if model is None:
            model = self._env.get(_MODEL_ENV) or None
        self._model = str(model).strip() if model else None

    # -- discovery ---------------------------------------------------------

    @property
    def store_root(self) -> Path:
        return self._home / ".gemini"

    def executable(self) -> str | None:
        return resolve_executable(self._executable or "gemini")

    def probe(self, *, timeout: float = 20.0) -> dict:
        exe = self.executable()
        if exe is None:
            return {
                "ok": False,
                "status": "BLOCKED_NOT_INSTALLED",
                "agent": self.name,
                "executable": None,
                "version": None,
                "detail": "gemini not found on PATH",
            }
        result = run_process([exe, "--version"], timeout=timeout, env=self._env)
        if result.spawn_error:
            return {
                "ok": False,
                "status": "BLOCKED_PROBE_FAILED",
                "agent": self.name,
                "executable": exe,
                "version": None,
                "detail": f"could not start gemini: {result.spawn_error}",
            }
        if result.timed_out:
            return {
                "ok": False,
                "status": "BLOCKED_PROBE_TIMEOUT",
                "agent": self.name,
                "executable": exe,
                "version": None,
                "detail": f"gemini --version timed out after {timeout}s",
            }
        combined = f"{result.stdout}\n{result.stderr}"
        match = _VERSION_RE.search(combined)
        if match is None:
            return {
                "ok": False,
                "status": "BLOCKED_PROBE_FAILED",
                "agent": self.name,
                "executable": exe,
                "version": None,
                "detail": f"unrecognised gemini --version output: {snippet(combined)}",
            }
        return {
            "ok": True,
            "status": "READY",
            "agent": self.name,
            "executable": exe,
            "version": match.group(1).rstrip("."),
            "detail": "gemini CLI available",
        }

    # -- session store -----------------------------------------------------

    def _session_file(self, session_id: str | None) -> Path | None:
        if not safe_session_id(session_id):
            return None
        # 0.74.1 names the file session-<ts>-<uuid8>.jsonl
        short = session_id[:8]
        if len(short) < 8:
            return None
        matches = list((self.store_root / "tmp").glob(f"*/chats/session-*-{short}.jsonl"))
        for candidate in matches:
            header = self._read_header(candidate)
            if isinstance(header, dict) and isinstance(header.get("sessionId"), str):
                if header["sessionId"] != session_id:
                    continue
            return candidate
        return None

    @staticmethod
    def _read_header(path: Path) -> dict | None:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                first = handle.readline()
        except OSError:
            return None
        try:
            loaded = json.loads(first)
        except json.JSONDecodeError:
            return None
        if isinstance(loaded, dict) and "sessionId" in loaded:
            return loaded
        return None

    def _session_cwd(self, session_id: str | None) -> str | None:
        path = self._session_file(session_id)
        if path is None:
            return None
        # .../.gemini/tmp/<slug>/chats/session-*.jsonl
        slug = path.parent.parent.name
        registry = self.store_root / "projects.json"
        try:
            data = json.loads(registry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        projects = data.get("projects") if isinstance(data, dict) else None
        if isinstance(projects, dict):
            for raw_path, value in projects.items():
                if value == slug and isinstance(raw_path, str):
                    return raw_path
        return None

    # -- five verbs --------------------------------------------------------

    def list_sessions(self, cwd: str | os.PathLike | None = None, *, timeout: float = 30.0) -> list[dict]:
        target = Path(cwd) if cwd is not None else Path.cwd()
        if not target.is_dir():
            raise AdapterError(f"cwd does not exist: {target}")
        exe = self.executable()
        if exe is None:
            raise AdapterError("gemini not found on PATH")
        result = run_process([exe, "--list-sessions"], cwd=target, timeout=timeout, env=self._env)
        if result.spawn_error:
            raise AdapterError(f"could not start gemini: {result.spawn_error}")
        if result.timed_out:
            raise AdapterError(f"gemini --list-sessions timed out after {timeout}s")
        sessions: list[dict] = []
        for line in result.stdout.splitlines():
            match = _SESSION_LINE.match(line)
            if not match:
                continue
            session_id = match.group("sid")
            when = match.group("when").strip()
            current = when.lower().endswith(", current")
            if current:
                when = when[: -len(", current")].strip()
            session_file = self._session_file(session_id)
            sessions.append(
                {
                    "session_id": session_id,
                    "title": match.group("title").strip(),
                    "when": when,
                    "current": current,
                    "updated_at": iso_from_timestamp(session_file.stat().st_mtime) if session_file else None,
                    "source": "gemini",
                }
            )
        if not sessions and "No previous sessions found" in (result.stdout or ""):
            return []
        if not sessions and result.exit_code not in (0, None):
            detail = snippet(clean_stderr(result.stderr) or result.stdout)
            raise AdapterError(f"gemini --list-sessions failed (exit {result.exit_code}): {detail}")
        return sessions

    def _model_args(self) -> list[str]:
        return ["--model", self._model] if self._model else []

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
            return {**base, "error": "gemini not found on PATH"}
        if session_id is not None and not safe_session_id(session_id):
            return {
                **base,
                "error": (
                    "invalid session id: gemini cannot resolve it; use the uuid "
                    "returned by the create call or list_sessions()"
                ),
            }
        if cwd is None:
            cwd = self._session_cwd(session_id) or str(Path.cwd())
        argv = [exe, "-p", prompt, "--output-format", "json", "--skip-trust"]
        if session_id:
            argv += ["--resume", session_id]
        argv += self._model_args()
        result = run_process(argv, cwd=cwd, timeout=timeout, env=self._env)
        base["exit_code"] = result.exit_code
        base["duration_s"] = round(result.duration_s, 3)
        if result.spawn_error:
            return {**base, "receipt": "FAILED", "error": f"could not start gemini: {result.spawn_error}"}
        if result.timed_out:
            return {
                **base,
                "receipt": "UNKNOWN",
                "error": f"gemini timed out after {timeout}s; outcome unknown, do not auto-retry",
            }
        data = parse_last_json_object(result.stdout)
        if data is not None:
            candidate = data.get("session_id")
            resolved_sid = (
                candidate
                if isinstance(candidate, str) and safe_session_id(candidate)
                else session_id
            )
            error = data.get("error")
            if error:
                if isinstance(error, dict):
                    message = str(error.get("message") or error.get("type") or "gemini reported an error")
                else:
                    message = str(error)
                return {
                    **base,
                    "receipt": "FAILED",
                    "session_id": resolved_sid,
                    "error": message,
                }
            text = data.get("response")
            if not isinstance(text, str):
                text = extract_text(text)
            receipt = "VISIBLE" if text.strip() else "DELIVERED"
            out = {**base, "receipt": receipt, "text": text, "session_id": resolved_sid}
            tokens = self._stats_tokens(data.get("stats"))
            if tokens is not None:
                out["tokens"] = tokens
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
                f"gemini returned no structured result (exit {result.exit_code}): "
                f"{snippet(combined)}; outcome unknown, do not auto-retry"
            ),
        }

    @staticmethod
    def _stats_tokens(stats: Any) -> int | None:
        """Sum the token totals reported under ``stats.models`` (best effort)."""
        if not isinstance(stats, dict):
            return None
        models = stats.get("models")
        if not isinstance(models, dict):
            return None
        total = 0
        seen = False
        for entry in models.values():
            if not isinstance(entry, dict):
                continue
            tokens = entry.get("tokens")
            if isinstance(tokens, dict) and isinstance(tokens.get("total"), (int, float)):
                total += int(tokens["total"])
                seen = True
                continue
            roles = entry.get("roles")
            if isinstance(roles, dict):
                for role in roles.values():
                    if isinstance(role, dict) and isinstance(role.get("tokens"), dict):
                        value = role["tokens"].get("total")
                        if isinstance(value, (int, float)):
                            total += int(value)
                            seen = True
        return total if seen else None

    def send(
        self,
        session_id: str,
        text: str,
        cwd: str | os.PathLike | None = None,
        timeout: float = 180.0,
    ) -> dict:
        """gemini has no queue primitive; send is a synchronous resume."""
        return self.resume(session_id, text, cwd=cwd, timeout=timeout)

    @staticmethod
    def _content_text(content: Any) -> str:
        """Flatten gemini content, dropping ``thought: true`` reasoning parts."""
        if isinstance(content, str):
            return content
        if isinstance(content, dict):
            return GeminiAdapter._content_text([content])
        if isinstance(content, (list, tuple)):
            parts: list[str] = []
            for part in content:
                if isinstance(part, str):
                    if part:
                        parts.append(part)
                elif isinstance(part, dict):
                    if part.get("thought") is True:
                        continue
                    text = part.get("text")
                    if isinstance(text, str) and text:
                        parts.append(text)
            return "\n".join(parts)
        return ""

    def read(self, session_id: str) -> dict:
        path = self._session_file(session_id)
        if path is None:
            return {"text": "", "at": None, "found": False}
        messages: list[dict] = []
        by_id: dict[str, int] = {}
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    if "$patch" in record:
                        patch = record.get("$patch")
                        updates = patch.get("updates") if isinstance(patch, dict) else None
                        for update in updates or []:
                            if not isinstance(update, dict):
                                continue
                            index = by_id.get(update.get("id"))
                            if index is not None and "content" in update:
                                messages[index]["content"] = update["content"]
                        continue
                    if "$rewindTo" in record:
                        target = record.get("$rewindTo")
                        if isinstance(target, str) and target in by_id:
                            cut = by_id[target] + 1
                            for dropped in messages[cut:]:
                                by_id.pop(dropped.get("id"), None)
                            del messages[cut:]
                        continue
                    if "$set" in record:
                        continue
                    if record.get("type") in ("user", "gemini"):
                        message_id = record.get("id")
                        if isinstance(message_id, str) and message_id:
                            by_id[message_id] = len(messages)
                        messages.append(record)
        except OSError:
            return {"text": "", "at": None, "found": False}
        for record in reversed(messages):
            if record.get("type") != "gemini":
                continue
            text = self._content_text(record.get("content"))
            at = record.get("timestamp") or iso_from_timestamp(path.stat().st_mtime)
            return {"text": text, "at": at, "found": True}
        return {"text": "", "at": iso_from_timestamp(path.stat().st_mtime), "found": True}

    def observe(self, session_id: str | None, cwd: str | os.PathLike | None = None) -> dict:
        path = self._session_file(session_id)
        pids = find_session_processes(session_id, exe_hints=("node", "gemini"))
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