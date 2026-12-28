"""Offline structural validator for independent AI review verdicts."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

LINT_SCHEMA = "aep-verdict-lint-v1"

REQUIRED_SECTIONS = (
    "INDEPENDENT_FIRST_ANSWER",
    "UPGRADE_BLUEPRINT",
    "AVAILABILITY_HARDENING",
    "USABILITY_ENHANCEMENT",
    "ADOPT_BORROW_REJECT",
    "BUFFA_FUSION",
    "MILESTONES",
    "VETO_ITEMS",
    "TOP3_NEXT_ACTIONS",
)

_PRIORITY_RE = re.compile(r"\bP[012]\b")
_INDEPENDENCE_RE = re.compile(r"不引用|不猜测|不迎合|独立判断|独立首答|仅依据本包")


def lint_verdict(path: Path, *, commit: str | None = None) -> dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    missing = [name for name in REQUIRED_SECTIONS if name not in text]
    priorities = sorted(set(_PRIORITY_RE.findall(text)))
    commit_ok = True if commit is None else (commit in text)
    independence_ok = bool(_INDEPENDENCE_RE.search(text))
    ok = not missing and len(priorities) >= 2 and commit_ok and independence_ok
    return {
        "schema": LINT_SCHEMA,
        "read_only": True,
        "path": str(path),
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "chars": len(text),
        "status": "FORMAT_VALID" if ok else "FORMAT_INVALID",
        "independence_verified": False,
        "independence_note": "Structural presence of an independence statement only; cannot prove non-exposure to other reviewers.",
        "missing_sections": missing,
        "priorities_found": priorities,
        "commit_expected": commit,
        "commit_found": commit_ok,
        "independence_statement_found": independence_ok,
    }
