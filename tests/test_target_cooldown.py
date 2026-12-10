"""Tests for the per-target cooldown.

The distinction these tests protect is the one that was missing: a *per-order*
retry budget cannot see a storm made of many orders that are each within their
own budget.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from agent_evolution_protocol.coordination import commander_base, target_cooldown


def _write(root: Path, order_id: str, *, target: str, failures=0,
           when: datetime | None = None, state: str = "DEPOSITED",
           attempt_state: str = "FAILED") -> Path:
    folder = Path(root) / "commander" / "inbox"
    folder.mkdir(parents=True, exist_ok=True)
    moment = (when or datetime.now(timezone.utc)).isoformat()
    payload = {
        "id": order_id, "target": target, "sender": "human", "task": "T",
        "state": state, "text": "x", "dispatch_depth": 1,
        # ``check_acks`` refuses an order without an event id, so a fixture that
        # omits it fails in the scheduler before reaching the code under test.
        "event_id": f"EVT-{order_id.upper().replace('-', '')}",
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "attempts": [{"at": moment, "state": attempt_state, "transport": "uia",
                      "receipt": {}, "note": "boom"} for _ in range(failures)],
    }
    path = folder / f"{order_id}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class StatusTests(unittest.TestCase):
    def test_a_clean_target_is_not_cooling(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "o1", target="alice")
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertFalse(result["active"])
        self.assertEqual(result["failures"], 0)

    def test_one_failure_is_not_enough(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "o1", target="alice", failures=1)
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertFalse(result["active"])
        self.assertEqual(result["failures"], 1)

    def test_the_threshold_cools_the_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "o1", target="alice", failures=2)
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertTrue(result["active"])
        self.assertGreater(result["seconds_remaining"], 0)
        self.assertEqual(result["cooldown_seconds"], target_cooldown.COOLDOWN_BASE_SECONDS)

    def test_each_further_failure_doubles_the_cooldown(self):
        # Counted by total failures in the window: 3 -> one step over the
        # threshold (x2), 4 -> two steps (x4).
        with tempfile.TemporaryDirectory() as third_tmp, \
                tempfile.TemporaryDirectory() as fourth_tmp:
            _write(third_tmp, "o1", target="alice", failures=3)
            third = target_cooldown.status(Path(third_tmp), "alice")
            _write(fourth_tmp, "o1", target="alice", failures=3)
            _write(fourth_tmp, "o2", target="alice", failures=1)
            fourth = target_cooldown.status(Path(fourth_tmp), "alice")
        self.assertEqual(third["failures"], 3)
        self.assertEqual(third["cooldown_seconds"], target_cooldown.COOLDOWN_BASE_SECONDS * 2)
        self.assertEqual(fourth["failures"], 4)
        self.assertEqual(fourth["cooldown_seconds"], target_cooldown.COOLDOWN_BASE_SECONDS * 4)

    def test_the_cooldown_is_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index in range(12):
                _write(tmp, f"o{index}", target="alice", failures=1)
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertEqual(result["cooldown_seconds"], target_cooldown.COOLDOWN_MAX_SECONDS)

    def test_the_evidence_names_the_orders_that_caused_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "bad-order", target="alice", failures=2)
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertEqual(result["evidence"][-1]["order_id"], "bad-order")


class WindowTests(unittest.TestCase):
    def test_failures_older_than_the_window_are_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = datetime.now(timezone.utc) - timedelta(
                seconds=target_cooldown.COOLDOWN_WINDOW_SECONDS + 60)
            _write(tmp, "o1", target="alice", failures=3, when=old)
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertFalse(result["active"])
        self.assertEqual(result["failures"], 0)

    def test_a_future_timestamp_is_not_a_recent_failure(self):
        # Clock skew must not be able to cool a healthy target.
        with tempfile.TemporaryDirectory() as tmp:
            ahead = datetime.now(timezone.utc) + timedelta(hours=2)
            _write(tmp, "o1", target="alice", failures=3, when=ahead)
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertFalse(result["active"])

    def test_an_elapsed_cooldown_reports_inactive(self):
        with tempfile.TemporaryDirectory() as tmp:
            long_ago = datetime.now(timezone.utc) - timedelta(minutes=20)
            _write(tmp, "o1", target="alice", failures=2, when=long_ago)
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertFalse(result["active"])
        self.assertEqual(result["seconds_remaining"], 0)


class ScopeTests(unittest.TestCase):
    def test_another_targets_failures_do_not_cool_this_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "o1", target="bob", failures=5)
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertFalse(result["active"])

    def test_a_deferral_is_not_a_failure(self):
        # "Not yet" is not "broken".  Counting deferrals would cool an agent
        # that is merely busy, turning a queue into an outage.
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "o1", target="alice", failures=5,
                   attempt_state="DEFERRED")
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertFalse(result["active"])
        self.assertEqual(result["failures"], 0)

    def test_a_corrupt_order_does_not_stop_the_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "commander" / "inbox"
            folder.mkdir(parents=True)
            (folder / "broken.json").write_text("{not json", encoding="utf-8")
            _write(tmp, "good", target="alice", failures=2)
            result = target_cooldown.status(Path(tmp), "alice")
        self.assertTrue(result["active"])


class TickTests(unittest.TestCase):
    """The cooldown is only real if the scheduler honours it."""

    def _tick(self, tmp):
        from agent_evolution_protocol.coordination import commander
        return commander.tick(Path(tmp), perceive_first=False)

    def test_a_cooling_target_is_held_not_dispatched(self):
        with tempfile.TemporaryDirectory() as tmp:
            order = commander_base.submit_order(
                Path(tmp), target="alice", task="T", text="do it", sender="human")
            path = Path(tmp) / "commander" / "inbox" / f"{order['id']}.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["attempts"] = [
                {"at": datetime.now(timezone.utc).isoformat(), "state": "FAILED",
                 "transport": "uia", "receipt": {}, "note": "boom"}
                for _ in range(target_cooldown.COOLDOWN_AFTER_FAILURES)
            ]
            path.write_text(json.dumps(payload), encoding="utf-8")
            result = self._tick(tmp)
        self.assertEqual(result["dispatched"], [])
        self.assertEqual(len(result["held"]), 1)
        self.assertEqual(result["held"][0]["held_by"], "COOLDOWN")
        self.assertEqual(result["held"][0]["target"], "alice")

    def test_a_healthy_target_is_not_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            commander_base.submit_order(
                Path(tmp), target="alice", task="T", text="do it", sender="human")
            result = self._tick(tmp)
        self.assertEqual(result["held"], [])

    def test_a_cooling_target_does_not_hold_other_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, "failing", target="alice", failures=4)
            commander_base.submit_order(
                Path(tmp), target="bob", task="T2", text="for bob", sender="human")
            result = self._tick(tmp)
        self.assertEqual(result["held"], [])
        self.assertTrue(all(item["target"] == "bob" for item in result["dispatched"])
                        or result["dispatched"] == [])


if __name__ == "__main__":
    unittest.main()
