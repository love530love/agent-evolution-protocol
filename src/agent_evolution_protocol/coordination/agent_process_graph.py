"""Read-only, evidence-driven agent process graph (AEP native + optional Argus).

The graph is a snapshot, not a control surface.  Toolhelp gives the full
``{pid, parent_pid, exe}`` skeleton; ``NtQueryInformationProcess`` gives command
lines, ``GetProcessTimes`` gives creation times, and leases / Supervisor
state / audit / Job membership give ownership evidence.  Argus MCP is an
optional, strictly read-only second source for resource usage and attributes:
it never supplies command lines or a full parent-PID tree, and its
``startedAt`` is only a cross-check (a >1 s deviation marks identity drift and
drops confidence instead of silently rewriting AEP's identity).

Rules this module does not bend:

* Node identity is ``(pid, started_at)``, never PID alone.
* Parent-child edges must satisfy creation-time monotonicity; a reused parent
  PID breaks the edge and produces an ``orphan_root``, never a guess.
* Ownership evidence is ordered by strength (Job member > parent chain >
  exact ledger session > advisory argv stamp + lease).  Process name, signature
  or path (including anything from Argus) is **never** attribution evidence.
* R12 trust boundary: ``owners/*.lease`` is writable by any same-user process
  and ``--aep-owner`` is deterministic public formatting, not a cryptographic
  credential.  A matching lease therefore yields **advisory** evidence only:
  it never authenticates ownership and never propagates parent-chain
  attribution.  Mandatory ``pid``/``created_at`` binding prevents accidental
  or sloppy forgery, but is explicitly not presented as authentication.
* Every verdict carries ``action="report"``.  Escaped children, PID reuse,
  orphan roots and duplicate trees are reported, never acted on.
* Missing utilization fields stay ``null`` with ``partial=true`` and the list
  of missing PIDs; they are never filled with zero.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Any, Callable

from . import argus_bridge, process_census, process_identity

SCHEMA = "aep-agent-process-graph-v1"
STATUS_OK = "OK"
STATUS_UNAVAILABLE = "UNAVAILABLE"

# Ownership evidence, strongest first.
EVIDENCE_JOB = "aep_job_member"
EVIDENCE_ARGV_LEASE = "aep_argv_lease"
EVIDENCE_PARENT_CHAIN = "aep_parent_chain"
EVIDENCE_LEDGER = "aep_ledger_session"
EVIDENCE_ARGUS_ATTRIBUTE = "argus_attribute"  # attributes only; NEVER attribution
EVIDENCE_NONE = "UNATTRIBUTED"

# R12: honest trust boundary for argv-stamp + lease evidence.
LEASE_AUTHENTICATION = "NONE_SAME_USER_WRITABLE"
AUTHORITATIVE_EVIDENCE = frozenset({EVIDENCE_JOB, EVIDENCE_LEDGER, EVIDENCE_PARENT_CHAIN})
ADVISORY_EVIDENCE = frozenset({EVIDENCE_ARGV_LEASE})

DRIFT_TOLERANCE_SECONDS = 1.0
# Supervisor state.json records started_at when state is written, which can lag
# the child's real creation time by ~1 s.  Use process_identity.verify's legacy
# 2 s tolerance for ledger matching, and degrade confidence above 50 ms rather
# than calling a live supervisor a PID reuse suspect.
LEDGER_TOLERANCE_SECONDS = 2.0
PRECISE_LEDGER_TOLERANCE_SECONDS = 0.05

SHIM_NAMES = frozenset({"cmd.exe", "pwsh.exe", "powershell.exe", "conhost.exe",
                        "cmd", "pwsh", "powershell"})
BROWSER_DRIVER_NAMES = frozenset({"chrome.exe", "msedge.exe", "chromedriver.exe",
                                  "msedgedriver.exe", "msedgewebview2.exe"})
SYSTEM_NAMES = frozenset({"system", "registry", "smss.exe", "csrss.exe",
                          "wininit.exe", "winlogon.exe", "services.exe",
                          "lsass.exe", "svchost.exe", "fontdrvhost.exe",
                          "dwm.exe", "sihost.exe", "idle"})

UTILIZATION_FIELDS = (
    "cpuPercent", "privateMemoryMiB", "workingSetMiB", "commitMiB",
    "diskReadKiBps", "diskWriteKiBps", "networkReceiveKiBps", "networkSendKiBps",
    "gpuPercent", "gpuDedicatedMiB", "threads", "handles",
)
CPU_BUDGET_PERCENT = 85.0
MEMORY_BUDGET_PERCENT = 90.0
TREE_CPU_BUDGET_PERCENT = 150.0


def _iso(value: datetime | str | None) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    text = str(value).strip()
    if not text:
        return None
    try:
        return _iso(parse_iso(text))
    except (ValueError, TypeError):
        return None


def parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp into a UTC-aware datetime."""
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _parse_iso_or_none(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_iso(value)
    except (ValueError, TypeError):
        return None


def _parse_iso_aware_or_none(value: Any) -> datetime | None:
    """Parse a timestamp that explicitly carries an offset or 'Z' (R12 P1-A).

    ``_parse_iso_or_none`` silently assumes UTC for naive strings; a lease
    identity field must never rely on that assumption.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else None
    if not isinstance(value, str) or not value.strip():
        return None
    import re
    text = value.strip()
    if not re.search(r"(?:[Zz]|[+-]\d{2}:\d{2})$", text):
        return None
    parsed = _parse_iso_or_none(text)
    if parsed is None or parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _delta(a: datetime | None, b: datetime | None) -> float | None:
    if a is None or b is None:
        return None
    return abs((a - b).total_seconds())


def _json_lines(path: Path) -> list[dict]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in raw[-2000:]:
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _default_job_members(root: Path) -> tuple[set[int] | None, str]:
    """Read Job membership from Supervisor audit/state; absent means UNKNOWN."""
    members: set[int] = set()
    found = False
    for path, label in ((root / "supervisor" / "audit.jsonl", "supervisor/audit.jsonl"),
                        (root / "supervisor" / "state.json", "supervisor/state.json")):
        if path.name.endswith(".jsonl"):
            rows = _json_lines(path)
        else:
            try:
                rows = [json.loads(path.read_text(encoding="utf-8"))] if path.is_file() else []
            except (OSError, ValueError):
                rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key in ("job_members", "jobMemberPids", "active_process_ids"):
                if key in row and isinstance(row[key], list):
                    found = True
                    for pid in row[key]:
                        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                            members.add(pid)
    if not found:
        return None, "UNKNOWN: supervisor state/audit has no job_members record"
    return members, "supervisor/state.json+audit.jsonl"


def _default_ledger(root: Path) -> list[dict]:
    """Read the Supervisor state/audit ledger (pid + started_at + execution_id)."""
    entries: list[dict] = []
    try:
        from . import coord_supervisor
        state = coord_supervisor.read_state(root)
    except (OSError, ValueError, ImportError):
        state = {}
    supervisor = state.get("supervisor") if isinstance(state.get("supervisor"), dict) else {}
    if isinstance(supervisor.get("pid"), int) and supervisor["pid"] > 0:
        entries.append({"pid": supervisor["pid"], "started_at": supervisor.get("started_at"),
                        "agent": "aep", "role": "aep_supervisor",
                        "execution_id": state.get("execution_id")})
    components = state.get("components") if isinstance(state.get("components"), dict) else {}
    for name, row in components.items():
        if isinstance(row, dict) and isinstance(row.get("pid"), int) and row["pid"] > 0:
            entries.append({"pid": row["pid"], "started_at": row.get("started_at"),
                            "agent": "aep", "role": f"aep_component:{name}",
                            "execution_id": state.get("execution_id")})
    for row in _json_lines(root / "supervisor" / "audit.jsonl"):
        pid = row.get("pid") or row.get("child_pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            entries.append({"pid": pid, "started_at": row.get("started_at")
                            or row.get("child_started_at"),
                            "agent": row.get("agent") or "aep",
                            "role": row.get("role"),
                            "execution_id": row.get("execution_id")})
    return entries


def _default_argus_process(pid: int, bridge: argus_bridge.ArgusBridge) -> dict:
    return bridge.get_process(pid)


def _role_for(node: dict, *, owner: dict | None, ledger_entry: dict | None,
              evidence: str) -> str:
    """Descriptive role label; never decides whether a process is AEP's."""
    if ledger_entry and ledger_entry.get("role"):
        return str(ledger_entry["role"])
    bare = node["exe"].lower().removesuffix(".exe")
    if owner is not None:
        if bare in SHIM_NAMES:
            return "aep_shim"
        if bare in BROWSER_DRIVER_NAMES:
            return "browser_driver"
        if evidence == EVIDENCE_PARENT_CHAIN:
            return "aep_worker"
        task = str(owner.get("task") or "").lower()
        agent = str(owner.get("agent") or "").lower()
        if agent in ("supervisor", "aep") and task in ("resident", "supervisor", ""):
            return "aep_supervisor"
        if task in ("wake", "evolution", "cockpit"):
            return f"aep_component:{task}"
        if task == "agentd" or agent == "agentd":
            return "aep_cli_agent"
        return "aep_worker"
    if bare in SYSTEM_NAMES:
        return "system"
    if bare in SHIM_NAMES or bare in BROWSER_DRIVER_NAMES:
        return "unattributed"
    return "unattributed"


def _node_key(pid: int, started_at: str | None) -> str:
    return f"{pid}@{started_at or 'UNKNOWN'}"


def _summarize_node(node: dict) -> dict:
    return {
        "pid": node["pid"],
        "parent_pid": node["parent_pid"],
        "exe": node["exe"],
        "started_at": node["started_at"],
        "started_at_source": node["started_at_source"],
        "key": node["key"],
        "role": node["role"],
        "owner": node["owner"],
        "verdict": node["verdict"],
        "action": node["action"],
        "confidence": node["confidence"],
    }


def _aggregate_utilization(tree_nodes: list[dict], overview: dict | None) -> dict:
    """Sum fields across a tree; any missing field makes that field null."""
    per_process_network = (overview or {}).get("perProcessNetwork")
    result: dict[str, Any] = {
        "source": argus_bridge.SOURCE,
        "process_count": len(tree_nodes),
        "partial": False,
        "missing_fields": {},
        "over_limit": {},
        "status": argus_bridge.OK,
    }
    for field in UTILIZATION_FIELDS:
        values: list[float] = []
        missing: list[int] = []
        for node in tree_nodes:
            argus = node.get("argus") or {}
            value = argus.get(field) if isinstance(argus, dict) else None
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                values.append(float(value))
            else:
                missing.append(node["pid"])
        if missing:
            result[field] = None
            result["partial"] = True
            result["missing_fields"][field] = missing
        else:
            result[field] = round(sum(values), 3)
    if per_process_network is False:
        for field in ("networkReceiveKiBps", "networkSendKiBps"):
            result[field] = None
            result["partial"] = True
            result["missing_fields"][field] = [n["pid"] for n in tree_nodes]
            result["reason"] = "Argus perProcessNetwork=false"
    logical = ((overview or {}).get("cpu") or {}).get("logicalProcessors")
    if isinstance(logical, (int, float)) and not isinstance(logical, bool) and logical > 0:
        result["logical_processors"] = logical
        cpu = result["cpuPercent"]
        result["over_limit"]["cpuPercent"] = None if cpu is None else cpu > logical
    else:
        result["logical_processors"] = None
        result["over_limit"]["cpuPercent"] = None
    return result


def _alerts(graph: dict, *, cpu_budget: float = CPU_BUDGET_PERCENT,
            memory_budget: float = MEMORY_BUDGET_PERCENT,
            tree_cpu_budget: float = TREE_CPU_BUDGET_PERCENT) -> list[dict]:
    """Advisory-only alerts. Unknown values never trigger an alert."""
    alerts: list[dict] = []

    def add(kind: str, detail: str, **extra: Any) -> None:
        alerts.append({"kind": kind, "detail": detail, "action": "report",
                       "advisory": True, **extra})

    overview = graph["sources"]["argus"].get("overview") or {}
    cpu = (overview.get("cpu") or {}).get("usagePercent")
    memory_block = overview.get("memory") if isinstance(overview.get("memory"), dict) else (
        overview.get("memoryMiB") if isinstance(overview.get("memoryMiB"), dict) else {})
    memory = memory_block.get("usedPercent")
    if isinstance(cpu, (int, float)) and not isinstance(cpu, bool) and cpu > cpu_budget:
        add("cpu_budget_pressure", f"system cpuPercent {cpu} > {cpu_budget}",
            value=cpu, threshold=cpu_budget)
    if isinstance(memory, (int, float)) and not isinstance(memory, bool) and memory > memory_budget:
        add("memory_budget_pressure", f"system memory usedPercent {memory} > {memory_budget}",
            value=memory, threshold=memory_budget)
    if graph["sources"]["argus"].get("freshness") == "STALE":
        add("sample_stale", "Argus sampleAgeSeconds exceeds freshness budget")
    for tree in graph["trees"]:
        util = tree.get("utilization") or {}
        tree_cpu = util.get("cpuPercent")
        if (isinstance(tree_cpu, (int, float)) and not isinstance(tree_cpu, bool)
                and tree_cpu > tree_cpu_budget):
            add("runaway_cpu", f"tree {tree['root']['pid']} cpuPercent {tree_cpu} > {tree_cpu_budget}",
                pid=tree["root"]["pid"], value=tree_cpu, threshold=tree_cpu_budget)
    for node in graph["nodes"]:
        if node.get("identity_drift"):
            add("identity_drift", f"pid {node['pid']} AEP/Argus startedAt differ by >1s",
                pid=node["pid"])
        if (node.get("argus") or {}).get("suspectedLeak"):
            add("suspected_leak", f"pid {node['pid']} reported by Argus suspectedLeak",
                pid=node["pid"])
        for flag in ("escaped_child", "pid_reuse_suspect", "orphan_root", "duplicate_tree_suspect"):
            if node.get(flag):
                add(flag, f"pid {node['pid']} flagged {flag}", pid=node["pid"])
    return alerts


def advisory_evidence(snapshot: dict, *, target: str | None = None) -> dict:
    """Compact optional evidence for ``governance.assess_intervention``.

    UNKNOWN is preserved as UNKNOWN so callers fail open to prior logic.
    """
    argus = snapshot.get("sources", {}).get("argus", {})
    return {
        "schema": SCHEMA,
        "status": snapshot.get("status", STATUS_UNAVAILABLE),
        "argus_status": argus.get("status"),
        "freshness": argus.get("freshness"),
        "target": target,
        "alerts": snapshot.get("alerts", []),
        "summary": snapshot.get("summary", {}),
    }


def build_snapshot(
    root: str | os.PathLike,
    *,
    include_utilization: bool = True,
    argus: argus_bridge.ArgusBridge | None = None,
    use_argus: bool = True,
    providers: dict[str, Callable[..., Any]] | None = None,
    now: datetime | None = None,
) -> dict:
    """Build one read-only ``aep-agent-process-graph-v1`` snapshot."""
    root = Path(root)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    providers = providers or {}
    listing = providers.get("processes", process_census.processes)()
    command_line = providers.get("command_line", process_census.command_line)
    started_at_fn = providers.get("started_at", process_identity.started_at)
    job_provider = providers.get("job_members")
    ledger = providers.get("ledger", lambda: _default_ledger(root))()
    get_argus_process = providers.get("argus_process")
    argus_overview_fn = providers.get("argus_overview")

    if job_provider is not None:
        job_result = job_provider()
        if isinstance(job_result, tuple):
            job_members, job_source = job_result
        else:
            job_members, job_source = job_result, "injected:job_members"
    else:
        job_members, job_source = _default_job_members(root)

    bridge = argus
    if use_argus and bridge is None and (get_argus_process is None or argus_overview_fn is None):
        bridge = argus_bridge.default_bridge()
    if not use_argus:
        overview = {"source": argus_bridge.SOURCE, "status": argus_bridge.UNAVAILABLE,
                    "reason": "Argus disabled by caller", "freshness": "UNKNOWN",
                    "argusVersion": None, "protocolVersion": None,
                    "sampledAt": None, "sampleAgeSeconds": None}
    elif argus_overview_fn is not None:
        overview = argus_overview_fn()
    else:
        overview = bridge.get_overview() if bridge is not None else argus_bridge.default_bridge().get_overview()
    argus_status = overview.get("status", argus_bridge.UNAVAILABLE)
    argus_version = overview.get("argusVersion")
    argus_protocol = overview.get("protocolVersion")
    argus_sampled_at = overview.get("sampledAt")
    argus_sample_age = overview.get("sampleAgeSeconds")
    argus_freshness = overview.get("freshness", "UNKNOWN")

    by_pid: dict[int, dict] = {}
    for entry in listing:
        pid = int(entry["pid"])
        aep_started = _parse_iso_or_none(started_at_fn(pid))
        line = command_line(pid)
        stamp = process_census.parse_stamp(line) if line is not None else None
        lease = (process_census.read_lease(root, stamp["nonce"], now=now)
                 if stamp is not None else
                 {"store": (root / process_census.LEASE_DIR).is_dir(),
                  "state": "NOT_APPLICABLE"})
        node = {
            "pid": pid,
            "parent_pid": int(entry["parent_pid"]),
            "exe": str(entry["exe"]),
            "command_line_read": line is not None,
            "stamp": stamp,
            "lease": lease,
            "aep_started": aep_started,
            "started_at": _iso(aep_started),
            "started_at_source": "aep" if aep_started else "UNKNOWN",
            "argus_started_at": None,
            "identity_drift": False,
            "confidence": "high" if aep_started else "low",
            "argus": None,
            "children": [],
            "edge_status": "confirmed" if aep_started else "probable",
            "parent_reused": False,
            "orphan_root": False,
            "escaped_child": False,
            "pid_reuse_suspect": False,
            "duplicate_tree_suspect": False,
            "possible_escaped_or_reused": False,
            "owner": None,
            "verdict": process_census.FOREIGN,
            "action": "report",
            "evidence": EVIDENCE_NONE,
            "provenance": {},
            "ledger_entry": None,
            "role": "unattributed",
        }
        by_pid[pid] = node

    # Second source only: Argus startedAt cross-check + read-only attributes.
    for pid, node in by_pid.items():
        if not use_argus or argus_status != argus_bridge.OK:
            continue
        try:
            answer = (get_argus_process(pid) if get_argus_process is not None
                      else bridge.get_process(pid))
        except (OSError, ValueError):
            answer = None
        if not isinstance(answer, dict) or answer.get("status") != argus_bridge.OK:
            node["argus"] = {"status": (answer or {}).get("status", argus_bridge.UNAVAILABLE),
                             "reason": (answer or {}).get("reason")}
            continue
        kept = {k: v for k, v in answer.items()
                if k in UTILIZATION_FIELDS or k in (
                    "startedAt", "path", "signature", "signer", "elevated", "suspended",
                    "efficiencyMode", "session", "children", "suspectedLeak", "windows")}
        node["argus"] = kept
        argus_started = _parse_iso_or_none(answer.get("startedAt"))
        node["argus_started_at"] = _iso(argus_started)
        if argus_started is not None:
            if node["aep_started"] is None:
                node["started_at"] = _iso(argus_started)
                node["started_at_source"] = "argus"
                node["confidence"] = "low"
            else:
                drift = _delta(node["aep_started"], argus_started)
                if drift is not None and drift > DRIFT_TOLERANCE_SECONDS:
                    node["identity_drift"] = True
                    node["confidence"] = "low"
                    node["provenance"]["identity_drift_seconds"] = round(drift, 3)
        children = answer.get("children")
        if isinstance(children, dict):
            node["argus_children"] = children

    # Ledger exact (pid, started_at) match; a mismatch is PID reuse, never proof.
    ledger_by_pid: dict[int, list[dict]] = {}
    for entry in ledger:
        if isinstance(entry, dict) and isinstance(entry.get("pid"), int) and entry["pid"] > 0:
            ledger_by_pid.setdefault(entry["pid"], []).append(entry)
            if entry["pid"] in by_pid:
                claimed = _parse_iso_or_none(entry.get("started_at"))
                actual = by_pid[entry["pid"]]["aep_started"]
                delta = _delta(claimed, actual)
                if claimed is not None and actual is not None and delta is not None \
                        and delta > LEDGER_TOLERANCE_SECONDS:
                    by_pid[entry["pid"]]["pid_reuse_suspect"] = True
                    by_pid[entry["pid"]]["stale_identity"] = True

    # Edges: toolhelp parent_pid plus creation-time monotonicity.
    for node in by_pid.values():
        parent = by_pid.get(node["parent_pid"])
        if parent is None:
            node["orphan_root"] = True
            node["edge_status"] = "absent_parent"
            continue
        parent["children"].append(node["pid"])
        parent_started = parent["started_at"] or parent.get("argus_started_at")
        child_started = node["started_at"] or node.get("argus_started_at")
        # Windows PID 4 ("System") has a pseudo creation time that early boot
        # children can precede; it is never a PID reuse.
        system_pseudo = (node["parent_pid"] == 4
                         and parent["exe"].lower() in ("system", "system.exe"))
        if parent_started and child_started and not system_pseudo:
            p_dt, c_dt = _parse_iso_or_none(parent_started), _parse_iso_or_none(child_started)
            if p_dt and c_dt and (c_dt - p_dt).total_seconds() < -DRIFT_TOLERANCE_SECONDS:
                node["parent_reused"] = True
                node["orphan_root"] = True
                node["edge_status"] = "broken_parent_reused"
                parent["pid_reuse_suspect"] = True
                parent["children"].pop()
                continue
            node["edge_status"] = "confirmed"
        else:
            node["edge_status"] = "probable"

    roots = process_census._root_counts(listing)
    job_set = job_members if isinstance(job_members, set) else (
        set(job_members) if job_members is not None else None)

    # Ownership evidence, strongest first; parent chain propagates along edges.
    def _read_lease_payload(nonce: str) -> dict | None:
        """Read the specific lease file for *nonce* (R11 P1-A).

        The nonce comes from an untrusted process command line, so only the
        strict charset emitted by ``process_census.stamp()`` is ever joined to
        a path.  ``read_lease()`` intentionally returns only state/owner, so the
        full payload is needed to prove agent/task/nonce/token/pid/created_at
        binding before an argv stamp may be treated as lease evidence.
        """
        import re
        if not isinstance(nonce, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", nonce):
            return None
        path = (root / process_census.LEASE_DIR) / f"{nonce}.lease"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _stamp_lease_binding(node: dict) -> tuple[bool, str]:
        """Check full payload binding of an argv stamp to a live lease (R11/R12).

        This is a **corroboration** check, not authentication: the lease store
        is writable by any same-user process and ``token`` is deterministic
        public formatting (see ``LEASE_AUTHENTICATION``).  R12 makes both
        ``pid`` and ``created_at`` mandatory, timezone-aware and consistent so
        that a missing or unparseable identity field can never silently pass.
        """
        stamp, lease = node["stamp"], node["lease"]
        if not isinstance(stamp, dict) or not isinstance(lease, dict):
            return False, "missing_stamp_or_lease"
        if lease.get("state") != "LIVE":
            return False, "lease_not_live"
        nonce = str(stamp.get("nonce") or "")
        payload = _read_lease_payload(nonce)
        if not isinstance(payload, dict):
            return False, "lease_payload_unreadable"
        if payload.get("schema") != process_census.SCHEMA:
            return False, "lease_schema_mismatch"
        for field in ("agent", "task", "nonce"):
            if str(payload.get(field) or "") != str(stamp.get(field) or ""):
                return False, f"lease_{field}_mismatch"
        expected_owner = f"{stamp.get('agent')}:{stamp.get('task')}:{nonce}"
        if payload.get("owner") != expected_owner:
            return False, "lease_owner_mismatch"
        try:
            expected_token = process_census.stamp(
                str(stamp.get("agent") or ""),
                task=str(stamp.get("task") or ""),
                nonce=nonce,
            )
        except (TypeError, ValueError):
            return False, "stamp_token_invalid"
        if payload.get("token") != expected_token:
            return False, "lease_token_mismatch"
        # R12 P1-A: pid and created_at are identity fields, not optional hints.
        if "pid" not in payload or payload.get("pid") is None:
            return False, "lease_pid_missing"
        lease_pid = payload["pid"]
        if isinstance(lease_pid, bool) or not isinstance(lease_pid, int) or lease_pid <= 0:
            return False, "lease_pid_invalid"
        if lease_pid != node["pid"]:
            return False, "lease_pid_mismatch"
        if "created_at" not in payload or payload.get("created_at") is None:
            return False, "lease_created_at_missing"
        created = _parse_iso_aware_or_none(payload.get("created_at"))
        if created is None:
            return False, "lease_created_at_invalid_or_naive"
        started = node["aep_started"]
        if started is None:
            return False, "process_started_unknown"
        if (started - created).total_seconds() < -DRIFT_TOLERANCE_SECONDS:
            return False, "process_born_before_lease"
        expires = _parse_iso_aware_or_none(payload.get("expires_at"))
        if expires is None or expires <= created:
            return False, "lease_expiry_invalid"
        for entry in ledger_by_pid.get(node["pid"], []):
            entry_nonce = entry.get("nonce")
            execution_id = str(entry.get("execution_id") or "")
            if entry_nonce and str(entry_nonce) != nonce:
                return False, "ledger_nonce_mismatch"
            if execution_id and nonce and nonce not in execution_id and not entry_nonce:
                return False, "ledger_execution_id_mismatch"
        return True, ""

    def _direct_evidence(node: dict) -> tuple[str, dict | None, dict]:
        stamp = node["stamp"]
        lease = node["lease"]
        owner: dict | None = None
        provenance: dict = {}
        if job_set is not None and node["pid"] in job_set:
            owner = {"agent": (stamp or {}).get("agent", "aep"),
                     "task": (stamp or {}).get("task", ""),
                     "nonce": (stamp or {}).get("nonce", "")}
            provenance = {"source": job_source, "job_member_pid": node["pid"]}
            if stamp:
                provenance["argv_stamp"] = stamp
            return EVIDENCE_JOB, owner, provenance
        if stamp is not None:
            bound, reason = _stamp_lease_binding(node)
            if bound:
                owner = dict(stamp)
                provenance = {
                    "source": "argv_stamp_bound_to_live_lease",
                    "command_line_read": True, "lease": lease,
                    "lease_binding": "schema/agent/task/nonce/owner/token/pid/created_at/expires_at/ledger",
                    "lease_authentication": LEASE_AUTHENTICATION,
                    "authoritative": False,
                    "advisory_only": True,
                    "trust_boundary": (
                        "same-user writable lease + deterministic argv token: "
                        "corroboration, not cryptographic proof of ownership"),
                }
                return EVIDENCE_ARGV_LEASE, owner, provenance
            # An unverified argv stamp is NEVER lease ownership evidence; keep
            # process_census's ATTRIBUTED_NO_LEASE/REAP_CANDIDATE semantics.
            return EVIDENCE_NONE, None, {
                "source": "argv_stamp_unverified", "unverified_reason": reason,
                "argv_stamp": stamp, "lease": lease,
            }
        matches = ledger_by_pid.get(node["pid"], [])
        for entry in matches:
            claimed = _parse_iso_or_none(entry.get("started_at"))
            actual = node["aep_started"]
            delta = _delta(claimed, actual)
            if claimed is not None and actual is not None and delta is not None \
                    and delta <= LEDGER_TOLERANCE_SECONDS:
                owner = {"agent": entry.get("agent", "aep"),
                         "execution_id": entry.get("execution_id")}
                provenance = {"source": "supervisor/state.json+audit.jsonl",
                              "started_at": _iso(claimed),
                              "identity_precision": ("precise" if delta <= PRECISE_LEDGER_TOLERANCE_SECONDS
                                                     else "coarse"),
                              "execution_id": entry.get("execution_id")}
                return EVIDENCE_LEDGER, owner, provenance
        return EVIDENCE_NONE, None, {}

    direct: dict[int, tuple[str, dict | None, dict]] = {}
    for pid, node in by_pid.items():
        direct[pid] = _direct_evidence(node)

    # Job escape: a child created after an owned Job parent but absent from the
    # Job member set is reported and does not inherit ownership through the edge.
    if job_set is not None:
        for node in by_pid.values():
            parent = by_pid.get(node["parent_pid"])
            if (parent is not None and direct[parent["pid"]][0] == EVIDENCE_JOB
                    and node["pid"] not in job_set
                    and node["edge_status"] in ("confirmed", "probable")):
                node["escaped_child"] = True
                node["edge_status"] = "escaped"
                node["provenance"]["escaped_child_reason"] = (
                    "parent in Job tree, child created after parent but not in job_members")

    # Fixpoint propagation of level 3 (parent chain) from level 1/2/4 owners.
    for _ in range(len(by_pid) + 1):
        changed = False
        for node in by_pid.values():
            pid = node["pid"]
            if direct[pid][0] != EVIDENCE_NONE:
                continue
            parent = by_pid.get(node["parent_pid"])
            if parent is None or node["edge_status"] in ("broken_parent_reused", "escaped"):
                continue
            parent_level, parent_owner, parent_prov = direct[parent["pid"]]
            # R12: advisory argv-stamp+lease evidence is self-declared and must
            # never propagate ownership to children.
            if parent_level in (EVIDENCE_JOB, EVIDENCE_LEDGER,
                                EVIDENCE_PARENT_CHAIN) and parent_owner is not None:
                chain = list(parent_prov.get("chain", []))
                direct[pid] = (
                    EVIDENCE_PARENT_CHAIN,
                    dict(parent_owner),
                    {"source": "parent_chain", "parent_pid": parent["pid"],
                     "edge_status": node["edge_status"],
                     "chain": [parent["pid"], *chain],
                     "root_evidence": parent_prov.get("root_evidence", parent_level)},
                )
                changed = True
        if not changed:
            break

    for node in by_pid.values():
        level, owner, provenance = direct[node["pid"]]
        node["evidence"] = level
        node["owner"] = owner
        node["provenance"] = dict(provenance)
        if node["escaped_child"]:
            node["provenance"]["escaped_child_reason"] = (
                "parent in Job tree, child created after parent but not in job_members")
        if level in (EVIDENCE_JOB, EVIDENCE_ARGV_LEASE, EVIDENCE_PARENT_CHAIN,
                     EVIDENCE_LEDGER):
            # Preserve process_census semantics for stamped processes.
            if node["stamp"] is not None:
                judged = process_census._verdict(
                    {"pid": node["pid"], "exe": node["exe"]}, node["stamp"],
                    node["lease"], roots=roots.get(node["exe"].lower(), 1))
                node["verdict"] = judged["verdict"]
            else:
                node["verdict"] = process_census.KEEP
            node["owner_authoritative"] = level in AUTHORITATIVE_EVIDENCE
            coarse_ledger = (level == EVIDENCE_LEDGER
                             and node["provenance"].get("identity_precision") == "coarse")
            if level in ADVISORY_EVIDENCE:
                node["confidence"] = "low"
            else:
                node["confidence"] = ("high" if level == EVIDENCE_JOB else "medium") \
                    if not node["identity_drift"] else "low"
            if coarse_ledger and node["confidence"] == "high":
                node["confidence"] = "medium"
        else:
            effective_lease = node["lease"]
            if (node["stamp"] is not None
                    and (node["lease"] or {}).get("state") == "LIVE"
                    and node["provenance"].get("unverified_reason")):
                # A tampered/unbound lease payload reported as LIVE must not be
                # trusted for verdict purposes; keep raw lease in provenance.
                # EXPIRED/NO_STORE keep process_census's REAP_CANDIDATE /
                # ATTRIBUTED_NO_LEASE semantics instead.
                effective_lease = {"store": bool((node["lease"] or {}).get("store")),
                                   "state": "UNREADABLE"}
            judged = process_census._verdict(
                {"pid": node["pid"], "exe": node["exe"]}, node["stamp"], effective_lease,
                roots=roots.get(node["exe"].lower(), 1))
            node["verdict"] = judged["verdict"]
            if judged["verdict"] == process_census.REDUNDANT_SUSPECT:
                node["duplicate_tree_suspect"] = True
        node.setdefault("owner_authoritative", False)
        node["action"] = "report"
        node["key"] = _node_key(node["pid"], node["started_at"])
        node["ledger_entry"] = ledger_by_pid.get(node["pid"], [None])[0]
        node["role"] = _role_for(node, owner=owner, ledger_entry=node["ledger_entry"],
                                 evidence=level)
        # Argus attributes are never ownership evidence.
        if node["argus"] and level == EVIDENCE_NONE:
            node["provenance"]["argus_attribute_not_evidence"] = EVIDENCE_ARGUS_ATTRIBUTE

        argus_children = node.get("argus_children")
        if isinstance(argus_children, dict) and argus_children.get("count") is not None:
            observed = len(node["children"])
            count = argus_children.get("count")
            names = argus_children.get("names") if isinstance(argus_children.get("names"), list) else []
            if (isinstance(count, int) and count > observed) or (names and len(names) > observed):
                node["possible_escaped_or_reused"] = True
                node["provenance"]["argus_children_cross_check"] = {
                    "argus_count": count, "toolhelp_children": observed}

    # Trees: attributed nodes grouped under their highest attributed ancestor.
    def _is_attributed(node: dict) -> bool:
        return node["evidence"] != EVIDENCE_NONE

    tree_roots: list[dict] = []
    for node in by_pid.values():
        if not _is_attributed(node):
            continue
        cursor = node
        seen = {cursor["pid"]}
        while True:
            parent = by_pid.get(cursor["parent_pid"])
            if (parent is None or parent["pid"] in seen
                    or cursor["edge_status"] == "broken_parent_reused"
                    or not _is_attributed(parent)):
                break
            cursor = parent
            seen.add(cursor["pid"])
        if not any(t["root"]["pid"] == cursor["pid"] for t in tree_roots):
            tree_roots.append({"root": cursor, "members": []})
    for tree in tree_roots:
        root_pid = tree["root"]["pid"]
        queue = [root_pid]
        seen = set()
        while queue:
            pid = queue.pop(0)
            if pid in seen:
                continue
            seen.add(pid)
            node = by_pid[pid]
            if _is_attributed(node):
                tree["members"].append(node)
            queue.extend(by_pid[c]["pid"] for c in node["children"]
                         if by_pid[c]["edge_status"] != "broken_parent_reused")

    trees = []
    for tree in sorted(tree_roots, key=lambda t: t["root"]["pid"]):
        members = sorted(tree["members"], key=lambda n: n["pid"])
        entry: dict = {
            "root": _summarize_node(tree["root"]),
            "owner": tree["root"]["owner"],
            "evidence": tree["root"]["evidence"],
            "owner_authoritative": tree["root"]["evidence"] in AUTHORITATIVE_EVIDENCE,
            "verdict": tree["root"]["verdict"],
            "nodes": [_summarize_node(n) for n in members],
            "node_count": len(members),
        }
        if include_utilization:
            entry["utilization"] = _aggregate_utilization(members, overview)
        trees.append(entry)

    overview_status = overview.get("status", argus_bridge.UNAVAILABLE)
    graph: dict = {
        "schema": SCHEMA,
        "status": STATUS_OK,
        "at": now.isoformat().replace("+00:00", "Z"),
        "sources": {
            "aep": {"status": STATUS_OK, "processes": len(by_pid),
                    "job_members": job_source,
                    "job_members_status": "OK" if job_set is not None else "UNKNOWN"},
            "argus": {
                "status": overview_status,
                "version": argus_version,
                "protocol": argus_protocol,
                "sampled_at": argus_sampled_at,
                "sample_age_seconds": argus_sample_age,
                "freshness": argus_freshness,
                "queried_at": overview.get("queriedAt"),
                "reason": overview.get("reason"),
                "overview": overview if overview_status == argus_bridge.OK else None,
            },
        },
        "summary": {
            "total": len(by_pid),
            "attributed": sum(1 for n in by_pid.values() if _is_attributed(n)),
            "by_role": {},
            "by_verdict": {},
            "escaped_children": sum(1 for n in by_pid.values() if n["escaped_child"]),
            "drift": sum(1 for n in by_pid.values() if n["identity_drift"]),
            "orphan_roots": sum(1 for n in by_pid.values() if n["orphan_root"]),
            "pid_reuse_suspects": sum(1 for n in by_pid.values() if n["pid_reuse_suspect"]),
        },
        "trust_boundary": {
            "lease_authentication": LEASE_AUTHENTICATION,
            "argv_lease_authoritative": False,
            "advisory_evidence": sorted(ADVISORY_EVIDENCE),
            "authoritative_evidence": sorted(AUTHORITATIVE_EVIDENCE),
            "authoritative_note": (
                "authoritative is an operational scope: kernel-enforced Job "
                "membership, or ledger rows corroborated by exact pid + process "
                "creation time; it is not cryptographic authentication against "
                "a same-privilege local administrator."),
            "statement": (
                "owners/*.lease is writable by any same-user process and the "
                "--aep-owner token is deterministic public formatting, not a "
                "cryptographic credential. A matching lease corroborates an argv "
                "stamp but never authenticates ownership; it is reported as "
                "advisory evidence only and does not propagate parent-chain "
                "attribution."),
        },
        "trees": trees,
        "unattributed": [_summarize_node(n) for n in by_pid.values() if not _is_attributed(n)],
        "nodes": [{
            **_summarize_node(n),
            "identity_drift": n["identity_drift"],
            "edge_status": n["edge_status"],
            "escaped_child": n["escaped_child"],
            "orphan_root": n["orphan_root"],
            "parent_reused": n["parent_reused"],
            "pid_reuse_suspect": n["pid_reuse_suspect"],
            "duplicate_tree_suspect": n["duplicate_tree_suspect"],
            "possible_escaped_or_reused": n["possible_escaped_or_reused"],
            "evidence": n["evidence"],
            "owner_authoritative": n["owner_authoritative"],
            "provenance": n["provenance"],
            "verdict_reason": n["lease"].get("state"),
            "argus": n["argus"],
        } for n in by_pid.values()],
        "notes": [
            "Read-only snapshot: every verdict has action=report; no process is stopped.",
            "Process name, signature and Argus attributes are never attribution evidence.",
            "Missing utilization fields remain null with partial=true and missing PIDs.",
            "Argus get_process.startedAt is a second source only; >1s drift marks low confidence.",
            "R12: argv stamp + live lease is advisory only (same-user writable, "
            "no cryptographic authentication); it does not propagate parent-chain ownership.",
        ],
    }
    for node in graph["nodes"]:
        graph["summary"]["by_role"][node["role"]] = graph["summary"]["by_role"].get(node["role"], 0) + 1
        graph["summary"]["by_verdict"][node["verdict"]] = graph["summary"]["by_verdict"].get(node["verdict"], 0) + 1
    graph["alerts"] = _alerts(graph)
    return graph
