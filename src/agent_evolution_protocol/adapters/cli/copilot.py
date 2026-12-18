"""copilot CLI adapter (slice 0).

Verified on this host against GitHub Copilot CLI 1.0.124-3 (2026-12-18):

* ``-p "<prompt>" --output-format json`` emits JSONL events:
  ``session.start`` (``data.sessionId``), ``assistant.message``
  (``data.content``), ``result`` (``exitCode``, ``sessionId``);
* ``--resume <id>`` continues the session and emits ``assistant.message`` plus
  ``result`` (no second ``session.start``);
* there is no list subcommand, so ``list_sessions`` reads the on-disk store
  ``~/.copilot/session-state/<uuid>/events.jsonl``.

The ``result`` event's ``sessionId`` is **redacted** by the CLI (one character
replaced with ``******``, e.g. ``fec389******8-58e0-...``).  It is not a valid
path component, so feeding it back to ``--resume`` makes ``resume-auto-cd``
fail with ``os error 123`` and the lookup answer ``No session, task, or name
matched``.  Only ``session.start.data.sessionId`` (or the id the caller already
holds) may be treated as the session identity.

The CLI also redacts secret-looking spans in the *stdout* stream (``******``)
while the on-disk ``events.jsonl`` keeps the raw characters, so a streamed
answer is restored from the store when the two line up chunk by chunk.

Non-interactive ``-p`` mode cannot ask for approval, so **every tool request
without an allow rule is denied**: the model answers from priors and never
reads the working directory (observed 2026-12-18: a README question was
answered about an unrelated project).  ``resume`` therefore passes a
least-privilege ``--allow-tool=read`` by default; extra rules can be granted
with ``AEP_COPILOT_ALLOW_TOOLS`` (comma separated, e.g. ``read,write`` or
``read,shell(git status)``; ``none`` passes no grant at all).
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
    iter_json_lines,
    looks_like_refusal,
    safe_session_id,
)

_VERSION_RE = re.compile(r"Copilot CLI\s+([0-9][0-9A-Za-z.\-]*)")

#: Least privilege that lets an unattended run see the workspace at all.
_DEFAULT_ALLOW_TOOLS = ("read",)
_ALLOW_TOOLS_ENV = "AEP_COPILOT_ALLOW_TOOLS"


def _clean_session_id(value: object) -> str | None:
    """Return *value* when it can be handed back to ``--resume``.

    The ``result`` event carries a redacted id (``******``) that is not a
    valid path component; only a value passing ``safe_session_id`` is trusted.
    """
    if isinstance(value, str) and safe_session_id(value):
        return value
    return None


_REDACTION = "******"


def _restore_redacted(text: str, stored: str | None) -> str | None:
    """Return *stored* when it is the unredacted twin of *text*.

    The stdout stream replaces secret-looking spans with ``******`` while the
    on-disk session store keeps the raw characters.  The store copy is only
    accepted when every literal chunk of the streamed text appears in order,
    so a stale message from an earlier turn can never be substituted.
    """
    if _REDACTION not in text or not stored:
        return None
    chunks = [part for part in text.split(_REDACTION) if part]
    if not chunks:
        return None
    cursor = 0
    for chunk in chunks:
        index = stored.find(chunk, cursor)
        if index < 0:
            return None
        cursor = index + len(chunk)
    return stored


class CopilotAdapter:
    name = "copilot"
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
        return self._home / ".copilot" / "session-state"

    def executable(self) -> str | None:
        return resolve_executable(self._executable or "copilot")

    def probe(self, *, timeout: float = 20.0) -> dict:
        exe = self.executable()
        if exe is None:
            return {
                "ok": False,
                "status": "BLOCKED_NOT_INSTALLED",
                "agent": self.name,
                "executable": None,
                "version": None,
                "detail": "copilot not found on PATH",
            }
        result = run_process([exe, "--version"], timeout=timeout, env=self._env)
        if result.spawn_error:
            return {
                "ok": False,
                "status": "BLOCKED_PROBE_FAILED",
                "agent": self.name,
                "executable": exe,
                "version": None,
                "detail": f"could not start copilot: {result.spawn_error}",
            }
        if result.timed_out:
            return {
                "ok": False,
                "status": "BLOCKED_PROBE_TIMEOUT",
                "agent": self.name,
                "executable": exe,
                "version": None,
                "detail": f"copilot --version timed out after {timeout}s",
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
                "detail": f"unrecognised copilot --version output: {snippet(combined)}",
            }
        return {
            "ok": True,
            "status": "READY",
            "agent": self.name,
            "executable": exe,
            "version": match.group(1).rstrip("."),
            "detail": "copilot CLI available",
        }

    # -- session store -----------------------------------------------------

    def _events_file(self, session_id: str | None) -> Path | None:
        if not safe_session_id(session_id):
            return None
        candidate = self.store_root / session_id / "events.jsonl"
        return candidate if candidate.is_file() else None

    def _session_cwd(self, session_id: str | None) -> str | None:
        path = self._events_file(session_id)
        if path is None:
            return None
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for _, line in zip(range(200), handle):
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    data = record.get("data")
                    if not isinstance(data, dict):
                        continue
                    context = data.get("context")
                    if isinstance(context, dict) and isinstance(context.get("cwd"), str):
                        return context["cwd"]
                    if isinstance(data.get("cwd"), str):
                        return data["cwd"]
        except OSError:
            return None
        return None

    @staticmethod
    def _summarize(events_path: Path, session_dir_name: str) -> dict:
        session_id = session_dir_name
        cwd: str | None = None
        title: str | None = None
        start_time: str | None = None
        try:
            with events_path.open("r", encoding="utf-8", errors="replace") as handle:
                for _, line in zip(range(300), handle):
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    kind = record.get("type")
                    data = record.get("data")
                    if not isinstance(data, dict):
                        continue
                    if kind == "session.start":
                        if isinstance(data.get("sessionId"), str):
                            session_id = data["sessionId"]
                        start_time = data.get("startTime") or start_time
                        context = data.get("context")
                        if isinstance(context, dict) and isinstance(context.get("cwd"), str):
                            cwd = context["cwd"]
                    elif kind in ("session.context_changed", "session.resume"):
                        context = data.get("context")
                        if isinstance(context, dict) and isinstance(context.get("cwd"), str):
                            cwd = context["cwd"]
                        elif isinstance(data.get("cwd"), str):
                            cwd = data["cwd"]
                    elif kind == "user.message" and title is None:
                        text = extract_text(data.get("content"))
                        if text.strip():
                            title = " ".join(text.split())[:80]
        except OSError:
            pass
        return {
            "session_id": session_id,
            "title": title or "(untitled)",
            "cwd": cwd,
            "start_time": start_time,
            "updated_at": iso_from_timestamp(events_path.stat().st_mtime),
            "source": "copilot.session-state",
            "_mtime": events_path.stat().st_mtime,
        }

    # -- five verbs --------------------------------------------------------

    def list_sessions(self, cwd: str | os.PathLike | None = None) -> list[dict]:
        if not self.store_root.is_dir():
            return []
        wanted = normalize_path(cwd) if cwd is not None else None
        found: list[dict] = []
        for events_path in self.store_root.glob("*/events.jsonl"):
            summary = self._summarize(events_path, events_path.parent.name)
            if wanted is not None:
                if not summary["cwd"] or normalize_path(summary["cwd"]) != wanted:
                    continue
            found.append(summary)
        found.sort(key=lambda item: item["_mtime"], reverse=True)
        for item in found:
            item.pop("_mtime", None)
        return found

    def _allow_tool_args(self) -> list[str]:
        """Tool grants for ``-p``; without one the CLI denies every tool."""
        raw = self._env.get(_ALLOW_TOOLS_ENV)
        if raw is None:
            rules = list(_DEFAULT_ALLOW_TOOLS)
        else:
            rules = [part.strip() for part in str(raw).split(",") if part.strip()]
            if [rule.lower() for rule in rules] == ["none"]:
                rules = []
        return [f"--allow-tool={rule}" for rule in rules]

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
            return {**base, "error": "copilot not found on PATH"}
        if session_id is not None and not safe_session_id(session_id):
            return {
                **base,
                "error": (
                    "invalid session id: copilot cannot resolve it (redacted ids "
                    "such as 'abc******def' fail with resume-auto-cd os error 123); "
                    "use the id from session.start or list_sessions()"
                ),
            }
        if cwd is None:
            cwd = self._session_cwd(session_id) or str(Path.cwd())
        argv = [exe, "-p", prompt]
        if session_id:
            argv += ["--resume", session_id]
        argv += self._allow_tool_args()
        argv += ["--output-format", "json"]
        result = run_process(argv, cwd=cwd, timeout=timeout, env=self._env)
        base["exit_code"] = result.exit_code
        base["duration_s"] = round(result.duration_s, 3)
        if result.spawn_error:
            return {**base, "receipt": "FAILED", "error": f"could not start copilot: {result.spawn_error}"}
        if result.timed_out:
            return {
                **base,
                "receipt": "UNKNOWN",
                "error": f"copilot timed out after {timeout}s; outcome unknown, do not auto-retry",
            }

        resolved_sid = session_id
        assistant_texts: list[str] = []
        result_event: dict | None = None
        errors: list[str] = []
        for event in iter_json_lines(result.stdout):
            kind = event.get("type")
            data = event.get("data")
            if kind == "session.start" and isinstance(data, dict):
                candidate = _clean_session_id(data.get("sessionId"))
                if candidate:
                    resolved_sid = candidate
            elif kind == "assistant.message" and isinstance(data, dict):
                text = extract_text(data.get("content"))
                if text.strip():
                    assistant_texts.append(text)
            elif kind == "result":
                result_event = event
                # result.sessionId is redacted by the CLI; never let it
                # overwrite a real id, only fill a gap when nothing else known.
                if resolved_sid is None:
                    candidate = _clean_session_id(event.get("sessionId"))
                    if candidate:
                        resolved_sid = candidate
            elif kind in ("error", "session.error") or isinstance(event.get("error"), str):
                errors.append(str(event.get("error") or event.get("message") or kind))

        text = assistant_texts[-1] if assistant_texts else ""
        if _REDACTION in text and resolved_sid:
            stored = self.read(resolved_sid)
            if stored.get("found"):
                restored = _restore_redacted(text, stored.get("text"))
                if restored is not None:
                    text = restored
        if result_event is not None:
            cli_exit = result_event.get("exitCode")
            if isinstance(cli_exit, int) and cli_exit != 0:
                detail = "; ".join(errors) or snippet(result.stdout) or snippet(result.stderr)
                return {
                    **base,
                    "receipt": "FAILED",
                    "text": text,
                    "session_id": resolved_sid,
                    "exit_code": cli_exit,
                    "error": f"copilot result exitCode {cli_exit}: {detail}",
                }
            receipt = "VISIBLE" if text.strip() else "DELIVERED"
            out = {**base, "receipt": receipt, "text": text, "session_id": resolved_sid}
            if isinstance(cli_exit, int):
                out["exit_code"] = cli_exit
            return out
        if text.strip():
            return {**base, "receipt": "VISIBLE", "text": text, "session_id": resolved_sid}
        if errors:
            return {
                **base,
                "receipt": "FAILED",
                "session_id": resolved_sid,
                "error": snippet("; ".join(errors)),
            }
        stderr_clean = clean_stderr(result.stderr)
        combined = "\n".join(part for part in (stderr_clean, result.stdout.strip()) if part)
        refusal = looks_like_refusal(combined)
        if refusal:
            return {**base, "receipt": "FAILED", "error": snippet(refusal)}
        return {
            **base,
            "receipt": "UNKNOWN",
            "error": (
                f"copilot returned no structured result (exit {result.exit_code}): "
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
        """copilot has no queue primitive; send is a synchronous resume."""
        return self.resume(session_id, text, cwd=cwd, timeout=timeout)

    def read(self, session_id: str) -> dict:
        path = self._events_file(session_id)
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
                    if record.get("type") != "assistant.message":
                        continue
                    data = record.get("data")
                    if not isinstance(data, dict):
                        continue
                    candidate = extract_text(data.get("content"))
                    if candidate.strip():
                        text = candidate
                        at = record.get("timestamp") or at
        except OSError:
            return {"text": "", "at": None, "found": False}
        return {"text": text, "at": at or iso_from_timestamp(path.stat().st_mtime), "found": True}

    def observe(self, session_id: str | None, cwd: str | os.PathLike | None = None) -> dict:
        path = self._events_file(session_id)
        pids = find_session_processes(session_id, exe_hints=("copilot", "node"))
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
