"""Slice 0 runtime ledger tests.

Covers the D1-D3 exit criteria from ``RUNTIME_SLICE0_20261218.zh-CN.md``:

* deleting the sqlite index and replaying ``events.jsonl`` yields the same state;
* a duplicate ``idem_key`` takes effect exactly once;
* a corrupt log is diagnosable without losing the valid prefix.

Plus the state machines the slice depends on: task transitions, attempt
fencing, lease fencing, evidence verdict monotonicity, receipt downgrade rules.
"""
from __future__ import annotations

import json
import multiprocessing
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_evolution_protocol.runtime.ledger import (
    EVENT_TYPES,
    FencedError,
    IdempotencyConflict,
    InvariantError,
    Ledger,
    SchemaError,
    TransitionError,
    auto_retry_allowed,
    new_ulid,
    validate_envelope,
)

ACTOR = "workbuddyai"
SHA_A = "a" * 64
SHA_B = "b" * 64


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _envelope(event_type, data, *, actor=ACTOR, idem_key="probe", ts=None, extra=None):
    envelope = {
        "v": 1,
        "id": "evt_" + new_ulid(),
        "ts": ts or _now(),
        "type": event_type,
        "actor": actor,
        "idem_key": idem_key,
        "data": data,
    }
    if extra:
        envelope.update(extra)
    return envelope


def _seed_task(ledger: Ledger, task_id: str = "T1") -> None:
    ledger.append(
        "task.created",
        actor=ACTOR,
        idem_key=f"task:{task_id}:created",
        data={
            "task_id": task_id,
            "goal": "review one file and return three findings",
            "acceptance": "three findings, each backed by a line reference",
            "budget": {"wall_clock_s": 1200},
        },
    )


def _seed_attempt(ledger: Ledger, task_id: str = "T1", attempt_id: str = "A1", *, token: int = 1) -> None:
    ledger.append(
        "attempt.started",
        actor=ACTOR,
        idem_key=f"attempt:{attempt_id}:started",
        data={
            "attempt_id": attempt_id,
            "task_id": task_id,
            "agent": "qodercli",
            "transport": "cli",
            "session_id": None,
            "fencing_token": token,
        },
    )


# ---------------------------------------------------------------------------
# ULID and schema
# ---------------------------------------------------------------------------


def test_new_ulid_is_sortable_and_well_formed():
    ids = [new_ulid() for _ in range(200)]
    assert len(set(ids)) == 200
    assert all(len(item) == 26 for item in ids)
    assert ids == sorted(ids)
    assert all(item[0] in "01234567" for item in ids)  # 48-bit time in 10 base32 chars


def test_golden_envelope_validates_clean():
    envelope = _envelope("quota.signal", {"agent": "qodercli", "state": "ok"})
    assert validate_envelope(envelope) == []


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda env: env.update({"v": 2}), "unsupported event version"),
        (lambda env: env.update({"v": True}), "v: must be the integer 1"),
        (lambda env: env.update({"id": "evt_short"}), "id: must look like"),
        (lambda env: env.update({"ts": "2026-12-18T10:00:00"}), "must include a UTC offset"),
        (lambda env: env.update({"ts": "not-a-time"}), "ISO-8601"),
        (lambda env: env.update({"type": "task.exploded"}), "type: must be one of"),
        (lambda env: env.update({"actor": "  "}), "actor: must be a non-empty string"),
        (lambda env: env.update({"idem_key": ""}), "idem_key: must be a non-empty string"),
        (lambda env: env.update({"extra": 1}), "extra: unexpected field"),
        (lambda env: env["data"].update({"mystery": 1}), "data.mystery: unexpected field"),
    ],
)
def test_envelope_schema_rejects_bad_fields(mutate, expected):
    envelope = _envelope("quota.signal", {"agent": "qodercli", "state": "ok"})
    mutate(envelope)
    errors = validate_envelope(envelope)
    assert any(expected in item for item in errors), errors


