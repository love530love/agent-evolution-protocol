"""Deterministic naive baselines and rolling-origin backtest for AEP telemetry.

No third-party dependency, no model weights, no production execution authority.
TimesFM (v0.7.29-B) must prove a statistically meaningful improvement over these
baselines before it is ever enabled by default.

Metrics follow the jointly agreed acceptance contract (Google AI Mode + ChatGPT):
MAE / MASE / Pinball Loss / P10~P90 coverage / interval width / false-positive
rate / lead time / inference latency.  Rolling-origin splits strictly forbid
future leakage.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Sequence

from . import telemetry_sampler as ts

SCHEMA = "aep-baseline-evaluation-v1"
ADVISORY_ONLY = True
EXECUTION_AUTHORIZED = False
QUANTILES = (0.1, 0.5, 0.9)

BASELINES = ("last_value", "rolling_median", "ewma", "seasonal_naive")
DEFAULT_WINDOW = 5
DEFAULT_HORIZON = 3
MIN_HISTORY_DEFAULT = ts.MIN_SMOKE_STEPS


class BaselineError(RuntimeError):
    """Invalid baseline input or configuration."""


def _finite(values: Sequence[float | None]) -> list[float]:
    out = [float(v) for v in values if v is not None and math.isfinite(float(v))]
    return out


def _quantile(values: Sequence[float], q: float) -> float:
    if not values:
        raise BaselineError("empty values")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * q
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def pinball_loss(actual: float, predicted: float, q: float) -> float:
    diff = actual - predicted
    return max(q * diff, (q - 1.0) * diff)


def residuals(values: Sequence[float], window: int = DEFAULT_WINDOW) -> list[float]:
    """In-sample one-step naive residual history for MASE denominator."""
    if len(values) < 2:
        return []
    return [abs(values[i] - values[i - 1]) for i in range(1, len(values))]


def predict_last_value(history: Sequence[float], horizon: int = DEFAULT_HORIZON) -> list[dict[str, float]]:
    values = _finite(history)
    if not values:
        raise BaselineError("last_value requires at least one observation")
    last = values[-1]
    spread = _quantile(residuals(values), 0.9) if len(values) > 2 else 0.0
    return [{"p10": last - spread, "p50": last, "p90": last + spread} for _ in range(horizon)]


def predict_rolling_median(history: Sequence[float], horizon: int = DEFAULT_HORIZON,
                           window: int = DEFAULT_WINDOW) -> list[dict[str, float]]:
    values = _finite(history)
    if not values:
        raise BaselineError("rolling_median requires at least one observation")
    recent = values[-max(1, window):]
    med = _quantile(recent, 0.5)
    spread = _quantile(residuals(values), 0.9) if len(values) > 2 else 0.0
    return [{"p10": med - spread, "p50": med, "p90": med + spread} for _ in range(horizon)]


def predict_ewma(history: Sequence[float], horizon: int = DEFAULT_HORIZON,
                 alpha: float = 0.3) -> list[dict[str, float]]:
    values = _finite(history)
    if not values:
        raise BaselineError("ewma requires at least one observation")
    if not 0.0 < alpha <= 1.0:
        raise BaselineError("alpha must be in (0, 1]")
    level = values[0]
    for value in values[1:]:
        level = alpha * value + (1.0 - alpha) * level
    spread = _quantile(residuals(values), 0.9) if len(values) > 2 else 0.0
    return [{"p10": level - spread, "p50": level, "p90": level + spread} for _ in range(horizon)]


def seasonal_period_evidence(values: Sequence[float]) -> int | None:
    """Return a seasonal period only on first-differenced autocorrelation.

    Detrending via first differences prevents a monotone ramp (e.g. budget burn
    or growing latency) from being misclassified as a periodic season.
    """
    if len(values) < 24:
        return None
    diffs = [values[i] - values[i - 1] for i in range(1, len(values))]
    mean = sum(diffs) / len(diffs)
    var = sum((v - mean) ** 2 for v in diffs) / len(diffs)
    if var <= 1e-12:
        return None
    best_period: int | None = None
    best_score = 0.35  # require meaningful positive autocorrelation
    for period in range(2, min(13, len(diffs) // 2)):
        pairs = [(diffs[i], diffs[i - period]) for i in range(period, len(diffs))]
        cov = sum((a - mean) * (b - mean) for a, b in pairs) / len(pairs)
        score = cov / var
        if score > best_score:
            best_score = score
            best_period = period
    return best_period


def predict_seasonal_naive(history: Sequence[float], horizon: int = DEFAULT_HORIZON) -> list[dict[str, float]]:
    values = _finite(history)
    period = seasonal_period_evidence(values)
    if period is None:
        raise BaselineError("seasonal_naive rejected: no periodic evidence")
    spread = _quantile(residuals(values), 0.9) if len(values) > 2 else 0.0
    out = []
    for step in range(horizon):
        value = values[-period + (step % period)]
        out.append({"p10": value - spread, "p50": value, "p90": value + spread})
    return out


PREDICTORS = {
    "last_value": predict_last_value,
    "rolling_median": predict_rolling_median,
    "ewma": predict_ewma,
    "seasonal_naive": predict_seasonal_naive,
}


def observed_values(samples: Iterable[Mapping[str, Any]]) -> tuple[list[float], list[dict[str, Any]]]:
    """Extract (values, rows) strictly in recorded sample_time order."""
    rows = sorted((s for s in samples if s.get("is_observed") and s.get("value") is not None),
                  key=lambda r: str(r.get("sample_time", "")))
    return [float(r["value"]) for r in rows], rows


def score_predictions(predictions: Sequence[Mapping[str, float]], actuals: Sequence[float],
                      *, naive_mae: float, interval_seconds: int = ts.DEFAULT_INTERVAL_SECONDS,
                      inference_latency_ms: float = 0.0,
                      rule_flags: Sequence[bool] | None = None) -> dict[str, Any]:
    pairs = list(zip(predictions, actuals))
    if not pairs:
        raise BaselineError("no prediction/actual pairs")
    abs_errors = [abs(float(p["p50"]) - float(a)) for p, a in pairs]
    mae = sum(abs_errors) / len(abs_errors)
    mase = mae / naive_mae if naive_mae > 1e-12 else float("inf")
    pinball = sum(
        pinball_loss(float(a), float(p[f"p{int(round(q * 100)):02d}"]), q)
        for p, a in pairs for q in QUANTILES
    ) / (len(QUANTILES) * len(pairs))
    covered = sum(1 for p, a in pairs if float(p["p10"]) <= float(a) <= float(p["p90"]))
    coverage = covered / len(pairs)
    width = sum(float(p["p90"]) - float(p["p10"]) for p, _ in pairs) / len(pairs)
    result: dict[str, Any] = {
        "mae": round(mae, 6),
        "mase": None if math.isinf(mase) else round(mase, 6),
        "pinball_loss": round(pinball, 6),
        "coverage_p10_p90": round(coverage, 6),
        "interval_width": round(width, 6),
        "inference_latency_ms": round(inference_latency_ms, 3),
        "n_points": len(pairs),
        "horizon_seconds": len(pairs) * interval_seconds,
    }
    if rule_flags is not None and len(rule_flags) == len(pairs):
        flagged = [bool(f) for f in rule_flags]
        positives = [i for i, f in enumerate(flagged) if f]
        false_positives = sum(1 for i in positives if float(predictions[i]["p90"]) >= float(actuals[i]))
        result["false_positive_rate"] = round(false_positives / max(1, len(positives)), 6)
        result["lead_time_seconds"] = None if not positives else interval_seconds * max(1, positives[0] + 1)
    return result


def rolling_origin_backtest(
    samples: Iterable[Mapping[str, Any]],
    *,
    baseline: str = "rolling_median",
    horizon: int = DEFAULT_HORIZON,
    min_history: int = MIN_HISTORY_DEFAULT,
    interval_seconds: int = ts.DEFAULT_INTERVAL_SECONDS,
    rule_flags: Sequence[bool] | None = None,
) -> dict[str, Any]:
    """Rolling-origin evaluation: every prediction sees only strictly earlier points."""
    if baseline not in PREDICTORS:
        raise BaselineError(f"unknown baseline: {baseline}")
    values, rows = observed_values(samples)
    if len(values) < min_history + horizon:
        return {
            "schema": SCHEMA, "baseline": baseline, "evaluated": False,
            "reason": ts.NOT_ELIGIBLE if not values else stage_for_count(len(values))["stage"],
            "observed_count": len(values), "required": min_history + horizon,
            "advisory_only": ADVISORY_ONLY, "execution_authorized": EXECUTION_AUTHORIZED,
        }
    naive_errors = residuals(values[:min_history])
    naive_mae = sum(naive_errors) / len(naive_errors) if naive_errors else 0.0
    predictions: list[dict[str, float]] = []
    actuals: list[float] = []
    flags: list[bool] = []
    for origin in range(min_history, len(values) - horizon + 1, max(1, horizon)):
        history = values[:origin]
        try:
            preds = PREDICTORS[baseline](history, horizon=horizon)
        except BaselineError:
            continue
        predictions.extend(preds)
        actuals.extend(values[origin:origin + horizon])
        if rule_flags and len(rule_flags) == len(values):
            flags.extend(rule_flags[origin:origin + horizon])
    if not predictions:
        return {"schema": SCHEMA, "baseline": baseline, "evaluated": False,
                "reason": "NO_VALID_ORIGINS", "advisory_only": ADVISORY_ONLY,
                "execution_authorized": EXECUTION_AUTHORIZED}
    metrics = score_predictions(
        predictions, actuals, naive_mae=naive_mae, interval_seconds=interval_seconds,
        rule_flags=flags if flags else None,
    )
    return {
        "schema": SCHEMA, "baseline": baseline, "evaluated": True,
        "observed_count": len(values), "min_history": min_history,
        "horizon": horizon, "interval_seconds": interval_seconds,
        "no_future_leakage": True, "metrics": metrics,
        "advisory_only": ADVISORY_ONLY, "execution_authorized": EXECUTION_AUTHORIZED,
    }


def stage_for_count(count: int) -> dict[str, Any]:
    return ts.series_status([
        {"is_observed": True, "value": 0.0, "sample_time": f"t{i}", "quality_flags": []}
        for i in range(count)
    ])


def evaluate_all_baselines(samples: Iterable[Mapping[str, Any]], **kwargs: Any) -> dict[str, Any]:
    rows = list(samples)
    observed, _ = observed_values(rows)
    if not observed:
        # DEFECT-AEP-7302: 0 valid observations is NOT_ELIGIBLE, never a healthy
        # conclusion borrowed from other series in the same telemetry store.
        return {
            "schema": "aep-baseline-comparison-v1",
            "eligibility": ts.NOT_ELIGIBLE,
            "eligibility_reason": "NO_VALID_OBSERVATIONS",
            "evaluated": False,
            "observed_count": 0,
            "baselines": {
                name: {"schema": SCHEMA, "baseline": name, "evaluated": False,
                       "reason": ts.NOT_ELIGIBLE, "advisory_only": ADVISORY_ONLY}
                for name in BASELINES
            },
            "best_baseline": None,
            "advisory_only": ADVISORY_ONLY,
            "execution_authorized": EXECUTION_AUTHORIZED,
            "not_observed_fact": True,
        }
    results = {}
    for name in BASELINES:
        try:
            results[name] = rolling_origin_backtest(rows, baseline=name, **kwargs)
        except BaselineError as exc:
            results[name] = {"schema": SCHEMA, "baseline": name, "evaluated": False,
                             "reason": str(exc), "advisory_only": ADVISORY_ONLY}
    evaluated = {k: v for k, v in results.items() if v.get("evaluated")}
    best = min(evaluated, key=lambda k: evaluated[k]["metrics"]["mase"]) if evaluated else None
    return {
        "schema": "aep-baseline-comparison-v1",
        "eligibility": ts.NOT_ELIGIBLE if best is None else "ELIGIBLE",
        "eligibility_reason": "" if best is not None else "INSUFFICIENT_OBSERVATIONS",
        "evaluated": best is not None,
        "observed_count": len(observed),
        "baselines": results,
        "best_baseline": best,
        "advisory_only": ADVISORY_ONLY,
        "execution_authorized": EXECUTION_AUTHORIZED,
        "not_observed_fact": True,
    }


def advisory_signal(
    predictions: Sequence[Mapping[str, float]],
    *,
    metric: str,
    independent_health_ok: bool,
    collector_healthy: bool,
    threshold: float | None = None,
) -> dict[str, Any]:
    """Two-layer deterministic advisory: forecast distribution + independent health.

    Never produces an execution decision, never declares an agent dead, never
    triggers failover or dispatch.
    """
    if not collector_healthy:
        return {
            "risk_signal": "COLLECTOR_UNHEALTHY", "confidence": "NONE",
            "reason_codes": ["STALE_TELEMETRY"], "recommended_advisories": ["CHECK_TELEMETRY_SAMPLER"],
            "advisory_only": ADVISORY_ONLY, "execution_authorized": EXECUTION_AUTHORIZED,
        }
    last = predictions[-1] if predictions else None
    if last is None:
        return {"risk_signal": "NO_FORECAST", "reason_codes": ["INSUFFICIENT_HISTORY"],
                "advisory_only": ADVISORY_ONLY, "execution_authorized": EXECUTION_AUTHORIZED}
    p90 = float(last["p90"])
    trend_up = len(predictions) > 1 and float(predictions[-1]["p50"]) > float(predictions[0]["p50"])
    breach = threshold is not None and p90 > threshold
    if not (breach and trend_up and not independent_health_ok):
        return {
            "risk_signal": "NONE", "reason_codes": [],
            "recommended_advisories": [], "advisory_only": ADVISORY_ONLY,
            "execution_authorized": EXECUTION_AUTHORIZED,
        }
    code = "HEARTBEAT_GAP_TREND_UP" if "heartbeat" in metric else "TELEMETRY_THRESHOLD_BREACH"
    signal = "POSSIBLE_LIVENESS_DEGRADATION" if "heartbeat" in metric or "presence" in metric else "SUSPECTED_STALL"
    return {
        "risk_signal": signal,
        "reason_codes": [code, "INDEPENDENT_HEALTH_DEGRADED"],
        "recommended_advisories": ["PREPARE_CHECKPOINT", "REVIEW_AGENT_HEALTH"],
        "advisory_only": ADVISORY_ONLY,
        "execution_authorized": EXECUTION_AUTHORIZED,
        "not_observed_fact": True,
    }
