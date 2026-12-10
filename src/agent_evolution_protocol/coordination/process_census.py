"""Attribute live processes to AEP owners -- and refuse to act on a guess.

AEP spawns validation workers, external jobs, desktop MCP workers and (soon) ACP
children.  When one outlives its parent there is currently no way to tell it
apart from the 700-odd processes this machine runs anyway, so the honest answer
to "can we clean up?" is "not without guessing".  This module exists to replace
that guess with evidence.

**Evidence, strongest first**

1. An argv stamp.  Every process AEP starts carries ``--aep-owner=<agent>:<task>:<nonce>``
   on its command line.  Reading a command line needs no elevation beyond
   ``PROCESS_QUERY_LIMITED_INFORMATION`` and no kernel driver, and it survives
   re-parenting -- which a parent-PID walk does not.
2. A lease.  ``<coord_root>/owners/<nonce>.lease`` names the owner and an
   expiry.  A live lease means the owner is still working; an expired or absent
   one means the stamp is the only thing left.
3. Nothing else.  Process name is not evidence: ``python.exe`` is what this
   project runs *and* what a hundred unrelated tools run.

**The rule this module is built around**

> Absence of evidence is not evidence of an orphan.

So there is no "clean up" verb here at all.  The output is a verdict per
process, and ``REAP_CANDIDATE`` requires *both* a stamp and a lease store that
was actually consulted and came back negative.  If the lease store does not
exist, every stamped process is reported as ``ATTRIBUTED_NO_LEASE`` -- we know
it is ours, we do not know whether it should still be alive, and the difference
matters because acting on it would be irreversible.

Killing another program's process is not recoverable.  Leaving one orphan behind
is.  The asymmetry decides every judgement in this file.

**What is stamped, and what deliberately is not**

A stamp is appended to argv, so it is only safe where AEP owns the whole argv:
its own resident hosts (``supervisor``, ``agentd``) and its probe workers.  A
user-supplied command (``external_runner``, ``external_job_worker``) must never
be stamped -- ``git status --aep-owner=...`` is not a git command.  Those
targets are contained by the Windows Job instead, and the census reports them
as ``UNATTRIBUTED`` rather than pretending to know.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re

SCHEMA = "aep-process-census-v1"

#: The argv token AEP writes when it spawns.  One flag, one value, no spaces --
#: so it survives every quoting style a command line can arrive in.
STAMP_FLAG = "--aep-owner"
STAMP_RE = re.compile(r"--aep-owner=([a-z][a-z0-9_-]{0,63}):([^\s:]*):([A-Za-z0-9_.-]{0,64})")

#: Where a spawned process's liveness lease lives, relative to the coord root.
LEASE_DIR = "owners"

#: How long a lease claims its nonce is alive.  A resident host renews lazily;
#: a bounded worker's parent releases it outright when the child exits.
LEASE_TTL_SECONDS = 900.0

AGENT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
NONCE_RE = re.compile(r"^[A-Za-z0-9_.-]{0,64}$")

#: Verdicts.  ``action`` is always "report" -- this module has no kill verb.
KEEP = "KEEP"
REAP_CANDIDATE = "REAP_CANDIDATE"
ATTRIBUTED_NO_LEASE = "ATTRIBUTED_NO_LEASE"
REDUNDANT_SUSPECT = "REDUNDANT_SUSPECT"
UNATTRIBUTED = "UNATTRIBUTED"
FOREIGN = "FOREIGN"

#: Names that are somebody else's program even when they are AEP-adjacent.
CLIENT_NAMES = frozenset({
    "workbuddy-app", "workbuddyai-app", "qoder", "doubao", "chatgpt",
    "yuanbao", "code", "cursor", "chrome", "msedge", "msedgewebview2",
})

#: Runtimes that many unrelated programs embed.  Two roots here is two hosts
#: embedding WebView2, not two copies of one program, so it is never redundancy.
SHARED_RUNTIME = frozenset({"msedgewebview2"})


# --------------------------------------------------------------------------- #
# argv stamp
# --------------------------------------------------------------------------- #
def stamp(agent: str, *, task: str = "", nonce: str = "") -> str:
    """Build the argv token for a process AEP is about to spawn.

    Raises rather than emitting a token that cannot be parsed back: a stamp that
    silently degrades is worse than none, because the census would then report
    "no evidence" for a process it could have identified.
    """
    if not isinstance(agent, str) or not AGENT_RE.fullmatch(agent):
        raise ValueError(f"agent must match {AGENT_RE.pattern}, got {agent!r}")
    if not isinstance(task, str) or ":" in task or any(c.isspace() for c in task):
        raise ValueError("task must be a single token without ':' or whitespace")
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise ValueError(f"nonce must match {NONCE_RE.pattern}, got {nonce!r}")
    return f"{STAMP_FLAG}={agent}:{task}:{nonce}"


def stamped(argv: list[str], agent: str, *, task: str = "", nonce: str = "") -> list[str]:
    """Return *argv* with the stamp appended, leaving the caller's list alone."""
    return [*argv, stamp(agent, task=task, nonce=nonce)]


