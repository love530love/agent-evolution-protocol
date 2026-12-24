"""Short-lived isolated child worker for TimesFM 2.5 (Apache-2.0) inference.

Run only with the project's dedicated ``.tools/timesfm-venv`` Python.  This
worker has **no AEP state access**: it reads a JSON request from stdin and
writes a single JSON line to stdout.  It never writes files, never touches the
ledger, and never performs an AEP action.

Two-phase line protocol (mirrors ``local_brain_worker.py``):

1. Import + load weights, then print ``{"ready": true, "model_revision": ...}``.
2. Read one JSON request from stdin, run forecast, print
   ``{"predictions": [...], "snapshot_hash": ...}`` and exit.

TimesFM 3.0 weights are non-commercial and are **hard-rejected** by name/path
before any download or import attempt (``LICENSE_VIOLATION_BLOCKED``).
"""

from __future__ import annotations

import json
import math
import sys
from typing import Any

ALLOWED_MODEL_ID = "google/timesfm-2.5-200m-pytorch"
ALLOWED_VERSION_TAG = "timesfm-2.5-200m"
MODEL_LICENSE = "Apache-2.0"
QUANTILES = (0.1, 0.5, 0.9)
FORBIDDEN_MARKERS = ("timesfm-3", "timesfm_3", "timesfm3", "timesfm-2p5-3", "3.0-200m")


def license_check(model_id: str) -> str:
    """Return 'OK' or 'LICENSE_VIOLATION_BLOCKED' before any weight access."""
    lowered = str(model_id or "").lower()
    if not lowered or lowered != ALLOWED_MODEL_ID:
        return "LICENSE_VIOLATION_BLOCKED"
    if any(marker in lowered for marker in FORBIDDEN_MARKERS):
        return "LICENSE_VIOLATION_BLOCKED"
    return "OK"


def _load_forecaster(model_id: str) -> Any:
    import timesfm  # type: ignore[import-not-found]

    version = str(getattr(timesfm, "__version__", "") or "")
    if any(marker in version.lower() for marker in FORBIDDEN_MARKERS):
        raise RuntimeError("LICENSE_VIOLATION_BLOCKED: timesfm 3.0 non-commercial package")
    cls = getattr(timesfm, "TimesFM_2p5_200M_torch", None)
    if cls is None:
        raise RuntimeError("MODEL_UNAVAILABLE: TimesFM_2p5_200M_torch not present")
    return cls.from_pretrained(model_id)


def _normalise_predictions(raw: Any, horizon: int) -> list[dict[str, float]]:
    """Validate finite quantiles, monotonic p10<=p50<=p90, exact horizon."""
    if not isinstance(raw, dict):
        raise ValueError("INVALID_FORECAST: non-dict output")
    rows = raw.get("predictions")
    if not isinstance(rows, list) or len(rows) != horizon:
        raise ValueError("INVALID_FORECAST: horizon mismatch")
    out: list[dict[str, float]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("INVALID_FORECAST: non-dict point")
        values = {}
        for key in ("p10", "p50", "p90"):
            try:
                number = float(row[key])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"INVALID_FORECAST: missing {key}") from exc
            if not math.isfinite(number):
                raise ValueError(f"INVALID_FORECAST: non-finite {key}")
            values[key] = number
        if not (values["p10"] <= values["p50"] <= values["p90"]):
            raise ValueError("INVALID_FORECAST: quantile crossing")
        out.append(values)
    return out


def run() -> int:
    verdict = license_check(ALLOWED_MODEL_ID)
    if verdict != "OK":
        print(json.dumps({"error": verdict}, ensure_ascii=False), flush=True)
        return 2
    try:
        forecaster = _load_forecaster(ALLOWED_MODEL_ID)
    except Exception as exc:  # noqa: BLE001 - fail-closed to parent
        print(json.dumps({"error": f"MODEL_UNAVAILABLE:{type(exc).__name__}:{exc}"}, ensure_ascii=False), flush=True)
        return 3
    print(json.dumps({"ready": True, "model_revision": ALLOWED_VERSION_TAG,
                      "model_license": MODEL_LICENSE}, ensure_ascii=False), flush=True)
    line = sys.stdin.readline()
    if not line:
        return 0
    try:
        request = json.loads(line)
        model_id = str(request.get("model_id") or ALLOWED_MODEL_ID)
        if license_check(model_id) != "OK":
            raise ValueError("LICENSE_VIOLATION_BLOCKED")
        values = request.get("values") or []
        horizon = int(request.get("horizon") or 1)
        if not isinstance(values, list) or len(values) < 32 or horizon < 1 or horizon > 64:
            raise ValueError("INSUFFICIENT_HISTORY")
        clean = [float(v) for v in values]
        if any(not math.isfinite(v) for v in clean):
            raise ValueError("INVALID_FORECAST: non-finite input")
        raw = forecaster.forecast(
            [clean],
            freq=[request.get("interval_seconds") or 60],
            horizon=horizon,
            quantiles=list(QUANTILES),
        )
        # TimesFM 2.5 returns (point_forecast, quantile_forecast) with shape
        # (1, horizon, len(quantiles)) when quantiles are requested.
        quantile_block = raw[1] if isinstance(raw, tuple) and len(raw) > 1 else raw
        if hasattr(quantile_block, "tolist"):
            quantile_block = quantile_block.tolist()
        points = quantile_block[0] if isinstance(quantile_block, list) and quantile_block and isinstance(quantile_block[0], list) else quantile_block
        rows = [dict(zip(("p10", "p50", "p90"), point)) for point in points]
        result = {
            "predictions": _normalise_predictions({"predictions": rows}, horizon),
            "model_revision": ALLOWED_VERSION_TAG,
            "model_license": MODEL_LICENSE,
            "snapshot_hash": request.get("snapshot_hash", ""),
        }
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), flush=True)
        return 4


if __name__ == "__main__":
    raise SystemExit(run())
