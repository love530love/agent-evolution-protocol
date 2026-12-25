"""Adapter layer: transport-specific ways to talk to an agent.

Slice 0 ships the ``cli`` ladder rung for ``qodercli``, ``copilot`` and
``gemini``. Adapters are deliberately thin: they translate five verbs
(``list_sessions``/``resume``/``send``/``read``/``observe``) into process
calls and return receipt states instead of booleans.  They never write the
ledger themselves; the coordinator records what an adapter returned.

``runtime/`` depends on this facade only: adding an ``mcp`` / ``acp`` /
``desktop`` rung means registering it here, never editing the orchestrator.
"""
from __future__ import annotations

from .base import AdapterError, AgentAdapter, ProcessResult, resolve_executable, run_process

_TRANSPORTS = ("cli",)


def _check_transport(transport: str) -> str:
    key = str(transport or "auto").strip().lower()
    if key == "auto":
        return "cli"
    if key not in _TRANSPORTS:
        raise AdapterError(f"unknown transport {transport!r}; known: auto, {', '.join(_TRANSPORTS)}")
    return key


def adapter_names(transport: str = "auto") -> list[str]:
    """Agents reachable on *transport* (``auto`` = every shipped rung)."""
    from .cli import adapter_names as cli_names

    if _check_transport(transport) == "cli":
        return cli_names()
    return []


def get_adapter(agent: str, *, transport: str = "auto", **kwargs):
    """Return an adapter for *agent* (case-insensitive) on *transport*."""
    from .cli import get_adapter as cli_adapter

    if _check_transport(transport) == "cli":
        return cli_adapter(agent, **kwargs)
    raise AdapterError(f"no adapter for {agent!r} on transport {transport!r}")


def probe_all(transport: str = "auto", **kwargs) -> dict[str, dict]:
    """Probe every adapter on *transport*; one bad probe never raises."""
    from .cli import probe_all as cli_probe_all

    if _check_transport(transport) == "cli":
        return cli_probe_all(**kwargs)
    return {}


__all__ = [
    "AdapterError",
    "AgentAdapter",
    "ProcessResult",
    "adapter_names",
    "get_adapter",
    "probe_all",
    "resolve_executable",
    "run_process",
]
