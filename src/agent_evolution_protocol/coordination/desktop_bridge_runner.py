"""Structured physical-delivery bridge: observer -> safety gate -> input -> receipt.

This is the reference implementation the wake adapters wrap.  One call performs
the whole controlled delivery and prints a single JSON object that
:func:`wake_daemon.structured_wake_evidence` understands (``before_probe``,
``after_probe``, ``marker``, ``action``, ``dispatched``, ``expected_hwnd``), so
``physical_delivery.build_receipt`` can grade it as ``DELIVERY_VERIFIED``,
``DISPATCHED`` or ``FAILED`` without guessing.

Order of operations (never skipped, never reordered):

1. observe ``before_probe`` with :mod:`windows_observer` (read-only);
2. force the payload through :func:`safety_gate.evaluate_plan_step` in managed
   mode (``smart`` or ``always``; ``turbo`` is refused).  ``deny`` never
   dispatches; ``confirm`` needs a one-time ``approvals.consume_token`` token
   and still never dispatches when it is missing, wrong-scoped or replayed;
3. with ``apply=False`` (the default ``--dry-run``) stop here: nothing is
   written to the clipboard, focused or typed;
4. with ``apply=True``: controlled clipboard write -> focus target window ->
   Ctrl+V -> Enter -> settle sleep;
5. observe ``after_probe`` and grade with
   :func:`physical_delivery.build_receipt`.

The safety gate judges the *payload text* (including the terminal-window floor
and high-risk/sensitive confirm rules).  Ctrl+V/Enter are fixed transport keys
for that already-approved payload, not a separate action, so ordinary wake
messages can be delivered unattended while terminals, secrets and risky verbs
still stop for a person.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import time
from typing import Any, Callable, Mapping

from . import approvals, physical_delivery, safety_gate, windows_observer

SCHEMA = "aep-desktop-bridge-v1"

DEFAULT_POLICY = "smart"  # matches policy_executor.RECOMMENDED_SAFETY_POLICY
DEFAULT_SETTLE_SECONDS = 0.6
MANAGED_POLICIES = ("smart", "always")

STATUS_DRY_RUN = "DRY_RUN"
STATUS_SAFETY_DENY = "SAFETY_DENY"
STATUS_NEEDS_CONFIRMATION = "NEEDS_CONFIRMATION"

STEP_INDEX = 0


def _iso(now: object = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.isoformat()
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), timezone.utc).isoformat()
    return str(now)


# --------------------------------------------------------------------------- #
# default Windows input primitives (all injectable, all fail closed)
# --------------------------------------------------------------------------- #
def _write_clipboard(text: str) -> bool:
    """Replace the clipboard with *text* (CF_UNICODETEXT). Windows only."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalLock.restype = wintypes.LPVOID
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        opened = False
        for _ in range(10):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.05)
        if not opened:
            return False
        try:
            user32.EmptyClipboard()
            data = (str(text) + "\0").encode("utf-16-le")
            handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not handle:
                return False
            pointer = kernel32.GlobalLock(handle)
            if not pointer:
                return False
            try:
                ctypes.memmove(pointer, data, len(data))
            finally:
                kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(CF_UNICODETEXT, handle):
                return False
            return True
        finally:
            user32.CloseClipboard()
    except Exception:  # noqa: BLE001 - a failed driver write is "not dispatched"
        return False


