"""v0.8.2 schema/validator bidirectional contract and machine-checked surfaces.

* Deterministic generation of the four new JSON Schemas from Python constants,
  compared canonically (byte-for-byte after canonical JSON) with repository files.
* Valid Python-produced samples must pass both Python validators and JSON Schema.
* Schema-expressible invalid samples must be rejected by both sides.
* Semantic-only rules (digest, sorted lists, calendar dates, cross-field counts)
  are enumerated explicitly and asserted to be rejected by Python.
* Error catalog, CLI risk classification and skill manifest are machine-checked.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

from agent_evolution_protocol.coordination import (
    _safe_paths,
    model_admission,
    provider_failover,
    provider_health as ph,
    review_transport,
    session_handoff as sh,
)

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = ROOT / "schemas"
NOW = "2026-12-29T00:00:00Z"
DIGEST = "1" * 64

UTC = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
HEX64 = r"^[0-9a-f]{64}$"
HEX40 = r"^[0-9a-f]{40}$"
CLEAN = provider_failover.CLEAN_TEXT_PATTERN
PATH_PATTERN = _safe_paths.RELATIVE_PATH_PATTERN
LABEL = _safe_paths.SAFE_LABEL_PATTERN
NO_CONTROL = r"^[^\x00-\x1f\x7f]+$"

SCHEMAS = {
    "state": "provider-health-v1.schema.json",
    "event": "provider-health-event-v1.schema.json",
    "plan": "provider-failover-v1.schema.json",
    "pack": "session-handoff-v1.schema.json",
}


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load_schema(name: str) -> dict:
    return json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))


def _validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(_load_schema(name))


def _utc() -> dict:
    return {"type": "string", "pattern": UTC}


def _nullable_utc() -> dict:
    return {"type": ["string", "null"], "pattern": UTC}


# ---------------------------------------------------------------------------
# Deterministic generators from Python constants
# ---------------------------------------------------------------------------

def _expected_event_schema() -> dict:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://agent-evolution-protocol.local/schemas/provider-health-event-v1.schema.json",
        "title": "AEP Provider Health Observation Event v1",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema", "source", "config_digest", "outcome", "observed_at_utc",
            "observation_seq", "identity_verified", "owner_id", "http_status",
            "retry_after_seconds", "lease_id",
        ],
        "properties": {
            "schema": {"const": ph.EVENT_SCHEMA},
            "source": {"const": "host-observed"},
            "config_digest": {"type": "string", "pattern": HEX64},
            "outcome": {"type": "string", "enum": list(ph.OUTCOMES)},
            "observed_at_utc": _utc(),
            "observation_seq": {"type": "integer", "minimum": 0, "maximum": ph.MAX_SEQ},
            "identity_verified": {"type": "boolean"},
            "owner_id": {"type": "string", "pattern": LABEL},
            "http_status": {"type": ["integer", "null"], "minimum": 100, "maximum": 599},
            "retry_after_seconds": {
                "type": ["integer", "null"], "minimum": 0, "maximum": ph.MAX_RETRY_AFTER
            },
            "lease_id": {"type": ["string", "null"], "pattern": HEX64},
        },
        "allOf": [
            {
                "if": {"properties": {"outcome": {"const": "success"}}, "required": ["outcome"]},
                "then": {
                    "properties": {
                        "http_status": {"type": "integer", "minimum": 200, "maximum": 299},
                        "identity_verified": {"const": True},
                        "retry_after_seconds": {"const": None},
                    }
                },
            },
            {
                "if": {"properties": {"outcome": {"const": "rate_limited"}}, "required": ["outcome"]},
                "then": {
                    "properties": {
                        "http_status": {"const": 429},
                        "identity_verified": {"const": True},
                    }
                },
            },
            {
                "if": {"properties": {"outcome": {"const": "quota_exhausted"}}, "required": ["outcome"]},
                "then": {
                    "properties": {
                        "http_status": {"enum": [402, 403]},
                        "identity_verified": {"const": True},
                    }
                },
            },
            {
                "if": {"properties": {"outcome": {"const": "server_error"}}, "required": ["outcome"]},
                "then": {
                    "properties": {
                        "http_status": {"type": "integer", "minimum": 500, "maximum": 599},
                        "identity_verified": {"const": True},
                    }
                },
            },
            {
                "if": {
                    "properties": {"outcome": {"enum": ["timeout", "network_error"]}},
                    "required": ["outcome"],
                },
                "then": {"properties": {"identity_verified": {"const": True}}},
            },
            {
                "if": {"properties": {"outcome": {"const": "identity_mismatch"}}, "required": ["outcome"]},
                "then": {
                    "properties": {
                        "identity_verified": {"const": False},
                        "retry_after_seconds": {"const": None},
                    }
                },
            },
        ],
    }


def _expected_state_schema() -> dict:
    fault_states = list(ph.FAULT_STATES)
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://agent-evolution-protocol.local/schemas/provider-health-v1.schema.json",
        "title": "AEP Provider Health State v1",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema", "provider", "config_digest", "state", "policy",
            "consecutive_failures", "cooldown_until_utc", "last_outcome",
            "last_outcome_certainty", "indeterminate_count", "last_observed_at_utc",
            "last_observation_seq", "revision", "updated_at_utc",
            "reset_reason", "reset_at_utc", "reset_actor", "probe_lease",
        ],
        "properties": {
            "schema": {"const": ph.SCHEMA},
            "provider": {"type": "string", "pattern": ph.PROVIDER_PATTERN},
            "config_digest": {"type": "string", "pattern": HEX64},
            "state": {"type": "string", "enum": list(ph.STATES)},
            "policy": {
                "type": "object",
                "additionalProperties": False,
                "required": ["policy_version", "degraded_failure_threshold"],
                "properties": {
                    "policy_version": {"const": ph.POLICY_VERSION},
                    "degraded_failure_threshold": {
                        "type": "integer",
                        "minimum": ph.MIN_DEGRADED_FAILURE_THRESHOLD,
                        "maximum": ph.MAX_DEGRADED_FAILURE_THRESHOLD,
                    },
                },
            },
            "consecutive_failures": {
                "type": "integer", "minimum": 0, "maximum": ph.MAX_FAILURES
            },
            "cooldown_until_utc": _nullable_utc(),
            "last_outcome": {"type": ["string", "null"], "enum": [*ph.OUTCOMES, None]},
            "last_outcome_certainty": {
                "type": ["string", "null"], "enum": [*ph.CERTAINTIES, None]
            },
            "indeterminate_count": {
                "type": "integer", "minimum": 0, "maximum": ph.MAX_FAILURES
            },
            "last_observed_at_utc": _nullable_utc(),
            "last_observation_seq": {
                "type": "integer", "minimum": -1, "maximum": ph.MAX_SEQ
            },
            "revision": {"type": "integer", "minimum": 0, "maximum": ph.MAX_SEQ},
            "updated_at_utc": _utc(),
            "reset_reason": {
                "type": ["string", "null"],
                "minLength": 1,
                "maxLength": ph.MAX_REASON_CHARS,
                "pattern": NO_CONTROL,
            },
            "reset_at_utc": _nullable_utc(),
            "reset_actor": {"type": ["string", "null"], "pattern": LABEL},
            "probe_lease": {
                "type": ["object", "null"],
                "additionalProperties": False,
                "required": [
                    "lease_id", "config_digest", "owner_id", "acquired_at_utc", "expires_at_utc"
                ],
                "properties": {
                    "lease_id": {"type": "string", "pattern": HEX64},
                    "config_digest": {"type": "string", "pattern": HEX64},
                    "owner_id": {"type": "string", "pattern": LABEL},
                    "acquired_at_utc": _utc(),
                    "expires_at_utc": _utc(),
                },
            },
        },
        "allOf": [
            {
                "if": {"properties": {"state": {"const": "HEALTHY"}}, "required": ["state"]},
                "then": {
                    "properties": {
                        "cooldown_until_utc": {"const": None},
                        "probe_lease": {"const": None},
                    }
                },
            },
            {
                "if": {
                    "properties": {"state": {"enum": fault_states}},
                    "required": ["state"],
                },
                "then": {
                    "properties": {
                        "cooldown_until_utc": _utc(),
                        "consecutive_failures": {"type": "integer", "minimum": 1},
                    }
                },
            },
            {
                "if": {
                    "properties": {"state": {"const": "IDENTITY_LOCKED"}},
                    "required": ["state"],
                },
                "then": {
                    "properties": {
                        "cooldown_until_utc": {"const": None},
                        "probe_lease": {"const": None},
                        "last_outcome": {"const": "identity_mismatch"},
                        "consecutive_failures": {"type": "integer", "minimum": 1},
                    }
                },
            },
            {
                "if": {
                    "properties": {"last_outcome": {"const": None}},
                    "required": ["last_outcome"],
                },
                "then": {"properties": {"last_outcome_certainty": {"const": None}}},
            },
            {
                "if": {
                    "properties": {"last_outcome": {"const": "timeout"}},
                    "required": ["last_outcome"],
                },
                "then": {"properties": {"last_outcome_certainty": {"const": "INDETERMINATE"}}},
            },
            {
                "if": {
                    "properties": {
                        "last_outcome": {
                            "enum": [o for o in ph.OUTCOMES if o != "timeout"]
                        }
                    },
                    "required": ["last_outcome"],
                },
                "then": {"properties": {"last_outcome_certainty": {"const": "CERTAIN"}}},
            },
            {
                "if": {
                    "properties": {"last_observation_seq": {"const": -1}},
                    "required": ["last_observation_seq"],
                },
                "then": {
                    "properties": {
                        "last_observed_at_utc": {"const": None},
                        "last_outcome": {"const": None},
                    }
                },
            },
            {
                "if": {
                    "properties": {"last_observation_seq": {"minimum": 0}},
                    "required": ["last_observation_seq"],
                },
                "then": {
                    "properties": {
                        "last_observed_at_utc": _utc(),
                        "last_outcome": {"type": "string"},
                    }
                },
            },
            {
                "if": {
                    "properties": {"reset_reason": {"const": None}},
                    "required": ["reset_reason"],
                },
                "then": {"properties": {"reset_at_utc": {"const": None}}},
            },
            {
                "if": {
                    "properties": {"reset_at_utc": {"const": None}},
                    "required": ["reset_at_utc"],
                },
                "then": {"properties": {"reset_reason": {"const": None}}},
            },
        ],
    }


def _clean_text() -> dict:
    return {"type": "string", "pattern": CLEAN}


def _expected_plan_schema() -> dict:
    max_index = provider_failover.MAX_CANDIDATES - 1
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://agent-evolution-protocol.local/schemas/provider-failover-v1.schema.json",
        "title": "AEP Provider Failover Plan v1",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema", "read_only", "execution_authorized", "probe_lease_acquired",
            "evaluated_at_utc", "eligible", "selected", "reason_code", "candidates",
        ],
        "properties": {
            "schema": {"const": provider_failover.SCHEMA},
            "read_only": {"const": True},
            "execution_authorized": {"const": False},
            "probe_lease_acquired": {"const": False},
            "evaluated_at_utc": _utc(),
            "eligible": {"type": "boolean"},
            "selected": {
                "type": ["object", "null"],
                "additionalProperties": False,
                "required": [
                    "config_digest", "admission_id", "provider", "model_id",
                    "request_config", "effective_state", "probe", "priority_index",
                ],
                "properties": {
                    "config_digest": {"type": "string", "pattern": HEX64},
                    "admission_id": _clean_text(),
                    "provider": _clean_text(),
                    "model_id": _clean_text(),
                    "request_config": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": list(model_admission.CONFIG_FIELDS),
                        "properties": {
                            "provider": _clean_text(),
                            "model_id": _clean_text(),
                            "model_version": _clean_text(),
                            "quant": _clean_text(),
                            "enable_thinking": {"type": "boolean"},
                            "max_tokens": {"type": "integer", "minimum": 1},
                            "temperature": {"type": "number", "minimum": 0, "maximum": 2},
                            "prompt_profile_sha256": {"type": "string", "pattern": HEX64},
                            "model_artifact_sha256": {
                                "type": ["string", "null"], "pattern": HEX64
                            },
                        },
                    },
                    "effective_state": {"type": "string", "enum": ["HEALTHY", "HALF_OPEN"]},
                    "probe": {"type": "boolean"},
                    "priority_index": {
                        "type": ["integer", "null"], "minimum": 0, "maximum": max_index
                    },
                },
            },
            "reason_code": {"type": ["string", "null"], "enum": [provider_failover.NO_ELIGIBLE_CODE, None]},
            "candidates": {
                "type": "array",
                "maxItems": provider_failover.MAX_CANDIDATES,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "config_digest", "admission_id", "provider", "model_id",
                        "admission_status", "persisted_state", "effective_state",
                        "cooldown_until_utc", "cooldown_elapsed", "consecutive_failures",
                        "last_outcome_certainty", "probe_lease_active", "priority_index",
                        "eligible", "ineligible_reason",
                    ],
                    "properties": {
                        "config_digest": {"type": "string", "pattern": HEX64},
                        "admission_id": _clean_text(),
                        "provider": _clean_text(),
                        "model_id": _clean_text(),
                        "admission_status": {
                            "type": "string", "enum": ["admitted", "revoked"]
                        },
                        "persisted_state": {
                            "type": ["string", "null"], "enum": [*ph.STATES, None]
                        },
                        "effective_state": {
                            "type": ["string", "null"],
                            "enum": [
                                "HEALTHY", "HALF_OPEN",
                                *[s for s in ph.STATES if s != "HEALTHY"], None,
                            ],
                        },
                        "cooldown_until_utc": _nullable_utc(),
                        "cooldown_elapsed": {"type": ["boolean", "null"]},
                        "consecutive_failures": {
                            "type": ["integer", "null"], "minimum": 0, "maximum": ph.MAX_FAILURES
                        },
                        "last_outcome_certainty": {
                            "type": ["string", "null"], "enum": [*ph.CERTAINTIES, None]
                        },
                        "probe_lease_active": {"type": ["boolean", "null"]},
                        "priority_index": {
                            "type": ["integer", "null"], "minimum": 0, "maximum": max_index
                        },
                        "eligible": {"type": "boolean"},
                        "ineligible_reason": {
                            "type": ["string", "null"],
                            "enum": [*provider_failover._INELIGIBLE_REASONS, None],
                        },
                    },
                    "allOf": [
                        {
                            "if": {
                                "properties": {"eligible": {"const": True}},
                                "required": ["eligible"],
                            },
                            "then": {"properties": {"ineligible_reason": {"const": None}}},
                        },
                        {
                            "if": {
                                "properties": {"eligible": {"const": False}},
                                "required": ["eligible"],
                            },
                            "then": {"properties": {"ineligible_reason": {"type": "string"}}},
                        },
                    ],
                },
            },
        },
        "allOf": [
            {
                "if": {
                    "properties": {"eligible": {"const": False}},
                    "required": ["eligible"],
                },
                "then": {
                    "properties": {
                        "selected": {"const": None},
                        "reason_code": {"const": provider_failover.NO_ELIGIBLE_CODE},
                    }
                },
            },
            {
                "if": {
                    "properties": {"eligible": {"const": True}},
                    "required": ["eligible"],
                },
                "then": {
                    "properties": {
                        "selected": {"type": "object"},
                        "reason_code": {"const": None},
                    }
                },
            },
            {
                "if": {
                    "properties": {
                        "selected": {
                            "type": "object",
                            "properties": {"effective_state": {"const": "HEALTHY"}},
                            "required": ["effective_state"],
                        }
                    },
                    "required": ["selected"],
                },
                "then": {
                    "properties": {"selected": {"properties": {"probe": {"const": False}}}}
                },
            },
            {
                "if": {
                    "properties": {
                        "selected": {
                            "type": "object",
                            "properties": {"effective_state": {"const": "HALF_OPEN"}},
                            "required": ["effective_state"],
                        }
                    },
                    "required": ["selected"],
                },
                "then": {
                    "properties": {"selected": {"properties": {"probe": {"const": True}}}}
                },
            },
        ],
    }


def _expected_pack_schema() -> dict:
    path_obj = {
        "type": "string",
        "minLength": 1,
        "maxLength": _safe_paths.MAX_PATH_LENGTH,
        "pattern": PATH_PATTERN,
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://agent-evolution-protocol.local/schemas/session-handoff-v1.schema.json",
        "title": "AEP Cross-Session Handoff Pack v1",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema", "created_at_utc", "head_commit", "repository_root_commit",
            "worktree_clean", "target_role", "controlled_files", "anchor_pack",
            "review_state", "delta", "handoff_sha256",
        ],
        "properties": {
            "schema": {"const": sh.SCHEMA},
            "created_at_utc": _utc(),
            "head_commit": {"type": "string", "pattern": HEX40},
            "repository_root_commit": {"type": "string", "pattern": HEX40},
            "worktree_clean": {"const": True},
            "target_role": {"type": ["string", "null"], "pattern": LABEL},
            "controlled_files": {
                "type": "array",
                "maxItems": sh.MAX_FILES,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["path", "sha256", "bytes"],
                    "properties": {
                        "path": copy.deepcopy(path_obj),
                        "sha256": {"type": "string", "pattern": HEX64},
                        "bytes": {
                            "type": "integer", "minimum": 0, "maximum": sh.MAX_FILE_BYTES
                        },
                    },
                },
            },
            "anchor_pack": {
                "type": ["object", "null"],
                "additionalProperties": False,
                "required": ["pointer_path", "pack_sha256", "manifest_sha256"],
                "properties": {
                    "pointer_path": copy.deepcopy(path_obj),
                    "pack_sha256": {"type": "string", "pattern": HEX64},
                    "manifest_sha256": {"type": "string", "pattern": HEX64},
                },
            },
            "review_state": {
                "type": ["object", "null"],
                "additionalProperties": False,
                "required": [
                    "state_path", "state_sha256", "overall", "chunks_total",
                    "chunks_acked", "verdict_sha256",
                ],
                "properties": {
                    "state_path": copy.deepcopy(path_obj),
                    "state_sha256": {"type": "string", "pattern": HEX64},
                    "overall": {"type": "string", "enum": ["ACTIVE", "FINALIZED"]},
                    "chunks_total": {
                        "type": "integer", "minimum": 1, "maximum": sh.MAX_REVIEW_CHUNKS
                    },
                    "chunks_acked": {
                        "type": "integer", "minimum": 0, "maximum": sh.MAX_REVIEW_CHUNKS
                    },
                    "verdict_sha256": {"type": ["string", "null"], "pattern": HEX64},
                },
                "allOf": [
                    {
                        "if": {
                            "properties": {"overall": {"const": "ACTIVE"}},
                            "required": ["overall"],
                        },
                        "then": {"properties": {"verdict_sha256": {"const": None}}},
                    },
                    {
                        "if": {
                            "properties": {"overall": {"const": "FINALIZED"}},
                            "required": ["overall"],
                        },
                        "then": {
                            "properties": {
                                "verdict_sha256": {"type": "string", "pattern": HEX64}
                            }
                        },
                    },
                ],
            },
            "delta": {
                "type": "object",
                "additionalProperties": False,
                "required": ["summary_lines", "referenced_files"],
                "properties": {
                    "summary_lines": {
                        "type": "array",
                        "maxItems": sh.MAX_DELTA_LINES,
                        "items": {
                            "type": "string",
                            "maxLength": sh.MAX_DELTA_LINE_CHARS,
                            "pattern": r"^[^\x00-\x1f\x7f]*$",
                        },
                    },
                    "referenced_files": {
                        "type": "array",
                        "maxItems": sh.MAX_REFERENCED_FILES,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["path", "sha256"],
                            "properties": {
                                "path": copy.deepcopy(path_obj),
                                "sha256": {"type": "string", "pattern": HEX64},
                            },
                        },
                    },
                },
            },
            "handoff_sha256": {"type": "string", "pattern": HEX64},
        },
    }


GENERATORS = {
    "state": _expected_state_schema,
    "event": _expected_event_schema,
    "plan": _expected_plan_schema,
    "pack": _expected_pack_schema,
}


# ---------------------------------------------------------------------------
# Sample builders
# ---------------------------------------------------------------------------

def _event(digest: str, *, outcome: str = "success", seq: int = 0, at: str = NOW,
           http_status: int | None = 200, identity_verified: bool = True,
           owner_id: str = "worker-1", retry_after: int | None = None,
           lease_id: str | None = None) -> dict:
    return {
        "schema": ph.EVENT_SCHEMA,
        "source": "host-observed",
        "config_digest": digest,
        "outcome": outcome,
        "observed_at_utc": at,
        "observation_seq": seq,
        "identity_verified": identity_verified,
        "owner_id": owner_id,
        "http_status": http_status,
        "retry_after_seconds": retry_after,
        "lease_id": lease_id,
    }


def _entry(model_id: str, max_tokens: int = 512, status: str = "admitted") -> dict:
    return {
        "admission_id": f"{model_id}-{max_tokens}-{status}",
        "admission_status": status,
        "evaluation_suite_version": "aep-test-v1",
        "evaluation_result_digest": "a" * 64,
        "issued_at": "2026-12-28T00:00:00Z",
        "notes": "test",
        "provider": "lmstudio",
        "model_id": model_id,
        "model_version": f"{model_id}.gguf",
        "quant": "Q4_K_M",
        "enable_thinking": True,
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "prompt_profile_sha256": "b" * 64,
        "model_artifact_sha256": "c" * 64,
    }


def _digest_of(entry: dict) -> str:
    config = {field: entry[field] for field in model_admission.CONFIG_FIELDS}
    return model_admission.config_digest(model_admission.normalize_config(config))


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=20, shell=False, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


class SchemaGenerationTests(unittest.TestCase):
    def test_generated_schemas_match_repository_bytes_canonically(self):
        for key, filename in SCHEMAS.items():
            with self.subTest(schema=filename):
                recorded = _load_schema(filename)
                generated = GENERATORS[key]()
                self.assertEqual(
                    _canonical(recorded), _canonical(generated),
                    f"{filename} drifted from Python constants")
                self.assertTrue(recorded["$id"].endswith(filename))
                self.assertFalse(recorded["additionalProperties"])

    def test_path_pattern_mirrors_python_validator(self):
        valid = ["b.txt", "docs/a.txt", "a/b/c.bin", "file with space.txt"]
        invalid = ["", "/abs", "C:/x", "a\\b", "../x", "a/../b", "a//b", "a/", "a/./b", "a\nb"]
        for value in valid:
            self.assertEqual(_safe_paths.validate_relative_path(value), value)
            self.assertRegex(value, PATH_PATTERN)
        for value in invalid:
            with self.assertRaises(_safe_paths.PathSafetyError):
                _safe_paths.validate_relative_path(value)
            self.assertNotRegex(value, PATH_PATTERN)

    def test_clean_text_pattern_mirrors_g1_clean_text(self):
        accepted = ["lmstudio", "Model-1", "a b", "x"]
        rejected = ["", " leading", "trailing ", "bad\nname", "bad\x00name"]
        for value in accepted:
            self.assertEqual(model_admission._clean_text(value, "provider", reason="x"), value)
            self.assertRegex(value, CLEAN)
        for value in rejected:
            with self.assertRaises(model_admission.AdmissionError):
                model_admission._clean_text(value, "provider", reason="x")
            self.assertNotRegex(value, CLEAN)


class BidirectionalContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        cls.coord = cls.base / "coord"
        cls.coord.mkdir()
        ph.init_state_file(cls.coord, provider="lmstudio", config_digest=DIGEST, now_utc=NOW)
        ph.record_observation(
            cls.coord, provider="lmstudio", config_digest=DIGEST,
            event=_event(DIGEST, outcome="rate_limited", seq=0, http_status=429, retry_after=0),
            expected_revision=0, now_utc=NOW)
        cls.leased_state = ph.acquire_probe_lease(
            cls.coord, provider="lmstudio", config_digest=DIGEST, owner_id="worker-1",
            now_utc=NOW, expected_revision=1, ttl_seconds=30)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    # --- valid samples -----------------------------------------------------
    def _valid_states(self) -> list[dict]:
        initial = ph.initial_state("lmstudio", DIGEST, now_utc=NOW)
        degraded = initial
        for index in range(3):
            at = f"2026-12-29T00:00:0{index}Z"
            degraded = ph.transition_health_state(
                degraded,
                _event(DIGEST, outcome="server_error", seq=index, at=at, http_status=500),
                now_utc=at)
        locked = ph.transition_health_state(
            initial,
            _event(DIGEST, outcome="identity_mismatch", seq=0, http_status=None,
                   identity_verified=False),
            now_utc=NOW)
        return [initial, degraded, locked, self.leased_state]

    def _valid_events(self) -> list[dict]:
        return [
            _event(DIGEST, outcome="success"),
            _event(DIGEST, outcome="rate_limited", http_status=429, retry_after=5),
            _event(DIGEST, outcome="quota_exhausted", http_status=402),
            _event(DIGEST, outcome="server_error", http_status=500),
            _event(DIGEST, outcome="timeout", http_status=None),
            _event(DIGEST, outcome="network_error", http_status=None),
            _event(DIGEST, outcome="identity_mismatch", http_status=None,
                   identity_verified=False),
        ]

    def _registry_and_health(self):
        entries = [_entry("model-a", 512), _entry("model-b", 256)]
        registry = model_admission.validate_registry(
            {"schema": model_admission.SCHEMA, "entries": entries})
        digests = [_digest_of(e) for e in entries]
        healthy = {
            d: ph.initial_state("lmstudio", d, now_utc=NOW) for d in digests
        }
        half_open = dict(healthy)
        half_open[digests[0]] = ph.transition_health_state(
            ph.initial_state("lmstudio", digests[0], now_utc=NOW),
            _event(digests[0], outcome="rate_limited", seq=0, http_status=429, retry_after=0),
            now_utc=NOW)
        return registry, digests, healthy, half_open

    def _valid_plans(self) -> list[dict]:
        registry, digests, healthy, half_open = self._registry_and_health()
        return [
            provider_failover.select_provider(
                registry, healthy, priority=[digests[0], digests[1]], now_utc=NOW),
            provider_failover.select_provider(
                registry, half_open, priority=[digests[0], digests[1]], now_utc=NOW),
            provider_failover.select_provider(registry, {}, priority=[], now_utc=NOW),
        ]

    def _valid_packs(self) -> list[dict]:
        repo = self.root / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "test@example.invalid")
        _git(repo, "config", "user.name", "test")
        (repo / "docs").mkdir()
        (repo / "docs" / "a.txt").write_text("alpha\n", encoding="utf-8")
        (repo / "b.txt").write_text("beta\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "base")
        out = self.root / "out"
        out.mkdir()
        pack1 = sh.build_handoff_pack(
            repo, out_path=out / "one.json", controlled_files=["docs/a.txt", "b.txt"],
            now_utc=NOW, delta_summary_lines=["next step"],
            delta_referenced_files=["b.txt"], target_role="chatgpt")
        state = review_transport.init_state("AEP", "c" * 64, 2)
        (repo / "review_state.json").write_text(
            json.dumps(state, sort_keys=True), encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "review")
        pack2 = sh.build_handoff_pack(
            repo, out_path=out / "two.json", controlled_files=["b.txt"],
            now_utc=NOW, review_state="review_state.json")
        return [pack1, pack2]

    def test_valid_samples_pass_python_and_schema(self):
        state_schema = _validator(SCHEMAS["state"])
        for state in self._valid_states():
            ph.validate_state(state)
            self.assertTrue(state_schema.is_valid(state), state_schema.iter_errors(state))
        event_schema = _validator(SCHEMAS["event"])
        for event in self._valid_events():
            ph.validate_event(event, now_utc=NOW)
            self.assertTrue(event_schema.is_valid(event))
        plan_schema = _validator(SCHEMAS["plan"])
        for plan in self._valid_plans():
            provider_failover.validate_plan(plan)
            self.assertTrue(plan_schema.is_valid(plan), list(plan_schema.iter_errors(plan)))
        pack_schema = _validator(SCHEMAS["pack"])
        for pack in self._valid_packs():
            sh.validate_handoff_pack(pack)
            self.assertTrue(pack_schema.is_valid(pack), list(pack_schema.iter_errors(pack)))

    # --- schema-expressible invalid samples --------------------------------
    def _assert_both_reject(self, schema_key: str, python_validator, sample: dict,
                            mutators: list[tuple[str, object]]):
        schema_validator = _validator(SCHEMAS[schema_key])
        for name, mutate in mutators:
            with self.subTest(case=name):
                mutated = copy.deepcopy(sample)
                mutate(mutated)
                with self.assertRaises(Exception):
                    python_validator(mutated)
                errors = list(schema_validator.iter_errors(mutated))
                self.assertTrue(errors, f"schema accepted invalid sample: {name}")

    def test_state_invalid_samples_rejected_by_both(self):
        base = copy.deepcopy(self.leased_state)

        def setv(key, value):
            return lambda d: d.__setitem__(key, value)

        def drop(key):
            return lambda d: d.pop(key)

        mutators = [
            ("missing_field", drop("state")),
            ("extra_field", setv("extra", 1)),
            ("bad_schema", setv("schema", "x")),
            ("bad_state", setv("state", "BROKEN")),
            ("revision_negative", setv("revision", -1)),
            ("bool_failures", setv("consecutive_failures", True)),
            ("bad_time", setv("updated_at_utc", "2026-12-29 00:00:00")),
            ("bad_provider", setv("provider", "UPPER")),
            ("short_digest", setv("config_digest", "abc")),
            ("policy_zero", lambda d: d["policy"].__setitem__("degraded_failure_threshold", 0)),
            ("healthy_with_cooldown", lambda d: d.update(
                {"state": "HEALTHY", "probe_lease": None})),
            ("fault_without_cooldown", setv("cooldown_until_utc", None)),
            ("locked_success", lambda d: d.update(
                {"state": "IDENTITY_LOCKED", "probe_lease": None,
                 "last_outcome": "success"})),
            ("timeout_certain", lambda d: d.update(
                {"last_outcome": "timeout", "last_outcome_certainty": "CERTAIN"})),
            ("empty_seq_with_outcome", setv("last_observation_seq", -1)),
            ("reset_reason_without_time", lambda d: d.update(
                {"reset_reason": "x", "reset_at_utc": None})),
            ("reset_reason_control", lambda d: d.update(
                {"reset_reason": "bad\nreason", "reset_at_utc": NOW})),
            ("bad_certainty", setv("last_outcome_certainty", "MAYBE")),
        ]
        self._assert_both_reject("state", ph.validate_state, base, mutators)

    def test_event_invalid_samples_rejected_by_both(self):
        base = _event(DIGEST, outcome="rate_limited", http_status=429, retry_after=5)

        def setv(key, value):
            return lambda d: d.__setitem__(key, value)

        def drop(key):
            return lambda d: d.pop(key)

        mutators = [
            ("missing_field", drop("outcome")),
            ("extra_field", setv("extra", 1)),
            ("bad_source", setv("source", "model")),
            ("bad_outcome", setv("outcome", "bogus")),
            ("negative_seq", setv("observation_seq", -1)),
            ("bool_seq", setv("observation_seq", True)),
            ("success_429", lambda d: d.update(
                {"outcome": "success", "http_status": 429, "retry_after_seconds": None})),
            ("success_unverified", lambda d: d.update(
                {"outcome": "success", "http_status": 200, "retry_after_seconds": None,
                 "identity_verified": False})),
            ("success_retry_after", lambda d: d.update(
                {"outcome": "success", "http_status": 200})),
            ("rate_500", setv("http_status", 500)),
            ("retry_negative", setv("retry_after_seconds", -1)),
            ("quota_500", lambda d: d.update(
                {"outcome": "quota_exhausted", "http_status": 500})),
            ("server_404", lambda d: d.update(
                {"outcome": "server_error", "http_status": 404})),
            ("timeout_unverified", lambda d: d.update(
                {"outcome": "timeout", "http_status": None, "retry_after_seconds": None,
                 "identity_verified": False})),
            ("mismatch_verified", lambda d: d.update(
                {"outcome": "identity_mismatch", "http_status": None,
                 "retry_after_seconds": None, "identity_verified": True})),
            ("mismatch_retry", lambda d: d.update(
                {"outcome": "identity_mismatch", "http_status": None,
                 "identity_verified": False})),
            ("bad_lease", setv("lease_id", "xyz")),
            ("bad_owner", setv("owner_id", "bad owner")),
        ]
        self._assert_both_reject(
            "event", lambda e: ph.validate_event(e, now_utc=NOW), base, mutators)

    def test_plan_invalid_samples_rejected_by_both(self):
        base = copy.deepcopy(self._valid_plans()[0])

        def setv(key, value):
            return lambda d: d.__setitem__(key, value)

        def drop(key):
            return lambda d: d.pop(key)

        mutators = [
            ("missing_field", drop("candidates")),
            ("extra_field", setv("extra", 1)),
            ("bad_schema", setv("schema", "x")),
            ("not_read_only", setv("read_only", False)),
            ("authorizes_execution", setv("execution_authorized", True)),
            ("claims_lease", setv("probe_lease_acquired", True)),
            ("probe_true_healthy", lambda d: d["selected"].__setitem__("probe", True)),
            ("bad_temp", lambda d: d["selected"]["request_config"].__setitem__("temperature", 3)),
            ("zero_tokens", lambda d: d["selected"]["request_config"].__setitem__("max_tokens", 0)),
            ("bad_artifact", lambda d: d["selected"]["request_config"].__setitem__(
                "model_artifact_sha256", "zz")),
            ("bad_priority_index", lambda d: d["selected"].__setitem__("priority_index", 256)),
            ("bad_candidate_status", lambda d: d["candidates"][0].__setitem__(
                "admission_status", "not_registered")),
            ("bad_candidate_reason", lambda d: d["candidates"][0].__setitem__(
                "ineligible_reason", "not_admitted")),
            ("eligible_with_reason", lambda d: d["candidates"][0].__setitem__(
                "ineligible_reason", "revoked")),
            ("ineligible_without_reason", lambda d: d["candidates"][0].update(
                {"eligible": False, "ineligible_reason": None})),
            ("selected_leading_space", lambda d: d["selected"].__setitem__(
                "admission_id", " bad")),
            ("eligible_false_with_selected", lambda d: d.update(
                {"eligible": False, "reason_code": "AEP-H1-004"})),
        ]
        self._assert_both_reject("plan", provider_failover.validate_plan, base, mutators)

    def test_pack_invalid_samples_rejected_by_both(self):
        base = copy.deepcopy(self._valid_packs()[0])

        def setv(key, value):
            return lambda d: d.__setitem__(key, value)

        def drop(key):
            return lambda d: d.pop(key)

        review_entry = {
            "state_path": "review_state.json",
            "state_sha256": "a" * 64,
            "overall": "ACTIVE",
            "chunks_total": 2,
            "chunks_acked": 1,
            "verdict_sha256": "b" * 64,
        }
        mutators = [
            ("missing_field", drop("delta")),
            ("extra_field", setv("extra", 1)),
            ("bad_schema", setv("schema", "x")),
            ("dirty_worktree", setv("worktree_clean", False)),
            ("short_head", setv("head_commit", "abc")),
            ("bad_role", setv("target_role", "bad role")),
            ("path_traversal", lambda d: d["controlled_files"][0].__setitem__(
                "path", "../x")),
            ("path_absolute", lambda d: d["controlled_files"][0].__setitem__(
                "path", "/abs")),
            ("path_backslash", lambda d: d["controlled_files"][0].__setitem__(
                "path", "a\\b")),
            ("bytes_too_large", lambda d: d["controlled_files"][0].__setitem__(
                "bytes", sh.MAX_FILE_BYTES + 1)),
            ("summary_too_long", lambda d: d["delta"]["summary_lines"].__setitem__(
                0, "x" * (sh.MAX_DELTA_LINE_CHARS + 1))),
            ("summary_control", lambda d: d["delta"]["summary_lines"].__setitem__(
                0, "bad\nline")),
            ("delta_path_escape", lambda d: d["delta"]["referenced_files"][0].__setitem__(
                "path", "../x")),
            ("active_with_verdict", lambda d: d.__setitem__(
                "review_state", copy.deepcopy(review_entry))),
            ("finalized_without_verdict", lambda d: d.__setitem__(
                "review_state", {**review_entry, "overall": "FINALIZED",
                                 "verdict_sha256": None})),
            ("review_zero_chunks", lambda d: d.__setitem__(
                "review_state", {**review_entry, "verdict_sha256": None,
                                 "chunks_total": 0})),
        ]
        self._assert_both_reject("pack", sh.validate_handoff_pack, base, mutators)

    # --- semantic-only rules (not expressible in pure JSON Schema) ----------
    def test_semantic_only_rules_rejected_by_python_and_documented(self):
        state = copy.deepcopy(self.leased_state)
        # Calendar-invalid date passes the regex but not Python's strptime.
        bad_date_event = _event(DIGEST, at="2026-02-30T00:00:00Z")
        self.assertTrue(_validator(SCHEMAS["event"]).is_valid(bad_date_event))
        with self.assertRaises(ph.ProviderHealthError):
            ph.validate_event(bad_date_event, now_utc="2026-03-01T00:00:00Z")
        # Lease expiry must be strictly after acquisition (cross-field compare).
        lease_state = copy.deepcopy(state)
        lease_state["probe_lease"]["expires_at_utc"] = lease_state["probe_lease"]["acquired_at_utc"]
        self.assertTrue(_validator(SCHEMAS["state"]).is_valid(lease_state))
        with self.assertRaises(ph.ProviderHealthError):
            ph.validate_state(lease_state)

        pack = copy.deepcopy(self._valid_packs()[0])
        pack_validator = _validator(SCHEMAS["pack"])
        cases = []
        tampered_digest = copy.deepcopy(pack)
        tampered_digest["handoff_sha256"] = "0" * 64
        cases.append(("handoff_digest", tampered_digest))
        unsorted_files = copy.deepcopy(pack)
        unsorted_files["controlled_files"].reverse()
        cases.append(("controlled_files_sorted", unsorted_files))
        bad_delta_sha = copy.deepcopy(pack)
        bad_delta_sha["delta"]["referenced_files"][0]["sha256"] = "0" * 64
        cases.append(("delta_sha_matches_controlled", bad_delta_sha))
        ref_not_controlled = copy.deepcopy(pack)
        ref_not_controlled["delta"]["referenced_files"] = [
            {"path": "docs/a.txt", "sha256": pack["controlled_files"][0]["sha256"]}
        ]
        cases.append(("delta_reference_in_controlled", ref_not_controlled))
        review = {
            "state_path": "review_state.json",
            "state_sha256": "a" * 64,
            "overall": "ACTIVE",
            "chunks_total": 2,
            "chunks_acked": 3,
            "verdict_sha256": None,
        }
        bad_chunks = copy.deepcopy(pack)
        bad_chunks["review_state"] = review
        cases.append(("chunks_acked_le_total", bad_chunks))
        for name, sample in cases:
            with self.subTest(case=name):
                self.assertTrue(pack_validator.is_valid(sample), name)
                with self.assertRaises(sh.HandoffError):
                    sh.validate_handoff_pack(sample)


class SurfaceMachineChecks(unittest.TestCase):
    def test_error_catalog_is_unique_and_complete(self):
        from agent_evolution_protocol.diagnostics import error_codes

        catalog = error_codes.catalog()
        self.assertEqual(catalog["schema"], "aep-error-catalog-v1")
        codes = [row["code"] for row in catalog["codes"]]
        self.assertEqual(len(codes), 27)
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(codes, sorted(codes))
        for row in catalog["codes"]:
            for field in ("code", "stage", "severity", "reason", "suggested_action",
                          "external_side_effect"):
                self.assertTrue(row.get(field), (row["code"], field))
            self.assertIn(row["severity"], ("FAIL", "WARN"))
            self.assertIn(row["stage"], ("G1", "G2", "G3", "DIAG", "H1", "H2"))
        for code in ("AEP-H1-001", "AEP-H1-002", "AEP-H1-003", "AEP-H1-004",
                     "AEP-H2-001", "AEP-H2-002", "AEP-H2-003", "AEP-H2-004"):
            self.assertIn(code, codes)

    def test_cli_risk_classification_matches_registry_and_manifest(self):
        from agent_evolution_protocol.cli import build_parser
        from agent_evolution_protocol.coordination import skill_manifest

        parser = build_parser()
        live = set(skill_manifest._subparsers(parser).choices)
        self.assertTrue(skill_manifest.READ_ONLY_COMMANDS <= live)
        self.assertTrue(skill_manifest.IRREVERSIBLE_COMMANDS <= live)
        self.assertEqual(
            skill_manifest.READ_ONLY_COMMANDS & skill_manifest.IRREVERSIBLE_COMMANDS, set())
        manifest = skill_manifest.build()
        rows = {row["name"]: row for row in manifest["commands"]}
        self.assertEqual(set(rows), live)
        for name in skill_manifest.READ_ONLY_COMMANDS:
            self.assertEqual(rows[name]["risk"], "read-only", name)
        for name in ("coord-provider-health", "coord-handoff-pack"):
            self.assertEqual(rows[name]["risk"], "mutating", name)
        for name in ("coord-provider-health-status", "coord-provider-select",
                     "coord-handoff-verify", "coord-handoff-render"):
            self.assertIn(name, skill_manifest.READ_ONLY_COMMANDS)
            self.assertEqual(rows[name]["risk"], "read-only", name)
        docs = ROOT / "docs" / "coordination"
        report = skill_manifest.check(docs, manifest)
        self.assertTrue(report["in_sync"], report)

    def test_cli_error_paths_emit_stable_json(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(ROOT / "src")

        def run(*args):
            return subprocess.run(
                [sys.executable, "-m", "agent_evolution_protocol", *args],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=120, shell=False,
                check=False)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "coord"
            root.mkdir()
            registry = Path(tmp) / "registry.json"
            registry.write_text(json.dumps(
                {"schema": model_admission.SCHEMA, "entries": []}), encoding="utf-8")
            cases = [
                ("coord-provider-health-status", "--provider", "lmstudio",
                 "--config-digest", DIGEST, "--now-utc", NOW),
                ("coord-provider-select", "--registry", str(registry),
                 "--now-utc", "not-a-time"),
                ("coord-handoff-verify", "--pack", str(Path(tmp) / "missing.json"),
                 "--repo-root", tmp),
                ("coord-handoff-render", "--pack", str(Path(tmp) / "missing.json"),
                 "--repo-root", tmp),
            ]
            for args in cases:
                with self.subTest(command=args[0]):
                    proc = run("--coord-root", str(root), *args)
                    self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
                    payload = json.loads(proc.stdout)
                    if "errors" in payload:
                        self.assertFalse(payload["ok"])
                        self.assertTrue(payload["errors"])
                        self.assertTrue(payload["errors"][0]["code"].startswith("AEP-"))
                    else:
                        self.assertFalse(payload["ok"])
                        self.assertTrue(payload["code"].startswith("AEP-"))
                        self.assertTrue(payload["detail"])


if __name__ == "__main__":
    unittest.main()
