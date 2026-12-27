"""Evidence coverage report and deterministic gate-failure attribution.

A known race is recognized ONLY when the sole failing item matches
`tests/test_coord_live.py:168` and no other failure or error is present. Any
unparseable or other failure is fail-closed as blocking.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .doctor import RED_LINE_BASELINES, sha256_file

EVIDENCE_SCHEMA = "aep-evidence-coverage-v1"
KNOWN_RACE = "tests/test_coord_live.py:168"

_FAILED_LINE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)", re.MULTILINE)
_PYTEST_SUMMARY = re.compile(
    r"(?P<passed>\d+)\s+passed\b.*?(?:(?P<failed>\d+)\s+failed\b)?", re.DOTALL
)
_FAILED_COUNT = re.compile(r"(?P<failed>\d+)\s+failed\b")
_ERROR_COUNT = re.compile(r"(?P<errors>\d+)\s+error\b")
_UNITTEST_OK = re.compile(r"^OK\b", re.MULTILINE)
_UNITTEST_FAIL = re.compile(r"^(?:FAILED|ERROR):", re.MULTILINE)


def classify_gate_log(text: str) -> dict[str, Any]:
    """Classify a local pytest/unittest gate log without ever modifying tests."""
    failed_ids = sorted(set(_FAILED_LINE.findall(text)))
    failed_count_match = _FAILED_COUNT.search(text)
    error_count_match = _ERROR_COUNT.search(text)
    declared_failed = int(failed_count_match.group("failed")) if failed_count_match else 0
    declared_errors = int(error_count_match.group("errors")) if error_count_match else 0
    unittest_ok = bool(_UNITTEST_OK.search(text))
    unittest_fail = bool(_UNITTEST_FAIL.search(text))

    if declared_failed == 0 and declared_errors == 0 and not unittest_fail and not failed_ids:
        if _PYTEST_SUMMARY.search(text) or unittest_ok:
            return {
                "classification": "ALL_GREEN",
                "release_blocked": False,
                "failed_items": [],
                "declared_failed": 0,
                "declared_errors": 0,
            }
        return {
            "classification": "UNKNOWN_BLOCKED",
            "release_blocked": True,
            "failed_items": [],
            "declared_failed": 0,
            "declared_errors": 0,
            "reason": "no parsable green summary",
        }

    if failed_ids and all(item == KNOWN_RACE or item.startswith(KNOWN_RACE + "::") for item in failed_ids):
        if declared_failed <= len(failed_ids) and declared_errors == 0 and not unittest_fail:
            return {
                "classification": "KNOWN_RACE_PASS_WITH_NOTE",
                "release_blocked": False,
                "failed_items": failed_ids,
                "declared_failed": declared_failed,
                "declared_errors": declared_errors,
                "note": "sole failure matches the known race tests/test_coord_live.py:168",
            }

    return {
        "classification": "RELEASE_BLOCKED",
        "release_blocked": True,
        "failed_items": failed_ids,
        "declared_failed": declared_failed,
        "declared_errors": declared_errors,
        "unittest_fail": unittest_fail,
        "reason": "non-known or unattributable failure",
    }


def _file_evidence(label: str, path: Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        return {"label": label, "present": False, "path": str(p)}
    digest = sha256_file(p)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    return {
        "label": label,
        "present": True,
        "path": str(p),
        "bytes": p.stat().st_size,
        "sha256": digest,
        "gate": classify_gate_log(text) if label in ("pytest", "unittest", "ci") else None,
    }


def build_evidence_report(
    root: Path,
    *,
    commit: str | None = None,
    logs: dict[str, Path] | None = None,
    ci_run: dict[str, Any] | None = None,
    anchor_pack: dict[str, Any] | None = None,
    dual_ai_review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble a deterministic evidence coverage report from read-only inputs."""
    root = Path(root).resolve()
    items: dict[str, Any] = {}
    for label, path in sorted((logs or {}).items()):
        items[label] = _file_evidence(label, Path(path))

    red_lines: dict[str, dict[str, str]] = {}
    red_ok = True
    for rel, expected in RED_LINE_BASELINES.items():
        path = root / rel
        actual = sha256_file(path) if path.is_file() else "MISSING"
        ok = actual == expected
        red_ok = red_ok and ok
        red_lines[rel] = {"expected": expected, "observed": actual, "status": "PASS" if ok else "FAIL"}

    checks = {
        "commit": bool(commit),
        "red_lines": red_ok,
        "local_full_pytest": bool(items.get("pytest", {}).get("present")) and
                             not items.get("pytest", {}).get("gate", {}).get("release_blocked", True),
        "ci_unittest": bool(items.get("unittest", {}).get("present")) and
                       not items.get("unittest", {}).get("gate", {}).get("release_blocked", True),
        "remote_ci": bool(ci_run and ci_run.get("all_matrix_green") is True and ci_run.get("zero_reruns") is True),
        "schema": bool(items.get("schema", {}).get("present")),
        "anchor_pack": bool(anchor_pack and anchor_pack.get("pack_sha256") and anchor_pack.get("manifest_sha256")),
        "dual_ai_review": bool(dual_ai_review and dual_ai_review.get("both_approve") is True),
    }
    required = ("commit", "red_lines", "local_full_pytest", "ci_unittest", "remote_ci", "schema", "anchor_pack", "dual_ai_review")
    decision = "READY_FOR_HUMAN_REVIEW" if all(checks[k] for k in required) else "BLOCKED"
    return {
        "schema": EVIDENCE_SCHEMA,
        "read_only": True,
        "commit": commit,
        "coverage": checks,
        "missing": [k for k in required if not checks[k]],
        "decision": decision,
        "human_authorized_required": True,
        "red_lines": red_lines,
        "evidence_files": items,
        "ci_run": ci_run,
        "anchor_pack": anchor_pack,
        "dual_ai_review": dual_ai_review,
        "canonical_json": json.dumps(
            {"schema": EVIDENCE_SCHEMA, "commit": commit, "coverage": checks,
             "red_lines": red_lines, "evidence_files": items},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ),
    }