def _find_window_by_title(fragment: str) -> int | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        needle = str(fragment or "").strip().lower()
        if not needle:
            return None
        found: list[int] = []
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _callback(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            if needle in buffer.value.lower():
                found.append(int(hwnd))
                return False
            return True

        user32.EnumWindows(enum_proc(_callback), 0)
        return found[0] if found else None
    except Exception:  # noqa: BLE001
        return None


def _focus_window(hwnd: int | None, window: str = "") -> bool:
    """Bring the target window to the foreground and verify it is in front."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        target: int | None = None
        if isinstance(hwnd, int) and not isinstance(hwnd, bool):
            target = hwnd
        if target is None and window:
            target = _find_window_by_title(window)
        if target is None or not user32.IsWindow(target):
            return False
        if user32.IsIconic(target):
            user32.ShowWindow(target, 9)  # SW_RESTORE
        user32.SetForegroundWindow(target)
        return bool(user32.GetForegroundWindow() == target)
    except Exception:  # noqa: BLE001
        return False


def _send_key_combo(modifiers: tuple[int, ...], key: int) -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        keyeventf_keyup = 0x0002
        for vk in modifiers:
            user32.keybd_event(vk, 0, 0, 0)
        user32.keybd_event(key, 0, 0, 0)
        user32.keybd_event(key, 0, keyeventf_keyup, 0)
        for vk in reversed(modifiers):
            user32.keybd_event(vk, 0, keyeventf_keyup, 0)
        return True
    except Exception:  # noqa: BLE001
        return False


def _paste() -> bool:
    """Ctrl+V."""
    return _send_key_combo((0x11,), 0x56)


def _press_enter() -> bool:
    return _send_key_combo((), 0x0D)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _safe_observe(observer: Callable[[], Mapping[str, Any]] | None) -> dict[str, Any] | None:
    if observer is None:
        return None
    try:
        value = observer()
    except Exception:  # noqa: BLE001 - a failed observation is unknown, not empty
        return None
    return dict(value) if isinstance(value, Mapping) else None


def _default_observer(expected_hwnd: int | None) -> Callable[[], dict[str, Any]]:
    kwargs: dict[str, Any] = {}
    if expected_hwnd is not None:
        kwargs["hwnd"] = expected_hwnd
    return windows_observer.make_probe(**kwargs)


def _call_driver(fn: Callable[..., Any], *args: Any) -> bool:
    try:
        result = fn(*args)
    except Exception:  # noqa: BLE001 - driver failure is a dispatch failure
        return False
    return result is not False


def _confirmation_block(decision: Mapping[str, Any], *, task: str, window: str,
                        text: str) -> dict[str, Any]:
    from .policy_executor import Step, confirmation_block

    step = Step(index=STEP_INDEX, action="type", operation="type", arguments={"text": text})
    return confirmation_block(step, dict(decision), task=task, window=window)


def _result(*, agent: str, marker: str, expected_hwnd: int | None, window: str,
            policy: str, apply: bool, task: str, approval_id: str,
            status: str, dispatched: bool, error: str,
            before: Mapping[str, Any] | None, after: Mapping[str, Any] | None,
            decision: Mapping[str, Any] | None, receipt: Mapping[str, Any],
            confirmation: Mapping[str, Any] | None = None,
            approval_consumption: Mapping[str, Any] | None = None,
            approval_error: str = "", extra: Mapping[str, Any] | None = None,
            now: object = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "status": status,
        "agent": agent,
        "action": "type",
        "dispatched": bool(dispatched),
        "error": str(error or ""),
        "before_probe": dict(before) if isinstance(before, Mapping) else None,
        "after_probe": dict(after) if isinstance(after, Mapping) else None,
        "marker": marker,
        "expected_hwnd": expected_hwnd,
        "window": window,
        "policy": policy,
        "dry_run": not apply,
        "task": task,
        "approval_id": approval_id or None,
        "approval_consumed": dict(approval_consumption) if isinstance(approval_consumption, Mapping) else None,
        "approval_error": approval_error,
        "safety": dict(decision) if isinstance(decision, Mapping) else None,
        "confirmation": dict(confirmation) if isinstance(confirmation, Mapping) else None,
        "delivery": dict(receipt),
        "at": _iso(now),
    }
    if extra:
        payload.update(extra)
    return payload


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def run_bridge(root: str | os.PathLike, *, agent: str, text: str,
               marker: str = "", window: str = "",
               expected_hwnd: int | None = None,
               apply: bool = False, policy: str = DEFAULT_POLICY,
               settle_seconds: float = DEFAULT_SETTLE_SECONDS,
               observer: Callable[[], Mapping[str, Any]] | None = None,
               focus: Callable[..., Any] | None = None,
               clipboard: Callable[[str], Any] | None = None,
               paste: Callable[[], Any] | None = None,
               send_key: Callable[[], Any] | None = None,
               sleep: Callable[[float], Any] | None = None,
               platform: str | None = None,
               task: str = "", approval_id: str = "",
               now: object = None) -> dict[str, Any]:
    """Run one gated delivery and return the structured wake receipt.

    ``apply=False`` is a safe preview: the observer runs (read-only) and the
    safety gate decides, but no clipboard write, focus, key or sleep happens and
    no approval token is consumed.  ``apply=True`` performs the controlled
    delivery.  Every side-effecting primitive is injectable for tests and for
    non-Windows hosts (defaults fail closed with ``dispatched=False``).
    """
    agent_name = str(agent or "").strip().lower()
    if not agent_name:
        raise ValueError("agent is required")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")
    policy_name = str(policy or DEFAULT_POLICY).strip().lower()
    if policy_name not in MANAGED_POLICIES:
        raise ValueError(
            f"managed delivery policy must be one of {', '.join(MANAGED_POLICIES)}; "
            f"got {policy!r}")
    try:
        settle = float(settle_seconds)
    except (TypeError, ValueError) as exc:
        raise ValueError("settle_seconds must be a number") from exc
    if settle < 0:
        raise ValueError("settle_seconds must be >= 0")
    if expected_hwnd is not None and (isinstance(expected_hwnd, bool)
                                      or not isinstance(expected_hwnd, int)
                                      or expected_hwnd <= 0):
        raise ValueError("expected_hwnd must be a positive integer or None")

    root_path = os.fspath(root)
    marker_text = str(marker or "").strip() or text.strip()
    window_name = str(window or "")
    task_name = str(task or "").strip().upper()
    approval = str(approval_id or "").strip()

    probe = observer if observer is not None else _default_observer(expected_hwnd)
    before = _safe_observe(probe)

    # Managed mode: the payload always passes the safety gate, dry-run or not.
    decision = safety_gate.evaluate_plan_step(
        "type", {"text": text}, policy=policy_name, platform=platform,
        window=window_name or None)
    action = str((decision or {}).get("action") or safety_gate.DENY)
    reason = str((decision or {}).get("reason") or "gate_error")

    def _receipt(dispatched: bool, error: str, after: Mapping[str, Any] | None) -> dict[str, Any]:
        return physical_delivery.build_receipt(
            action="type", dispatched=dispatched, error=error,
            before=before, after=after, marker=marker_text,
            expected_hwnd=expected_hwnd)

    # 1. Hard deny: never dispatch, never prompt, never waive.
    if action == safety_gate.DENY:
        error = f"SAFETY_DENY:{reason}"
        return _result(
            agent=agent_name, marker=marker_text, expected_hwnd=expected_hwnd,
            window=window_name, policy=policy_name, apply=apply, task=task_name,
            approval_id=approval, status=STATUS_SAFETY_DENY, dispatched=False,
            error=error, before=before, after=None, decision=decision,
            receipt=_receipt(False, error, None), now=now)

    # 2. Confirmation floor / soft confirm: a person must have approved once.
    consumption: Mapping[str, Any] | None = None
    approval_error = ""
    if action == safety_gate.CONFIRM:
        confirmation = _confirmation_block(decision or {}, task=task_name,
                                           window=window_name, text=text)
        if not apply:
            return _result(
                agent=agent_name, marker=marker_text, expected_hwnd=expected_hwnd,
                window=window_name, policy=policy_name, apply=apply, task=task_name,
                approval_id=approval, status=STATUS_NEEDS_CONFIRMATION,
                dispatched=False, error=f"NEEDS_CONFIRMATION:{reason}",
                before=before, after=None, decision=decision,
                receipt=_receipt(False, f"NEEDS_CONFIRMATION:{reason}", None),
                confirmation=confirmation,
                extra={"would_require_confirmation": True}, now=now)
        if not approval:
            error = f"NEEDS_CONFIRMATION:{reason}"
            return _result(
                agent=agent_name, marker=marker_text, expected_hwnd=expected_hwnd,
                window=window_name, policy=policy_name, apply=apply, task=task_name,
                approval_id=approval, status=STATUS_NEEDS_CONFIRMATION,
                dispatched=False, error=error, before=before, after=None,
                decision=decision, receipt=_receipt(False, error, None),
                confirmation=confirmation, now=now)
        try:
            consumption = approvals.consume_token(
                root_path, approval, task=task_name, step_index=STEP_INDEX,
                operation="type", rule=str((decision or {}).get("rule") or ""),
                actor="desktop-bridge", now=now)
        except approvals.ApprovalError as exc:
            approval_error = str(exc)
            error = f"NEEDS_CONFIRMATION:{reason}"
            return _result(
                agent=agent_name, marker=marker_text, expected_hwnd=expected_hwnd,
                window=window_name, policy=policy_name, apply=apply, task=task_name,
                approval_id=approval, status=STATUS_NEEDS_CONFIRMATION,
                dispatched=False, error=error, before=before, after=None,
                decision=decision, receipt=_receipt(False, error, None),
                confirmation=confirmation, approval_error=approval_error, now=now)

    # 3. Dry-run stops before any side effect.
    if not apply:
        return _result(
            agent=agent_name, marker=marker_text, expected_hwnd=expected_hwnd,
            window=window_name, policy=policy_name, apply=apply, task=task_name,
            approval_id=approval, status=STATUS_DRY_RUN, dispatched=False,
            error="", before=before, after=None, decision=decision,
            receipt=_receipt(False, "dry_run", None),
            extra={"planned": ["clipboard", "focus", "paste", "enter"]}, now=now)

    # 4. Apply: clipboard -> focus -> paste -> enter -> settle.
    write_clipboard = clipboard if clipboard is not None else _write_clipboard
    focus_fn = focus if focus is not None else _focus_window
    paste_fn = paste if paste is not None else _paste
    send_key_fn = send_key if send_key is not None else _press_enter
    sleep_fn = sleep if sleep is not None else time.sleep

    dispatched = False
    error = ""
    if not _call_driver(write_clipboard, text):
        error = "CLIPBOARD_FAILED"
    elif not _call_driver(focus_fn, expected_hwnd, window_name):
        error = "FOCUS_FAILED"
    elif not _call_driver(paste_fn):
        error = "PASTE_FAILED"
    else:
        dispatched = True
        if not _call_driver(send_key_fn):
            error = "SEND_KEY_FAILED"
    if dispatched:
        try:
            sleep_fn(settle)
        except Exception:  # noqa: BLE001 - a failed settle never hides the dispatch
            pass

    after = _safe_observe(probe) if dispatched else None
    receipt = _receipt(dispatched, error, after)
    status = str(receipt.get("state") or physical_delivery.DISPATCHED)
    return _result(
        agent=agent_name, marker=marker_text, expected_hwnd=expected_hwnd,
        window=window_name, policy=policy_name, apply=apply, task=task_name,
        approval_id=approval, status=status, dispatched=dispatched, error=error,
        before=before, after=after, decision=decision, receipt=receipt,
        approval_consumption=consumption, approval_error=approval_error, now=now)


def render_text(report: Mapping[str, Any]) -> str:
    """Short human-readable summary of one bridge receipt."""
    lines = [
        f"desktop bridge: {report.get('status')} (agent={report.get('agent')}, "
        f"dry_run={report.get('dry_run')}, dispatched={report.get('dispatched')})",
        f"marker: {report.get('marker')}",
        f"delivery: {report.get('delivery', {}).get('state')} "
        f"reason={report.get('delivery', {}).get('reason')}",
    ]
    if report.get("error"):
        lines.append(f"error: {report.get('error')}")
    safety = report.get("safety") or {}
    if safety:
        lines.append(f"safety: {safety.get('action')} reason={safety.get('reason')} "
                     f"rule={safety.get('rule')} floor={safety.get('floor')}")
    return "\n".join(lines)


__all__ = [
    "SCHEMA", "DEFAULT_POLICY", "DEFAULT_SETTLE_SECONDS", "MANAGED_POLICIES",
    "STATUS_DRY_RUN", "STATUS_SAFETY_DENY", "STATUS_NEEDS_CONFIRMATION",
    "run_bridge", "render_text",
]
