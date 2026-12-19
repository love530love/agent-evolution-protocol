"""``aep do`` — the unattended vertical slice (slice 0, D8-D10).

One small task enters through the CLI, is written to the append-only ledger,
dispatched to a CLI agent (qodercli / copilot), read back, independently
verified against declared criteria, and reaches a terminal task state.  The
ledger is the only thing this module writes: no prompt files, no result files.

Event chain per task::

    task.created
    task.state ready
    decision.recorded  probe:<agent>            (per candidate)
    attempt.started    (fencing_token n)
    task.state dispatched
    message.queued
    message.delivered  (receipt)
    evidence.recorded  cli.reply
    evidence.recorded  acceptance.check         (independent verifier)
    attempt.ended      (outcome)
    task.state verified | ready (takeover) | blocked | failed

Rules encoded here (north star + slice 0 design):

* a failed probe or an exhausted quota skips the agent; it never "pretends to
  run";
* ``UNKNOWN`` never retries the same agent or session.  A *different* agent may
  take over because the cause changed, and every attempt opens a fresh session
  so a committed message is never replayed;
* only a definite ``FAILED`` receipt is retried;
* acceptance is decided by declared criteria, never by the agent's own claim.
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from pathlib import Path
from typing import Callable, Sequence

from .ledger import DELIVERY_RECEIPTS, Ledger, new_ulid

EXIT_VERIFIED = 0
EXIT_FAILED = 1
EXIT_INVALID = 2
EXIT_BLOCKED = 3

#: smallest remaining budget that can still buy a real attempt
_MIN_ATTEMPT_SECONDS = 5.0

_DEFAULT_CRITERIA = ("nonempty", "not_refusal")

#: narrow on purpose: only phrases that clearly decline the task
_REFUSAL_HINTS = (
    "i'm sorry, but",
    "i am sorry, but",
    "i cannot help",
    "i can't help",
    "i cannot assist",
    "i can't assist",
    "抱歉，我无法",
    "抱歉, 我无法",
    "无法完成该任务",
    "我无法完成",
)

_DURATION_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([smh]?)\s*$", re.IGNORECASE)

_QUOTA_MARKERS = (
    "quota",
    "rate limit",
    "rate-limit",
    "too many requests",
    "429",
    "usage limit",
    "out of credits",
    "insufficient credits",
    "credit balance",
    "额度",
    "配额",
)


# ---------------------------------------------------------------------------
# Declared acceptance criteria
# ---------------------------------------------------------------------------


def _split_criterion(raw: str) -> tuple[str, str]:
    text = str(raw).strip()
    if not text:
        raise ValueError("empty acceptance criterion")
    if ":" not in text:
        return text.lower(), ""
    name, _, arg = text.partition(":")
    name = name.strip().lower()
    if name in ("contains", "not_contains"):
        arg = arg.strip()
    elif name == "regex":
        arg = arg.lstrip() if arg[:1] == " " else arg
    else:
        arg = arg.strip()
    return name, arg


def parse_criteria(criteria: Sequence[str] | None) -> list[tuple[str, str]]:
    """Validate and parse criterion strings before any credit is spent."""
    parsed: list[tuple[str, str]] = []
    for raw in criteria or ():
        name, arg = _split_criterion(raw)
        if name in ("nonempty", "not_refusal"):
            pass
        elif name in ("contains", "not_contains"):
            if not arg:
                raise ValueError(f"criterion {raw!r}: {name} needs a literal")
        elif name == "regex":
            if not arg:
                raise ValueError(f"criterion {raw!r}: regex needs a pattern")
            try:
                re.compile(arg)
            except re.error as exc:
                raise ValueError(f"criterion {raw!r}: invalid regex ({exc})") from exc
        elif name in ("min_chars", "min_lines"):
            if not arg.isdigit():
                raise ValueError(f"criterion {raw!r}: {name} needs a non-negative integer")
        else:
            raise ValueError(
                f"unknown criterion {name!r}; use contains:<text>, not_contains:<text>, "
                "regex:<pattern>, min_chars:<n>, min_lines:<n>, nonempty, not_refusal"
            )
        parsed.append((name, arg))
    return parsed


def evaluate_criteria(text: str, parsed: Sequence[tuple[str, str]]) -> tuple[bool, list[str]]:
    """Return ``(passed, failures)`` for *text* against parsed criteria."""
    failures: list[str] = []
    body = text or ""
    stripped = body.strip()
    for name, arg in parsed:
        if name == "nonempty":
            if not stripped:
                failures.append("nonempty: reply is empty")
        elif name == "not_refusal":
            lowered = stripped.lower()
            hit = next((hint for hint in _REFUSAL_HINTS if hint in lowered), None)
            if hit:
                failures.append(f"not_refusal: reply looks like a refusal ({hit!r})")
        elif name == "contains":
            if arg not in body:
                failures.append(f"contains: missing {arg!r}")
        elif name == "not_contains":
            if arg in body:
                failures.append(f"not_contains: found {arg!r}")
        elif name == "regex":
            if re.search(arg, body, re.MULTILINE) is None:
                failures.append(f"regex: no match for {arg!r}")
        elif name == "min_chars":
            if len(stripped) < int(arg):
                failures.append(f"min_chars: {len(stripped)} < {arg}")
        elif name == "min_lines":
            lines = [line for line in body.splitlines() if line.strip()]
            if len(lines) < int(arg):
                failures.append(f"min_lines: {len(lines)} < {arg}")
    return (not failures), failures


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def parse_duration(text: str | float) -> float:
    """``90s`` / ``20m`` / ``1h`` / bare seconds -> seconds (must be > 0)."""
    if isinstance(text, bool):
        raise ValueError("invalid duration: bool")
    if isinstance(text, (int, float)):
        seconds = float(text)
    else:
        match = _DURATION_RE.match(str(text))
        if match is None:
            raise ValueError(f"invalid duration {text!r}; use e.g. 90s, 20m, 1h")
        amount = float(match.group(1))
        unit = (match.group(2) or "s").lower()
        seconds = amount * {"s": 1.0, "m": 60.0, "h": 3600.0}[unit]
    if seconds <= 0:
        raise ValueError("duration must be > 0")
    return seconds


def _clip(text: str, limit: int = 200) -> str:
    collapsed = " ".join(part.strip() for part in str(text or "").splitlines() if part.strip())
    return collapsed[:limit]


def _looks_like_quota(error: str) -> bool:
    lowered = (error or "").lower()
    return any(marker in lowered for marker in _QUOTA_MARKERS)


def build_prompt(
    goal: str,
    acceptance: str,
    takeover_from: str | None = None,
    inbox_block: str = "",
) -> str:
    """The single message an attempt sends; the takeover note changes the cause.

    ``inbox_block`` is the agent's unread mailbox, rendered by
    :mod:`coordination.inbox_gate`.  It goes first: mail is a precondition of
    the task, not a footnote, and the reply is verified for an ``ACK`` line per
    injected letter.
    """
    parts: list[str] = []
    if inbox_block:
        parts.append(inbox_block)
    if takeover_from:
        parts.append(
            f"（接管说明：前一次尝试由 {takeover_from} 执行但未通过，请你从头独立完成，"
            "不要假设上一轮已经留下任何结果。）"
        )
    parts.append(f"任务目标：{goal}")
    parts.append(f"验收标准：{acceptance}")
    parts.append("请直接给出最终答复，不要反问、不要等待确认。")
    return "\n".join(parts)


def _session_cross_check(adapter, session_id: str | None, text: str) -> tuple[str, str]:
    """Poll ``read``/``observe`` after a visible reply; never raises."""
    if not session_id:
        return text, ""
    notes: list[str] = []
    stored = ""
    try:
        read = adapter.read(session_id)
        if isinstance(read, dict) and read.get("found"):
            stored = str(read.get("text") or "")
            notes.append("read=found")
        else:
            notes.append("read=missing")
    except Exception as exc:  # a readback problem must not lose the reply
        notes.append(f"read=error:{type(exc).__name__}")
    try:
        observe = adapter.observe(session_id)
        state = observe.get("state") if isinstance(observe, dict) else None
        notes.append(f"observe={state or 'unknown'}")
    except Exception as exc:
        notes.append(f"observe=error:{type(exc).__name__}")
    if not text.strip() and stored.strip():
        text = stored
        notes.append("text=from_store")
    return text, "; ".join(notes)


#: working heartbeat TTL and cadence for an in-flight attempt.  Short on
#: purpose: a driver that is killed stops beating, and its presence expires in
#: seconds instead of leaving a stale "alive" row that blocks takeover.
WORKING_TTL_S = 15.0
WORKING_HEARTBEAT_INTERVAL_S = 3.0


class _WorkingHeartbeat:
    """Presence heartbeat for one in-flight ``aep do`` attempt.

    ``coord-live serve`` only covers agents listening on the live bus; an
    ``aep do`` driver is blocked inside an adapter call and is not polling.
    Without a working heartbeat other agents cannot tell "the attempt is
    running" from "the driver died and left an attempt without an outcome" --
    which is the difference between waiting and taking over.
    """

    def __init__(
        self,
        root: Path,
        agent: str,
        *,
        adapter: str,
        task: str,
        attempt_id: str,
        ttl_s: float = WORKING_TTL_S,
        interval_s: float = WORKING_HEARTBEAT_INTERVAL_S,
    ) -> None:
        self.root = root
        self.agent = agent
        self.adapter = adapter
        self.task = task
        self.attempt_id = attempt_id
        self.ttl_s = float(ttl_s)
        self.interval_s = max(0.05, float(interval_s))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.beats = 0

    def _beat(self) -> None:
        from ..coordination import live_channel

        try:
            live_channel.heartbeat(
                self.root,
                self.agent,
                state="working",
                adapter=self.adapter,
                task=self.task,
                attempt_id=self.attempt_id,
                ttl_s=self.ttl_s,
            )
            self.beats += 1
        except Exception:  # a heartbeat must never break the attempt
            pass

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            self._beat()

    def start(self) -> "_WorkingHeartbeat":
        self._beat()
        self._thread = threading.Thread(
            target=self._run, name=f"aep-heartbeat-{self.attempt_id}", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        from ..coordination import live_channel

        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.interval_s * 2))
            self._thread = None
        try:
            live_channel.clear_presence(self.root, self.agent, attempt_id=self.attempt_id)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# The vertical slice
# ---------------------------------------------------------------------------


def run_task(
    workspace: str | Path,
    *,
    goal: str,
    acceptance: str,
    agents: Sequence[str],
    budget: str | float = "20m",
    criteria: Sequence[str] | None = None,
    task_id: str | None = None,
    actor: str = "workbuddyai",
    attempt_timeout: float = 180.0,
    max_attempts: int | None = None,
    adapter_factory: Callable[..., object] | None = None,
    mailbox_roots: Sequence[str | Path] | None = None,
    mailbox_agent: str | None = None,
    force_takeover: bool = False,
) -> dict:
    """Run one task end to end and return a JSON-serialisable summary."""
    goal_text = str(goal or "").strip()
    acceptance_text = str(acceptance or "").strip()
    if not goal_text:
        raise ValueError("goal must not be empty")
    if not acceptance_text:
        raise ValueError("acceptance must not be empty")

    agent_list: list[str] = []
    for raw in agents or ():
        for part in str(raw).split(","):
            name = part.strip().lower()
            if name and name not in agent_list:
                agent_list.append(name)
    if not agent_list:
        raise ValueError("at least one agent is required (e.g. --agents qodercli,copilot)")

    wall_clock_s = parse_duration(budget)
    if attempt_timeout is None or float(attempt_timeout) <= 0:
        raise ValueError("attempt timeout must be > 0")
    criteria_arg = [str(item) for item in (criteria or ())]

    if adapter_factory is None:
        from ..adapters import get_adapter as adapter_factory

    adapters: dict[str, object] = {}
    for name in agent_list:
        try:
            adapters[name] = adapter_factory(name)
        except Exception as exc:
            raise ValueError(f"cannot use agent {name!r}: {exc}") from exc

    workspace_path = Path(workspace)
    if not workspace_path.is_dir():
        raise ValueError(f"workspace {str(workspace_path)!r} is not a directory")

    # -- mailbox gate: unread mail rides with the task and must be ACKed ----
    from ..coordination import inbox_gate, live_channel

    mailbox_who: str | None = None
    mailbox_root_list: list[Path] = []

    ledger = Ledger(workspace_path)
    with ledger:
        snapshot = ledger.snapshot()
        existing = snapshot["tasks"].get(task_id) if task_id else None
        resuming = existing is not None
        if resuming:
            state_now = existing["state"]
            if state_now in ("verified", "failed", "cancelled"):
                raise ValueError(f"task {task_id!r} is already terminal ({state_now}); nothing to resume")
            if existing["goal"] != goal_text or existing["acceptance"] != acceptance_text:
                raise ValueError(
                    f"task {task_id!r} exists with a different goal/acceptance; "
                    "re-run with the original text or omit --task-id for a new task"
                )
            recorded_agents = list(existing.get("agents") or [])
            if recorded_agents and recorded_agents != agent_list:
                raise ValueError(
                    f"task {task_id!r} was created with agents {recorded_agents}; pass the same --agents"
                )
            recorded_criteria = existing.get("criteria")
            if criteria_arg:
                if recorded_criteria and list(recorded_criteria) != criteria_arg:
                    raise ValueError(
                        f"task {task_id!r} was created with criteria {recorded_criteria}; "
                        "pass the same --criteria"
                    )
                criteria_list = criteria_arg
            elif recorded_criteria:
                criteria_list = list(recorded_criteria)
            else:
                criteria_list = list(_DEFAULT_CRITERIA)
            task = task_id
            # A takeover resumes under the mailbox identity the task was
            # created with, so the inbox gate keeps working without retyping it.
            if mailbox_agent is None and existing.get("mailbox_agent"):
                mailbox_agent = existing.get("mailbox_agent")
        else:
            criteria_list = criteria_arg or list(_DEFAULT_CRITERIA)
            task = task_id or f"T-{new_ulid()[-8:]}"
        parsed_criteria = parse_criteria(criteria_list)

        if mailbox_roots and not mailbox_agent:
            raise ValueError("--mailbox-root requires --mailbox-agent (which identity's mailbox to read)")
        if mailbox_agent is not None:
            mailbox_who = inbox_gate.normalize_agent(mailbox_agent)
            mailbox_root_list = [Path(item) for item in (mailbox_roots or ())]
            if not mailbox_root_list:
                for candidate in (workspace_path / "coordination", workspace_path):
                    if inbox_gate.has_layout(candidate):
                        mailbox_root_list = [candidate]
                        break
            if not mailbox_root_list:
                raise ValueError(
                    f"mailbox agent {mailbox_who!r} was requested but no coordination root "
                    f"(messages/ or sessions/) was found under {workspace_path}; pass --mailbox-root"
                )

        # Coordination root for the live working heartbeat (and the takeover
        # liveness check).  Independent of the mailbox gate: an attempt is
        # visible to other agents even when the driver has no mailbox identity.
        presence_root: Path | None = None
        if mailbox_root_list:
            presence_root = mailbox_root_list[0]
        else:
            for candidate in (workspace_path / "coordination", workspace_path):
                if inbox_gate.has_layout(candidate):
                    presence_root = candidate
                    break

        def decide(
            decision_id: str,
            kind: str,
            subject: str,
            outcome: str,
            rationale: str = "",
            attempt_id: str | None = None,
        ) -> None:
            # decision ids are unique across the whole ledger, not per task
            scoped = decision_id if decision_id.startswith(f"{task}:") else f"{task}:{decision_id}"
            data: dict = {
                "decision_id": scoped,
                "kind": kind,
                "subject": subject,
                "outcome": outcome,
                "task_id": task,
            }
            if rationale:
                data["rationale"] = rationale
            if attempt_id:
                data["attempt_id"] = attempt_id
            ledger.append(
                "decision.recorded",
                actor=actor,
                idem_key=f"task:{task}:decision:{decision_id}",
                data=data,
            )

        attempt_offset = 0
        attempted: set[str] = set()
        previous: dict | None = None
        tag = ""
        forced_takeover: list[str] = []

        if resuming:
            attempts_of_task = [a for a in snapshot["attempts"].values() if a["task_id"] == task]
            attempt_offset = len(attempts_of_task)
            attempted = {a["agent"] for a in attempts_of_task}
            tag = f"-r{attempt_offset}"
            # A working heartbeat that is still fresh means the original driver
            # is alive: closing its attempt would fence a running agent, so
            # takeover must be explicit (--force-takeover).
            live_working: dict[str, dict] = {}
            if presence_root is not None:
                for row in live_channel.presence_rows(presence_root):
                    if row.get("working") and row.get("task") == task:
                        live_working[str(row.get("attempt_id") or "")] = row
            # A driver that died mid-attempt leaves an attempt without an
            # outcome; close it as unknown before a new token can take over.
            for item in sorted(attempts_of_task, key=lambda a: a.get("fencing_token") or 0):
                if item["outcome"] is None and not item["fenced"]:
                    alive_row = live_working.get(item["id"])
                    if alive_row is not None and not force_takeover:
                        raise ValueError(
                            f"attempt {item['id']} by {item['agent']} is still alive "
                            f"(working heartbeat age {alive_row.get('age_s')}s, pid {alive_row.get('pid')}); "
                            "wait for it to finish or pass --force-takeover to fence it"
                        )
                    if alive_row is not None:
                        forced_takeover.append(item["id"])
                    ended: dict = {
                        "attempt_id": item["id"],
                        "outcome": "unknown",
                        "detail": f"abandoned without an outcome; closed by recovering driver {actor}",
                    }
                    if item.get("fencing_token"):
                        ended["fencing_token"] = item["fencing_token"]
                    ledger.append(
                        "attempt.ended",
                        actor=actor,
                        idem_key=f"task:{task}:attempt:{item['id']}:recovered",
                        data=ended,
                    )
                    previous = {
                        "agent": item["agent"],
                        "attempt_id": item["id"],
                        "outcome": "unknown",
                        "receipt": "UNKNOWN",
                    }
                elif item["outcome"] is not None:
                    previous = {
                        "agent": item["agent"],
                        "attempt_id": item["id"],
                        "outcome": item["outcome"],
                        "receipt": "UNKNOWN",
                    }
            if existing["state"] in ("dispatched", "pending", "blocked"):
                ledger.append(
                    "task.state",
                    actor=actor,
                    idem_key=f"task:{task}:state:ready:recover{tag}",
                    data={
                        "task_id": task,
                        "state": "ready",
                        "reason": f"recovered by {actor} after the previous driver stopped",
                    },
                )
            decide(
                f"recover{tag}",
                "recover",
                task,
                "resumed",
                f"driver {actor} resumed task from state {existing['state']} after "
                f"{attempt_offset} attempt(s); already-attempted agents: "
                f"{', '.join(sorted(attempted)) or 'none'}"
                + (
                    f"; forced takeover of live attempt(s): {', '.join(forced_takeover)}"
                    if forced_takeover
                    else ""
                ),
            )
        else:
            created_data: dict = {
                "task_id": task,
                "goal": goal_text,
                "acceptance": acceptance_text,
                "budget": {"wall_clock_s": wall_clock_s},
                "agents": agent_list,
                "criteria": criteria_list,
            }
            if mailbox_who:
                # recorded so a takeover driver can resume the same inbox gate
                created_data["mailbox_agent"] = mailbox_who
            ledger.append(
                "task.created",
                actor=actor,
                idem_key=f"task:{task}:created",
                data=created_data,
            )
            ledger.append(
                "task.state",
                actor=actor,
                idem_key=f"task:{task}:state:ready",
                data={"task_id": task, "state": "ready"},
            )
            decide(
                "acceptance-policy",
                "acceptance_policy",
                task,
                "default_gate" if not criteria_arg else "declared_criteria",
                "criteria: " + "; ".join(criteria_list),
            )

        # -- select runnable agents: quota first, then probe ---------------
        quota = ledger.snapshot()["quota"]
        candidates: list[str] = []
        probe_summary: dict[str, dict] = {}
        for name in agent_list:
            if resuming and name in attempted:
                probe_summary[name] = {"ok": False, "status": "SKIPPED_ALREADY_ATTEMPTED"}
                continue
            exhausted = quota.get(name, {})
            if exhausted.get("state") == "exhausted":
                decide(
                    f"quota-skip-{name}{tag}",
                    "quota_skip",
                    name,
                    "skipped",
                    f"quota.signal state=exhausted (seq {exhausted.get('seq')})",
                )
                probe_summary[name] = {"ok": False, "status": "BLOCKED_QUOTA_EXHAUSTED"}
                continue
            try:
                probe = adapters[name].probe()
                if not isinstance(probe, dict):
                    probe = {"ok": False, "status": "BLOCKED_PROBE_FAILED", "detail": "probe returned no dict"}
            except Exception as exc:
                probe = {"ok": False, "status": "BLOCKED_PROBE_FAILED", "detail": f"{type(exc).__name__}: {exc}"}
            status = str(probe.get("status") or ("READY" if probe.get("ok") else "BLOCKED_PROBE_FAILED"))
            decide(
                f"probe-{name}{tag}",
                "probe",
                name,
                status,
                _clip(str(probe.get("detail") or probe.get("version") or "")),
            )
            probe_summary[name] = {
                "ok": bool(probe.get("ok")),
                "status": status,
                "version": probe.get("version"),
            }
            if probe.get("ok"):
                candidates.append(name)

        attempts_summary: list[dict] = []
        if not candidates:
            reason = "no agent passed probe or all quotas are exhausted"
            ledger.append(
                "task.state",
                actor=actor,
                idem_key=f"task:{task}:state:blocked{tag}",
                data={"task_id": task, "state": "blocked", "reason": reason},
            )
            decide(f"human-required-no-agent{tag}", "human_required", task, "blocked", reason)
            state = "blocked"
        else:
            limit = len(candidates) if max_attempts is None else max(1, min(int(max_attempts), len(candidates)))
            plan = candidates[:limit]
            started_at = time.monotonic()
            state = "ready"

            for position, name in enumerate(plan, start=1):
                index = attempt_offset + position
                elapsed_total = time.monotonic() - started_at
                remaining = wall_clock_s - elapsed_total
                if remaining <= _MIN_ATTEMPT_SECONDS:
                    reason = (
                        f"budget exhausted: {elapsed_total:.1f}s used of {wall_clock_s:.1f}s, "
                        f"{remaining:.1f}s left (needs > {_MIN_ATTEMPT_SECONDS:.0f}s)"
                    )
                    ledger.append(
                        "task.state",
                        actor=actor,
                        idem_key=f"task:{task}:state:blocked:budget{tag}",
                        data={"task_id": task, "state": "blocked", "reason": reason},
                    )
                    decide(f"budget-exhausted{tag}", "budget", task, "blocked", reason)
                    state = "blocked"
                    break

                attempt_id = f"{task}-a{index}"
                message_id = f"{task}-m{index}"
                inbox_items: list[dict] = []
                inbox_block = ""
                if mailbox_who:
                    inbox_items = inbox_gate.collect_unread(mailbox_root_list, mailbox_who)
                    if inbox_items:
                        inbox_block = inbox_gate.render_block(
                            inbox_items,
                            agent=mailbox_who,
                            mode="inline",
                            root=mailbox_root_list[0],
                            unreadable=len(
                                inbox_gate.collect_unreadable(mailbox_root_list, mailbox_who)
                            ),
                        )
                prompt = build_prompt(
                    goal_text,
                    acceptance_text,
                    takeover_from=previous["agent"] if previous else None,
                    inbox_block=inbox_block,
                )
                adapter = adapters[name]
                transport = str(getattr(adapter, "transport", "cli") or "cli")
                if transport not in ("cli", "mcp", "acp", "desktop"):
                    transport = "cli"

                ledger.append(
                    "attempt.started",
                    actor=actor,
                    idem_key=f"task:{task}:attempt:{index}:started",
                    data={
                        "attempt_id": attempt_id,
                        "task_id": task,
                        "agent": name,
                        "transport": transport,
                        "session_id": None,
                        "fencing_token": index,
                    },
                )
                ledger.append(
                    "task.state",
                    actor=actor,
                    idem_key=f"task:{task}:state:dispatched:{index}",
                    data={"task_id": task, "state": "dispatched", "attempt_id": attempt_id},
                )
                ledger.append(
                    "message.queued",
                    actor=actor,
                    idem_key=f"task:{task}:message:{index}:queued",
                    data={
                        "message_id": message_id,
                        "task_id": task,
                        "attempt_id": attempt_id,
                        "agent": name,
                        "text": prompt,
                    },
                )

                # Working heartbeat: while the adapter call blocks, other
                # agents can see the attempt is running (and which one), not
                # just that a driver once existed.
                beat: _WorkingHeartbeat | None = None
                if presence_root is not None:
                    beat = _WorkingHeartbeat(
                        presence_root,
                        mailbox_who or name,
                        adapter=name,
                        task=task,
                        attempt_id=attempt_id,
                    ).start()

                call_started = time.monotonic()
                try:
                    result = adapter.resume(
                        None,
                        prompt,
                        cwd=workspace_path,
                        timeout=min(float(attempt_timeout), remaining),
                    )
                    if not isinstance(result, dict):
                        result = {"receipt": "FAILED", "text": "", "error": "adapter returned no dict"}
                except Exception as exc:
                    result = {
                        "receipt": "FAILED",
                        "text": "",
                        "session_id": None,
                        "error": f"adapter raised {type(exc).__name__}: {exc}",
                    }
                duration = time.monotonic() - call_started

                receipt = str(result.get("receipt") or "UNKNOWN")
                if receipt not in DELIVERY_RECEIPTS:
                    receipt = "UNKNOWN"
                text = str(result.get("text") or "")
                session_id = result.get("session_id")
                error = str(result.get("error") or "")
                notes = ""
                if receipt == "VISIBLE":
                    text, notes = _session_cross_check(adapter, session_id, text)

                detail_parts = [f"receipt={receipt}"]
                if error:
                    detail_parts.append(_clip(error, 160))
                if notes:
                    detail_parts.append(notes)
                detail = "; ".join(detail_parts)

                ledger.append(
                    "message.delivered",
                    actor=actor,
                    idem_key=f"task:{task}:message:{index}:delivered",
                    data={"message_id": message_id, "receipt": receipt, "detail": detail},
                )

                reply_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                if receipt in ("VISIBLE", "DELIVERED", "UNKNOWN"):
                    if receipt == "VISIBLE":
                        verdict = "AGENT_ACK"
                    elif receipt == "UNKNOWN":
                        verdict = "UNKNOWN"
                    else:
                        verdict = "UNVERIFIED"
                    ledger.append(
                        "evidence.recorded",
                        actor=actor,
                        idem_key=f"task:{task}:evidence:{index}:reply",
                        data={
                            "evidence_id": f"{attempt_id}-reply",
                            "attempt_id": attempt_id,
                            "kind": "cli.reply",
                            "sha256": reply_sha,
                            "producer": name,
                            "verdict": verdict,
                            "detail": detail,
                        },
                    )

                mail_acked: list[str] = []
                mail_missing: list[str] = []
                mail_dispositions: dict[str, str] = {}
                if inbox_items and receipt == "VISIBLE":
                    mail_acked, mail_missing, mail_dispositions = inbox_gate.verify_reply(text, inbox_items)

                passed = False
                failures: list[str] = []
                if receipt == "VISIBLE":
                    passed, failures = evaluate_criteria(text, parsed_criteria)
                    if inbox_items:
                        # receipts come from the reply, not from file presence
                        for item in inbox_items:
                            if item["id"] in mail_acked:
                                inbox_gate.record_ack(
                                    item["root"],
                                    mailbox_who,
                                    item["id"],
                                    via="aep do",
                                    task_id=task,
                                    attempt_id=attempt_id,
                                    reply_sha256=reply_sha,
                                    disposition=mail_dispositions.get(item["id"], ""),
                                    topic=item.get("topic") or None,
                                )
                        mail_verdict = "AGENT_ACK" if not mail_missing else "UNVERIFIED"
                        mail_detail = (
                            f"acked {len(mail_acked)}/{len(inbox_items)}: " + ", ".join(mail_acked)
                            if not mail_missing
                            else f"acked {len(mail_acked)}/{len(inbox_items)}; missing: "
                                 + ", ".join(mail_missing)
                        )
                        ledger.append(
                            "evidence.recorded",
                            actor=actor,
                            idem_key=f"task:{task}:evidence:{index}:mail",
                            data={
                                "evidence_id": f"{attempt_id}-mail",
                                "attempt_id": attempt_id,
                                "kind": "mail.ack",
                                "sha256": reply_sha,
                                "producer": f"verifier:{actor}",
                                "verdict": mail_verdict,
                                "detail": mail_detail,
                            },
                        )
                        decide(
                            f"mailbox-{attempt_id}",
                            "mailbox",
                            mailbox_who,
                            "acked" if not mail_missing else "unacked",
                            f"injected {len(inbox_items)} unread letter(s); acked "
                            f"{len(mail_acked)}; missing {len(mail_missing)}",
                            attempt_id,
                        )
                        if mail_missing:
                            passed = False
                            failures.append(
                                "mailbox: unread mail not acknowledged: " + ", ".join(mail_missing)
                            )
                    verdict = "VERIFIED" if passed else "UNVERIFIED"
                    acc_detail = (
                        "all criteria met: " + "; ".join(criteria_list)
                        if passed
                        else "; ".join(failures)
                    )
                    ledger.append(
                        "evidence.recorded",
                        actor=actor,
                        idem_key=f"task:{task}:evidence:{index}:acceptance",
                        data={
                            "evidence_id": f"{attempt_id}-acceptance",
                            "attempt_id": attempt_id,
                            "kind": "acceptance.check",
                            "sha256": reply_sha,
                            "producer": f"verifier:{actor}",
                            "verdict": verdict,
                            "detail": acc_detail,
                        },
                    )
                    decide(
                        f"acceptance-{attempt_id}",
                        "acceptance",
                        task,
                        "pass" if passed else "fail",
                        acc_detail,
                        attempt_id,
                    )

                if receipt == "VISIBLE":
                    outcome = "succeeded" if passed else "failed"
                elif receipt == "UNKNOWN":
                    outcome = "unknown"
                else:
                    outcome = "failed"

                ended: dict = {
                    "attempt_id": attempt_id,
                    "outcome": outcome,
                    "cost": {"wall_clock_s": round(duration, 3)},
                    "detail": detail,
                    "fencing_token": index,
                }
                if isinstance(session_id, str) and session_id.strip():
                    ended["session_id"] = session_id
                ledger.append(
                    "attempt.ended",
                    actor=actor,
                    idem_key=f"task:{task}:attempt:{index}:ended",
                    data=ended,
                )
                if beat is not None:
                    beat.stop()

                attempts_summary.append(
                    {
                        "attempt_id": attempt_id,
                        "agent": name,
                        "receipt": receipt,
                        "outcome": outcome,
                        "session_id": session_id,
                        "duration_s": round(duration, 3),
                        "acceptance": (
                            {"passed": passed, "failures": failures} if receipt == "VISIBLE" else None
                        ),
                        "text_chars": len(text),
                        "text_sha256": reply_sha,
                        "mailbox": (
                            {
                                "agent": mailbox_who,
                                "injected": [item["id"] for item in inbox_items],
                                "acked": mail_acked,
                                "missing": mail_missing,
                            }
                            if mailbox_who
                            else None
                        ),
                    }
                )

                if outcome == "succeeded":
                    ledger.append(
                        "task.state",
                        actor=actor,
                        idem_key=f"task:{task}:state:verified",
                        data={"task_id": task, "state": "verified", "attempt_id": attempt_id},
                    )
                    state = "verified"
                    break

                if outcome == "failed" and receipt == "FAILED" and _looks_like_quota(error):
                    ledger.append(
                        "quota.signal",
                        actor=actor,
                        idem_key=f"task:{task}:quota:{name}:{index}",
                        data={
                            "agent": name,
                            "state": "exhausted",
                            "detail": _clip(error, 160),
                            "source": "adapter_error",
                        },
                    )
                    decide(
                        f"quota-signal-{attempt_id}",
                        "quota_signal",
                        name,
                        "exhausted",
                        _clip(error, 160),
                        attempt_id,
                    )

                following = plan[position:]
                if following:
                    next_agent = following[0]
                    if outcome == "unknown":
                        rationale = (
                            f"attempt {attempt_id} by {name} ended unknown; cause changed: "
                            f"different agent {next_agent} with a fresh session, the unknown session is never re-sent"
                        )
                        decide(
                            f"takeover-{attempt_id}",
                            "takeover_after_unknown",
                            task,
                            f"{name} -> {next_agent}",
                            rationale,
                            attempt_id,
                        )
                    else:
                        rationale = (
                            f"attempt {attempt_id} by {name} ended {outcome} ({receipt}); "
                            f"retrying with {next_agent}"
                        )
                        decide(
                            f"retry-{attempt_id}",
                            "retry",
                            task,
                            f"{name} -> {next_agent}",
                            rationale,
                            attempt_id,
                        )
                    ledger.append(
                        "task.state",
                        actor=actor,
                        idem_key=f"task:{task}:state:ready:{index}",
                        data={
                            "task_id": task,
                            "state": "ready",
                            "reason": rationale,
                            "attempt_id": attempt_id,
                        },
                    )
                    previous = {
                        "agent": name,
                        "attempt_id": attempt_id,
                        "outcome": outcome,
                        "receipt": receipt,
                    }
                    state = "ready"
                    continue

                more_declared = bool(candidates[position:]) and not following
                suffix = f" (max attempts {limit} reached)" if more_declared else ""
                if outcome == "unknown":
                    reason = (
                        f"human_required: attempt {attempt_id} by {name} ended unknown and no other "
                        f"agent is available{suffix}; its session must not be re-sent"
                    )
                    ledger.append(
                        "task.state",
                        actor=actor,
                        idem_key=f"task:{task}:state:blocked:{index}",
                        data={"task_id": task, "state": "blocked", "reason": reason, "attempt_id": attempt_id},
                    )
                    decide(
                        f"human-required-{attempt_id}",
                        "human_required",
                        task,
                        "blocked",
                        reason,
                        attempt_id,
                    )
                    state = "blocked"
                else:
                    reason = (
                        f"attempt {attempt_id} by {name} ended {outcome} ({receipt}) and no other "
                        f"agent is available{suffix}"
                    )
                    ledger.append(
                        "task.state",
                        actor=actor,
                        idem_key=f"task:{task}:state:failed:{index}",
                        data={"task_id": task, "state": "failed", "reason": reason, "attempt_id": attempt_id},
                    )
                    state = "failed"
                break

        final = ledger.snapshot()
        final_state = final["tasks"][task]["state"]
        if final_state == "verified":
            exit_code = EXIT_VERIFIED
        elif final_state == "blocked":
            exit_code = EXIT_BLOCKED
        else:
            exit_code = EXIT_FAILED
        return {
            "schema": "aep-do-result-v1",
            "task_id": task,
            "state": final_state,
            "goal": goal_text,
            "acceptance": acceptance_text,
            "criteria": criteria_list,
            "budget_s": wall_clock_s,
            "agents": agent_list,
            "forced_takeover": forced_takeover,
            "probes": probe_summary,
            "attempts": attempts_summary,
            "events": final["last_seq"],
            "ledger": str(ledger.events_path),
            "mailbox": (
                {
                    "agent": mailbox_who,
                    "roots": [str(item) for item in mailbox_root_list],
                }
                if mailbox_who
                else None
            ),
            "diagnostics": final["diagnostics"],
            "exit_code": exit_code,
        }


def _coordination_root_for(workspace_path: Path) -> Path | None:
    """The coordination root a workspace's live presence lives under, if any."""
    from ..coordination import inbox_gate

    for candidate in (workspace_path / "coordination", workspace_path):
        if inbox_gate.has_layout(candidate):
            return candidate
    return None


