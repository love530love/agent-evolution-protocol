"""The actions behind ``aep do``: one name, one envelope, no surprises.

The catalogue exists because the *evidence* was already there and only the
*surface* was missing.  Answering "why has nothing arrived for qoder" meant
knowing that ``coord-delivery-status``, ``coord-target-cooldown``,
``coord-delivery-audit`` and a presence file all had to be read together, and
that ``DEPOSITED`` in one of them is not progress in another.  Every check here
calls an existing read-only function; nothing is reimplemented, and no new
notion of success is invented.

Design rules:

1. **An action declares what would prove it, before it runs.**  ``reads_only``
   and ``requires_apply`` are part of the registration, not a comment, so
   ``aep do --list`` cannot drift from what the code does.
2. **A check that could not be performed is ``UNKNOWN``.**  Not ``FAIL`` --
   that would blame the target for a broken instrument -- and not ``PASS``.
3. **The composite names its blind spots.**  ``diagnose-delivery`` reads a
   heartbeat file, a profile and a ledger.  It does not look at the OS process
   or the window, so it says so in ``not_checked`` instead of implying it
   checked everything.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from . import action_report as report
from . import action_verification as av
from . import acp_probe
from . import delivery_audit
from . import delivery_preflight
from . import host_capabilities
from . import presence
from . import process_census
from . import target_cooldown

#: A probe that never answered is not a "no".  The agent may be slow, or the
#: command may be wrong; either way the question was not answered.
_PROBE_NO = frozenset({acp_probe.NO_HANDSHAKE, acp_probe.PROTOCOL_MISMATCH,
                       acp_probe.REFUSED})


@dataclass(frozen=True)
class Action:
    """One registered verb.

    ``options`` is the argument names the handler reads, declared so
    ``aep do --list`` can describe itself without importing argparse.
    """

    name: str
    summary: str
    handler: Callable[[Any, dict], dict]
    reads_only: bool = True
    requires_apply: bool = False
    options: tuple = field(default_factory=tuple)


class UnknownAction(ValueError):
    """The requested name is not in the catalogue."""

    def __init__(self, name: str, known: list[str]):
        self.name = name
        self.known = known
        super().__init__(f"unknown action {name!r}; known: {', '.join(known)}")


# --------------------------------------------------------------------------- #
# individual checks
# --------------------------------------------------------------------------- #
def _presence_check(root, agent: str, snapshot: dict | None = None) -> dict:
    """Is this agent online, by its own heartbeat?

    ``snapshot`` is accepted so a sweep can read the presence directory once.
    Measured 2026-12-11: one snapshot costs 2.1-3.3 s for 20 agents (it globs
    messages and assignments per agent), so a 12-agent sweep that re-read it per
    agent spent 61 s doing the same work twelve times.
    """
    snapshot = snapshot if isinstance(snapshot, dict) else presence.snapshot(root)
    rows = snapshot.get("agents") or []
    row = next((item for item in rows if item.get("agent") == agent), None)
    if row is None:
        return av.check("presence", av.UNKNOWN,
                        evidence={"agents_seen": len(rows)},
                        reason="NO_PRESENCE_RECORD",
                        note="no heartbeat file exists for this agent; that is not proof it is down")
    state = str(row.get("state") or "")
    return av.check("presence", av.PASS if state == "online" else av.FAIL,
                    evidence={"state": state, "source": row.get("source"),
                              "observed_at": row.get("observed_at"),
                              "expires_at": row.get("expires_at")},
                    reason="" if state == "online" else f"PRESENCE_{state.upper()}",
                    note="stale means the evidence expired, not that the agent left")


def _channel_check(root, agent: str) -> dict:
    try:
        result = delivery_preflight.preflight(root, agent)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return av.check("channel", av.UNKNOWN,
                        evidence={"error": f"{type(exc).__name__}: {exc}"},
                        reason="PREFLIGHT_FAILED",
                        note="the preflight could not read what it needs, so it proved nothing")
    readiness = str(result.get("readiness") or "")
    ready = readiness in ("READY", "READY_UNVERIFIED")
    missing = result.get("missing") or []
    return av.check("channel", av.PASS if ready else av.FAIL,
                    evidence={"readiness": readiness, "route": result.get("route"),
                              "missing": missing,
                              "warnings": result.get("warnings") or []},
                    reason="" if ready else str(missing[0] if missing else "PREFLIGHT_DEFERRED"),
                    note="a ready preflight still types nothing; it only says where the input is")


def _cooldown_check(root, agent: str) -> dict:
    result = target_cooldown.status(root, agent)
    active = bool(result.get("active"))
    return av.check("cooldown", av.FAIL if active else av.PASS,
                    evidence={"failures": result.get("failures"),
                              "until": result.get("until"),
                              "seconds_remaining": result.get("seconds_remaining")},
                    reason="TARGET_COOLDOWN" if active else "",
                    note="only FAILED orders count; DEFERRED is 'not yet', not 'broken'")


_NEXT_BY_CHECK = {
    "presence": ("have the agent refresh its heartbeat, or accept that it is not "
                 "there and pick another target"),
    "channel": ("the client cannot be typed into right now; fix the named missing "
                "gate before sending, or the order will be deposited and never read"),
    "cooldown": ("wait out the timer, or fix the failure that started it: "
                 "aep coord-target-cooldown --agent <name>"),
}


# --------------------------------------------------------------------------- #
# actions
# --------------------------------------------------------------------------- #
def diagnose_delivery(root, options: dict) -> dict:
    """Why has nothing reached this agent? One verdict, four sources."""
    agent = str(options.get("to") or "").strip()
    if not agent:
        return report.refuse("diagnose-delivery", "NO_TARGET",
                             next_step="pass --to <agent>")
    checks = [_presence_check(root, agent),
              _channel_check(root, agent),
              _cooldown_check(root, agent)]
    verdict = av.verdict(checks, required=("presence", "channel", "cooldown"))
    first_failure = next((check for check in checks
                          if check.get("outcome") == av.FAIL), None)
    next_step = _NEXT_BY_CHECK.get(str((first_failure or {}).get("check")), "")
    return report.from_verdict(
        "diagnose-delivery", verdict,
        evidence={"target": agent,
                  "readiness": next((c.get("evidence", {}).get("readiness")
                                     for c in checks if c.get("check") == "channel"), "")},
        next_step=next_step,
        intent=f"can anything be delivered to {agent}",
        not_checked=("os_process", "window", "per_message_acceptance"))


def audit_delivery(root, options: dict) -> dict:
    """Did the messages that were sent actually get accepted?"""
    agent = str(options.get("to") or "").strip()
    result = delivery_audit.audit(root, agent=agent)
    messages = int(result.get("messages") or 0)
    accepted = int(result.get("agent_accepted") or 0)
    ceased = int(result.get("ceased") or 0)
    # A ceased order was closed on purpose, so it is not waiting for anything.
    # Counting it as outstanding would make this verdict permanently false for
    # every target that has ever had a message withdrawn.
    outstanding = max(0, messages - accepted - ceased)
    if messages == 0:
        check = av.check("all_accepted", av.UNKNOWN,
                         evidence={"messages": 0}, reason="NO_MESSAGES",
                         note="nothing was ever sent to this scope, so nothing can be accepted")
    else:
        check = av.check("all_accepted", av.FAIL if outstanding else av.PASS,
                         evidence={"messages": messages, "accepted": accepted,
                                   "ceased": ceased, "outstanding": outstanding,
                                   "desktop_states": result.get("desktop_states"),
                                   "next_required": result.get("next_required")},
                         reason="NOT_ACCEPTED" if outstanding else "",
                         note="a mailbox file is not a read receipt; MESSAGE_VISIBLE is not an ACK")
    verdict = av.verdict([check], required=("all_accepted",))
    return report.from_verdict(
        "audit-delivery", verdict,
        evidence={"target": agent or "*", "messages": messages,
                  "accepted": accepted, "ceased": ceased,
                  "mailbox_read": result.get("mailbox_read"),
                  "next_required": result.get("next_required"),
                  "clock_skew_suspect": result.get("clock_skew_suspect")},
        next_step=("satisfy the next_required step for each outstanding message"
                   if outstanding else ""),
        intent=f"were messages to {agent or 'anyone'} accepted",
        not_checked=("message_recency",))


def census(root, options: dict) -> dict:
    """Which live processes can AEP prove are its own? Never kills."""
    limit = options.get("limit")
    result = process_census.census(root, limit=int(limit) if limit else None)
    status = str(result.get("status") or "")
    scanned = int(result.get("scanned") or 0)
    reap = result.get("reap_candidates") or []
    # A scan that could not run is not an idle machine.  POSIX returns
    # ``UNAVAILABLE`` with no ``scanned`` field at all, which is the exact shape
    # that would read as "zero processes" to a careless check.
    if status and status != "OK":
        check = av.check("scan_covered_the_machine", av.UNKNOWN,
                         evidence={"status": status,
                                   "reason": result.get("reason", "")},
                         reason=status,
                         note="the scan did not run, so it proves nothing about the machine")
    else:
        check = av.check("scan_covered_the_machine", av.PASS if scanned else av.UNKNOWN,
                         evidence={"scanned": scanned, "totals": result.get("totals"),
                                   "attributed": result.get("attributed")},
                         reason="" if scanned else "NOTHING_SCANNED",
                         note="an empty scan is a broken instrument, not an idle machine")
    verdict = av.verdict([check], required=("scan_covered_the_machine",))
    return report.from_verdict(
        "census", verdict,
        evidence={"scanned": scanned, "attributed": result.get("attributed"),
                  "reap_candidates": reap, "totals": result.get("totals"),
                  "scan_status": status},
        next_step=("a REAP_CANDIDATE is a question for a person; nothing here "
                   "stops a process" if reap else ""),
        intent="which processes can AEP prove are its own",
        not_checked=("who_started_unstamped_processes",))


def acp_handshake(root, options: dict) -> dict:
    """Does this program speak ACP? A handshake is never a delivery."""
    command = [str(part) for part in (options.get("command") or [])]
    if not command:
        return report.refuse("acp-handshake", "NO_COMMAND",
                             next_step="pass the command after --")
    result = acp_probe.handshake(command, cwd=options.get("cwd"),
                                 timeout=float(options.get("timeout") or 20.0))
    status = str(result.get("status") or "")
    if status == acp_probe.READY:
        verified: "bool | None" = True
        reason = ""
    elif status in _PROBE_NO:
        verified = False
        reason = status
    else:
        # UNAVAILABLE and TIMEOUT are both "no answer", and no answer is not a
        # refusal.  Reporting them as False would blame the agent for our clock.
        verified = None
        reason = status or "NO_STATUS"
    check = av.check("handshake", av.PASS if verified is True else
                     (av.FAIL if verified is False else av.UNKNOWN),
                     evidence={"status": status, "elapsed_seconds": result.get("elapsed_seconds"),
                               "agent_info": result.get("agent_info")},
                     reason=reason,
                     note="nothing was prompted; this is not a delivery")
    verdict = av.verdict([check], required=("handshake",))
    return report.from_verdict(
        "acp-handshake", verdict,
        evidence={"command": command, "status": status,
                  "protocol_version_answered": result.get("protocol_version_answered"),
                  "child_stopped": result.get("child_stopped"),
                  "tree_stopped_verified": result.get("tree_stopped_verified")},
        next_step=("use coord-acp-prompt when you actually want to send a turn"
                   if verified is True else ""),
        intent="does this command speak ACP",
        not_checked=("delivery",))


def host_capabilities_action(root, options: dict) -> dict:
    """What can this host read state with, and which rows were actually run?"""
    result = host_capabilities.matrix()
    errors = result.get("errors") or []
    check = av.check("probes_completed", av.FAIL if errors else av.PASS,
                     evidence={"rows": len(result.get("capabilities") or []),
                               "errors": errors},
                     reason="PROBE_ERROR" if errors else "",
                     note="a probe that raised is reported as an error, not as absent")
    verdict = av.verdict([check], required=("probes_completed",))
    missing = result.get("missing") or []
    return report.from_verdict(
        "capabilities", verdict,
        evidence={"available": result.get("available"),
                  "missing": missing,
                  "exercised": result.get("exercised"),
                  "unexercised": result.get("unexercised"),
                  "tiers": result.get("tiers"),
                  "capabilities": result.get("capabilities")},
        next_step=("nothing is missing on this host" if not missing else
                   "the missing rows are tools this host does not have; "
                   "a missing tool is not a broken check"),
        intent="what can this host read state with",
        not_checked=("clipboard_channel", "ocr_engine", "elevated_targets"))


def window_geometry(root, options: dict) -> dict:
    """Monitor work areas and DPI, as numbers, for callers that scale coordinates."""
    result = host_capabilities.monitors()
    if not result.get("available"):
        return report.report(
            "window-geometry", verified=None, reason=str(result.get("why_not") or ""),
            evidence={"format": result.get("format"),
                      "stdout": result.get("stdout", "")},
            next_step="install PowerToys, or do not scale coordinates by DPI",
            intent="what is the monitor geometry",
            not_checked=("window_position", "composer_band"))
    complete = bool(result.get("complete"))
    check = av.check("geometry_parsed", av.PASS if complete else av.FAIL,
                     evidence={"monitors": len(result.get("monitors") or []),
                               "incomplete": [row["label"] for row
                                              in result.get("monitors") or []
                                              if not row.get("complete")]},
                     reason="" if complete else "UNPARSED_FIELD",
                     note="text output: a format change shows up here as a failure, "
                          "not as zeros")
    verdict = av.verdict([check], required=("geometry_parsed",))
    return report.from_verdict(
        "window-geometry", verdict,
        evidence={"monitors": result.get("monitors"), "format": result.get("format")},
        next_step="" if complete else "read the raw output and update the parser",
        intent="what is the monitor geometry",
        not_checked=("window_position", "composer_band"))


def _discover_targets(root, options: dict, snapshot: dict | None = None) -> list[str]:
    """Who is in the picture: the named target, or everyone with a heartbeat."""
    wanted = str(options.get("to") or "").strip()
    if wanted:
        return [wanted]
    snapshot = snapshot if isinstance(snapshot, dict) else presence.snapshot(root)
    return sorted({row.get("agent") for row in snapshot.get("agents") or []
                   if isinstance(row.get("agent"), str) and row.get("agent")})


def fleet(root, options: dict) -> dict:
    """One sweep: who can be reached right now, and the single blocker for each.

    A hub that has to run four commands per agent is not a hub; it is a
    checklist.  This calls exactly the checks ``diagnose-delivery`` calls -- no
    new rule, no new claim -- and returns them side by side so a coordinator can
    decide in one look instead of N.

    ``verified`` here is about the *sweep*, not the fleet: ``DONE`` means every
    discovered agent got a definite answer, ``UNVERIFIED`` means at least one
    could not be judged.  A fleet where nobody is reachable is still a complete
    answer, and saying otherwise would turn a bad result into a broken tool.
    """
    snapshot = presence.snapshot(root)
    targets = _discover_targets(root, options, snapshot)
    if not targets:
        return report.report(
            "fleet", verified=None, reason="NO_AGENTS",
            evidence={"presence_agents": 0},
            next_step="no heartbeat exists yet; an agent has to signal presence before "
                      "it can be considered",
            intent="who can be reached right now",
            not_checked=("os_process", "window"))
    limit = int(options.get("limit") or 0)
    if limit > 0:
        targets = targets[:limit]

    rows = []
    for agent in targets:
        checks = [_presence_check(root, agent, snapshot),
                  _channel_check(root, agent),
                  _cooldown_check(root, agent)]
        verdict = av.verdict(checks, required=("presence", "channel", "cooldown"))
        first_failure = next((check for check in checks
                              if check.get("outcome") == av.FAIL), None)
        rows.append({
            "agent": agent,
            "status": report.status_for(verdict.get("verified")),
            "verified": verdict.get("verified"),
            "why_not": "" if verdict.get("verified") is True
                        else str(verdict.get("reason") or ""),
            "blocking_check": str((first_failure or {}).get("check") or ""),
            "readiness": str((checks[1].get("evidence") or {}).get("readiness") or ""),
        })

    reachable = [row["agent"] for row in rows if row["status"] == report.DONE]
    unknown = [row["agent"] for row in rows if row["status"] == report.UNVERIFIED]
    check = av.check("sweep_complete", av.UNKNOWN if unknown else av.PASS,
                     evidence={"agents": len(rows), "reachable": len(reachable),
                               "unknown": unknown},
                     reason="CHECK_UNKNOWN" if unknown else "",
                     note="a sweep with an unjudged agent is not a complete picture")
    verdict = av.verdict([check], required=("sweep_complete",))
    return report.from_verdict(
        "fleet", verdict,
        evidence={"agents": rows, "reachable": reachable, "unknown": unknown,
                  "counts": {"total": len(rows), "reachable": len(reachable),
                             "unknown": len(unknown)}},
        next_step=("" if len(reachable) == len(rows) else
                   "run diagnose-delivery for any agent whose blocking_check is set"),
        intent="who can be reached right now",
        not_checked=("os_process", "window"),
        detail=f"{len(reachable)} of {len(rows)} reachable"
               + (f"; {len(unknown)} unjudged" if unknown else "") + ".")


def self_check(root, options: dict) -> dict:
    """Can this machine do the work at all?

    Three questions, ordered by how cheaply they can be fixed: is the
    interpreter self-sufficient (a host interpreter makes every later result
    unreproducible on another machine), can state be read at all (the capability
    probes), and is this directory actually a coordination root rather than a
    directory that merely exists.

    **It deliberately does not sweep the fleet.**  "Can this machine work" and
    "who is online right now" cost 2 s and 12 s respectively, and conflating
    them makes the diagnostic slowest on exactly the busy machines where someone
    is most likely to be running it.  ``fleet`` is named in ``next`` instead.

    A check that could not be performed is ``UNKNOWN``: a broken instrument is
    not a missing capability, and blaming the machine for it would send someone
    to install something they already have.
    """
    from . import join_target
    from . import runtime_portability

    workspace = str(options.get("workspace") or "")
    checks = []

    # 1. interpreter self-sufficiency
    if not workspace:
        checks.append(av.check("runtime", av.UNKNOWN,
                               evidence={"workspace": ""},
                               reason="NO_WORKSPACE",
                               note="without a workspace there is nothing to "
                                    "check the interpreter against"))
    else:
        try:
            runtime = runtime_portability.inspect_runtime_dir(workspace)
        except Exception as exc:  # noqa: BLE001 -- one broken check is not a report
            checks.append(av.check("runtime", av.UNKNOWN,
                                   evidence={"error": f"{type(exc).__name__}: {exc}"},
                                   reason="RUNTIME_PROBE_FAILED"))
        else:
            sufficient = bool(runtime.get("self_sufficient"))
            # ``checks`` is a name -> row mapping here, not a list; read it as
            # one rather than assuming a shape and discovering it in production.
            rows = runtime.get("checks")
            rows = rows.items() if isinstance(rows, dict) else ()
            checks.append(av.check("runtime", av.PASS if sufficient else av.FAIL,
                                   evidence={"self_sufficient": sufficient,
                                             "verdict": runtime.get("verdict") or "",
                                             "failed_checks": [name for name, row in rows
                                                               if not (row or {}).get("ok")]},
                                   reason="" if sufficient else "HOST_INTERPRETER",
                                   note="a host interpreter reproduces here and "
                                        "nowhere else"))

    # 2. can state be read at all
    try:
        matrix = host_capabilities.matrix()
    except Exception as exc:  # noqa: BLE001
        checks.append(av.check("capabilities", av.UNKNOWN,
                               evidence={"error": f"{type(exc).__name__}: {exc}"},
                               reason="CAPABILITY_PROBE_FAILED"))
    else:
        errors = matrix.get("errors") or []
        available = matrix.get("available") or []
        checks.append(av.check("capabilities", av.FAIL if errors else av.PASS,
                               evidence={"available": len(available),
                                         "errors": errors,
                                         "exercised": len(matrix.get("exercised") or [])},
                               reason="PROBE_ERROR" if errors else "",
                               note="zero available rows would be the real alarm, "
                                    "and it is reported as a count rather than a verdict"))

    # 3. is this a coordination root, or just a directory
    if not workspace:
        checks.append(av.check("coordination", av.UNKNOWN,
                               evidence={"workspace": ""}, reason="NO_WORKSPACE"))
    else:
        try:
            answer = join_target.resolve(workspace)
        except Exception as exc:  # noqa: BLE001
            checks.append(av.check("coordination", av.UNKNOWN,
                                   evidence={"error": f"{type(exc).__name__}: {exc}"},
                                   reason="JOIN_PROBE_FAILED"))
        else:
            # ``usable`` is the one boolean the resolver says to branch on; the
            # verdict string is evidence, not a second source of truth.
            usable = bool(answer.get("usable"))
            checks.append(av.check("coordination", av.PASS if usable else av.FAIL,
                                   evidence={"verdict": str(answer.get("verdict") or ""),
                                             "root": str(answer.get("coord_root") or "")},
                                   reason="" if usable
                                          else (str(answer.get("verdict") or "") or "NO_VERDICT"),
                                   note="a directory is not a coordination root; "
                                        "the layout is what makes it one"))

    verdict = av.verdict(checks, required=("runtime", "capabilities", "coordination"))
    failing = [check["check"] for check in checks
               if check.get("outcome") == av.FAIL]
    return report.from_verdict(
        "self-check", verdict,
        evidence={"checks": checks,
                  "counts": {"passed": sum(1 for c in checks
                                           if c.get("outcome") == av.PASS),
                             "failed": len(failing),
                             "unknown": sum(1 for c in checks
                                            if c.get("outcome") == av.UNKNOWN)}},
        next_step=("nothing to fix; `aep do fleet` answers who is online" if not failing
                   else f"fix {failing[0]} first, then re-run: aep do self-check"),
        intent="can this machine do the work at all",
        not_checked=("fleet", "agent_ack", "desktop_delivery"))


ACTIONS = {spec.name: spec for spec in (
    Action("self-check",
           "Can this machine do the work at all: interpreter, capability probes, "
           "join verdict (read-only, 0.1 s; `aep doctor` covers the layout dirs)",
           self_check, options=("workspace",)),
    Action("diagnose-delivery",
           "Name the one thing blocking delivery to an agent (read-only, 3 checks)",
           diagnose_delivery, options=("to",)),
    Action("audit-delivery",
           "Did sent messages ever get accepted? (read-only)",
           audit_delivery, options=("to",)),
    Action("census",
           "Which live processes can AEP prove are its own (read-only, never kills)",
           census, options=("limit",)),
    Action("acp-handshake",
           "Does a command speak ACP (spawns one short-lived child, sends no prompt)",
           acp_handshake, reads_only=False, options=("command", "cwd", "timeout")),
    Action("capabilities",
           "What can this host read state with, ordered by source of truth (read-only)",
           host_capabilities_action),
    Action("window-geometry",
           "Monitor work areas and DPI as numbers, for coordinate scaling (read-only)",
           window_geometry),
    Action("fleet",
           "One sweep: who can be reached now and the single blocker for each (read-only)",
           fleet, options=("to", "limit")),
)}


def names() -> list[str]:
    return sorted(ACTIONS)


def resolve(name: str) -> Action:
    key = str(name or "").strip()
    spec = ACTIONS.get(key)
    if spec is None:
        raise UnknownAction(key, names())
    return spec


def catalog() -> list[dict]:
    """The whole surface, generated from the registrations."""
    return [{"name": spec.name, "summary": spec.summary,
             "reads_only": spec.reads_only,
             "requires_apply": spec.requires_apply,
             "options": list(spec.options)}
            for spec in (ACTIONS[name] for name in names())]


def run(name: str, *, root, apply: bool = False, options: dict | None = None) -> dict:
    """Execute one action and return its envelope.

    An action registered with ``requires_apply`` refuses without the flag
    rather than asking a question it cannot answer itself.  No action needs it
    today; the mechanism exists so the first one that does cannot be added
    without it.
    """
    spec = resolve(name)
    if spec.requires_apply and not apply:
        return report.refuse(spec.name, "NEEDS_APPLY",
                             next_step=f"re-run the same command with --apply: aep do {spec.name}",
                             intent=spec.summary)
    return spec.handler(root, dict(options or {}))
