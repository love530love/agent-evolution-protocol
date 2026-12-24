"""Adversarial tests for v0.7.29 TimesFM 2.5 advisory-only layer."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone

import pytest

from agent_evolution_protocol.coordination import telemetry_sampler as ts
from agent_evolution_protocol.coordination import timesfm_advisory as ta
from agent_evolution_protocol.coordination import timesfm_worker as tw


def _series(count: int, *, value: float = 10.0, start: datetime | None = None,
            metric: str = "heartbeat_gap_seconds", agent: str = "aep-core") -> list[dict]:
    base = start or datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
    return [
        {
            "schema": ts.SCHEMA,
            "series_id": f"{agent}.{metric}",
            "agent_id": agent,
            "metric": metric,
            "sample_time": ts.iso_utc(base + __import__("datetime").timedelta(seconds=60 * i)),
            "observed_at": ts.iso_utc(base + __import__("datetime").timedelta(seconds=60 * i + 1)),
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


def _fake_worker(path, *, mode="ok"):
    body = {
        "ok": """
import json,sys
print(json.dumps({"ready":True,"model_revision":"timesfm-2.5-200m"}),flush=True)
req=json.loads(sys.stdin.readline())
h=int(req["horizon"])
print(json.dumps({"predictions":[{"p10":9.0,"p50":11.0,"p90":14.0} for _ in range(h)],
                  "model_revision":"timesfm-2.5-200m","snapshot_hash":req["snapshot_hash"]}),flush=True)
""",
        "nan": """
import json,sys
print(json.dumps({"ready":True}),flush=True)
req=json.loads(sys.stdin.readline())
print(json.dumps({"predictions":[{"p10":1.0,"p50":float('nan'),"p90":3.0}],
                  "snapshot_hash":req["snapshot_hash"]}),flush=True)
""",
        "crossing": """
import json,sys
print(json.dumps({"ready":True}),flush=True)
req=json.loads(sys.stdin.readline())
print(json.dumps({"predictions":[{"p10":9.0,"p50":1.0,"p90":14.0}],
                  "snapshot_hash":req["snapshot_hash"]}),flush=True)
""",
        "mismatch": """
import json,sys
print(json.dumps({"ready":True}),flush=True)
sys.stdin.readline()
print(json.dumps({"predictions":[{"p10":1.0,"p50":2.0,"p90":3.0}],"snapshot_hash":"deadbeef"}),flush=True)
""",
        "slow_startup": """
import time
time.sleep(3)
print('{"ready":true}',flush=True)
""",
        "slow_infer": """
