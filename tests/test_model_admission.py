"""R19 G1 acceptance: exact-tuple model admission, fail-closed routing, CLI, guards."""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_evolution_protocol import routing, routing_proposer
from agent_evolution_protocol.coordination import model_admission as ma

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PROMPT_SHA = hashlib.sha256(routing_proposer.build_prompt().encode("utf-8")).hexdigest()
ARTIFACT_SHA = "d0c2ac093a77c402f2ddc23a64f68b7c70cfef151899b33e3a6066247104ced3"


def base_config(**overrides):
    cfg = {
        "provider": "lmstudio",
        "model_id": "qwen3-4b-q4_k_m",
        "model_version": "Qwen3-4B-Q4_K_M.gguf",
        "quant": "Q4_K_M",
        "enable_thinking": True,
        "max_tokens": 512,
        "temperature": 0.0,
        "prompt_profile_sha256": PROMPT_SHA,
        "model_artifact_sha256": ARTIFACT_SHA,
    }
    cfg.update(overrides)
    return cfg


def entry(admission_id="adm-1", status="admitted", config=None, **meta):
    item = {
        "admission_id": admission_id,
        "admission_status": status,
        "evaluation_suite_version": "suite-v1",
        "evaluation_result_digest": "a" * 64,
        "issued_at": "2026-12-27T00:00:00Z",
        "notes": "",
        **(config or base_config()),
    }
    item.update(meta)
    return item


def registry(*entries):
    return {"schema": ma.SCHEMA, "entries": list(entries)}


