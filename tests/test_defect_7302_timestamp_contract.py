"""DEFECT-AEP-7302: upstream heartbeat timestamp contract regression tests.

Covers producer schema v2, sampler compatibility with v1/v2, explicit priority
and conflict rules, timezone strictness, fail-closed semantics, provenance,
append-only history preservation, and NOT_ELIGIBLE baseline gating.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_evolution_protocol.coordination import core_host
from agent_evolution_protocol.coordination import forecast_baseline as fb
from agent_evolution_protocol.coordination import telemetry_sampler as ts

MOMENT = datetime(2026, 12, 25, 12, 0, 30, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _heartbeat(root: Path, payload: dict, name: str = "aep-core-host") -> None:
    _write_json(root / "runtime" / f"{name}.heartbeat.json", payload)


def _sample(root: Path, *, now: datetime = MOMENT, store: Path | None = None):
    return ts.sample_bucket(root, now=now, store_dir=store or (root / "telemetry"), persist=False)


def _core_sample(result: dict) -> dict:
    return next(s for s in result["samples"]
                if s["series_id"] == "aep-core-host.heartbeat_gap_seconds")


def test_v1_legacy_cycle_heartbeat_now_parses_completed_at_with_provenance(tmp_path):
    """Exact DEFECT-AEP-7302 source shape: completed_at/started_at, no at/timestamp."""
    root = tmp_path / "coordination"
    completed = MOMENT - timedelta(seconds=17)
    started = completed - timedelta(seconds=0.207)
    _heartbeat(root, {
        "schema": "aep-core-host-heartbeat-v1",
        "completed_at": _iso(completed),
        "started_at": _iso(started),
        "process_started_at": _iso(MOMENT - timedelta(days=5)),
        "status": "CYCLE_COMPLETED",
        "pid": 3460,
        "ui_touched": False,
    })
    row = _core_sample(_sample(root))
    assert row["is_observed"] is True
    assert row["value"] == pytest.approx(17.0, abs=0.2)
    assert row["source_schema"] == "aep-core-host-heartbeat-v1"
    assert row["timestamp_source"] == "completed_at"
    assert "SOURCE_SCHEMA_V1" in row["quality_flags"]
    assert "COMPLETION_TIME_PRIMARY" in row["quality_flags"]
    assert "UNPARSEABLE_TIMESTAMP" not in row["quality_flags"]


def test_v2_producer_emits_explicit_contract_and_sampler_uses_completion_time(tmp_path):
    root = tmp_path / "coordination"
    output = StringIO()
    with patch.object(core_host, "cycle", return_value={
        "missions": {"queued": []}, "federation": {"status": "SKIPPED"},
    }):
        assert core_host.watch(root, bridge_root=root, max_ticks=1,
                               interval_seconds=5, stream=output,
                               sleep=lambda _: None) == 0
    record = json.loads((root / "runtime" / "aep-core-host.heartbeat.json").read_text(encoding="utf-8"))
    assert record["schema"] == core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2
    assert record["timestamp_contract"] == "cycle-completion-utc-v2"
    assert record["timezone"] == "UTC"
    assert record["heartbeat_timestamp_source"] == "completed_at"
    assert "at" not in record and "timestamp" not in record and "updated_at" not in record
    for key in ("completed_at", "started_at", "process_started_at"):
        assert record[key].endswith("+00:00")
    assert ts.parse_ts(record["completed_at"]) >= ts.parse_ts(record["started_at"]) > ts.parse_ts(record["process_started_at"])

    row = _core_sample(_sample(root, now=ts.utc_now()))
    assert row["is_observed"] is True
    assert row["value"] == pytest.approx((ts.utc_now() - ts.parse_ts(record["completed_at"])).total_seconds(), abs=2.0)
    assert row["source_schema"] == core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2
    assert row["timestamp_source"] == "completed_at"
    assert "SOURCE_SCHEMA_V2" in row["quality_flags"]
    assert "COMPLETION_TIME_PRIMARY" in row["quality_flags"]


def test_started_only_record_is_flagged_fallback_and_never_uses_process_start(tmp_path):
    root = tmp_path / "coordination"
    started = MOMENT - timedelta(seconds=9)
    _heartbeat(root, {
        "schema": core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2,
        "timestamp_contract": "cycle-completion-utc-v2",
        "timezone": "UTC",
        "heartbeat_timestamp_source": "started_at",
        "started_at": _iso(started),
        "process_started_at": _iso(MOMENT - timedelta(days=5)),
        "status": "STARTED",
    })
    row = _core_sample(_sample(root))
    assert row["is_observed"] is True
    assert row["value"] == pytest.approx(9.0, abs=0.2)
    assert row["timestamp_source"] == "started_at"
    assert "START_TIME_FALLBACK" in row["quality_flags"]
    assert "COMPLETION_TIME_PRIMARY" not in row["quality_flags"]


def test_completed_at_takes_priority_over_started_at_and_is_not_conflated(tmp_path):
    root = tmp_path / "coordination"
    completed = MOMENT - timedelta(seconds=5)
    started = MOMENT - timedelta(seconds=205)
    _heartbeat(root, {
        "schema": core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2,
        "completed_at": _iso(completed),
        "started_at": _iso(started),
        "process_started_at": _iso(MOMENT - timedelta(days=5)),
    })
    row = _core_sample(_sample(root))
    assert row["value"] == pytest.approx(5.0, abs=0.2)
    assert row["timestamp_source"] == "completed_at"


def test_backwards_completed_before_started_fails_closed(tmp_path):
    root = tmp_path / "coordination"
    _heartbeat(root, {
        "schema": core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2,
        "completed_at": _iso(MOMENT - timedelta(seconds=50)),
        "started_at": _iso(MOMENT - timedelta(seconds=10)),
        "process_started_at": _iso(MOMENT - timedelta(days=5)),
    })
    row = _core_sample(_sample(root))
    assert row["is_observed"] is False
    assert row["value"] is None
    assert row["timestamp_source"] == "completed_at"
    assert {"TIMESTAMP_CONFLICT", "BACKWARDS_TIMESTAMP"}.issubset(set(row["quality_flags"]))


def test_naive_timestamp_is_rejected_not_assumed_utc(tmp_path):
    assert ts.parse_ts("2026-12-25T12:00:00") is None
    assert ts.parse_ts_explicit("2026-12-25T12:00:00") == (None, "NAIVE_TIMESTAMP")
    root = tmp_path / "coordination"
    _heartbeat(root, {
        "schema": core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2,
        "completed_at": "2026-12-25T12:00:13",  # naive, no offset
        "started_at": _iso(MOMENT - timedelta(seconds=30)),
    })
    row = _core_sample(_sample(root))
    assert row["is_observed"] is False and row["value"] is None
    assert {"NAIVE_TIMESTAMP", "PRIMARY_TIMESTAMP_INVALID"}.issubset(set(row["quality_flags"]))
    assert row["timestamp_source"] == "completed_at"


def test_explicit_non_utc_offset_is_converted_to_utc(tmp_path):
    root = tmp_path / "coordination"
    completed_local = (MOMENT - timedelta(seconds=22)).astimezone(timezone(timedelta(hours=8)))
    _heartbeat(root, {
        "schema": core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2,
        "completed_at": completed_local.isoformat(),
        "started_at": (completed_local - timedelta(seconds=1)).isoformat(),
    })
    row = _core_sample(_sample(root))
    assert row["is_observed"] is True
    assert row["value"] == pytest.approx(22.0, abs=0.2)


def test_unparseable_or_missing_liveness_key_fails_closed(tmp_path):
    root = tmp_path / "coordination"
    _heartbeat(root, {
        "schema": "aep-core-host-heartbeat-v1",
        "process_started_at": _iso(MOMENT - timedelta(days=5)),
        "status": "CYCLE_COMPLETED",
    })
    row = _core_sample(_sample(root))
    assert row["is_observed"] is False and row["value"] is None
    assert {"UNPARSEABLE_TIMESTAMP", "NO_LIVENESS_TIMESTAMP"}.issubset(set(row["quality_flags"]))
    assert row["timestamp_source"] == ""

    _heartbeat(root, {
        "schema": "aep-core-host-heartbeat-v1",
        "at": "not-a-timestamp",
        "completed_at": _iso(MOMENT - timedelta(seconds=4)),
    })
    row2 = _core_sample(_sample(root))
    assert row2["is_observed"] is False and row2["value"] is None
    assert "PRIMARY_TIMESTAMP_INVALID" in row2["quality_flags"]
    assert row2["timestamp_source"] == "at"


def test_future_timestamp_is_backwards_and_fail_closed(tmp_path):
    root = tmp_path / "coordination"
    _heartbeat(root, {
        "schema": core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2,
        "completed_at": _iso(MOMENT + timedelta(seconds=30)),
        "started_at": _iso(MOMENT + timedelta(seconds=29)),
    })
    row = _core_sample(_sample(root))
    assert row["is_observed"] is False and row["value"] is None
    assert {"CLOCK_SKEW_SUSPECT", "BACKWARDS_TIMESTAMP"}.issubset(set(row["quality_flags"]))


def test_schema_shift_creates_segment_boundary_and_history_is_append_only(tmp_path):
    root = tmp_path / "coordination"
    store = tmp_path / "telemetry"
    _heartbeat(root, {
        "schema": "aep-core-host-heartbeat-v1",
        "completed_at": _iso(MOMENT - timedelta(seconds=60)),
        "started_at": _iso(MOMENT - timedelta(seconds=61)),
    })
    ts.sample_bucket(root, now=MOMENT, store_dir=store)
    historical = (store / "samples.jsonl").read_text(encoding="utf-8")
    old_row = json.loads(historical.strip().splitlines()[0])
    assert old_row["source_schema"] == "aep-core-host-heartbeat-v1"
    assert old_row["timestamp_source"] == "completed_at"

    # New v2 schema in a later bucket: distinct provenance, no rewrite of old bucket.
    _heartbeat(root, {
        "schema": core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2,
        "timestamp_contract": "cycle-completion-utc-v2",
        "completed_at": _iso(MOMENT + timedelta(seconds=35)),
        "started_at": _iso(MOMENT + timedelta(seconds=34)),
    })
    ts.sample_bucket(root, now=MOMENT + timedelta(seconds=60), store_dir=store)
    lines = (store / "samples.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert lines[0] == historical.strip().splitlines()[0]
    assert old_row["sample_time"] == json.loads(lines[0])["sample_time"]
    new_row = json.loads(lines[1])
    assert new_row["source_schema"] == core_host.CORE_HOST_HEARTBEAT_SCHEMA_V2
    assert new_row["sample_time"] != old_row["sample_time"]
    segments = ts.segment_series(ts.load_samples(store))
    assert len(segments) == 2
    assert "SOURCE_SCHEMA_SHIFT" in segments[1]["boundary_reasons"]


def test_historical_rows_without_provenance_remain_distinguishable_and_never_rewritten(tmp_path):
    store = tmp_path / "telemetry"
    store.mkdir(parents=True, exist_ok=True)
    legacy_row = {
        "schema": ts.SCHEMA, "series_id": "aep-core-host.heartbeat_gap_seconds",
        "agent_id": "aep-core-host", "metric": "heartbeat_gap_seconds",
        "sample_time": ts.iso_utc(MOMENT), "observed_at": ts.iso_utc(MOMENT),
        "interval_seconds": 60, "value": None, "unit": "seconds",
        "source_event_watermark": "", "quality_flags": ["UNPARSEABLE_TIMESTAMP"],
        "is_observed": False, "inactive_gap": False, "provider": "",
        "delivery_mode": "", "regime_key": "default", "advisory_only": True,
        "execution_authorized": False,
    }
    (store / "samples.jsonl").write_text(json.dumps(legacy_row) + "\n", encoding="utf-8")
    rows = ts.load_samples(store)
    assert len(rows) == 1
    assert "source_schema" not in rows[0] and "timestamp_source" not in rows[0]
    assert rows[0]["quality_flags"] == ["UNPARSEABLE_TIMESTAMP"]
    assert rows[0]["value"] is None and rows[0]["is_observed"] is False


def test_core_zero_valid_points_is_not_eligible_even_with_22_other_healthy_series(tmp_path):
    store = tmp_path / "telemetry"
    store.mkdir(parents=True, exist_ok=True)
    base = datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
    core_rows = [
        {
            "schema": ts.SCHEMA, "series_id": "aep-core-host.heartbeat_gap_seconds",
            "agent_id": "aep-core-host", "metric": "heartbeat_gap_seconds",
            "sample_time": ts.iso_utc(base + timedelta(seconds=60 * i)),
            "value": None, "is_observed": False, "quality_flags": ["UNPARSEABLE_TIMESTAMP"],
            "interval_seconds": 60, "inactive_gap": False, "regime_key": "default",
        }
        for i in range(40)
    ]
    healthy_rows = []
    for idx in range(22):
        agent = f"agent-{idx:02d}"
        for i in range(40):
            healthy_rows.append({
                "schema": ts.SCHEMA, "series_id": f"{agent}.heartbeat_gap_seconds",
                "agent_id": agent, "metric": "heartbeat_gap_seconds",
                "sample_time": ts.iso_utc(base + timedelta(seconds=60 * i)),
                "value": 10.0 + (i % 3), "is_observed": True, "quality_flags": [],
                "interval_seconds": 60, "inactive_gap": False, "regime_key": "default",
            })
    all_rows = core_rows + healthy_rows
    (store / "samples.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in all_rows), encoding="utf-8"
    )
    loaded = ts.load_samples(store)
    assert len(loaded) == 23 * 40

    status = ts.series_status(core_rows)
    assert status["stage"] == ts.NOT_ELIGIBLE
    assert status["observed_count"] == 0
    assert status["eligibility"] == ts.NOT_ELIGIBLE
    assert status["forecast_allowed"] is False
    assert status["risk_conclusion_allowed"] is False

    gate = ts.baseline_eligibility(loaded)
    assert gate["status"] == ts.NOT_ELIGIBLE
    assert gate["eligible"] is False
    assert gate["healthy_from_other_series_allowed"] is False
    assert gate["core_zero_valid_series"] == ["aep-core-host.heartbeat_gap_seconds"]
    assert gate["series_count"] == 23
    assert gate["eligible_series_count"] == 22

    report = ts.audit_telemetry(tmp_path, store_dir=store, now=base)
    assert report["series_count"] == 23
    assert report["series"]["aep-core-host.heartbeat_gap_seconds"]["stage"] == ts.NOT_ELIGIBLE
    assert report["baseline_eligibility"]["status"] == ts.NOT_ELIGIBLE
    assert report["baseline_eligibility"]["healthy_from_other_series_allowed"] is False

    comparison = fb.evaluate_all_baselines(core_rows, horizon=3, min_history=32)
    assert comparison["eligibility"] == ts.NOT_ELIGIBLE
    assert comparison["evaluated"] is False
    assert comparison["best_baseline"] is None
    assert all(not row["evaluated"] and row["reason"] == ts.NOT_ELIGIBLE
               for row in comparison["baselines"].values())


def test_present_but_blank_primary_key_fails_closed_without_fallback(tmp_path):
    """R11 P1-B: blank/null completed_at is present-but-invalid, never absent."""
    import json
    from datetime import timedelta

    root = tmp_path / "coordination"
    for bad, expected_flag in (("", "EMPTY_TIMESTAMP"), ("   ", "EMPTY_TIMESTAMP"),
                               (None, "NULL_TIMESTAMP")):
        payload = {
            "schema": ts.CORE_HOST_HEARTBEAT_SCHEMA_V2,
            "completed_at": bad,
            "started_at": _iso(MOMENT - timedelta(seconds=5)),
            "status": "CYCLE_COMPLETED",
            "pid": 3460,
        }
        (root / "runtime").mkdir(parents=True, exist_ok=True)
        (root / "runtime" / "aep-core-host.heartbeat.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        row = _core_sample(_sample(root))
        assert row["is_observed"] is False and row["value"] is None
        assert {"PRIMARY_TIMESTAMP_INVALID", expected_flag}.issubset(set(row["quality_flags"]))
        assert row["timestamp_source"] == "completed_at"
        assert "START_TIME_FALLBACK" not in row["quality_flags"]
