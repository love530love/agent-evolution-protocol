"""A repeated blocker is one route, not many attempts.

The arithmetic is tested on lists (no filesystem), the storage is tested on a
temporary root, and the scheduler gate is tested by actually ticking -- because a
rule the scheduler does not honour is a comment.
"""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_evolution_protocol.coordination import commander, commander_base
from agent_evolution_protocol.coordination import route_ledger as rl


def _blocked(root, agent="alice", check="presence", why="PRESENCE_STALE", times=1):
    state = {}
    for _ in range(times):
        state = rl.record(Path(root), agent, blocking_check=check, why_not=why,
                          source="test")
    return state


class ArithmeticTests(unittest.TestCase):
    def test_three_identical_marks_exhaust_the_route(self):
        entries = [{"outcome": "blocked", "fingerprint": "a", "blocking_check": "presence",
                    "why_not": "PRESENCE_STALE", "at": "2026-01-01T00:00:00+00:00"}] * 3
        state = rl.run(entries)
        self.assertTrue(state["exhausted"])
        self.assertEqual(state["strikes"], 3)

    def test_two_identical_marks_are_not_yet_exhausted(self):
        entries = [{"outcome": "blocked", "fingerprint": "a", "blocking_check": "presence",
                    "why_not": "PRESENCE_STALE", "at": ""}] * 2
        self.assertFalse(rl.run(entries)["exhausted"])

    def test_a_different_mark_resets_the_run(self):
        entries = ([{"outcome": "blocked", "fingerprint": "a", "blocking_check": "presence",
                     "why_not": "PRESENCE_STALE", "at": ""}] * 2
                   + [{"outcome": "blocked", "fingerprint": "b", "blocking_check": "channel",
                       "why_not": "INPUT_NOT_FOUND", "at": ""}])
        state = rl.run(entries)
        self.assertEqual(state["strikes"], 1)
        self.assertEqual(state["why_not"], "INPUT_NOT_FOUND")
        self.assertFalse(state["exhausted"])

    def test_a_success_breaks_the_run(self):
        """Reaching the agent is proof the route works."""
        entries = ([{"outcome": "blocked", "fingerprint": "a", "blocking_check": "presence",
                     "why_not": "PRESENCE_STALE", "at": ""}] * 2
                   + [{"outcome": "cleared", "fingerprint": "", "blocking_check": "",
                       "why_not": "", "at": ""}])
        state = rl.run(entries)
        self.assertEqual(state["strikes"], 0)
        self.assertFalse(state["exhausted"])

    def test_an_entry_without_a_fingerprint_breaks_the_run(self):
        """An unlabelled observation cannot be proof of repetition."""
        entries = ([{"outcome": "blocked", "fingerprint": "a", "blocking_check": "presence",
                     "why_not": "PRESENCE_STALE", "at": ""}] * 2
                   + [{"outcome": "blocked", "fingerprint": "", "blocking_check": "",
                       "why_not": "", "at": ""}])
        state = rl.run(entries)
        self.assertEqual(state["strikes"], 0)
        self.assertFalse(state["exhausted"])

    def test_no_entries_is_not_exhausted(self):
        self.assertFalse(rl.run([])["exhausted"])


class FingerprintTests(unittest.TestCase):
    def test_both_halves_are_required(self):
        self.assertEqual(rl.fingerprint("", "PRESENCE_STALE"), "")
        self.assertEqual(rl.fingerprint("presence", ""), "")
        self.assertTrue(rl.fingerprint("presence", "PRESENCE_STALE"))

    def test_the_same_pair_is_stable_and_a_different_pair_is_not(self):
        one = rl.fingerprint("presence", "PRESENCE_STALE")
        self.assertEqual(one, rl.fingerprint("presence", "PRESENCE_STALE"))
        self.assertNotEqual(one, rl.fingerprint("presence", "PRESENCE_FRESH"))
        self.assertNotEqual(one, rl.fingerprint("channel", "PRESENCE_STALE"))

    def test_the_pair_is_not_ambiguous_when_concatenated(self):
        # ("ab","c") and ("a","bc") must not collide; the separator is why.
        self.assertNotEqual(rl.fingerprint("ab", "c"), rl.fingerprint("a", "bc"))