def test_data_schema_rejects_bad_typed_fields():
    bad_sha = _envelope(
        "evidence.recorded",
        {
            "evidence_id": "E1",
            "attempt_id": "A1",
            "kind": "file-review",
            "sha256": "abc",
            "producer": ACTOR,
            "verdict": "UNVERIFIED",
        },
    )
    assert any("data.sha256" in item for item in validate_envelope(bad_sha))

    bad_verdict = _envelope(
        "evidence.recorded",
        {
            "evidence_id": "E1",
            "attempt_id": "A1",
            "kind": "file-review",
            "sha256": SHA_A,
            "producer": ACTOR,
            "verdict": "MAYBE",
        },
    )
    assert any("data.verdict" in item for item in validate_envelope(bad_verdict))

    bad_budget = _envelope(
        "task.created",
        {"task_id": "T1", "goal": "g", "acceptance": "a", "budget": {"wall_clock_s": 0}},
    )
    assert any("data.budget" in item for item in validate_envelope(bad_budget))


def test_append_refuses_schema_error_without_touching_the_log(tmp_path):
    with Ledger(tmp_path) as ledger:
        with pytest.raises(SchemaError):
            ledger.append(
                "task.created",
                actor=ACTOR,
                idem_key="task:T1:created",
                data={
                    "task_id": "T1",
                    "goal": "g",
                    "acceptance": "a",
                    "budget": {},
                    "unexpected": True,
                },
            )
        assert not ledger.events_path.exists()
        assert ledger.events() == []


# ---------------------------------------------------------------------------
# Append, projection, full lifecycle
# ---------------------------------------------------------------------------


