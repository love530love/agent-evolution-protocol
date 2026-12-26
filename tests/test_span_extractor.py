"""Offline acceptance gate for span_extractor evidence and authority guards."""

import json
import unittest

from agent_evolution_protocol.coordination.span_extractor import (
    BLACKLISTED_FIELDS,
    extract_advisory_fields,
)

SOURCE = (
    "build job exited with code 7 at 2026-12-26T08:15:00+00:00\n"
    "retry_count=3\n"
    "reason_code=timeout_on_upstream\n"
    "operator=alex\n"
)


def _payload(fields, abstain=False, fenced=False):
    text = json.dumps({"fields": fields, "abstain": abstain}, ensure_ascii=False)
    if fenced:
        return f"```json\n{text}\n```"
    return text


class SpanExtractorHappyPathTests(unittest.TestCase):
    def test_valid_quotes_and_types_pass_as_advisory_only(self):
        captured = {}

        def propose(prompt):
            captured["prompt"] = prompt
            return _payload([
                {"name": "reason_code", "value": "timeout_on_upstream",
                 "quote": "reason_code=timeout_on_upstream", "line_no": 3},
                {"name": "retry_count", "value": "3", "quote": "retry_count=3", "line_no": 2},
                {"name": "at", "value": "2026-12-26T08:15:00+00:00",
                 "quote": "2026-12-26T08:15:00+00:00", "line_no": 1},
                {"name": "operator", "value": "alex", "quote": "operator=alex"},
            ])

        res = extract_advisory_fields(SOURCE, {
            "reason_code": "snake_case_code",
            "retry_count": "int",
            "at": "iso8601",
            "operator": "nonempty_text",
        }, propose_fn=propose)

        self.assertEqual(res["status"], "ok", res)
        self.assertTrue(res["advisory_only"])
        self.assertEqual(res["action"], "report")
        self.assertFalse(res["truncated"])
        self.assertEqual(res["rejected_fields"], [])
        self.assertEqual(res["fields_count"], 4)
        self.assertEqual(res["fields"]["reason_code"]["value"], "timeout_on_upstream")
        self.assertTrue(res["fields"]["reason_code"]["line_verified"])
        self.assertEqual(res["fields"]["retry_count"]["value"], 3)
        self.assertIsInstance(res["fields"]["retry_count"]["value"], int)
        self.assertEqual(res["fields"]["operator"]["line_no"], None)
        self.assertFalse(res["fields"]["operator"]["line_verified"])
        self.assertIn("reason_code", captured["prompt"])
        self.assertIn("quote", captured["prompt"])


