"""TASK-008B / FI-02..FI-05: quota signal, idempotent failover and fencing."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_evolution_protocol.coordination import live_channel, liveness_sentinel, quota_failover, state_store


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _presence(root: Path, agent: str) -> None:
    live_channel.heartbeat(root, agent, state="serving", ttl_s=30.0, pid=4242)


def _claim(root: Path, task: str, agent: str) -> None:
    folder = root / "claims" / task
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "owner.json").write_text(json.dumps({
        "task": task, "agent": agent, "at": "2026-12-20T00:00:00+00:00",
        "paths": ["src/a.py"], "expires_at": "2999-01-01T00:00:00+00:00",
    }), encoding="utf-8")


def _snapshot(token: int = 1, *, task_id: str = "TASK-4", attempt_id: str = "A1",
              run_id: str = "run-1", fenced: bool = False):
    return {
        "attempts": {
            attempt_id: {
                "id": attempt_id, "task_id": task_id, "fencing_token": token,
                "fenced": fenced, "session_id": run_id, "outcome": None,
                "ended_ts": None,
            },
        },
        "task_max_token": {task_id: token},
    }


def _fence(token: int = 1, *, task_id: str = "TASK-4", attempt_id: str = "A1",
           run_id: str = "run-1"):
    return state_store.ExecutionFenceContext(
        task_id=task_id, attempt_id=attempt_id,
        fencing_token=token, run_id=run_id)


@pytest.mark.parametrize("signal,source,confidence,expected,auto", [
    ("quota_exhausted", "provider_api", 1.0, quota_failover.QUOTA_EXHAUSTED, True),
    ("credit_exhausted", "hook", 0.9, quota_failover.QUOTA_EXHAUSTED, True),
    ("rate_limited", "provider_api", 1.0, quota_failover.RATE_LIMITED, False),
    ("auth_failed", "provider_api", 1.0, quota_failover.AUTH_FAILED, False),
    ("transient_error", "provider_api", 1.0, quota_failover.TRANSIENT_ERROR, False),
    ("unknown", "self_report", 0.9, quota_failover.UNKNOWN, False),
    ("quota_exhausted", "ocr", 0.60, quota_failover.UNKNOWN, False),
    ("quota_exhausted", "screenshot", 0.74, quota_failover.UNKNOWN, False),
    ("quota_exhausted", "ocr", 0.90, quota_failover.QUOTA_EXHAUSTED, True),
    ("no_heartbeat", "liveness", 1.0, quota_failover.NO_HEARTBEAT, True),
])
def test_fi03_signal_normalisation(signal, source, confidence, expected, auto):
    norm = quota_failover.normalize_signal(signal, source=source, confidence=confidence)
    assert norm["classification"] == expected
    assert norm["auto_failover"] is auto
    assert norm["quota_equals_liveness_failure"] is False
    if not auto:
        assert norm["audit_only"] is True
        assert norm["yield_reason"] == ""


def test_fi03_audit_only_signals_do_not_failover(tmp_path):
    root = _root(tmp_path)
    _presence(root, "qoder")
    _claim(root, "T1", "qoder")
    for i, signal in enumerate(("rate_limited", "auth_failed", "transient_error", "unknown")):
        result = quota_failover.handle_event(
            root, event_id=f"E-AUDIT-{i}", agent="qoder", signal=signal,
            source="provider_api", confidence=1.0)
        assert result["status"] == "AUDIT_ONLY"
        assert result["failover_id"] == ""
    assert (root / "claims" / "T1" / "owner.json").is_file()
    assert not (root / "liveness" / "audit.jsonl").exists()


def test_fi03_yield_reasons_remain_distinct(tmp_path):
    root = _root(tmp_path)
    _presence(root, "qoder")
    _presence(root, "codex")
    quota = quota_failover.handle_event(
        root, event_id="E-QUOTA", agent="qoder", signal="quota_exhausted")
    assert quota["yield_reason"] == "quota_exhausted"
    assert quota["classification"] == quota_failover.QUOTA_EXHAUSTED
    audit = liveness_sentinel.read_audit(root)
    assert audit[0]["reason"] == "quota_exhausted"
    assert "yield_reason=quota_exhausted" in audit[0]["note"]

    hb = quota_failover.handle_event(
        root, event_id="E-HB", agent="qoder", signal="no_heartbeat", source="liveness")
    assert hb["yield_reason"] == "no_heartbeat"
    assert hb["classification"] == quota_failover.NO_HEARTBEAT
    audit = liveness_sentinel.read_audit(root)
    assert audit[-1]["reason"] == "heartbeat_timeout"
    assert "yield_reason=no_heartbeat" in audit[-1]["note"]


def test_fi02_sequential_triplicate_produces_one_failed_over(tmp_path):
    root = _root(tmp_path)
    _presence(root, "qoder")
    _presence(root, "codex")
    dispatches = []
    first = quota_failover.handle_event(
        root, event_id="E-SEQ", agent="qoder", signal="quota_exhausted",
        dispatch=lambda d: dispatches.append(d["event_id"]))
    assert first["status"] == "DISPATCHED"
    assert first["dispatch_count"] == 1
    for _ in range(2):
        duplicate = quota_failover.handle_event(
            root, event_id="E-SEQ", agent="qoder", signal="quota_exhausted")
        assert duplicate["status"] == "DUPLICATE_EVENT"
        assert duplicate["failover_id"] == first["failover_id"]
    assert len(liveness_sentinel.read_audit(root)) == 1
    assert dispatches == ["E-SEQ"]


def test_fi02_concurrent_triplicate_produces_one_failed_over(tmp_path):
    root = _root(tmp_path)
    _presence(root, "qoder")
    _presence(root, "codex")
    dispatches = []

    def _run(_i):
        return quota_failover.handle_event(
            root, event_id="E-CONC", agent="qoder", signal="quota_exhausted",
            dispatch=lambda d: dispatches.append(d["event_id"]))

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(_run, range(3)))
    effective = [r for r in results if r["status"] == "DISPATCHED"]
    duplicates = [r for r in results if r["status"] == "DUPLICATE_EVENT"]
    assert len(effective) == 1
    assert len(duplicates) == 2
    assert len(liveness_sentinel.read_audit(root)) == 1
    assert dispatches == ["E-CONC"]


def test_fi02_fi04_crash_after_checkpoint_before_dispatch_resumes_at_most_once(tmp_path):
    root = _root(tmp_path)
    _presence(root, "qoder")
    _presence(root, "codex")
    _claim(root, "T1", "qoder")
    first = quota_failover.handle_event(
        root, event_id="E-CRASH", agent="qoder", signal="quota_exhausted")
    assert first["status"] == "FAILOVER_CHECKPOINTED"
    checkpoint = root / first["checkpoint_file"]
    assert checkpoint.is_file()
    assert not (root / "claims" / "T1" / "owner.json").exists()

    # Simulate restart: loading the persisted checkpoint and dispatching once.
    dispatches = []
    resumed = quota_failover.dispatch_once(root, "E-CRASH",
                                           dispatch=lambda d: dispatches.append(d["failover"]["failover_id"]))
    assert resumed["status"] == "DISPATCHED"
    assert resumed["dispatch_count"] == 1
    assert dispatches == [first["failover_id"]]

    again = quota_failover.dispatch_once(root, "E-CRASH",
                                         dispatch=lambda d: dispatches.append("SHOULD_NOT_RUN"))
    assert again["status"] == "ALREADY_DISPATCHED"
    assert dispatches == [first["failover_id"]]
    assert len(liveness_sentinel.read_audit(root)) == 1


def test_fi05_stale_fencing_token_rejected_and_disk_unchanged(tmp_path):
    root = _root(tmp_path)
    state_file = root / "task_states" / "TASK-4.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text(json.dumps({"owner": "commander-a", "step": 1}), encoding="utf-8")
    before = state_file.read_bytes()

    new_snapshot = _snapshot(token=2, fenced=True)
    stale = _fence(token=1)
    audits = []
    with pytest.raises(state_store.StaleFencingToken) as exc:
        quota_failover.update_task_state_fenced(
            root, "TASK-4", lambda d: {**d, "owner": "zombie-a"},
            fence=stale, snapshot_provider=lambda _r: new_snapshot,
            audit_sink=audits.append)
    assert "STALE_FENCING_TOKEN" in str(exc.value).upper()
    assert state_file.read_bytes() == before
    assert audits and "stale_fencing_token" in audits[-1]["audit_tag"]

    current = quota_failover.current_fence(
        root, task_id="TASK-4", attempt_id="A1", run_id="run-1",
        snapshot_provider=lambda _r: _snapshot(token=2))
    assert current.fencing_token == 2
    quota_failover.update_task_state_fenced(
        root, "TASK-4", lambda d: {**d, "owner": "commander-b"},
        fence=current, snapshot_provider=lambda _r: _snapshot(token=2))
    assert json.loads(state_file.read_text(encoding="utf-8"))["owner"] == "commander-b"


def test_fi02_ack_lost_marks_outcome_unknown_and_never_redispatches(tmp_path):
    """Callback ran but ACK lost -> OUTCOME_UNKNOWN and no retry on restart."""
    root = _root(tmp_path)
    _presence(root, "qoder")
    _presence(root, "codex")
    calls = []

    def _lost_ack(_decision):
        calls.append("attempted")
        raise TimeoutError("external ACK lost after request sent")

    first = quota_failover.handle_event(
        root, event_id="E-ACK-LOST", agent="qoder",
        signal="quota_exhausted", dispatch=_lost_ack)
    assert first["status"] == "OUTCOME_UNKNOWN"
    assert first["outcome_state"] == "OUTCOME_UNKNOWN"
    assert first["dispatch_count"] == 1
    assert calls == ["attempted"]

    resumed = quota_failover.dispatch_once(root, "E-ACK-LOST",
                                           dispatch=lambda _d: calls.append("REPLAY"))
    assert resumed["status"] == "ALREADY_DISPATCHED"
    assert resumed["dispatch_state"] == "OUTCOME_UNKNOWN"
    assert calls == ["attempted"]
    assert len(liveness_sentinel.read_audit(root)) == 1


def test_fi02_cross_process_replay_is_at_most_once(tmp_path):
    """A fresh interpreter replaying the same event_id cannot fail over twice."""
    import subprocess
    import sys

    root = _root(tmp_path)
    _presence(root, "qoder")
    _presence(root, "codex")
    script = (
        "import sys; sys.path.insert(0, r'" + str(Path(__file__).resolve().parents[1] / "src") + "');"
        "from agent_evolution_protocol.coordination import quota_failover as qf;"
        "print(qf.handle_event(r'" + str(root) + "', event_id='E-XPROC', "
        "agent='qoder', signal='quota_exhausted')['status'])"
    )
    outs = []
    for _ in range(2):
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True,
                              text=True, encoding="utf-8", check=True)
        outs.append(proc.stdout.strip().splitlines()[-1])
    assert outs[0] == "FAILOVER_CHECKPOINTED"
    assert outs[1] == "DUPLICATE_EVENT"
    assert len(liveness_sentinel.read_audit(root)) == 1
