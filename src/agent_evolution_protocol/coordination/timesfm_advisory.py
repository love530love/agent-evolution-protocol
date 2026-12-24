"""TimesFM 2.5 advisory-only forecast layer (v0.7.29-B).

No execution authority, no state-machine mutation, no auto-dispatch.

Invariants (Google AI Mode + ChatGPT joint contract):

* ``ADVISORY_ONLY = True``, ``EXECUTION_AUTHORIZED = False``.
* ``EVIDENCE_CLASS = "MODEL_PREDICTION"`` only when a real TimesFM 2.5 model
  produced the values; baseline fallback is ``STATISTICAL_BASELINE``.
* ``NOT_OBSERVED_FACT = True`` and ``NOT_EXECUTION_AUTHORITY = True``.
* TimesFM 3.0 non-commercial weights are hard-rejected before any import or
  download attempt (``LICENSE_VIOLATION_BLOCKED``).
* Short-lived child process in isolated ``.tools/timesfm-venv`` with separate
  startup (180s) and inference (10s) budgets; timeout kills the child and
  degrades to a deterministic statistical baseline.
* Never accepts synthetic or random series as real telemetry.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import forecast_artifact
from . import forecast_baseline as fb
from . import telemetry_sampler as ts
from . import timesfm_worker as worker_mod

SCHEMA = "aep-timesfm-advisory-v1"
ADVISORY_ONLY = True
EXECUTION_AUTHORIZED = False
WRITES_LEDGER = False
MUTATES_STATE_MACHINE = False
TRIGGERS_DISPATCH = False
EVIDENCE_CLASS_MODEL = "MODEL_PREDICTION"
EVIDENCE_CLASS_BASELINE = "STATISTICAL_BASELINE"
NOT_OBSERVED_FACT = True
NOT_EXECUTION_AUTHORITY = True

MODEL_LICENSE = "Apache-2.0"
MODEL_VERSION = "timesfm-2.5-200m"
DEFAULT_STARTUP_TIMEOUT_S = 180.0
DEFAULT_INFERENCE_TIMEOUT_S = 10.0
DEFAULT_HORIZON = 3
MIN_SHADOW_STEPS = 128

_COMMAND_SHAPED = __import__("re").compile(
    r"(?:\b(?:pwsh|powershell|cmd|bash|sh|python|python3|node|wscript|cscript)"
    r"(?:\.exe)?\b[\s\"'`]*[-/](?:c|k|e|ec|enc|encodedcommand|command|file)\b)"
    r"|(?:\b(?:invoke-expression|start-process|iex)\b)"
    r"|(?:\b(?:dispatch|wake|schedule|update_claim|execute)\s*\()",
    __import__("re").I,
)


class TimesFMUnavailable(RuntimeError):
    """Raised only for configuration problems; inference failures degrade to baseline."""


def project_timesfm_python() -> Path | None:
    """Locate the isolated project venv; never fall back to global Python."""
    override = os.environ.get("AEP_TIMESFM_VENV_PYTHON", "").strip()
    if override:
        path = Path(override)
        return path if path.is_file() else None
    candidates = [
        Path.cwd() / ".tools" / "timesfm-venv" / "Scripts" / "python.exe",
        Path.cwd() / ".tools" / "timesfm-venv" / "bin" / "python",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def snapshot_hash(series_id: str, values: Sequence[float], watermark: str) -> str:
    payload = json.dumps(
        {"series_id": series_id, "values": [round(float(v), 8) for v in values],
         "watermark": watermark},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ordered_samples(samples: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return sorted(samples, key=lambda r: str(r.get("sample_time", "")))


def _baseline_predictions(values: Sequence[float], horizon: int) -> list[dict[str, float]]:
    try:
        return fb.predict_rolling_median(values, horizon=horizon)
    except fb.BaselineError:
        return fb.predict_last_value(values, horizon=horizon)


def _sanitise_advisories(items: Iterable[str]) -> tuple[list[str], bool]:
    clean: list[str] = []
    blocked = False
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        if _COMMAND_SHAPED.search(text):
            blocked = True
            continue
        clean.append(text[:240])
    return clean, blocked


def _read_line_deadline(stream: Any, sink: queue.Queue, timeout: float) -> str | None:
    try:
        return sink.get(timeout=max(0.05, timeout))
    except queue.Empty:
        return None


def _spawn_reader(stream: Any, sink: queue.Queue) -> threading.Thread:
    def _read() -> None:
        try:
            line = stream.readline()
            sink.put(line if isinstance(line, str) else line.decode("utf-8", errors="replace"))
        except Exception as exc:  # noqa: BLE001
            sink.put(json.dumps({"error": f"WORKER_READ_ERROR:{type(exc).__name__}"}))
    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    return thread


def _terminate_tree(proc: subprocess.Popen) -> str:
    """Best-effort Windows process-tree cleanup; never masks the primary outcome."""
    if proc.poll() is not None:
        return "ALREADY_EXITED"
    if os.name == "nt":
        try:
            done = subprocess.run(
                ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True, timeout=5, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if done.returncode == 0:
                return "TASKKILL_TREE_OK"
        except Exception:  # noqa: BLE001 - cleanup must never raise
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        pass
    return "DIRECT_KILL"


_terminate = _terminate_tree


def run_timesfm_worker(
    *,
    values: Sequence[float],
    horizon: int,
    interval_seconds: int,
    snap_hash: str,
    python_executable: Path | None = None,
    worker_script: Path | None = None,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_S,
    inference_timeout: float = DEFAULT_INFERENCE_TIMEOUT_S,
    model_id: str = worker_mod.ALLOWED_MODEL_ID,
) -> dict[str, Any]:
    """Run the short-lived worker with separate startup/inference budgets."""
    if worker_mod.license_check(model_id) != "OK":
        return {"ok": False, "reason": "LICENSE_VIOLATION_BLOCKED"}
    python = python_executable or project_timesfm_python()
    if python is None:
        return {"ok": False, "reason": "MODEL_UNAVAILABLE: isolated timesfm-venv not installed"}
    worker_script = worker_script or Path(__file__).with_name("timesfm_worker.py")
    try:
        proc = subprocess.Popen(
            [str(python), "-I", "-B", str(worker_script)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except OSError as exc:
        return {"ok": False, "reason": f"MODEL_UNAVAILABLE:{type(exc).__name__}:{exc}"}
    ready_q: queue.Queue = queue.Queue(maxsize=1)
    pred_q: queue.Queue = queue.Queue(maxsize=1)
    try:
        _spawn_reader(proc.stdout, ready_q)
        ready_line = _read_line_deadline(proc.stdout, ready_q, startup_timeout)
        if not ready_line:
            try:
                code = proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                code = None
            _terminate(proc)
            if code is not None and code != 0:
                return {"ok": False, "reason": f"WORKER_CRASHED:{code}"}
            return {"ok": False, "reason": "STARTUP_TIMEOUT"}
        try:
            ready = json.loads(ready_line)
        except json.JSONDecodeError:
            try:
                code = proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                code = None
            _terminate(proc)
            return {"ok": False, "reason": f"WORKER_CRASHED:{code if code is not None else 'INVALID_READY'}"}
        if not ready.get("ready"):
            return {"ok": False, "reason": str(ready.get("error") or "MODEL_UNAVAILABLE")}
        _spawn_reader(proc.stdout, pred_q)
        request = json.dumps({
            "values": list(values), "horizon": horizon,
            "interval_seconds": interval_seconds, "snapshot_hash": snap_hash,
            "model_id": model_id,
        }, ensure_ascii=False)
        try:
            assert proc.stdin is not None
            proc.stdin.write(request + "\n")
            proc.stdin.flush()
            proc.stdin.close()
        except OSError as exc:
            _terminate(proc)
            return {"ok": False, "reason": f"WORKER_IO_ERROR:{type(exc).__name__}"}
        pred_line = _read_line_deadline(proc.stdout, pred_q, inference_timeout)
        if not pred_line:
            try:
                code = proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                code = None
            _terminate(proc)
            if code is not None and code != 0:
                return {"ok": False, "reason": f"WORKER_CRASHED:{code}"}
            return {"ok": False, "reason": "INFERENCE_TIMEOUT"}
        payload = json.loads(pred_line)
        if payload.get("error"):
            return {"ok": False, "reason": str(payload["error"])}
        if payload.get("snapshot_hash") != snap_hash:
            return {"ok": False, "reason": "SNAPSHOT_MISMATCH"}
        return {
            "ok": True,
            "predictions": worker_mod._normalise_predictions(payload, horizon),
            "model_revision": payload.get("model_revision", MODEL_VERSION),
        }
    except (ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "reason": f"INVALID_FORECAST:{exc}"}
    finally:
        _terminate(proc)


def _build_report(
    *,
    series_id: str,
    metric: str,
    status: str,
    reason: str,
    predictions: list[dict[str, float]],
    baseline: dict[str, Any],
    baseline_comparison: dict[str, Any],
    fallback_used: bool,
    model_revision: str,
    sample_steps: int,
    horizon: int,
    evidence_class: str,
    advisories: list[str],
    safety_gate_blocked: bool,
    snapshot: str,
    stage: str,
    now: datetime,
    segment_start: str = "",
    segment_end: str = "",
    excluded_buckets: int = 0,
    regime_key: str = "default",
    model_weights_hash: str = "UNAVAILABLE",
    inference_config_hash: str = "",
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "generated_at": ts.iso_utc(now),
        "series_id": series_id,
        "metric": metric,
        "status": status,
        "reason": reason,
        "stage": stage,
        "model_id": worker_mod.ALLOWED_MODEL_ID if not fallback_used else "rolling_median",
        "model_version": MODEL_VERSION if not fallback_used else "baseline",
        "model_license": MODEL_LICENSE if not fallback_used else "N/A",
        "model_revision": model_revision,
        "sample_steps": sample_steps,
        "forecast_horizon": horizon,
        "predictions": predictions,
        "baseline": baseline,
        "baseline_comparison": baseline_comparison,
        "fallback_used": fallback_used,
        "fallback_reason": "" if not fallback_used else reason,
        "evidence_class": evidence_class,
        "advisory_only": ADVISORY_ONLY,
        "execution_started": False,
        "execution_authorized": EXECUTION_AUTHORIZED,
        "writes_ledger": WRITES_LEDGER,
        "mutates_state_machine": MUTATES_STATE_MACHINE,
        "triggers_dispatch": TRIGGERS_DISPATCH,
        "not_observed_fact": NOT_OBSERVED_FACT,
        "not_execution_authority": NOT_EXECUTION_AUTHORITY,
        "recommended_advisories": advisories,
        "safety_gate_blocked": safety_gate_blocked,
        "source_snapshot_hash": snapshot,
        "segment_start": segment_start,
        "segment_end": segment_end,
        "excluded_buckets": excluded_buckets,
        "regime_key": regime_key,
        "model_weights_hash": model_weights_hash,
        "inference_config_hash": inference_config_hash,
        "missing_semantics": list(ts.MISSING_SEMANTICS),
    }


def analyze(
    samples: Iterable[Mapping[str, Any]],
    *,
    metric: str = "heartbeat_gap_seconds",
    horizon: int = DEFAULT_HORIZON,
    interval_seconds: int = ts.DEFAULT_INTERVAL_SECONDS,
    model_id: str = worker_mod.ALLOWED_MODEL_ID,
    python_executable: Path | None = None,
    worker_script: Path | None = None,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT_S,
    inference_timeout: float = DEFAULT_INFERENCE_TIMEOUT_S,
    collector_healthy: bool = True,
    independent_health_ok: bool | None = None,
    baseline_only: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Produce a fail-closed advisory; never raises for bad telemetry or model state."""
    moment = (now or ts.utc_now()).astimezone(timezone.utc)
    rows = _ordered_samples(samples)
    series_id = str(rows[0].get("series_id", f"global.{metric}")) if rows else f"global.{metric}"
    regimes = sorted({str(r.get("regime_key", "default")) for r in rows})
    regime_key = regimes[0] if len(regimes) == 1 else "MIXED"
    segments = ts.segment_series(rows, interval_seconds=interval_seconds)
    chosen = next((s for s in reversed(segments) if s["rows"]), None)
    segment_rows = chosen["rows"] if chosen else []
    segment_start = chosen["start"] if chosen else ""
    segment_end = chosen["end"] if chosen else ""
    excluded_buckets = max(0, len(rows) - len(segment_rows))
    status_info = ts.series_status(segment_rows, interval_seconds=interval_seconds)
    stage = status_info["stage"]
    values, observed_rows = fb.observed_values(segment_rows)
    snap = snapshot_hash(series_id + "|" + regime_key, values,
                         str(segment_rows[-1].get("source_event_watermark", "")) if segment_rows else "")
    baseline = fb.evaluate_all_baselines(segment_rows, min_history=min(32, max(8, len(values) // 2)))
    baseline_preds = _baseline_predictions(values, horizon) if values else []
    comparison = {"evaluated": False, "reason": "BASELINE_ONLY"}
    weights_hash = "UNAVAILABLE"
    config_hash = forecast_artifact.inference_config_hash(
        horizon, interval_seconds, startup_timeout=startup_timeout, inference_timeout=inference_timeout,
    )

    def finish(status: str, reason: str, preds: list[dict[str, float]], *,
               evidence_class: str = EVIDENCE_CLASS_BASELINE,
               fallback: bool = True, revision: str = "baseline",
               advisories: Sequence[str] = (), blocked: bool = False) -> dict[str, Any]:
        clean, gate_blocked = _sanitise_advisories(advisories)
        return _build_report(
            series_id=series_id, metric=metric, status=status, reason=reason,
            predictions=preds, baseline=baseline, baseline_comparison=comparison,
            fallback_used=fallback, model_revision=revision, sample_steps=len(values),
            horizon=horizon, evidence_class=evidence_class, advisories=clean,
            safety_gate_blocked=blocked or gate_blocked, snapshot=snap,
            stage=stage, now=moment, segment_start=segment_start, segment_end=segment_end,
            excluded_buckets=excluded_buckets, regime_key=regime_key,
            model_weights_hash=weights_hash, inference_config_hash=config_hash,
        )

    if worker_mod.license_check(model_id) != "OK":
        return finish("LICENSE_VIOLATION_BLOCKED", "LICENSE_VIOLATION_BLOCKED", [])
    if not collector_healthy:
        return finish("STALE_TELEMETRY", "COLLECTOR_UNHEALTHY", [])
    if len(regimes) > 1:
        return finish("REGIME_MIXED", "provider_or_delivery_mode_changed", baseline_preds)
    if not rows or len(values) < ts.MIN_SMOKE_STEPS:
        return finish("INSUFFICIENT_HISTORY", stage, [])
    if chosen and chosen["observation_missing"]:
        return finish("DATA_QUALITY_REJECTED", "OBSERVATION_MISSING_in_segment", baseline_preds)
    if any("OBSERVATION_MISSING" in (r.get("quality_flags") or []) for r in segment_rows):
        return finish("DATA_QUALITY_REJECTED", "OBSERVATION_MISSING_in_segment", baseline_preds)
    # IRREGULAR_SERIES: timestamps inside the chosen segment must sit on the regular grid.
    times = [ts.parse_ts(r.get("sample_time")) for r in segment_rows]
    if any(t is None for t in times):
        return finish("IRREGULAR_SERIES", "unparseable_sample_time", baseline_preds)
    for prev, curr in zip(times, times[1:]):
        if prev and curr:
            delta = (curr - prev).total_seconds()
            if delta <= 0 or abs(delta - interval_seconds) > 0.01 * interval_seconds:
                return finish("IRREGULAR_SERIES", "irregular_or_duplicate_sample_time", baseline_preds)
    # DISTRIBUTION_SHIFT_SUSPECTED: conservative jump check on the observed tail.
    recent = values[-min(8, len(values)):]
    med = fb._quantile(recent[:-1], 0.5) if len(recent) > 1 else recent[-1]
    if med > 0 and recent[-1] > med * 8.0:
        return finish("DISTRIBUTION_SHIFT_SUSPECTED", "unexplained_tail_jump", baseline_preds)
    if stage == "SMOKE_ONLY":
        return finish("SMOKE_ONLY", "INSUFFICIENT_HISTORY_FOR_RISK_CONCLUSION", baseline_preds)
    if stage == "INSUFFICIENT_HISTORY":
        return finish("INSUFFICIENT_HISTORY", stage, baseline_preds)
    if baseline_only:
        return finish("BASELINE_ONLY", "baseline_only_mode", baseline_preds)

    outcome = run_timesfm_worker(
        values=values, horizon=horizon, interval_seconds=interval_seconds,
        snap_hash=snap, python_executable=python_executable,
        worker_script=worker_script, startup_timeout=startup_timeout,
        inference_timeout=inference_timeout, model_id=model_id,
    )
    if not outcome["ok"]:
        reason = str(outcome["reason"])
        code = reason.split(":", 1)[0]
        allowed = ("MODEL_UNAVAILABLE", "STARTUP_TIMEOUT", "INFERENCE_TIMEOUT",
                   "WORKER_CRASHED", "WORKER_IO_ERROR", "WORKER_READ_ERROR",
                   "INVALID_FORECAST", "SNAPSHOT_MISMATCH", "LICENSE_VIOLATION_BLOCKED")
        status = code if code in allowed else "MODEL_UNAVAILABLE"
        return finish(status, reason, baseline_preds)

    preds = outcome["predictions"]
    best = baseline.get("best_baseline")
    best_metrics = baseline["baselines"].get(best, {}).get("metrics", {}) if best else {}
    signal = fb.advisory_signal(
        preds, metric=metric, collector_healthy=collector_healthy,
        independent_health_ok=bool(independent_health_ok) if independent_health_ok is not None else True,
    )
    advisories = list(signal.get("recommended_advisories") or [])
    if signal.get("risk_signal") == "POSSIBLE_LIVENESS_DEGRADATION":
        advisories.append("REVIEW_AGENT_HEALTH_BEFORE_CHECKPOINT")
    elif signal.get("risk_signal") == "SUSPECTED_STALL":
        advisories.append("REVIEW_DELIVERY_AUDIT_AND_WAKE_LOG")
    clean_advisories, gate_blocked = _sanitise_advisories(advisories)
    return _build_report(
        series_id=series_id, metric=metric, status="MODEL_ADVISORY",
        reason="OK", predictions=preds, baseline=baseline,
        baseline_comparison={
            "evaluated": bool(best_metrics), "best_baseline": best,
            "baseline_metrics": best_metrics,
            "note": "Projection comparison requires >=256 real points with backtest; "
                    "model predictions are NOT observed facts.",
        },
        fallback_used=False, model_revision=outcome["model_revision"],
        sample_steps=len(values), horizon=horizon,
        evidence_class=EVIDENCE_CLASS_MODEL, advisories=clean_advisories,
        safety_gate_blocked=gate_blocked, snapshot=snap, stage=stage, now=moment,
    )
