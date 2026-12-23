"""Physical delivery receipts: ``DISPATCHED`` is not ``DELIVERY_VERIFIED``.

A simulated click or keypress that returned without an error proves only that
the driver call completed.  It does not prove the text reached the target
conversation: the window may have lost focus, the paste may have landed in
another control, or the send key may have been swallowed.  Treating "no
exception" as an ACK is how a desktop loop reports success while the other
agent never saw a word.

This module separates the two facts explicitly:

* ``DISPATCHED`` -- the simulated operation was initiated (or the driver
  reported a generic ok).  Nothing more is claimed.
* ``DELIVERY_VERIFIED`` -- an after-state observation shows the unique marker
  in the target conversation while the target window is still the one in
  front.  Requires a marker of at least ``MIN_MARKER_CHARS`` characters and an
  actual observation; missing evidence is ``None`` (unknown), never ``True``.
* ``FAILED`` -- the driver call itself failed or never ran.

Before/after snapshots are plain dictionaries built by :func:`snapshot` or by
:func:`windows_probe` (a read-only foreground-window + clipboard observation
on Windows, all ``None`` elsewhere).  The checks are pure functions so tests
never touch a real desktop.
"""
from __future__ import annotations

import os
from typing import Any, Callable, Mapping

SCHEMA = "aep-physical-delivery-v1"

DISPATCHED = "DISPATCHED"
DELIVERY_VERIFIED = "DELIVERY_VERIFIED"
FAILED = "FAILED"
STATES = (DISPATCHED, DELIVERY_VERIFIED, FAILED)

#: A marker shorter than this cannot distinguish "arrived" from coincidence.
MIN_MARKER_CHARS = 4

#: Every check is tri-state: True / False / None (not observable).
CHECKS = (
    "after_observed",
    "target_window_present",
    "foreground_on_target",
    "composer_changed",
    "marker_in_composer",
    "marker_in_conversation",
)

_NOTE = (
    "DISPATCHED only means the simulated input call returned; DELIVERY_VERIFIED "
    "requires the marker observed in the target conversation with the target "
    "window still in front. A keypress with no error is never an ACK."
)


def snapshot(*, window_present: bool | None = None, target_hwnd: int | None = None,
             foreground_hwnd: int | None = None, window_title: str | None = None,
             composer_text: str | None = None, conversation_text: str | None = None,
             clipboard_text: str | None = None) -> dict[str, Any]:
    """Build one before/after observation with canonical keys."""
    return {
        "window_present": window_present,
        "target_hwnd": target_hwnd,
        "foreground_hwnd": foreground_hwnd,
        "window_title": window_title,
        "composer_text": composer_text,
        "conversation_text": conversation_text,
        "clipboard_text": clipboard_text,
    }