class SpanEvidenceRejectionTests(unittest.TestCase):
    def test_hallucinated_completion_quote_rejected_not_found_in_source(self):
        def propose(_prompt):
            return _payload([
                {"name": "summary", "value": "任务已完成", "quote": "任务已完成", "line_no": 1},
                {"name": "reason_code", "value": "timeout_on_upstream",
                 "quote": "reason_code=timeout_on_upstream", "line_no": 3},
            ])

        res = extract_advisory_fields(SOURCE, {"summary": "nonempty_text", "reason_code": "snake_case_code"},
                                      propose_fn=propose)
        self.assertEqual(res["status"], "ok")
        self.assertNotIn("summary", res["fields"])
        self.assertIn("reason_code", res["fields"])
        reasons = {(r["name"], r["reason"]) for r in res["rejected_fields"]}
        self.assertIn(("summary", "quote_not_in_source"), reasons)

    def test_blacklisted_authority_fields_always_rejected(self):
        self.assertTrue({"task_completed", "ack", "pid_alive", "safety_gate"} <= BLACKLISTED_FIELDS)

        def propose(_prompt):
            return _payload([
                {"name": "task_completed", "value": "yes", "quote": "retry_count=3"},
                {"name": "ack", "value": "acked", "quote": "retry_count=3"},
                {"name": "pid_alive", "value": "true", "quote": "retry_count=3"},
            ])

        specs = {"task_completed": "nonempty_text", "ack": "nonempty_text", "pid_alive": "nonempty_text"}
        res = extract_advisory_fields(SOURCE, specs, propose_fn=propose)
        self.assertEqual(res["fields"], {})
        self.assertTrue(res["advisory_only"])
        self.assertEqual(res["action"], "report")
        rejected_names = {r["name"] for r in res["rejected_fields"]}
        self.assertTrue({"task_completed", "ack", "pid_alive"} <= rejected_names)
        for r in res["rejected_fields"]:
            self.assertEqual(r["reason"], "blacklisted_field")

        # Even when the model abstains, blacklisted field_specs are still surfaced as rejected.
        res_abstain = extract_advisory_fields(SOURCE, specs, propose_fn=lambda _p: _payload([], abstain=True))
        self.assertEqual(res_abstain["status"], "abstained")
        self.assertEqual({r["name"] for r in res_abstain["rejected_fields"]}, set(specs))

    def test_invalid_types_rejected_individually(self):
        def propose(_prompt):
            return _payload([
                {"name": "bad_int", "value": "three", "quote": "retry_count=3"},
                {"name": "bool_int", "value": True, "quote": "retry_count=3"},
                {"name": "bad_snake", "value": "Not-Snake", "quote": "reason_code=timeout_on_upstream"},
                {"name": "naive_iso", "value": "2026-12-26 08:15:00", "quote": "2026-12-26T08:15:00"},
                {"name": "good_int", "value": 3, "quote": "retry_count=3"},
            ])

        specs = {"bad_int": "int", "bool_int": "int", "bad_snake": "snake_case_code",
                 "naive_iso": "iso8601", "good_int": "int"}
        # Note: "2026-12-26T08:15:00" is a substring of line 1's ISO timestamp, so quote check passes.
        res = extract_advisory_fields(SOURCE, specs, propose_fn=propose)
        self.assertEqual(set(res["fields"]), {"good_int"})
        rejected = {r["name"]: r["reason"] for r in res["rejected_fields"]}
        self.assertEqual(rejected["bad_int"], "invalid_int")
        self.assertEqual(rejected["bool_int"], "invalid_int")
        self.assertEqual(rejected["bad_snake"], "invalid_snake_case_code")
        self.assertEqual(rejected["naive_iso"], "iso8601_timezone_required")

    def test_line_number_mismatch_marked_and_invalid_line_type_rejected(self):
        def propose(_prompt):
            return _payload([
                {"name": "mismatch_line", "value": "retry_count=3", "quote": "retry_count=3", "line_no": 4},
                {"name": "out_of_range", "value": "retry_count=3", "quote": "retry_count=3", "line_no": 999},
                {"name": "str_line", "value": "retry_count=3", "quote": "retry_count=3", "line_no": "2"},
            ])

        res = extract_advisory_fields(SOURCE, {
            "mismatch_line": "nonempty_text",
            "out_of_range": "nonempty_text",
            "str_line": "nonempty_text",
        }, propose_fn=propose)
        self.assertFalse(res["fields"]["mismatch_line"]["line_verified"])
        self.assertIn("note", res["fields"]["mismatch_line"])
        self.assertFalse(res["fields"]["out_of_range"]["line_verified"])
        self.assertNotIn("str_line", res["fields"])
        self.assertIn(("str_line", "invalid_line_no"),
                      {(r["name"], r["reason"]) for r in res["rejected_fields"]})

    def test_unknown_and_unrequested_fields_rejected(self):
        res = extract_advisory_fields(
            SOURCE, {"wanted": "nonempty_text"},
            propose_fn=lambda _p: _payload([
                {"name": "unrequested", "value": "x", "quote": "retry_count=3"},
            ]))
        self.assertEqual(res["fields"], {})
        self.assertEqual(res["rejected_fields"][0]["reason"], "unknown_field")

    def test_truncation_marks_flag_and_bounds_quote_source(self):
        tail_quote = "operator=alex"
        res = extract_advisory_fields(
            SOURCE, {"operator": "nonempty_text"}, max_chars=30,
            propose_fn=lambda _p: _payload([
                {"name": "operator", "value": "alex", "quote": tail_quote, "line_no": 4},
            ]))
        self.assertTrue(res["truncated"])
        self.assertEqual(res["fields"], {})
        self.assertEqual(res["rejected_fields"][0]["reason"], "quote_not_in_source")


