"""Read-only, auditable telemetry sampling for AEP (v0.7.29-A).

This module intentionally has **no execution authority**:

* ``ADVISORY_ONLY`` / ``EXECUTION_AUTHORIZED = False`` are module-level constants.
* It never imports or mutates ``runtime/ledger.py``, ``state_store`` locks,
  ``ExecutionFenceContext``, ``bounded_dispatch`` or any coordination state machine.
* The only writes are append-only JSONL files inside its own ``telemetry/``
  directory (samples + sampler health).  Existing AEP data is strictly read-only.

Design contract (Google AI Mode + ChatGPT, 2026-12-24):

* 60-second buckets by default, grouped by ``(agent_id, metric)``.
* Missing is **never** zero: unobserved values carry ``value=None``,
  ``is_observed=False`` and explicit ``quality_flags``.
* Late events (``event_ts < bucket_start``) are never backfilled into past buckets.
* ``inactive_gap`` explicitly masks idle windows so zero-inflation cannot create
  fake all-zero forecasts.
* Sampler health is recorded independently so collector downtime is never
  mistaken for agent stagnation.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA = "aep-telemetry-sample-v1"
HEALTH_SCHEMA = "aep-telemetry-sampler-health-v1"
REPORT_SCHEMA = "aep-telemetry-report-v1"
ELIGIBILITY_SCHEMA = "aep-baseline-eligibility-v1"
CORE_HOST_HEARTBEAT_SCHEMA_V1 = "aep-core-host-heartbeat-v1"
CORE_HOST_HEARTBEAT_SCHEMA_V2 = "aep-core-host-heartbeat-v2"
NOT_ELIGIBLE = "NOT_ELIGIBLE"

DEFAULT_INTERVAL_SECONDS = 60
MIN_SMOKE_STEPS = 32
MIN_SHADOW_STEPS = 128
MIN_COMPARISON_STEPS = 256
MIN_GO_STEPS = 500
MIN_GO_CYCLES = 3
MAX_MISSING_RATIO = 0.05

ADVISORY_ONLY = True
EXECUTION_AUTHORIZED = False
WRITES_LEDGER = False
MUTATES_STATE_MACHINE = False
TRIGGERS_DISPATCH = False

METRICS = (
    "heartbeat_gap_seconds",
    "presence_age_seconds",
    "delivery_latency_p50_ms",
    "delivery_latency_p90_ms",
    "wake_success_ratio",
    "delivery_audit_gap_seconds",
    "quota_exhausted_count",
    "remaining_budget_units",
)

MISSING_SEMANTICS = ("OBSERVATION_MISSING", "INACTIVE_GAP", "NO_EVENT_IN_WINDOW")
SPARSE_EVENT_METRICS = frozenset({
    "delivery_latency_p50_ms", "delivery_latency_p90_ms",
    "wake_success_ratio", "quota_exhausted_count",
})
WAKE_SUCCESS = frozenset({"ok", "success", "delivered", "acked", "dispatched", "done"})
WAKE_FAILURE = frozenset({"failed", "error", "timeout", "missing-adapter", "denied"})
QUOTA_SIGNALS = frozenset({"QUOTA_EXHAUSTED", "RATE_LIMITED"})


class TelemetrySamplerError(RuntimeError):
    """Raised for invalid sampler configuration or unreadable required input."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts_explicit(value: Any) -> tuple[datetime | None, str]:
    """Parse an ISO-8601 timestamp with an explicit timezone into aware UTC.

    Returns ``(datetime, "")`` on success or ``(None, reason)`` where reason is
    ``NAIVE_TIMESTAMP`` or ``UNPARSEABLE_TIMESTAMP``.  Naive timestamps are
    rejected rather than assumed to be UTC (DEFECT-AEP-7302 contract).
    """
    if not isinstance(value, str) or not value.strip():
        return None, "UNPARSEABLE_TIMESTAMP"
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None, "UNPARSEABLE_TIMESTAMP"
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None, "NAIVE_TIMESTAMP"
    return dt.astimezone(timezone.utc), ""