def windows_probe() -> dict[str, Any]:
    """Read-only foreground-window and clipboard snapshot (Windows only).

    Never activates, focuses or modifies a window and never writes the
    clipboard.  Off Windows, or on any failure, every field is ``None``.
    """
    if os.name != "nt":
        return snapshot()
    try:
        import ctypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        # On 64-bit Windows HWND/HGLOBAL are pointer-sized.  Leaving the
        # default c_int restype truncates them and makes wstring_at read an
        # invalid address (observed as a Windows access violation in tests).
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        user32.GetForegroundWindow.argtypes = []
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.OpenClipboard.restype = ctypes.c_int
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.CloseClipboard.restype = ctypes.c_int
        user32.CloseClipboard.argtypes = []
        user32.GetClipboardData.restype = ctypes.c_void_p
        user32.GetClipboardData.argtypes = [ctypes.c_uint]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

        hwnd = int(user32.GetForegroundWindow() or 0)
        title = ""
        if hwnd:
            length = user32.GetWindowTextLengthW(ctypes.c_void_p(hwnd))
            if length > 0:
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(ctypes.c_void_p(hwnd), buffer, length + 1)
                title = buffer.value
        clipboard = None
        CF_UNICODETEXT = 13
        if user32.OpenClipboard(None):
            try:
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if handle:
                    pointer = kernel32.GlobalLock(ctypes.c_void_p(handle))
                    if pointer:
                        try:
                            clipboard = ctypes.wstring_at(pointer)
                        finally:
                            kernel32.GlobalUnlock(ctypes.c_void_p(handle))
            finally:
                user32.CloseClipboard()
        return snapshot(
            window_present=bool(hwnd),
            target_hwnd=hwnd or None,
            foreground_hwnd=hwnd or None,
            window_title=title,
            clipboard_text=clipboard,
        )
    except Exception:  # noqa: BLE001 - unknown is honest, a guess is not
        return snapshot()


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def build_receipt(*, action: str, dispatched: bool, error: str = "",
                  before: Mapping[str, Any] | None = None,
                  after: Mapping[str, Any] | None = None,
                  marker: str = "", expected_hwnd: int | None = None) -> dict[str, Any]:
    """Turn a dispatch outcome plus before/after snapshots into a receipt."""
    marker_text = marker if isinstance(marker, str) else ""
    marker_ok = len(marker_text.strip()) >= MIN_MARKER_CHARS
    checks: dict[str, bool | None] = {name: None for name in CHECKS}
    checks["after_observed"] = after is not None

    if not dispatched:
        return {
            "schema": SCHEMA, "action": action, "state": FAILED,
            "dispatched": False, "verified": False,
            "reason": error or "not_dispatched",
            "marker_verifiable": marker_ok, "marker_length": len(marker_text),
            "checks": checks, "note": _NOTE,
        }

    if not isinstance(after, Mapping):
        return {
            "schema": SCHEMA, "action": action, "state": DISPATCHED,
            "dispatched": True, "verified": False,
            "reason": "no_after_observation",
            "marker_verifiable": marker_ok, "marker_length": len(marker_text),
            "checks": checks, "note": _NOTE,
        }

    after_hwnd = _int_or_none(after.get("target_hwnd"))
    before_map = before if isinstance(before, Mapping) else {}
    before_hwnd = _int_or_none(before_map.get("target_hwnd"))
    expected = _int_or_none(expected_hwnd)

    window_present = after.get("window_present")
    if isinstance(window_present, bool):
        checks["target_window_present"] = window_present
    elif after_hwnd is not None:
        checks["target_window_present"] = True
    if expected is not None and after_hwnd is not None and after_hwnd != expected:
        checks["target_window_present"] = False
    elif before_hwnd is not None and after_hwnd is not None and after_hwnd != before_hwnd:
        checks["target_window_present"] = False

    foreground_after = _int_or_none(after.get("foreground_hwnd"))
    foreground_before = _int_or_none(before_map.get("foreground_hwnd"))
    if foreground_after is not None:
        if expected is not None:
            checks["foreground_on_target"] = foreground_after == expected
        elif foreground_before is not None:
            checks["foreground_on_target"] = foreground_after == foreground_before
        elif after_hwnd is not None:
            checks["foreground_on_target"] = foreground_after == after_hwnd

    composer_after = after.get("composer_text")
    if isinstance(composer_after, str):
        checks["marker_in_composer"] = bool(marker_ok and marker_text in composer_after)
        composer_before = before_map.get("composer_text")
        if isinstance(composer_before, str):
            checks["composer_changed"] = composer_after != composer_before

    conversation_after = after.get("conversation_text")
    if isinstance(conversation_after, str):
        checks["marker_in_conversation"] = bool(marker_ok and marker_text in conversation_after)

    window_ok = checks["target_window_present"] is not False and checks["foreground_on_target"] is not False
    if checks["marker_in_conversation"] is True and window_ok:
        state, verified, reason = DELIVERY_VERIFIED, True, "marker_visible_in_conversation"
    else:
        state, verified = DISPATCHED, False
        if not marker_ok:
            reason = "marker_unverifiable"
        elif checks["marker_in_conversation"] is True:
            reason = "window_or_foreground_mismatch"
        elif checks["marker_in_composer"] is True:
            reason = "content_in_composer_not_sent"
        elif checks["marker_in_conversation"] is None:
            reason = "no_conversation_observation"
        else:
            reason = "marker_not_visible"

    return {
        "schema": SCHEMA, "action": action, "state": state,
        "dispatched": True, "verified": verified, "reason": reason,
        "marker_verifiable": marker_ok, "marker_length": len(marker_text),
        "checks": checks, "note": _NOTE,
    }


def _safe_probe(probe: Callable[[], Mapping[str, Any]] | None) -> Mapping[str, Any] | None:
    if probe is None:
        return None
    try:
        value = probe()
    except Exception:  # noqa: BLE001 - a failed observation is unknown
        return None
    return value if isinstance(value, Mapping) else None


def deliver(send: Callable[[], Any], *, probe: Callable[[], Mapping[str, Any]] | None,
            marker: str, action: str = "type",
            expected_hwnd: int | None = None) -> dict[str, Any]:
    """Observe, dispatch, observe again and grade the physical receipt."""
    before = _safe_probe(probe)
    try:
        result = send() or {}
        error = ""
        dispatched = True
    except Exception as exc:  # noqa: BLE001 - a driver failure is a failed dispatch
        result = {}
        error = type(exc).__name__
        dispatched = False
    after = _safe_probe(probe)
    receipt = build_receipt(action=action, dispatched=dispatched, error=error,
                            before=before, after=after, marker=marker,
                            expected_hwnd=expected_hwnd)
    return {"result": result if isinstance(result, Mapping) else {"value": result},
            "receipt": receipt}


__all__ = [
    "SCHEMA", "DISPATCHED", "DELIVERY_VERIFIED", "FAILED", "STATES",
    "MIN_MARKER_CHARS", "CHECKS", "snapshot", "windows_probe",
    "build_receipt", "deliver",
]
