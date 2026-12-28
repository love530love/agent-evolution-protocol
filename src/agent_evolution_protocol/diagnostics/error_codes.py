"""Canonical, deterministic error code catalog and safe error formatting.

Error codes identify a failure stage and a deterministic remediation. They never
authorize execution, never prove a remote side effect, and never disclose
credentials or raw configuration secrets.
"""

from __future__ import annotations

import re
from typing import Any

CATALOG_SCHEMA = "aep-error-catalog-v1"

# (code, stage, severity, reason, suggested_action, external_side_effect)
_CATALOG_ROWS = (
    ("AEP-G1-001", "G1", "FAIL", "Model configuration tuple failed strict type or schema validation.",
     "Fix the tuple fields and rerun configuration validation; no model call was made.", "none"),
    ("AEP-G1-002", "G1", "FAIL", "Duplicate JSON key detected in model admission material.",
     "Remove duplicate keys from the JSON input and retry admission.", "none"),
    ("AEP-G1-003", "G1", "FAIL", "Model configuration is absent from the exact admission registry.",
     "Register an exact 9-field config tuple through human authorization.", "none"),
    ("AEP-G1-004", "G1", "FAIL", "Runtime identity does not match admitted configuration.",
     "Verify model configuration and rerun admission.", "none"),
    ("AEP-G1-005", "G1", "FAIL", "Runtime evidence changed between pre-flight and post-flight checks.",
     "Freeze the endpoint/model and rerun the request from a clean state.", "uncertain"),
    ("AEP-G2-001", "G2", "FAIL", "Anchor Pack pointer is missing, unreadable, or not valid JSON.",
     "Restore the pointer from a verified content-addressed manifest.", "none"),
    ("AEP-G2-002", "G2", "FAIL", "Anchor Pack digest does not match the referenced immutable file.",
     "Reject the pack; regenerate from source and republish with a newer revision.", "none"),
    ("AEP-G2-003", "G2", "FAIL", "Anchor Pack revision is stale or incomparable with the current pointer.",
     "Use a strictly newer revision or identical content with an identical manifest digest.", "none"),
    ("AEP-G2-004", "G2", "FAIL", "Anchor Pack manifest exceeds bounded read limits or omits honesty flags.",
     "Repair the manifest with explicit cross_lane_isolation_proven and bounded size.", "none"),
    ("AEP-G3-001", "G3", "FAIL", "Review Transport ACK is not an exact full-string match for 收到 k/N.",
     "Resend the exact expected ACK text for the current expected_revision.", "none"),
    ("AEP-G3-002", "G3", "FAIL", "Review Transport expected_revision CAS mismatch.",
     "Read the current state and reissue the transition against the observed revision.", "none"),
    ("AEP-G3-003", "G3", "FAIL", "Review Transport lock could not be acquired within the bounded timeout.",
     "Retry after the competing writer releases the OS lock; do not widen the timeout.", "none"),
    ("AEP-G3-004", "G3", "FAIL", "Review Transport state file is corrupt or contains an illegal transition.",
     "Quarantine the state and restore from the last verified checkpoint.", "none"),
    ("AEP-DIAG-001", "DIAG", "FAIL", "Red-line file hash differs from the release baseline.",
     "Halt release work; restore the exact baseline file before any further edits.", "none"),
    ("AEP-DIAG-002", "DIAG", "FAIL", "Governance SCHEMA constant is missing or changed.",
     "Restore the SCHEMA identifier; do not modify it in feature branches.", "none"),
    ("AEP-DIAG-003", "DIAG", "WARN", "One or more canonical JSON Schema files are missing or unreadable.",
     "Restore the schema file from the exact release commit.", "none"),
    ("AEP-DIAG-004", "DIAG", "WARN", "Lock residue or bounded-scan coverage limit detected in the inspected root.",
     "Inspect for a live writer before removing stale locks; never kill by name or PID; pass the exact coord_root to reduce depth pruning.", "none"),
    ("AEP-DIAG-005", "DIAG", "FAIL", "Evidence coverage is incomplete or the gate log contains a non-known failure.",
     "Collect the missing evidence and rerun the exact commit gate; do not modify tests to pass.", "none"),
    ("AEP-DIAG-006", "DIAG", "FAIL", "Release preflight is blocked by red-line diff or baseline mismatch.",
     "Stay on the current commit and escalate to human authorization.", "none"),
    ("AEP-H1-001", "H1", "FAIL", "Provider health ledger is corrupt or an observation/state violates strict validation.",
     "Inspect the state/event fields and record a host-observed outcome; never trust model-reported quota.", "none"),
    ("AEP-H1-002", "H1", "FAIL", "Provider health ledger revision CAS or probe-lease conflict.",
     "Reload the state, verify revision and lease ownership, and retry only after the competing writer or lease expires.", "none"),
    ("AEP-H1-003", "H1", "FAIL", "Provider identity is hard-locked after a runtime identity mismatch.",
     "Stop routing to this config tuple, investigate identity drift, then perform an explicit host reset with reason and expected_revision.", "none"),
    ("AEP-H1-004", "H1", "FAIL", "No eligible provider candidate after G1 admission and health filtering.",
     "Inspect per-candidate ineligible reasons; initialize missing health records or wait for cooldown; never bypass G1 admission.", "none"),
    ("AEP-H2-001", "H2", "FAIL", "Session handoff pack is corrupt, schema-invalid, or digest mismatch.",
     "Regenerate the handoff pack from a clean exact commit; do not edit the canonical JSON body by hand.", "none"),
    ("AEP-H2-002", "H2", "FAIL", "Repository HEAD/root commit drift or dirty worktree detected.",
     "Return to the exact bound commit with a clean worktree before rebuilding or verifying.", "none"),
    ("AEP-H2-003", "H2", "FAIL", "Controlled file is missing, resized, or SHA-256 mismatched.",
     "Restore the exact controlled file content at the bound commit and rebuild the handoff pack.", "none"),
    ("AEP-H2-004", "H2", "FAIL", "Path escape, absolute path, symlink, reparse point, or unverifiable file identity rejected.",
     "Use relative paths inside the repository and replace symlinks/junctions with regular files.", "none"),
)

