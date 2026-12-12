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
import re
import sqlite3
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


#: Client applications that display a remaining-quota number in their sidebar.
QUOTA_APPS = ("Qoder", "WorkBuddy", "CodeBuddy", "Trae", "Trae CN", "Lingma")
#: Key shapes that were actually found on a real machine.
#:
#: An allowlist, not a keyword scan.  A scan for "usage" matches
#: ``icube.dollarUsageBillingNotice.hasSeen`` (a "have you seen this notice"
#: flag), ``...-usages`` (a last-used marker), and -- most expensively -- this
#: repository's own source code, which Qoder indexes into ``graph.db``.  A grep
#: that finds the word "usage" is not a usage record.
QUOTA_KEY_SHAPES = ("creditusage", "creditbalance", "userplan", "quota")
#: Shapes that look like counts and are not.
QUOTA_KEY_DECOYS = ("hasseen", "lastused", "billingnotice")


def _quota_databases(appdata: str | None = None,
                     apps: tuple[str, ...] | None = None) -> list[tuple[str, Path]]:
    """Client state databases under the roaming AppData folder.

    There is deliberately **no** ``os.name`` branch.  The layout is defined by
    ``%APPDATA%``, so a host without that variable has no client state to read
    whatever it calls itself; branching on the platform as well would only add a
    second fact to keep true.  It also keeps the branch testable: patching
    ``os.name`` in a test breaks ``pathlib`` on Linux, because ``Path`` picks its
    flavour from that same attribute, which is how such a branch gets "tested"
    without ever being exercised.
    """
    base = appdata if appdata is not None else os.environ.get("APPDATA")
    if not base:
        return []
    found = []
    for app in (QUOTA_APPS if apps is None else apps):
        path = Path(base) / app / "User" / "globalStorage" / "state.vscdb"
        if path.is_file():
            found.append((app, path))
    return found


def _quota_rows(path: Path) -> list[tuple[str, str]]:
    """Key/value pairs in a VS Code state database, read without taking a lock."""
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, timeout=1.0)
        try:
            rows = con.execute("select key, value from ItemTable").fetchall()
        finally:
            con.close()
    except (OSError, ValueError, sqlite3.Error):
        # A locked or corrupt database is not an answer either way.
        raise
    out = []
    for key, value in rows:
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        out.append((str(key), str(value)))
    return out


def _numbers_in(value: str) -> dict:
    """Numeric fields of a plaintext record, or ``{}``.

    Only numbers count.  A record full of strings may still be a quota, but
    reporting it as readable would be the same guess this probe exists to avoid.
    """
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: item for key, item in data.items()
            if isinstance(item, (int, float)) and not isinstance(item, bool)}


def _short_key(key: str) -> str:
    """``secret://{"extensionId":"x","key":"y"}`` becomes ``x:y``."""
    match = re.search(r'"extensionId"\s*:\s*"([^"]*)".*?"key"\s*:\s*"([^"]*)"', key)
    if match:
        return f"{match.group(1)}:{match.group(2)}"
    return key.replace("secret://", "")


def probe_usage_quota(appdata: str | None = None,
                      apps: tuple[str, ...] | None = None) -> dict:
    """Can a remaining-quota number be read as state?  On this host: no.

    Measured 2026-12-12, and recorded because every tier was tried:

    * **protocol** -- Qoder and WorkBuddy do listen on loopback
      (``127.0.0.1:9089``, ``18488``, ``18489``) and answer JSON, but every
      documented-looking route returns 404.  An internal RPC with undiscoverable
      paths is not an interface.
    * **file** -- the only structured record is a ``secret://`` value, stored as
      a ``v10`` Chromium envelope.  ``CryptUnprotectData`` on it is refused; the
      AES key lives in ``Local State`` behind DPAPI, so decrypting it means
      building a secret-store decryptor.  That is not a metrics read and it does
      not belong in a diagnostic.
    * **file, tempting but false** -- ``CodeBuddy-auth-...-usages`` reads like a
      count and is 113 bytes of ``{extensionId, extensionName, scopes,
      lastUsed}``: which extension was used, not how much.
    * **file, false positive worth naming** -- searching these directories for
      ``prompt_tokens`` finds matches in ``ai_tracker/*.jsonl`` and ``graph.db``,
      because Qoder indexes *source code* and this repository contains that word.
      A grep that finds the word "usage" is not a usage record.
    * **uia** -- ``Qoder`` exposes 14 elements, 5 named, all window chrome.  The
      sidebar is not in the tree.
    * **ocr** -- the sidebar is readable, but the number appears only after
      navigating to the panel, and an OCR'd number has no cross-check: ``10.0``
      and ``100`` are the same readback.

    So the answer is a measured absence, and the reason distinguishes "no record
    exists" from "a record exists and is encrypted" -- the remedies differ.
    """
    databases = _quota_databases(appdata, apps)
    records: list[dict] = []
    readable: list[dict] = []
    unreadable: list[str] = []
    for app, path in databases:
        try:
            rows = _quota_rows(path)
        except (OSError, ValueError, sqlite3.Error) as exc:
            unreadable.append(f"{app}: {type(exc).__name__}")
            continue
        for key, value in rows:
            low = key.lower()
            if any(decoy in low for decoy in QUOTA_KEY_DECOYS):
                continue
            if not any(shape in low for shape in QUOTA_KEY_SHAPES):
                continue
            encrypted = key.startswith("secret://")
            record = {"app": app, "key": _short_key(key), "encrypted": encrypted}
            if not encrypted:
                numbers = _numbers_in(value)
                if numbers:
                    record["numbers"] = numbers
                    readable.append(record)
            records.append(record)
    if not databases:
        return _absent("NO_CLIENT_STATE", method="sqlite",
                       searched=list(QUOTA_APPS if apps is None else apps))
    if readable:
        # Found a plaintext record with numbers in it.  Reported as available and
        # *not* exercised: whether those numbers are a quota is the caller's call,
        # and calling one would be the guess this probe refuses to make.
        return _present("sqlite", exercised=False, records=readable,
                        note="plaintext numeric fields found; check which one is the "
                             "count before using it")
    if not records:
        return _absent("NO_QUOTA_RECORD", method="sqlite",
                       databases=[app for app, _ in databases],
                       unreadable=unreadable,
                       note="nothing in these databases looks like a count; the "
                            "number is displayed in the UI and nowhere else")
    if any(not row["encrypted"] for row in records):
        return _absent("QUOTA_RECORD_NOT_A_COUNT", method="sqlite",
                       records=records, unreadable=unreadable,
                       note="a plaintext record exists but holds no numbers")
    return _absent("QUOTA_RECORD_ENCRYPTED", method="sqlite",
                   records=records, unreadable=unreadable,
                   note="a v10 Chromium secret; the AES key is in Local State behind "
                        "DPAPI, so reading it means building a secret-store decryptor "
                        "for a cached number of unknown age")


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
    Capability("usage-quota", FILE,
               "a remaining-quota or credit number, readable as state",
               probe_usage_quota),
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
                 "executable was found and not run; 'run' means it answered once; "
                 "'sqlite' means the answer came from parsing another application's "
                 "state database. Found is not the same as works, which is what "
                 "'exercised' says."),
    }