def runtime_status(workspace: str | Path) -> dict:
    """Read-only projection summary for operators and AAR evidence."""
    from ..coordination import live_channel

    workspace_path = Path(workspace)
    ledger = Ledger(workspace_path)
    with ledger:
        snapshot = ledger.snapshot()
    attempts = list(snapshot["attempts"].values())
    tasks: dict[str, dict] = {}
    for task_id, task in snapshot["tasks"].items():
        own_attempts = sorted(
            (a for a in attempts if a["task_id"] == task_id),
            key=lambda a: a.get("fencing_token") or 0,
        )
        own_attempt_ids = {a["id"] for a in own_attempts}
        tasks[task_id] = {
            "state": task["state"],
            "goal": task["goal"],
            "acceptance": task["acceptance"],
            "criteria": task.get("criteria"),
            "agents": task.get("agents"),
            "mailbox_agent": task.get("mailbox_agent"),
            "reason": task.get("reason"),
            "created_ts": task.get("created_ts"),
            "updated_ts": task.get("updated_ts"),
            "last_attempt_id": task.get("last_attempt_id"),
            "attempts": [
                {
                    "attempt_id": a["id"],
                    "agent": a["agent"],
                    "fencing_token": a.get("fencing_token"),
                    "fenced": a.get("fenced"),
                    "outcome": a.get("outcome"),
                    "session_id": a.get("session_id"),
                    "cost": a.get("cost"),
                    "started_ts": a.get("started_ts"),
                    "ended_ts": a.get("ended_ts"),
                    "detail": a.get("detail"),
                }
                for a in own_attempts
            ],
            "messages": [
                {"message_id": m["id"], "agent": m["agent"], "receipt": m.get("receipt")}
                for m in snapshot["messages"].values()
                if m["task_id"] == task_id
            ],
            "evidence": [
                {
                    "evidence_id": e["id"],
                    "kind": e["kind"],
                    "verdict": e["verdict"],
                    "producer": e["producer"],
                }
                for e in snapshot["evidence"].values()
                if e["attempt_id"] in own_attempt_ids
            ],
        }
    live_root = _coordination_root_for(workspace_path)
    live = live_channel.presence_rows(live_root) if live_root is not None else []
    return {
        "schema": "aep-runtime-status-v1",
        "workspace": str(workspace_path),
        "ledger": str(ledger.events_path),
        "events": snapshot["last_seq"],
        "tasks": tasks,
        "live": [
            {
                key: row.get(key)
                for key in (
                    "agent", "state", "age_s", "alive", "serving", "working",
                    "pid", "adapter", "task", "attempt_id",
                )
            }
            for row in live
        ],
        "quota": snapshot["quota"],
        "leases": snapshot["leases"],
        "diagnostics": snapshot["diagnostics"],
    }