class StorageTests(unittest.TestCase):
    def test_a_nameless_blocker_is_refused(self):
        """Three empty reasons would compare equal and look like a repetition."""
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                rl.record(Path(tmp), "alice", blocking_check="presence", why_not="")

    def test_a_cleared_route_carrying_a_blocker_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                rl.record(Path(tmp), "alice", outcome=rl.CLEARED,
                          blocking_check="presence", why_not="PRESENCE_STALE")

    def test_an_unknown_outcome_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                rl.record(Path(tmp), "alice", outcome="maybe")

    def test_an_empty_agent_name_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                rl.record(Path(tmp), "  ", blocking_check="presence", why_not="X")

    def test_the_counter_is_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            _blocked(tmp, times=rl.MAX_ENTRIES + 5)
            stored = rl.history(Path(tmp), "alice", limit=rl.MAX_ENTRIES + 5)
        self.assertEqual(stored["total"], rl.MAX_ENTRIES)

    def test_a_corrupt_counter_reads_as_no_history_rather_than_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "route_ledger"
            folder.mkdir(parents=True)
            (folder / "alice.json").write_text("{not json", encoding="utf-8")
            state = rl.strikes(Path(tmp), "alice")
        self.assertEqual(state["strikes"], 0)
        self.assertFalse(state["exhausted"])

    def test_an_agent_name_cannot_escape_the_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            _blocked(tmp, agent="../../etc/passwd")
            written = list((Path(tmp) / "route_ledger").iterdir())
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0].parent, Path(tmp) / "route_ledger")

    def test_history_and_strikes_agree(self):
        with tempfile.TemporaryDirectory() as tmp:
            _blocked(tmp, times=3)
            history = rl.history(Path(tmp), "alice", limit=2)
            strikes = rl.strikes(Path(tmp), "alice")
        self.assertEqual(len(history["entries"]), 2)
        self.assertEqual(history["total"], 3)
        self.assertEqual(history["strikes"], strikes["strikes"])
        self.assertTrue(strikes["exhausted"])


