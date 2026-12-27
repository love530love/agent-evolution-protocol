"""Read-only governance doctor: red-line integrity, schemas, pointers and locks.

This module is intentionally pure stdlib and side-effect free. It reports facts
with canonical error codes; it never repairs state, never invokes a model, and
never terminates processes.
"""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from .error_codes import ERROR_CATALOG, format_error

DOCTOR_SCHEMA = "aep-governance-doctor-v1"

# Exact hashes of the protected files at the v0.8.0 release commit 45d275a.
RED_LINE_BASELINES: dict[str, str] = {
    "src/agent_evolution_protocol/coordination/safety_gate.py":
        "88031a43fc6b1d172eab8424a866aeffe656ba9b2b23716ee7aca582a8efc17c",
    "src/agent_evolution_protocol/runtime/ledger.py":
        "da36d17da1c02ee30e3e2eb243920837b658da18a8ee202355c4ed1c932eefd4",
    "tests/test_coord_live.py":
        "352ef00be165bac1f7dab50951a62d666f06ab18810eab30f7349358d699a24d",
}

SAFETY_GATE_SCHEMA = "aep-safety-gate-v1"

CANONICAL_SCHEMAS = (
    "schemas/agent-capability-bundle-v1.schema.json",
    "schemas/dispatch-envelope-v1.schema.json",
    "schemas/event-envelope-v1.schema.json",
    "schemas/execution-provider-catalog-v1.schema.json",
    "schemas/handoff-packet-v1.schema.json",
    "schemas/task-envelope-v2.schema.json",
    "schemas/workspace-snapshot-v1.schema.json",
)

G3_STATES = frozenset({
    "PENDING", "SENT", "ACKED", "SUPERSEDED_BY_FINAL", "ACTIVE", "FINALIZED",
})


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def _git(root: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10, shell=False, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    return proc.returncode, proc.stdout.strip()


def _check(name: str, status: str, code: str | None = None, **fields: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"name": name, "status": status}
    if code:
        row["code"] = code
        row["reason"] = ERROR_CATALOG[code]["reason"]
        row["suggested_action"] = ERROR_CATALOG[code]["suggested_action"]
    row.update(fields)
    return row


def _literal_schema(path: Path) -> str | None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SCHEMA" for t in node.targets
        ):
            if isinstance(node.value, ast.Constant) and type(node.value.value) is str:
                return node.value.value
    return None


def _scan_locks(root: Path | None) -> list[str]:
    if root is None or not root.exists() or not root.is_dir():
        return []
    found: list[str] = []
    for dirpath, dirnames, filenames in __import__("os").walk(root):
        rel = Path(dirpath).relative_to(root)
        depth = 0 if str(rel) == "." else len(rel.parts)
        dirnames[:] = sorted(d for d in dirnames if depth < 2)
        for name in sorted(filenames):
            if name.endswith(".lock"):
                found.append(str((Path(dirpath) / name).relative_to(root)).replace("\\", "/"))
    return found[:64]