def parse_stamp(command_line: str) -> dict | None:
    """Extract the owner from a command line, or ``None`` when there is none."""
    if not isinstance(command_line, str) or STAMP_FLAG not in command_line:
        return None
    match = STAMP_RE.search(command_line)
    if match is None:
        return None
    agent, task, nonce = match.group(1), match.group(2), match.group(3)
    return {"agent": agent, "task": task, "nonce": nonce}


def add_owner_argument(parser: argparse.ArgumentParser) -> None:
    """Teach an AEP-owned entrypoint to accept the stamp AEP appends to it.

    Without this the stamp would be an unknown flag, and ``argparse`` exits 2
    before the child does any work -- a stamp that kills its own process is
    worse than no stamp at all.  The value is intentionally unused: the stamp
    is evidence for an outside observer, not configuration for the child.
    """
    parser.add_argument(STAMP_FLAG, dest="aep_owner", default="",
                        help=argparse.SUPPRESS)


# --------------------------------------------------------------------------- #
# native enumeration (Windows; degrades to UNAVAILABLE elsewhere)
# --------------------------------------------------------------------------- #
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PROCESS_COMMAND_LINE_INFORMATION = 60


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _kernels():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    return kernel32, ntdll


def processes() -> list[dict]:
    """``[{pid, parent_pid, exe}]`` for every process, or ``[]`` off Windows.

    Toolhelp needs no handle to the target and no elevation, which is why it is
    the enumeration source rather than WMI: WMI has been unusable on this host
    for weeks at a time (see ``docs/coordination/COMMAND_MEMORY.md``).
    """
    if os.name != "nt":
        return []
    kernel32, _ = _kernels()
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE or not snapshot:
        return []
    found: list[dict] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            found.append({
                "pid": int(entry.th32ProcessID),
                "parent_pid": int(entry.th32ParentProcessID),
                "exe": str(entry.szExeFile),
            })
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return found


