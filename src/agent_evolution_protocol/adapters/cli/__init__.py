"""CLI adapter registry (slice 0: qodercli + copilot + gemini)."""
from __future__ import annotations

from ..base import AdapterError
from .copilot import CopilotAdapter
from .gemini import GeminiAdapter
from .qodercli import QoderCliAdapter

_ADAPTERS = {
    "qodercli": QoderCliAdapter,
    "copilot": CopilotAdapter,
    "gemini": GeminiAdapter,
}


def adapter_names() -> list[str]:
    return sorted(_ADAPTERS)


def get_adapter(agent: str, **kwargs):
    """Return an adapter instance for *agent* (case-insensitive)."""
    key = str(agent).strip().lower()
    factory = _ADAPTERS.get(key)
    if factory is None:
        raise AdapterError(f"unknown cli adapter {agent!r}; known: {', '.join(adapter_names())}")
    return factory(**kwargs)


def probe_all(**kwargs) -> dict[str, dict]:
    """Probe every registered CLI adapter; never raises for one bad probe."""
    results: dict[str, dict] = {}
    for name in adapter_names():
        try:
            results[name] = _ADAPTERS[name](**kwargs).probe()
        except Exception as exc:  # probe must report, not crash the caller
            results[name] = {
                "ok": False,
                "status": "BLOCKED_PROBE_FAILED",
                "agent": name,
                "detail": f"{type(exc).__name__}: {exc}",
            }
    return results


__all__ = [
    "AdapterError",
    "CopilotAdapter",
    "GeminiAdapter",
    "QoderCliAdapter",
    "adapter_names",
    "get_adapter",
    "probe_all",
]
