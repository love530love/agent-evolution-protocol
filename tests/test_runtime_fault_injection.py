"""Fault injection matrix for the runtime slice (slice 0 D11-D14).

Each test reproduces one row of the design table in
``docs/coordination/RUNTIME_SLICE0_20261218.zh-CN.md`` §5 and asserts that the
ledger can explain what happened afterwards:

* killed executor -> other vendor takes over, old attempt kept and fenced;
* quota exhausted -> other agent, no replay of a committed message;
* late write from a fenced executor -> refused, state unchanged;
* lost index -> replay from events.jsonl gives identical state;
* duplicate delivery with the same idem_key -> takes effect once.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_evolution_protocol.runtime.do_runner import run_task
from agent_evolution_protocol.runtime.ledger import FencedError, IdempotencyConflict, Ledger
from test_runtime_do import ACCEPTANCE, CRITERIA, GOAL, GOOD_REPLY, FakeAdapter, _events, _factory


def _run(workspace: Path, adapters: dict, **overrides) -> dict:
    kwargs = dict(
        goal=GOAL,
        acceptance=ACCEPTANCE,
        agents=list(adapters),
        budget="5m",
        criteria=list(CRITERIA),
        actor="workbuddyai",
        attempt_timeout=60.0,
        adapter_factory=_factory(adapters),
    )
    kwargs.update(overrides)
    return run_task(workspace, **kwargs)


def test_killed_executor_is_replaced_and_old_attempt_is_kept(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "UNKNOWN", "text": "", "error": "process killed (exit 1)"}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})

    assert summary["state"] == "verified"
    assert [a["agent"] for a in summary["attempts"]] == ["qodercli", "copilot"]
    assert [a["outcome"] for a in summary["attempts"]] == ["unknown", "succeeded"]
    # every attempt opened a fresh session: the unknown session is never re-sent
    assert qoder.resume_calls[0]["session_id"] is None
    assert copilot.resume_calls[0]["session_id"] is None
    assert qoder.sessions.keys().isdisjoint(copilot.resume_calls[0].get("session_id") or "")

    events = _events(tmp_path)
    delivered = [e["data"] for e in events if e["type"] == "message.delivered"]
    assert [d["receipt"] for d in delivered] == ["UNKNOWN", "VISIBLE"]
    assert len({e["data"]["message_id"] for e in events if e["type"] == "message.queued"}) == 2

    with Ledger(tmp_path) as ledger:
        projection = ledger.snapshot()
        attempts = sorted(projection["attempts"].values(), key=lambda a: a["fencing_token"])
        assert [a["outcome"] for a in attempts] == ["unknown", "succeeded"]
        assert attempts[0]["fenced"] is True
        assert attempts[1]["fenced"] is False
        # the old attempt is kept in the log, not overwritten
        assert attempts[0]["id"] == summary["attempts"][0]["attempt_id"]
        assert attempts[0]["detail"] and "killed" in attempts[0]["detail"]
        assert projection["tasks"][summary["task_id"]]["state"] == "verified"


def test_quota_exhausted_takeover_does_not_replay_committed_message(tmp_path):
    qoder = FakeAdapter(
        "qodercli", replies=[{"receipt": "FAILED", "text": "", "error": "quota exhausted: 429 too many requests"}]
    )
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})

    assert summary["state"] == "verified"
    assert [a["outcome"] for a in summary["attempts"]] == ["failed", "succeeded"]
    events = _events(tmp_path)
    assert any(e["type"] == "quota.signal" and e["data"]["agent"] == "qodercli" for e in events)

    queued = {e["data"]["message_id"]: e["data"] for e in events if e["type"] == "message.queued"}
    delivered = [e["data"]["message_id"] for e in events if e["type"] == "message.delivered"]
    assert len(queued) == 2 and len(delivered) == 2
    assert len(set(delivered)) == 2  # no message id delivered twice
    assert len(set(queued)) == 2
    # attempt 2 uses a different agent and a fresh session, never the old one
    assert copilot.resume_calls[0]["session_id"] is None
    old_session = summary["attempts"][0]["session_id"]
    assert old_session and old_session != copilot.resume_calls[0].get("session_id")
    assert "接管说明" in copilot.resume_calls[0]["prompt"]

    with Ledger(tmp_path) as ledger:
        projection = ledger.snapshot()
        assert projection["quota"]["qodercli"]["state"] == "exhausted"
        receipts = sorted(m["receipt"] for m in projection["messages"].values())
        assert receipts == ["FAILED", "VISIBLE"]


def test_late_write_from_fenced_executor_is_refused_and_state_unchanged(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": "只有一行结论"}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})
    assert summary["state"] == "verified"
    first_attempt = summary["attempts"][0]["attempt_id"]
    second_attempt = summary["attempts"][1]["attempt_id"]

    with Ledger(tmp_path) as ledger:
        before = ledger.snapshot()
        with pytest.raises(FencedError):
            ledger.append(
                "attempt.ended",
                actor="old-executor",
                idem_key="late:attempt-ended",
                data={"attempt_id": first_attempt, "outcome": "succeeded", "fencing_token": 1},
            )
        with pytest.raises(FencedError):
            ledger.append(
                "attempt.ended",
                actor="old-executor",
                idem_key="late:attempt-ended-no-token",
                data={"attempt_id": first_attempt, "outcome": "succeeded"},
            )
        with pytest.raises(FencedError):
            ledger.append(
                "evidence.recorded",
                actor="old-executor",
                idem_key="late:evidence",
                data={
                    "evidence_id": "late-evidence",
                    "attempt_id": first_attempt,
                    "kind": "cli.reply",
                    "sha256": "0" * 64,
                    "producer": "qodercli",
                    "verdict": "VERIFIED",
                },
            )
        # the current token still works, proving the fence is token-specific
        ledger.append(
            "evidence.recorded",
            actor="workbuddyai",
            idem_key="current:evidence",
            data={
                "evidence_id": "current-evidence",
                "attempt_id": second_attempt,
                "kind": "cli.reply",
                "sha256": "1" * 64,
                "producer": "copilot",
                "verdict": "AGENT_ACK",
            },
        )
        after = ledger.snapshot()

    assert after["tasks"][summary["task_id"]]["state"] == "verified"
    assert after["attempts"][first_attempt]["outcome"] == "failed"  # unchanged by the refused write
    assert "late-evidence" not in after["evidence"]
    assert after["last_seq"] == before["last_seq"] + 1
    assert after["diagnostics"] == before["diagnostics"] == []


def test_index_loss_replays_to_identical_state(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": "只有一行"}])
    copilot = FakeAdapter("copilot", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder, "copilot": copilot})
    assert summary["state"] == "verified"

    with Ledger(tmp_path) as ledger:
        before = ledger.snapshot()
        index = ledger.index_path
        events_count = len(_events(tmp_path))
    assert index.exists()
    index.unlink()
    for suffix in ("-wal", "-shm", "-journal"):
        leftover = Path(str(index) + suffix)
        if leftover.exists():
            leftover.unlink()

    with Ledger(tmp_path) as ledger:
        after = ledger.snapshot()
        assert after == before
        assert ledger.index_matches_log() is True
        assert ledger.replay_from_log() == after
        assert ledger.diagnostics() == []
    assert len(_events(tmp_path)) == events_count


def test_duplicate_delivery_with_same_idem_key_takes_effect_once(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    summary = _run(tmp_path, {"qodercli": qoder})
    assert summary["state"] == "verified"

    events = _events(tmp_path)
    created = events[0]
    count_before = len(events)
    with Ledger(tmp_path) as ledger:
        before = ledger.snapshot()
        duplicate = ledger.append(
            "task.created",
            actor=created["actor"],
            idem_key=created["idem_key"],
            data=created["data"],
        )
        assert duplicate.duplicate is True
        assert duplicate.event["id"] == created["id"]
        with pytest.raises(IdempotencyConflict):
            ledger.append(
                "task.created",
                actor=created["actor"],
                idem_key=created["idem_key"],
                data={**created["data"], "goal": "a different goal"},
            )
        after = ledger.snapshot()
    assert after == before
    assert len(_events(tmp_path)) == count_before


def test_truncated_tail_line_does_not_block_the_next_task(tmp_path):
    qoder = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    first = _run(tmp_path, {"qodercli": qoder})
    assert first["state"] == "verified"

    log = tmp_path / "runtime" / "events.jsonl"
    with log.open("a", encoding="utf-8") as handle:
        handle.write('{"v":1,"id":"evt_')  # torn write, no trailing newline

    second_adapter = FakeAdapter("qodercli", replies=[{"receipt": "VISIBLE", "text": GOOD_REPLY}])
    second = _run(tmp_path, {"qodercli": second_adapter}, task_id="T-AFTER-TORN")
    assert second["state"] == "verified"
    assert second["diagnostics"], "the torn line must be reported, not hidden"
    assert any(item["code"] in ("TRUNCATED_LINE", "INVALID_JSON") for item in second["diagnostics"])
    with Ledger(tmp_path) as ledger:
        projection = ledger.snapshot()
        assert projection["tasks"][first["task_id"]]["state"] == "verified"
        assert projection["tasks"]["T-AFTER-TORN"]["state"] == "verified"