def test_full_lifecycle_projects_into_four_entities(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        ledger.append(
            "task.state",
            actor=ACTOR,
            idem_key="task:T1:ready",
            data={"task_id": "T1", "state": "ready"},
        )
        ledger.append(
            "task.state",
            actor=ACTOR,
            idem_key="task:T1:dispatched",
            data={"task_id": "T1", "state": "dispatched", "attempt_id": "A1"},
        )
        _seed_attempt(ledger)
        ledger.append(
            "message.queued",
            actor=ACTOR,
            idem_key="msg:M1:queued",
            data={
                "message_id": "M1",
                "task_id": "T1",
                "attempt_id": "A1",
                "agent": "qodercli",
                "text": "review README.md and list three findings",
            },
        )
        ledger.append(
            "message.delivered",
            actor=ACTOR,
            idem_key="msg:M1:delivered",
            data={"message_id": "M1", "receipt": "DELIVERED"},
        )
        ledger.append(
            "message.acked",
            actor=ACTOR,
            idem_key="msg:M1:acked",
            data={"message_id": "M1", "detail": "session QINGJIAO-7319 replied"},
        )
        ledger.append(
            "evidence.recorded",
            actor=ACTOR,
            idem_key="evidence:E1:recorded",
            data={
                "evidence_id": "E1",
                "attempt_id": "A1",
                "kind": "file-review",
                "sha256": SHA_A,
                "producer": ACTOR,
                "verdict": "UNVERIFIED",
                "detail": "raw answer captured",
            },
        )
        ledger.append(
            "evidence.recorded",
            actor=ACTOR,
            idem_key="evidence:E1:agent-ack",
            data={
                "evidence_id": "E1",
                "attempt_id": "A1",
                "kind": "file-review",
                "sha256": SHA_A,
                "producer": ACTOR,
                "verdict": "AGENT_ACK",
            },
        )
        ledger.append(
            "evidence.recorded",
            actor=ACTOR,
            idem_key="evidence:E1:verified",
            data={
                "evidence_id": "E1",
                "attempt_id": "A1",
                "kind": "file-review",
                "sha256": SHA_A,
                "producer": ACTOR,
                "verdict": "VERIFIED",
                "detail": "independent check passed",
            },
        )
        ledger.append(
            "attempt.ended",
            actor=ACTOR,
            idem_key="attempt:A1:ended",
            data={
                "attempt_id": "A1",
                "outcome": "succeeded",
                "cost": {"wall_clock_s": 42, "tokens": 1200},
                "detail": "QINGJIAO-7319",
            },
        )
        ledger.append(
            "task.state",
            actor=ACTOR,
            idem_key="task:T1:verified",
            data={"task_id": "T1", "state": "verified", "attempt_id": "A1"},
        )
        ledger.append(
            "lease.acquired",
            actor=ACTOR,
            idem_key="lease:workspace:main:acquired",
            data={
                "resource": "workspace:main",
                "owner": "A1",
                "ttl_s": 60,
                "fencing_token": 1,
            },
        )
        ledger.append(
            "lease.released",
            actor=ACTOR,
            idem_key="lease:workspace:main:released",
            data={
                "resource": "workspace:main",
                "owner": "A1",
                "fencing_token": 1,
                "reason": "attempt finished",
            },
        )
        ledger.append(
            "quota.signal",
            actor=ACTOR,
            idem_key="quota:qodercli:exhausted",
            data={"agent": "qodercli", "state": "exhausted", "detail": "credit limit"},
        )
        ledger.append(
            "decision.recorded",
            actor=ACTOR,
            idem_key="decision:D1",
            data={
                "decision_id": "D1",
                "kind": "acceptance",
                "subject": "T1",
                "outcome": "accepted",
                "rationale": "three findings present with line references",
                "task_id": "T1",
                "attempt_id": "A1",
            },
        )

        snapshot = ledger.snapshot()

    task = snapshot["tasks"]["T1"]
    assert task["state"] == "verified"
    assert task["goal"].startswith("review one file")
    assert task["budget"] == {"wall_clock_s": 1200}
    assert task["last_attempt_id"] == "A1"

    attempt = snapshot["attempts"]["A1"]
    assert attempt["outcome"] == "succeeded"
    assert attempt["fenced"] is False
    assert attempt["cost"] == {"wall_clock_s": 42, "tokens": 1200}
    assert attempt["detail"] == "QINGJIAO-7319"

    message = snapshot["messages"]["M1"]
    assert message["receipt"] == "ACKED"
    assert message["agent"] == "qodercli"

    evidence = snapshot["evidence"]["E1"]
    assert evidence["verdict"] == "VERIFIED"
    assert evidence["detail"] == "independent check passed"

    lease = snapshot["leases"]["workspace:main"]
    assert lease["state"] == "released"
    assert lease["fencing_token"] == 1

    assert snapshot["quota"]["qodercli"]["state"] == "exhausted"
    assert snapshot["decisions"]["D1"]["outcome"] == "accepted"
    assert snapshot["diagnostics"] == []

    lines = ledger.events_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 16
    for line in lines:
        raw = json.loads(line)
        assert set(raw) == {"v", "id", "ts", "type", "actor", "idem_key", "data"}
        assert raw["v"] == 1
        assert raw["type"] in EVENT_TYPES
        assert raw["id"].startswith("evt_")


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_duplicate_idem_key_takes_effect_once(tmp_path):
    with Ledger(tmp_path) as ledger:
        data = {
            "task_id": "T1",
            "goal": "g",
            "acceptance": "a",
            "budget": {"wall_clock_s": 60},
        }
        first = ledger.append("task.created", actor=ACTOR, idem_key="task:T1:created", data=data)
        assert first.duplicate is False
        second = ledger.append("task.created", actor=ACTOR, idem_key="task:T1:created", data=dict(data))
        assert second.duplicate is True
        assert second.event["id"] == first.event["id"]
        assert second.event["ts"] == first.event["ts"]
        assert len(ledger.events()) == 1
        assert ledger.snapshot()["tasks"]["T1"]["state"] == "pending"

        with pytest.raises(IdempotencyConflict):
            ledger.append(
                "task.created",
                actor=ACTOR,
                idem_key="task:T1:created",
                data={**data, "goal": "a different goal"},
            )
        with pytest.raises(IdempotencyConflict):
            ledger.append("task.created", actor="someone-else", idem_key="task:T1:created", data=data)
        assert len(ledger.events()) == 1

        found = ledger.get_by_idem_key("task:T1:created")
        assert found is not None and found["id"] == first.event["id"]
        assert ledger.get_by_idem_key("missing") is None


# ---------------------------------------------------------------------------
# Index is disposable; replay matches
# ---------------------------------------------------------------------------


def test_index_is_disposable_and_replay_matches(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        ledger.append(
            "task.state",
            actor=ACTOR,
            idem_key="task:T1:ready",
            data={"task_id": "T1", "state": "ready"},
        )
        _seed_attempt(ledger)
        ledger.append(
            "evidence.recorded",
            actor=ACTOR,
            idem_key="evidence:E1",
            data={
                "evidence_id": "E1",
                "attempt_id": "A1",
                "kind": "file-review",
                "sha256": SHA_A,
                "producer": ACTOR,
                "verdict": "VERIFIED",
            },
        )
        snapshot = ledger.snapshot()
        assert ledger.index_matches_log()
        assert ledger.replay_from_log() == snapshot
        assert ledger.index_path.exists()

        ledger.close()
        ledger.index_path.unlink()
        assert not ledger.index_path.exists()

        rebuilt = ledger.snapshot()
        assert rebuilt == snapshot
        assert ledger.index_path.exists()
        assert ledger.rebuild_index() == 4
        assert ledger.snapshot() == snapshot
        assert ledger.index_matches_log()


def test_corrupt_index_file_is_rebuilt_from_log(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        snapshot = ledger.snapshot()
        ledger.close()
        ledger.index_path.write_bytes(b"this is not a sqlite database")
        assert ledger.snapshot() == snapshot
        assert ledger.index_matches_log()


# ---------------------------------------------------------------------------
# Corrupt / torn logs
# ---------------------------------------------------------------------------


def test_corrupt_log_lines_are_diagnosed_without_losing_valid_events(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        bad_json = '{"v": 1, "id": "evt_'
        bad_schema = json.dumps(
            _envelope("task.state", {"task_id": "T1", "state": "ready"}, idem_key="bad:schema"),
            ensure_ascii=False,
        ).replace('"data": {', '"mystery": 1, "data": {')
        good_direct = json.dumps(
            _envelope("task.state", {"task_id": "T1", "state": "ready"}, idem_key="direct:ready"),
            ensure_ascii=False,
        )
        with ledger.events_path.open("ab") as handle:
            handle.write(bad_json.encode("utf-8") + b"\n")
            handle.write(bad_schema.encode("utf-8") + b"\n")
            handle.write(good_direct.encode("utf-8") + b"\n")

        snapshot = ledger.snapshot()
        assert snapshot["tasks"]["T1"]["state"] == "ready"
        assert snapshot["last_seq"] == 4
        codes = {(item["seq"], item["code"]) for item in snapshot["diagnostics"]}
        assert (2, "INVALID_JSON") in codes
        assert (3, "SCHEMA_INVALID") in codes
        assert len(snapshot["diagnostics"]) == 2
        assert snapshot["diagnostics"][0]["raw"].startswith('{"v": 1')
        assert ledger.replay_from_log() == snapshot
        assert ledger.index_matches_log()

        # The valid prefix stays usable: a new append lands after the corrupt lines.
        ledger.append(
            "task.state",
            actor=ACTOR,
            idem_key="task:T1:dispatched",
            data={"task_id": "T1", "state": "dispatched"},
        )
        after = ledger.snapshot()
        assert after["tasks"]["T1"]["state"] == "dispatched"
        assert len(after["diagnostics"]) == 2
        assert after["last_seq"] == 5


def test_truncated_tail_is_diagnosed_and_next_append_recovers(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        with ledger.events_path.open("ab") as handle:
            handle.write(b'{"v":1,"type":')  # torn write: no newline

        snapshot = ledger.snapshot()
        assert len(snapshot["diagnostics"]) == 1
        assert snapshot["diagnostics"][0]["seq"] == 2
        assert snapshot["diagnostics"][0]["code"] == "TRUNCATED_LINE"
        assert snapshot["tasks"]["T1"]["state"] == "pending"
        assert len(ledger.events()) == 1

        ledger.append(
            "task.state",
            actor=ACTOR,
            idem_key="task:T1:ready",
            data={"task_id": "T1", "state": "ready"},
        )
        after = ledger.snapshot()
        assert after["tasks"]["T1"]["state"] == "ready"
        assert len(ledger.events()) == 2
        assert [(item["seq"], item["code"]) for item in after["diagnostics"]] == [
            (2, "INVALID_JSON")
        ]
        assert ledger.events_path.read_bytes().endswith(b"\n")
        assert ledger.index_matches_log()


def test_unterminated_valid_event_is_recovered_by_next_append(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        unterminated = json.dumps(
            _envelope("task.state", {"task_id": "T1", "state": "ready"}, idem_key="torn:ready"),
            ensure_ascii=False,
        )
        with ledger.events_path.open("ab") as handle:
            handle.write(unterminated.encode("utf-8"))  # valid JSON, missing newline

        snapshot = ledger.snapshot()
        assert snapshot["tasks"]["T1"]["state"] == "pending"
        assert snapshot["diagnostics"][0]["code"] == "TRUNCATED_LINE"

        ledger.append(
            "quota.signal",
            actor=ACTOR,
            idem_key="quota:copilot:warning",
            data={"agent": "copilot", "state": "warning"},
        )
        after = ledger.snapshot()
        assert after["tasks"]["T1"]["state"] == "ready"
        assert after["quota"]["copilot"]["state"] == "warning"
        assert after["diagnostics"] == []
        assert len(ledger.events()) == 3
        assert ledger.index_matches_log()


# ---------------------------------------------------------------------------
# Fencing
# ---------------------------------------------------------------------------


def test_stale_attempt_writes_are_fenced(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        ledger.append(
            "task.state",
            actor=ACTOR,
            idem_key="task:T1:dispatched",
            data={"task_id": "T1", "state": "dispatched"},
        )
        _seed_attempt(ledger, attempt_id="A1", token=1)
        _seed_attempt(ledger, attempt_id="A2", token=2)
        baseline = len(ledger.events())

        with pytest.raises(FencedError):
            ledger.append(
                "attempt.ended",
                actor=ACTOR,
                idem_key="attempt:A1:ended",
                data={"attempt_id": "A1", "outcome": "succeeded"},
            )
        with pytest.raises(FencedError):
            ledger.append(
                "evidence.recorded",
                actor=ACTOR,
                idem_key="evidence:E-stale",
                data={
                    "evidence_id": "E-stale",
                    "attempt_id": "A1",
                    "kind": "file-review",
                    "sha256": SHA_A,
                    "producer": ACTOR,
                    "verdict": "VERIFIED",
                },
            )
        with pytest.raises(FencedError):
            _seed_attempt(ledger, attempt_id="A3", token=2)  # not higher than A2
        with pytest.raises(FencedError):
            ledger.append(
                "attempt.started",
                actor=ACTOR,
                idem_key="attempt:A4:started",
                data={
                    "attempt_id": "A4",
                    "task_id": "T1",
                    "agent": "copilot",
                    "transport": "cli",
                },
            )
        assert len(ledger.events()) == baseline

        ledger.append(
            "attempt.ended",
            actor=ACTOR,
            idem_key="attempt:A2:ended",
            data={"attempt_id": "A2", "outcome": "succeeded", "fencing_token": 2},
        )
        snapshot = ledger.snapshot()
        assert snapshot["attempts"]["A1"]["fenced"] is True
        assert snapshot["attempts"]["A1"]["outcome"] is None
        assert snapshot["attempts"]["A2"]["outcome"] == "succeeded"
        assert snapshot["attempts"]["A2"]["fenced"] is False
        assert "A3" not in snapshot["attempts"]
        assert "A4" not in snapshot["attempts"]


def test_attempt_end_token_mismatch_is_fenced(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        _seed_attempt(ledger, attempt_id="A1", token=1)
        with pytest.raises(FencedError):
            ledger.append(
                "attempt.ended",
                actor=ACTOR,
                idem_key="attempt:A1:ended",
                data={"attempt_id": "A1", "outcome": "failed", "fencing_token": 7},
            )
        ledger.append(
            "attempt.ended",
            actor=ACTOR,
            idem_key="attempt:A1:ended-ok",
            data={"attempt_id": "A1", "outcome": "failed", "fencing_token": 1},
        )
        with pytest.raises(TransitionError):
            ledger.append(
                "attempt.ended",
                actor=ACTOR,
                idem_key="attempt:A1:ended-again",
                data={"attempt_id": "A1", "outcome": "succeeded"},
            )


def test_lease_fencing_and_release(tmp_path):
    with Ledger(tmp_path) as ledger:
        acquire = {
            "resource": "workspace:main",
            "owner": "A1",
            "ttl_s": 30,
            "fencing_token": 1,
        }
        ledger.append("lease.acquired", actor=ACTOR, idem_key="lease:1", data=acquire)
        ledger.append(
            "lease.acquired",
            actor=ACTOR,
            idem_key="lease:2",
            data={**acquire, "owner": "A2", "fencing_token": 2},
        )
        with pytest.raises(FencedError):
            ledger.append(
                "lease.released",
                actor=ACTOR,
                idem_key="lease:release-stale",
                data={
                    "resource": "workspace:main",
                    "owner": "A1",
                    "fencing_token": 1,
                },
            )
        with pytest.raises(FencedError):
            ledger.append(
                "lease.acquired",
                actor=ACTOR,
                idem_key="lease:3",
                data={**acquire, "fencing_token": 1},
            )
        with pytest.raises(InvariantError):
            ledger.append(
                "lease.released",
                actor=ACTOR,
                idem_key="lease:release-wrong-owner",
                data={
                    "resource": "workspace:main",
                    "owner": "A1",
                    "fencing_token": 2,
                },
            )
        ledger.append(
            "lease.released",
            actor=ACTOR,
            idem_key="lease:release-ok",
            data={
                "resource": "workspace:main",
                "owner": "A2",
                "fencing_token": 2,
                "reason": "attempt finished",
            },
        )
        with pytest.raises(TransitionError):
            ledger.append(
                "lease.released",
                actor=ACTOR,
                idem_key="lease:release-twice",
                data={
                    "resource": "workspace:main",
                    "owner": "A2",
                    "fencing_token": 2,
                },
            )
        lease = ledger.snapshot()["leases"]["workspace:main"]
        assert lease["state"] == "released"
        assert lease["owner"] == "A2"
        assert lease["fencing_token"] == 2
        assert lease["reason"] == "attempt finished"
        assert lease["released_ts"] is not None


# ---------------------------------------------------------------------------
# State machines
# ---------------------------------------------------------------------------


def test_task_state_machine_and_terminal_states(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        with pytest.raises(TransitionError):
            ledger.append(
                "task.state",
                actor=ACTOR,
                idem_key="task:T1:skip",
                data={"task_id": "T1", "state": "verified"},
            )
        with pytest.raises(InvariantError):
            ledger.append(
                "task.state",
                actor=ACTOR,
                idem_key="task:missing",
                data={"task_id": "missing", "state": "ready"},
            )
        for state in ("ready", "dispatched", "blocked"):
            payload = {"task_id": "T1", "state": state}
            if state == "blocked":
                payload["reason"] = "human_required"
            ledger.append(
                "task.state",
                actor=ACTOR,
                idem_key=f"task:T1:{state}",
                data=payload,
            )
        assert ledger.snapshot()["tasks"]["T1"]["reason"] == "human_required"
        ledger.append(
            "task.state",
            actor=ACTOR,
            idem_key="task:T1:resume-ready",
            data={"task_id": "T1", "state": "ready", "reason": "human approved"},
        )
        assert ledger.snapshot()["tasks"]["T1"]["reason"] == "human approved"
        for state in ("dispatched", "verified"):
            ledger.append(
                "task.state",
                actor=ACTOR,
                idem_key=f"task:T1:{state}:final",
                data={"task_id": "T1", "state": state},
            )
        with pytest.raises(TransitionError):
            ledger.append(
                "task.state",
                actor=ACTOR,
                idem_key="task:T1:after-terminal",
                data={"task_id": "T1", "state": "failed"},
            )
        assert ledger.snapshot()["tasks"]["T1"]["state"] == "verified"


def test_evidence_verdicts_only_move_up_and_unknown_is_off_ladder(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        _seed_attempt(ledger)

        def record(evidence_id, verdict, *, sha=SHA_A, idem=None):
            return ledger.append(
                "evidence.recorded",
                actor=ACTOR,
                idem_key=idem or f"evidence:{evidence_id}:{verdict}",
                data={
                    "evidence_id": evidence_id,
                    "attempt_id": "A1",
                    "kind": "file-review",
                    "sha256": sha,
                    "producer": ACTOR,
                    "verdict": verdict,
                },
            )

        record("E1", "UNVERIFIED")
        record("E1", "VERIFIED")  # skipping AGENT_ACK is an upgrade
        with pytest.raises(TransitionError):
            record("E1", "AGENT_ACK", idem="evidence:E1:downgrade")
        with pytest.raises(InvariantError):
            record("E1", "VERIFIED", sha=SHA_B, idem="evidence:E1:different-sha")

        record("E2", "UNKNOWN")
        record("E2", "VERIFIED")
        with pytest.raises(TransitionError):
            record("E2", "UNKNOWN", idem="evidence:E2:back-to-unknown")

        with pytest.raises(InvariantError):
            ledger.append(
                "evidence.recorded",
                actor=ACTOR,
                idem_key="evidence:missing-attempt",
                data={
                    "evidence_id": "E3",
                    "attempt_id": "A-missing",
                    "kind": "file-review",
                    "sha256": SHA_A,
                    "producer": ACTOR,
                    "verdict": "UNVERIFIED",
                },
            )

        snapshot = ledger.snapshot()
        assert snapshot["evidence"]["E1"]["verdict"] == "VERIFIED"
        assert snapshot["evidence"]["E2"]["verdict"] == "VERIFIED"


def test_message_receipt_states_and_unknown_blocks_auto_retry(tmp_path):
    with Ledger(tmp_path) as ledger:
        _seed_task(ledger)
        _seed_attempt(ledger)
        ledger.append(
            "message.queued",
            actor=ACTOR,
            idem_key="msg:M1:queued",
            data={
                "message_id": "M1",
                "task_id": "T1",
                "attempt_id": "A1",
                "agent": "qodercli",
                "text": "hello",
            },
        )
        ledger.append(
            "message.delivered",
            actor=ACTOR,
            idem_key="msg:M1:unknown",
            data={"message_id": "M1", "receipt": "UNKNOWN", "detail": "no structured stdout"},
        )
        snapshot = ledger.snapshot()
        assert snapshot["messages"]["M1"]["receipt"] == "UNKNOWN"
        assert auto_retry_allowed("UNKNOWN") is False
        assert auto_retry_allowed("FAILED") is True
        assert auto_retry_allowed("DELIVERED") is False
        assert auto_retry_allowed("VISIBLE") is False
        assert auto_retry_allowed("ACKED") is False
        assert auto_retry_allowed("VERIFIED") is False
        assert auto_retry_allowed(None) is False

        ledger.append(
            "message.delivered",
            actor=ACTOR,
            idem_key="msg:M1:failed",
            data={"message_id": "M1", "receipt": "FAILED", "detail": "exit 2"},
        )
        ledger.append(
            "message.delivered",
            actor=ACTOR,
            idem_key="msg:M1:delivered",
            data={"message_id": "M1", "receipt": "DELIVERED"},
        )
        ledger.append(
            "message.acked",
            actor=ACTOR,
            idem_key="msg:M1:acked",
            data={"message_id": "M1"},
        )
        with pytest.raises(TransitionError):
            ledger.append(
                "message.delivered",
                actor=ACTOR,
                idem_key="msg:M1:downgrade",
                data={"message_id": "M1", "receipt": "FAILED"},
            )
        with pytest.raises(InvariantError):
            ledger.append(
                "message.delivered",
                actor=ACTOR,
                idem_key="msg:missing:delivered",
                data={"message_id": "M-missing", "receipt": "DELIVERED"},
            )
        assert ledger.snapshot()["messages"]["M1"]["receipt"] == "ACKED"


def test_lease_expiry_is_only_materialised_when_at_is_given(tmp_path):
    with Ledger(tmp_path) as ledger:
        ledger.append(
            "lease.acquired",
            actor=ACTOR,
            idem_key="lease:main",
            ts="2026-12-18T10:00:00+08:00",
            data={
                "resource": "workspace:main",
                "owner": "A1",
                "ttl_s": 60,
                "fencing_token": 1,
            },
        )
        assert ledger.snapshot()["leases"]["workspace:main"]["state"] == "acquired"
        early = ledger.snapshot(at="2026-12-18T10:00:30+08:00")
        assert early["leases"]["workspace:main"]["state"] == "acquired"
        late = ledger.snapshot(at="2026-12-18T10:01:01+08:00")
        assert late["leases"]["workspace:main"]["state"] == "expired"
        with pytest.raises(ValueError):
            ledger.snapshot(at="2026-12-18T10:01:01")


# ---------------------------------------------------------------------------
# Multiple ledger instances / processes
# ---------------------------------------------------------------------------


def test_two_instances_share_the_same_log(tmp_path):
    with Ledger(tmp_path) as first, Ledger(tmp_path) as second:
        _seed_task(first, "T1")
        _seed_task(second, "T2")
        assert set(first.snapshot()["tasks"]) == {"T1", "T2"}
        assert set(second.snapshot()["tasks"]) == {"T1", "T2"}
        assert first.snapshot()["last_seq"] == 2
        assert second.snapshot()["last_seq"] == 2


def _concurrent_worker(workspace: str, worker_id: int, count: int) -> None:
    from agent_evolution_protocol.runtime.ledger import Ledger as WorkerLedger

    with WorkerLedger(workspace) as ledger:
        for index in range(count):
            ledger.append(
                "task.created",
                actor=f"worker-{worker_id}",
                idem_key=f"task:W{worker_id}:{index}",
                data={
                    "task_id": f"T-W{worker_id}-{index}",
                    "goal": "concurrency probe",
                    "acceptance": "one row per idem_key",
                    "budget": {},
                },
            )
        ledger.append(
            "quota.signal",
            actor="worker",
            idem_key="quota:shared:exhausted",
            data={"agent": "qodercli", "state": "exhausted", "detail": "injected"},
        )


def test_concurrent_processes_append_once_and_serialise(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    workers = 3
    per_worker = 3
    processes = [
        ctx.Process(target=_concurrent_worker, args=(str(tmp_path), worker, per_worker))
        for worker in range(workers)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(60)
        assert process.exitcode == 0, f"worker exited with {process.exitcode}"

    with Ledger(tmp_path) as ledger:
        snapshot = ledger.snapshot()
        assert len(snapshot["tasks"]) == workers * per_worker
        assert snapshot["quota"]["qodercli"]["state"] == "exhausted"
        assert snapshot["diagnostics"] == []
        assert len(ledger.events()) == workers * per_worker + 1
        ids = [event["id"] for event in ledger.events()]
        assert len(set(ids)) == len(ids)
        assert ledger.index_matches_log()
