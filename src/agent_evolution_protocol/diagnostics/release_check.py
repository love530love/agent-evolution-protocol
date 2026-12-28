"""Read-only release preflight.

Never pushes, tags, merges, or creates releases. Human authorization remains
the sole release decision point.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

from .doctor import RED_LINE_BASELINES, SAFETY_GATE_SCHEMA, _literal_schema, sha256_file
from .evidence import build_evidence_report
from .review_bundle import COMMIT_RE, ReviewBundleError

RELEASE_CHECK_SCHEMA = "aep-release-check-v1"
APPROVED_BASELINE = "45d275aab3b96c763fc50c60860c94026502e09f"


def _git_baseline_bytes(root: Path, *args: str) -> bytes:
    """Run a strictly read-only git command returning raw stdout bytes."""
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=str(root), env=env,
            capture_output=True, timeout=20, shell=False, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReviewBundleError("git_baseline_failed: " + str(exc)) from exc
    if proc.returncode != 0:
        raise ReviewBundleError("git_baseline_failed: " + proc.stderr.decode("utf-8", "replace").strip()[:300])
    return proc.stdout


def _git_baseline(root: Path, *args: str) -> str:
    return _git_baseline_bytes(root, *args).decode("utf-8", "replace").strip()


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
    base_approved = base_commit == APPROVED_BASELINE
    changed: list[str] = []
    baseline_hashes: dict[str, str] = {rel: "UNAVAILABLE" for rel in RED_LINE_BASELINES}
    baseline_available = False
    if base_approved:
        try:
            diff_out = _git_baseline(root, "diff", "--name-only", base_commit, "--", *sorted(RED_LINE_BASELINES))
            changed = [line.strip() for line in diff_out.splitlines() if line.strip()]
            for rel, expected in RED_LINE_BASELINES.items():
                blob = _git_baseline_bytes(root, "cat-file", "blob", f"{base_commit}:{rel}")
                baseline_hashes[rel] = hashlib.sha256(blob).hexdigest()
                if baseline_hashes[rel] != expected:
                    changed.append(rel)
            baseline_available = True
        except ReviewBundleError:
            # Shallow checkouts without the approved baseline objects must fail closed.
            baseline_available = False
            baseline_hashes = {rel: "UNAVAILABLE" for rel in RED_LINE_BASELINES}
            changed = []
    actual_schema = _literal_schema(root / "src/agent_evolution_protocol/coordination/safety_gate.py")
    schema_ok = actual_schema == SAFETY_GATE_SCHEMA

    try:
        head_commit = _git_baseline(root, "rev-parse", "HEAD")
        diagnostics_status = _git_baseline(root, "status", "--porcelain", "--",
                                           "src/agent_evolution_protocol/diagnostics")
    except ReviewBundleError:
        head_commit = None
        diagnostics_status = "UNAVAILABLE"
    diagnostics_clean = diagnostics_status == ""
    diag_dir = root / "src/agent_evolution_protocol/diagnostics"
    diagnostics_hashes = {
        f"src/agent_evolution_protocol/diagnostics/{p.name}": sha256_file(p)
        for p in sorted(diag_dir.glob("*.py"))
    } if diag_dir.is_dir() else {}

    logs: dict[str, Path] = {}
    if pytest_log is not None:
        logs["pytest"] = Path(pytest_log)
    if unittest_log is not None:
        logs["unittest"] = Path(unittest_log)
    if schema_log is not None:
        logs["schema"] = Path(schema_log)

    evidence = build_evidence_report(
        root, commit=head_commit, logs=logs, ci_run=ci_run,
        anchor_pack=anchor_pack, dual_ai_review=dual_ai_review,
    )
    blockers: list[str] = []
    if not base_approved:
        blockers.append("unapproved_base_commit")
    if base_approved and not baseline_available:
        blockers.append("baseline_blob_unavailable")
    if changed:
        blockers.append("red_line_diff_non_empty")
    if not schema_ok:
        blockers.append("safety_gate_schema_mismatch")
    if not diagnostics_clean:
        blockers.append("diagnostics_worktree_dirty")
    if evidence["decision"] != "READY_FOR_HUMAN_REVIEW":
        blockers.append("evidence_coverage_incomplete")
    return {
        "schema": RELEASE_CHECK_SCHEMA,
        "read_only": True,
        "mutations": [],
        "auto_publish": False,
        "human_authorized_required": True,
        "approved_baseline": APPROVED_BASELINE,
        "base_commit": base_commit,
        "base_approved": base_approved,
        "head_commit": head_commit,
        "baseline_blob_available": baseline_available,
        "red_line_diff": sorted(set(changed)),
        "baseline_blob_sha256": baseline_hashes,
        "diagnostics_worktree_clean": diagnostics_clean,
        "diagnostics_sha256": diagnostics_hashes,
        "safety_gate_schema": {"expected": SAFETY_GATE_SCHEMA, "observed": actual_schema, "ok": schema_ok},
        "decision": "READY_FOR_HUMAN_REVIEW" if not blockers else "BLOCKED",
        "blockers": blockers,
        "evidence": evidence,
    }