def command_line(pid: int) -> str | None:
    """The full command line for *pid*, or ``None`` when it cannot be read.

    ``None`` is the answer for a protected or exited process.  It is never
    turned into "no stamp": "I could not look" and "I looked and there was
    nothing" are different facts, and the census keeps them apart.
    """
    if os.name != "nt":
        return None
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    kernel32, ntdll = _kernels()
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        needed = wintypes.ULONG(0)
        ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFORMATION,
                                        None, 0, ctypes.byref(needed))
        if needed.value == 0 or needed.value > 0x10000:
            return None
        buffer = ctypes.create_string_buffer(needed.value)
        status = ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFORMATION,
                                                 buffer, needed.value,
                                                 ctypes.byref(needed))
        if status != 0:
            return None
        # UNICODE_STRING on x64: Length(2) MaximumLength(2) pad(4) Buffer(8).
        length = ctypes.c_ushort.from_buffer(buffer, 0).value
        pointer = ctypes.c_void_p.from_buffer(buffer, 8).value
        if not pointer or length == 0:
            return None
        base = ctypes.addressof(buffer)
        if base <= pointer < base + needed.value:
            # The usual case: the string lives inside the buffer we just filled.
            return ctypes.wstring_at(pointer, length // 2)
        # Defensive: read it as an absolute address if it points outside.
        return ctypes.wstring_at(pointer, length // 2)
    except (OSError, ValueError):
        return None
    finally:
        kernel32.CloseHandle(handle)


# --------------------------------------------------------------------------- #
# leases
# --------------------------------------------------------------------------- #
def _lease_dir(root) -> Path:
    return Path(root) / LEASE_DIR


def read_lease(root, nonce: str, *, now: datetime | None = None) -> dict:
    """State of one nonce's lease.  ``store`` says whether the store exists.

    A missing store and a missing lease are reported differently: the first
    means nobody has ever written a lease, so nothing can be concluded; the
    second means the store is in use and this nonce is not in it.
    """
    folder = _lease_dir(root)
    if not folder.is_dir():
        return {"store": False, "state": "NO_STORE"}
    path = folder / f"{nonce}.lease"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {"store": True, "state": "ABSENT" if not path.exists() else "UNREADABLE"}
    if not isinstance(payload, dict):
        return {"store": True, "state": "UNREADABLE"}
    now = now or datetime.now(timezone.utc)
    try:
        expires = datetime.fromisoformat(str(payload.get("expires_at", "")))
    except (TypeError, ValueError):
        return {"store": True, "state": "UNREADABLE"}
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= now:
        return {"store": True, "state": "EXPIRED", "expires_at": expires.isoformat(),
                "owner": payload.get("owner")}
    return {"store": True, "state": "LIVE", "expires_at": expires.isoformat(),
            "owner": payload.get("owner")}


def write_lease(root, *, agent: str, task: str = "", nonce: str, pid: int | None = None,
                ttl_seconds: float = LEASE_TTL_SECONDS,
                now: datetime | None = None) -> dict:
    """Claim *nonce* on behalf of *agent*.

    Called by the parent at spawn time, before the child has a chance to
    outlive it.  A lease written afterwards would be a receipt, not a claim,
    and a crash in between would leave the process unattributable.

    ``stamp`` is reused for validation so a lease can never name an owner whose
    argv token would not parse back.
    """
    token = stamp(agent, task=task, nonce=nonce)  # validates all three fields
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) or ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    expires = now + timedelta(seconds=float(ttl_seconds))
    folder = _lease_dir(root)
    folder.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": SCHEMA,
        "agent": agent,
        "task": task,
        "nonce": nonce,
        "owner": f"{agent}:{task}:{nonce}",
        "token": token,
        "pid": pid,
        "created_at": now.isoformat(),
        "expires_at": expires.isoformat(),
    }
    path = folder / f"{nonce}.lease"
    # Write-then-rename: a census running concurrently must never read a
    # half-written lease and conclude "unreadable, therefore dead".
    staging = path.with_suffix(".lease.tmp")
    staging.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(staging, path)
    return {"store": True, "state": "LIVE", "expires_at": expires.isoformat(),
            "owner": payload["owner"], "path": str(path)}


