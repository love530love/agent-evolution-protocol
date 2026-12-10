"""The ledger is unbounded; the context the router hands an agent must not be.

Before this, `analyze_route_state` kept `checkpoints[-3:]` and read the whole
event log.  That is wrong in both directions at once: a decision older than the
last three disappears, and the "recent" half has no bound at all.

The shape below is borrowed from Lumine2's SASH (Sliding-And-Sawtooth Hybrid)
context management, which solves the same problem for a real-time game agent:
an upper window of the last N *episodes* (steps where the model stopped to
think) above a sawtooth window of recent *frames*, reset whenever a new episode
is promoted.  In AEP a checkpoint is the episode and the events after it are
the frames.

The one place this cannot copy SASH literally: the ledger is append-only, so
"resetting" means the router stops *re-presenting* already-summarised events,
not that they are deleted.
"""
from __future__ import annotations

import unittest

from agent_evolution_protocol.route_state import memory_windows


def checkpoint(task: str = "T-1", at: str = "") -> dict:
    return {"kind": "CHECKPOINT_WRITTEN", "task_id": task, "at": at,
            "executor_id": "codex", "checkpoint": {"goal": "x"}}


def action(task: str = "T-1", index: int = 0) -> dict:
    return {"kind": "ACTION", "task_id": task, "index": index}


class EmptyAndDegenerateTests(unittest.TestCase):
    def test_an_empty_ledger_is_two_empty_windows(self):
        windows = memory_windows([])
        self.assertEqual(windows["upper"], [])
        self.assertEqual(windows["lower"], [])
        self.assertEqual(windows["promoted"], 0)
        self.assertEqual(windows["compressed"], 0)
        self.assertFalse(windows["should_promote"])

    def test_no_checkpoint_yet_means_the_whole_tail_is_the_lower_window(self):
        events = [action(index=i) for i in range(5)]
        windows = memory_windows(events)
        self.assertEqual(windows["promoted"], 0)
        self.assertEqual(len(windows["lower"]), 5)
        self.assertEqual(windows["frames_since_promotion"], 5)
        self.assertEqual(windows["compressed"], 0)

    def test_zero_frames_disables_the_lower_window_without_hiding_the_count(self):
        events = [action(index=i) for i in range(5)]
        windows = memory_windows(events, frames=0)
        self.assertEqual(windows["lower"], [])
        self.assertEqual(windows["frames_since_promotion"], 5)


class PromotionTests(unittest.TestCase):
    def test_a_checkpoint_resets_the_lower_window(self):
        events = [action(index=i) for i in range(5)] + [checkpoint()] + \
                 [action(index=100 + i) for i in range(3)]
        windows = memory_windows(events)
        self.assertEqual(windows["promoted"], 1)
        self.assertEqual(len(windows["lower"]), 3)
        self.assertEqual(windows["frames_since_promotion"], 3)
        self.assertEqual(windows["compressed"], 5)

    def test_the_lower_window_only_holds_events_after_the_newest_checkpoint(self):
        events = [action(index=1), checkpoint(at="t1"), action(index=2),
                  checkpoint(at="t2"), action(index=3)]
        windows = memory_windows(events)
        self.assertEqual([event["index"] for event in windows["lower"]], [3])
        self.assertEqual(windows["frames_since_promotion"], 1)

    def test_compressed_never_counts_checkpoints_themselves(self):
        events = [checkpoint(at="t1"), action(index=1), checkpoint(at="t2"), action(index=2)]
        windows = memory_windows(events)
        self.assertEqual(windows["compressed"], 1)


class UpperWindowTests(unittest.TestCase):
    def test_the_upper_window_is_capped_and_reports_what_slid_out(self):
        events = [checkpoint(at=f"t{i}") for i in range(20)]
        windows = memory_windows(events, episodes=15)
        self.assertEqual(windows["promoted"], 15)
        self.assertEqual(windows["dropped_from_upper"], 5)
        self.assertEqual(windows["upper"][-1]["at"], "t19")

    def test_sliding_keeps_the_newest_not_the_oldest(self):
        events = [checkpoint(at=f"t{i}") for i in range(20)]
        windows = memory_windows(events, episodes=3)
        self.assertEqual([event["at"] for event in windows["upper"]], ["t17", "t18", "t19"])

    def test_episodes_zero_yields_no_upper_window(self):
        events = [checkpoint(at="t1")]
        windows = memory_windows(events, episodes=0)
        self.assertEqual(windows["upper"], [])
        self.assertEqual(windows["dropped_from_upper"], 1)


class ForcedPromotionTests(unittest.TestCase):
    def test_a_long_run_without_a_checkpoint_asks_for_one(self):
        # SASH forces a thought after 119 action turns so the sawtooth cannot
        # overflow.  The AEP equivalent is "tell the caller to checkpoint".
        events = [checkpoint()] + [action(index=i) for i in range(120)]
        windows = memory_windows(events, force_after=120)
        self.assertTrue(windows["should_promote"])
        self.assertEqual(windows["frames_since_promotion"], 120)

    def test_one_short_of_the_threshold_does_not(self):
        events = [checkpoint()] + [action(index=i) for i in range(119)]
        windows = memory_windows(events, force_after=120)
        self.assertFalse(windows["should_promote"])

    def test_zero_disables_the_forced_promotion(self):
        events = [checkpoint()] + [action(index=i) for i in range(500)]
        windows = memory_windows(events, force_after=0)
        self.assertFalse(windows["should_promote"])

    def test_the_lower_window_can_be_shorter_than_the_promotion_counter(self):
        # The window is a display budget; the counter is the fact that decides
        # whether to checkpoint.  Confusing them would hide a full sawtooth.
        events = [checkpoint()] + [action(index=i) for i in range(300)]
        windows = memory_windows(events, frames=120, force_after=120)
        self.assertEqual(len(windows["lower"]), 120)
        self.assertEqual(windows["frames_since_promotion"], 300)
        self.assertTrue(windows["should_promote"])


class TaskScopingTests(unittest.TestCase):
    def test_another_tasks_checkpoint_is_not_promoted(self):
        events = [checkpoint(task="T-1", at="a"), checkpoint(task="T-2", at="b"),
                  action(task="T-1", index=1)]
        windows = memory_windows(events, task="T-1")
        self.assertEqual(windows["promoted"], 1)
        self.assertEqual(windows["upper"][0]["at"], "a")

    def test_another_tasks_checkpoint_does_not_reset_the_lower_window(self):
        events = [checkpoint(task="T-1", at="a"), action(task="T-1", index=1),
                  checkpoint(task="T-2", at="b"), action(task="T-1", index=2)]
        windows = memory_windows(events, task="T-1")
        # The newest T-1 checkpoint is the first one, so both actions stay in view.
        self.assertEqual(len(windows["lower"]), 3)


class PurityTests(unittest.TestCase):
    def test_the_input_list_is_not_modified(self):
        events = [checkpoint(), action(index=1)]
        before = [dict(event) for event in events]
        memory_windows(events)
        self.assertEqual(events, before)

    def test_the_budget_is_reported_so_a_caller_can_explain_a_truncation(self):
        windows = memory_windows([], episodes=7, frames=9, force_after=11)
        self.assertEqual(windows["budget"],
                         {"episodes": 7, "frames": 9, "force_after": 11})


if __name__ == "__main__":
    unittest.main()