ERROR_CATALOG: dict[str, dict[str, str]] = {
    code: {
        "code": code,
        "stage": stage,
        "severity": severity,
        "reason": reason,
        "suggested_action": suggested_action,
        "external_side_effect": side_effect,
    }
    for code, stage, severity, reason, suggested_action, side_effect in _CATALOG_ROWS
}

_SECRET_PATTERNS = (
    # URL userinfo credentials, e.g. https://user:pass@host/path
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s/@]+@"),
    # Authorization schemes, case-insensitive
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/-]+=*"),
    # JSON fields, environment variables, CLI key=value, adjacent sensitive fields
    re.compile(
        r"(?i)\b(?:authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|"
        r"token|secret|password|passwd|credential|private[_-]?key|client[_-]?secret)\b"
        r"\s*[\"']?\s*[:：=]\s*[\"']?[^\s,;}\]\"']+"
    ),
    # Long options, e.g. --api-key=... or --password ...
    re.compile(
        r"(?i)--[a-z0-9-]*(?:key|token|secret|password|passwd|credential)[a-z0-9-]*"
        r"(?:\s*=\s*|\s+)[\"']?[^\s,;}\]\"']+"
    ),
)


def catalog() -> dict[str, Any]:
    """Return a deterministic copy of the error catalog."""
    return {"schema": CATALOG_SCHEMA, "codes": [ERROR_CATALOG[c] for c in sorted(ERROR_CATALOG)]}


def redact(text: Any) -> str:
    """Remove credential-looking substrings from diagnostic output."""
    s = str(text)
    for pattern in _SECRET_PATTERNS:
        s = pattern.sub("<redacted>", s)
    return s


def format_error(
    code: str,
    *,
    expected: Any = None,
    observed: Any = None,
    decision: str = "DENIED",
    detail: str | None = None,
) -> str:
    """Render a structured, actionable error block without leaking secrets."""
    if code not in ERROR_CATALOG:
        raise KeyError(f"unknown error code: {code}")
    entry = ERROR_CATALOG[code]
    lines = [
        f"{entry['code']}: {code.split('-', 2)[-1].replace('_', ' ')}",
        "Stage: " + entry["stage"],
        "Decision: " + decision,
    ]
    if expected is not None:
        lines.append("Expected:\n  " + redact(expected))
    if observed is not None:
        lines.append("Observed:\n  " + redact(observed))
    lines.append("Reason: " + entry["reason"])
    if detail:
        lines.append("Detail: " + redact(detail))
    lines.append("Suggested action: " + entry["suggested_action"])
    lines.append("External side effect (known): " + entry["external_side_effect"])
    lines.append("No task execution was authorized.")
    return "\n".join(lines)
