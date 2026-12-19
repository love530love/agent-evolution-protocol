"""Layered, read-only Windows UI observation for physical delivery receipts.

``physical_delivery.windows_probe`` only reads the foreground window title and
the clipboard (standard library).  That is honest but cannot prove delivery:
without ``composer_text`` / ``conversation_text`` a receipt stays ``DISPATCHED``
forever.  This module adds two optional layers on top of the standard-library
baseline, with graceful degradation at every step:

* **Layer 1 -- optional ``uiautomation``** (injected as ``uia=`` in tests):
  reads the focused composer's ``ValuePattern``/``Name`` text as
  ``composer_text`` and the latest message node text as ``conversation_text``.
* **Layer 2 -- optional ``rapidocr_onnxruntime`` + screenshot** (injected as
  ``ocr=`` / ``capture=`` in tests): when the UIA tree is empty (Electron /
  WebView2 custom rendering), samples the bottom composer and conversation
  regions.  It can tell whether the composer was cleared and whether a
  ``Rate limit`` / ``Usage limit`` banner appeared; the latter can be written
  back to :mod:`liveness_sentinel` as a quota signal.
* **Layer 3 -- standard-library fallback**: when neither optional package is
  installed, :func:`physical_delivery.windows_probe` (title + clipboard) is the
  whole observation and nothing raises.

Every external read is wrapped so a failure is ``None`` (unknown), never a
guessed value.  Nothing here focuses, activates or modifies a window and the
clipboard is only read.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
from typing import Any, Callable, Mapping

from . import physical_delivery

SCHEMA = "aep-windows-observer-v1"

LAYER_STDLIB = "stdlib"
LAYER_UIA = "uia"
LAYER_OCR = "ocr"
LAYERS = (LAYER_UIA, LAYER_OCR, LAYER_STDLIB)

#: Lower-case phrases that indicate the visible client is rate/usage limited.
QUOTA_PHRASES = (
    "rate limit", "rate-limit", "rate limited", "usage limit", "quota exceeded",
    "quota exhausted", "out of credits", "insufficient credits", "credit balance",
    "too many requests", "429", "额度", "配额", "限流",
)


def detect_quota(text: str | None) -> str:
    """Return the matched quota phrase in *text*, or ``""`` when none matches."""
    if not isinstance(text, str) or not text:
        return ""
    lowered = " ".join(text.lower().split())
    for phrase in QUOTA_PHRASES:
        if phrase in lowered:
            return phrase
    return ""


def available_layers() -> dict[str, bool]:
    """Which optional packages exist in this interpreter (read-only)."""
    result = {"uia": False, "ocr": False}
    try:
        import importlib.util
        result["uia"] = importlib.util.find_spec("uiautomation") is not None
        result["ocr"] = importlib.util.find_spec("rapidocr_onnxruntime") is not None
    except Exception:  # noqa: BLE001 - availability probing must never raise
        return {"uia": False, "ocr": False}
    return result


# --------------------------------------------------------------------------- #
# Layer 1: optional UIA reader
# --------------------------------------------------------------------------- #
def _default_uia_reader(hwnd: int | None) -> dict[str, Any] | None:
    """Read composer/conversation text through ``uiautomation`` when installed.

    Returns ``None`` when the package is absent or the tree cannot be read.
    The walk is deliberately shallow and defensive: a custom-rendered window
    with no UIA tree yields ``None`` and lets Layer 2 run.
    """
    try:
        import uiautomation as auto  # type: ignore
    except Exception:  # noqa: BLE001 - optional dependency
        return None
    try:
        root = auto.ControlFromHandle(hwnd) if hwnd else auto.GetForegroundControl()
        if root is None:
            return None
        composer: str | None = None
        conversation_parts: list[str] = []
        queue = [root]
        visited = 0
        while queue and visited < 300:
            control = queue.pop(0)
            visited += 1
            try:
                control_type = str(getattr(control, "ControlTypeName", "") or "")
                name = str(getattr(control, "Name", "") or "")
                value: str | None = None
                if control_type in ("EditControl", "DocumentControl", "ComboBoxControl"):
                    try:
                        pattern = control.GetValuePattern()
                        value = str(pattern.Value or "")
                    except Exception:  # noqa: BLE001
                        try:
                            value = str(control.GetValue() or "")
                        except Exception:  # noqa: BLE001
                            value = None
                if control_type in ("EditControl", "ComboBoxControl") and value is not None:
                    composer = value
                elif value:
                    conversation_parts.append(value)
                elif control_type in ("TextControl", "ListItemControl") and name:
                    conversation_parts.append(name)
                try:
                    queue.extend(control.GetChildren())
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001 - skip one unreadable control
                continue
        if composer is None and not conversation_parts:
            return None
        return {
            "composer_text": composer,
            "conversation_text": "\n".join(conversation_parts[-20:]) if conversation_parts else None,
            "window_title": str(getattr(root, "Name", "") or "") or None,
        }
    except Exception:  # noqa: BLE001 - unknown is honest
        return None


# --------------------------------------------------------------------------- #
# Layer 2: optional OCR + screenshot
# --------------------------------------------------------------------------- #
def _default_ocr_reader() -> Callable[[Any], dict[str, Any]] | None:
    """Return a RapidOCR callable when the package is installed, else ``None``."""
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
    except Exception:  # noqa: BLE001 - optional dependency
        return None
    try:
        engine = RapidOCR()
    except Exception:  # noqa: BLE001 - engine init can fail without models
        return None

    def read(image: Any) -> dict[str, Any]:
        try:
            result, _ = engine(image)
        except Exception:  # noqa: BLE001
            return {"text": "", "lines": []}
        lines: list[str] = []
        for row in result or []:
            if isinstance(row, (list, tuple)) and len(row) > 1:
                text = str(row[1] or "").strip()
                if text:
                    lines.append(text)
        return {"text": "\n".join(lines), "lines": lines}

    return read


def _default_capture(hwnd: int | None) -> dict[str, Any] | None:
    """Grab composer/conversation crops from a window (Windows + Pillow only).

    Read-only: uses ``ImageGrab.grab`` over the window rectangle; never
    activates the window and never writes files.  Returns ``None`` when Pillow
    or the window rectangle is unavailable.
    """
    if os.name != "nt":
        return None
    try:
        from PIL import ImageGrab  # type: ignore
    except Exception:  # noqa: BLE001 - optional dependency
        return None
    try:
        import ctypes
        from ctypes import wintypes

        handle = int(hwnd or ctypes.windll.user32.GetForegroundWindow() or 0)
        if not handle:
            return None
        rect = wintypes.RECT()
        if not ctypes.windll.user32.GetWindowRect(handle, ctypes.byref(rect)):
            return None
        width = max(1, rect.right - rect.left)
        height = max(1, rect.bottom - rect.top)
        composer_box = (rect.left, rect.top + int(height * 0.78), rect.right, rect.bottom)
        conversation_box = (rect.left, rect.top + int(height * 0.25), rect.right, rect.bottom)
        return {
            "composer": ImageGrab.grab(bbox=composer_box),
            "conversation": ImageGrab.grab(bbox=conversation_box),
        }
    except Exception:  # noqa: BLE001 - unknown is honest
        return None


def _ocr_text(result: Any) -> tuple[str, list[str]]:
    if isinstance(result, str):
        lines = [line.strip() for line in result.splitlines() if line.strip()]
        return "\n".join(lines), lines
    if isinstance(result, Mapping):
        text = str(result.get("text") or "")
        raw_lines = result.get("lines")
        if isinstance(raw_lines, list):
            lines = [str(item).strip() for item in raw_lines if str(item).strip()]
        else:
            lines = [line.strip() for line in text.splitlines() if line.strip()]
        return (text or "\n".join(lines)), lines
    return "", []


# --------------------------------------------------------------------------- #
# layered observation
# --------------------------------------------------------------------------- #
def _base_snapshot(base_probe: Callable[[], Mapping[str, Any]] | None) -> dict[str, Any]:
    if base_probe is None:
        return dict(physical_delivery.windows_probe())
    try:
        value = base_probe()
    except Exception:  # noqa: BLE001
        value = None
    if isinstance(value, Mapping):
        base = dict(physical_delivery.snapshot())
        base.update({key: value[key] for key in base if key in value})
        return base
    return dict(physical_delivery.snapshot())


def observe(*, hwnd: int | None = None,
            uia: Callable[[int | None], Mapping[str, Any] | None] | None = None,
            ocr: Callable[[Any], Any] | None = None,
            capture: Callable[[int | None], Mapping[str, Any] | None] | None = None,
            base_probe: Callable[[], Mapping[str, Any]] | None = None,
            include_ocr: bool = True) -> dict[str, Any]:
    """One layered observation compatible with :mod:`physical_delivery`.

    The returned mapping always carries the canonical snapshot keys
    (``window_present``, ``target_hwnd``, ``foreground_hwnd``,
    ``window_title``, ``composer_text``, ``conversation_text``,
    ``clipboard_text``) plus observer metadata: ``layers`` (which layers
    produced data), ``ocr_text``, ``ocr_lines``, ``quota_detected`` and
    ``quota_phrase``.  ``None`` means "not observable", never "empty".
    """
    base = _base_snapshot(base_probe)
    layers: list[str] = [LAYER_STDLIB]
    uia_used = ocr_used = False
    ocr_text = ""
    ocr_lines: list[str] = []

    # Layer 1: UIA (optional package or injected reader).
    reader = uia if uia is not None else _default_uia_reader
    if callable(reader):
        try:
            found = reader(hwnd)
        except Exception:  # noqa: BLE001 - a broken UIA tree is unknown
            found = None
        if isinstance(found, Mapping):
            changed = False
            for key in ("window_present", "target_hwnd", "foreground_hwnd",
                        "window_title", "composer_text", "conversation_text",
                        "clipboard_text"):
                if key in found and found[key] is not None:
                    base[key] = found[key]
                    changed = True
            if changed and (found.get("composer_text") is not None
                            or found.get("conversation_text") is not None):
                uia_used = True
                layers.append(LAYER_UIA)

    # Layer 2: OCR only when UIA did not supply the text (or is absent).
    need_composer = base.get("composer_text") is None
    need_conversation = base.get("conversation_text") is None
    if include_ocr and (need_composer or need_conversation):
        reader_ocr = ocr if ocr is not None else _default_ocr_reader()
        if callable(reader_ocr):
            capture_fn = capture if capture is not None else _default_capture
            images: Mapping[str, Any] | None = None
            try:
                images = capture_fn(hwnd)
            except Exception:  # noqa: BLE001
                images = None
            if isinstance(images, Mapping):
                parts: list[str] = []
                ocr_ran = False
                if need_composer and images.get("composer") is not None:
                    text, lines = _ocr_text(reader_ocr(images.get("composer")))
                    # An empty OCR result on the composer region is an
                    # observation (the input looks cleared), recorded as "".
                    base["composer_text"] = text
                    ocr_ran = True
                    if text:
                        parts.append(text)
                        ocr_lines.extend(lines)
                if need_conversation and images.get("conversation") is not None:
                    text, lines = _ocr_text(reader_ocr(images.get("conversation")))
                    ocr_ran = True
                    if text:
                        base["conversation_text"] = text
                        parts.append(text)
                        ocr_lines.extend(lines)
                if ocr_ran:
                    ocr_used = True
                    layers.append(LAYER_OCR)
                if parts:
                    ocr_text = "\n".join(parts)

    quota_phrase = detect_quota(ocr_text)
    return {
        "schema": SCHEMA,
        **base,
        "layers": layers,
        "uia_used": uia_used,
        "ocr_used": ocr_used,
        "ocr_text": ocr_text,
        "ocr_lines": ocr_lines,
        "quota_detected": bool(quota_phrase),
        "quota_phrase": quota_phrase,
    }


def make_probe(**kwargs) -> Callable[[], dict[str, Any]]:
    """Return a zero-argument probe for ``physical_delivery.deliver`` / executors."""
    def probe() -> dict[str, Any]:
        return observe(**kwargs)
    return probe


def apply_quota_signal(root: str | os.PathLike, agent: str, observation: Mapping[str, Any], *,
                       now: object = None, source: str = "ocr") -> dict[str, Any] | None:
    """Write an OCR-detected quota banner into liveness so probes report exhaustion.

    Returns the written quota record, or ``None`` when the observation had no
    quota banner (nothing is written in that case).
    """
    if not isinstance(observation, Mapping) or not observation.get("quota_detected"):
        return None
    from . import liveness_sentinel

    phrase = str(observation.get("quota_phrase") or "usage_limit")
    return liveness_sentinel.record_quota(
        root, agent, reason="usage_limit", detail=phrase, source=source, now=now)


__all__ = [
    "SCHEMA", "LAYER_STDLIB", "LAYER_UIA", "LAYER_OCR", "LAYERS",
    "QUOTA_PHRASES", "detect_quota", "available_layers", "observe",
    "make_probe", "apply_quota_signal",
]