def run_cli(args, cwd=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-B", "-m", "agent_evolution_protocol", *args],
        cwd=str(cwd or ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )


class NormalizeConfigTests(unittest.TestCase):
    def test_valid_config_normalizes_temperature_to_float(self):
        normalized = ma.normalize_config(base_config(temperature=0))
        self.assertIsInstance(normalized["temperature"], float)
        self.assertEqual(normalized["temperature"], 0.0)
        self.assertEqual(ma.config_digest(normalized), ma.config_digest(ma.normalize_config(base_config(temperature=0.0))))

    def test_bool_int_confusion_and_bad_numbers_are_rejected(self):
        bad_cases = [
            {"max_tokens": True},
            {"max_tokens": False},
            {"max_tokens": 0},
            {"max_tokens": -1},
            {"max_tokens": "512"},
            {"enable_thinking": 1},
            {"enable_thinking": "true"},
            {"temperature": True},
            {"temperature": False},
            {"temperature": float("nan")},
            {"temperature": float("inf")},
            {"temperature": float("-inf")},
            {"temperature": "0.0"},
            {"temperature": -0.1},
            {"temperature": 2.1},
            {"temperature": 10 ** 400},
        ]
        for override in bad_cases:
            with self.subTest(override=override):
                with self.assertRaises(ma.AdmissionError) as ctx:
                    ma.normalize_config(base_config(**override))
                self.assertEqual(ctx.exception.reason, "invalid_config")

    def test_unknown_missing_and_malformed_fields_are_rejected(self):
        cfg = base_config()
        del cfg["quant"]
        with self.assertRaises(ma.AdmissionError):
            ma.normalize_config(cfg)
        with self.assertRaises(ma.AdmissionError):
            ma.normalize_config(base_config(extra="x"))
        with self.assertRaises(ma.AdmissionError):
            ma.normalize_config(base_config(provider=" lmstudio"))
        with self.assertRaises(ma.AdmissionError):
            ma.normalize_config(base_config(prompt_profile_sha256=PROMPT_SHA.upper()))
        with self.assertRaises(ma.AdmissionError):
            ma.normalize_config(base_config(prompt_profile_sha256="abc"))
        with self.assertRaises(ma.AdmissionError):
            ma.normalize_config(base_config(model_artifact_sha256="z" * 64))
        self.assertIsNone(ma.normalize_config(base_config(model_artifact_sha256=None))["model_artifact_sha256"])
        with self.assertRaises(ma.AdmissionError):
            ma.normalize_config([1, 2])


class RegistryValidationTests(unittest.TestCase):
    def test_valid_registry_and_metadata_rules(self):
        reg = ma.validate_registry(registry(entry()))
        self.assertEqual(reg["schema"], ma.SCHEMA)
        self.assertEqual(len(reg["entries"]), 1)
        self.assertEqual(reg["entries"][0]["temperature"], 0.0)

        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry(registry(entry(admission_id="same"), entry(admission_id="same")))
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry(registry(entry(admission_status="maybe")))
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry(registry(entry(issued_at="2026-12-27 00:00:00")))
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry(registry(entry(issued_at="2026-02-30T00:00:00Z")))
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry(registry(entry(evaluation_result_digest="A" * 64)))
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry(registry(entry(notes=None)))
        self.assertEqual(ma.validate_registry(registry(entry(notes="")))["entries"][0]["notes"], "")
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry(registry(entry(evaluation_suite_version="")))
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry({"schema": ma.SCHEMA})
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry({"schema": "wrong", "entries": []})
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry({"schema": ma.SCHEMA, "entries": {}, "extra": 1})
        # missing nullable field is a structural error; explicit null is allowed
        missing_artifact = entry()
        del missing_artifact["model_artifact_sha256"]
        with self.assertRaises(ma.AdmissionError):
            ma.validate_registry(registry(missing_artifact))
        self.assertIsNone(
            ma.validate_registry(registry(entry(model_artifact_sha256=None)))["entries"][0]["model_artifact_sha256"]
        )

    def test_load_registry_fail_closed_on_missing_bad_utf8_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            with self.assertRaises(ma.AdmissionError) as ctx:
                ma.load_registry(missing)
            self.assertEqual(ctx.exception.reason, "invalid_registry")
            bad_utf8 = Path(tmp) / "bad_utf8.json"
            bad_utf8.write_bytes(b"\xff\xfe")
            with self.assertRaises(ma.AdmissionError):
                ma.load_registry(bad_utf8)
            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ma.AdmissionError):
                ma.load_registry(bad_json)

    def test_json_duplicate_keys_are_rejected_everywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            dup_registry = Path(tmp) / "dup_registry.json"
            dup_registry.write_text(
                '{"schema": "aep-model-admission-v1", "entries": [], "entries": []}',
                encoding="utf-8")
            with self.assertRaises(ma.AdmissionError) as ctx:
                ma.load_registry(dup_registry)
            self.assertEqual(ctx.exception.reason, "invalid_registry")
            dup_entry = Path(tmp) / "dup_entry.json"
            dup_entry.write_text(
                '{"schema": "aep-model-admission-v1", "entries": [{"admission_id": "a", '
                '"admission_status": "revoked", "admission_status": "admitted"}]}',
                encoding="utf-8")
            with self.assertRaises(ma.AdmissionError):
                ma.load_registry(dup_entry)
            dup_cfg = Path(tmp) / "dup_cfg.json"
            dup_cfg.write_text(
                json.dumps(base_config()).replace(
                    '"max_tokens": 512', '"max_tokens": 512, "max_tokens": 120'),
                encoding="utf-8")
            with self.assertRaises(ma.AdmissionError) as ctx:
                ma.load_config(dup_cfg)
            self.assertEqual(ctx.exception.reason, "invalid_config")
            with self.assertRaises(ma.AdmissionError) as ctx:
                ma.parse_config('{"provider": "x", "provider": "y"}')
            self.assertEqual(ctx.exception.reason, "invalid_config")

    def test_baseline_registry_matches_evaluated_results(self):
        baseline_path = ROOT / "config" / "model_admission.json"
        reg = ma.load_registry(baseline_path)
        admitted = ma.check_admission(reg, base_config())
        self.assertTrue(admitted["admitted"], admitted)
        self.assertEqual(admitted["reason"], "admitted")
        self.assertEqual(admitted["admission_id"], "qwen3-4b-q4_k_m-think512")

        cases = [
            (base_config(enable_thinking=True, max_tokens=120), "admission_revoked"),
            (base_config(enable_thinking=False, max_tokens=120), "admission_revoked"),
            (base_config(enable_thinking=False, max_tokens=512), "no_matching_admission"),
            (base_config(model_id="qwen3-06b-q4_k_m", model_version="Qwen3-0.6B-Q4_K_M.gguf",
                         model_artifact_sha256="cd47557a67d7e8f2891d98b5e1dbf2988544569fdf4f1bdb30e92b71aa61b548",
                         enable_thinking=True, max_tokens=120), "admission_revoked"),
            (base_config(model_id="qwen3-06b-q4_k_m", model_version="Qwen3-0.6B-Q4_K_M.gguf",
                         model_artifact_sha256="cd47557a67d7e8f2891d98b5e1dbf2988544569fdf4f1bdb30e92b71aa61b548",
                         enable_thinking=True, max_tokens=512), "admission_revoked"),
            (base_config(model_id="qwen3-06b-q4_k_m", model_version="Qwen3-0.6B-Q4_K_M.gguf",
                         model_artifact_sha256="cd47557a67d7e8f2891d98b5e1dbf2988544569fdf4f1bdb30e92b71aa61b548",
                         enable_thinking=False, max_tokens=120), "admission_revoked"),
            (base_config(temperature=0.7), "no_matching_admission"),
            (base_config(quant="Q5_K_M"), "no_matching_admission"),
            (base_config(model_version="Qwen3-4B-Q4_K_M-v2.gguf"), "no_matching_admission"),
            (base_config(prompt_profile_sha256="b" * 64), "no_matching_admission"),
            (base_config(model_artifact_sha256="c" * 64), "no_matching_admission"),
            (base_config(provider="ollama"), "no_matching_admission"),
        ]
        for cfg, expected_reason in cases:
            with self.subTest(cfg=cfg):
                verdict = ma.check_admission(reg, cfg)
                self.assertFalse(verdict["admitted"])
                self.assertEqual(verdict["reason"], expected_reason)
        self.assertTrue(ma.check_admission(reg, base_config(temperature=0))["admitted"])
        self.assertEqual(
            ma.check_admission(reg, base_config(temperature=0))["config_digest"],
            ma.check_admission(reg, base_config(temperature=0.0))["config_digest"],
        )

    def test_check_admission_fail_closed_and_ambiguous_cases(self):
        invalid_config = ma.check_admission(registry(entry()), base_config(max_tokens=True))
        self.assertFalse(invalid_config["admitted"])
        self.assertEqual(invalid_config["reason"], "invalid_config")
        self.assertIsNone(invalid_config["config_digest"])
        self.assertIsNone(invalid_config["normalized_config"])

        invalid_registry = ma.check_admission({"schema": "wrong"}, base_config())
        self.assertFalse(invalid_registry["admitted"])
        self.assertEqual(invalid_registry["reason"], "invalid_registry")

        conflict = ma.check_admission(
            registry(entry("adm-ok", "admitted"), entry("adm-no", "revoked")), base_config())
        self.assertEqual(conflict["reason"], "ambiguous_admission")
        self.assertFalse(conflict["admitted"])

        duplicate = ma.check_admission(
            registry(entry("adm-1"), entry("adm-2")), base_config())
        self.assertEqual(duplicate["reason"], "ambiguous_admission")

        revoked = ma.check_admission(registry(entry(status="revoked")), base_config())
        self.assertEqual(revoked["reason"], "admission_revoked")
        self.assertEqual(revoked["admission_id"], "adm-1")

        other_provider = ma.check_admission(
            registry(entry(provider="ollama")), base_config(provider="lmstudio"))
        self.assertEqual(other_provider["reason"], "no_matching_admission")

        # Entry order cannot flip a verdict.
        reg_a = registry(entry("adm-no", "revoked", max_tokens=120), entry("adm-ok", "admitted"))
        reg_b = registry(entry("adm-ok", "admitted"), entry("adm-no", "revoked", max_tokens=120))
        self.assertTrue(ma.check_admission(reg_a, base_config())["admitted"])
        self.assertTrue(ma.check_admission(reg_b, base_config())["admitted"])
        self.assertEqual(ma.check_admission(reg_a, base_config(max_tokens=120))["reason"], "admission_revoked")
        self.assertEqual(ma.check_admission(reg_b, base_config(max_tokens=120))["reason"], "admission_revoked")


