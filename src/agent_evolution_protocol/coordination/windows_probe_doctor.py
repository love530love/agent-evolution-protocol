"""Read-only Windows environment diagnostics for unattended agent delivery.

``aep doctor --windows-probe`` answers the practical question before a long
unattended run: will UIA or OCR be able to observe the target window, can the
clipboard be read, which PowerShell execution policy is active, and is
``shared/roles.json`` healthy enough for commander/catfish selection?

Every check is read-only and injectable (tests never spawn PowerShell or touch
a desktop).  Missing optional components are reported with a concrete fix
instead of raising.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable

from . import roles_scaffold

SCHEMA = "aep-doctor-windows-probe-v1"


def _result(value: Any) -> dict:
    if isinstance(value, dict):
        return {"ok": bool(value.get("ok")), "detail": value.get("detail", ""),
                "fix": str(value.get("fix") or "")}
    if isinstance(value, bool):
        return {"ok": value, "detail": "", "fix": ""}
    return {"ok": False, "detail": str(value or ""), "fix": ""}


def _default_uia() -> dict:
    try:
        import uiautomation  # noqa: F401
    except Exception:  # noqa: BLE001
        return {"ok": False, "detail": "uiautomation not installed",
                "fix": "pip install uiautomation  # Layer 1 composer/conversation text"}
    return {"ok": True, "detail": "uiautomation importable"}


def _default_ocr() -> dict:
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except Exception:  # noqa: BLE001
        return {"ok": False, "detail": "rapidocr_onnxruntime not installed",
                "fix": "pip install rapidocr_onnxruntime  # Layer 2 OCR fallback"}
    return {"ok": True, "detail": "rapidocr_onnxruntime importable"}


def _default_screenshot() -> dict:
    if os.name != "nt":
        return {"ok": False, "detail": "not Windows", "fix": "screenshots require Windows"}
    try:
        from PIL import ImageGrab  # noqa: F401
    except Exception:  # noqa: BLE001
        return {"ok": False, "detail": "Pillow ImageGrab not available",
                "fix": "pip install pillow  # required for OCR screenshots"}
    return {"ok": True, "detail": "Pillow ImageGrab importable"}


def _default_clipboard() -> dict:
    if os.name != "nt":
        return {"ok": False, "detail": "not Windows", "fix": "clipboard probe is Windows-only"}
    try:
        import ctypes

        user32 = ctypes.windll.user32
        opened = bool(user32.OpenClipboard(None))
        if opened:
            user32.CloseClipboard()
        return {"ok": opened,
                "detail": "OpenClipboard succeeded" if opened else "OpenClipboard returned false",
                "fix": "" if opened else "another process may hold the clipboard; retry or close clipboard managers"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"clipboard error: {type(exc).__name__}",
                "fix": "run the cockpit/doctor at the same integrity level as the target window"}


def _default_powershell_policy() -> dict:
    if os.name != "nt":
        return {"ok": False, "detail": "not Windows", "fix": "PowerShell policy check is Windows-only"}
    exe = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        return {"ok": False, "detail": "PowerShell executable not found",
                "fix": "install Windows PowerShell 5.1 or PowerShell 7 (pwsh)"}
    try:
        completed = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", "Get-ExecutionPolicy"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15, check=False)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"policy query failed: {type(exc).__name__}",
                "fix": "run PowerShell manually and check Get-ExecutionPolicy"}
    policy = (completed.stdout or "").strip().splitlines()[-1].strip() if (completed.stdout or "").strip() else ""
    if not policy:
        return {"ok": False, "detail": "empty policy output", "fix": "check PowerShell manually"}
    ok = policy not in ("Restricted", "AllSigned")
    fix = "" if ok else "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned"
    return {"ok": ok, "detail": f"ExecutionPolicy={policy}", "fix": fix}


def _roles_health(root: Path) -> dict:
    path = roles_scaffold.roles_path(root)
    if not path.is_file():
        return {"ok": False, "status": "missing", "path": str(path),
                "issues": ["roles.json missing"],
                "fix": "aep workspace-init --workspace <W> --roles-scaffold --commander <agent> "
                       "or aep coord-migrate --apply --roles-scaffold"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "status": "invalid", "path": str(path),
                "issues": [f"unreadable: {type(exc).__name__}"],
                "fix": "repair or regenerate shared/roles.json with --roles-scaffold"}
    if not isinstance(data, dict):
        return {"ok": False, "status": "invalid", "path": str(path),
                "issues": ["roles.json is not an object"],
                "fix": "repair or regenerate shared/roles.json with --roles-scaffold"}
    issues: list[str] = []
    pools = data.get("pools") if isinstance(data.get("pools"), dict) else {}
    for name in ("commander", "executor", "catfish"):
        entries = pools.get(name)
        if not isinstance(entries, list) or not entries:
            issues.append(f"pools.{name} is empty")
    if not liveness_commander_declared(data):
        issues.append("no commander declared in roles/pools")
    if data.get("schema") != roles_scaffold.SCHEMA:
        issues.append("schema mismatch")
    return {"ok": not issues, "status": "ok" if not issues else "incomplete",
            "path": str(path), "issues": issues,
            "fix": "" if not issues else "edit shared/roles.json or rerun --roles-scaffold with --commander"}


def liveness_commander_declared(data: dict) -> bool:
    roles = data.get("roles") if isinstance(data.get("roles"), dict) else {}
    if any(str(value).strip().lower() == "commander" for value in roles.values()):
        return True
    pools = data.get("pools") if isinstance(data.get("pools"), dict) else {}
    commander = pools.get("commander")
    return isinstance(commander, list) and any(str(item).strip() for item in commander)


def probe(root: str | os.PathLike, *, platform: str | None = None,
          uia: Callable[[], Any] | None = None,
          ocr: Callable[[], Any] | None = None,
          screenshot: Callable[[], Any] | None = None,
          clipboard: Callable[[], Any] | None = None,
          powershell_policy: Callable[[], Any] | None = None,
          roles: Callable[[], Any] | None = None,
          now: object = None) -> dict:
    """Run the read-only Windows diagnostics and return a structured report."""
    base = Path(root)
    platform_text = str(platform or sys.platform)
    is_windows = platform_text.lower().startswith("win")
    checks: list[dict] = []
    windows_result = {"ok": is_windows,
                      "detail": f"platform={platform_text}",
                      "fix": "" if is_windows else "run on Windows 11 for unattended desktop delivery"}
    checks.append({"name": "platform", "required": True, "status": "ok" if is_windows else "unsupported",
                   **windows_result})

    def add(name: str, required: bool, fn: Callable[[], Any] | None, default: Callable[[], dict],
            fallback_fix: str = "") -> dict:
        try:
            value = fn() if fn is not None else default()
        except Exception as exc:  # noqa: BLE001
            value = {"ok": False, "detail": f"error: {type(exc).__name__}", "fix": fallback_fix}
        normalised = _result(value)
        row = {"name": name, "required": required,
               "ok": normalised["ok"],
               "status": "ok" if normalised["ok"] else "missing",
               "detail": normalised["detail"],
               "fix": normalised["fix"] or fallback_fix}
        checks.append(row)
        return row

    uia_row = add("uia", False, uia, _default_uia,
                  "pip install uiautomation")
    ocr_row = add("ocr", False, ocr, _default_ocr,
                  "pip install rapidocr_onnxruntime")
    screenshot_row = add("screenshot", False, screenshot, _default_screenshot,
                         "pip install pillow")
    clipboard_row = add("clipboard", True, clipboard, _default_clipboard,
                        "run at the same integrity level as the target window")
    policy_row = add("powershell_policy", True, powershell_policy, _default_powershell_policy,
                     "Set-ExecutionPolicy -Scope CurrentUser RemoteSigned")

    try:
        roles_value = roles() if roles is not None else _roles_health(base)
    except Exception as exc:  # noqa: BLE001 - a broken callback is an invalid config
        roles_value = {"ok": False, "status": "invalid",
                       "issues": [f"error: {type(exc).__name__}"],
                       "fix": "repair or regenerate shared/roles.json with --roles-scaffold"}
    if isinstance(roles_value, dict):
        roles_report = roles_value
    else:
        roles_report = _result(roles_value)
    roles_ok = bool(roles_report.get("ok"))
    checks.append({
        "name": "roles_json", "required": True, "ok": roles_ok,
        "status": str(roles_report.get("status") or ("ok" if roles_ok else "missing")),
        "detail": {"path": roles_report.get("path", str(roles_scaffold.roles_path(base))),
                   "issues": roles_report.get("issues", [])},
        "fix": str(roles_report.get("fix") or ""),
    })
    ok = all(row["ok"] for row in checks if row["required"])
    ready = ok and (uia_row["ok"] or ocr_row["ok"])
    guidance = [row["fix"] for row in checks if not row["ok"] and row["fix"]]
    if not (uia_row["ok"] or ocr_row["ok"]):
        guidance.append("install uiautomation (preferred) or rapidocr_onnxruntime + pillow so "
                        "physical delivery can reach DELIVERY_VERIFIED")
    if ready and not guidance:
        guidance = ["environment looks ready: start coord-watch and coord-cockpit"]
    return {
        "schema": SCHEMA,
        "at": now if isinstance(now, str) and now else datetime.now(timezone.utc).isoformat(),
        "coord_root": str(base),
        "platform": platform_text,
        "windows": is_windows,
        "ok": ok,
        "ready": ready,
        "checks": checks,
        "roles": roles_report,
        "guidance": guidance,
    }


__all__ = ["SCHEMA", "probe"]
