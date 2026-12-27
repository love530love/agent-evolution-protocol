"""Read-only release preflight.

Never pushes, tags, merges, or creates releases. Human authorization remains
the sole release decision point.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from .doctor import RED_LINE_BASELINES, SAFETY_GATE_SCHEMA, _literal_schema
from .evidence import build_evidence_report
from .review_bundle import COMMIT_RE, ReviewBundleError

RELEASE_CHECK_SCHEMA = "aep-release-check-v1"


def _red_line_diff(root: Path, base: str) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", base, "--", *sorted(RED_LINE_BASELINES)],
            cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20, shell=False, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReviewBundleError("git_diff_failed: " + str(exc)) from exc
    if proc.returncode != 0:
        raise ReviewBundleError("git_diff_failed: " + proc.stderr.strip()[:300])
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def run_release_check(
    root: Path,
    *,
    base_commit: str,
    pytest_log: Path | None = None,
    unittest_log: Path | None = None,
    schema_log: Path | None = None,
    ci_run: dict[str, Any] | None = None,
    anchor_pack: dict[str, Any] | None = None,
    dual_ai_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate release readiness without any state mutation."""
    if type(base_commit) is not str or not COMMIT_RE.fullmatch(base_commit):
        raise ReviewBundleError("invalid_commit")
    root = Path(root).resolve()
    changed = _red_line_diff(root, base_commit)
    actual_schema = _literal_schema(root / "src/agent_evolution_protocol/coordination/safety_gate.py")
    schema_ok = actual_schema == SAFETY_GATE_SCHEMA

    logs: dict[str, Path] = {}
    if pytest_log is not None:
        logs["pytest"] = Path(pytest_log)
    if unittest_log is not None:
        logs["unittest"] = Path(unittest_log)
    if schema_log is not None:
        logs["schema"] = Path(schema_log)

    evidence = build_evidence_report(
        root, commit=base_commit, logs=logs, ci_run=ci_run,
        anchor_pack=anchor_pack, dual_ai_review=dual_ai_review,
    )
    blockers: list[str] = []
    if changed:
        blockers.append("red_line_diff_non_empty")
    if not schema_ok:
        blockers.append("safety_gate_schema_mismatch")
    if evidence["decision"] != "READY_FOR_HUMAN_REVIEW":
        blockers.append("evidence_coverage_incomplete")
    return {
        "schema": RELEASE_CHECK_SCHEMA,
        "read_only": True,
        "mutations": [],
        "auto_publish": False,
        "human_authorized_required": True,
        "base_commit": base_commit,
        "red_line_diff": changed,
        "safety_gate_schema": {"expected": SAFETY_GATE_SCHEMA, "observed": actual_schema, "ok": schema_ok},
        "decision": "READY_FOR_HUMAN_REVIEW" if not blockers else "BLOCKED",
        "blockers": blockers,
        "evidence": evidence,
    }
