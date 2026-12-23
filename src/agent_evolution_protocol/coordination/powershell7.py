"""Strict PowerShell 7 resolver (TASK-007 / FI-01).

Windows PowerShell 5.1 cannot run ``#Requires -Version 7.0`` adapter scripts and
misreads UTF-8 adapter output.  Every AEP desktop adapter therefore resolves
PowerShell 7 through this one fail-closed helper:

1. ``shutil.which`` on PATH (``pwsh.exe``, then ``pwsh``);
2. standard install roots under ``%ProgramFiles%`` / ``%ProgramFiles(x86)%``
   (plus the conventional ``C:\\Program Files``);
3. otherwise raise :class:`PowerShell7Missing` with ``PWSH7_MISSING``.

There is deliberately no fallback to ``powershell.exe`` (5.1).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

DIAGNOSTIC_CODE = "PWSH7_MISSING"
_EXECUTABLES = ("pwsh.exe", "pwsh")
_STANDARD_ROOTS = (r"C:\Program Files", r"C:\Program Files (x86)")


class PowerShell7Missing(RuntimeError):
    """Raised when PowerShell 7 cannot be located; never degrade to 5.1."""

    diagnostic_code = DIAGNOSTIC_CODE

    def __init__(self, detail: str = "") -> None:
        message = (
            f"{DIAGNOSTIC_CODE}: PowerShell 7 (pwsh.exe) is required; "
            "Windows PowerShell 5.1 is not an accepted fallback"
        )
        if detail:
            message = f"{message} [{detail}]"
        super().__init__(message)


def resolve_pwsh7(*, env: dict[str, str] | None = None,
                  path: str | None = None) -> str:
    """Return a PowerShell 7 executable path or fail closed.

    The ``shutil.which`` result is returned verbatim so callers that inherit a
    mocked PATH in tests keep their exact executable token; only the standard
    install-root fallback returns a concrete ``pwsh.exe`` path.
    """
    environ = os.environ if env is None else env
    search_path = environ.get("PATH", "") if path is None else path
    explicit = env is not None or path is not None
    for name in _EXECUTABLES:
        found = shutil.which(name, path=search_path) if explicit else shutil.which(name)
        if found:
            return found

    roots: list[str] = []
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        raw = environ.get(key)
        if raw and raw not in roots:
            roots.append(raw)
    for raw in _STANDARD_ROOTS:
        if raw not in roots:
            roots.append(raw)
    seen: set[str] = set()
    for raw in roots:
        key = os.path.normcase(raw)
        if key in seen:
            continue
        seen.add(key)
        candidate = Path(raw) / "PowerShell" / "7" / "pwsh.exe"
        if candidate.is_file():
            return str(candidate)
    raise PowerShell7Missing()


def pwsh7_argv(script: str | Path, *args: str) -> list[str]:
    """Build a canonical PowerShell 7 script invocation."""
    return [
        resolve_pwsh7(), "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(script), *args,
    ]


def verify_pwsh7(executable: str | None = None, *, timeout: float = 15.0) -> dict:
    """Confirm the resolved executable actually starts and is PowerShell 7.

    A path that merely exists is not enough: it may be a stale shim, a 5.1
    binary renamed to ``pwsh.exe``, or an inaccessible file.  Return structured
    diagnostics instead of letting a caller continue with an unverified shell.
    """
    try:
        resolved = executable or resolve_pwsh7()
    except PowerShell7Missing as exc:
        return {"ok": False, "executable": "", "major": None,
                "diagnostic_code": DIAGNOSTIC_CODE, "error": str(exc)}
    try:
        completed = subprocess.run(
            [resolved, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
             "Write-Output $PSVersionTable.PSVersion.Major"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "executable": resolved, "major": None,
                "diagnostic_code": "PWSH7_EXEC_VERIFY_FAILED",
                "error": f"{type(exc).__name__}: {exc}"}
    lines = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
    major = None
    if lines:
        try:
            major = int(lines[-1])
        except ValueError:
            major = None
    ok = completed.returncode == 0 and major == 7
    return {
        "ok": ok,
        "executable": resolved,
        "major": major,
        "diagnostic_code": "" if ok else "PWSH7_VERSION_MISMATCH",
        "error": "" if ok else (
            f"expected PowerShell 7, got exit={completed.returncode} "
            f"major={major!r} stderr={(completed.stderr or '').strip()[:200]}"),
    }


#: Documented legacy exceptions where Windows PowerShell 5.1 is deliberately
#: isolated in a helper process (never a main AEP adapter launch).
LEGACY_51_ISLANDS = (
    "src/agent_evolution_protocol/coordination/wake_adapters/windows_ocr_compat.ps1",
    "src/agent_evolution_protocol/coordination/wake_adapters/uia_session.ps1",
)


def audit_call_sites(package_root: str | Path, *, repo_root: str | Path | None = None) -> dict:
    """Static call-site coverage audit for unified PowerShell 7 resolution.

    Scans Python sources for direct 5.1 references and standalone ``pwsh``
    discovery outside :mod:`powershell7` so drift is detected mechanically.
    """
    base = Path(package_root)
    python_hits: list[dict] = []
    for path in sorted(base.rglob("*.py")):
        rel = str(path.relative_to(repo_root) if repo_root else path)
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "powershell.exe" in line.lower() or "shutil.which(\"pwsh" in line:
                python_hits.append({"path": rel, "line": lineno, "text": line.strip()})
    allowed = (
        "coordination/command_memory.py",          # knowledge-base patterns/examples
        "coordination/safety_gate.py",             # blocking regexes
        "coordination/insight_miner.py",           # classification regex
        "coordination/powershell7.py",             # resolver itself
    )
    unexpected = [h for h in python_hits
                  if not any(h["path"].endswith(suffix) for suffix in allowed)]
    return {
        "schema": "aep-pwsh7-call-site-audit-v1",
        "python_hits": python_hits,
        "unexpected_python_hits": unexpected,
        "documented_legacy_islands": list(LEGACY_51_ISLANDS),
        "clean": not unexpected,
    }
