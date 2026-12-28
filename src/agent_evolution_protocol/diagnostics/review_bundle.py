"""Read-only, byte-bounded independent review bundle generator.

Generates deterministic multi-AI review chunks from an exact commit, including
red-line file hashes and the exact diff. Inputs are identical for every reviewer
by construction; no repository state is modified.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .doctor import RED_LINE_BASELINES, sha256_file

BUNDLE_SCHEMA = "aep-review-bundle-v1"
COMMIT_RE = re.compile(r"^[0-9a-f]{7,64}$")
MIN_SPLIT_BYTES = 200
MAX_SPLIT_BYTES = 200000


class ReviewBundleError(ValueError):
    """Raised for invalid arguments or unreadable exact-commit inputs."""


def _git_show(root: Path, commit: str) -> str:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "show", "--format=", "--no-ext-diff",
             "--no-color", "--no-renames", commit],
            cwd=str(root), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30, shell=False, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReviewBundleError(f"git_show_failed: {exc}") from exc
    if proc.returncode != 0:
        raise ReviewBundleError("git_show_failed: " + proc.stderr.strip()[:300])
    return proc.stdout.replace("\r\n", "\n")


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def split_lines(text: str, limit: int) -> list[str]:
    """Split text into UTF-8 byte-bounded chunks on line boundaries."""
    if not text:
        return [""]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in text.split("\n"):
        line_with_nl = line + "\n"
        size = _utf8_len(line_with_nl)
        if size > limit:
            raise ReviewBundleError("line_exceeds_split_bytes")
        if cur and cur_len + size > limit:
            chunks.append("".join(cur).rstrip("\n"))
            cur, cur_len = [], 0
        cur.append(line_with_nl)
        cur_len += size
    if cur:
        chunks.append("".join(cur).rstrip("\n"))
    return chunks


def protocol_footer(index: int, total: int) -> str:
    if index < total:
        return f"（第 {index}/{total} 块结束；未发完前请只回复“收到 {index}/{total}”，不要开始作答。）"
    return f"（第 {total}/{total} 块结束；请按包内独立首答格式给出完整正文。）"


def build_review_bundle(
    root: Path,
    *,
    commit: str,
    split_bytes: int = 2800,
    max_chunks: int = 64,
) -> dict[str, Any]:
    """Build the exact-commit review bundle; strictly read-only."""
    if type(commit) is not str or not COMMIT_RE.fullmatch(commit):
        raise ReviewBundleError("invalid_commit")
    if type(split_bytes) is not int or not (MIN_SPLIT_BYTES <= split_bytes <= MAX_SPLIT_BYTES):
        raise ReviewBundleError("invalid_split_bytes")
    if type(max_chunks) is not int or not (1 <= max_chunks <= 512):
        raise ReviewBundleError("invalid_max_chunks")

    root = Path(root).resolve()
    diff = _git_show(root, commit)
    if not diff.strip():
        raise ReviewBundleError("empty_commit_diff")

    red_lines: dict[str, str] = {}
    for rel, expected in RED_LINE_BASELINES.items():
        path = root / rel
        red_lines[rel] = sha256_file(path) if path.is_file() else "MISSING"

    header_lines = [
        f"[AEP REVIEW COMMIT] {commit}",
        "[AEP REVIEW RED LINES]",
    ]
    for rel in sorted(red_lines):
        header_lines.append(f"  {rel}: {red_lines[rel]}")
    header_lines.append("[AEP REVIEW DIFF]")
    header = "\n".join(header_lines) + "\n"

    # Upper bound for up to 512 chunks: widest index/total digits and longest (non-final) footer.
    overhead = _utf8_len("[AEP REVIEW 100/100]\n") + _utf8_len(protocol_footer(1, 100)) + 1
    body_limit = split_bytes - overhead
    if body_limit < 100:
        raise ReviewBundleError("split_bytes_too_small_for_header")
    body_chunks = split_lines(header + diff, body_limit)
    if len(body_chunks) > max_chunks:
        raise ReviewBundleError("too_many_chunks")

    total = len(body_chunks)
    chunks = [
        "[AEP REVIEW {}/{}]\n{}\n{}".format(i + 1, total, body_chunks[i], protocol_footer(i + 1, total))
        for i in range(total)
    ]
    for chunk in chunks:
        if _utf8_len(chunk) > split_bytes:
            raise ReviewBundleError("chunk_exceeds_split_bytes")

    bundle_text = "\n".join(chunks)
    bundle_digest = hashlib.sha256(bundle_text.encode("utf-8")).hexdigest()
    return {
        "schema": BUNDLE_SCHEMA,
        "read_only": True,
        "commit": commit,
        "split_bytes": split_bytes,
        "total_chunks": total,
        "total_bytes": _utf8_len(bundle_text),
        "bundle_sha256": bundle_digest,
        "diff_sha256": hashlib.sha256(diff.encode("utf-8")).hexdigest(),
        "header_sha256": hashlib.sha256(header.encode("utf-8")).hexdigest(),
        "red_line_sha256": red_lines,
        "chunks": chunks,
    }
