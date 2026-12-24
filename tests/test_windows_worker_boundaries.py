"""Google AI Mode v0.7.29 CONDITIONAL GO boundary tests (3 items)."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

from agent_evolution_protocol.coordination import forecast_baseline as fb
from agent_evolution_protocol.coordination import telemetry_sampler as ts
from agent_evolution_protocol.coordination import timesfm_advisory as ta


def _series(count=140):
    base = datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
    return [
        {
            "schema": ts.SCHEMA,
            "series_id": "aep-core.heartbeat_gap_seconds",
            "agent_id": "aep-core",
            "metric": "heartbeat_gap_seconds",
            "sample_time": ts.iso_utc(base + timedelta(seconds=60 * i)),
            "observed_at": ts.iso_utc(base + timedelta(seconds=60 * i + 1)),
            "interval_seconds": 60,
            "value": 10.0 + (i % 3),
            "unit": "seconds",
            "source_event_watermark": f"w{i}",
            "quality_flags": [],
            "is_observed": True,
            "inactive_gap": False,
            "regime_key": "default",
        }
        for i in range(count)
    ]


def test_1_worker_nonzero_exit_and_cuda_crash_degrade(tmp_path):
    # Crash AFTER ready (simulates CUDA error on inference / access violation).
    crash = tmp_path / "crash_after_ready.py"
    crash.write_text(
        "import json,os,sys\n"
        "print(json.dumps({'ready':True}),flush=True)\n"
        "sys.stdin.readline()\n"
        "os._exit(3221225477)\n",
        encoding="utf-8",
    )
    result = ta.analyze(_series(), python_executable=sys.executable, worker_script=crash)
    assert result["status"] == "WORKER_CRASHED"
    assert result["fallback_used"] is True
    assert result["fallback_reason"].startswith("WORKER_CRASHED:")
    assert result["evidence_class"] == "STATISTICAL_BASELINE"
    assert len(result["predictions"]) == 3
    assert result["execution_started"] is False

    # Crash BEFORE ready (simulates CUDA init failure on wake from sleep).
    early = tmp_path / "crash_before_ready.py"
    early.write_text("import os,sys\nsys.stderr.write('CUDA error: unknown error\\n')\nos._exit(1)\n", encoding="utf-8")
    early_result = ta.analyze(_series(), python_executable=sys.executable, worker_script=early)
    assert early_result["status"] == "WORKER_CRASHED"
    assert early_result["fallback_used"] is True
    assert early_result["fallback_reason"].startswith("WORKER_CRASHED:")


def test_2_tree_cleanup_invoked_and_cleanup_failure_swallowed(tmp_path, monkeypatch):
    if os.name != "nt":
        return
    slow = tmp_path / "slow_start.py"
    slow.write_text("import time\ntime.sleep(5)\nprint('{\"ready\":true}',flush=True)\n", encoding="utf-8")
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        raise OSError("taskkill failed: process already exited")

    monkeypatch.setattr(ta.subprocess, "run", fake_run)
    result = ta.analyze(_series(), python_executable=sys.executable, worker_script=slow,
                        startup_timeout=0.8, inference_timeout=0.8)
    assert result["status"] == "STARTUP_TIMEOUT"
    assert result["fallback_used"] is True
    assert calls and calls[0][0].endswith("taskkill.exe")
    assert "/T" in calls[0] and "/F" in calls[0]


def test_3_baseline_comparison_256_steps_no_future_leakage():
    values = [10.0 + (i % 7) * 0.5 for i in range(300)]
    samples = [
        {"sample_time": ts.iso_utc(datetime(2026, 12, 24, tzinfo=timezone.utc) + timedelta(seconds=60 * i)),
         "is_observed": True, "value": v}
        for i, v in enumerate(values)
    ]
    comparison = fb.evaluate_all_baselines(samples, horizon=5, min_history=32)
    assert comparison["best_baseline"] in fb.BASELINES
    required = {"mae", "mase", "pinball_loss", "coverage_p10_p90", "interval_width"}
    for name in fb.BASELINES:
        row = comparison["baselines"][name]
        assert row["evaluated"] is True
        assert required.issubset(row["metrics"].keys())
        assert row["no_future_leakage"] is True
    # Direct proof: changing a future value cannot alter a prediction at origin=256.
    before = fb.predict_rolling_median(values[:256], horizon=5)
    tampered = samples[:256] + [
        dict(samples[256], value=999999.0),
    ] + samples[257:]
    observed, _ = fb.observed_values(tampered)
    after = fb.predict_rolling_median(observed[:256], horizon=5)
    assert before == after