class RoutingAdmissionGateTests(unittest.TestCase):
    def setUp(self):
        self.reg = registry(
            entry("adm-1"),
            entry("adm-no", "revoked", config=base_config(enable_thinking=False, max_tokens=120)),
        )

    def test_deterministic_path_needs_no_registry(self):
        result = routing.classify_intent_with_proposal("shipping improvement")
        self.assertEqual(result["proposal"]["reason"], "not-consulted")

    def test_production_missing_registry_or_config_never_calls_proposer(self):
        calls = []
        result = routing.classify_intent_with_proposal(
            "shipping improvement", propose=lambda text: calls.append(text) or "review-only")
        self.assertEqual([], calls)
        self.assertFalse(result["proposal"]["applied"])
        self.assertEqual(result["proposal"]["reason"], "proposer-not-admitted:missing_registry")

        calls2 = []
        result2 = routing.classify_intent_with_proposal(
            "shipping improvement", propose=lambda text: calls2.append(text) or "review-only",
            admission_registry=self.reg)
        self.assertEqual([], calls2)
        self.assertEqual(result2["proposal"]["reason"], "proposer-not-admitted:missing_model_config")

        calls3 = []
        result3 = routing.classify_intent_with_proposal(
            "shipping improvement", propose=lambda text: calls3.append(text) or "review-only",
            admission_registry=self.reg, model_config=base_config(enable_thinking=False, max_tokens=120))
        self.assertEqual([], calls3)
        self.assertEqual(result3["proposal"]["reason"], "proposer-not-admitted:admission_revoked")
        self.assertEqual(result3["proposal"]["admission"]["reason"], "admission_revoked")

    def test_public_api_has_no_unadmitted_bypass_flag(self):
        import inspect
        params = inspect.signature(routing.classify_intent_with_proposal).parameters
        self.assertNotIn("legacy_unadmitted", params)
        with self.assertRaises(TypeError):
            routing.classify_intent_with_proposal(
                "shipping improvement", propose=lambda text: "review-only", legacy_unadmitted=True)

    def test_private_offline_helper_is_separate_and_audited(self):
        result = routing._classify_intent_with_unadmitted_proposal(
            "shipping improvement", propose=lambda text: "review-only")
        self.assertTrue(result["proposal"]["applied"])
        self.assertTrue(result["proposal"]["legacy_unadmitted"])
        self.assertEqual(result["scenario"], "review-only")

    def test_bound_bare_propose_requires_matching_request_config(self):
        def fn(_text):
            return "review-only"

        fn.request_config = base_config()
        ok = routing.classify_intent_with_proposal(
            "shipping improvement", propose=fn,
            admission_registry=self.reg, model_config=base_config())
        self.assertTrue(ok["proposal"]["applied"])
        self.assertEqual(ok["proposal"]["admission"]["admission_id"], "adm-1")
        self.assertEqual(ok["proposal"]["request_config_digest"],
                         ok["proposal"]["admission"]["config_digest"])

        calls = []

        def unbound(_text):
            calls.append(1)
            return "review-only"

        bad = routing.classify_intent_with_proposal(
            "shipping improvement", propose=unbound,
            admission_registry=self.reg, model_config=base_config())
        self.assertEqual([], calls)
        self.assertEqual(bad["proposal"]["reason"], "proposer-config-unbound")

        calls2 = []

        def mismatched(_text):
            calls2.append(1)
            return "review-only"

        mismatched.request_config = base_config(max_tokens=120)
        bad2 = routing.classify_intent_with_proposal(
            "shipping improvement", propose=mismatched,
            admission_registry=self.reg, model_config=base_config())
        self.assertEqual([], calls2)
        self.assertEqual(bad2["proposal"]["reason"], "proposer-config-mismatch")

    def test_admitted_proposal_factory_binds_and_audits(self):
        seen = []
        calls = []

        def factory(normalized):
            seen.append(normalized)
            fn = lambda text: calls.append(text) or "review-only"
            return fn, dict(normalized)

        result = routing.classify_intent_with_admitted_proposal(
            "shipping improvement", registry=self.reg, model_config=base_config(),
            propose_factory=factory)
        self.assertTrue(result["proposal"]["applied"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["temperature"], 0.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["scenario"], "review-only")
        proposal = result["proposal"]
        self.assertEqual(proposal["admission"]["admission_id"], "adm-1")
        self.assertEqual(proposal["request_config_digest"], proposal["admission"]["config_digest"])

    def test_denied_config_never_calls_factory(self):
        factory_calls = []
        result = routing.classify_intent_with_admitted_proposal(
            "shipping improvement",
            registry=self.reg,
            model_config=base_config(enable_thinking=False, max_tokens=120),
            propose_factory=lambda cfg: factory_calls.append(cfg) or (lambda _t: "review-only", dict(cfg)))
        self.assertEqual([], factory_calls)
        self.assertEqual(result["proposal"]["reason"], "proposer-not-admitted:admission_revoked")
        self.assertFalse(result["proposal"]["applied"])

    def test_factory_request_config_tampering_is_rejected_without_calling_proposer(self):
        tamper_cases = [
            {"provider": "ollama"},
            {"model_id": "other"},
            {"model_version": "other.gguf"},
            {"quant": "Q5_K_M"},
            {"enable_thinking": False},
            {"max_tokens": 120},
            {"temperature": 0.7},
            {"prompt_profile_sha256": "b" * 64},
            {"model_artifact_sha256": "c" * 64},
        ]
        for override in tamper_cases:
            with self.subTest(override=override):
                calls = []

                def factory(normalized, _override=override):
                    tampered = dict(normalized)
                    tampered.update(_override)
                    return (lambda text: calls.append(text) or "review-only"), tampered

                result = routing.classify_intent_with_admitted_proposal(
                    "shipping improvement", registry=self.reg, model_config=base_config(),
                    propose_factory=factory)
                self.assertEqual([], calls)
                self.assertFalse(result["proposal"]["applied"])
                self.assertEqual(result["proposal"]["reason"], "proposer-config-mismatch")

    def test_factory_failures_fail_closed(self):
        bad_shape = routing.classify_intent_with_admitted_proposal(
            "shipping improvement", registry=self.reg, model_config=base_config(),
            propose_factory=lambda cfg: "not-a-pair")
        self.assertEqual(bad_shape["proposal"]["reason"], "proposer-factory-invalid")
        self.assertFalse(bad_shape["proposal"]["applied"])

        not_callable = routing.classify_intent_with_admitted_proposal(
            "shipping improvement", registry=self.reg, model_config=base_config(),
            propose_factory=lambda cfg: (None, dict(cfg)))
        self.assertEqual(not_callable["proposal"]["reason"], "proposer-factory-invalid")

        def explode_factory(_cfg):
            raise RuntimeError("boom")

        raised = routing.classify_intent_with_admitted_proposal(
            "shipping improvement", registry=self.reg, model_config=base_config(),
            propose_factory=explode_factory)
        self.assertEqual(raised["proposal"]["reason"], "proposer-failed:RuntimeError")
        self.assertFalse(raised["proposal"]["applied"])

        def explode_propose(_text):
            raise ValueError("bad")

        raised_propose = routing.classify_intent_with_admitted_proposal(
            "shipping improvement", registry=self.reg, model_config=base_config(),
            propose_factory=lambda cfg: (explode_propose, dict(cfg)))
        self.assertEqual(raised_propose["proposal"]["reason"], "proposer-failed:ValueError")
        self.assertIn("admission", raised_propose["proposal"])

    def test_rules_matched_veto_still_prevents_propose_call(self):
        calls = []
        result = routing.classify_intent_with_admitted_proposal(
            "帮我审查一下这段代码", registry=self.reg, model_config=base_config(),
            propose_factory=lambda cfg: (lambda text: calls.append(text) or "shared-resource-lock", dict(cfg)))
        self.assertEqual([], calls)
        self.assertEqual(result["scenario"], "review-only")
        self.assertEqual(result["proposal"]["reason"], "rules-matched")


class RoutingProposerConfigBindingTests(unittest.TestCase):
    @staticmethod
    def ollama_config(**overrides):
        cfg = base_config(
            provider="ollama",
            model_id="qwen3:4b",
            model_version="2026-12-27T00:00:00Z",
            quant="Q4_K_M",
            model_artifact_sha256="e" * 64,
        )
        cfg.update(overrides)
        return ma.normalize_config(cfg)

    @staticmethod
    def verifier_for(cfg):
        def verify(normalized):
            self_check = {
                "provider": normalized["provider"],
                "model_id": normalized["model_id"],
                "model_version": normalized["model_version"],
                "quant": normalized["quant"],
                "model_artifact_sha256": normalized["model_artifact_sha256"],
            }
            return self_check
        return verify

    def test_builder_uses_admitted_config_and_verifies_runtime_identity(self):
        captured = []

        def fake_post(url, payload, timeout):
            captured.append((url, payload, timeout))
            return {"model": "qwen3:4b", "message": {
                "content": json.dumps({"scenario": "review-only", "unknown": False})}}

        cfg = self.ollama_config()
        with patch.object(routing_proposer, "_post_json", fake_post):
            propose, request_config = routing_proposer._build_ollama_proposer_from_config_with_hooks(
                cfg, endpoint="http://127.0.0.1:11434", timeout=3.5,
                runtime_verifier=self.verifier_for(cfg))
            result = propose("shipping improvement")
        self.assertEqual(request_config, cfg)
        self.assertEqual(result, {"scenario": "review-only", "source": "ollama:qwen3:4b"})
        self.assertRegex(propose.runtime_evidence_digest, r"^[0-9a-f]{64}$")
        self.assertEqual(len(captured), 1)
        url, payload, timeout = captured[0]
        self.assertTrue(url.endswith("/api/chat"))
        self.assertEqual(timeout, 3.5)
        self.assertEqual(payload["model"], "qwen3:4b")
        self.assertIs(payload["think"], True)
        self.assertEqual(payload["options"]["num_predict"], 512)
        self.assertEqual(payload["options"]["temperature"], 0.0)
        self.assertEqual(payload["messages"][0]["content"], routing_proposer.build_prompt())

    def test_builder_abstains_and_handles_bad_json(self):
        cfg = self.ollama_config(enable_thinking=False, max_tokens=120)
        for raw, expected in (
            ("not json", None),
            (json.dumps({"scenario": "project-orientation", "unknown": True}), None),
            (json.dumps({"scenario": "invented"}), None),
            (json.dumps({"scenario": "status-report", "unknown": False}), {"scenario": "status-report", "source": "ollama:qwen3:4b"}),
        ):
            propose, request_config = routing_proposer._build_ollama_proposer_from_config_with_hooks(
                cfg, ask=lambda _text, _raw=raw: _raw, runtime_verifier=self.verifier_for(cfg))
            self.assertEqual(propose("x"), expected)
            self.assertEqual(request_config, cfg)

    def test_builder_fails_closed_on_prompt_provider_and_runtime_mismatch(self):
        cfg = self.ollama_config()
        with self.assertRaises(routing_proposer.ProposerBindingError) as ctx:
            routing_proposer._build_ollama_proposer_from_config_with_hooks(
                ma.normalize_config(base_config()), runtime_verifier=self.verifier_for(cfg))
        self.assertEqual(ctx.exception.reason, "provider_transport_mismatch")

        bad_prompt = self.ollama_config(prompt_profile_sha256="b" * 64)
        with self.assertRaises(routing_proposer.ProposerBindingError) as ctx:
            routing_proposer._build_ollama_proposer_from_config_with_hooks(
                bad_prompt, runtime_verifier=self.verifier_for(bad_prompt))
        self.assertEqual(ctx.exception.reason, "prompt_profile_mismatch")

        def wrong_digest(normalized):
            evidence = self.verifier_for(normalized)(normalized)
            evidence["model_artifact_sha256"] = "f" * 64
            return evidence

        with self.assertRaises(routing_proposer.ProposerBindingError) as ctx:
            routing_proposer._build_ollama_proposer_from_config_with_hooks(cfg, runtime_verifier=wrong_digest)
        self.assertEqual(ctx.exception.reason, "runtime_identity_mismatch")

        def broken(_cfg):
            raise OSError("ollama down")

        with self.assertRaises(routing_proposer.ProposerBindingError) as ctx:
            routing_proposer._build_ollama_proposer_from_config_with_hooks(cfg, runtime_verifier=broken)
        self.assertEqual(ctx.exception.reason, "runtime_verification_failed")

        with self.assertRaises(routing_proposer.ProposerBindingError) as ctx:
            routing_proposer._build_ollama_proposer_from_config_with_hooks(cfg, runtime_verifier=lambda _c: "bad")
        self.assertEqual(ctx.exception.reason, "runtime_verification_failed")

    def test_default_runtime_verifier_reads_ollama_tags_inventory(self):
        cfg = self.ollama_config()
        tags = {"models": [{
            "name": "qwen3:4b",
            "modified_at": "2026-12-27T00:00:00Z",
            "digest": "e" * 64,
            "details": {"quantization_level": "Q4_K_M"},
        }]}
        with patch.object(routing_proposer, "_get_json", return_value=tags) as m_get:
            propose, request_config = routing_proposer._build_ollama_proposer_from_config_with_hooks(
                cfg, endpoint="http://127.0.0.1:11434", timeout=2.0,
                ask=lambda _t: json.dumps({"scenario": "review-only"}))
        self.assertEqual(request_config, cfg)
        self.assertEqual(propose("x")["scenario"], "review-only")
        self.assertEqual(m_get.call_args.args[0], "http://127.0.0.1:11434/api/tags")
        self.assertEqual(m_get.call_args.args[1], 2.0)

        wrong_tags = {"models": [{**tags["models"][0], "digest": "f" * 64}]}
        with patch.object(routing_proposer, "_get_json", return_value=wrong_tags):
            with self.assertRaises(routing_proposer.ProposerBindingError) as ctx:
                routing_proposer._build_ollama_proposer_from_config_with_hooks(cfg, ask=lambda _t: "{}")
        self.assertEqual(ctx.exception.reason, "runtime_identity_mismatch")

    def test_routing_surfaces_runtime_binding_failure_and_audit_digest(self):
        cfg = self.ollama_config()
        reg = registry(entry(config=cfg, provider="ollama"))

        def failing_factory(_normalized):
            raise routing_proposer.ProposerBindingError("prompt_profile_mismatch")

        denied = routing.classify_intent_with_admitted_proposal(
            "shipping improvement", registry=reg, model_config=cfg,
            propose_factory=failing_factory)
        self.assertFalse(denied["proposal"]["applied"])
        self.assertEqual(denied["proposal"]["reason"],
                         "proposer-runtime-binding-failed:prompt_profile_mismatch")

        def good_factory(normalized):
            propose, request_config = routing_proposer._build_ollama_proposer_from_config_with_hooks(
                normalized, runtime_verifier=self.verifier_for(normalized),
                ask=lambda _t: json.dumps({"scenario": "review-only"}))
            return propose, request_config

        admitted = routing.classify_intent_with_admitted_proposal(
            "shipping improvement", registry=reg, model_config=cfg,
            propose_factory=good_factory)
        self.assertTrue(admitted["proposal"]["applied"])
        self.assertRegex(admitted["proposal"]["runtime_evidence_digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(admitted["scenario"], "review-only")

    def test_public_builder_rejects_verifier_and_transport_injection(self):
        cfg = self.ollama_config()
        with self.assertRaises(TypeError):
            routing_proposer.build_ollama_proposer_from_config(
                cfg, runtime_verifier=self.verifier_for(cfg))
        with self.assertRaises(TypeError):
            routing_proposer.build_ollama_proposer_from_config(cfg, ask=lambda _text: "{}")

    def test_public_builder_brackets_inference_with_trusted_runtime_checks(self):
        cfg = self.ollama_config()
        tags = {"models": [{
            "name": "qwen3:4b",
            "modified_at": cfg["model_version"],
            "digest": cfg["model_artifact_sha256"],
            "details": {"quantization_level": cfg["quant"]},
        }]}
        chat_body = {"model": "qwen3:4b", "message": {
            "content": json.dumps({"scenario": "review-only", "unknown": False})}}
        calls = []

        def fake_get(url, timeout):
            calls.append(url)
            return tags

        def fake_post(url, payload, timeout):
            calls.append(url)
            return chat_body

        with patch.object(routing_proposer, "_get_json", fake_get), \
                patch.object(routing_proposer, "_post_json", fake_post):
            propose, request_config = routing_proposer.build_ollama_proposer_from_config(
                cfg, endpoint="http://127.0.0.1:11434", timeout=2.0)
            result = propose("shipping improvement")
        self.assertEqual(request_config, cfg)
        self.assertEqual(result, {"scenario": "review-only", "source": "ollama:qwen3:4b"})
        self.assertEqual([u.rsplit("/", 1)[-1] for u in calls], ["tags", "tags", "chat", "tags"])
        self.assertEqual(propose.runtime_evidence_scope, "build_and_inference")
        self.assertEqual(propose.runtime_evidence_status, "request_verified")
        self.assertEqual(propose.last_runtime_evidence_digest, propose.runtime_evidence_digest)
        self.assertRegex(propose.build_runtime_evidence_digest, r"^[0-9a-f]{64}$")

    def test_toctou_tag_retarget_before_and_during_inference_fails_closed(self):
        cfg = self.ollama_config()
        reg = registry(entry(config=cfg, provider="ollama"))
        evidence = {field: cfg[field] for field in routing_proposer.BOUND_RUNTIME_FIELDS}
        changed = {**evidence, "model_artifact_sha256": "f" * 64}
        evidence_digest = routing_proposer._runtime_evidence_digest(evidence)
        changed_digest = routing_proposer._runtime_evidence_digest(changed)

        def verifier_for_sequence(sequence):
            it = iter(sequence)
            return lambda _normalized: next(it)

        chat_calls = []

        def fake_post(url, payload, timeout):
            chat_calls.append(payload)
            return {"model": "qwen3:4b", "message": {
                "content": json.dumps({"scenario": "review-only", "unknown": False})}}

        # A: tag retargeted after build, before inference -> no /api/chat call,
        # and routing must not present build-time digest as this request's evidence.
        propose, _ = routing_proposer._build_ollama_proposer_from_config_with_hooks(
            cfg, runtime_verifier=verifier_for_sequence([evidence, changed]), ask=None)
        with patch.object(routing_proposer, "_post_json", fake_post):
            denied_pre = routing.classify_intent_with_admitted_proposal(
                "shipping improvement", registry=reg, model_config=cfg,
                propose_factory=lambda normalized: (propose, dict(normalized)))
        self.assertEqual(chat_calls, [])
        self.assertFalse(denied_pre["proposal"]["applied"])
        self.assertEqual(denied_pre["proposal"]["reason"],
                         "proposer-runtime-binding-failed:runtime_identity_mismatch")
        self.assertEqual(denied_pre["proposal"]["runtime_evidence_status"], "request_precheck_failed")
        self.assertEqual(denied_pre["proposal"]["build_runtime_evidence_digest"], evidence_digest)
        self.assertNotIn("runtime_evidence_digest", denied_pre["proposal"])
        self.assertEqual(denied_pre["proposal"]["observed_runtime_evidence_digest"], changed_digest)

        # B: tag retargeted during inference -> post-check fails closed and routing rejects.
        propose, _ = routing_proposer._build_ollama_proposer_from_config_with_hooks(
            cfg, runtime_verifier=verifier_for_sequence([evidence, evidence, changed]), ask=None)
        with patch.object(routing_proposer, "_post_json", fake_post):
            denied = routing.classify_intent_with_admitted_proposal(
                "shipping improvement", registry=reg, model_config=cfg,
                propose_factory=lambda normalized: (propose, dict(normalized)))
        self.assertEqual(len(chat_calls), 1)
        self.assertFalse(denied["proposal"]["applied"])
        self.assertEqual(denied["proposal"]["reason"],
                         "proposer-runtime-binding-failed:runtime_identity_changed")
        self.assertEqual(denied["proposal"]["runtime_evidence_status"], "request_identity_changed")
        self.assertEqual(denied["proposal"]["build_runtime_evidence_digest"], evidence_digest)
        self.assertEqual(denied["proposal"]["observed_runtime_evidence_digest"], changed_digest)
        self.assertNotIn("runtime_evidence_digest", denied["proposal"])

        # C: inference response names a different model than the admitted model_id.
        propose, _ = routing_proposer._build_ollama_proposer_from_config_with_hooks(
            cfg, runtime_verifier=verifier_for_sequence([evidence, evidence, evidence]), ask=None)
        with patch.object(routing_proposer, "_post_json",
                          lambda *_a, **_kw: {"model": "other:4b", "message": {"content": "{}"}}):
            with self.assertRaises(routing_proposer.ProposerBindingError) as ctx:
                propose("shipping improvement")
        self.assertEqual(ctx.exception.reason, "runtime_response_model_mismatch")
        self.assertEqual(propose.runtime_evidence_status, "request_response_model_mismatch")
        self.assertIsNone(propose.runtime_evidence_digest)

    def test_failed_request_pre_and_post_evidence_reach_routing_audit(self):
        cfg = self.ollama_config()
        reg = registry(entry(config=cfg, provider="ollama"))
        evidence = {field: cfg[field] for field in routing_proposer.BOUND_RUNTIME_FIELDS}
        changed = {**evidence, "model_artifact_sha256": "f" * 64}
        evidence_digest = routing_proposer._runtime_evidence_digest(evidence)
        changed_digest = routing_proposer._runtime_evidence_digest(changed)

        def verifier_for_sequence(sequence):
            it = iter(sequence)
            return lambda _normalized: next(it)

        # A: /api/chat raises -> pre-verified evidence is still audited, no valid request digest.
        propose, _ = routing_proposer._build_ollama_proposer_from_config_with_hooks(
            cfg, runtime_verifier=verifier_for_sequence([evidence, evidence]), ask=None)
        with patch.object(routing_proposer, "_post_json", side_effect=OSError("ollama unreachable")):
            denied = routing.classify_intent_with_admitted_proposal(
                "shipping improvement", registry=reg, model_config=cfg,
                propose_factory=lambda normalized: (propose, dict(normalized)))
        self.assertFalse(denied["proposal"]["applied"])
        self.assertEqual(denied["proposal"]["reason"], "proposer-failed:OSError")
        self.assertEqual(denied["proposal"]["runtime_evidence_status"], "request_failed")
        self.assertEqual(denied["proposal"]["build_runtime_evidence_digest"], evidence_digest)
        self.assertEqual(denied["proposal"]["request_runtime_evidence_digest"], evidence_digest)
        self.assertNotIn("runtime_evidence_digest", denied["proposal"])
        self.assertNotIn("request_post_runtime_evidence_digest", denied["proposal"])

        # B: response model mismatch -> pre-verified evidence is audited, no valid request digest.
        propose, _ = routing_proposer._build_ollama_proposer_from_config_with_hooks(
            cfg, runtime_verifier=verifier_for_sequence([evidence, evidence, evidence]), ask=None)
        with patch.object(routing_proposer, "_post_json",
                          lambda *_a, **_kw: {"model": "other:4b", "message": {"content": "{}"}}):
            denied = routing.classify_intent_with_admitted_proposal(
                "shipping improvement", registry=reg, model_config=cfg,
                propose_factory=lambda normalized: (propose, dict(normalized)))
        self.assertEqual(denied["proposal"]["runtime_evidence_status"],
                         "request_response_model_mismatch")
        self.assertEqual(denied["proposal"]["request_runtime_evidence_digest"], evidence_digest)
        self.assertNotIn("runtime_evidence_digest", denied["proposal"])

        # C: pre and post evidence both valid but differ -> observed post digest is audited.
        propose, _ = routing_proposer._build_ollama_proposer_from_config_with_hooks(
            cfg, runtime_verifier=verifier_for_sequence([evidence, evidence, evidence]), ask=None)
        with patch.object(routing_proposer, "_verify_runtime_identity",
                          side_effect=[(evidence, evidence_digest),
                                       (changed, changed_digest)]), \
                patch.object(routing_proposer, "_post_json",
                             lambda *_a, **_kw: {"model": "qwen3:4b", "message": {"content": "{}"}}):
            denied = routing.classify_intent_with_admitted_proposal(
                "shipping improvement", registry=reg, model_config=cfg,
                propose_factory=lambda normalized: (propose, dict(normalized)))
        self.assertEqual(denied["proposal"]["reason"],
                         "proposer-runtime-binding-failed:runtime_identity_changed")
        self.assertEqual(denied["proposal"]["runtime_evidence_status"], "request_identity_changed")
        self.assertEqual(denied["proposal"]["request_runtime_evidence_digest"], evidence_digest)
        self.assertEqual(denied["proposal"]["request_post_runtime_evidence_digest"], changed_digest)
        self.assertEqual(denied["proposal"]["observed_runtime_evidence_digest"], changed_digest)
        self.assertNotIn("runtime_evidence_digest", denied["proposal"])

        # D: successful request records both pre/post digests and a valid request digest.
        propose, _ = routing_proposer._build_ollama_proposer_from_config_with_hooks(
            cfg, runtime_verifier=verifier_for_sequence([evidence, evidence, evidence]), ask=None)
        with patch.object(routing_proposer, "_post_json",
                          lambda *_a, **_kw: {"model": "qwen3:4b", "message": {
                              "content": json.dumps({"scenario": "review-only", "unknown": False})}}):
            admitted = routing.classify_intent_with_admitted_proposal(
                "shipping improvement", registry=reg, model_config=cfg,
                propose_factory=lambda normalized: (propose, dict(normalized)))
        self.assertTrue(admitted["proposal"]["applied"])
        self.assertEqual(admitted["proposal"]["runtime_evidence_status"], "request_verified")
        self.assertEqual(admitted["proposal"]["build_runtime_evidence_digest"], evidence_digest)
        self.assertEqual(admitted["proposal"]["request_runtime_evidence_digest"], evidence_digest)
        self.assertEqual(admitted["proposal"]["request_post_runtime_evidence_digest"], evidence_digest)
        self.assertEqual(admitted["proposal"]["runtime_evidence_digest"], evidence_digest)


class ModelAdmissionCliTests(unittest.TestCase):
    def test_validate_and_check_exit_codes_and_output(self):
        baseline = ROOT / "config" / "model_admission.json"
        proc = run_cli(["coord-model-admission", "validate", "--registry", str(baseline)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["entries"], 6)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(base_config()), encoding="utf-8")
            proc = run_cli(["coord-model-admission", "check", "--registry", str(baseline),
                            "--config", str(cfg_path)])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            verdict = json.loads(proc.stdout)
            self.assertTrue(verdict["ok"])
            self.assertEqual(verdict["admission_id"], "qwen3-4b-q4_k_m-think512")

            revoked = base_config(enable_thinking=False, max_tokens=120)
            proc = run_cli(["coord-model-admission", "check", "--registry", str(baseline),
                            "--config", json.dumps(revoked)])
            self.assertEqual(proc.returncode, 1)
            verdict = json.loads(proc.stdout)
            self.assertFalse(verdict["ok"])
            self.assertEqual(verdict["reason"], "admission_revoked")

            proc = run_cli(["coord-model-admission", "check", "--registry", str(Path(tmp) / "missing.json"),
                            "--config", json.dumps(base_config())])
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(json.loads(proc.stdout)["reason"], "invalid_registry")

        proc = run_cli(["coord-model-admission", "check", "--registry", str(baseline)])
        self.assertEqual(proc.returncode, 2)

    def test_route_propose_requires_registry_and_config(self):
        proc = run_cli(["route", "--agent", "workbuddyai", "--intent", "只审查这段代码", "--propose"])
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--admission-registry", proc.stderr)

    def test_route_propose_model_cannot_override_config(self):
        baseline = ROOT / "config" / "model_admission.json"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(base_config(model_id="qwen3-4b-q4_k_m")), encoding="utf-8")
            proc = run_cli(["route", "--agent", "workbuddyai", "--intent", "只审查这段代码",
                            "--propose", "--admission-registry", str(baseline),
                            "--model-config", str(cfg_path), "--propose-model", "other-model"])
            self.assertEqual(proc.returncode, 2)
            self.assertIn("cannot override", proc.stderr)

    def test_route_propose_admitted_rules_matched_makes_no_model_call(self):
        baseline = ROOT / "config" / "model_admission.json"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(base_config()), encoding="utf-8")
            proc = run_cli(["route", "--agent", "workbuddyai", "--intent", "帮我审查一下这段代码",
                            "--propose", "--admission-registry", str(baseline),
                            "--model-config", str(cfg_path)])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["scenario"], "review-only")
            self.assertEqual(payload["proposal"]["reason"], "rules-matched")


