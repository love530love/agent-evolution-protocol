"""The envelope cannot contradict itself, and "unknown" is never success.

Every assertion here is about a direction: which field is derived from which,
and which of two wrong answers is the safe one.  A report that says ``DONE``
while carrying a reason, or returns exit code 0 for ``UNVERIFIED``, would undo
the whole point of having one envelope.
"""

import unittest

from agent_evolution_protocol.coordination import action_report as ar


class DerivationTests(unittest.TestCase):
    def test_a_verified_action_is_done_with_no_reason(self):
        payload = ar.report("x", verified=True, reason="stale leftover")
        self.assertEqual(payload["status"], ar.DONE)
        self.assertTrue(payload["verified"])
        self.assertEqual(payload["why_not"], "")
        self.assertIn("done", payload["summary"])

    def test_a_refutation_is_failed_and_carries_the_reason(self):
        payload = ar.report("x", verified=False, reason="PRESENCE_STALE")
        self.assertEqual(payload["status"], ar.FAILED)
        self.assertFalse(payload["verified"])
        self.assertEqual(payload["why_not"], "PRESENCE_STALE")

    def test_an_absence_is_unverified_not_failed(self):
        payload = ar.report("x", verified=None)
        self.assertEqual(payload["status"], ar.UNVERIFIED)
        self.assertIsNone(payload["verified"])
        self.assertEqual(payload["why_not"], "NO_VERIFICATION_AVAILABLE")

    def test_a_failure_without_a_reason_still_names_one(self):
        self.assertEqual(ar.report("x", verified=False)["why_not"], "CHECK_FAILED")

    def test_a_non_tristate_verdict_is_refused(self):
        for value in (1, 0, "true", [], {}):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    ar.report("x", verified=value)

    def test_an_action_needs_a_name(self):
        with self.assertRaises(ValueError):
            ar.report("   ", verified=True)


class EnvelopeTests(unittest.TestCase):
    def test_every_status_is_in_the_declared_set(self):
        for verified in (True, False, None):
            payload = ar.report("x", verified=verified)
            self.assertIn(payload["status"], ar.STATUSES)

    def test_the_envelope_carries_what_it_did_not_check(self):
        payload = ar.report("x", verified=True, not_checked=("window", "os_process"))
        self.assertEqual(payload["not_checked"], ["window", "os_process"])

    def test_malformed_checks_are_dropped_not_carried(self):
        payload = ar.report("x", verified=True, checks=[{"check": "a"}, None, "b"])
        self.assertEqual(payload["checks"], [{"check": "a"}])

    def test_the_summary_repeats_the_next_step(self):
        payload = ar.report("x", verified=False, reason="R", next_step="try again")
        self.assertIn("try again", payload["summary"])

    def test_an_unknown_action_name_is_reported_verbatim(self):
        self.assertEqual(ar.report("do-thing", verified=True)["action"], "do-thing")


class RefusalTests(unittest.TestCase):
    def test_a_refusal_is_not_a_failure(self):
        payload = ar.refuse("x", "NEEDS_APPLY", next_step="add --apply")
        self.assertEqual(payload["status"], ar.REFUSED)
        self.assertIsNone(payload["verified"])
        self.assertEqual(payload["checks"], [])
        self.assertIn("not attempted", payload["summary"])

    def test_a_refusal_keeps_its_own_reason(self):
        self.assertEqual(ar.refuse("x", "NO_TARGET")["why_not"], "NO_TARGET")


class AdapterTests(unittest.TestCase):
    def test_a_verdict_result_converts_without_renaming_anything(self):
        verdict = {"verified": False, "reason": "STILL_IN_COMPOSER",
                   "checks": [{"check": "text_moved", "outcome": "fail"}]}
        payload = ar.from_verdict("send", verdict)
        self.assertEqual(payload["status"], ar.FAILED)
        self.assertEqual(payload["why_not"], "STILL_IN_COMPOSER")
        self.assertEqual(payload["checks"], verdict["checks"])

    def test_a_malformed_verdict_becomes_unverified(self):
        self.assertEqual(ar.from_verdict("send", None)["status"], ar.UNVERIFIED)

    def test_a_verdict_without_a_reason_still_names_one(self):
        payload = ar.from_verdict("send", {"verified": None})
        self.assertEqual(payload["why_not"], "NO_VERIFICATION_AVAILABLE")


class ExitCodeTests(unittest.TestCase):
    def test_only_done_exits_zero(self):
        self.assertEqual(ar.exit_code(ar.report("x", verified=True)), 0)
        self.assertEqual(ar.exit_code(ar.report("x", verified=False)), 1)
        self.assertEqual(ar.exit_code(ar.refuse("x", "NO")), 2)

    def test_unverified_is_its_own_code_because_unknown_is_not_success(self):
        self.assertEqual(ar.exit_code(ar.report("x", verified=None)), 3)

    def test_an_empty_payload_does_not_read_as_success(self):
        self.assertEqual(ar.exit_code({}), 3)

    def test_is_done_only_for_done(self):
        self.assertTrue(ar.is_done(ar.report("x", verified=True)))
        self.assertFalse(ar.is_done(ar.report("x", verified=None)))
        self.assertFalse(ar.is_done(ar.refuse("x", "NO")))
        self.assertFalse(ar.is_done(None))
