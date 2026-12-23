"""Run a proposed action stream through AEP's guards, never around them.

A computer-use policy proposes; it does not get to decide whether the step
worked.  This executor is the only thing that touches the desktop, and it
enforces four rules that a model cannot be trusted to enforce on itself:

1. **The action vocabulary is AEP's, not the model's.** The allowlist is
   ``desktop_providers.OPERATIONS`` -- the same names the MCP bindings already
   use.  A model primitive that has no operation behind it is *refused*, not
   silently degraded: turning a double click into a single click is a wrong
   action that looks like a successful one.
2. **No shell.** A policy that emits ``bash`` gets a refusal and no execution.
   The training recipe's bash channel is a guest-side convenience; on a live
   host it is a privilege escalation with a friendly name.
3. **Coordinates are range-checked before conversion.** The model answers on a
   0-999 grid; a value outside it means it answered a different question, and
   clamping would turn that into a confident click somewhere arbitrary.
4. **An unverified step stops the run.** There is no "continue and hope": the
   verifier is the evidence ladder, and a step it cannot confirm ends the
   attempt so the caller can defer or fall back.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Callable
from uuid import uuid4

from agent_evolution_protocol.coordination import (
    approvals,
    conversation_journal,
    desktop_providers,
    physical_delivery,
    role_write_guard,
    safety_gate,
    shared_feed,
    vision_grounding,
)

COORDINATE_SCALE = vision_grounding.COORDINATE_SCALE

#: Managed desktop delivery defaults to this safety policy.  ``smart`` asks for
#: a person on every unwaivable floor (terminal input, secrets, multiline
#: typing, close/delete/system chords) and waives only soft rules; ``turbo``
#: never waives a floor and ``always`` asks for everything.
RECOMMENDED_SAFETY_POLICY = "smart"
CONFIRMATION_BLOCK_SCHEMA = "aep-confirmation-block-v1"
APPROVAL_SCHEMA = "aep-approval-request-v1"
APPROVAL_DIR = "approvals"

# Mage primitive -> AEP operation.  Only the ones with a real binding.
SUPPORTED = {
    "click": "click",
    "type": "type",
    "keypress": "keys",
    "wait": "wait",
    "screenshot": "screenshot",
}

# Mage primitives with no operation behind them today.  The reason is the point:
# it is the difference between "not implemented" and "would do the wrong thing".
UNSUPPORTED = {
    "double_click": "no click-count in the operation vocabulary; a double click would become a single click",
    "triple_click": "no click-count in the operation vocabulary; a triple click would become a single click",
    "move": "hover is not an operation, and a click implies a move",
    "drag": "no drag operation exists in the current bindings",
    "scroll": "no scroll operation exists in the current bindings",
}

# Anything shell-shaped.  Refused by name, before any argument is inspected.
FORBIDDEN = {"bash", "shell", "exec", "execute", "run", "run_command", "python", "terminal", "subprocess"}

CONTROL = {"terminate": "policy-terminated"}


class PolicyRefused(RuntimeError):
    """The policy asked for something that must never reach the desktop."""


@dataclass
class UnsupportedAction(PolicyRefused):
    action: str
    reason: str

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.action}: {self.reason}"


@dataclass
class Step:
    index: int
    action: str
    operation: str
    arguments: dict[str, Any]
    result: dict[str, Any] = field(default_factory=dict)
    verified: bool | None = None
    note: str = ""
    delivery: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        row = {"index": self.index, "action": self.action, "operation": self.operation,
               "arguments": self.arguments, "result": self.result,
               "verified": self.verified, "note": self.note}
        if self.delivery is not None:
            row["delivery"] = self.delivery
        return row


def normalise(action: Any, *, window: vision_grounding.Region) -> dict[str, Any]:
    """Turn one model proposal into one executor instruction, or refuse it."""
    if not isinstance(action, dict):
        raise PolicyRefused("an action must be an object")
    name = str(action.get("name", "")).strip().lower()
    if not name:
        raise PolicyRefused("an action needs a name")
    if name in FORBIDDEN or any(word in name for word in FORBIDDEN):
        raise PolicyRefused(f"{name}: shell actions are never executed, on any host")
    if name in CONTROL:
        return {"control": CONTROL[name], "action": name}
    if name in UNSUPPORTED:
        raise UnsupportedAction(name, UNSUPPORTED[name])
    if name not in SUPPORTED:
        raise UnsupportedAction(name, "not in the AEP operation vocabulary")
    operation = SUPPORTED[name]
    if operation not in desktop_providers.OPERATIONS:
        # The two lists drifting apart would silently widen what a model may do.
        raise PolicyRefused(f"{operation} is not a registered desktop operation")
    arguments: dict[str, Any] = {}
    if name == "click":
        x, y = action.get("x"), action.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            raise PolicyRefused("click needs numeric x and y")
        if not (0 <= x <= COORDINATE_SCALE and 0 <= y <= COORDINATE_SCALE):
            raise PolicyRefused(f"click coordinates must be within [0, {COORDINATE_SCALE}]")
        arguments = {"x": round(float(x) * window.width / COORDINATE_SCALE),
                     "y": round(float(y) * window.height / COORDINATE_SCALE)}
        if not window.contains(arguments["x"], arguments["y"]):
            raise PolicyRefused("click lands outside the window")
    elif name == "type":
        text = action.get("text")
        if not isinstance(text, str) or not text.strip():
            raise PolicyRefused("type needs non-empty text")
        arguments = {"text": text}
    elif name == "keypress":
        keys = action.get("keys") or action.get("key")
        if not isinstance(keys, str) or not keys.strip():
            raise PolicyRefused("keypress needs keys")
        arguments = {"keys": keys}
    elif name == "wait":
        seconds = action.get("seconds", 0.5)
        if not isinstance(seconds, (int, float)) or seconds < 0 or seconds > 30:
            raise PolicyRefused("wait must be between 0 and 30 seconds")
        arguments = {"seconds": float(seconds)}
    return {"operation": operation, "arguments": arguments, "action": name}


def confirmation_block(step: Step, decision: dict[str, Any], *, task: str = "",
                       window: str = "") -> dict[str, Any]:
    """Describe a step that stopped for a person; the input text is not echoed."""
    prompt = decision.get("prompt") or {}
    return {
        "schema": CONFIRMATION_BLOCK_SCHEMA,
        "kind": "NEEDS_CONFIRMATION",
        "state": "SUSPENDED_AWAITING_HUMAN",
        "step_index": step.index,
        "operation": step.operation,
        "reason": str(decision.get("reason") or ""),
        "rule": str(decision.get("rule") or ""),
        "floor": bool(decision.get("floor")),
        "policy": str(decision.get("policy") or ""),
        "question": str(prompt.get("question") or ""),
        "allow_label": str(prompt.get("allow_label") or ""),
        "task": str(task or ""),
        "window": str(window or ""),
        "note": "no input was sent; a person must approve before this step can run",
    }


def suspend_confirmation(coord_root: str | os.PathLike, block: dict[str, Any], *,
                         task: str = "", now: str | None = None) -> dict[str, Any]:
    """Suspend the task and post a blocking notice to the shared feed.

    Writes an approval request under ``approvals/`` (status ``AWAITING_HUMAN``),
    marks ``task_states/<task>.json`` as ``blocked`` with ``human_required``
    when a task is named, and appends one announcement to the shared journal so
    every agent sees the block.  Nothing is approved, sent or bypassed.
    """
    root = Path(coord_root)
    moment = now or datetime.now(timezone.utc).isoformat()
    approval_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8]
    task_name = str(task or block.get("task") or "").strip().upper()
    record = {
        "schema": APPROVAL_SCHEMA,
        "approval_id": approval_id,
        "status": "AWAITING_HUMAN",
        "created_at": moment,
        "task": task_name,
        "step_index": block.get("step_index"),
        "operation": block.get("operation", ""),
        "reason": block.get("reason", ""),
        "rule": block.get("rule", ""),
        "floor": bool(block.get("floor")),
        "question": block.get("question", ""),
        "allow_label": block.get("allow_label", ""),
        "note": "task suspended; no input was sent; approval is never automatic",
    }
    approval_path = root / APPROVAL_DIR / f"{approval_id}.json"
    approval_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = approval_path.with_name(approval_path.name + "." + uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, approval_path)
    finally:
        temporary.unlink(missing_ok=True)

    from . import state_store

    task_state_updated = False
    if task_name and re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{0,63}", task_name):
        def _mutate(existing: Any) -> dict[str, Any]:
            state = existing if isinstance(existing, dict) else {}
            owner = str(state.get("owner") or "")
            if not owner:
                try:
                    claim = json.loads((root / "claims" / task_name / "owner.json").read_text(encoding="utf-8"))
                    if isinstance(claim, dict):
                        owner = str(claim.get("agent") or "")
                except (OSError, ValueError):
                    owner = ""
            return {
                **state,
                "task": task_name,
                "owner": owner,
                "phase": "blocked",
                "at": moment,
                "goal": str(state.get("goal") or task_name),
                "evidence": list(state.get("evidence") or []),
                "blocked_reason": f"NEEDS_CONFIRMATION:{block.get('reason', '')}",
                "next_action": str(block.get("question") or "await human confirmation"),
                "wake_phrase": str(state.get("wake_phrase") or (f"@wake {owner}" if owner else "")),
                "human_required": True,
                "stale_after_hours": state.get("stale_after_hours", 12),
            }

        state_store.update_task_state(root, task_name, _mutate)
        task_state_updated = True

    text = (
        f"[policy-executor] 阻断通知：等待人工审批。{record['question'] or '确认这一步?'} "
        f"(reason={record['reason']}, step={record['step_index']}, task={task_name or '-'})。"
        "任务已挂起，未发送任何输入；严禁绕过确认。"
    )
    event = conversation_journal.append_event(
        root, room=shared_feed.SHARED_ROOM, actor="system", source="system",
        kind="message", text=text,
        raw_hook={"origin": "policy-executor", "approval_id": approval_id,
                  "reason": record["reason"], "task": task_name,
                  "step_index": record["step_index"]},
    )
    return {
        "schema": APPROVAL_SCHEMA,
        "approval_id": approval_id,
        "status": "AWAITING_HUMAN",
        "approval_file": str(approval_path),
        "task_state_updated": task_state_updated,
        "feed_event_id": event["id"],
    }


class PolicyExecutor:
    """Drive a policy against one window, under AEP's rules.

    ``execute`` is injected: in production it is the MCP binding for the
    operation, in tests it is a recorder.  ``verify`` is injected too, and its
    absence is not permission to continue -- an unverified step ends the run
    either way, because "no verifier" cannot mean "assume it worked".
    """

    def __init__(self, execute: Callable[[str, dict], dict], *, window: vision_grounding.Region,
                 verify: Callable[[Step], bool] | None = None, max_steps: int = 15,
                 allowed: set[str] | None = None, safety_policy: str | None = None,
                 platform: str | None = None, focus_window: str = "",
                 managed: bool = False,
                 on_confirmation: Callable[[dict[str, Any]], Any] | None = None,
                 probe: Callable[[], dict[str, Any]] | None = None,
                 delivery_marker: str = "",
                 approval_root: str | os.PathLike | None = None,
                 approval_id: str = "",
                 actor_role: str = "",
                 single_writer_mode: bool | None = None,
                 coord_root: str | os.PathLike | None = None,
                 fence: Any = None):
        if max_steps < 1:
            raise ValueError("max_steps must be positive")
        if safety_policy is None and managed:
            # Managed delivery never runs ungated: ``smart`` is the recommended
            # policy and every type/keys step must pass the safety gate first.
            safety_policy = RECOMMENDED_SAFETY_POLICY
        if safety_policy is not None and safety_policy not in safety_gate.ASK_POLICIES:
            raise ValueError(f"unknown safety policy {safety_policy!r}")
        self.execute = execute
        self.window = window
        self.verify = verify
        self.max_steps = max_steps
        self.allowed = set(allowed) if allowed is not None else set(desktop_providers.OPERATIONS)
        self.safety_policy = safety_policy
        self.platform = platform
        self.focus_window = focus_window
        self.managed = bool(managed)
        self.on_confirmation = on_confirmation
        self.probe = probe
        self.delivery_marker = str(delivery_marker or "")
        self.approval_root = Path(approval_root) if approval_root is not None else None
        self.approval_id = str(approval_id or "")
        self.actor_role = str(actor_role or "")
        self.single_writer_mode = single_writer_mode
        self.coord_root = coord_root
        self.fence = fence
        self.confirmation: dict[str, Any] | None = None
        self.approval_consumption: dict[str, Any] | None = None
        self.steps: list[Step] = []

    def _observe(self) -> dict[str, Any] | None:
        if self.probe is None:
            return None
        try:
            value = self.probe()
        except Exception:  # noqa: BLE001 - a failed observation is unknown
            return None
        return value if isinstance(value, dict) else None

    def _marker_for(self, operation: str, arguments: dict[str, Any]) -> str:
        if operation == "type":
            return str(arguments.get("text") or "")
        if operation == "keys":
            return self.delivery_marker
        return ""

    def _notify_confirmation(self, block: dict[str, Any]) -> Any:
        if self.on_confirmation is None:
            return None
        try:
            result = self.on_confirmation(block)
        except Exception as exc:  # noqa: BLE001 - suspension failure must not un-stop the run
            block["suspension_error"] = type(exc).__name__
            return None
        if isinstance(result, dict):
            block["suspension"] = result
        return result

    def run(self, policy: Any, *, task: str = "") -> dict[str, Any]:
        self.steps = []
        self.confirmation = None
        self.approval_consumption = None
        stopped = "step-budget-exhausted"
        for index in range(self.max_steps):
            proposal = policy.next_action({"task": task, "steps": [s.as_dict() for s in self.steps],
                                           "window": self.window.as_dict()})
            if proposal is None:
                stopped = "policy-finished"
                break
            try:
                instruction = normalise(proposal, window=self.window)
            except UnsupportedAction as exc:
                stopped = f"UNSUPPORTED_ACTION:{exc.action}"
                self.steps.append(Step(index=index, action=str(proposal.get("name", "")),
                                       operation="", arguments={}, note=str(exc)))
                break
            except PolicyRefused as exc:
                stopped = f"REFUSED:{exc}"
                self.steps.append(Step(index=index, action=str(proposal.get("name", "")),
                                       operation="", arguments={}, note=str(exc)))
                break
            if "control" in instruction:
                stopped = instruction["control"]
                break
            operation = instruction["operation"]
            if operation not in self.allowed:
                stopped = f"OPERATION_NOT_ALLOWED:{operation}"
                self.steps.append(Step(index=index, action=instruction["action"],
                                       operation=operation, arguments=instruction["arguments"],
                                       note="not in the executor allowlist"))
                break
            step = Step(index=index, action=instruction["action"], operation=operation,
                        arguments=instruction["arguments"])
            if self.actor_role:
                mode = role_write_guard.single_writer_enabled(
                    self.coord_root, override=self.single_writer_mode)
                guard = role_write_guard.check_role_write(
                    self.actor_role, operation, single_writer_mode=mode,
                    arguments=instruction["arguments"], fence=self.fence)
                if not guard["allowed"]:
                    step.note = f"role guard denied: {guard['diagnostic_code']} ({guard['reason']})"
                    step.verified = False
                    stopped = f"{guard['diagnostic_code']}:{guard['reason']}"
                    self.steps.append(step)
                    break
            if self.safety_policy is not None:
                decision = safety_gate.evaluate_plan_step(
                    operation, instruction["arguments"], policy=self.safety_policy,
                    platform=self.platform, window=self.focus_window)
                if decision is not None and decision["action"] != safety_gate.ALLOW:
                    if decision["action"] == safety_gate.DENY:
                        step.note = f"safety gate denied: {decision['reason']}"
                        stopped = f"SAFETY_DENY:{decision['reason']}"
                        self.steps.append(step)
                        break
                    approved = False
                    approval_error = ""
                    if self.approval_root is not None and self.approval_id:
                        try:
                            # One-time token: same task/step/operation/rule,
                            # consumed once.  A replay raises and falls back
                            # to a normal confirmation stop.
                            self.approval_consumption = approvals.consume_token(
                                self.approval_root, self.approval_id, task=task,
                                step_index=step.index, operation=operation,
                                rule=str(decision.get("rule") or ""),
                                actor="policy-executor")
                            approved = True
                        except approvals.ApprovalError as exc:
                            approval_error = str(exc)
                    if approved:
                        step.note = (f"safety gate confirmed and approved once: "
                                     f"{decision['reason']} (approval={self.approval_id})")
                    else:
                        step.note = (f"safety gate needs confirmation: {decision['reason']} "
                                     f"({decision['prompt']['question']})")
                        stopped = f"NEEDS_CONFIRMATION:{decision['reason']}"
                        block = confirmation_block(step, decision, task=task,
                                                   window=self.focus_window)
                        if approval_error:
                            block["approval_error"] = approval_error
                        self._notify_confirmation(block)
                        self.confirmation = block
                        self.steps.append(step)
                        break
            before = self._observe() if self.probe is not None else None
            try:
                step.result = self.execute(operation, instruction["arguments"]) or {}
            except Exception as exc:  # noqa: BLE001 - a driver failure is a step failure
                step.note = f"driver failed: {type(exc).__name__}"
                step.verified = False
                if self.probe is not None:
                    step.delivery = physical_delivery.build_receipt(
                        action=operation, dispatched=False, error=type(exc).__name__,
                        before=before, after=None,
                        marker=self._marker_for(operation, instruction["arguments"]))
                self.steps.append(step)
                stopped = "DRIVER_FAILED"
                break
            if self.probe is not None:
                after = self._observe()
                step.delivery = physical_delivery.build_receipt(
                    action=operation, dispatched=True, before=before, after=after,
                    marker=self._marker_for(operation, instruction["arguments"]))
            step.verified = bool(self.verify(step)) if self.verify else None
            self.steps.append(step)
            if self.verify is not None and not step.verified:
                stopped = "step-not-verified"
                break
        return {"state": "STOPPED" if stopped != "policy-finished" else "COMPLETED",
                "stopped_because": stopped, "steps": [s.as_dict() for s in self.steps],
                "confirmation": self.confirmation,
                "approval_consumed": self.approval_consumption,
                "note": "the executor never decides that a step worked; the evidence ladder does"}


class ScriptedPolicy:
    """A policy that replays a fixed plan, for tests and for recorded traces."""

    def __init__(self, plan: list[dict[str, Any]]):
        self.plan = list(plan)
        self.seen = 0

    def next_action(self, state: dict[str, Any]) -> dict[str, Any] | None:
        if self.seen >= len(self.plan):
            return None
        action = self.plan[self.seen]
        self.seen += 1
        return action
