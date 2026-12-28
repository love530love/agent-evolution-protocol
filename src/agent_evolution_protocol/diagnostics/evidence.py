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

# Failure item lines are parsed separately from summary lines so that a green
# or failing summary can never be mistaken for a test identifier.
_PYTEST_ITEM = re.compile(r"^(?:FAILED|ERROR)\s+(?!\()(\S+)", re.MULTILINE)
_UNITTEST_ITEM = re.compile(r"^(?:FAIL|ERROR):\s+(\S+)", re.MULTILINE)
_PYTEST_SUMMARY_LINE = re.compile(
    r"^(?P<line>\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|subtests passed)\b[^\n]*)$",
    re.MULTILINE,
)
_COUNT_TOKEN = re.compile(
    r"(?P<n>\d+)\s+(?P<kind>subtests passed|passed|failed|errors?|skipped|xfailed|xpassed)"
)
_UNITTEST_RAN = re.compile(r"^Ran\s+(?P<total>\d+)\s+tests?\s+in\s+", re.MULTILINE)
_UNITTEST_OK = re.compile(r"^OK\b", re.MULTILINE)
_UNITTEST_FAIL = re.compile(r"^FAILED\s+\((?P<detail>[^)]*)\)", re.MULTILINE)
_UNITTEST_FAIL_COUNT = re.compile(r"(?:failures|errors)=(\d+)")
_TRACEBACK = re.compile(r"Traceback \(most recent call last\):|^AssertionError\b", re.MULTILINE)


def classify_gate_log(text: str) -> dict[str, Any]:
    """Classify a local pytest/unittest gate log without ever modifying tests.

    Audit failure items first, without deduplication. Declared failure counts
    must match the parsed items exactly, summary formats must not be mixed,
    and a green summary can never override a failure record or traceback.
    """
    if type(text) is not str:
        return {"classification": "UNKNOWN_BLOCKED", "release_blocked": True,
                "failed_items": [], "reason": "non-string gate log"}
    pytest_items = _PYTEST_ITEM.findall(text)  # deliberately not deduplicated
    unittest_items = _UNITTEST_ITEM.findall(text)
    failed_items = pytest_items + unittest_items
    pytest_summaries = [m.group("line") for m in _PYTEST_SUMMARY_LINE.finditer(text)]
    unittest_ran = _UNITTEST_RAN.findall(text)
    unittest_ok = bool(_UNITTEST_OK.search(text))
    unittest_fail = _UNITTEST_FAIL.search(text)
    traceback_present = bool(_TRACEBACK.search(text))
    base = {
        "failed_items": failed_items,
        "pytest_summaries": pytest_summaries,
        "unittest_failure_summary": unittest_fail.group("detail") if unittest_fail else None,
    }

    def result(kind: str, reason: str | None = None, **fields: Any) -> dict[str, Any]:
        row = {
            "classification": kind,
            "release_blocked": kind != "ALL_GREEN" and kind != "KNOWN_RACE_PASS_WITH_NOTE",
            **base,
            **fields,
        }
        if reason:
            row["reason"] = reason
        if kind == "KNOWN_RACE_PASS_WITH_NOTE":
            row["note"] = "sole failure matches the known race tests/test_coord_live.py:168"
        return row

    has_pytest_summary = bool(pytest_summaries)
    has_unittest_summary = bool(unittest_ran or unittest_ok or unittest_fail)
    if has_pytest_summary and has_unittest_summary:
        return result("UNKNOWN_BLOCKED", "mixed pytest and unittest summary formats")
    if not has_pytest_summary and not has_unittest_summary:
        return result("UNKNOWN_BLOCKED", "no parsable green summary")

    if has_pytest_summary:
        if len(set(pytest_summaries)) != 1:
            return result("UNKNOWN_BLOCKED", "multiple distinct pytest summary lines")
        counts: dict[str, int] = {}
        for match in _COUNT_TOKEN.finditer(pytest_summaries[0]):
            kind = match.group("kind")
            if kind.startswith("error"):
                kind = "errors"
            counts[kind] = counts.get(kind, 0) + int(match.group("n"))
        declared_failed = counts.get("failed", 0) + counts.get("errors", 0)
        declared_total = sum(counts.values())
        if declared_total <= 0:
            return result("UNKNOWN_BLOCKED", "no test totals in pytest summary")
        if unittest_items:
            return result("UNKNOWN_BLOCKED", "mixed pytest and unittest failure item formats")
        # A green summary followed by a failure record is always a release blocker,
        # even when the trailing summary line is absent or inconsistent.
        green_end = max(
            (m.end() for m in _PYTEST_SUMMARY_LINE.finditer(text)
             if sum(int(t.group("n")) for t in _COUNT_TOKEN.finditer(m.group("line"))
                    if t.group("kind") in ("failed", "errors", "error")) == 0),
            default=-1,
        )
        failure_starts = [m.start() for m in _PYTEST_ITEM.finditer(text)]
        if green_end >= 0 and failure_starts and min(failure_starts) > green_end:
            return result("RELEASE_BLOCKED", "failure record present after green summary")
        if declared_failed != len(pytest_items):
            return result("UNKNOWN_BLOCKED", "declared failure count does not match parsed failure items")
        if declared_failed == 0:
            if pytest_items:
                return result("RELEASE_BLOCKED", "failure record present after green summary")
            if traceback_present:
                return result("UNKNOWN_BLOCKED", "unattributed traceback or assertion error")
            return result("ALL_GREEN", declared_failed=0, declared_errors=0)
        if all(item == KNOWN_RACE or item.startswith(KNOWN_RACE + "::") for item in pytest_items):
            return result("KNOWN_RACE_PASS_WITH_NOTE", declared_failed=declared_failed, declared_errors=0)
        return result("RELEASE_BLOCKED", "non-known failure item",
                      declared_failed=declared_failed, declared_errors=0)

    # unittest summary path
    if pytest_items:
        return result("UNKNOWN_BLOCKED", "mixed pytest and unittest failure item formats")
    if unittest_fail:
        declared_failed = sum(int(n) for n in _UNITTEST_FAIL_COUNT.findall(unittest_fail.group("detail")))
        if declared_failed != len(unittest_items):
            return result("UNKNOWN_BLOCKED", "declared unittest failure count does not match parsed items")
        if declared_failed == 0:
            return result("UNKNOWN_BLOCKED", "unittest failure summary without attributable items")
        return result("RELEASE_BLOCKED", "unittest failure record present", declared_failed=declared_failed)
    if unittest_items:
        return result("UNKNOWN_BLOCKED", "unittest failure items without unittest failure summary")
    if traceback_present:
        return result("UNKNOWN_BLOCKED", "unattributed traceback or assertion error")
    if not unittest_ran:
        return result("UNKNOWN_BLOCKED", "unittest OK without test count")
    return result("ALL_GREEN", declared_failed=0, declared_errors=0)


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