import json,sys,time
print(json.dumps({"ready":True}),flush=True)
sys.stdin.readline()
time.sleep(3)
print('{"predictions":[]}',flush=True)
""",
    }[mode]
    path.write_text(body, encoding="utf-8")
    return path


def test_advisory_only_constants():
    assert ta.ADVISORY_ONLY is True
    assert ta.EXECUTION_AUTHORIZED is False
    assert ta.WRITES_LEDGER is False
    assert ta.MUTATES_STATE_MACHINE is False
    assert ta.TRIGGERS_DISPATCH is False
    assert ta.NOT_OBSERVED_FACT is True
    assert ta.NOT_EXECUTION_AUTHORITY is True
    assert ta.EVIDENCE_CLASS_MODEL == "MODEL_PREDICTION"


def test_timesfm_3_license_hard_blocked_without_spawning():
    result = ta.analyze(_series(140), model_id="google/timesfm-3.0-200m",
                        python_executable=sys.executable)
    assert result["status"] == "LICENSE_VIOLATION_BLOCKED"
    assert result["execution_started"] is False
    assert tw.license_check("google/timesfm-3.0-200m") == "LICENSE_VIOLATION_BLOCKED"
    assert tw.license_check(tw.ALLOWED_MODEL_ID) == "OK"


def test_insufficient_history_and_smoke_only():
    assert ta.analyze(_series(20))["status"] == "INSUFFICIENT_HISTORY"
    smoke = ta.analyze(_series(40), baseline_only=False)
    assert smoke["status"] == "SMOKE_ONLY"
    assert smoke["reason"] == "INSUFFICIENT_HISTORY_FOR_RISK_CONCLUSION"
    assert smoke["fallback_used"] is True


def test_stale_collector_and_bad_data_quality():
    assert ta.analyze(_series(140), collector_healthy=False)["status"] == "STALE_TELEMETRY"
    # Segmentation: an unexplained missing bucket splits the series, never imputed.
    rows = _series(140)
    rows[5]["is_observed"] = False
    rows[5]["value"] = None
    rows[5]["quality_flags"] = ["NO_SOURCE_DATA"]
    segmented = ta.analyze(rows)
    assert segmented["excluded_buckets"] >= 1
    assert segmented["segment_start"] == rows[6]["sample_time"]
    # Explicit OBSERVATION_MISSING inside the inference segment rejects outright.
    explicit = _series(140)
    explicit[139]["quality_flags"] = ["OBSERVATION_MISSING"]
    assert ta.analyze(explicit)["status"] == "DATA_QUALITY_REJECTED"


def test_irregular_and_distribution_shift():
    rows = _series(140)
    rows[99]["sample_time"] = rows[10]["sample_time"]
    segmented = ta.analyze(rows)
    assert segmented["excluded_buckets"] >= 1
    assert segmented["stage"] == "SMOKE_ONLY"  # no risk conclusion from split tail
    # Non-grid timestamps inside the final segment are rejected.
    off_grid = _series(140)
    for row in off_grid[100:]:
        row["sample_time"] = ts.iso_utc(ts.parse_ts(row["sample_time"]) + __import__("datetime").timedelta(seconds=30))
    assert ta.analyze(off_grid)["status"] == "IRREGULAR_SERIES"
    jump = _series(140)
    jump[-1]["value"] = 10000.0
    assert ta.analyze(jump)["status"] == "DISTRIBUTION_SHIFT_SUSPECTED"


def test_baseline_only_never_claims_model_prediction():
    result = ta.analyze(_series(140), baseline_only=True)
    assert result["status"] == "BASELINE_ONLY"
    assert result["evidence_class"] == "STATISTICAL_BASELINE"
    assert result["fallback_used"] is True
    assert result["model_version"] == "baseline"
    assert len(result["predictions"]) == 3


def test_missing_venv_degrades_to_baseline(tmp_path):
    result = ta.analyze(_series(140), python_executable=tmp_path / "nonexistent-python.exe")
    assert result["status"] == "MODEL_UNAVAILABLE"
    assert result["fallback_used"] is True
    assert result["evidence_class"] == "STATISTICAL_BASELINE"
    assert result["execution_started"] is False


def test_real_two_phase_worker_protocol_success(tmp_path):
    script = _fake_worker(tmp_path / "worker.py", mode="ok")
    result = ta.analyze(_series(140), python_executable=sys.executable, worker_script=script)
    assert result["status"] == "MODEL_ADVISORY"
    assert result["evidence_class"] == "MODEL_PREDICTION"
    assert result["fallback_used"] is False
    assert result["model_license"] == "Apache-2.0"
    assert result["model_version"] == "timesfm-2.5-200m"
    assert len(result["predictions"]) == 3
    assert result["predictions"][0]["p50"] == 11.0
    assert result["execution_started"] is False
    assert result["execution_authorized"] is False


@pytest.mark.parametrize("mode,expected", [
    ("nan", "INVALID_FORECAST"),
    ("crossing", "INVALID_FORECAST"),
    ("mismatch", "SNAPSHOT_MISMATCH"),
    ("slow_startup", "STARTUP_TIMEOUT"),
    ("slow_infer", "INFERENCE_TIMEOUT"),
])
def test_worker_failures_degrade_to_baseline(tmp_path, mode, expected):
    script = _fake_worker(tmp_path / f"worker_{mode}.py", mode=mode)
    result = ta.analyze(
        _series(140), python_executable=sys.executable, worker_script=script,
        startup_timeout=0.8 if mode == "slow_startup" else 5.0,
        inference_timeout=0.8 if mode == "slow_infer" else 5.0,
    )
    assert result["status"] == expected
    assert result["fallback_used"] is True
    assert result["evidence_class"] == "STATISTICAL_BASELINE"


def test_safety_gate_strips_command_shaped_advisories(tmp_path):
    script = _fake_worker(tmp_path / "worker.py", mode="ok")
    monkeypatch = pytest.MonkeyPatch()
    original = ta.fb.advisory_signal
    monkeypatch.setattr(
        ta.fb, "advisory_signal",
        lambda *a, **kw: {"risk_signal": "SUSPECTED_STALL", "recommended_advisories": [
            "REVIEW_DELIVERY_AUDIT", "powershell.exe -Command Start-Process evil",
        ]},
    )
    try:
        result = ta.analyze(_series(140), python_executable=sys.executable, worker_script=script)
    finally:
        monkeypatch.undo()
    assert result["safety_gate_blocked"] is True
    assert all("powershell" not in text.lower() for text in result["recommended_advisories"])
    assert "REVIEW_DELIVERY_AUDIT" in result["recommended_advisories"]


def test_cli_surface_has_six_commands_and_no_auto_flags():
    parser = ts.build_parser()
    help_text = parser.format_help()
    for cmd in ("status", "audit", "export", "baseline", "timesfm", "report"):
        assert cmd in help_text
    for forbidden in ("--auto-dispatch", "--auto-checkpoint", "--auto-failover", "--apply-risk"):
        assert forbidden not in help_text
    args = parser.parse_args(["--coord-root", ".", "report", "latest"])
    assert args.action == "report"
    assert args.report_action == "latest"