class TickTests(unittest.TestCase):
    """The gate is only real if the scheduler honours it."""

    def _tick(self, tmp):
        return commander.tick(Path(tmp), perceive_first=False)

    def _order(self, tmp, target="alice"):
        return commander_base.submit_order(
            Path(tmp), target=target, task="T", text="do it", sender="human")

    def test_an_exhausted_route_is_held_not_dispatched(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._order(tmp)
            _blocked(tmp, times=rl.EXHAUST_AFTER)
            result = self._tick(tmp)
        self.assertEqual(result["dispatched"], [])
        self.assertEqual(len(result["held"]), 1)
        self.assertEqual(result["held"][0]["held_by"], "ROUTE_EXHAUSTED")
        self.assertEqual(result["held"][0]["blocking_check"], "presence")
        self.assertEqual(result["held"][0]["why_not"], "PRESENCE_STALE")
        self.assertEqual(result["held"][0]["strikes"], rl.EXHAUST_AFTER)

    def test_two_strikes_still_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._order(tmp)
            _blocked(tmp, times=rl.EXHAUST_AFTER - 1)
            result = self._tick(tmp)
        self.assertEqual([item["held_by"] for item in result["held"]], [])

    def test_an_exhausted_route_does_not_hold_another_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            _blocked(tmp, agent="alice", times=rl.EXHAUST_AFTER)
            self._order(tmp, target="bob")
            result = self._tick(tmp)
        self.assertEqual(result["held"], [])

    def test_a_cleared_route_dispatches_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._order(tmp)
            _blocked(tmp, times=rl.EXHAUST_AFTER)
            rl.record(Path(tmp), "alice", outcome=rl.CLEARED, source="test")
            result = self._tick(tmp)
        self.assertEqual(result["held"], [])


class ObserveTests(unittest.TestCase):
    """The automatic writer: what an attempt proves, and what it does not.

    The distinction this class exists to protect is **route failure vs order
    failure**.  ``EXECUTOR_TOO_LOW`` says the executor can never reach this
    target; ``EXPIRED`` says this order ran out of time.  Recording the second
    as the first would hold an agent off the fleet because one deadline passed.
    """

    def _order(self, tmp, target="alice"):
        return commander_base.submit_order(
            Path(tmp), target=target, task="T", text="do it", sender="human")

    def _attempt(self, tmp, order, *, state, status="", note="", at=None):
        """Append one attempt with a chosen timestamp.

        ``_record_attempt`` stamps ``now()``, and the identity of an observation
        is (order, attempt timestamp), so a test that wants three distinct
        attempts has to say so rather than rely on the clock ticking between
        calls.
        """
        order = commander_base._record_attempt(
            Path(tmp), order, state=state,
            receipt={"status": status} if status else {}, note=note)
        if at is not None:
            order["attempts"][-1]["at"] = at
            commander_base._atomic(commander_base._state_path(Path(tmp), order["id"]), order)
            commander_base._atomic(commander_base._root(Path(tmp)) / "inbox" / f"{order['id']}.json", order)
        return order

    def test_a_structural_failure_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            order = self._attempt(tmp, self._order(tmp), state="DEFERRED",
                                  status="EXECUTOR_TOO_LOW")
            written = rl.observe(Path(tmp), order)
            state = rl.strikes(Path(tmp), "alice")
        self.assertEqual(written["entry"]["why_not"], "EXECUTOR_TOO_LOW")
        self.assertEqual(written["entry"]["blocking_check"], rl.DISPATCH_CHECK)
        self.assertEqual(state["strikes"], 1)

    def test_the_same_attempt_seen_twice_is_recorded_once(self):
        """A tick observes every order it touched; a parked order must not
        reach the threshold because the clock moved."""
        with tempfile.TemporaryDirectory() as tmp:
            order = self._attempt(tmp, self._order(tmp), state="DEFERRED",
                                  status="EXECUTOR_TOO_LOW")
            rl.observe(Path(tmp), order)
            again = rl.observe(Path(tmp), order)
            state = rl.strikes(Path(tmp), "alice")
        self.assertIsNone(again)
        self.assertEqual(state["strikes"], 1)

    def test_three_distinct_attempts_exhaust_the_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            order = self._order(tmp)
            for index in range(rl.EXHAUST_AFTER):
                order = self._attempt(tmp, order, state="DEFERRED",
                                      status="EXECUTOR_TOO_LOW",
                                      at=f"2026-01-0{index + 1}T00:00:00+00:00")
                rl.observe(Path(tmp), order)
            state = rl.strikes(Path(tmp), "alice")
        self.assertTrue(state["exhausted"])
        self.assertEqual(state["strikes"], rl.EXHAUST_AFTER)

    def test_an_order_level_failure_is_not_a_route_blocker(self):
        """EXPIRED is about this order, not about whether the route works."""
        with tempfile.TemporaryDirectory() as tmp:
            order = self._attempt(tmp, self._order(tmp), state="FAILED", note="EXPIRED")
            written = rl.observe(Path(tmp), order)
            state = rl.strikes(Path(tmp), "alice")
        self.assertIsNone(written)
        self.assertEqual(state["strikes"], 0)

    def test_a_busy_target_is_not_a_route_blocker(self):
        """"Not yet" is the cooldown's question, and its remedy is waiting."""
        with tempfile.TemporaryDirectory() as tmp:
            order = self._attempt(tmp, self._order(tmp), state="DEFERRED",
                                  status="AGENT_BUSY")
            written = rl.observe(Path(tmp), order)
        self.assertIsNone(written)

    def test_a_nameless_attempt_is_ignored_rather_than_refused(self):
        """The scheduler must not stop because a receipt said nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            order = self._attempt(tmp, self._order(tmp), state="FAILED")
            written = rl.observe(Path(tmp), order)
        self.assertIsNone(written)

    def test_reaching_the_agent_clears_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            order = self._order(tmp)
            for index in range(rl.EXHAUST_AFTER - 1):
                order = self._attempt(tmp, order, state="DEFERRED",
                                      status="EXECUTOR_TOO_LOW",
                                      at=f"2026-01-0{index + 1}T00:00:00+00:00")
                rl.observe(Path(tmp), order)
            self.assertEqual(rl.strikes(Path(tmp), "alice")["strikes"], 2)
            order = self._attempt(tmp, order, state="AGENT_ACK",
                                  at="2026-01-09T00:00:00+00:00")
            rl.observe(Path(tmp), order)
            state = rl.strikes(Path(tmp), "alice")
        self.assertEqual(state["strikes"], 0)
        self.assertFalse(state["exhausted"])

    def test_a_tick_records_what_its_dispatch_proved(self):
        """The point of the whole change: the counter fills itself."""
        with tempfile.TemporaryDirectory() as tmp:
            self._order(tmp)

            def fake_dispatch(root, *, order):
                return commander_base._record_attempt(
                    Path(root), order, state="DEFERRED",
                    receipt={"status": "EXECUTOR_TOO_LOW"}, note="EXECUTOR_TOO_LOW")

            with mock.patch.object(commander, "dispatch", fake_dispatch):
                result = commander.tick(Path(tmp), perceive_first=False)
            state = rl.strikes(Path(tmp), "alice")
        self.assertEqual(len(result["recorded"]), 1)
        self.assertEqual(result["recorded"][0]["why_not"], "EXECUTOR_TOO_LOW")
        self.assertEqual(state["strikes"], 1)

    def test_an_ack_outside_the_dispatch_loop_clears_the_route(self):
        """A success that arrives by read-back must break the streak too.

        Otherwise a route stays exhausted after the agent answers, which is the
        one direction this counter must never lie in.
        """
        with tempfile.TemporaryDirectory() as tmp:
            order = self._order(tmp)
            for index in range(rl.EXHAUST_AFTER):
                order = self._attempt(tmp, order, state="DEFERRED",
                                      status="EXECUTOR_TOO_LOW",
                                      at=f"2026-01-0{index + 1}T00:00:00+00:00")
                rl.observe(Path(tmp), order)
            self.assertTrue(rl.strikes(Path(tmp), "alice")["exhausted"])
            order = self._attempt(tmp, order, state="AGENT_ACK",
                                  at="2026-01-09T00:00:00+00:00")
            with mock.patch.object(commander, "check_acks",
                                   lambda root: {"acked": [{"order": order["id"],
                                                            "target": "alice",
                                                            "token": "T"}]}):
                result = commander.tick(Path(tmp), perceive_first=False)
            state = rl.strikes(Path(tmp), "alice")
        self.assertEqual(result["held"], [])
        self.assertEqual(state["strikes"], 0)
        self.assertFalse(state["exhausted"])


class ActionTests(unittest.TestCase):
    """The two `aep do` verbs, and that one of them writes while the other does not."""

    def test_record_route_refuses_without_a_target(self):
        from agent_evolution_protocol.coordination import action_catalog as catalog
        with tempfile.TemporaryDirectory() as tmp:
            payload = catalog.run("record-route", root=Path(tmp), options={})
        self.assertEqual(payload["status"], "REFUSED")
        self.assertEqual(payload["why_not"], "NO_TARGET")

    def test_route_status_without_history_is_unverified_not_ok(self):
        from agent_evolution_protocol.coordination import action_catalog as catalog
        with tempfile.TemporaryDirectory() as tmp:
            payload = catalog.run("route-status", root=Path(tmp), options={"to": "alice"})
        self.assertEqual(payload["status"], "UNVERIFIED")
        self.assertEqual(payload["why_not"], "NO_HISTORY")

    def test_route_status_fails_when_the_route_is_spent(self):
        from agent_evolution_protocol.coordination import action_catalog as catalog
        with tempfile.TemporaryDirectory() as tmp:
            _blocked(tmp, times=rl.EXHAUST_AFTER)
            payload = catalog.run("route-status", root=Path(tmp), options={"to": "alice"})
        self.assertEqual(payload["status"], "FAILED")
        self.assertEqual(payload["why_not"], "ROUTE_EXHAUSTED")

    def test_the_catalogue_declares_which_verbs_write(self):
        from agent_evolution_protocol.coordination import action_catalog as catalog
        declared = {row["name"]: row["reads_only"] for row in catalog.catalog()}
        self.assertFalse(declared["record-route"])
        self.assertTrue(declared["route-status"])
        self.assertTrue(declared["diagnose-delivery"])


if __name__ == "__main__":
    unittest.main()
