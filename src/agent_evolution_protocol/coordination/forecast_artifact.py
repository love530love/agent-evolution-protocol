"""Integrity-verified forecast artifact envelope and consumer (v0.7.29-C).

Implements ChatGPT's AT13 extension for TimesFM forecast reports: bind the
prediction payload, source telemetry snapshot, model weights revision and
inference configuration, and verify on the **exact bytes consumed** (no
hash-then-reopen TOCTOU).

This module has no execution authority: the consumer returns a typed
``ValidatedAdvisory`` object, never a generic command dictionary.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from . import telemetry_sampler as ts

SCHEMA = "aep-forecast-artifact-envelope-v1"
VALIDATED_SCHEMA = "aep-validated-advisory-v1"
PRODUCER_VERSION = "aep-timesfm-advisory-v1"
ADVISORY_ONLY = True
EXECUTION_AUTHORIZED = False


class ForecastArtifactError(RuntimeError):
    """Raised when a forecast artifact fails integrity or policy verification."""


_CONSUMER_TOKEN = object()


@dataclass(frozen=True)
class ValidatedAdvisory:
    """Typed output of the consumer; cannot be forged outside this module."""

    schema: str
    advisory_only: bool
    execution_authorized: bool
    not_observed_fact: bool
    report_id: str
    model_revision: str
    model_weights_hash: str
    source_snapshot_hash: str
    predictions: list
    recommended_advisories: list
    evidence_class: str
    status: str
    trust_root: str
    signature_verified: bool
    _token: Any = field(repr=False, compare=False, default=None)

    def __post_init__(self) -> None:
        if self._token is not _CONSUMER_TOKEN:
            raise ForecastArtifactError("VALIDATED_ADVISORY_FORGERY")
        if self.schema != VALIDATED_SCHEMA or not self.advisory_only or self.execution_authorized:
            raise ForecastArtifactError("VALIDATED_ADVISORY_FORGERY:purpose")

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema, "advisory_only": self.advisory_only,
            "execution_authorized": self.execution_authorized,
            "not_observed_fact": self.not_observed_fact,
            "report_id": self.report_id, "model_revision": self.model_revision,
            "model_weights_hash": self.model_weights_hash,
            "source_snapshot_hash": self.source_snapshot_hash,
            "predictions": self.predictions,
            "recommended_advisories": self.recommended_advisories,
            "evidence_class": self.evidence_class, "status": self.status,
            "trust_root": self.trust_root, "signature_verified": self.signature_verified,
        }


def _envelope_hmac(envelope: Mapping[str, Any], payload: Mapping[str, Any], key: bytes) -> str:
    clean = {k: v for k, v in envelope.items() if k != "envelope_hmac"}
    material = canonical_json({"envelope": clean, "payload": payload}).encode("utf-8")
    return hmac.new(key, material, hashlib.sha256).hexdigest()


def _as_key(value: bytes | str) -> bytes:
    return value if isinstance(value, bytes) else value.encode("utf-8")


def canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_json(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def inference_config_hash(horizon: int, interval_seconds: int, *, quantiles=(0.1, 0.5, 0.9),
                          startup_timeout: float = 180.0,
                          inference_timeout: float = 10.0) -> str:
    return sha256_json({
        "horizon": horizon, "interval_seconds": interval_seconds,
        "quantiles": list(quantiles), "startup_timeout": startup_timeout,
        "inference_timeout": inference_timeout,
    })


def build_artifact(
    report: Mapping[str, Any],
    *,
    model_weights_hash: str = "",
    inference_config: Mapping[str, Any] | None = None,
    max_age_seconds: int = 600,
    signing_key: bytes | str | None = None,
) -> bytes:
    """Serialise one immutable artifact containing envelope + payload."""
    payload = dict(report)
    payload["advisory_only"] = True
    payload["execution_authorized"] = False
    config = dict(inference_config or {})
    config.setdefault("horizon", payload.get("forecast_horizon", 3))
    config.setdefault("interval_seconds", 60)
    envelope = {
        "schema": SCHEMA,
        "report_id": f"forecast-{payload.get('source_snapshot_hash', 'none')[:16]}-{payload.get('generated_at', '')}",
        "source_snapshot_hash": payload.get("source_snapshot_hash", ""),
        "model_weights_hash": model_weights_hash,
        "model_revision": payload.get("model_revision", "baseline"),
        "inference_config_hash": sha256_json(config),
        "forecast_payload_hash": sha256_json(payload),
        "producer_version": PRODUCER_VERSION,
        "created_at": payload.get("generated_at", ts.iso_utc(ts.utc_now())),
        "advisory_only": True,
        "execution_authorized": False,
        "max_age_seconds": max_age_seconds,
        "envelope_hmac": "",
    }
    if signing_key:
        envelope["envelope_hmac"] = _envelope_hmac(envelope, payload, _as_key(signing_key))
    return (canonical_json({"envelope": envelope, "payload": payload}) + "\n").encode("utf-8")


def consume_forecast_artifact(
    raw: bytes,
    *,
    expected_policy: Mapping[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify integrity, provenance, purpose and freshness on one byte buffer.

    ``expected_policy`` may declare ``source_snapshot_hash``, ``model_revision``,
    ``model_weights_hash``, ``inference_config_hash``, ``baseline_allowed`` and
    ``max_age_seconds``.  Missing required bindings fail closed.
    """
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ForecastArtifactError(f"FORECAST_MALFORMED:{type(exc).__name__}") from exc
    if not isinstance(document, dict) or "envelope" not in document or "payload" not in document:
        raise ForecastArtifactError("FORECAST_MALFORMED:missing_envelope_or_payload")
    envelope = document["envelope"]
    payload = document["payload"]
    if not isinstance(envelope, dict) or not isinstance(payload, dict):
        raise ForecastArtifactError("FORECAST_MALFORMED:invalid_types")
    if envelope.get("schema") != SCHEMA:
        raise ForecastArtifactError("FORECAST_SCHEMA_MISMATCH")
    # Verify the payload actually carried by these exact bytes.
    if sha256_json(payload) != envelope.get("forecast_payload_hash"):
        raise ForecastArtifactError("FORECAST_TAMPERED:payload_hash_mismatch")
    if envelope.get("advisory_only") is not True or envelope.get("execution_authorized") is not False:
        raise ForecastArtifactError("FORECAST_NOT_ADVISORY")
    if payload.get("advisory_only") is not True or payload.get("execution_authorized") is not False:
        raise ForecastArtifactError("FORECAST_NOT_ADVISORY")
    expected_snapshot = expected_policy.get("source_snapshot_hash")
    if expected_snapshot and expected_snapshot != envelope.get("source_snapshot_hash"):
        raise ForecastArtifactError("FORECAST_SOURCE_SNAPSHOT_MISMATCH")
    if not envelope.get("source_snapshot_hash"):
        raise ForecastArtifactError("FORECAST_SOURCE_SNAPSHOT_MISMATCH:missing")
    expected_revision = expected_policy.get("model_revision")
    if expected_revision and expected_revision != envelope.get("model_revision"):
        raise ForecastArtifactError("FORECAST_MODEL_REVISION_MISMATCH")
    expected_weights = expected_policy.get("model_weights_hash")
    if expected_weights and expected_weights != envelope.get("model_weights_hash"):
        raise ForecastArtifactError("FORECAST_MODEL_REVISION_MISMATCH:weights_hash")
    if envelope.get("model_revision") != "baseline" and not envelope.get("model_weights_hash"):
        raise ForecastArtifactError("FORECAST_MODEL_REVISION_MISMATCH:weights_unbound")
    if envelope.get("model_revision") == "baseline" and expected_policy.get("baseline_allowed") is False:
        raise ForecastArtifactError("FORECAST_MODEL_REVISION_MISMATCH:baseline_not_allowed")
    expected_config = expected_policy.get("inference_config_hash")
    if expected_config and expected_config != envelope.get("inference_config_hash"):
        raise ForecastArtifactError("FORECAST_CONFIG_MISMATCH")
    if not envelope.get("inference_config_hash"):
        raise ForecastArtifactError("FORECAST_CONFIG_MISMATCH:missing")
    key = expected_policy.get("hmac_key")
    if key:
        expected_hmac = _envelope_hmac(envelope, payload, _as_key(key))
        if not hmac.compare_digest(str(envelope.get("envelope_hmac") or ""), expected_hmac):
            raise ForecastArtifactError("FORECAST_ENVELOPE_FORGERY:hmac_mismatch")
        trust_root, signature_verified = "HMAC", True
    else:
        trust_root, signature_verified = "INTERNAL_ONLY", False
    created = ts.parse_ts(envelope.get("created_at"))
    moment = (now or ts.utc_now()).astimezone(__import__("datetime").timezone.utc)
    max_age = int(expected_policy.get("max_age_seconds") or envelope.get("max_age_seconds") or 600)
    if created is None or (moment - created).total_seconds() > max_age:
        raise ForecastArtifactError("FORECAST_STALE")
    return ValidatedAdvisory(
        schema=VALIDATED_SCHEMA,
        advisory_only=True,
        execution_authorized=False,
        not_observed_fact=True,
        report_id=str(envelope.get("report_id") or ""),
        model_revision=str(envelope.get("model_revision") or ""),
        model_weights_hash=str(envelope.get("model_weights_hash") or ""),
        source_snapshot_hash=str(envelope.get("source_snapshot_hash") or ""),
        predictions=list(payload.get("predictions", [])),
        recommended_advisories=list(payload.get("recommended_advisories", [])),
        evidence_class=str(payload.get("evidence_class", "")),
        status=str(payload.get("status", "")),
        trust_root=trust_root,
        signature_verified=signature_verified,
        _token=_CONSUMER_TOKEN,
    )


def consume_forecast_file(path: str | object, **kwargs: Any) -> dict[str, Any]:
    """Read the file once and verify + consume that exact byte buffer."""
    with open(path, "rb") as handle:
        raw = handle.read()
    return consume_forecast_artifact(raw, **kwargs)