def parse_ts(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp with an explicit timezone, or return None."""
    return parse_ts_explicit(value)[0]


def resolve_heartbeat_timestamp(data: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve the authoritative liveness timestamp for a heartbeat snapshot.

    Contract (DEFECT-AEP-7302):
    * ``completed_at`` has explicit priority over ``started_at``; completion time
      and start time are never conflated.  ``started_at`` is only a flagged
      fallback when completion time is absent (e.g. STARTED record).
    * ``process_started_at`` is process birth time, never a heartbeat instant.
    * When both ``completed_at`` and ``started_at`` are present and parseable,
      ``completed_at < started_at`` is a backwards conflict -> fail-closed.
    * A present-but-invalid primary key fails closed immediately; it never
      silently falls through to a different semantic key.
    * Legacy ``at`` / ``timestamp`` / ``updated_at`` snapshots stay compatible;
      schema provenance is always recorded in flags and sample fields.
    """
    schema = _string(data.get("schema"))
    flags: list[str] = []
    if schema == CORE_HOST_HEARTBEAT_SCHEMA_V2:
        flags.append("SOURCE_SCHEMA_V2")
        candidates = ("completed_at", "started_at")
    elif schema == CORE_HOST_HEARTBEAT_SCHEMA_V1:
        flags.append("SOURCE_SCHEMA_V1")
        candidates = ("at", "timestamp", "updated_at", "completed_at", "started_at")
    elif schema:
        flags.append("SOURCE_SCHEMA_OTHER")
        candidates = ("at", "timestamp", "updated_at", "completed_at", "started_at")
    else:
        flags.append("SOURCE_SCHEMA_MISSING")
        candidates = ("at", "timestamp", "updated_at", "completed_at", "started_at")

    chosen: datetime | None = None
    source_key = ""
    for key in candidates:
        # R11 P1-B: distinguish *absent* from *present-but-invalid*.  A blank,
        # whitespace-only or null primary key is a broken claim, never a reason
        # to silently fall through to a different semantic key (e.g. started_at).
        if key not in data:
            continue
        raw = data[key]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            flags.extend([("NULL_TIMESTAMP" if raw is None else "EMPTY_TIMESTAMP"),
                          "PRIMARY_TIMESTAMP_INVALID"])
            return {"ts": None, "source_key": key, "schema": schema, "flags": flags}
        stamp, reason = parse_ts_explicit(raw)
        if reason:
            flags.extend([reason, "PRIMARY_TIMESTAMP_INVALID"])
            return {"ts": None, "source_key": key, "schema": schema, "flags": flags}
        source_key = key
        chosen = stamp
        if key == "completed_at":
            flags.append("COMPLETION_TIME_PRIMARY")
        elif key == "started_at":
            flags.append("START_TIME_FALLBACK")
        else:
            flags.append("SNAPSHOT_TIME_PRIMARY")
        break

    if chosen is None:
        flags.extend(["NO_LIVENESS_TIMESTAMP", "UNPARSEABLE_TIMESTAMP"])
        return {"ts": None, "source_key": "", "schema": schema, "flags": flags}

    # Conflict rule: completion time cannot precede cycle start time.
    if "completed_at" in data and "started_at" in data:
        started, start_reason = parse_ts_explicit(data["started_at"])
        completed, complete_reason = parse_ts_explicit(data["completed_at"])
        if not start_reason and not complete_reason and completed < started:
            flags.extend(["TIMESTAMP_CONFLICT", "BACKWARDS_TIMESTAMP"])
            return {"ts": None, "source_key": "completed_at", "schema": schema, "flags": flags}
    return {"ts": chosen, "source_key": source_key, "schema": schema, "flags": flags}


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def bucket_start(moment: datetime, interval_seconds: int = DEFAULT_INTERVAL_SECONDS) -> datetime:
    if interval_seconds <= 0:
        raise TelemetrySamplerError("interval_seconds must be positive")
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = moment.astimezone(timezone.utc) - epoch
    seconds = (delta.total_seconds() // interval_seconds) * interval_seconds
    return epoch + timedelta(seconds=seconds)


def _read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except (OSError, UnicodeDecodeError):
        return []
    return rows


def _file_mtime_iso(path: Path) -> str:
    try:
        return iso_utc(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))
    except OSError:
        return ""


def _append_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
        for row in rows
    )
    if not payload:
        return
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        data = payload.encode("utf-8")
        while data:
            written = os.write(fd, data)
            data = data[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    body = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    with tmp.open("wb") as handle:
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _string(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _source_paths(root: Path) -> dict[str, list[Path]]:
    """Enumerate candidate read-only sources; never creates source directories."""
    runtime = root / "runtime"
    return {
        "heartbeat": sorted(runtime.glob("aep-*.heartbeat.json")) if runtime.is_dir() else [],
        "presence": sorted((root / "presence" / "agents").glob("*.json")) if (root / "presence" / "agents").is_dir() else [],
        "wake_log": [root / "wake_log.jsonl"] if (root / "wake_log.jsonl").is_file() else [],
        "events": [runtime / "events.jsonl"] if (runtime / "events.jsonl").is_file() else [],
        "delivery_audit": sorted(list(root.glob("delivery_audit*.jsonl")) + list(runtime.glob("delivery_audit*.jsonl"))),
        "budget": sorted(list(runtime.glob("*budget*.json")) + list(root.glob("*budget*.json"))),
    }


def collect_sources(root: Path) -> dict[str, Any]:
    """Read candidate sources once, returning records, watermark and health counts."""
    paths = _source_paths(root)
    records: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unreadable: list[str] = []
    watermarks: list[str] = []
    scanned = 0
    for kind, files in paths.items():
        for path in files:
            scanned += 1
            stamp = _file_mtime_iso(path)
            if stamp:
                watermarks.append(stamp)
            if kind == "heartbeat":
                data = _read_json(path)
                if data is None:
                    unreadable.append(str(path))
                    continue
                if isinstance(data, dict):
                    name = path.name[: -len(".heartbeat.json")]
                    records["heartbeat"].append({"agent_id": name, "data": data, "mtime": stamp})
            elif kind == "presence":
                data = _read_json(path)
                if data is None:
                    unreadable.append(str(path))
                    continue
                if isinstance(data, dict):
                    records["presence"].append({
                        "agent_id": _string(data.get("agent")) or path.stem,
                        "data": data,
                        "mtime": stamp,
                    })
            elif kind == "wake_log":
                rows = _read_jsonl(path)
                if not rows and path.stat().st_size > 0:
                    unreadable.append(str(path))
                records["wake_log"].extend(rows)
            elif kind == "events":
                rows = _read_jsonl(path)
                if not rows and path.stat().st_size > 0:
                    unreadable.append(str(path))
                records["events"].extend(rows)
            elif kind == "delivery_audit":
                rows = _read_jsonl(path)
                if not rows and path.stat().st_size > 0:
                    unreadable.append(str(path))
                records["delivery_audit"].extend(rows)
            elif kind == "budget":
                data = _read_json(path)
                if data is None:
                    unreadable.append(str(path))
                    continue
                if isinstance(data, dict):
                    records["budget"].append({"agent_id": _string(data.get("agent")) or "global", "data": data, "mtime": stamp})
    return {
        "records": dict(records),
        "watermark": max(watermarks) if watermarks else "",
        "sources_scanned": scanned,
        "sources_unreadable": unreadable,
        "paths": {k: [str(p) for p in v] for k, v in paths.items()},
    }


def _make_sample(
    *,
    agent_id: str,
    metric: str,
    bucket: datetime,
    observed_at: datetime,
    interval_seconds: int,
    value: float | None,
    unit: str,
    watermark: str,
    flags: Iterable[str],
    inactive_gap: bool = False,
    provider: str = "",
    delivery_mode: str = "",
    source_schema: str = "",
    timestamp_source: str = "",
) -> dict[str, Any]:
    flags_list = sorted(set(flags))
    regime = "|".join(part for part in (provider, delivery_mode) if part) or "default"
    return {
        "schema": SCHEMA,
        "series_id": f"{agent_id}.{metric}",
        "agent_id": agent_id,
        "metric": metric,
        "sample_time": iso_utc(bucket),
        "observed_at": iso_utc(observed_at),
        "interval_seconds": interval_seconds,
        "value": value,
        "unit": unit,
        "source_event_watermark": watermark,
        "quality_flags": flags_list,
        "is_observed": value is not None and not inactive_gap,
        "inactive_gap": inactive_gap,
        "provider": provider,
        "delivery_mode": delivery_mode,
        "source_schema": source_schema,
        "timestamp_source": timestamp_source,
        "regime_key": regime,
        "advisory_only": ADVISORY_ONLY,
        "execution_authorized": EXECUTION_AUTHORIZED,
    }


def _in_window(ts: datetime | None, start: datetime, end: datetime) -> bool:
    return ts is not None and start <= ts < end


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("empty percentile input")
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _extract_agent(row: Mapping[str, Any]) -> str:
    for key in ("agent_id", "agent", "to", "target_agent", "actor"):
        value = _string(row.get(key))
        if value:
            return value
    return "global"


def _extract_provider(row: Mapping[str, Any]) -> str:
    for key in ("provider", "session_provider", "transport"):
        value = _string(row.get(key))
        if value:
            return value
    return ""


def _extract_mode(row: Mapping[str, Any]) -> str:
    for key in ("delivery_mode", "mode"):
        value = _string(row.get(key))
        if value:
            return value
    return ""


def sample_bucket(
    root: str | os.PathLike,
    *,
    now: datetime | None = None,
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
    store_dir: str | os.PathLike | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Take one read-only bucket sample and (optionally) append to telemetry JSONL.

    ``root`` is the AEP coordination root (contains ``runtime/``, ``presence/``...).
    ``store_dir`` defaults to ``<root>/telemetry``.  No AEP state file is modified.
    """
    if interval_seconds <= 0:
        raise TelemetrySamplerError("interval_seconds must be positive")
    root_path = Path(root)
    moment = (now or utc_now()).astimezone(timezone.utc)
    bucket = bucket_start(moment, interval_seconds)
    end = bucket + timedelta(seconds=interval_seconds)
    source = collect_sources(root_path)
    records = source["records"]
    watermark = source["watermark"]
    samples: list[dict[str, Any]] = []

    def add(agent_id: str, metric: str, value: float | None, unit: str, flags: Iterable[str] = (),
            *, inactive_gap: bool = False, provider: str = "", delivery_mode: str = "",
            source_schema: str = "", timestamp_source: str = "") -> None:
        samples.append(_make_sample(
            agent_id=agent_id or "global", metric=metric, bucket=bucket,
            observed_at=moment, interval_seconds=interval_seconds, value=value,
            unit=unit, watermark=watermark, flags=flags, inactive_gap=inactive_gap,
            provider=provider, delivery_mode=delivery_mode,
            source_schema=source_schema, timestamp_source=timestamp_source,
        ))

    # 1. Heartbeat snapshots -> age of last valid heartbeat.
    for row in records.get("heartbeat", []):
        data = row["data"]
        resolved = resolve_heartbeat_timestamp(data)
        ts = resolved["ts"]
        flags = list(resolved["flags"])
        age = (moment - ts).total_seconds() if ts else None
        if age is not None and age < 0:
            flags.extend(["CLOCK_SKEW_SUSPECT", "BACKWARDS_TIMESTAMP"])
            age = None
        add(row["agent_id"], "heartbeat_gap_seconds", age, "seconds", flags,
            provider=_extract_provider(data), delivery_mode=_extract_mode(data),
            source_schema=resolved["schema"], timestamp_source=resolved["source_key"])

    # 2. Presence snapshots -> age since observed_at / stale_at.
    for row in records.get("presence", []):
        data = row["data"]
        ts = parse_ts(data.get("observed_at") or data.get("last_seen") or data.get("at"))
        flags = []
        if _string(data.get("state")).lower() == "stale":
            flags.append("PRESENCE_STALE")
        if ts is None:
            flags.append("UNPARSEABLE_TIMESTAMP")
        age = (moment - ts).total_seconds() if ts else None
        if age is not None and age < 0:
            flags.append("CLOCK_SKEW_SUSPECT")
            age = None
        add(row["agent_id"], "presence_age_seconds", age, "seconds", flags)

    # 3. Delivery latency P50 / P90 from delivery audit records in this bucket only.
    latency_by_agent: dict[str, list[float]] = defaultdict(list)
    audit_rows = records.get("delivery_audit", [])
    for row in audit_rows:
        ts = parse_ts(row.get("at") or row.get("observed_at") or row.get("timestamp"))
        if not _in_window(ts, bucket, end):
            continue
        latency = _float(row.get("latency_ms"))
        if latency is None and row.get("started_at") and row.get("finished_at"):
            start = parse_ts(row["started_at"])
            finish = parse_ts(row["finished_at"])
            if start and finish and finish >= start:
                latency = (finish - start).total_seconds() * 1000.0
        if latency is not None and latency >= 0:
            latency_by_agent[_extract_agent(row)].append(latency)
    if audit_rows:
        for agent_id in sorted({_extract_agent(r) for r in audit_rows}):
            values = latency_by_agent.get(agent_id, [])
            row = next((r for r in audit_rows if _extract_agent(r) == agent_id), {})
            provider, mode = _extract_provider(row), _extract_mode(row)
            if values:
                add(agent_id, "delivery_latency_p50_ms", _percentile(values, 0.5), "ms",
                    provider=provider, delivery_mode=mode)
                add(agent_id, "delivery_latency_p90_ms", _percentile(values, 0.9), "ms",
                    provider=provider, delivery_mode=mode)
            else:
                add(agent_id, "delivery_latency_p50_ms", None, "ms", ["NO_EVENT_IN_WINDOW"],
                    provider=provider, delivery_mode=mode)
                add(agent_id, "delivery_latency_p90_ms", None, "ms", ["NO_EVENT_IN_WINDOW"],
                    provider=provider, delivery_mode=mode)
        audit_ts = [parse_ts(r.get("at") or r.get("observed_at") or r.get("timestamp")) for r in audit_rows]
        audit_ts = [t for t in audit_ts if t is not None]
        if audit_ts:
            add("global", "delivery_audit_gap_seconds", max(0.0, (moment - max(audit_ts)).total_seconds()), "seconds")

    # 4. Wake success ratio from wake_log.jsonl, bucket-scoped, late events excluded.
    wake_rows = records.get("wake_log", [])
    wake_by_agent: dict[str, list[str]] = defaultdict(list)
    late_wake = False
    for row in wake_rows:
        ts = parse_ts(row.get("at") or row.get("timestamp"))
        if ts is None:
            late_wake = True
            continue
        if ts < bucket:
            late_wake = True  # never backfill into an earlier bucket
            continue
        if ts >= end:
            continue
        status = _string(row.get("status")).lower()
        if status in WAKE_SUCCESS or status in WAKE_FAILURE:
            wake_by_agent[_extract_agent(row)].append(status)
    if wake_by_agent:
        for agent_id, statuses in sorted(wake_by_agent.items()):
            ratio = sum(1 for s in statuses if s in WAKE_SUCCESS) / len(statuses)
            flags = ["LATE_EVENT_NOT_BACKFILLED"] if late_wake else []
            row = next((r for r in wake_rows if _extract_agent(r) == agent_id), {})
            add(agent_id, "wake_success_ratio", ratio, "ratio", flags,
                provider=_extract_provider(row), delivery_mode=_extract_mode(row))

    # 5. Quota exhausted count from runtime/events.jsonl, bucket-scoped.
    event_rows = records.get("events", [])
    quota_by_agent: dict[str, int] = defaultdict(int)
    late_event = False
    for row in event_rows:
        ts = parse_ts(row.get("ts") or row.get("timestamp"))
        payload = json.dumps(row, ensure_ascii=False)
        if ts is None:
            late_event = True
            continue
        if ts < bucket:
            late_event = True
            continue
        if ts >= end:
            continue
        if any(signal in payload for signal in QUOTA_SIGNALS):
            quota_by_agent[_extract_agent(row)] += 1
    if event_rows:
        agent_ids = sorted({"global"} | {_extract_agent(r) for r in event_rows if _in_window(parse_ts(r.get("ts")), bucket, end)})
        flags = ["LATE_EVENT_NOT_BACKFILLED"] if late_event else []
        for agent_id in agent_ids:
            add(agent_id, "quota_exhausted_count", float(quota_by_agent.get(agent_id, 0)), "count", flags)

    # 6. Remaining budget units from explicit snapshot files only (missing != 0).
    for row in records.get("budget", []):
        data = row["data"]
        for key in ("remaining_budget_units", "remaining_units", "remaining", "budget_units"):
            value = _float(data.get(key))
            if value is not None:
                add(row["agent_id"], "remaining_budget_units", value, "units")
                break

    # 7. Explicit inactive_gap mask: if the bucket had zero observed source activity
    #    and no samples were produced, emit a single masked marker instead of zeros.
    active_in_bucket = any(
        _in_window(parse_ts(r.get("at") or r.get("ts") or r.get("timestamp")), bucket, end)
        for group in ("wake_log", "events", "delivery_audit") for r in records.get(group, [])
    )
    if not samples and not active_in_bucket:
        add("global", "inactive_gap", None, "mask", ["INACTIVE_GAP", "NO_SOURCE_DATA"], inactive_gap=True)

    clock_skew_suspect = any("CLOCK_SKEW_SUSPECT" in s["quality_flags"] for s in samples)
    unreadable = source["sources_unreadable"]
    status = "HEALTHY" if not unreadable and not clock_skew_suspect else "DEGRADED"
    health = {
        "schema": HEALTH_SCHEMA,
        "status": status,
        "sampled_at": iso_utc(moment),
        "bucket_start": iso_utc(bucket),
        "bucket_end": iso_utc(end),
        "interval_seconds": interval_seconds,
        "sources_scanned": source["sources_scanned"],
        "sources_unreadable": unreadable,
        "samples_emitted": len(samples),
        "observed_samples": sum(1 for s in samples if s["is_observed"]),
        "missing_samples": sum(1 for s in samples if not s["is_observed"]),
        "clock_skew_suspect": clock_skew_suspect,
        "source_event_watermark": watermark,
        "advisory_only": ADVISORY_ONLY,
    }

    store = Path(store_dir) if store_dir else (root_path / "telemetry")
    if persist and store != root_path:
        _append_jsonl(store / "samples.jsonl", samples)
        _append_jsonl(store / "sampler_health.jsonl", [health])
        _write_json_atomic(store / "sampler_health.json", health)
    return {"bucket_start": iso_utc(bucket), "samples": samples, "health": health}


def load_samples(
    store_dir: str | os.PathLike,
    *,
    metric: str | None = None,
    agent_id: str | None = None,
    series_id: str | None = None,
) -> list[dict[str, Any]]:
    """Load persisted samples strictly by their recorded ``sample_time`` (no backfill)."""
    path = Path(store_dir) / "samples.jsonl"
    if not path.is_file():
        return []
    rows = []
    for row in _read_jsonl(path):
        if row.get("schema") != SCHEMA:
            continue
        if metric is not None and row.get("metric") != metric:
            continue
        if agent_id is not None and row.get("agent_id") != agent_id:
            continue
        if series_id is not None and row.get("series_id") != series_id:
            continue
        rows.append(row)
    rows.sort(key=lambda r: str(r.get("sample_time", "")))
    # Keep first observation per bucket; never accept a later rewrite of a past bucket.
    seen: set[tuple[str, str]] = set()
    deduped: list[dict[str, Any]] = []
    for row in rows:
        key = (str(row.get("series_id", "")), str(row.get("sample_time", "")))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
    return deduped


def series_status(samples: list[dict[str, Any]], *, interval_seconds: int = DEFAULT_INTERVAL_SECONDS) -> dict[str, Any]:
    """Compute eligibility and data-quality gates for a single observed series.

    ``INSUFFICIENT_HISTORY`` for <32 valid observations; never silently promotes
    sparse or gapped data to a risk conclusion.
    """
    observed = [s for s in samples if s.get("is_observed") and s.get("value") is not None]
    missing = [s for s in samples if not s.get("is_observed")]
    times = [parse_ts(s.get("sample_time")) for s in samples]
    gaps = 0
    for prev, curr in zip(times, times[1:]):
        if prev is not None and curr is not None:
            delta = (curr - prev).total_seconds()
            if delta > interval_seconds * 1.5:
                gaps += 1
    missing_ratio = (len(missing) + gaps) / max(1, len(samples) + gaps)
    count = len(observed)
    if count == 0:
        stage = NOT_ELIGIBLE
    elif count < MIN_SMOKE_STEPS:
        stage = "INSUFFICIENT_HISTORY"
    elif count < MIN_SHADOW_STEPS:
        stage = "SMOKE_ONLY"
    elif count < MIN_COMPARISON_STEPS:
        stage = "SHADOW_ELIGIBLE"
    elif count < MIN_GO_STEPS:
        stage = "COMPARISON_ELIGIBLE"
    else:
        stage = "GO_ELIGIBLE"
    cycles = 1 if observed else 0
    in_run = True
    for prev, curr in zip(times, times[1:]):
        if prev is None or curr is None:
            continue
        if (curr - prev).total_seconds() <= interval_seconds * 1.5:
            if not in_run:
                cycles += 1
                in_run = True
        else:
            in_run = False
    flags = sorted({f for s in samples for f in (s.get("quality_flags") or [])})
    if missing_ratio > MAX_MISSING_RATIO:
        flags.append("DATA_QUALITY_REJECTED")
    if stage == "GO_ELIGIBLE" and cycles < MIN_GO_CYCLES:
        stage = "MORE_CYCLES_REQUIRED"
    forecast_allowed = stage in ("SMOKE_ONLY", "SHADOW_ELIGIBLE", "COMPARISON_ELIGIBLE", "GO_ELIGIBLE")
    return {
        "schema": "aep-telemetry-series-status-v1",
        "sample_count": len(samples),
        "observed_count": count,
        "missing_count": len(missing),
        "gap_count": gaps,
        "missing_ratio": round(missing_ratio, 6),
        "active_windows": cycles,
        "stage": stage,
        "eligibility": "ELIGIBLE" if forecast_allowed else NOT_ELIGIBLE,
        "eligibility_reason": "NO_VALID_OBSERVATIONS" if count == 0 else (
            "" if forecast_allowed else "HISTORY_BELOW_THRESHOLD"),
        "forecast_allowed": forecast_allowed,
        "risk_conclusion_allowed": stage in ("COMPARISON_ELIGIBLE", "GO_ELIGIBLE") and missing_ratio <= MAX_MISSING_RATIO,
        "quality_flags": flags,
        "advisory_only": ADVISORY_ONLY,
    }


def baseline_eligibility(
    samples: Iterable[Mapping[str, Any]],
    *,
    core_series_prefixes: tuple[str, ...] = ("aep-core-host",),
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
) -> dict[str, Any]:
    """Aggregate baseline-comparison gate; never infer health from other series.

    A core series with zero valid observations forces the whole comparison to
    ``NOT_ELIGIBLE`` even when 22 other series are ``GO_ELIGIBLE``.
    """
    by_series: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in samples:
        by_series[str(row.get("series_id", ""))].append(dict(row))
    statuses = {sid: series_status(rows, interval_seconds=interval_seconds)
                for sid, rows in sorted(by_series.items())}
    zero_valid = sorted(sid for sid, status in statuses.items() if status["observed_count"] == 0)
    core_zero_valid = sorted(sid for sid in zero_valid
                             if sid.startswith(core_series_prefixes))
    eligible = not zero_valid
    return {
        "schema": ELIGIBILITY_SCHEMA,
        "status": "ELIGIBLE" if eligible else NOT_ELIGIBLE,
        "eligible": eligible,
        "series_count": len(statuses),
        "eligible_series_count": sum(1 for s in statuses.values() if s["forecast_allowed"]),
        "not_eligible_series": zero_valid,
        "core_zero_valid_series": core_zero_valid,
        "healthy_from_other_series_allowed": eligible,
        "series": statuses,
        "advisory_only": ADVISORY_ONLY,
    }


def segment_series(
    rows: list[dict[str, Any]],
    *,
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
) -> list[dict[str, Any]]:
    """Split a series into contiguous, regime-pure segments without imputation.

    Segment boundaries are created by:
    * ``inactive_gap`` markers (semantic state boundary, not a numeric missing),
    * ``OBSERVATION_MISSING`` / unexplained missing buckets,
    * ``NO_EVENT_IN_WINDOW`` on sparse metrics (excluded, never zero-filled),
    * timestamp gaps or regime changes (``provider`` / ``delivery_mode``).

    No value is ever interpolated or forward-filled across a boundary.
    """
    ordered = sorted(rows, key=lambda r: str(r.get("sample_time", "")))
    segments: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    reasons: list[str] = []
    missing_observation = False

    def flush() -> None:
        nonlocal current, reasons, missing_observation
        if current:
            segments.append({
                "rows": current,
                "start": str(current[0].get("sample_time", "")),
                "end": str(current[-1].get("sample_time", "")),
                "boundary_reasons": sorted(set(reasons)),
                "observation_missing": missing_observation,
            })
        current, reasons, missing_observation = [], [], False

    for row in ordered:
        flags = set(row.get("quality_flags") or [])
        regime = row.get("regime_key", "default")
        boundary = ""
        if row.get("inactive_gap") or "INACTIVE_GAP" in flags:
            boundary = "INACTIVE_GAP"
            flush()
            reasons.append(boundary)
        elif "OBSERVATION_MISSING" in flags or ("NO_SOURCE_DATA" in flags and not row.get("is_observed")):
            boundary = "OBSERVATION_MISSING"
            missing_observation = True
            flush()
            reasons.append(boundary)
        elif flags.intersection(SPARSE_EVENT_METRICS) or "NO_EVENT_IN_WINDOW" in flags:
            boundary = "NO_EVENT_IN_WINDOW"
            flush()
            reasons.append(boundary)
        elif current:
            prev = current[-1]
            prev_t = parse_ts(prev.get("sample_time"))
            curr_t = parse_ts(row.get("sample_time"))
            delta = (curr_t - prev_t).total_seconds() if prev_t and curr_t else -1
            if delta <= 0 or delta > interval_seconds * 1.5:
                boundary = "IRREGULAR_GAP"
                flush()
                reasons.append(boundary)
            elif prev.get("source_schema", "") != row.get("source_schema", ""):
                boundary = "SOURCE_SCHEMA_SHIFT"
                flush()
                reasons.append(boundary)
            elif prev.get("regime_key", "default") != regime:
                boundary = "REGIME_SHIFT"
                flush()
                reasons.append(boundary)
        if boundary in ("INACTIVE_GAP", "OBSERVATION_MISSING", "NO_EVENT_IN_WINDOW"):
            continue  # boundary row is never part of a numeric segment
        current.append(row)
    flush()
    return segments


def audit_telemetry(
    root: str | os.PathLike,
    *,
    store_dir: str | os.PathLike | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read-only summary separating collector health from agent health."""
    root_path = Path(root)
    store = Path(store_dir) if store_dir else (root_path / "telemetry")
    health_rows = _read_jsonl(store / "sampler_health.jsonl")
    latest_health = health_rows[-1] if health_rows else None
    moment = (now or utc_now()).astimezone(timezone.utc)
    stale_telemetry = True
    if latest_health:
        sampled = parse_ts(latest_health.get("sampled_at"))
        stale_telemetry = sampled is None or (moment - sampled).total_seconds() > DEFAULT_INTERVAL_SECONDS * 5
    samples = load_samples(store)
    by_series: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in samples:
        by_series[str(row.get("series_id", ""))].append(row)
    statuses = {sid: series_status(rows) for sid, rows in sorted(by_series.items())}
    regimes = {
        sid: sorted({str(r.get("regime_key", "default")) for r in rows})
        for sid, rows in sorted(by_series.items())
    }
    eligibility = baseline_eligibility(samples)
    return {
        "schema": REPORT_SCHEMA,
        "generated_at": iso_utc(moment),
        "collector_healthy": bool(latest_health and latest_health.get("status") == "HEALTHY" and not stale_telemetry),
        "stale_telemetry": stale_telemetry,
        "latest_health": latest_health,
        "series_count": len(statuses),
        "sample_count": len(samples),
        "regimes": regimes,
        "series": statuses,
        "baseline_eligibility": eligibility,
        "advisory_only": ADVISORY_ONLY,
        "execution_authorized": EXECUTION_AUTHORIZED,
        "not_observed_fact": True,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="coord-telemetry-forecast", description="Read-only telemetry sampling and forecast advisory (v0.7.29)")
    parser.add_argument("--coord-root", default="coordination", help="AEP coordination root")
    sub = parser.add_subparsers(dest="action", required=True)

    status = sub.add_parser("status", help="Report collector health and series stages")
    status.add_argument("--store-dir", default="")

    audit = sub.add_parser("audit", help="Audit data quality and collector/agent separation")
    audit.add_argument("--store-dir", default="")

    sample = sub.add_parser("sample", help="Take one bounded 60s bucket sample")
    sample.add_argument("--store-dir", default="")
    sample.add_argument("--interval-seconds", type=int, default=DEFAULT_INTERVAL_SECONDS)
    sample.add_argument("--dry-run", action="store_true", help="Compute without appending to telemetry store")

    export = sub.add_parser("export", help="Export observed samples for a metric as JSONL")
    export.add_argument("--store-dir", default="")
    export.add_argument("--metric", default="")
    export.add_argument("--series-id", default="")

    # Deliberately no --auto-dispatch / --auto-checkpoint / --auto-failover /
    # --apply-risk flags in v0.7.29: advisory-only surface.
    baseline = sub.add_parser("baseline", help="Deterministic naive baseline evaluation")
    bsub = baseline.add_subparsers(dest="baseline_action", required=True)
    beval = bsub.add_parser("evaluate", help="Rolling-origin baseline comparison")
    beval.add_argument("--store-dir", default="")
    beval.add_argument("--metric", default="")
    beval.add_argument("--series-id", default="")
    beval.add_argument("--horizon", type=int, default=3)
    beval.add_argument("--min-history", type=int, default=32)

    timesfm = sub.add_parser("timesfm", help="TimesFM 2.5 advisory-only forecast")
    tsub = timesfm.add_subparsers(dest="timesfm_action", required=True)
    tfore = tsub.add_parser("forecast", help="Read-only forecast with baseline fallback")
    tfore.add_argument("--store-dir", default="")
    tfore.add_argument("--metric", default="heartbeat_gap_seconds")
    tfore.add_argument("--series-id", default="")
    tfore.add_argument("--horizon", type=int, default=3)
    tfore.add_argument("--baseline-only", action="store_true")
    tfore.add_argument("--startup-timeout", type=float, default=180.0)
    tfore.add_argument("--inference-timeout", type=float, default=10.0)

    report = sub.add_parser("report", help="Latest advisory report")
    rsub = report.add_subparsers(dest="report_action", required=True)
    rlatest = rsub.add_parser("latest", help="Latest collector health and series stages")
    rlatest.add_argument("--store-dir", default="")

    return parser


def handle(args: argparse.Namespace) -> dict[str, Any]:
    root = Path(args.coord_root)
    store = getattr(args, "store_dir", "") or None
    if args.action == "sample":
        now = utc_now()
        result = sample_bucket(root, now=now, interval_seconds=args.interval_seconds,
                               store_dir=store, persist=not args.dry_run)
        return result
    if args.action in ("status", "audit", "report"):
        return audit_telemetry(root, store_dir=store)
    if args.action == "export":
        rows = load_samples(store or (root / "telemetry"), metric=args.metric or None,
                            series_id=args.series_id or None)
        return {"schema": "aep-telemetry-export-v1", "count": len(rows), "samples": rows,
                "advisory_only": ADVISORY_ONLY}
    if args.action == "baseline":
        from . import forecast_baseline as fb
        rows = load_samples(store or (root / "telemetry"), metric=args.metric or None,
                            series_id=args.series_id or None)
        return fb.evaluate_all_baselines(rows, horizon=args.horizon, min_history=args.min_history)
    if args.action == "timesfm":
        from . import timesfm_advisory as ta
        rows = load_samples(store or (root / "telemetry"), metric=args.metric or None,
                            series_id=args.series_id or None)
        audit = audit_telemetry(root, store_dir=store)
        return ta.analyze(
            rows, metric=args.metric, horizon=args.horizon,
            collector_healthy=audit["collector_healthy"],
            baseline_only=args.baseline_only,
            startup_timeout=args.startup_timeout,
            inference_timeout=args.inference_timeout,
        )
    raise TelemetrySamplerError(f"unknown action: {args.action}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = handle(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