def _check_anchor_pointers(workspace: Path | None, checks: list[dict[str, Any]], evidence: dict[str, Any]) -> None:
    if workspace is None or not workspace.is_dir():
        return
    pointers = sorted(workspace.glob("*.latest.json"))[:32]
    evidence["anchor_pack_pointers"] = len(pointers)
    for pointer in pointers:
        name = pointer.name
        try:
            doc = json.loads(pointer.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            checks.append(_check(f"anchor_pointer:{name}", "FAIL", "AEP-G2-001", detail=str(exc)))
            continue
        if not isinstance(doc, dict):
            checks.append(_check(f"anchor_pointer:{name}", "FAIL", "AEP-G2-001", detail="pointer is not an object"))
            continue
        pack_sha = doc.get("pack_sha256")
        manifest_sha = doc.get("manifest_sha256")
        base = name[: -len(".latest.json")]
        if not isinstance(pack_sha, str) or len(pack_sha) != 64:
            checks.append(_check(f"anchor_pointer:{name}", "FAIL", "AEP-G2-001", detail="invalid pack_sha256"))
            continue
        pack = workspace / f"{base}.{pack_sha}.txt"
        manifest = workspace / f"{base}.{pack_sha}.manifest.json"
        if not pack.is_file() or not manifest.is_file():
            checks.append(_check(f"anchor_pointer:{name}", "FAIL", "AEP-G2-002",
                                 expected=f"{base}.{pack_sha}.txt and manifest",
                                 observed="missing content-addressed files"))
            continue
        actual_pack = sha256_file(pack)
        actual_manifest = sha256_file(manifest)
        if actual_pack != pack_sha:
            checks.append(_check(f"anchor_pointer:{name}", "FAIL", "AEP-G2-002",
                                 expected=pack_sha, observed=actual_pack))
            continue
        if isinstance(manifest_sha, str) and manifest_sha != actual_manifest:
            checks.append(_check(f"anchor_pointer:{name}", "FAIL", "AEP-G2-002",
                                 expected=manifest_sha, observed=actual_manifest))
            continue
        checks.append(_check(f"anchor_pointer:{name}", "PASS", pack_sha256=pack_sha,
                             manifest_sha256=actual_manifest))


def _check_review_states(coord_root: Path | None, checks: list[dict[str, Any]]) -> None:
    if coord_root is None or not coord_root.is_dir():
        return
    state_dir = coord_root / "task_states"
    if not state_dir.is_dir():
        return
    files = sorted(state_dir.glob("*.json"))[:32]
    for state_file in files:
        name = state_file.name
        try:
            doc = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            checks.append(_check(f"review_state:{name}", "FAIL", "AEP-G3-004", detail=str(exc)))
            continue
        state = doc.get("state") if isinstance(doc, dict) else None
        if state not in G3_STATES:
            checks.append(_check(f"review_state:{name}", "FAIL", "AEP-G3-004",
                                 expected=sorted(G3_STATES), observed=state))
            continue
        checks.append(_check(f"review_state:{name}", "PASS", state=state))


def run_doctor(
    root: Path,
    *,
    workspace: Path | None = None,
    coord_root: Path | None = None,
) -> dict[str, Any]:
    """Run the governance doctor and return a deterministic JSON-serializable report."""
    root = Path(root).resolve()
    checks: list[dict[str, Any]] = []
    evidence: dict[str, Any] = {}

    checks.append(_check(
        "python_version", "PASS" if sys.version_info >= (3, 10) else "FAIL",
        None if sys.version_info >= (3, 10) else "AEP-DIAG-005",
        expected=">=3.10", observed=".".join(map(str, sys.version_info[:3])),
    ))

    rc, head = _git(root, "rev-parse", "HEAD")
    if rc == 0:
        evidence["commit"] = head
        checks.append(_check("git_commit", "PASS", commit=head))
    else:
        checks.append(_check("git_commit", "FAIL", "AEP-DIAG-005", detail=head))

    rc, dirty = _git(root, "status", "--porcelain")
    if rc == 0:
        lines = [line for line in dirty.splitlines() if line.strip()]
        evidence["dirty_entries"] = len(lines)
        checks.append(_check("git_worktree_clean", "PASS" if not lines else "WARN",
                             None if not lines else "AEP-DIAG-004",
                             dirty_entries=len(lines)))
    else:
        checks.append(_check("git_worktree_clean", "FAIL", "AEP-DIAG-005", detail=dirty))

    red_line_results: dict[str, str] = {}
    for rel, expected in RED_LINE_BASELINES.items():
        path = root / rel
        if not path.is_file():
            red_line_results[rel] = "MISSING"
            checks.append(_check(f"red_line:{rel}", "FAIL", "AEP-DIAG-001",
                                 expected=expected, observed="MISSING"))
            continue
        actual = sha256_file(path)
        red_line_results[rel] = actual
        checks.append(_check(f"red_line:{rel}", "PASS" if actual == expected else "FAIL",
                             None if actual == expected else "AEP-DIAG-001",
                             expected=expected, observed=actual))
    evidence["red_line_sha256"] = red_line_results

    gate_path = root / "src/agent_evolution_protocol/coordination/safety_gate.py"
    actual_schema = _literal_schema(gate_path)
    checks.append(_check("safety_gate_schema", "PASS" if actual_schema == SAFETY_GATE_SCHEMA else "FAIL",
                         None if actual_schema == SAFETY_GATE_SCHEMA else "AEP-DIAG-002",
                         expected=SAFETY_GATE_SCHEMA, observed=actual_schema))

    schema_digests: dict[str, str] = {}
    for rel in CANONICAL_SCHEMAS:
        path = root / rel
        if not path.is_file():
            checks.append(_check(f"schema:{rel}", "WARN", "AEP-DIAG-003", observed="MISSING"))
            continue
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            checks.append(_check(f"schema:{rel}", "WARN", "AEP-DIAG-003", detail=str(exc)))
            continue
        digest = sha256_file(path)
        schema_digests[rel] = digest
        checks.append(_check(f"schema:{rel}", "PASS", sha256=digest))
    evidence["canonical_schema_sha256"] = schema_digests

    admission = root / "config/model_admission.json"
    if admission.is_file():
        try:
            json.loads(admission.read_text(encoding="utf-8"))
            checks.append(_check("model_admission_config", "PASS", sha256=sha256_file(admission)))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            checks.append(_check("model_admission_config", "WARN", "AEP-G1-001", detail=str(exc)))
    else:
        checks.append(_check("model_admission_config", "WARN", "AEP-G1-003", observed="MISSING"))

    locks = sorted(set(_scan_locks(workspace) + _scan_locks(coord_root)))
    evidence["lock_residue"] = locks
    checks.append(_check("lock_residue", "WARN" if locks else "PASS",
                         "AEP-DIAG-004" if locks else None, count=len(locks), files=locks))

    _check_anchor_pointers(workspace, checks, evidence)
    _check_review_states(coord_root, checks)

    counts = {
        "pass": sum(1 for c in checks if c["status"] == "PASS"),
        "warn": sum(1 for c in checks if c["status"] == "WARN"),
        "fail": sum(1 for c in checks if c["status"] == "FAIL"),
    }
    status = "FAIL" if counts["fail"] else ("WARN" if counts["warn"] else "PASS")
    return {
        "schema": DOCTOR_SCHEMA,
        "read_only": True,
        "mutations": [],
        "status": status,
        "summary": counts,
        "checks": checks,
        "evidence": evidence,
        "error_template": format_error("AEP-DIAG-001", expected="<baseline>", observed="<observed>"),
    }