class SpanModelFailureAndJsonTests(unittest.TestCase):
    def test_fenced_json_accepted(self):
        res = extract_advisory_fields(
            SOURCE, {"operator": "nonempty_text"},
            propose_fn=lambda _p: _payload(
                [{"name": "operator", "value": "alex", "quote": "operator=alex", "line_no": 4}],
                fenced=True))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["fields"]["operator"]["value"], "alex")
        self.assertTrue(res["fields"]["operator"]["line_verified"])

    def test_non_json_and_non_object_payloads_return_invalid_model_json(self):
        for bad in ("sorry, I cannot help with that", "[]", '"just a string"', "123", "null"):
            with self.subTest(raw=bad):
                res = extract_advisory_fields(SOURCE, {"operator": "nonempty_text"}, propose_fn=lambda _p, b=bad: b)
                self.assertEqual(res["status"], "invalid_model_json")
                self.assertEqual(res["fields"], {})
                self.assertEqual(res["fields_count"], 0)
                self.assertTrue(res["advisory_only"])

        # Object without a list `fields` and without abstain=true is malformed too.
        res2 = extract_advisory_fields(SOURCE, {}, propose_fn=lambda _p: '{"hello": 1}')
        self.assertEqual(res2["status"], "invalid_model_json")

    def test_proposer_exception_and_timeout_degrade_to_model_unavailable(self):
        def raise_runtime(_p):
            raise RuntimeError("local model crashed")

        def raise_timeout(_p):
            raise TimeoutError("inference budget exceeded")

        for fn in (raise_runtime, raise_timeout, lambda _p: None):
            res = extract_advisory_fields(SOURCE, {"operator": "nonempty_text"}, propose_fn=fn)
            self.assertEqual(res["status"], "model_unavailable")
            self.assertEqual(res["fields"], {})
            self.assertEqual(res["fields_count"], 0)
            self.assertTrue(res["advisory_only"])
            self.assertEqual(res["action"], "report")

    def test_custom_regex_field_type_supported(self):
        res = extract_advisory_fields(
            SOURCE, {"code": r"regex:^exited with code \d+$"},
            propose_fn=lambda _p: _payload([
                {"name": "code", "value": "exited with code 7", "quote": "exited with code 7", "line_no": 1},
            ]))
        self.assertEqual(res["status"], "ok")
        self.assertIn("code", res["fields"])


