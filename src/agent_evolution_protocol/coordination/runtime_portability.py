"""Prove whether the interpreter running AEP is self-sufficient.

The repository is supposed to carry its own runtime.  When it does not, three
things break at once and they break *silently*:

1. a fresh clone cannot reproduce the capability, because the interpreter lives
   at a path that only exists on the machine that built it;
2. a console window appears out of nowhere, because the entry point is a
   ``python.exe`` that allocates one;
3. ``pip install`` lands in the *host* interpreter instead of a project-owned
   environment, so the repository's declared dependencies stop describing what
   actually runs.

This module turns all three into a machine-readable verdict so "not
self-sufficient" becomes a red light in CI instead of something an operator has
to remember.  It is read-only: no subprocesses, no imports of optional
packages, no writes, no network, no elevation.

Two inspection modes exist because they answer different questions:

``process``      what is running *right now* (the CLI default)
``runtime_dir``  what a declared portable runtime *on disk* would do (CI)

The distinction matters: CI legitimately runs on a host interpreter, yet it
still must assert that the repository ships a self-sufficient runtime.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

__all__ = ["inspect_process", "inspect_runtime_dir", "main"]

SCHEMA = "aep-runtime-portability-v1"

# A verdict is ordered worst-last so callers can compare severities.
VERDICT_SELF_SUFFICIENT = "SELF_SUFFICIENT"
VERDICT_UNVERIFIED = "PROJECT_RUNTIME_UNVERIFIED"
VERDICT_HOST_BASE = "HOST_BASE_INTERPRETER"
VERDICT_HOST = "HOST_INTERPRETER"

NOTE = (
    "Read-only. SELF_SUFFICIENT requires the interpreter, its base install and "
    "its site-packages to live inside the repository. A console launcher is "
    "reported separately because it affects experience, not reproducibility. "
    "No subprocess is started and no path is hardcoded to a drive letter."
)

# Directory names that never carry importable top-level packages.
_NON_PACKAGE_SUFFIXES = (".dist-info", ".egg-info", ".pth", ".egg-link")
_NON_PACKAGE_NAMES = {"__pycache__", "site-packages", "pip", "setuptools", "wheel"}


def _is_inside(path: Path, root: Path) -> bool:
    """True when *path* is *root* or below it, case-insensitively on Windows."""
    try:
        candidate = os.path.normcase(str(Path(path).resolve()))
        anchor = os.path.normcase(str(Path(root).resolve()))
    except OSError:  # pragma: no cover - unreachable paths are simply outside
        return False
    if candidate == anchor:
        return True
    return candidate.startswith(anchor + os.sep)


def _relative(path: Path, root: Path) -> str:
    """Repository-relative rendering so output never leaks an absolute drive."""
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return str(path)


def _read_pyvenv_home(prefix: Path) -> str:
    """Return ``pyvenv.cfg``'s ``home`` value, or "" when there is no venv.

    An embeddable distribution has no ``pyvenv.cfg`` at all: its base install
    *is* its own directory, which is exactly what self-sufficiency needs.
    """
    cfg = Path(prefix) / "pyvenv.cfg"
    if not cfg.is_file():
        return ""
    try:
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:  # pragma: no cover - unreadable config is reported as empty
        return ""
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().lower() == "home":
            return value.strip()
    return ""


def _third_party_packages(site_dirs: list[Path]) -> list[str]:
    """Top-level importable names installed in *site_dirs*, sorted.

    Names shipped with CPython itself (``pip``, ``setuptools``, ``wheel``) are
    excluded: they are packaging machinery, not capability dependencies.
    """
    found: set[str] = set()
    for directory in site_dirs:
        try:
            entries = list(Path(directory).iterdir())
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name in _NON_PACKAGE_NAMES or name.startswith("_"):
                continue
            if name.endswith(_NON_PACKAGE_SUFFIXES):
                continue
            if entry.is_dir() and (entry / "__init__.py").is_file():
                found.add(name)
            elif entry.is_file() and entry.suffix in {".py", ".pyd"} and name != "__init__.py":
                found.add(Path(name).stem)
    return sorted(found)


def _site_dirs(sys_path: list[str], prefix: Path) -> list[Path]:
    """Directories on *sys_path* that look like an installed package location."""
    wanted = ("site-packages", "dist-packages")
    result: list[Path] = []
    for raw in sys_path:
        if not raw:
            continue
        candidate = Path(raw)
        if candidate.name in wanted:
            result.append(candidate)
    if not result:
        fallback = Path(prefix) / "Lib" / "site-packages"
        if fallback.is_dir():
            result.append(fallback)
    return result


def _row(name: str, ok: bool, code: str, detail: str, fix: str) -> dict:
    return {"name": name, "ok": bool(ok), "code": code, "detail": str(detail), "fix": fix}


def _verdict(checks: dict[str, dict]) -> str:
    if not checks["interpreter_inside_repo"]["ok"]:
        return VERDICT_HOST
    if not checks["base_install_inside_repo"]["ok"]:
        return VERDICT_HOST_BASE
    return VERDICT_SELF_SUFFICIENT


def inspect_process(workspace: Path, *, executable: str | None = None,
                    prefix: str | None = None, sys_path: list[str] | None = None) -> dict:
    """Inspect the interpreter described by the arguments (defaults: this process)."""
    workspace = Path(workspace).resolve()
    exe = Path(executable or sys.executable).resolve()
    root = Path(prefix or sys.prefix).resolve()
    path_entries = list(sys_path if sys_path is not None else sys.path)

    home = _read_pyvenv_home(root)
    sites = _site_dirs(path_entries, root)
    third_party = _third_party_packages(sites)

    inside = _is_inside(exe, workspace)
    base_inside = _is_inside(root, workspace) and (not home or _is_inside(Path(home), workspace))
    # A ``python.exe`` allocates a console when it has none; ``pythonw.exe`` does not.
    console = exe.name.lower() == "python.exe"

    checks = {
        "interpreter_inside_repo": _row(
            "interpreter_inside_repo", inside,
            "INTERPRETER_IN_REPO" if inside else "INTERPRETER_OUTSIDE_REPO",
            _relative(exe, workspace) if inside else str(exe),
            "point every entry point at .tools/portable-python/<dir>/python.exe"),
        "base_install_inside_repo": _row(
            "base_install_inside_repo", base_inside,
            "BASE_INSTALL_IN_REPO" if base_inside else "BASE_INSTALL_OUTSIDE_REPO",
            _relative(root, workspace) if _is_inside(root, workspace) else str(root),
            "a venv whose pyvenv.cfg home points outside the repo cannot survive a clone; "
            "install the portable runtime instead"),
        "console_launcher": _row(
            "console_launcher", not console,
            "HEADLESS_LAUNCHER" if not console else "CONSOLE_LAUNCHER",
            exe.name,
            "use pythonw.exe (or a hidden host) so no empty black window is created"),
        "third_party_outside_repo": _row(
            "third_party_outside_repo",
            all(_is_inside(site, workspace) for site in sites) if sites else True,
            "SITE_PACKAGES_IN_REPO" if all(_is_inside(site, workspace) for site in sites) else "SITE_PACKAGES_OUTSIDE_REPO",
            ", ".join(_relative(site, workspace) for site in sites) or "(none on sys.path)",
            "install dependencies with --target into the repository runtime"),
    }

    verdict = _verdict(checks)
    return {
        "schema": SCHEMA,
        "source": "process",
        "note": NOTE,
        "workspace": str(workspace),
        "interpreter": {
            "executable": str(exe),
            "executable_relative": _relative(exe, workspace),
            "prefix": str(root),
            "prefix_relative": _relative(root, workspace),
            "pyvenv_home": home or "",
            "console_launcher": console,
            "version": ".".join(str(part) for part in sys.version_info[:3]),
        },
        "site_packages": [_relative(site, workspace) if _is_inside(site, workspace) else str(site)
                          for site in sites],
        "stdlib_only": not third_party,
        "third_party": third_party,
        "checks": checks,
        "verdict": verdict,
        "self_sufficient": verdict == VERDICT_SELF_SUFFICIENT,
    }


def inspect_runtime_dir(workspace: Path, runtime_dir: Path | None = None) -> dict:
    """Inspect a portable runtime *on disk*, independently of this process.

    This is the CI shape: the test runner may be a host interpreter, but the
    repository still has to ship something a fresh clone can use.
    """
    workspace = Path(workspace).resolve()
    declared = None
    manifest = workspace / "runtime" / "python-runtime.json"
    if manifest.is_file():
        try:
            declared = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            declared = None
    target = Path(runtime_dir) if runtime_dir else None
    if target is None and declared and declared.get("directory"):
        target = workspace / ".tools" / "portable-python" / str(declared["directory"])
    target = Path(target).resolve() if target else None

    exists = bool(target and (target / "python.exe").is_file())
    headless = bool(target and (target / "pythonw.exe").is_file())
    receipt = target / "aep-runtime.json" if target else None
    receipt_ok = bool(receipt and receipt.is_file())
    receipt_version = ""
    if receipt_ok:
        try:
            receipt_version = str(json.loads(receipt.read_text(encoding="utf-8")).get("version", ""))
        except (OSError, ValueError):
            receipt_ok = False

    layer = target / "Lib" / "site-packages" if target else None
    layer_packages = _third_party_packages([layer]) if layer else []

    pth = target / str((declared or {}).get("pth", "python313._pth")) if target else None
    pth_lines: list[str] = []
    if pth and pth.is_file():
        try:
            pth_lines = [line.strip() for line in pth.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            pth_lines = []

    inside = bool(target and _is_inside(target, workspace))
    checks = {
        "runtime_present": _row(
            "runtime_present", exists,
            "PORTABLE_RUNTIME_OK" if exists else "PORTABLE_RUNTIME_MISSING",
            _relative(target, workspace) if inside else str(target),
            "scripts/install-portable-python.ps1 -Install"),
        "runtime_inside_repo": _row(
            "runtime_inside_repo", inside,
            "RUNTIME_IN_REPO" if inside else "RUNTIME_OUTSIDE_REPO",
            _relative(target, workspace) if inside else str(target),
            "keep the runtime under .tools/ so a clone carries it"),
        "runtime_receipt": _row(
            "runtime_receipt", receipt_ok,
            "RUNTIME_RECEIPT_OK" if receipt_ok else "RUNTIME_RECEIPT_MISSING",
            receipt_version or "(no receipt)",
            "re-run scripts/install-portable-python.ps1 -Install to regenerate the inventory"),
        "headless_launcher": _row(
            "headless_launcher", headless,
            "HEADLESS_LAUNCHER" if headless else "NO_HEADLESS_LAUNCHER",
            "pythonw.exe" if headless else "(absent)",
            "the embeddable distribution ships pythonw.exe; do not delete it"),
    }

    ok = exists and inside and receipt_ok
    return {
        "schema": SCHEMA,
        "source": "runtime_dir",
        "note": NOTE,
        "workspace": str(workspace),
        "runtime": {
            "directory": _relative(target, workspace) if inside else (str(target) if target else ""),
            "declared_version": str((declared or {}).get("version", "")),
            "receipt_version": receipt_version,
            "profile": str((declared or {}).get("profile", "")),
            "pth_lines": pth_lines,
            "headless_launcher": headless,
        },
        "capability_layer": {
            "present": bool(layer_packages),
            "path": _relative(layer, workspace) if layer and _is_inside(layer, workspace) else (str(layer) if layer else ""),
            "packages": layer_packages,
        },
        "stdlib_only": not layer_packages,
        "checks": checks,
        "verdict": VERDICT_SELF_SUFFICIENT if ok else VERDICT_UNVERIFIED,
        "self_sufficient": ok,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aep coord-runtime",
        description="Report whether the AEP interpreter is self-sufficient (read-only).")
    parser.add_argument("--workspace", type=Path, default=Path("."))
    parser.add_argument("--runtime-dir", type=Path, default=None,
                        help="inspect a portable runtime on disk instead of this process")
    args = parser.parse_args(argv)
    if args.runtime_dir is not None:
        report = inspect_runtime_dir(args.workspace, args.runtime_dir)
    elif (args.workspace / "runtime" / "python-runtime.json").is_file() and \
            not _is_inside(Path(sys.executable), args.workspace):
        # A host interpreter asking about the repo almost always means "is the
        # shipped runtime usable", so answer that instead of an obvious NO.
        report = inspect_runtime_dir(args.workspace)
    else:
        report = inspect_process(args.workspace)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["self_sufficient"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
