"""Adapter layer: transport-specific ways to talk to an agent.

Slice 0 ships the ``cli`` ladder rung for ``qodercli`` and ``copilot``.
Adapters are deliberately thin: they translate five verbs
(``list_sessions``/``resume``/``send``/``read``/``observe``) into process
calls and return receipt states instead of booleans.  They never write the
ledger themselves; the coordinator records what an adapter returned.
"""
from .base import AdapterError, ProcessResult, run_process, resolve_executable

__all__ = ["AdapterError", "ProcessResult", "run_process", "resolve_executable"]