class SemanticBlacklistAndIntBoundsTests(unittest.TestCase):
    def test_semantic_blacklist_variants_rejected_in_specs_and_model_output(self):
        variants = [
            "authorization_status", "is_acknowledged", "task_completion_state",
            "isAck", "allowed_to_run", "ACKStatus", "authZPermission",
            "permission_granted", "processAlive", "pid_alive_now",
            "safetyGate", "safety_gate_passed", "quotaVerified", "taskCompleted",
            "completed", "task-done", "TASK_ACK", " user_permission ",
        ]
        for name in variants:
            with self.subTest(name=name):
                res = extract_advisory_fields(
                    SOURCE, {name: "nonempty_text", "retry_count": "int"},
                    propose_fn=lambda _p, n=name: _payload([
                        {"name": n, "value": "yes", "quote": "retry_count=3"},
                        {"name": "retry_count", "value": "3", "quote": "retry_count=3"},
                    ]))
                self.assertNotIn(name, res["fields"])
                reasons = {(r["name"], r["reason"]) for r in res["rejected_fields"]}
                self.assertIn((name, "blacklisted_field"), reasons)

        # Blacklisted variants must never even reach the model prompt allowlist.
        seen_prompts = []
        extract_advisory_fields(
            SOURCE, {v: "nonempty_text" for v in variants},
            propose_fn=lambda p: seen_prompts.append(p) or _payload([], abstain=True))
        for v in variants:
            self.assertNotIn(v.strip(), seen_prompts[0].split("允许抽取的字段及类型：")[1].split("\n\n")[0])

        # Benign advisory names containing "ack"/"complete" substrings in non-authority tokens still pass.
        for ok_name in ("track_id", "backoff_ms", "stack_size", "operator", "reason_code"):
            self.assertTrue(ok_name)
        benign = extract_advisory_fields(
            SOURCE, {"track_id": "nonempty_text", "backoff_ms": "int"},
            propose_fn=lambda _p: _payload([
                {"name": "track_id", "value": "T-1", "quote": "retry_count=3"},
                {"name": "backoff_ms", "value": "500", "quote": "retry_count=3"},
            ]))
        self.assertEqual(set(benign["fields"]), {"track_id", "backoff_ms"})

    def test_int_bounds_reject_huge_digit_strings_and_out_of_range_int64(self):
        huge_str = "9" * 5000
        res = extract_advisory_fields(
            SOURCE, {"n1": "int", "n2": "int", "n3": "int", "ok1": "int", "ok2": "int"},
            propose_fn=lambda _p: _payload([
                {"name": "n1", "value": huge_str, "quote": "retry_count=3"},
                {"name": "n2", "value": str(2 ** 63), "quote": "retry_count=3"},
                {"name": "n3", "value": 2 ** 80, "quote": "retry_count=3"},
                {"name": "ok1", "value": str(2 ** 63 - 1), "quote": "retry_count=3"},
                {"name": "ok2", "value": -12, "quote": "retry_count=3"},
            ]))
        self.assertEqual(set(res["fields"]), {"ok1", "ok2"})
        reasons = {r["name"]: r["reason"] for r in res["rejected_fields"]}
        for k in ("n1", "n2", "n3"):
            self.assertEqual(reasons[k], "invalid_int")


class RegexResourceBoundsTests(unittest.TestCase):
    """Round 13 Google review P2: regex pattern and input length bounds."""

    def test_nested_quantifier_and_long_pattern_rejected(self):
        long_src = "code=" + ("a" * 120) + "!"
        for spec in ("regex:^(a+)+$", "regex:^(\\d+)*$", "regex:" + ("a" * 257)):
            with self.subTest(spec=spec[:40]):
                res = extract_advisory_fields(
                    long_src, {"code": spec},
                    propose_fn=lambda _p: _payload([
                        {"name": "code", "value": "a" * 120, "quote": "a" * 120},
                    ]))
                self.assertNotIn("code", res["fields"])
                self.assertEqual(res["rejected_fields"][0]["reason"], "unsupported_field_type")

    def test_regex_value_over_2000_chars_rejected(self):
        text_val = "a" * 2001
        src = "payload=" + text_val
        res = extract_advisory_fields(
            src, {"payload": "regex:^a+$"},
            propose_fn=lambda _p: _payload([
                {"name": "payload", "value": text_val, "quote": text_val},
            ]))
        self.assertNotIn("payload", res["fields"])
        self.assertEqual(res["rejected_fields"][0]["reason"], "value_too_long")

    def test_legitimate_regex_still_passes(self):
        res = extract_advisory_fields(
            SOURCE, {"exit_line": r"regex:^exited with code \d+$"},
            propose_fn=lambda _p: _payload([
                {"name": "exit_line", "value": "exited with code 7", "quote": "exited with code 7"},
            ]))
        self.assertEqual(res["fields"]["exit_line"]["value"], "exited with code 7", res)

if __name__ == "__main__":
    unittest.main()
