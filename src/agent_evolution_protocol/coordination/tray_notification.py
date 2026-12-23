"""TASK-010B: optional, decoupled tray notification (never a coordination gate).

Core coordination writes a redacted notification request file that the tray
controller may display.  An optional ``use_balloon=True`` path launches a
strictly resolved PowerShell 7 one-shot balloon with a short timeout; any
failure degrades to ``{"ok": False, "degraded": True}`` and is never allowed to
block or fail the handoff loop.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from . import powershell7

SCHEMA = "aep-tray-notification-v1"
BASE_DIR = "tray-notifications"


def _utc() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _redact(plan: dict) -> tuple[str, str]:
    event_id = str(plan.get("event_id", ""))[:80]
    reason = str(plan.get("yield_reason", ""))[:40] or "handoff"
    title = f"AEP 交接提醒｜{reason}"
    body = f"事件 {event_id} 已生成交接快照，请人工或授权 agent 复核。"
    return title, body


def notify(plan: dict, *, coord_root: str | os.PathLike | None = None,
           use_balloon: bool = False, timeout_s: float = 2.0) -> dict[str, Any]:
    """Best-effort notification; never raises, never mutates coordination state."""
    try:
        title, body = _redact(plan)
        payload = {
            "schema": SCHEMA,
            "at": _utc(),
            "event_id": str(plan.get("event_id", "")),
            "yield_reason": str(plan.get("yield_reason", "")),
            "title": title,
            "body": body,
            "candidate_count": len(plan.get("candidates") or []),
        }
        if coord_root is None:
            return {"ok": False, "degraded": True, "reason": "coord_root_missing"}
        folder = Path(coord_root) / BASE_DIR
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{str(plan.get('event_id', 'unknown')).replace(os.sep, '_')[:80]}.json"
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
        result: dict[str, Any] = {"ok": True, "degraded": False, "mode": "file_request",
                                  "path": str(target)}
        if use_balloon:
            script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                f"$n.ShowBalloonTip(3000, '{title}', '{body}', "
                "[System.Windows.Forms.ToolTipIcon]::Info); $n.Dispose()"
            )
            argv = [powershell7.resolve_pwsh7(), "-NoLogo", "-NoProfile",
                    "-NonInteractive", "-Command", script]
            completed = subprocess.run(argv, capture_output=True, text=True,
                                       timeout=timeout_s, check=False)
            result["balloon_exit"] = completed.returncode
            result["ok"] = completed.returncode == 0
            result["degraded"] = not result["ok"]
        return result
    except Exception as exc:  # noqa: BLE001 - notification is strictly optional
        return {"ok": False, "degraded": True, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}


def read_pending(coord_root: str | os.PathLike) -> list[dict]:
    folder = Path(coord_root) / BASE_DIR
    if not folder.is_dir():
        return []
    rows = []
    for path in sorted(folder.glob("*.json")):
        try:
            rows.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return rows
