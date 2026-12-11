"""What this host can actually do, asked rather than assumed.

The point is not a feature list.  It is to answer one question honestly: **for
any given piece of state, what is the strongest thing on this machine that can
read it?**  Every automation failure this project has had came from reading
state at the wrong tier -- pixels when a protocol existed, a heartbeat file when
the OS process was the fact, a process name when only argv could prove
ownership.

So capabilities are ordered by the *source of truth* they consult:

    protocol   the component answers for itself (its own CLI, its own API)
    file       a file, a log, a trace or a handle records what happened
    uia        the window tree describes the interface
    ocr        pixels are the only thing left

Strongest first, always.  A row here is a claim about what exists, and the
``method`` field says how strong that claim is:

    path   the executable was found; it has not been run
    run    it was executed once, non-destructively, and answered
    error  the probe itself failed -- which is not the same as "not installed"

Three rules are load-bearing:

1. **A probe never changes state.**  No installs, no settings, no power state.
   ``awake`` is detected by finding it, not by keeping the machine awake.
2. **A probe that raised is reported as an error, not as absent.**  "Not
   installed" and "I could not tell" have different remedies, and collapsing
   them is how a working tool gets written off.
3. **Absence of a capability is not a failure of this report.**  The matrix
   exists to be read, not to pass.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

SCHEMA = "aep-host-capabilities-v1"

PROTOCOL = "protocol"
FILE = "file"
UIA = "uia"
OCR = "ocr"
TIERS = (PROTOCOL, FILE, UIA, OCR)
TIER_RANK = {tier: index for index, tier in enumerate(TIERS)}
TIER_NOTE = {
    PROTOCOL: "the component answers for itself",
    FILE: "a file, log, trace or handle records it",
    UIA: "the window tree describes the interface",
    OCR: "pixels are the only thing left",
}

#: A probe is allowed one short-lived process.  Beyond this the matrix is no
#: longer a diagnostic, it is a load test.
PROBE_TIMEOUT = 10.0


@dataclass(frozen=True)
class Capability:
    name: str
    tier: str
    provides: str
    probe: Callable[[], dict]


# --------------------------------------------------------------------------- #
# plumbing
# --------------------------------------------------------------------------- #
def _run(argv: list[str], *, timeout: float = PROBE_TIMEOUT) -> dict:
    """Run one short-lived process and report what happened.

    ``CREATE_NO_WINDOW`` because a probe that flashes a console window on the
    user's desktop is indistinguishable from an automation bug.
    """
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    started = time.monotonic()
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace", shell=False,
                              creationflags=flags)
    except subprocess.TimeoutExpired:
        return {"ok": False, "why_not": "TIMEOUT",
                "elapsed_ms": round((time.monotonic() - started) * 1000)}
    except OSError as exc:
        return {"ok": False, "why_not": f"OSError: {exc}",
                "elapsed_ms": round((time.monotonic() - started) * 1000)}
    return {"ok": done.returncode == 0, "returncode": done.returncode,
            "stdout": (done.stdout or "")[:4000], "stderr": (done.stderr or "")[:1000],
            "elapsed_ms": round((time.monotonic() - started) * 1000)}


def _powertoys_candidates() -> list[Path]:
    roots = []
    for variable in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(variable)
        if base:
            roots.append(Path(base) / "PowerToys")
    return roots


def powertoys_root() -> "Path | None":
    """Where PowerToys lives, or ``None``.

    Both layouts are checked because they are both real: the packaged build
    puts its executables under ``%LOCALAPPDATA%\\PowerToys`` while an older
    machine-wide install used ``%ProgramFiles%``.
    """
    for candidate in _powertoys_candidates():
        if (candidate / "PowerToys.exe").is_file():
            return candidate
    return None


def _tool(name: str) -> "Path | None":
    """A PowerToys executable by relative name, if it exists."""
    root = powertoys_root()
    if root is None:
        return None
    path = root / name
    return path if path.is_file() else None


def _system_tool(name: str) -> "Path | None":
    """A system executable, without asking the shell to search PATH."""
    for folder in (os.environ.get("SystemRoot", r"C:\Windows") + r"\System32",):
        path = Path(folder) / name
        if path.is_file():
            return path
    return None


def _absent(why: str, *, method: str = "path", **evidence: Any) -> dict:
    return {"available": False, "method": method, "why_not": why,
            "exercised": False, "evidence": dict(evidence)}


def _present(method: str, *, exercised: bool = True, **evidence: Any) -> dict:
    return {"available": True, "method": method, "why_not": "",
            "exercised": exercised, "evidence": dict(evidence)}


# --------------------------------------------------------------------------- #
# probes -- each one non-destructive, each one cheap
# --------------------------------------------------------------------------- #
def probe_powertoys() -> dict:
    root = powertoys_root()
    if root is None:
        return _absent("POWERTOYS_NOT_FOUND",
                       searched=[str(path) for path in _powertoys_candidates()])
    try:
        executables = [item.name for item in root.iterdir() if item.suffix == ".exe"]
    except OSError as exc:
        return _absent(f"UNREADABLE: {exc}", evidence={"root": str(root)})
    return _present("path", exercised=False, root=str(root), executables=len(executables),
                    clis=sorted(name for name in executables if "CLI" in name))


def probe_dsc() -> dict:
    """Found, not exercised.

    ``PowerToys.DSC.exe --version`` measured 1.3-6.2 s on this host -- it is a
    .NET host and the cost is startup, not work.  A diagnostic that takes six
    seconds to say "installed" is a diagnostic nobody runs, so the matrix stops
    at the path and the cost is paid only when someone actually reads a setting.
    """
    exe = _tool("PowerToys.DSC.exe")
    if exe is None:
        return _absent("DSC_NOT_FOUND")
    return {"available": True, "method": "path", "why_not": "", "exercised": False,
            "evidence": {"path": str(exe),
                         "resources": ["settings", "profile"],
                         "note": "get/set/test/export over 27 modules; not run here"}}


def probe_file_locksmith() -> dict:
    """Found, and deliberately not exercised.

    Measured on this host (2026-12-11): spawned from a non-interactive process,
    ``FileLocksmithCLI.exe --json <path>`` did not return within 6 s for a temp
    file, for ``notepad.exe``, or even for a path that does not exist -- while
    the same call typed into an interactive shell returned
    ``{"processes":[]}`` immediately.  A capability that only answers when a
    human is watching is not a capability for this project, so the probe stops
    at "it is installed" and says so instead of burning ten seconds per run to
    rediscover the hang.
    """
    exe = _tool("FileLocksmithCLI.exe")
    if exe is None:
        return _absent("FILELOCKSMITH_NOT_FOUND")
    return {"available": True, "method": "path", "why_not": "",
            "exercised": False,
            "evidence": {"path": str(exe),
                         "note": "hung for >6s when spawned unattended (measured "
                                 "2026-12-11); not wired to an action"}}


def probe_fancyzones() -> dict:
    """Found, not exercised here.

    ``get-active-layout`` takes 2-4 s on this host, which is the entire budget
    of a diagnostic.  ``window-geometry`` exercises the same binary on demand
    and fails loudly when its text format changes, so the matrix does not need
    to pay for it twice.
    """
    exe = _tool(Path("bin") / "PowerToys.FancyZones.CLI.exe")
    if exe is None:
        return _absent("FANCYZONES_CLI_NOT_FOUND")
    return {"available": True, "method": "path", "why_not": "", "exercised": False,
            "evidence": {"path": str(exe), "format": "text",
                         "note": "exercised by the window-geometry action, not here"}}


def probe_awake() -> dict:
    exe = _tool("PowerToys.Awake.exe")
    if exe is None:
        return _absent("AWAKE_NOT_FOUND")
    # Not run: running it changes the machine's power state, and a probe that
    # keeps the host awake is a side effect, not a measurement.
    return _present("path", exercised=False, path=str(exe),
                    note="detected only; running it changes the power state")


def probe_etw() -> dict:
    wpr = _system_tool("wpr.exe")
    logman = _system_tool("logman.exe")
    if wpr is None and logman is None:
        return _absent("NO_ETW_TOOL")
    return _present("path", exercised=False,
                    wpr=str(wpr) if wpr else "", logman=str(logman) if logman else "",
                    note="process start/stop with command line, from a trace")


def probe_schtasks() -> dict:
    exe = _system_tool("schtasks.exe")
    if exe is None:
        return _absent("SCHTASKS_NOT_FOUND")
    return _present("path", exercised=False, path=str(exe))


def probe_uia() -> dict:
    try:
        from . import a11y
    except ImportError as exc:
        return _absent(f"IMPORT: {exc}")
    try:
        status = a11y.check()
    except Exception as exc:  # the probe must not take the report down
        return _absent(f"{type(exc).__name__}: {exc}", method="run")
    enabled = bool(status.get("enabled", status.get("available")))
    return {"available": enabled, "method": "run", "exercised": True,
            "why_not": "" if enabled else "UIA_DISABLED",
            "evidence": {key: status.get(key) for key in
                         ("enabled", "elevation", "self_elevation") if key in status}}


# --------------------------------------------------------------------------- #
# geometry: the one capability with a consumer today
# --------------------------------------------------------------------------- #
def parse_monitors(text: str) -> list[dict]:
    """Split ``get-monitors`` output into per-monitor field maps.

    The format is text, not JSON, so this parser is the only thing standing
    between a caller and silently-wrong numbers.  It therefore keeps every raw
    field it saw and lets the caller decide what a missing one means -- it never
    substitutes a default.
    """
    monitors: list[dict] = []
    current: "dict | None" = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        # "Monitor 1:" opens a block; "Monitor: XXX2757" is a field inside one.
        if line.startswith("Monitor ") and line.endswith(":"):
            current = {"label": line[:-1]}
            monitors.append(current)
            continue
        if current is None or ":" not in line:
            continue
        key, _, value = line.partition(":")
        current[key.strip()] = value.strip()
    return [item for item in monitors if "Resolution" in item or "Monitor" in item]


def _size(value: str) -> "tuple[int, int] | None":
    try:
        width, _, height = str(value).partition("x")
        return int(width), int(height)
    except (TypeError, ValueError):
        return None


def _point(value: str) -> "tuple[int, int] | None":
    text = str(value).strip().strip("()")
    try:
        left, _, top = text.partition(",")
        return int(left), int(top)
    except (TypeError, ValueError):
        return None


def monitors() -> dict:
    """Monitor geometry, as numbers, or a plain statement that it is unavailable.

    ``scale`` is ``dpi / 96`` because that ratio is where OCR coordinates go
    wrong: a 144 DPI panel means a physical pixel is not the pixel a window
    reports, and a band boundary computed in the wrong space lands nowhere.
    """
    exe = _tool(Path("bin") / "PowerToys.FancyZones.CLI.exe")
    if exe is None:
        return {"available": False, "why_not": "FANCYZONES_CLI_NOT_FOUND",
                "monitors": [], "format": "text"}
    result = _run([str(exe), "get-monitors"])
    if not result["ok"]:
        return {"available": False,
                "why_not": result.get("why_not") or f"EXIT_{result.get('returncode')}",
                "monitors": [], "format": "text"}
    parsed = parse_monitors(result.get("stdout") or "")
    if not parsed:
        return {"available": False, "why_not": "UNPARSED_FORMAT", "monitors": [],
                "format": "text", "stdout": (result.get("stdout") or "")[:400]}
    rows = []
    for item in parsed:
        resolution = _size(item.get("Resolution", ""))
        work_area = _size(item.get("Work Area", ""))
        position = _point(item.get("Position", ""))
        try:
            dpi = int(str(item.get("DPI", "")).strip())
        except ValueError:
            dpi = None
        rows.append({
            "label": item.get("label", ""),
            "name": item.get("Monitor", ""),
            "resolution": list(resolution) if resolution else None,
            "work_area": list(work_area) if work_area else None,
            "position": list(position) if position else None,
            "dpi": dpi,
            "scale": round(dpi / 96.0, 3) if dpi else None,
            "complete": bool(resolution and work_area and position and dpi),
        })
    return {"available": True, "why_not": "", "monitors": rows, "format": "text",
            "complete": all(row["complete"] for row in rows)}


CAPABILITIES = (    Capability("powertoys", PROTOCOL, "the PowerToys CLI surface on this host",
               probe_powertoys),
    Capability("powertoys-dsc", PROTOCOL,
               "declarative get/set/test over PowerToys module settings",
               probe_dsc),
    Capability("file-locksmith", PROTOCOL, "which process holds a file open",
               probe_file_locksmith),
    Capability("fancyzones", PROTOCOL, "monitor work area and active layout geometry",
               probe_fancyzones),
    Capability("awake", PROTOCOL, "keep the machine awake, bound to a pid",
               probe_awake),
    Capability("etw", FILE, "process start/stop with command line, from a trace",
               probe_etw),
    Capability("schtasks", FILE, "scheduling that outlives this process",
               probe_schtasks),
    Capability("uia", UIA, "the element tree of a window", probe_uia),
)


def matrix() -> dict:
    """Probe every capability and return the whole picture.

    A probe that raises becomes a row with ``available: None`` and
    ``method: "error"``.  It is listed in ``errors`` so a caller can tell a
    broken instrument from a missing tool.
    """
    rows = []
    for capability in CAPABILITIES:
        started = time.monotonic()
        try:
            result = capability.probe()
        except Exception as exc:  # noqa: BLE001 -- one bad probe is not a report
            result = {"available": None, "method": "error", "exercised": False,
                      "why_not": f"{type(exc).__name__}: {exc}", "evidence": {}}
        rows.append({
            "name": capability.name,
            "tier": capability.tier,
            "provides": capability.provides,
            "available": result.get("available"),
            "method": result.get("method", "path"),
            "exercised": result.get("exercised"),
            "why_not": result.get("why_not", ""),
            "evidence": result.get("evidence") or {},
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        })
    rows.sort(key=lambda row: (TIER_RANK.get(row["tier"], len(TIERS)), row["name"]))

    available = [row["name"] for row in rows if row["available"] is True]
    missing = [row["name"] for row in rows if row["available"] is False]
    errors = [row["name"] for row in rows if row["method"] == "error"]
    exercised = [row["name"] for row in rows if row["exercised"] is True]
    return {
        "schema": SCHEMA,
        "platform": sys.platform,
        "tiers": {tier: TIER_NOTE[tier] for tier in TIERS},
        "capabilities": rows,
        "available": available,
        "missing": missing,
        "errors": errors,
        "exercised": exercised,
        "unexercised": [row["name"] for row in rows
                        if row["available"] is True and row["exercised"] is not True],
        "strongest": available[0] if available else "",
        "note": ("Ordered by source of truth, strongest first. 'path' means the "
                 "executable was found and not run; 'run' means it answered once. "
                 "Found is not the same as works, which is what 'exercised' says."),
    }
