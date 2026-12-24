"""Adversarial tests for v0.7.29 telemetry sampling and baseline evaluation."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from agent_evolution_protocol.coordination import forecast_baseline as fb
from agent_evolution_protocol.coordination import telemetry_sampler as ts


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _samples(count, *, value=10.0, metric="heartbeat_gap_seconds", agent="agent-a", start=None):
    base = start or datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
    return [
        {
            "schema": ts.SCHEMA,
            "series_id": f"{agent}.{metric}",
            "agent_id": agent,
            "metric": metric,
            "sample_time": ts.iso_utc(base + timedelta(seconds=60 * i)),
            "observed_at": ts.iso_utc(base + timedelta(seconds=60 * i + 1)),
            "interval_seconds": 60,
            "value": value + (i % 3),
            "unit": "seconds",
            "source_event_watermark": f"w{i}",
            "quality_flags": [],
            "is_observed": True,
            "inactive_gap": False,
        }
        for i in range(count)
    ]


def test_advisory_only_constants_never_grant_execution():
    assert ts.ADVISORY_ONLY is True
    assert ts.EXECUTION_AUTHORIZED is False
    assert ts.WRITES_LEDGER is False
    assert ts.MUTATES_STATE_MACHINE is False
    assert ts.TRIGGERS_DISPATCH is False
    assert fb.EXECUTION_AUTHORIZED is False


def test_bucket_alignment_utc():
    moment = datetime(2026, 12, 24, 0, 0, 37, tzinfo=timezone.utc)
    assert ts.bucket_start(moment) == datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
    assert ts.iso_utc(ts.bucket_start(moment)) == "2026-12-24T00:00:00.000000+00:00"


def test_missing_is_never_zero(tmp_path):
    root = tmp_path / "coordination"
    moment = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    result = ts.sample_bucket(root, now=moment, store_dir=tmp_path / "store", persist=False)
    assert result["health"]["status"] == "HEALTHY"
    assert result["health"]["samples_emitted"] == 1
    # Explicit inactive_gap marker, never a fake numeric zero
    marker = result["samples"][0]
    assert marker["metric"] == "inactive_gap"
    assert marker["value"] is None
    assert marker["is_observed"] is False
    assert marker["inactive_gap"] is True
    assert "NO_SOURCE_DATA" in marker["quality_flags"]


def test_heartbeat_and_presence_age_grouped_by_agent(tmp_path):
    root = tmp_path / "coordination"
    moment = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    _write_json(root / "runtime" / "aep-core.heartbeat.json", {
        "at": ts.iso_utc(moment - timedelta(seconds=42)), "status": "HEALTHY",
    })
    _write_json(root / "presence" / "agents" / "workbuddy.json", {
        "agent": "workbuddy", "state": "stale",
        "observed_at": ts.iso_utc(moment - timedelta(seconds=120)),
    })
    result = ts.sample_bucket(root, now=moment, store_dir=tmp_path / "store", persist=False)
    by_series = {s["series_id"]: s for s in result["samples"]}
    assert by_series["aep-core.heartbeat_gap_seconds"]["value"] == pytest.approx(42, abs=0.2)
    assert by_series["workbuddy.presence_age_seconds"]["value"] == pytest.approx(120, abs=0.2)
    assert "PRESENCE_STALE" in by_series["workbuddy.presence_age_seconds"]["quality_flags"]
    assert result["health"]["observed_samples"] == 2


def test_late_events_are_not_backfilled(tmp_path):
    root = tmp_path / "coordination"
    store = tmp_path / "store"
    t0 = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    # First bucket has no wake events -> missing, not zero
    first = ts.sample_bucket(root, now=t0, store_dir=store)
    assert all(not s["is_observed"] for s in first["samples"])
    # A late event for the old bucket appears during the second bucket
    _write_jsonl(root / "wake_log.jsonl", [{
        "at": ts.iso_utc(t0 - timedelta(seconds=10)), "status": "ok", "to": "workbuddy",
    }])
    second = ts.sample_bucket(root, now=t0 + timedelta(seconds=60), store_dir=store)
    assert all(s["metric"] != "wake_success_ratio" for s in second["samples"])  # no backfill
    rows = ts.load_samples(store)
    assert all(s["metric"] != "wake_success_ratio" for s in rows)


def test_wake_success_ratio_and_quota_count_bucket_scoped(tmp_path):
    root = tmp_path / "coordination"
    moment = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    _write_jsonl(root / "wake_log.jsonl", [
        {"at": ts.iso_utc(moment - timedelta(seconds=10)), "status": "ok", "to": "qoder"},
        {"at": ts.iso_utc(moment - timedelta(seconds=5)), "status": "missing-adapter", "to": "qoder"},
        {"at": ts.iso_utc(moment - timedelta(seconds=3600)), "status": "ok", "to": "qoder"},
    ])
    _write_jsonl(root / "runtime" / "events.jsonl", [
        {"ts": ts.iso_utc(moment - timedelta(seconds=8)), "type": "quota", "actor": "qoder",
         "data": {"signal": "QUOTA_EXHAUSTED"}},
    ])
    result = ts.sample_bucket(root, now=moment, store_dir=tmp_path / "store", persist=False)
    by_series = {s["series_id"]: s for s in result["samples"]}
    assert by_series["qoder.wake_success_ratio"]["value"] == pytest.approx(0.5)
    assert "LATE_EVENT_NOT_BACKFILLED" in by_series["qoder.wake_success_ratio"]["quality_flags"]
    assert by_series["qoder.quota_exhausted_count"]["value"] == 1.0


def test_delivery_latency_p50_p90_and_audit_gap(tmp_path):
    root = tmp_path / "coordination"
    moment = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    _write_jsonl(root / "delivery_audit.jsonl", [
        {"at": ts.iso_utc(moment - timedelta(seconds=15)), "to": "workbuddy", "latency_ms": 120},
        {"at": ts.iso_utc(moment - timedelta(seconds=12)), "to": "workbuddy", "latency_ms": 480},
        {"at": ts.iso_utc(moment - timedelta(seconds=10)), "to": "workbuddy", "latency_ms": 900},
    ])
    result = ts.sample_bucket(root, now=moment, store_dir=tmp_path / "store", persist=False)
    by_series = {s["series_id"]: s for s in result["samples"]}
    assert by_series["workbuddy.delivery_latency_p50_ms"]["value"] == pytest.approx(480)
    assert by_series["workbuddy.delivery_latency_p90_ms"]["value"] == pytest.approx(816)
    assert by_series["global.delivery_audit_gap_seconds"]["value"] == pytest.approx(10, abs=0.2)


def test_inactive_gap_mask_not_zero_filled(tmp_path):
    root = tmp_path / "coordination"
    moment = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    result = ts.sample_bucket(root, now=moment, store_dir=tmp_path / "store", persist=False)
    assert len(result["samples"]) == 1
    assert result["samples"][0]["inactive_gap"] is True
    assert result["samples"][0]["value"] is None  # no numeric zero invented for idle window


def test_unreadable_source_degrades_collector_health_not_agent_health(tmp_path):
    root = tmp_path / "coordination"
    moment = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    (root / "runtime").mkdir(parents=True)
    (root / "runtime" / "aep-broken.heartbeat.json").write_text("{bad json", encoding="utf-8")
    result = ts.sample_bucket(root, now=moment, store_dir=tmp_path / "store", persist=False)
    assert result["health"]["status"] == "DEGRADED"
    assert result["health"]["sources_unreadable"]
    assert result["health"]["advisory_only"] is True


def test_series_stage_thresholds_and_missing_ratio():
    assert ts.series_status(_samples(31))["stage"] == "INSUFFICIENT_HISTORY"
    assert ts.series_status(_samples(32))["stage"] == "SMOKE_ONLY"
    assert ts.series_status(_samples(128))["stage"] == "SHADOW_ELIGIBLE"
    assert ts.series_status(_samples(256))["stage"] == "COMPARISON_ELIGIBLE"
    three_cycles = []
    for cycle in range(3):
        start = datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc) + timedelta(hours=cycle * 6)
        three_cycles.extend(_samples(170, start=start))
    status = ts.series_status(three_cycles)
    assert status["active_windows"] == 3
    assert status["stage"] == "GO_ELIGIBLE"
    assert status["risk_conclusion_allowed"] is True
    assert ts.series_status(_samples(500))["stage"] == "MORE_CYCLES_REQUIRED"
    mixed = _samples(40) + [dict(s, is_observed=False, value=None, quality_flags=["NO_SOURCE_DATA"]) for s in _samples(5)]
    assert "DATA_QUALITY_REJECTED" in ts.series_status(mixed)["quality_flags"]


def test_load_samples_dedupes_same_bucket_and_sorts(tmp_path):
    rows = _samples(3)
    _write_jsonl(tmp_path / "samples.jsonl", [rows[1], rows[0], rows[1]])
    loaded = ts.load_samples(tmp_path)
    assert [r["sample_time"] for r in loaded] == [rows[0]["sample_time"], rows[1]["sample_time"]]


def test_audit_separates_collector_from_agent(tmp_path):
    root = tmp_path / "coordination"
    store = tmp_path / "telemetry"
    moment = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    ts.sample_bucket(root, now=moment, store_dir=store)
    report = ts.audit_telemetry(root, store_dir=store, now=moment)
    assert report["collector_healthy"] is True
    assert report["stale_telemetry"] is False
    assert report["not_observed_fact"] is True
    stale = ts.audit_telemetry(root, store_dir=store, now=moment + timedelta(minutes=10))
    assert stale["collector_healthy"] is False
    assert stale["stale_telemetry"] is True


def test_baseline_backtest_no_future_leakage_and_metrics():
    values = [10.0 + (i % 5) for i in range(60)]
    samples = [{"sample_time": f"t{i}", "is_observed": True, "value": v} for i, v in enumerate(values)]
    result = fb.rolling_origin_backtest(samples, baseline="rolling_median", min_history=32, horizon=3)
    assert result["evaluated"] is True
    assert result["no_future_leakage"] is True
    assert result["metrics"]["mae"] >= 0
    assert result["metrics"]["coverage_p10_p90"] >= 0
    assert result["advisory_only"] is True


def test_baseline_insufficient_history_never_evaluates():
    result = fb.rolling_origin_backtest(_samples(20), min_history=32)
    assert result["evaluated"] is False
    assert result["reason"] == "INSUFFICIENT_HISTORY"


def test_seasonal_naive_requires_periodic_evidence():
    with pytest.raises(fb.BaselineError):
        fb.predict_seasonal_naive([1.0 + i * 0.01 for i in range(40)], horizon=2)
    periodic = [float(i % 4) * 10 for i in range(40)]
    preds = fb.predict_seasonal_naive(periodic, horizon=4)
    assert len(preds) == 4
    assert [p["p50"] for p in preds] == [0.0, 10.0, 20.0, 30.0]


def test_advisory_signal_requires_collector_and_independent_health():
    preds = [{"p10": 10, "p50": 15, "p90": 40}, {"p10": 20, "p50": 30, "p90": 60}]
    blocked = fb.advisory_signal(preds, metric="heartbeat_gap_seconds",
                                 independent_health_ok=False, collector_healthy=False)
    assert blocked["risk_signal"] == "COLLECTOR_UNHEALTHY"
    signal = fb.advisory_signal(preds, metric="heartbeat_gap_seconds",
                                independent_health_ok=False, collector_healthy=True, threshold=35)
    assert signal["risk_signal"] == "POSSIBLE_LIVENESS_DEGRADATION"
    assert signal["execution_authorized"] is False
    safe = fb.advisory_signal(preds, metric="heartbeat_gap_seconds",
                              independent_health_ok=True, collector_healthy=True, threshold=35)
    assert safe["risk_signal"] == "NONE"


def test_sample_bucket_persists_append_only(tmp_path):
    root = tmp_path / "coordination"
    store = tmp_path / "telemetry"
    moment = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    _write_json(root / "runtime" / "aep-core.heartbeat.json", {"at": ts.iso_utc(moment - timedelta(seconds=10))})
    ts.sample_bucket(root, now=moment, store_dir=store)
    ts.sample_bucket(root, now=moment + timedelta(seconds=60), store_dir=store)
    assert len(ts.load_samples(store)) == 2
    assert len((store / "sampler_health.jsonl").read_text(encoding="utf-8").strip().splitlines()) == 2


def test_parser_and_handle(tmp_path):
    args = ts.build_parser().parse_args([
        "--coord-root", str(tmp_path), "sample", "--store-dir", str(tmp_path / "store"), "--dry-run",
    ])
    result = ts.handle(args)
    assert result["health"]["advisory_only"] is True
