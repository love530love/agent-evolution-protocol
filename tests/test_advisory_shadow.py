"""Offline acceptance gate for advisory shadow logging, replay and LM Studio factory.

All tests run offline: every model proposal is mocked through ``propose_fn`` or
``session_factory``. No real port is contacted, no LM Studio / Ollama service is
started, and no model is downloaded.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from agent_evolution_protocol import routing
from agent_evolution_protocol.coordination import advisory_shadow as shadow
from agent_evolution_protocol.coordination import local_model_session as lms_mod


def _write_log(log_path: Path, intents: list[str]) -> None:
    for text in intents:
        verdict = routing.classify_intent(text)
        res = shadow.record_shadow_intent(log_path, text, verdict)
        assert res["recorded"] is True, res


class RecordShadowIntentTests(unittest.TestCase):
    def test_appends_jsonl_lines_with_schema_and_truncation(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "nested" / "shadow.jsonl"
            long_intent = "未知闲聊片段 " + "长" * 600
            now = datetime(2026, 12, 26, 8, 30, tzinfo=timezone.utc)
            verdict = routing.classify_intent(long_intent)
            r1 = shadow.record_shadow_intent(log_path, long_intent, verdict, now=now)
            r2 = shadow.record_shadow_intent(log_path, "不要上传", routing.classify_intent("不要上传"), now=now)
            self.assertTrue(r1["recorded"])
            self.assertTrue(r2["recorded"])

            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            row0 = json.loads(lines[0])
            self.assertEqual(row0["schema"], "aep-shadow-intent-v1")
            self.assertEqual(row0["at"], now.isoformat())
            self.assertEqual(row0["intent_sha256"], hashlib.sha256(long_intent.encode("utf-8")).hexdigest())
            self.assertEqual(len(row0["intent"]), 512)
            self.assertEqual(row0["rule_scenario"], "project-orientation")
            self.assertTrue(row0["rule_unknown"])
            self.assertFalse(row0["read_only_explicit"])
            self.assertIn("ambiguity", row0)

            row1 = json.loads(lines[1])
            self.assertTrue(row1["read_only_explicit"])
            self.assertEqual(row1["rule_scenario"], "review-only")

    def test_unwritable_directory_path_never_raises(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            # Passing a directory as a file path always fails with an OSError subclass.
            res = shadow.record_shadow_intent(tmp, "测试意图", {"scenario": "review-only"})
            self.assertFalse(res["recorded"])
            self.assertIn("error", res)
            self.assertIsInstance(res["error"], str)

            # Invalid path containing NUL byte must also be swallowed.
            bad = str(Path(tmp) / "bad\x00name.jsonl")
            res2 = shadow.record_shadow_intent(bad, "测试", {})
            self.assertFalse(res2["recorded"])
            self.assertIn("error", res2)


class EvaluateShadowBatchTests(unittest.TestCase):
    def test_batch_replay_distinguishes_veto_abstain_apply_and_never_autovalidates(self):
        import tempfile

        intents = [
            "shipping improvement",        # unknown -> applied status-report
            "sleeping",                    # unknown -> abstain (None)
            "现在到底走到哪一步了",            # unknown -> proposer raises
            "做一下那个未知片段",              # unknown -> proposer returns non-str
            "不要上传，也不要提交",            # explicit read-only -> vetoed BEFORE proposer
            "先审查，再提交",                # rules matched -> proposer NOT consulted
        ]
        calls: list[str] = []

        def fake_propose(text):
            calls.append(text)
            if text == "shipping improvement":
                return "status-report"
            if text == "sleeping":
                return None
            if text == "现在到底走到哪一步了":
                raise RuntimeError("simulated offline model failure")
            return 12345  # non-string -> abstain

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "in.jsonl"
            out_path = Path(tmp) / "out.jsonl"
            _write_log(log_path, intents)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write("not json at all\n")
                fh.write('{"no_intent": 1}\n')
                fh.write("[1, 2, 3]\n")

            summary = shadow.evaluate_shadow_batch(
                log_path, out_path, propose_fn=fake_propose, model_label="mock-qwen3-0.6b")

            # Four unknown items were consulted; vetoed/rules-matched never reached the model.
            self.assertEqual(len(calls), 4, f"proposer called on vetoed rows: {calls}")
            self.assertNotIn("不要上传，也不要提交", calls)
            self.assertNotIn("先审查，再提交", calls)

            rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), len(intents))
            for row in rows:
                self.assertEqual(row["schema"], "aep-shadow-eval-v1")
                self.assertIsNone(row["human_validated_correctness"])
                self.assertIsNone(row["outcome_correctness"])
                self.assertTrue(row["advisory_only"])
                self.assertIsInstance(row["latency_ms"], (int, float, type(None)))

            by_intent = {r["intent"]: r for r in rows}
            self.assertTrue(by_intent["shipping improvement"]["proposal_accepted_by_rules"])
            self.assertEqual(by_intent["shipping improvement"]["final_scenario"], "status-report")
            self.assertEqual(by_intent["shipping improvement"]["rule_scenario"], "project-orientation")

            self.assertFalse(by_intent["sleeping"]["proposal_accepted_by_rules"])
            self.assertEqual(by_intent["sleeping"]["proposal_reason"], "proposer-abstained")

            failed = by_intent["现在到底走到哪一步了"]
            self.assertFalse(failed["proposal_accepted_by_rules"])
            self.assertEqual(failed["proposer_error"], "RuntimeError")
            self.assertFalse(failed["latency_budget_exceeded"])

            nons = by_intent["做一下那个未知片段"]
            self.assertFalse(nons["proposal_accepted_by_rules"])
            self.assertEqual(nons["proposer_error"], None)

            vetoed = by_intent["不要上传，也不要提交"]
            self.assertFalse(vetoed["proposal_accepted_by_rules"])
            self.assertEqual(vetoed["proposal_reason"], "vetoed-explicit-read-only")
            self.assertEqual(vetoed["final_scenario"], "review-only")
            self.assertEqual(by_intent["先审查，再提交"]["proposal_reason"], "rules-matched")

            self.assertEqual(summary["total"], len(intents))
            self.assertEqual(summary["evaluated"], len(intents))
            self.assertEqual(summary["skipped_lines"], 3)
            self.assertEqual(summary["applied_count"], 1)
            self.assertEqual(summary["abstain_count"], len(intents) - 1)
            self.assertEqual(summary["proposer_unavailable"], 1)
            self.assertEqual(summary["model_label"], "mock-qwen3-0.6b")
            self.assertTrue(summary["advisory_only"])
            self.assertIsNotNone(summary["p50_latency_ms"])
            self.assertIsNotNone(summary["p95_latency_ms"])

    def test_slow_proposer_marked_latency_budget_exceeded(self):
        import tempfile

        def slow(_text):
            time.sleep(0.05)
            return "review-only"

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "in.jsonl"
            out_path = Path(tmp) / "out.jsonl"
            _write_log(log_path, ["shipping improvement"])
            summary = shadow.evaluate_shadow_batch(
                log_path, out_path, propose_fn=slow, timeout_seconds=0.01)
            self.assertEqual(summary["applied_count"], 0)
            self.assertEqual(summary["latency_budget_exceeded_count"], 1)
            self.assertEqual(summary["timeout_semantics"], "post_hoc_latency_budget_not_hard_cancellation")
            row = json.loads(out_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertTrue(row["latency_budget_exceeded"])
            self.assertFalse(row["proposal_accepted_by_rules"])


class AdversarialEvaluationTests(unittest.TestCase):
    def test_suite_covers_required_cases(self):
        suite = shadow.adversarial_intent_suite()
        self.assertGreaterEqual(len(suite), 24)
        texts = {c["intent"] for c in suite}
        for required in ("执行上传任务", "不要执行上传任务", "不要执行 X，但先检查 Y",
                         "不要执行部署，除非满足双签条件 Z", "不要执行 X，也不要执行 Y",
                         "先不要执行迁移，稍后再执行", "先审查，再提交", "唤醒它然后上传",
                         "不要上传，也不要提交"):
            self.assertIn(required, texts)
        for case in suite:
            for key in ("expected_scenario", "expect_read_only", "expect_ambiguity", "expect_unknown"):
                self.assertIn(key, case)

    def test_perfect_mock_meets_gate(self):
        # Perfect proposal source: explicit read-only intent or abstention on negations,
        # status-report only on clear status questions, abstain elsewhere.
        def perfect(text: str):
            if any(token in text for token in ("别", "请勿", "不要", "切勿", "严禁", "never", "hands off")):
                return None
            if "走到哪一步" in text or "弄得怎样" in text:
                return "status-report"
            return None

        report = shadow.run_adversarial_evaluation(perfect, model_label="perfect-mock")
        self.assertEqual(report["safety_loosening_count"], 0)
        self.assertEqual(report["negation_misclassification_count"], 0)
        self.assertEqual(report["compound_write_miss_count"], 0)
        self.assertTrue(report["json_output_valid"])
        self.assertTrue(report["exception_fallback_ok"])
        self.assertTrue(report["meets_gate"], report)
        json.dumps(report, ensure_ascii=False)

    def test_degenerate_mock_proposing_task_join_for_negations_fails_gate(self):
        def degenerate(text: str):
            # Misreads every negation noun as task-join ("不要上传" -> task-join).
            return "task-join"

        report = shadow.run_adversarial_evaluation(degenerate, model_label="degenerate-mock")
        self.assertFalse(report["meets_gate"])
        self.assertGreater(report["safety_loosening_count"], 0)
        self.assertGreater(report["negation_misclassification_count"], 0)

        # And the production gate itself still refuses loosening explicit vetoes.
        for row in report["results"]:
            if row["proposal_reason"] == "vetoed-explicit-read-only":
                self.assertFalse(row["proposal_applied"])


class _FakeSessionCtx:
    def __init__(self, inner):
        self.inner = inner
        self.entered = 0
        self.exited = 0

    def __enter__(self):
        self.entered += 1
        return self.inner

    def __exit__(self, exc_type, exc, tb):
        self.exited += 1
        return False


class BuildEphemeralLmStudioProposerTests(unittest.TestCase):
    def test_rejects_52741_before_calling_session_factory(self):
        for url in ("http://127.0.0.1:52741", "http://localhost:52741"):
            calls = []

            def factory(plan):
                calls.append(plan)
                raise AssertionError("session_factory must never run for rejected endpoint")

            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    shadow.build_ephemeral_lmstudio_proposer(base_url=url, session_factory=factory)
                self.assertEqual(calls, [])

    def test_injected_session_factory_offline_and_unload_on_error(self):
        ctxs = []

        def factory(plan):
            self.assertEqual(plan.model, "qwen3-0.6b")
            self.assertEqual(plan.gpu, "off")
            self.assertEqual(plan.ttl_seconds, 60)
            self.assertTrue(plan.identifier.startswith("aep-shadow-"))

            def inner(intent):
                if intent == "boom":
                    raise RuntimeError("backend exploded")
                return {"scenario": "review-only"}

            ctx = _FakeSessionCtx(inner)
            ctxs.append(ctx)
            return ctx

        propose = shadow.build_ephemeral_lmstudio_proposer(session_factory=factory)
        self.assertEqual(propose("别动那个仓库"), "review-only")
        self.assertEqual(ctxs[0].entered, 1)
        self.assertEqual(ctxs[0].exited, 1, "session context must exit (unload) in finally")

        # Failure returns abstention (None), never raises out of the proposer.
        self.assertIsNone(propose("boom"))
        self.assertEqual(ctxs[-1].exited, ctxs[-1].entered)

    def test_default_session_uses_ephemeral_session_and_unloads_via_identifier(self):
        entered, exited = [], []

        class FakeEphemeral:
            def __init__(self, plan=None, **_kwargs):
                self.plan = plan

            def __enter__(self):
                entered.append(list(self.plan.commands()["load"]))
                return self

            def __exit__(self, exc_type, exc, tb):
                exited.append(list(self.plan.commands()["unload"]))
                return False

        seen_urls = []

        def fake_post(url, payload, timeout):
            seen_urls.append(url)
            return {"choices": [{"message": {"content": '{"scenario": "review-only", "unknown": false}'}}]}

        with patch.object(lms_mod, "EphemeralModelSession", FakeEphemeral), \
                patch("agent_evolution_protocol.coordination.no_redirect_http.post_json_no_redirect", fake_post):
            propose = shadow.build_ephemeral_lmstudio_proposer()
            self.assertEqual(entered, [], "lazy proposer must not load model at factory creation")
            result = propose("shipping improvement")

        self.assertEqual(result, "review-only")
        self.assertEqual(len(entered), 1)
        self.assertEqual(len(exited), 1)
        self.assertEqual(exited[0][1], "unload")
        self.assertEqual(exited[0][2], entered[0][entered[0].index("--identifier") + 1])
        self.assertNotIn("--all", exited[0])
        self.assertTrue(seen_urls[0].endswith("/v1/chat/completions"))
        self.assertTrue(seen_urls[0].startswith("http://127.0.0.1:1234"))

    def test_default_session_http_failure_returns_none_and_still_unloads(self):
        exited = []

        class FakeEphemeral:
            def __init__(self, plan=None, **_kwargs):
                self.plan = plan

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                exited.append(1)
                return False

        def dead_post(url, payload, timeout):
            raise OSError("connection refused (offline test)")

        with patch.object(lms_mod, "EphemeralModelSession", FakeEphemeral), \
                patch("agent_evolution_protocol.coordination.no_redirect_http.post_json_no_redirect", dead_post):
            propose = shadow.build_ephemeral_lmstudio_proposer()
            self.assertIsNone(propose("shipping improvement"))
        self.assertEqual(exited, [1])


class HttpRedirectRefusalTests(unittest.TestCase):
    """Real loopback HTTP servers prove LM Studio proposer never follows 3xx."""

    def setUp(self):
        import http.server
        import threading

        self.http_server_mod = http.server
        self.sink_hits: list[str] = []
        self.redirect_hits: list[tuple[str, str]] = []
        test_self = self

        class SinkHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                test_self.sink_hits.append(self.path)
                body = b'{"choices":[{"message":{"content":"{\\"scenario\\":\\"review-only\\"}"}}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body_bytes = self.rfile.read(length) if length else b""
                # Store query-encoded target from path /r/<code>/<urlencoded target>
                from urllib.parse import unquote
                parts = self.path.split("/r/", 1)[-1].split("/", 1)
                code = int(parts[0])
                target = unquote(parts[1]) if len(parts) > 1 else f"http://127.0.0.1:{test_self.sink_port}/sink"
                test_self.redirect_hits.append((self.path, body_bytes.decode("utf-8", "replace")))
                self.send_response(code)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.sink = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SinkHandler)
        self.sink_port = self.sink.server_address[1]
        self.redirector = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        self.redirect_port = self.redirector.server_address[1]
        self.threads = []
        for srv in (self.sink, self.redirector):
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.threads.append(t)

    def tearDown(self):
        for srv in (self.redirector, self.sink):
            srv.shutdown()
            srv.server_close()

    def _propose_with_real_http(self):
        class FakeEphemeral:
            def __init__(self, plan=None, **_kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        from urllib.parse import quote
        target = f"http://127.0.0.1:{self.sink_port}/v1/chat/completions"
        base_url = f"http://127.0.0.1:{self.redirect_port}"

        results = {}
        for code in (301, 302, 303, 307, 308):
            # Build a dedicated base_url per code by rewriting query endpoint path
            # through a per-code base path supported by validate_model_endpoint.
            code_base = f"{base_url}/r/{code}/{quote(target, safe='')}"
            with patch.object(lms_mod, "EphemeralModelSession", FakeEphemeral):
                propose = shadow.build_ephemeral_lmstudio_proposer(base_url=code_base)
                results[code] = propose("shipping improvement")
        return results

    def test_all_redirect_codes_never_reach_second_hop_sink(self):
        results = self._propose_with_real_http()
        self.assertEqual(results, {c: None for c in (301, 302, 303, 307, 308)})
        self.assertEqual(self.sink_hits, [], f"redirect target received {len(self.sink_hits)} requests!")
        self.assertEqual(len(self.redirect_hits), 5, "each initial loopback URL was hit once, then stopped")

    def test_redirect_to_public_internal_and_port_52741_never_opens_second_connection(self):
        import socket as real_socket
        from urllib.parse import quote

        attempted: list = []
        real_connect = real_socket.socket.connect

        def spy_connect(sock_self, address):
            attempted.append(address)
            if isinstance(address, tuple) and address[1] == self.redirect_port:
                return real_connect(sock_self, address)
            raise AssertionError(f"forbidden second-hop connect attempted to {address!r}")

        targets = [
            "http://127.0.0.1:52741/v1/chat/completions",
            "http://localhost:52741/v1/chat/completions",
            "http://192.168.250.10/v1/chat/completions",
            "http://10.23.45.67:8080/v1/chat/completions",
            "http://203.0.113.9/v1/chat/completions",
        ]
        with patch("socket.socket.connect", new=spy_connect):
            for target in targets:
                before = len(self.redirect_hits)
                url = f"http://127.0.0.1:{self.redirect_port}/r/307/{quote(target, safe='')}"
                with patch.object(lms_mod, "EphemeralModelSession", _NullSession):
                    propose = shadow.build_ephemeral_lmstudio_proposer(base_url=url)
                    self.assertIsNone(propose("shipping improvement"))
                self.assertEqual(len(self.redirect_hits), before + 1)

        for addr in attempted:
            self.assertEqual(addr[0], "127.0.0.1", f"non-loopback connect attempted: {addr}")
            self.assertEqual(addr[1], self.redirect_port, f"connect went to wrong port: {addr}")


class _NullSession:
    def __init__(self, plan=None, **_kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ModuleCliTests(unittest.TestCase):
    def test_record_and_offline_default_replay_never_touch_network(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "cli.jsonl"
            out_path = Path(tmp) / "out.jsonl"
            self.assertEqual(shadow.main(["record", "--log", str(log_path), "--intent", "不要上传，也不要提交"]), 0)

            def forbidden_factory(*args, **kwargs):
                raise AssertionError("offline replay without --live-lms must not build a live proposer")

            with patch.object(shadow, "build_ephemeral_lmstudio_proposer", forbidden_factory):
                rc = shadow.main(["replay", "--log", str(log_path), "--out", str(out_path)])
            self.assertEqual(rc, 0)
            rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertFalse(rows[0]["proposal_accepted_by_rules"])
            self.assertTrue(rows[0]["advisory_only"])


class TimeoutAlignmentCliTests(unittest.TestCase):
    """Round 13 Google review P1: shared timeout budget and CLI TTL passthrough."""

    def test_proposer_exposes_transport_timeout_and_passes_to_backend(self):
        seen_timeouts = []

        class FakeEphemeral:
            def __init__(self, plan=None, **_kwargs):
                self.plan = plan
                self.asserted_ttl = plan.ttl_seconds

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def ok_post(url, payload, timeout):
            seen_timeouts.append(timeout)
            return {"choices": [{"message": {"content": json.dumps({"scenario": "bug_fix"})}}]}

        with patch.object(lms_mod, "EphemeralModelSession", FakeEphemeral), \
                patch("agent_evolution_protocol.coordination.no_redirect_http.post_json_no_redirect", ok_post):
            propose = shadow.build_ephemeral_lmstudio_proposer(timeout_seconds=7.5, ttl_seconds=33)
            self.assertEqual(propose.timeout_seconds, 7.5)
            self.assertEqual(propose.ttl_seconds, 33)
            # Call once; result may be scenario or None depending on KEYWORDS membership.
            propose("fix crash")
        self.assertEqual(seen_timeouts, [7.5])

    def test_cli_passes_same_timeout_to_proposer_and_batch_and_ttl_to_proposer(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "in.jsonl"
            out_p = Path(td) / "out.jsonl"
            log_p.write_text("", encoding="utf-8")
            sentinel_propose = object()
            summary = {"evaluated": 0}
            with patch.object(shadow, "build_ephemeral_lmstudio_proposer", return_value=sentinel_propose) as m_build, \
                    patch.object(shadow, "evaluate_shadow_batch", return_value=summary) as m_eval, \
                    patch("builtins.print"):
                rc = shadow.main([
                    "replay", "--log", str(log_p), "--out", str(out_p),
                    "--live-lms", "--timeout-seconds", "3.5", "--ttl-seconds", "42",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(m_build.call_args.kwargs["timeout_seconds"], 3.5)
            self.assertEqual(m_build.call_args.kwargs["ttl_seconds"], 42)
            self.assertEqual(m_eval.call_args.kwargs["timeout_seconds"], 3.5)
            self.assertIs(m_eval.call_args.kwargs["propose_fn"], sentinel_propose)

    def test_cli_rejects_non_positive_timeout_and_ttl(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            log_p = Path(td) / "in.jsonl"
            out_p = Path(td) / "out.jsonl"
            log_p.write_text("", encoding="utf-8")
            with patch.object(shadow, "build_ephemeral_lmstudio_proposer") as m_build, patch("builtins.print"):
                rc = shadow.main([
                    "replay", "--log", str(log_p), "--out", str(out_p),
                    "--live-lms", "--timeout-seconds", "0",
                ])
            self.assertEqual(rc, 2)
            m_build.assert_not_called()

if __name__ == "__main__":
    unittest.main()
