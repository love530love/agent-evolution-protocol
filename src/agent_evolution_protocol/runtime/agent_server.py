"""``aep coord-live serve``: keep one agent online and answering in seconds.

The mailbox has no listener.  A message sits until the receiver happens to
start a task; a question asked while someone is working waits for the next
task, which may never come (measured 2026-12-18: median acknowledgement latency
13.7 days).  This module is the listener: a resident loop that

1. writes a presence heartbeat (``live/presence/<agent>.json``) every
   ``heartbeat_interval`` seconds so ``coord-live who`` and ``coord-live ask``
   can see that someone is actually listening;
2. long-polls the live event log for ``message`` events addressed to its agent;
3. answers each message by resuming a CLI adapter (fresh or sticky session),
   writing the reply as a real mailbox letter to the sender, publishing a
   ``reply`` event (matched by ``in_reply_to``), recording the read receipt for
   the inbound letter (``acks/<agent>/<id>.json``, ``via="coord-live serve"``),
   and appending one metrics row (transport / agent / total latency, receipt);
4. exits after ``idle_timeout`` seconds without a message or after
   ``max_messages``, and always clears its presence.

It never answers its own messages and never answers a ``reply`` event, so two
serving agents cannot ping-pong forever.  A failed adapter call is reported as
a ``reply`` event with ``receipt=FAILED`` (no fabricated text) and still ACKed
as "read, could not answer".
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

from ..coordination import inbox_gate, live_channel


def build_message_prompt(event: dict) -> str:
    """The prompt a serving agent receives for one live message."""
    sender = event.get("sender", "")
    topic = event.get("topic", "")
    message_id = event.get("message_id", "")
    text = str(event.get("text") or "")
    return (
        f"【即时消息】来自 {sender}（主题 {topic}，消息id {message_id}）\n"
        f"{text}\n\n"
        f"请直接回复这条消息：你的回复会作为回信发回给 {sender}，并记录为该消息的回执。"
    )


class _Heartbeat(threading.Thread):
    """Refreshes presence while the main loop may be blocked in an adapter call."""

    def __init__(self, root: Path, agent: str, adapter: str, *, interval: float, ttl_s: float):
        super().__init__(daemon=True, name=f"aep-live-heartbeat-{agent}")
        self._root = root
        self._agent = agent
        self._adapter = adapter
        self._interval = max(0.02, float(interval))
        self._ttl_s = max(float(ttl_s), self._interval * 2)
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                live_channel.heartbeat(self._root, self._agent, state="serving",
                                       adapter=self._adapter, ttl_s=self._ttl_s)
            except OSError:
                pass
            self._stop_event.wait(self._interval)

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=2.0)


def _handle_event(
    root: Path,
    who: str,
    adapter,
    event: dict,
    *,
    workspace: Path,
    session_id: str | None,
    message_timeout: float,
) -> tuple[dict, str | None]:
    """Answer one inbound ``message`` event; returns ``(row, next_session_id)``."""
    started = time.monotonic()
    message_id = str(event.get("message_id") or "")
    sender = str(event.get("sender") or "")
    topic = str(event.get("topic") or "")
    prompt = build_message_prompt(event)
    call_started = time.monotonic()
    try:
        result = adapter.resume(session_id, prompt, cwd=workspace, timeout=message_timeout)
        if not isinstance(result, dict):
            result = {"receipt": "FAILED", "text": "", "error": "adapter returned no dict"}
    except Exception as exc:  # an adapter crash must still be reported to the sender
        result = {"receipt": "FAILED", "text": "", "error": f"adapter raised {type(exc).__name__}: {exc}"}
    agent_latency = round(time.monotonic() - call_started, 3)
    receipt = str(result.get("receipt") or "UNKNOWN")
    text = str(result.get("text") or "")
    error = str(result.get("error") or "")
    new_session = result.get("session_id") if isinstance(result.get("session_id"), str) else None
    reply_message_id = ""
    if receipt == "VISIBLE" and text.strip():
        reply_message = live_channel.write_message(
            root, sender=who, receiver=sender, topic=topic, kind="result",
            text=text, in_reply_to=message_id)
        reply_message_id = reply_message["id"]
    sent_epoch = event.get("sent_epoch")
    transport_latency = None
    if isinstance(sent_epoch, (int, float)):
        transport_latency = round(max(0.0, call_started - float(sent_epoch)), 3)
    live_channel.publish(
        root, kind="reply", sender=who, to=sender, topic=topic,
        text=text if receipt == "VISIBLE" else "",
        message_id=reply_message_id or None, in_reply_to=message_id or None,
        receipt=receipt, error=error or None,
        sent_at=str(event.get("sent_at") or ""), sent_epoch=sent_epoch,
    )
    acked = False
    if message_id and inbox_gate.is_stamp_id(message_id):
        ack = inbox_gate.record_ack(
            root, who, message_id, via="coord-live serve",
            disposition=(f"reply {receipt}" + (f": {error[:80]}" if error else "")),
            topic=topic)
        acked = bool(ack.get("written"))
    total = round(time.monotonic() - started, 3)
    live_channel.record_metric(root, {
        "agent": who,
        "adapter": str(getattr(adapter, "name", "") or ""),
        "in_reply_to": message_id,
        "reply_message_id": reply_message_id,
        "sender": sender,
        "topic": topic,
        "receipt": receipt,
        "transport_latency_s": transport_latency,
        "agent_latency_s": agent_latency,
        "total_s": total,
        "reply_chars": len(text) if receipt == "VISIBLE" else 0,
        "error": error,
    })
    row = {
        "message_id": message_id,
        "sender": sender,
        "reply_message_id": reply_message_id or None,
        "receipt": receipt,
        "transport_latency_s": transport_latency,
        "agent_latency_s": agent_latency,
        "total_s": total,
        "acked": acked,
        "error": error,
    }
    return row, (new_session if receipt == "VISIBLE" else None)


def serve(
    root: str | Path,
    *,
    agent: str,
    adapter_name: str,
    workspace: str | Path | None = None,
    adapter_factory: Callable[..., object] | None = None,
    session_policy: str = "fresh",
    idle_timeout: float = 120.0,
    max_messages: int | None = None,
    message_timeout: float = 180.0,
    heartbeat_interval: float = 2.0,
    ttl_s: float = live_channel.DEFAULT_TTL_S,
    poll_interval: float = live_channel.DEFAULT_POLL_INTERVAL,
    after_seq: int | None = None,
) -> dict:
    """Run the serving loop until ``idle_timeout`` or ``max_messages``.

    Returns a JSON-serialisable summary.  Raises ``ValueError`` on bad input
    before any adapter is created.
    """
    root_path = Path(root)
    if not inbox_gate.has_layout(root_path):
        raise ValueError(f"{root_path} is not a coordination root: no messages/ or sessions/ directory")
    who = inbox_gate.normalize_agent(agent)
    if session_policy not in ("fresh", "sticky"):
        raise ValueError("session_policy must be 'fresh' or 'sticky'")
    if float(idle_timeout) <= 0:
        raise ValueError("idle_timeout must be > 0")
    if max_messages is not None and int(max_messages) <= 0:
        raise ValueError("max_messages must be > 0")
    if adapter_factory is None:
        from ..adapters import get_adapter as adapter_factory
    adapter = adapter_factory(adapter_name)
    workspace_path = Path(workspace).resolve() if workspace else Path.cwd()

    cursor = live_channel.last_seq(root_path) if after_seq is None else int(after_seq)
    processed = 0
    handled: list[dict] = []
    session_id: str | None = None
    exit_reason = "idle"
    last_activity = time.monotonic()

    live_channel.heartbeat(root_path, who, state="serving", adapter=adapter_name,
                           ttl_s=max(float(ttl_s), float(heartbeat_interval) * 2))
    beat = _Heartbeat(root_path, who, adapter_name, interval=heartbeat_interval, ttl_s=ttl_s)
    beat.start()
    try:
        while True:
            if max_messages is not None and processed >= int(max_messages):
                exit_reason = "max_messages"
                break
            idle_left = float(idle_timeout) - (time.monotonic() - last_activity)
            if idle_left <= 0:
                exit_reason = "idle"
                break
            slice_timeout = max(0.0, min(float(heartbeat_interval), idle_left, 1.0))
            result = live_channel.wait(
                root_path, who, after_seq=cursor, timeout=slice_timeout,
                poll_interval=poll_interval, kinds=("message",))
            cursor = int(result["next"])
            for event in result["events"]:
                sender = str(event.get("sender") or "")
                if sender == who:
                    continue
                try:
                    inbox_gate.normalize_agent(sender)
                except ValueError:
                    continue  # broadcast or system sender: no mailbox to reply to
                if session_policy != "sticky":
                    session_id = None
                row, new_session = _handle_event(
                    root_path, who, adapter, event, workspace=workspace_path,
                    session_id=session_id, message_timeout=message_timeout)
                if session_policy == "sticky":
                    session_id = new_session
                handled.append(row)
                processed += 1
                last_activity = time.monotonic()
                if max_messages is not None and processed >= int(max_messages):
                    exit_reason = "max_messages"
                    break
            if exit_reason == "max_messages":
                break
    finally:
        beat.stop()
        try:
            live_channel.clear_presence(root_path, who)
        except OSError:
            pass

    return {
        "schema": live_channel.SCHEMA,
        "action": "serve",
        "agent": who,
        "adapter": adapter_name,
        "session_policy": session_policy,
        "processed": processed,
        "exit_reason": exit_reason,
        "final_seq": cursor,
        "messages": handled,
    }
