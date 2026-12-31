"""Cross-session handoff packs (H2): build, verify and deterministic render.

``aep-session-handoff-v1`` is a pure canonical JSON truth source binding an exact
Git commit, repository root commit, controlled file hashes, an optional G2
Anchor Pack pointer, an optional G3 review-transport state, and a bounded delta.
The natural-language render is a read-only projection produced only after a
successful verify and never participates in ``handoff_sha256``.

Build uses a three-phase snapshot (git state + file identities + digests) and
fails closed on any observable difference, including a change between the
second pass and the pre-publish check.  Double/triple reading detects changes
between passes but is not a general atomic multi-file snapshot; the exact
boundary is: the pack describes one validated snapshot generation at the moment
of the final pre-publish check, and a post-publish workspace change is detected
by ``verify`` rather than prevented.  Output is published with a no-clobber
atomic link/rename so an existing valid artifact is never overwritten.

Root identity continuity: ``_verified_root`` verifies the caller root (every
ancestor, POSIX via per-component ``dir_fd`` + ``O_NOFOLLOW`` + fstat identity
binding), re-verifies after ``Path.resolve()``, and returns the verified
``(st_dev, st_ino)`` identity.  Every subsequent file read receives that
identity via ``safe_read_bytes(..., expected_root_identity=...)``: POSIX reads
compare the identity of the actually opened base fd (continuous handle-level
anchoring), while Windows reads use pre-open/post-read path identity checks and
provide verification-time anchoring only -- not equivalent to POSIX (see the
shared path-safety module docstring for the residual same-privilege windows).
Each git-state collection re-checks the identity immediately before and after
the subprocess, rejecting ``verified_root_identity_mismatch`` when the root
was replaced.  A same-privilege ``A->B->A`` oscillation completed entirely
inside one git invocation window (or, on Windows, inside a single read) is an
explicitly documented residual limitation and is not claimed to be eliminated;
a single replacement (``A->B``) is always detected.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import review_transport
from ._safe_paths import (
    PathSafetyError,
    atomic_publish_no_clobber,
    directory_identity,
    safe_read_bytes,
    validate_relative_path,
    validate_safe_label,
)

SCHEMA = "aep-session-handoff-v1"

MAX_PACK_BYTES = 1_048_576
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_FILE_BYTES = 64 * 1024 * 1024
MAX_FILES = 512
MAX_DELTA_LINES = 200
MAX_DELTA_LINE_CHARS = 500
MAX_DELTA_TOTAL_CHARS = 20_000
MAX_REFERENCED_FILES = 200
MAX_REVIEW_CHUNKS = 10000

_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_PACK_FIELDS = frozenset({
    "schema", "created_at_utc", "head_commit", "repository_root_commit",
    "worktree_clean", "target_role", "controlled_files", "anchor_pack",
    "review_state", "delta", "handoff_sha256",
})
_ANCHOR_FIELDS = frozenset({"pointer_path", "pack_sha256", "manifest_sha256"})
_REVIEW_FIELDS = frozenset({
    "state_path", "state_sha256", "overall", "chunks_total", "chunks_acked", "verdict_sha256",
})
_DELTA_FIELDS = frozenset({"summary_lines", "referenced_files"})


class HandoffError(ValueError):
    def __init__(self, code: str, detail: str, *, path: str = "",
                 expected: Any = None, observed: Any = None) -> None:
        self.code = code
        self.detail = detail
        self.path = path
        self.expected = expected
        self.observed = observed
        super().__init__(f"{code}:{detail}")

    def as_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {"ok": False, "code": self.code, "detail": self.detail}
        if self.path:
            row["path"] = self.path
        if self.expected is not None:
            row["expected"] = self.expected
        if self.observed is not None:
            row["observed"] = self.observed
        return row


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise HandoffError("AEP-H2-001", "duplicate_json_key", path=str(key))
        result[key] = value
    return result


def _parse_utc(value: Any, *, field: str = "time", code: str = "AEP-H2-001") -> datetime:
    if type(value) is not str or not _UTC_RE.fullmatch(value):
        raise HandoffError(code, f"invalid_{field}", observed=str(value)[:80])
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise HandoffError(code, f"invalid_{field}", observed=value) from exc
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise HandoffError(code, f"invalid_{field}", observed=value)
    return parsed


def _is_int(value: Any) -> bool:
    return type(value) is int


def _hex(value: Any, pattern: re.Pattern[str], *, field: str, code: str = "AEP-H2-001") -> str:
    if type(value) is not str or not pattern.fullmatch(value):
        raise HandoffError(code, f"invalid_{field}", observed=str(value)[:80])
    return value


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _rel(value: Any, *, field: str) -> str:
    try:
        return validate_relative_path(value, field=field)
    except PathSafetyError as exc:
        raise HandoffError("AEP-H2-004", exc.detail, path=str(value)[:80]) from exc


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(root: Path, *args: str) -> tuple[int, str]:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=str(root), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, shell=False, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HandoffError("AEP-H2-002", "git_failed", observed=str(exc)[:120]) from exc
    return proc.returncode, proc.stdout.strip()


def _git_state(root: Path, expected_identity: tuple[int, int] | None = None) -> dict[str, Any]:
    """Collect git state, bounded by root-identity checks around the subprocess.

    The identity is re-checked immediately before and after the git invocation:
    a root replacement between verification and use (or during git) is detected
    and the git results are rejected.  A same-privilege ``A->B->A`` oscillation
    completed entirely inside one invocation window is an explicitly documented
    residual limitation, consistent with the shared path-safety threat model.
    """
    if expected_identity is not None:
        _check_root_identity(root, expected_identity)
    rc, head = _git(root, "rev-parse", "HEAD")
    if rc != 0 or not _HEX40_RE.fullmatch(head):
        raise HandoffError("AEP-H2-002", "git_head_unavailable", observed=head[:80])
    rc, roots = _git(root, "rev-list", "--max-parents=0", "HEAD")
    root_lines = [line.strip() for line in roots.splitlines() if line.strip()]
    if rc != 0 or len(root_lines) != 1 or not _HEX40_RE.fullmatch(root_lines[0]):
        raise HandoffError("AEP-H2-002", "repository_identity_ambiguous", observed=roots[:120])
    rc, status = _git(root, "status", "--porcelain")
    if rc != 0:
        raise HandoffError("AEP-H2-002", "git_status_failed", observed=status[:120])
    if expected_identity is not None:
        _check_root_identity(root, expected_identity)
    return {
        "head_commit": head,
        "repository_root_commit": root_lines[0],
        "worktree_clean": not any(line.strip() for line in status.splitlines()),
    }


def _stat_identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read_controlled(root: Path, relative: str, total_bytes: int,
                     expected_identity: tuple[int, int] | None = None) -> tuple[dict[str, Any], int]:
    try:
        data, st = safe_read_bytes(root, relative, max_bytes=MAX_FILE_BYTES, code="AEP-H2-003",
                                   expected_root_identity=expected_identity)
    except PathSafetyError as exc:
        code = "AEP-H2-004" if exc.detail in (
            "symlink_or_reparse_rejected", "path_traversal_rejected", "path_absolute_rejected",
            "path_invalid_chars", "path_too_long", "path_too_many_components",
            "platform_unsupported", "identity_unverifiable", "final_path_mismatch",
            "file_identity_mismatch", "directory_identity_mismatch",
            "verified_root_identity_mismatch",
        ) else "AEP-H2-003"
        raise HandoffError(code, exc.detail, path=relative) from exc
    total_bytes += len(data)
    if total_bytes > MAX_TOTAL_FILE_BYTES:
        raise HandoffError("AEP-H2-003", "controlled_files_total_too_large", path=relative)
    return {"sha256": _sha256(data), "bytes": len(data), "identity": _stat_identity(st)}, total_bytes


def _read_json_file(root: Path, relative: str, *, max_bytes: int, code: str,
                    expected_identity: tuple[int, int] | None = None) -> tuple[Any, str, tuple[int, int, int, int, int]]:
    try:
        data, st = safe_read_bytes(root, relative, max_bytes=max_bytes, code=code,
                                   expected_root_identity=expected_identity)
    except PathSafetyError as exc:
        mapped = "AEP-H2-004" if exc.detail in (
            "symlink_or_reparse_rejected", "path_traversal_rejected", "path_absolute_rejected",
            "path_invalid_chars", "path_too_long", "path_too_many_components",
            "platform_unsupported", "identity_unverifiable", "final_path_mismatch",
            "file_identity_mismatch", "directory_identity_mismatch",
            "verified_root_identity_mismatch",
        ) else code
        raise HandoffError(mapped, exc.detail, path=relative) from exc
    try:
        text = data.decode("utf-8")
        parsed = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except HandoffError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise HandoffError(code, "invalid_json", path=relative) from exc
    return parsed, _sha256(data), _stat_identity(st)


def _anchor_snapshot(root: Path, pointer_path: str,
                     expected_identity: tuple[int, int] | None = None) -> dict[str, Any]:
    pointer_rel = _rel(pointer_path, field="anchor_pointer_path")
    pointer, pointer_sha, pointer_identity = _read_json_file(
        root, pointer_rel, max_bytes=MAX_PACK_BYTES, code="AEP-H2-001",
        expected_identity=expected_identity
    )
    if not isinstance(pointer, dict):
        raise HandoffError("AEP-H2-001", "anchor_pointer_not_object", path=pointer_rel)
    if pointer.get("schema") != "aep-anchor-pack-pointer-v1":
        raise HandoffError("AEP-H2-001", "anchor_pointer_schema_mismatch", path=pointer_rel)
    pack_sha = _hex(pointer.get("pack_sha256"), _HEX64_RE, field="pack_sha256")
    manifest_sha = _hex(pointer.get("manifest_sha256"), _HEX64_RE, field="manifest_sha256")
    pack_file = pointer.get("pack_file")
    manifest_file = pointer.get("manifest_file")
    for field, value in (("pack_file", pack_file), ("manifest_file", manifest_file)):
        if type(value) is not str or "/" in value or "\\" in value or value in ("", ".", ".."):
            raise HandoffError("AEP-H2-001", f"invalid_{field}", path=pointer_rel)
    base_dir = pointer_rel.rsplit("/", 1)[0] if "/" in pointer_rel else ""
    pack_rel = f"{base_dir}/{pack_file}" if base_dir else pack_file
    manifest_rel = f"{base_dir}/{manifest_file}" if base_dir else manifest_file
    _rel(pack_rel, field="anchor_pack_file")
    _rel(manifest_rel, field="anchor_manifest_file")
    try:
        pack_data, pack_st = safe_read_bytes(root, pack_rel, max_bytes=MAX_FILE_BYTES, code="AEP-H2-001",
                                             expected_root_identity=expected_identity)
        manifest_data, manifest_st = safe_read_bytes(root, manifest_rel, max_bytes=MAX_PACK_BYTES, code="AEP-H2-001",
                                                     expected_root_identity=expected_identity)
    except PathSafetyError as exc:
        mapped = "AEP-H2-004" if exc.detail in (
            "symlink_or_reparse_rejected", "path_traversal_rejected", "path_absolute_rejected",
            "path_invalid_chars", "path_too_long", "path_too_many_components",
            "platform_unsupported", "identity_unverifiable", "final_path_mismatch",
            "file_identity_mismatch", "directory_identity_mismatch",
            "verified_root_identity_mismatch",
        ) else "AEP-H2-001"
        raise HandoffError(mapped, exc.detail, path=exc.path) from exc
    if _sha256(pack_data) != pack_sha:
        raise HandoffError("AEP-H2-001", "anchor_pack_sha_mismatch", path=pack_rel,
                           expected=pack_sha, observed=_sha256(pack_data))
    if _sha256(manifest_data) != manifest_sha:
        raise HandoffError("AEP-H2-001", "anchor_manifest_sha_mismatch", path=manifest_rel,
                           expected=manifest_sha, observed=_sha256(manifest_data))
    return {
        "pointer_path": pointer_rel,
        "pack_sha256": pack_sha,
        "manifest_sha256": manifest_sha,
        "pointer_sha256": pointer_sha,
        "pack_file": pack_rel,
        "manifest_file": manifest_rel,
        "identities": {
            pointer_rel: pointer_identity,
            pack_rel: _stat_identity(pack_st),
            manifest_rel: _stat_identity(manifest_st),
        },
    }


def _review_snapshot(root: Path, state_path: str,
                     expected_identity: tuple[int, int] | None = None) -> dict[str, Any]:
    state_rel = _rel(state_path, field="review_state_path")
    state, state_sha, identity = _read_json_file(
        root, state_rel, max_bytes=MAX_PACK_BYTES, code="AEP-H2-001",
        expected_identity=expected_identity
    )
    try:
        validated = review_transport.validate_state(state)
    except review_transport.ReviewTransportError as exc:
        raise HandoffError("AEP-H2-001", "review_state_invalid", path=state_rel,
                           observed=str(exc)[:120]) from exc
    chunks_acked = sum(1 for chunk in validated["chunks"] if chunk["state"] == "ACKED")
    return {
        "state_path": state_rel,
        "state_sha256": state_sha,
        "overall": validated["overall_state"],
        "chunks_total": validated["total_chunks"],
        "chunks_acked": chunks_acked,
        "verdict_sha256": validated["verdict_sha256"],
        "identity": identity,
    }


def _collect_snapshot(root: Path, controlled: list[str], anchor_pointer: str | None,
                      review_state: str | None,
                      expected_identity: tuple[int, int] | None = None) -> dict[str, Any]:
    git_state = _git_state(root, expected_identity)
    files: dict[str, dict[str, Any]] = {}
    total = 0
    for relative in controlled:
        entry, total = _read_controlled(root, relative, total, expected_identity)
        files[relative] = entry
    anchor = (_anchor_snapshot(root, anchor_pointer, expected_identity)
              if anchor_pointer else None)
    review = (_review_snapshot(root, review_state, expected_identity)
              if review_state else None)
    return {"git": git_state, "files": files, "anchor": anchor, "review": review}


def _validate_controlled_list(controlled_files: Any) -> list[str]:
    if type(controlled_files) is not list or len(controlled_files) > MAX_FILES:
        raise HandoffError("AEP-H2-003", "invalid_controlled_files")
    seen: set[str] = set()
    result: list[str] = []
    for item in controlled_files:
        rel = _rel(item, field="controlled_file")
        if rel in seen:
            raise HandoffError("AEP-H2-003", "duplicate_controlled_file", path=rel)
        seen.add(rel)
        result.append(rel)
    return sorted(result)


def _validate_delta(summary_lines: Any, referenced_files: Any, controlled: list[str]) -> dict[str, Any]:
    if type(summary_lines) is not list or len(summary_lines) > MAX_DELTA_LINES:
        raise HandoffError("AEP-H2-001", "invalid_delta_summary_lines")
    total_chars = 0
    lines: list[str] = []
    for line in summary_lines:
        if type(line) is not str or len(line) > MAX_DELTA_LINE_CHARS or _CONTROL_RE.search(line):
            raise HandoffError("AEP-H2-001", "invalid_delta_line")
        total_chars += len(line)
        lines.append(line)
    if total_chars > MAX_DELTA_TOTAL_CHARS:
        raise HandoffError("AEP-H2-001", "delta_summary_too_long")
    if type(referenced_files) is not list or len(referenced_files) > MAX_REFERENCED_FILES:
        raise HandoffError("AEP-H2-001", "invalid_referenced_files")
    controlled_set = set(controlled)
    refs: list[str] = []
    for item in referenced_files:
        rel = _rel(item, field="referenced_file")
        if rel not in controlled_set:
            raise HandoffError("AEP-H2-001", "referenced_file_not_controlled", path=rel)
        refs.append(rel)
    if len(set(refs)) != len(refs):
        raise HandoffError("AEP-H2-001", "duplicate_referenced_file")
    return {"summary_lines": lines, "referenced_files": sorted(refs)}


def _snapshot_diff_code(before: dict[str, Any], after: dict[str, Any]) -> tuple[str, str, str]:
    if before["git"] != after["git"]:
        changed = [key for key in before["git"] if before["git"][key] != after["git"][key]]
        return "AEP-H2-002", "git_snapshot_changed", ",".join(changed)
    if before["files"] != after["files"]:
        changed = sorted(set(before["files"]) | set(after["files"]))
        changed = [p for p in changed if before["files"].get(p) != after["files"].get(p)]
        return "AEP-H2-003", "file_snapshot_changed", ",".join(changed[:5])
    if before["anchor"] != after["anchor"]:
        return "AEP-H2-001", "anchor_snapshot_changed", "anchor_pack"
    if before["review"] != after["review"]:
        return "AEP-H2-001", "review_snapshot_changed", "review_state"
    return "AEP-H2-001", "snapshot_changed", "unknown"


def validate_handoff_pack(pack: Any) -> dict[str, Any]:
    if not isinstance(pack, dict) or set(pack) != _PACK_FIELDS:
        raise HandoffError("AEP-H2-001", "invalid_handoff_fields")
    if pack["schema"] != SCHEMA:
        raise HandoffError("AEP-H2-001", "invalid_handoff_schema")
    _parse_utc(pack["created_at_utc"], field="created_at_utc")
    _hex(pack["head_commit"], _HEX40_RE, field="head_commit")
    _hex(pack["repository_root_commit"], _HEX40_RE, field="repository_root_commit")
    if pack["worktree_clean"] is not True:
        raise HandoffError("AEP-H2-001", "worktree_clean_must_be_true")
    if pack["target_role"] is not None:
        validate_safe_label(pack["target_role"], field="target_role")

    files = pack["controlled_files"]
    if type(files) is not list or len(files) > MAX_FILES:
        raise HandoffError("AEP-H2-001", "invalid_controlled_files")
    seen: set[str] = set()
    ordered: list[str] = []
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "sha256", "bytes"}:
            raise HandoffError("AEP-H2-001", "invalid_controlled_file_entry")
        rel = _rel(item["path"], field="controlled_file")
        if rel in seen:
            raise HandoffError("AEP-H2-001", "duplicate_controlled_file", path=rel)
        seen.add(rel)
        ordered.append(rel)
        _hex(item["sha256"], _HEX64_RE, field="sha256")
        if not _is_int(item["bytes"]) or not (0 <= item["bytes"] <= MAX_FILE_BYTES):
            raise HandoffError("AEP-H2-001", "invalid_controlled_file_bytes", path=rel)
    if ordered != sorted(ordered):
        raise HandoffError("AEP-H2-001", "controlled_files_not_sorted")

    anchor = pack["anchor_pack"]
    if anchor is not None:
        if not isinstance(anchor, dict) or set(anchor) != _ANCHOR_FIELDS:
            raise HandoffError("AEP-H2-001", "invalid_anchor_pack_entry")
        _rel(anchor["pointer_path"], field="anchor_pointer_path")
        _hex(anchor["pack_sha256"], _HEX64_RE, field="pack_sha256")
        _hex(anchor["manifest_sha256"], _HEX64_RE, field="manifest_sha256")

    review = pack["review_state"]
    if review is not None:
        if not isinstance(review, dict) or set(review) != _REVIEW_FIELDS:
            raise HandoffError("AEP-H2-001", "invalid_review_state_entry")
        _rel(review["state_path"], field="review_state_path")
        _hex(review["state_sha256"], _HEX64_RE, field="state_sha256")
        if review["overall"] not in ("ACTIVE", "FINALIZED"):
            raise HandoffError("AEP-H2-001", "invalid_review_overall")
        if not _is_int(review["chunks_total"]) or not (1 <= review["chunks_total"] <= MAX_REVIEW_CHUNKS):
            raise HandoffError("AEP-H2-001", "invalid_chunks_total")
        if not _is_int(review["chunks_acked"]) or not (0 <= review["chunks_acked"] <= review["chunks_total"]):
            raise HandoffError("AEP-H2-001", "invalid_chunks_acked")
        if review["overall"] == "ACTIVE":
            if review["verdict_sha256"] is not None:
                raise HandoffError("AEP-H2-001", "active_review_verdict_must_be_null")
        else:
            _hex(review["verdict_sha256"], _HEX64_RE, field="verdict_sha256")

    delta = pack["delta"]
    if not isinstance(delta, dict) or set(delta) != _DELTA_FIELDS:
        raise HandoffError("AEP-H2-001", "invalid_delta")
    if not isinstance(delta["referenced_files"], list) or not all(
        isinstance(item, dict) and set(item) == {"path", "sha256"}
        for item in delta["referenced_files"]
    ):
        raise HandoffError("AEP-H2-001", "invalid_referenced_files")
    ref_paths = [item["path"] for item in delta["referenced_files"]]
    _validate_delta(delta["summary_lines"], ref_paths, ordered)
    if ref_paths != sorted(ref_paths):
        raise HandoffError("AEP-H2-001", "referenced_files_not_sorted")
    controlled_sha = {item["path"]: item["sha256"] for item in files}
    for item in delta["referenced_files"]:
        _hex(item["sha256"], _HEX64_RE, field="delta_referenced_sha256")
        if item["sha256"] != controlled_sha.get(item["path"]):
            raise HandoffError("AEP-H2-001", "delta_reference_mismatch",
                               path=item["path"], expected=controlled_sha.get(item["path"]),
                               observed=item["sha256"])

    body = {key: value for key, value in pack.items() if key != "handoff_sha256"}
    expected_digest = _sha256(_canonical(body).encode("utf-8"))
    _hex(pack["handoff_sha256"], _HEX64_RE, field="handoff_sha256")
    if pack["handoff_sha256"] != expected_digest:
        raise HandoffError("AEP-H2-001", "handoff_sha256_mismatch",
                           expected=expected_digest, observed=pack["handoff_sha256"])
    return pack


def _verified_root(root: Path) -> tuple[Path, tuple[int, int]]:
    """Verify ``root`` and return ``(resolved_path, verified_identity)``.

    The returned identity is the ``(st_dev, st_ino)`` of the directory that
    was actually verified.  Downstream consumers must observe that identity
    (or reject); the guarantee is graded per platform and no cross-platform
    continuous identity binding is claimed:

    - POSIX reads are anchored to the identity of the actually opened base
      fd (continuous handle-level anchoring).
    - Windows reads receive the pre-verified identity and perform
      pre-open/post-read path identity checks only (verification-time
      anchoring); replacements not observable at check time (e.g. an
      ``A->B->A`` oscillation completed inside a single read) are an
      explicitly documented residual limitation.
    - git-state collection re-checks the identity immediately before and
      after the subprocess; an ``A->B->A`` oscillation completed entirely
      inside one invocation window is likewise not claimed to be eliminated.

    See the shared path-safety module docstring and the module docstring
    ("Root identity continuity") for the full residual-window contract.
    """
    raw = Path(root)
    try:
        identity_before = directory_identity(raw)
        resolved = raw.resolve()
        # Re-verify the resolved path (rejects any symlink swapped in before
        # resolve()) and bind its directory identity to the originally verified
        # one, so verification is anchored to the directory actually used.
        identity_after = directory_identity(resolved)
    except PathSafetyError as exc:
        raise HandoffError("AEP-H2-004", exc.detail, path=exc.path) from exc
    if identity_before != identity_after:
        raise HandoffError(
            "AEP-H2-004", "verified_root_identity_mismatch", path=str(resolved)
        )
    return resolved, identity_after


def _check_root_identity(root: Path, expected: tuple[int, int]) -> None:
    """Reject when the root directory no longer matches its verified identity."""
    try:
        current = directory_identity(root)
    except PathSafetyError as exc:
        raise HandoffError("AEP-H2-004", exc.detail, path=exc.path) from exc
    if current != expected:
        raise HandoffError(
            "AEP-H2-004", "verified_root_identity_mismatch", path=str(root)
        )


def build_handoff_pack(root: Path, *, out_path: Path, controlled_files: list[str],
                       now_utc: str, anchor_pointer: str | None = None,
                       review_state: str | None = None,
                       delta_summary_lines: list[str] | None = None,
                       delta_referenced_files: list[str] | None = None,
                       target_role: str | None = None,
                       expected_commit: str | None = None) -> dict[str, Any]:
    root, root_identity = _verified_root(root)
    if not root.is_dir():
        raise HandoffError("AEP-H2-002", "repository_root_missing", path=str(root))
    _check_root_identity(root, root_identity)
    _parse_utc(now_utc, field="now_utc")
    if target_role is not None:
        validate_safe_label(target_role, field="target_role")
    if expected_commit is not None:
        _hex(expected_commit, _HEX40_RE, field="expected_commit", code="AEP-H2-002")
    controlled = _validate_controlled_list(controlled_files)
    delta_plan = _validate_delta(delta_summary_lines or [], delta_referenced_files or [], controlled)
    if anchor_pointer is not None:
        _rel(anchor_pointer, field="anchor_pointer_path")
    if review_state is not None:
        _rel(review_state, field="review_state_path")

    out_path = Path(out_path)
    out_parent = out_path.parent if str(out_path.parent) else Path(".")
    out_name = out_path.name
    if not out_parent.exists() or not out_parent.is_dir():
        raise HandoffError("AEP-H2-001", "output_directory_missing", path=str(out_parent))
    if (out_path.exists() or out_path.is_symlink()):
        raise HandoffError("AEP-H2-001", "target_exists", path=str(out_path))

    before = _collect_snapshot(root, controlled, anchor_pointer, review_state, root_identity)
    if expected_commit is not None and before["git"]["head_commit"] != expected_commit:
        raise HandoffError("AEP-H2-002", "head_commit_mismatch",
                           expected=expected_commit, observed=before["git"]["head_commit"])
    if not before["git"]["worktree_clean"]:
        raise HandoffError("AEP-H2-002", "worktree_dirty")
    after = _collect_snapshot(root, controlled, anchor_pointer, review_state, root_identity)
    if before != after:
        code, detail, where = _snapshot_diff_code(before, after)
        raise HandoffError(code, detail, path=where)
    final = _collect_snapshot(root, controlled, anchor_pointer, review_state, root_identity)
    if after != final:
        code, detail, where = _snapshot_diff_code(after, final)
        raise HandoffError(code, detail, path=where)

    files = [
        {"path": rel, "sha256": before["files"][rel]["sha256"], "bytes": before["files"][rel]["bytes"]}
        for rel in controlled
    ]
    anchor_field = None
    if before["anchor"] is not None:
        anchor_field = {
            "pointer_path": before["anchor"]["pointer_path"],
            "pack_sha256": before["anchor"]["pack_sha256"],
            "manifest_sha256": before["anchor"]["manifest_sha256"],
        }
    review_field = None
    if before["review"] is not None:
        review_field = {
            "state_path": before["review"]["state_path"],
            "state_sha256": before["review"]["state_sha256"],
            "overall": before["review"]["overall"],
            "chunks_total": before["review"]["chunks_total"],
            "chunks_acked": before["review"]["chunks_acked"],
            "verdict_sha256": before["review"]["verdict_sha256"],
        }
    refs = [
        {"path": rel, "sha256": before["files"][rel]["sha256"]}
        for rel in delta_plan["referenced_files"]
    ]
    body: dict[str, Any] = {
        "schema": SCHEMA,
        "created_at_utc": now_utc,
        "head_commit": before["git"]["head_commit"],
        "repository_root_commit": before["git"]["repository_root_commit"],
        "worktree_clean": True,
        "target_role": target_role,
        "controlled_files": files,
        "anchor_pack": anchor_field,
        "review_state": review_field,
        "delta": {"summary_lines": delta_plan["summary_lines"], "referenced_files": refs},
    }
    pack = dict(body)
    pack["handoff_sha256"] = _sha256(_canonical(body).encode("utf-8"))
    validate_handoff_pack(pack)
    payload = (json.dumps(pack, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    try:
        atomic_publish_no_clobber(out_parent, out_name, payload, conflict_code="AEP-H2-001")
    except PathSafetyError as exc:
        code = "AEP-H2-001" if exc.code == "AEP-H2-001" else exc.code
        raise HandoffError(code, exc.detail, path=exc.path) from exc
    return pack


def _load_pack(pack_path: Path) -> tuple[dict[str, Any], Path]:
    pack_path = Path(pack_path)
    parent = pack_path.parent if str(pack_path.parent) else Path(".")
    if not parent.exists() or not parent.is_dir():
        raise HandoffError("AEP-H2-001", "pack_directory_missing", path=str(parent))
    try:
        raw, _ = safe_read_bytes(parent, pack_path.name, max_bytes=MAX_PACK_BYTES, code="AEP-H2-001")
    except PathSafetyError as exc:
        raise HandoffError("AEP-H2-001", exc.detail, path=exc.path) from exc
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except HandoffError:
        raise
    except (UnicodeDecodeError, ValueError) as exc:
        raise HandoffError("AEP-H2-001", "invalid_pack_json", path=str(pack_path)) from exc
    return validate_handoff_pack(data), parent


def _new_report() -> dict[str, Any]:
    return {
        "ok": False,
        "schema": SCHEMA,
        "commit": None,
        "errors": [],
        "checked": {
            "controlled_files": 0,
            "anchor_pack": False,
            "review_state": False,
            "delta": False,
        },
    }


def _fail(report: dict[str, Any], code: str, detail: str, *, path: str = "",
          expected: Any = None, observed: Any = None) -> dict[str, Any]:
    report["errors"].append({
        "code": code, "detail": detail, "path": path,
        "expected": expected, "observed": observed,
    })
    return report


def _verify_loaded_pack(root: Path, pack: dict[str, Any],
                        expected_identity: tuple[int, int] | None = None) -> dict[str, Any]:
    """Verify an already-loaded pack against ``root`` (read-only, no writes)."""
    report = _new_report()
    report["commit"] = pack["head_commit"]
    try:
        git_state = _git_state(root, expected_identity)
    except HandoffError as exc:
        return _fail(report, exc.code, exc.detail, observed=exc.observed, path=exc.path)
    if git_state["head_commit"] != pack["head_commit"]:
        return _fail(report, "AEP-H2-002", "head_commit_mismatch", path="HEAD",
                     expected=pack["head_commit"], observed=git_state["head_commit"])
    if git_state["repository_root_commit"] != pack["repository_root_commit"]:
        return _fail(report, "AEP-H2-002", "repository_identity_mismatch",
                     path="repository_root_commit",
                     expected=pack["repository_root_commit"],
                     observed=git_state["repository_root_commit"])

    for item in pack["controlled_files"]:
        try:
            data, st = safe_read_bytes(root, item["path"], max_bytes=MAX_FILE_BYTES,
                                       code="AEP-H2-003",
                                       expected_root_identity=expected_identity)
        except PathSafetyError as exc:
            code = "AEP-H2-004" if exc.detail in (
                "symlink_or_reparse_rejected", "path_traversal_rejected", "path_absolute_rejected",
                "platform_unsupported", "identity_unverifiable", "final_path_mismatch",
                "file_identity_mismatch", "directory_identity_mismatch",
                "verified_root_identity_mismatch",
            ) else "AEP-H2-003"
            return _fail(report, code, exc.detail, path=item["path"])
        actual_sha = _sha256(data)
        if len(data) != item["bytes"]:
            return _fail(report, "AEP-H2-003", "controlled_file_size_mismatch", path=item["path"],
                         expected=item["bytes"], observed=len(data))
        if actual_sha != item["sha256"]:
            return _fail(report, "AEP-H2-003", "controlled_file_sha_mismatch", path=item["path"],
                         expected=item["sha256"], observed=actual_sha)
        report["checked"]["controlled_files"] += 1

    if pack["anchor_pack"] is not None:
        try:
            anchor = _anchor_snapshot(root, pack["anchor_pack"]["pointer_path"], expected_identity)
        except HandoffError as exc:
            return _fail(report, exc.code, exc.detail, path=exc.path,
                         expected=exc.expected, observed=exc.observed)
        if anchor["pack_sha256"] != pack["anchor_pack"]["pack_sha256"]:
            return _fail(report, "AEP-H2-001", "anchor_pack_sha_mismatch",
                         path=pack["anchor_pack"]["pointer_path"],
                         expected=pack["anchor_pack"]["pack_sha256"],
                         observed=anchor["pack_sha256"])
        if anchor["manifest_sha256"] != pack["anchor_pack"]["manifest_sha256"]:
            return _fail(report, "AEP-H2-001", "anchor_manifest_sha_mismatch",
                         path=pack["anchor_pack"]["pointer_path"],
                         expected=pack["anchor_pack"]["manifest_sha256"],
                         observed=anchor["manifest_sha256"])
        report["checked"]["anchor_pack"] = True

    if pack["review_state"] is not None:
        try:
            review = _review_snapshot(root, pack["review_state"]["state_path"], expected_identity)
        except HandoffError as exc:
            return _fail(report, exc.code, exc.detail, path=exc.path,
                         expected=exc.expected, observed=exc.observed)
        for field in ("state_sha256", "overall", "chunks_total", "chunks_acked", "verdict_sha256"):
            if review[field] != pack["review_state"][field]:
                return _fail(report, "AEP-H2-001", "review_state_mismatch",
                             path=pack["review_state"]["state_path"],
                             expected=pack["review_state"][field], observed=review[field])
        report["checked"]["review_state"] = True

    by_path = {item["path"]: item["sha256"] for item in pack["controlled_files"]}
    for item in pack["delta"]["referenced_files"]:
        if by_path.get(item["path"]) != item["sha256"]:
            return _fail(report, "AEP-H2-001", "delta_reference_mismatch", path=item["path"],
                         expected=item["sha256"], observed=by_path.get(item["path"]))
    report["checked"]["delta"] = True
    if not git_state["worktree_clean"]:
        return _fail(report, "AEP-H2-002", "worktree_dirty")
    report["ok"] = True
    return report


def verify_handoff_pack(root: Path, pack_path: Path) -> dict[str, Any]:
    """Read-only verification returning a structured report (never writes)."""
    try:
        root, root_identity = _verified_root(root)
        pack, _ = _load_pack(pack_path)
    except HandoffError as exc:
        report = _new_report()
        return _fail(report, exc.code, exc.detail, path=exc.path,
                     expected=exc.expected, observed=exc.observed)
    return _verify_loaded_pack(root, pack, root_identity)


def render_handoff_prompt(root: Path, pack_path: Path) -> dict[str, Any]:
    """Read-only deterministic plain-text rendering after successful verify.

    The pack is loaded and verified once; rendering projects that exact loaded
    object, so there is no second-read window between verify and render.
    """
    try:
        root, root_identity = _verified_root(root)
        pack, _ = _load_pack(Path(pack_path))
    except HandoffError as exc:
        report = _new_report()
        _fail(report, exc.code, exc.detail, path=exc.path,
              expected=exc.expected, observed=exc.observed)
        return {"ok": False, "schema": SCHEMA, "errors": report["errors"],
                "checked": report["checked"]}
    report = _verify_loaded_pack(root, pack, root_identity)
    if not report["ok"]:
        return {
            "ok": False,
            "schema": SCHEMA,
            "errors": report["errors"],
            "checked": report["checked"],
        }
    lines = [
        "AEP SESSION HANDOFF v1",
        f"commit: {pack['head_commit']}",
        f"root_commit: {pack['repository_root_commit']}",
        f"created_at_utc: {pack['created_at_utc']}",
        f"target_role: {pack['target_role'] if pack['target_role'] is not None else 'null'}",
        f"worktree_clean: {'true' if pack['worktree_clean'] else 'false'}",
        f"controlled_files ({len(pack['controlled_files'])}):",
    ]
    for item in pack["controlled_files"]:
        lines.append(f"  - {item['path']} {item['sha256']} {item['bytes']}")
    if pack["anchor_pack"] is None:
        lines.append("anchor_pack: null")
    else:
        anchor = pack["anchor_pack"]
        lines.append(
            f"anchor_pack: pointer={anchor['pointer_path']} pack_sha256={anchor['pack_sha256']} "
            f"manifest_sha256={anchor['manifest_sha256']}"
        )
    if pack["review_state"] is None:
        lines.append("review_state: null")
    else:
        review = pack["review_state"]
        verdict = review["verdict_sha256"] if review["verdict_sha256"] is not None else "null"
        lines.append(
            f"review_state: path={review['state_path']} overall={review['overall']} "
            f"chunks={review['chunks_acked']}/{review['chunks_total']} verdict_sha256={verdict}"
        )
    lines.append(f"delta.summary_lines ({len(pack['delta']['summary_lines'])}):")
    for summary in pack["delta"]["summary_lines"]:
        lines.append(f"  - {summary}")
    lines.append(f"delta.referenced_files ({len(pack['delta']['referenced_files'])}):")
    for item in pack["delta"]["referenced_files"]:
        lines.append(f"  - {item['path']} {item['sha256']}")
    lines.append(f"verify: aep coord-handoff-verify --repo-root <repo> --pack {Path(pack_path).name}")
    return {"ok": True, "schema": SCHEMA, "text": "\n".join(lines) + "\n"}
