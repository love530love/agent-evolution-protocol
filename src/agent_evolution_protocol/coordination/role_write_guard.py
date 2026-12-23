"""Single-writer / read-only role guard for the optional IRAC flow layer.

This is a *pure decision module* (no state machine, no new lock, no I/O).  It
is inert unless ``single_writer_mode`` is explicitly enabled in
``shared/roles.json`` or passed to the caller.  It enforces two rules from the
v0.7.28 cross-AI review:

* Google AI Mode (TASK-011): ``researcher`` / ``advisor_a`` / ``advisor_b`` /
  ``reviewer`` are strictly read-only; any write-like operation is rejected
  with ``ROLE_READ_ONLY_VIOLATION``.
* ChatGPT (TASK-028A/B): ``leader`` is the sole coordination/authorization
  entry point, but must **not** gain a bypass over the existing
  ``ExecutionFenceContext``-bound executor path.  A direct write operation by
  ``leader`` requires an explicit valid fence; otherwise
  ``LEADER_WRITE_REQUIRES_FENCE`` is returned.

The five names are *logical flow roles*, not five new daemon processes and not
a replacement for ``commander`` / ``executor`` / ``catfish``.
"""
from __future__ import annotations

from typing import Any

SCHEMA = "aep-role-write-guard-v1"
DIAGNOSTIC_CODE = "ROLE_READ_ONLY_VIOLATION"
LEADER_FENCE_CODE = "LEADER_WRITE_REQUIRES_FENCE"
FENCE_REQUIRED_CODE = "FENCE_REQUIRED_FOR_WRITE"

FLOW_ROLES = ("leader", "researcher", "advisor_a", "advisor_b", "reviewer")
READ_ONLY_FLOW_ROLES = frozenset({"researcher", "advisor_a", "advisor_b", "reviewer"})

# Legacy aliases: logical mapping only, never a permission escalation.
FLOW_ROLE_ALIASES = {
    "leader": "leader",
    "commander": "commander",
    "researcher": "researcher",
    "advisor-a": "advisor_a",
    "advisor_a": "advisor_a",
    "advisor-b": "advisor_b",
    "advisor_b": "advisor_b",
    "reviewer": "reviewer",
    "executor": "executor",
    "catfish": "catfish",
}

# Explicitly non-mutating operations.  Everything else is treated as
# write-like when single_writer_mode is active (fail-closed).
READ_OPERATIONS = frozenset({
    "read", "inspect", "observe", "screenshot", "status", "hash",
    "verify", "analyze", "report", "wait", "scroll", "list", "search",
    "evaluate", "blind_plan", "blind_submit", "blind_verdict",
})

LEADER_COORDINATION_OPERATIONS = frozenset({
    "authorize", "assign", "plan", "review_verdict", "escalate",
})


def normalize_role(role: Any) -> str:
    if not isinstance(role, str):
        return ""
    candidate = role.strip().lower().replace("_", "-")
    return FLOW_ROLE_ALIASES.get(candidate, "")


def is_write_like(operation: Any) -> bool:
    op = str(operation or "").strip().lower()
    if not op:
        return True  # unknown operation -> fail-closed
    return op not in READ_OPERATIONS


def single_writer_enabled(root: Any = None, *, override: bool | None = None) -> bool:
    """Resolve the mode; default is inert (False)."""
    if override is not None:
        return bool(override)
    if root is None:
        return False
    try:
        from . import roles_scaffold
        return bool(roles_scaffold.read_flow_policy(root).get("single_writer_mode", False))
    except Exception:  # noqa: BLE001 - fail-closed on unreadable role table
        return False


def check_role_write(role: Any, operation: Any, *, single_writer_mode: bool = False,
                     arguments: dict[str, Any] | None = None,
                     fence: Any = None) -> dict[str, Any]:
    """Return a deterministic allow/deny decision without performing any I/O.

    ``fence`` may be an ``ExecutionFenceContext`` or any object exposing a
    truthy ``fencing_token`` / ``task_id`` / ``attempt_id`` / ``run_id``.
    """
    normalized = normalize_role(role)
    op = str(operation or "").strip().lower()
    active = bool(single_writer_mode)
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "role": normalized,
        "operation": op,
        "single_writer_mode": active,
        "allowed": True,
        "diagnostic_code": "",
        "reason": "",
        "execution_started": False,
    }
    if not active:
        result["reason"] = "guard_inactive"
        return result
    if not normalized:
        result["allowed"] = False
        result["diagnostic_code"] = DIAGNOSTIC_CODE
        result["reason"] = "unknown_or_undeclared_role"
        return result
    if normalized in READ_ONLY_FLOW_ROLES:
        if is_write_like(op):
            result["allowed"] = False
            result["diagnostic_code"] = DIAGNOSTIC_CODE
            result["reason"] = "read_only_flow_role_cannot_write"
        else:
            result["reason"] = "read_only_operation_allowed"
        return result
    if op in READ_OPERATIONS or op in LEADER_COORDINATION_OPERATIONS:
        result["reason"] = "leader_coordination_allowed" if normalized == "leader" else "coordination_allowed"
        return result
    fence_token = getattr(fence, "fencing_token", None)
    if fence_token is None and isinstance(arguments, dict):
        fence_token = arguments.get("fencing_token")
    try:
        valid_fence = fence_token is not None and int(fence_token) > 0
    except (TypeError, ValueError):
        valid_fence = False
    if not valid_fence:
        result["allowed"] = False
        result["diagnostic_code"] = LEADER_FENCE_CODE if normalized == "leader" else FENCE_REQUIRED_CODE
        result["reason"] = ("leader_cannot_bypass_executor_fence" if normalized == "leader"
                            else "write_requires_valid_fence")
        return result
    result["reason"] = "leader_write_fenced" if normalized == "leader" else "execution_fenced"
    return result


def flow_role_template(*, single_writer_mode: bool = True,
                       leader: str = "", researcher: str = "",
                       advisor_a: str = "", advisor_b: str = "",
                       reviewer: str = "") -> dict[str, Any]:
    """Optional extension for ``shared/roles.json``; never overwrites legacy pools."""
    def _clean(value: Any) -> list[str]:
        if isinstance(value, str):
            return [value.strip().lower()] if value.strip() else []
        if isinstance(value, list):
            return [str(v).strip().lower() for v in value if str(v or "").strip()]
        return []

    pools = {name: _clean(value) for name, value in (
        ("leader", leader), ("researcher", researcher),
        ("advisor_a", advisor_a), ("advisor_b", advisor_b),
        ("reviewer", reviewer),
    )}
    return {
        "schema": SCHEMA,
        "single_writer_mode": bool(single_writer_mode),
        "flow_roles": pools,
        "read_only_flow_roles": sorted(READ_ONLY_FLOW_ROLES),
        "note": (
            "Logical flow roles for the optional IRAC review layer. "
            "Leader authorizes; the ExecutionFenceContext-bound executor path "
            "remains the only controlled write path."
        ),
    }


__all__ = [
    "SCHEMA", "DIAGNOSTIC_CODE", "LEADER_FENCE_CODE", "FENCE_REQUIRED_CODE", "FLOW_ROLES",
    "READ_ONLY_FLOW_ROLES", "FLOW_ROLE_ALIASES", "READ_OPERATIONS",
    "LEADER_COORDINATION_OPERATIONS", "normalize_role", "is_write_like",
    "single_writer_enabled", "check_role_write", "flow_role_template",
]