def ensure_lease(root, *, agent: str, task: str = "", nonce: str, pid: int | None = None,
                 ttl_seconds: float = LEASE_TTL_SECONDS,
                 now: datetime | None = None) -> dict:
    """Renew only when less than half the TTL is left.

    A resident host ticks every few seconds; rewriting a file on every tick
    would be pure disk churn for no extra evidence.  Half-life renewal keeps
    the lease continuously true with a write every ~7 minutes instead.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    current = read_lease(root, nonce, now=now)
    if current.get("state") == "LIVE":
        try:
            expires = datetime.fromisoformat(str(current.get("expires_at", "")))
        except (TypeError, ValueError):
            expires = now
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if (expires - now).total_seconds() > float(ttl_seconds) / 2:
            return current
    return write_lease(root, agent=agent, task=task, nonce=nonce, pid=pid,
                       ttl_seconds=ttl_seconds, now=now)


def release_lease(root, nonce: str) -> bool:
    """Drop a claim.  Called by the parent after it observed the child exit."""
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        return False
    path = _lease_dir(root) / f"{nonce}.lease"
    try:
        path.unlink()
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# census
# --------------------------------------------------------------------------- #
def _verdict(entry: dict, owner: dict | None, lease: dict, *, roots: int) -> dict:
    """One verdict per process.  *roots* counts independent instances of the exe.

    "Independent" means the parent is not itself the same executable: Chrome
    runs thirty ``chrome.exe`` processes by design, and calling that redundancy
    would bury the one case that matters under a hundred that do not.
    """
    name = entry["exe"].lower()
    bare = name[:-4] if name.endswith(".exe") else name
    if owner is not None:
        if not lease["store"] or lease.get("state") in ("NO_STORE", "UNREADABLE"):
            return {"verdict": ATTRIBUTED_NO_LEASE, "action": "report",
                    "why": f"the argv stamp names an owner, but liveness is undecidable "
                           f"({str(lease.get('state')).lower()})"}
        if lease["state"] == "LIVE":
            return {"verdict": KEEP, "action": "report",
                    "why": f"lease live until {lease.get('expires_at')}"}
        return {"verdict": REAP_CANDIDATE, "action": "report",
                "why": f"argv stamp present and the lease store was consulted: "
                       f"{lease['state'].lower()}"}
    if bare in CLIENT_NAMES:
        if roots > 1 and bare not in SHARED_RUNTIME:
            return {"verdict": REDUNDANT_SUSPECT, "action": "report",
                    "why": f"{roots} independent {entry['exe']} trees; multiple copies "
                           f"may be the user's own choice, so this is never automatic"}
        return {"verdict": FOREIGN, "action": "report",
                "why": "a client program AEP attaches to but does not spawn"}
    if bare in ("python", "pythonw"):
        return {"verdict": UNATTRIBUTED, "action": "report",
                "why": "an interpreter with no stamp: AEP's, or anybody else's"}
    return {"verdict": FOREIGN, "action": "report",
            "why": "no AEP evidence; not ours to judge"}


def _root_counts(listing: list[dict]) -> dict[str, int]:
    """How many independent trees each executable name has."""
    members: dict[str, set[int]] = {}
    for entry in listing:
        members.setdefault(entry["exe"].lower(), set()).add(entry["pid"])
    counts: dict[str, int] = {}
    for entry in listing:
        name = entry["exe"].lower()
        if entry["parent_pid"] in members[name]:
            continue
        counts[name] = counts.get(name, 0) + 1
    return counts


def census(root, *, limit: int | None = None, now: datetime | None = None,
           verdict: str | None = None) -> dict:
    """Classify every process.  Read-only: nothing is stopped, killed or written."""
    if os.name != "nt":
        return {"schema": SCHEMA, "status": "UNAVAILABLE",
                "reason": "process attribution is implemented for Windows only",
                "processes": []}
    listing = processes()
    roots = _root_counts(listing)
    store = _lease_dir(root).is_dir()
    rows: list[dict] = []
    for entry in listing:
        if limit is not None and len(rows) >= limit:
            break
        line = command_line(entry["pid"])
        owner = parse_stamp(line) if line else None
        if owner is not None:
            lease = read_lease(root, owner["nonce"], now=now)
        else:
            lease = {"store": store, "state": "NOT_APPLICABLE"}
        judged = _verdict(entry, owner, lease, roots=roots.get(entry["exe"].lower(), 1))
        if verdict is not None and judged["verdict"] != verdict:
            continue
        rows.append({**entry, "owner": owner, "lease": lease, **judged,
                     "command_line_read": line is not None,
                     "self": entry["pid"] == os.getpid()})
    totals: dict[str, int] = {}
    for row in rows:
        totals[row["verdict"]] = totals.get(row["verdict"], 0) + 1
    return {
        "schema": SCHEMA,
        "status": "OK",
        "scanned": len(rows),
        "totals": totals,
        "attributed": sum(1 for row in rows if row["owner"] is not None),
        "reap_candidates": [row["pid"] for row in rows
                            if row["verdict"] == REAP_CANDIDATE],
        "processes": rows,
        "note": ("This command never stops a process. A REAP_CANDIDATE is a "
                 "question for a person, not an instruction for a tool."),
    }

