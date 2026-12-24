"""Phase C adversarial tests AT14..AT24 (ChatGPT + Google review closure)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

from agent_evolution_protocol.coordination import forecast_artifact as fa
from agent_evolution_protocol.coordination import telemetry_sampler as ts
from agent_evolution_protocol.coordination import timesfm_advisory as ta
from agent_evolution_protocol.coordination import timesfm_worker as tw


def _series(count: int, *, metric="heartbeat_gap_seconds", agent="aep-core",
            value=10.0, start=None, regime=None) -> list[dict]:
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
            "regime_key": regime or "default",
        }
        for i in range(count)
    ]


def _fake_worker(path):
    path.write_text(
        "import json,sys\n"
        "print(json.dumps({'ready':True,'model_revision':'timesfm-2.5-200m'}),flush=True)\n"
        "req=json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'predictions':[{'p10':9.0,'p50':11.0,'p90':14.0} for _ in range(int(req['horizon']))],"
        "'model_revision':'timesfm-2.5-200m','snapshot_hash':req['snapshot_hash']}),flush=True)\n",
        encoding="utf-8",
    )
    return path


def _good_report():
    rows = _series(140)
    script = _fake_worker(ts.Path(__import__("tempfile").gettempdir()) / "aep_phase_c_worker.py")
    report = ta.analyze(rows, python_executable=sys.executable, worker_script=script)
    assert report["status"] == "MODEL_ADVISORY"
    # Explicitly bind a known weights hash for consumer verification.
    report["model_weights_hash"] = "sha256:weights-001"
    return report


def _policy(report, **overrides):
    return {
        "source_snapshot_hash": report["source_snapshot_hash"],
        "model_revision": "timesfm-2.5-200m",
        "model_weights_hash": "sha256:weights-001",
        "inference_config_hash": report["inference_config_hash"],
        "baseline_allowed": False,
        **overrides,
    }


def _tamper(raw: bytes, *, envelope_key=None, payload_key=None, value=None):
    doc = json.loads(raw.decode("utf-8"))
    if envelope_key:
        doc["envelope"][envelope_key] = value
    if payload_key:
        doc["payload"][payload_key] = value
    return (json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def test_at14_forecast_payload_tamper_rejected():
    report = _good_report()
    raw = fa.build_artifact(report, model_weights_hash="sha256:weights-001")
    bad = _tamper(raw, payload_key="predictions", value=[{"p10": 0, "p50": 999999, "p90": 999999}])
    with pytest.raises(fa.ForecastArtifactError, match="FORECAST_TAMPERED"):
        fa.consume_forecast_artifact(bad, expected_policy=_policy(report))


def test_at15_source_snapshot_mismatch_rejected():
    report = _good_report()
    raw = fa.build_artifact(report, model_weights_hash="sha256:weights-001")
    with pytest.raises(fa.ForecastArtifactError, match="FORECAST_SOURCE_SNAPSHOT_MISMATCH"):
        fa.consume_forecast_artifact(raw, expected_policy=_policy(report, source_snapshot_hash="other"))


def test_at16_model_revision_and_weights_mismatch_rejected():
    report = _good_report()
    raw = fa.build_artifact(report, model_weights_hash="sha256:weights-001")
    with pytest.raises(fa.ForecastArtifactError, match="FORECAST_MODEL_REVISION_MISMATCH"):
        fa.consume_forecast_artifact(raw, expected_policy=_policy(report, model_revision="timesfm-3.0"))
    with pytest.raises(fa.ForecastArtifactError, match="FORECAST_MODEL_REVISION_MISMATCH"):
        fa.consume_forecast_artifact(raw, expected_policy=_policy(report, model_weights_hash="sha256:other"))
    unbound = fa.build_artifact(report, model_weights_hash="")
    with pytest.raises(fa.ForecastArtifactError, match="weights_unbound"):
        fa.consume_forecast_artifact(unbound, expected_policy=_policy(report, model_weights_hash=""))


def test_at17_consumer_toctou_uses_verified_bytes(tmp_path):
    report = _good_report()
    raw = fa.build_artifact(report, model_weights_hash="sha256:weights-001")
    path = tmp_path / "forecast.json"
    path.write_bytes(raw)
    validated = fa.consume_forecast_file(path, expected_policy=_policy(report))
    # Replace the file AFTER validation; consumer retains only the verified bytes.
    path.write_bytes(_tamper(raw, payload_key="status", value="TAMPERED"))
    assert validated["schema"] == fa.VALIDATED_SCHEMA
    assert validated["execution_authorized"] is False
    assert validated["status"] == "MODEL_ADVISORY"


def test_at18_valid_hash_but_stale_report_rejected():
    report = _good_report()
    raw = fa.build_artifact(report, model_weights_hash="sha256:weights-001")
    future = ts.parse_ts(report["generated_at"]) + timedelta(hours=2)
    with pytest.raises(fa.ForecastArtifactError, match="FORECAST_STALE"):
        fa.consume_forecast_artifact(raw, expected_policy=_policy(report), now=future)


@pytest.mark.parametrize("positions", [[50], [50, 51, 52], [0], [139]])
def test_at19_missing_bucket_positions_segment_without_imputation(positions):
    rows = _series(140)
    for i in positions:
        rows[i]["is_observed"] = False
        rows[i]["value"] = None
        rows[i]["quality_flags"] = ["NO_EVENT_IN_WINDOW"]
    segments = ts.segment_series(rows)
    for seg in segments:
        assert all(r["is_observed"] for r in seg["rows"])
        assert all(r["value"] is not None for r in seg["rows"])
    observed_total = sum(len(s["rows"]) for s in segments)
    assert observed_total == 140 - len(positions)


def test_at20_inactive_gap_segmentation_never_crosses():
    rows = _series(140)
    rows[70]["is_observed"] = False
    rows[70]["value"] = None
    rows[70]["inactive_gap"] = True
    rows[70]["quality_flags"] = ["INACTIVE_GAP"]
    segments = ts.segment_series(rows)
    assert len(segments) == 2
    assert segments[0]["end"] == rows[69]["sample_time"]
    assert segments[1]["start"] == rows[71]["sample_time"]
    result = ta.analyze(rows, baseline_only=True)
    assert result["segment_start"] == rows[71]["sample_time"]
    assert result["excluded_buckets"] >= 70


def test_at21_collector_outage_not_agent_failure():
    result = ta.analyze(_series(140), collector_healthy=False)
    assert result["status"] == "STALE_TELEMETRY"
    assert result["reason"] == "COLLECTOR_UNHEALTHY"
    assert result["execution_started"] is False


def test_at22_late_event_replay_no_future_leakage(tmp_path):
    root = tmp_path / "coordination"
    store = tmp_path / "telemetry"
    t0 = datetime(2026, 12, 24, 0, 0, 30, tzinfo=timezone.utc)
    ts.sample_bucket(root, now=t0, store_dir=store)
    ts.sample_bucket(root, now=t0 + timedelta(seconds=60), store_dir=store)
    (root / "wake_log.jsonl").parent.mkdir(parents=True, exist_ok=True)
    (root / "wake_log.jsonl").write_text(
        json.dumps({"at": ts.iso_utc(t0 - timedelta(seconds=5)), "status": "ok", "to": "qoder"}) + "\n",
        encoding="utf-8",
    )
    ts.sample_bucket(root, now=t0 + timedelta(seconds=120), store_dir=store)
    rows = ts.load_samples(store)
    assert len(rows) == 3
    assert all(r["metric"] == "inactive_gap" and r["value"] is None for r in rows)
    assert all(r["metric"] != "wake_success_ratio" for r in rows)


@pytest.mark.parametrize("payload", [
    {"predictions": [{"p10": 1.0, "p50": float("nan"), "p90": 3.0}]},
    {"predictions": [{"p10": 1.0, "p50": 2.0, "p90": float("inf")}]},
    {"predictions": [{"p10": 9.0, "p50": 1.0, "p90": 14.0}]},
])
def test_at23_quantile_anomalies_rejected(payload):
    with pytest.raises(ValueError, match="INVALID_FORECAST"):
        tw._normalise_predictions(payload, 1)


def test_at24_nested_malicious_content_filtered(tmp_path):
    path = _fake_worker(tmp_path / "inject_worker.py")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        ta.fb, "advisory_signal",
        lambda *a, **kw: {"risk_signal": "SUSPECTED_STALL", "recommended_advisories": [
            {"nested": ["REVIEW_DELIVERY_AUDIT", "cmd.exe /c powershell.exe -EncodedCommand AAA"]},
        ]},
    )
    try:
        result = ta.analyze(_series(140), python_executable=sys.executable, worker_script=path)
    finally:
        monkeypatch.undo()
    assert result["safety_gate_blocked"] is True
    assert not any("powershell" in str(x).lower() for x in result["recommended_advisories"])


def test_at25_envelope_forgery_rejected_by_independent_hmac():
    report = _good_report()
    key = "aep-local-consumer-secret-key"
    raw = fa.build_artifact(report, model_weights_hash="sha256:weights-001", signing_key=key)
    policy = _policy(report, hmac_key=key)
    assert fa.consume_forecast_artifact(raw, expected_policy=policy).signature_verified is True
    # Attacker edits payload AND recomputes every internal hash; no HMAC key -> reject.
    doc = json.loads(raw.decode("utf-8"))
    doc["payload"]["predictions"] = [{"p10": 0, "p50": 999999, "p90": 999999}]
    doc["envelope"]["forecast_payload_hash"] = fa.sha256_json(doc["payload"])
    forged = (json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    with pytest.raises(fa.ForecastArtifactError, match="FORECAST_ENVELOPE_FORGERY"):
        fa.consume_forecast_artifact(forged, expected_policy=policy)
    # Unsigned envelope is rejected when consumer requires an independent trust root.
    unsigned = fa.build_artifact(report, model_weights_hash="sha256:weights-001")
    with pytest.raises(fa.ForecastArtifactError, match="FORECAST_ENVELOPE_FORGERY"):
        fa.consume_forecast_artifact(unsigned, expected_policy=policy)


def test_validated_advisory_cannot_be_forged_outside_consumer():
    with pytest.raises(fa.ForecastArtifactError, match="VALIDATED_ADVISORY_FORGERY"):
        fa.ValidatedAdvisory(
            schema=fa.VALIDATED_SCHEMA, advisory_only=True, execution_authorized=False,
            not_observed_fact=True, report_id="fake", model_revision="timesfm-2.5-200m",
            model_weights_hash="x", source_snapshot_hash="y", predictions=[],
            recommended_advisories=["EXECUTE"], evidence_class="MODEL_PREDICTION",
            status="MODEL_ADVISORY", trust_root="HMAC", signature_verified=True,
        )


def test_regime_mixed_rejected():
    rows = _series(70, regime="openai|uia")
    rows.extend(_series(70, start=datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=70),
                        regime="google|cdp"))
    result = ta.analyze(rows, baseline_only=True)
    assert result["status"] == "REGIME_MIXED"
    assert result["regime_key"] == "MIXED"
