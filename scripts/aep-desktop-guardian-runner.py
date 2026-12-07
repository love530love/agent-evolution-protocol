"""Direct project-owned-Python entry point for the scheduled Desktop Guardian.

The project runtime's ``Scripts/python.exe`` is a Windows virtual-environment
redirector.  Task Scheduler can stop that redirector while leaving the real
base-Python Guardian alive.  This runner is invoked by the resolved base
interpreter instead, so the scheduled task owns the actual Guardian process.
It restores only this project's source and package layers; it is not a
general-purpose environment launcher.

Which interpreter that is matters.  The portable runtime under
``.tools/portable-python`` carries its own base install inside the repository
and ships ``pythonw.exe``, so it is preferred: a clone reproduces it and no
console window is created.  A venv under ``.tools/agent-runtime`` is only a
fallback, because its ``pyvenv.cfg`` ``home`` points at whatever interpreter
built it.

The task runs without a console, so this runner also puts the Guardian's own
stdout/stderr on disk.  A resident process that dies silently is not
diagnosable: the 2026-12-06 19:37 child exit left nothing behind for exactly
that reason.
"""
from __future__ import annotations

import os
from pathlib import Path
import site
import sys


REPOSITORY = Path(__file__).resolve().parents[1]
SOURCE = REPOSITORY / "src"
LOG_MAX_BYTES = 5 * 1024 * 1024


def _package_layers() -> list[Path]:
    """Repository-owned package locations, in priority order.

    The portable runtime comes first because it is the only one whose base
    install lives inside the repository: a clone can reproduce it, and its
    ``pythonw.exe`` runs without a console.  ``agent-runtime`` stays as a
    fallback for workspaces that already built a venv, but a venv's
    ``pyvenv.cfg`` ``home`` points at whatever interpreter created it, so it is
    not a self-sufficient runtime on its own.
    """
    layers: list[Path] = []
    portable = REPOSITORY / ".tools" / "portable-python"
    if portable.is_dir():
        for candidate in sorted(portable.glob("python-*-win-amd64")):
            layers.append(candidate / "Lib" / "site-packages")
    layers.append(REPOSITORY / ".tools" / "agent-runtime" / "Lib" / "site-packages")
    layers.append(REPOSITORY / ".tools" / "desktop-sdk" / "Lib" / "site-packages")
    layers.append(REPOSITORY / ".venv" / "Lib" / "site-packages")
    return layers


def _coord_root(argv: list[str]) -> Path:
    for index, item in enumerate(argv):
        if item == "--coord-root" and index + 1 < len(argv):
            return Path(argv[index + 1])
        if item.startswith("--coord-root="):
            return Path(item.split("=", 1)[1])
    return REPOSITORY / "coordination"


def _redirect(argv: list[str]) -> None:
    log = _coord_root(argv) / "runtime" / "aep-desktop-guardian.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.is_file() and log.stat().st_size > LOG_MAX_BYTES:
            os.replace(log, log.with_name(log.name + ".1"))
        handle = log.open("a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return
    sys.stdout = handle
    sys.stderr = handle
    print("=== guardian start "
          f"{__import__('datetime').datetime.now().astimezone().isoformat()} "
          f"argv={argv} interpreter={sys.executable} "
          f"prefix={sys.prefix} ===", flush=True)


if SOURCE.is_dir():
    sys.path.insert(0, str(SOURCE))
for layer in _package_layers():
    if layer.is_dir():
        site.addsitedir(str(layer))

from agent_evolution_protocol.coordination.resident_guardian import main  # noqa: E402


if __name__ == "__main__":
    _redirect(sys.argv[1:])
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:  # a traceback on disk beats a silent disappearance
        import traceback
        traceback.print_exc()
        sys.stdout.flush()
        raise SystemExit(1)
