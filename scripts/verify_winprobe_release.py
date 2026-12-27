"""Verify aep-winprobe version/toolchain provenance inputs and SHA256SUMS.

Used in CI before and after signing/publishing the sidecar binary.  Pure stdlib,
offline, read-only except for writing ``SHA256SUMS`` beside the built binary.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_versions(repo_root: Path, expected: str = "0.2.0") -> dict:
    crate = repo_root / "native" / "aep-winprobe"
    cargo_toml = (crate / "Cargo.toml").read_text(encoding="utf-8")
    cargo_lock = (crate / "Cargo.lock").read_text(encoding="utf-8")
    main_rs = (crate / "src" / "main.rs").read_text(encoding="utf-8")
    toolchain = (crate / "rust-toolchain.toml").read_text(encoding="utf-8")
    readme = (crate / "README.md").read_text(encoding="utf-8")
    winprobe_py = (repo_root / "src" / "agent_evolution_protocol" / "coordination" / "winprobe.py").read_text(encoding="utf-8")

    cargo_ver = re.search(r'(?m)^version\s*=\s*"([^"]+)"', cargo_toml)
    lock_pkg = re.search(r'(?ms)\[\[package\]\]\s*name\s*=\s*"aep-winprobe"\s*version\s*=\s*"([^"]+)"', cargo_lock)
    rust_tool_ver = re.search(r'const\s+TOOL_VERSION:\s*&str\s*=\s*"([^"]+)"', main_rs)
    py_tool_ver = re.search(r'EXPECTED_TOOL_VERSION\s*=\s*"([^"]+)"', winprobe_py)
    channel = re.search(r'(?m)^channel\s*=\s*"([^"]+)"', toolchain)
    readme_ver = re.search(r'tool_version\s*=\s*"([^"]+)"', readme)

    versions = {
        "cargo_toml": cargo_ver.group(1) if cargo_ver else None,
        "cargo_lock": lock_pkg.group(1) if lock_pkg else None,
        "main_rs_tool_version": rust_tool_ver.group(1) if rust_tool_ver else None,
        "python_expected_tool_version": py_tool_ver.group(1) if py_tool_ver else None,
        "readme_tool_version": readme_ver.group(1) if readme_ver else None,
    }
    bad = {k: v for k, v in versions.items() if v != expected}
    if bad:
        raise SystemExit(f"version mismatch (expected {expected}): {bad}")
    if not channel or channel.group(1) != "1.101.0":
        raise SystemExit(f"rust-toolchain channel must be pinned 1.101.0, got {channel and channel.group(1)}")

    if 'SCHEMA = "aep-winprobe-v1"' not in winprobe_py or 'const SCHEMA: &str = "aep-winprobe-v1"' not in main_rs:
        raise SystemExit("schema must remain aep-winprobe-v1")
    if 'FILE_SHARE_READ = 0x1' not in winprobe_py or "GENERIC_READ = 0x80000000" not in winprobe_py:
        raise SystemExit("winprobe.py must pin GENERIC_READ + FILE_SHARE_READ lock flags")

    pyproject = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    if re.search(r'packages\s*=.*native', pyproject):
        raise SystemExit("native/ must never be packaged into the core wheel")
    return {"versions": versions, "schema": "aep-winprobe-v1", "rust_channel": "1.101.0"}


def write_and_verify_sums(exe: Path, out_sums: Path) -> str:
    digest = sha256_file(exe)
    expected_bytes = f"{digest}  {exe.name}\n".encode("ascii")
    # Explicit newline="\n": Windows default text write would emit CRLF, which breaks
    # `sha256sum -c` on Git Bash / Linux / macOS (CR becomes part of filename).
    with open(out_sums, "wb") as raw_out:
        raw_out.write(expected_bytes)
    # Re-read raw bytes (no universal-newline hiding of \r) and verify byte-for-byte.
    actual_raw = out_sums.read_bytes()
    actual = sha256_file(exe)
    if b"\r" in actual_raw or actual_raw != f"{actual}  {exe.name}\n".encode("ascii"):
        raise SystemExit("SHA256SUMS raw LF bytes do not match built binary hash")
    return actual


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--exe", default=None, help="Built aep-winprobe.exe to hash and verify")
    parser.add_argument("--expect-sha256", default=None, help="Optional expected SHA-256 (e.g. re-downloaded asset)")
    parser.add_argument("--write-sums", action="store_true")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    report = check_versions(repo_root)
    if args.exe:
        exe = Path(args.exe).resolve()
        if not exe.is_file():
            raise SystemExit(f"built binary missing: {exe}")
        if args.write_sums:
            digest = write_and_verify_sums(exe, exe.parent / "SHA256SUMS")
        else:
            digest = sha256_file(exe)
            sums_raw = (exe.parent / "SHA256SUMS").read_bytes()
            if b"\r" in sums_raw or sums_raw != f"{digest}  {exe.name}\n".encode("ascii"):
                raise SystemExit("SHA256SUMS file raw LF bytes mismatch with binary")
        if args.expect_sha256 and digest != args.expect_sha256.lower():
            raise SystemExit(f"SHA-256 mismatch: expected {args.expect_sha256}, got {digest}")
        report["exe"] = str(exe)
        report["exe_sha256"] = digest
        report["sha256sums_verified"] = True
    report["ok"] = True
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