class StaticGuardsTests(unittest.TestCase):
    def test_new_modules_import_only_stdlib_and_no_network(self):
        allowed = {
            "__future__", "contextlib", "copy", "datetime", "hashlib", "json", "math",
            "os", "pathlib", "re", "tempfile", "time", "typing", "unicodedata", "fcntl", "msvcrt", "errno",
        }
        network = {"urllib", "http", "socket", "ssl", "requests", "httpx", "aiohttp"}
        for name in ("model_admission.py", "anchor_pack.py", "review_transport.py"):
            path = ROOT / "src" / "agent_evolution_protocol" / "coordination" / name
            tree = ast.parse(path.read_text(encoding="utf-8"))
            found = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    found.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    found.add(node.module.split(".")[0])
            with self.subTest(module=name):
                self.assertEqual(set(), found & network)
                self.assertTrue(found <= allowed, f"unexpected imports in {name}: {sorted(found - allowed)}")

    def test_route_cli_never_passes_legacy_unadmitted(self):
        source = (ROOT / "src" / "agent_evolution_protocol" / "cli.py").read_text(encoding="utf-8")
        self.assertNotIn("legacy_unadmitted", source)
        self.assertNotIn("_classify_intent_with_unadmitted_proposal", source)
        tree = ast.parse(source)
        route_fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "route_intent")
        for node in ast.walk(route_fn):
            if isinstance(node, ast.keyword):
                self.assertNotEqual(node.arg, "legacy_unadmitted")
        public_params = ast.parse(
            (ROOT / "src" / "agent_evolution_protocol" / "routing.py").read_text(encoding="utf-8"))
        public_fn = next(node for node in public_params.body
                         if isinstance(node, ast.FunctionDef) and node.name == "classify_intent_with_proposal")
        self.assertNotIn("legacy_unadmitted", [arg.arg for arg in public_fn.args.args + public_fn.args.kwonlyargs])

    def test_default_registry_path_is_package_relative_not_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.getcwd()
            try:
                os.chdir(tmp)
                resolved = ma.resolve_registry_path()
            finally:
                os.chdir(old)
        self.assertEqual(resolved, ROOT / "config" / "model_admission.json")
        self.assertTrue(resolved.exists())
        self.assertEqual(ma.resolve_registry_path("custom.json"), Path("custom.json"))
        with patch.dict(os.environ, {"AEP_MODEL_ADMISSION_REGISTRY": "env_registry.json"}, clear=False):
            self.assertEqual(ma.resolve_registry_path(), Path("env_registry.json"))


if __name__ == "__main__":
    unittest.main()
