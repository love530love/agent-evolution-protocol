"""Tests for the dispatch-depth budget.

The guard has to work in two situations that look nothing alike: a subprocess
AEP spawned itself (which inherits ``AEP_DISPATCH_DEPTH``) and a GUI chat
session (which inherits nothing).  The second is the one that matters, and it is
the reason the ledger is consulted rather than the environment alone.
"""
import json
import os
from pathlib import Path
import tempfile
import unittest

from agent_evolution_protocol.coordination import commander_base, dispatch_depth


def _order(root: Path, *, order_id: str, target: str, sender: str = "human",
           state: str = "MESSAGE_VISIBLE", depth=None, task: str = "T") -> Path:
    """Write an order straight to the inbox, bypassing ``submit_order``.

    Bypassing is the point: these tests describe what the ledger already
    contains, including orders written by an older build that had no depth.
    """
    folder = Path(root) / "commander" / "inbox"
    folder.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": order_id, "target": target, "sender": sender, "task": task,
        "state": state, "text": "x",
    }
    if depth is not None:
        payload["dispatch_depth"] = depth
    path = folder / f"{order_id}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class ParsingTests(unittest.TestCase):
    def test_absent_and_empty_mean_zero(self):
        self.assertEqual(dispatch_depth.env_depth({}), 0)
        self.assertEqual(dispatch_depth.env_depth({dispatch_depth.ENV_DEPTH: ""}), 0)
        self.assertEqual(dispatch_depth.env_depth({dispatch_depth.ENV_DEPTH: "   "}), 0)

    def test_a_numeric_string_is_an_integer(self):
        self.assertEqual(dispatch_depth.env_depth({dispatch_depth.ENV_DEPTH: " 3 "}), 3)

    def test_a_boolean_is_not_an_integer(self):
        # ``True`` is an ``int`` in Python; treating it as depth 1 would let a
        # flag turn into a budget.
        with self.assertRaises(ValueError):
            dispatch_depth.env_depth({dispatch_depth.ENV_DEPTH: True})

    def test_negative_and_garbage_are_refused(self):
        with self.assertRaises(ValueError):
            dispatch_depth.env_depth({dispatch_depth.ENV_DEPTH: "-1"})
        with self.assertRaises(ValueError):
            dispatch_depth.env_depth({dispatch_depth.ENV_DEPTH: "deep"})


class LimitTests(unittest.TestCase):
    def test_default_is_two_hops(self):
        self.assertEqual(dispatch_depth.limit({}), dispatch_depth.DEFAULT_LIMIT)
        self.assertEqual(dispatch_depth.DEFAULT_LIMIT, 2)

    def test_override_is_honoured(self):
        self.assertEqual(dispatch_depth.limit({dispatch_depth.ENV_LIMIT: "4"}), 4)

    def test_override_is_clamped(self):
        # "Raise it until it fits" must not become "there is no limit".
        self.assertEqual(dispatch_depth.limit({dispatch_depth.ENV_LIMIT: "999"}),
                         dispatch_depth.MAX_LIMIT)

    def test_zero_is_a_real_setting(self):
        # 0 means nobody may dispatch.  It must not be confused with "unset".
        self.assertEqual(dispatch_depth.limit({dispatch_depth.ENV_LIMIT: "0"}), 0)


class LedgerDepthTests(unittest.TestCase):
    def test_no_root_means_no_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = dispatch_depth.ledger_depth(tmp, "alice")
        self.assertEqual(result["depth"], 0)
        self.assertEqual(result["orders"], [])

    def test_orders_for_other_targets_do_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="o1", target="bob", depth=3)
            self.assertEqual(dispatch_depth.ledger_depth(tmp, "alice")["depth"], 0)

    def test_the_deepest_working_order_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="o1", target="alice", depth=1)
            _order(tmp, order_id="o2", target="alice", depth=2)
            _order(tmp, order_id="o3", target="alice", depth=1)
            self.assertEqual(dispatch_depth.ledger_depth(tmp, "alice")["depth"], 2)

    def test_terminal_orders_stop_counting(self):
        # Once the work is acknowledged the agent is no longer mid-chain; a
        # permanent penalty would make the budget a one-way ratchet.
        with tempfile.TemporaryDirectory() as tmp:
            for state in ("AGENT_ACK", "CEASED", "FAILED", "RETIRED"):
                _order(tmp, order_id=f"o-{state}", target="alice", state=state, depth=4)
            self.assertEqual(dispatch_depth.ledger_depth(tmp, "alice")["depth"], 0)

    def test_an_order_without_a_recorded_depth_still_counts_as_one_hop(self):
        # Written by a build that predates this field.  It is still proof that
        # alice was dispatched to, so it must not read as "depth 0, free to go".
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="old", target="alice")
            self.assertEqual(dispatch_depth.ledger_depth(tmp, "alice")["depth"], 1)

    def test_a_corrupt_order_is_skipped_not_fatal(self):
        # This runs on the dispatch path; a bad file must not become an outage.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "commander" / "inbox"
            folder.mkdir(parents=True)
            (folder / "broken.json").write_text("{not json", encoding="utf-8")
            _order(tmp, order_id="good", target="alice", depth=1)
            self.assertEqual(dispatch_depth.ledger_depth(tmp, "alice")["depth"], 1)

    def test_evidence_names_the_order_that_established_the_depth(self):
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="from-bob", target="alice", sender="bob", depth=1)
            result = dispatch_depth.ledger_depth(tmp, "alice")
        self.assertEqual(result["orders"][0]["order_id"], "from-bob")
        self.assertEqual(result["orders"][0]["sender"], "bob")


class ResolveTests(unittest.TestCase):
    def test_the_higher_source_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="o1", target="alice", depth=2)
            resolved = dispatch_depth.resolve_depth(tmp, "alice",
                                                     {dispatch_depth.ENV_DEPTH: "1"})
        self.assertEqual(resolved["depth"], 2)
        self.assertEqual(resolved["environment"], 1)
        self.assertEqual(resolved["ledger"], 2)
        self.assertEqual(resolved["sources"], ["ledger"])

    def test_environment_alone_is_enough(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolved = dispatch_depth.resolve_depth(tmp, "alice",
                                                     {dispatch_depth.ENV_DEPTH: "2"})
        self.assertEqual(resolved["depth"], 2)
        self.assertEqual(resolved["sources"], ["environment"])

    def test_a_fresh_agent_is_depth_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            resolved = dispatch_depth.resolve_depth(tmp, "alice", {})
        self.assertEqual(resolved["depth"], 0)
        self.assertEqual(resolved["sources"], ["none"])


class CheckTests(unittest.TestCase):
    def test_a_human_may_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            verdict = dispatch_depth.check(tmp, "human", {})
        self.assertTrue(verdict["allowed"])
        self.assertEqual(verdict["depth"], 0)
        self.assertEqual(verdict["next_depth"], 1)

    def test_one_hop_may_dispatch_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="o1", target="alice", depth=1)
            verdict = dispatch_depth.check(tmp, "alice", {})
        self.assertTrue(verdict["allowed"])
        self.assertEqual(verdict["next_depth"], 2)

    def test_the_second_hop_may_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="o1", target="bob", depth=2)
            verdict = dispatch_depth.check(tmp, "bob", {})
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["depth"], 2)
        self.assertEqual(verdict["next_depth"], 3)
        self.assertIn(dispatch_depth.ENV_LIMIT, verdict["reason"])

    def test_raising_the_budget_permits_the_same_hop(self):
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="o1", target="bob", depth=2)
            verdict = dispatch_depth.check(tmp, "bob", {dispatch_depth.ENV_LIMIT: "3"})
        self.assertTrue(verdict["allowed"])

    def test_zero_budget_blocks_everyone_including_a_human(self):
        with tempfile.TemporaryDirectory() as tmp:
            verdict = dispatch_depth.check(tmp, "human", {dispatch_depth.ENV_LIMIT: "0"})
        self.assertFalse(verdict["allowed"])


class SubmitOrderTests(unittest.TestCase):
    """The guard is only real if the write path enforces it."""

    def test_the_recorded_depth_is_the_receivers_depth(self):
        with tempfile.TemporaryDirectory() as tmp:
            order = commander_base.submit_order(
                Path(tmp), target="alice", task="T", text="do the thing",
                sender="human")
        self.assertEqual(order["dispatch_depth"], 1)

    def test_a_second_hop_records_depth_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            commander_base.submit_order(Path(tmp), target="alice", task="T",
                                        text="first", sender="human")
            order = commander_base.submit_order(Path(tmp), target="bob", task="T",
                                                text="second", sender="alice")
        self.assertEqual(order["dispatch_depth"], 2)

    def test_the_third_hop_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            commander_base.submit_order(Path(tmp), target="alice", task="T",
                                        text="first", sender="human")
            commander_base.submit_order(Path(tmp), target="bob", task="T",
                                        text="second", sender="alice")
            with self.assertRaises(dispatch_depth.DispatchDepthExceeded):
                commander_base.submit_order(Path(tmp), target="carol", task="T",
                                            text="third", sender="bob")

    def test_a_refusal_writes_nothing(self):
        # Fail closed on the ledger too: a half-written order would look like a
        # queued instruction to every later reader.
        with tempfile.TemporaryDirectory() as tmp:
            commander_base.submit_order(Path(tmp), target="alice", task="T",
                                        text="first", sender="human")
            commander_base.submit_order(Path(tmp), target="bob", task="T",
                                        text="second", sender="alice")
            before = len(list((Path(tmp) / "commander" / "inbox").glob("*.json")))
            with self.assertRaises(dispatch_depth.DispatchDepthExceeded):
                commander_base.submit_order(Path(tmp), target="carol", task="T",
                                            text="third", sender="bob")
            after = len(list((Path(tmp) / "commander" / "inbox").glob("*.json")))
        self.assertEqual(before, after)

    def test_a_flat_fanout_is_not_a_chain(self):
        # One sender reaching four targets is depth 1 four times, not depth 4.
        # The budget bounds the chain, not the width.
        with tempfile.TemporaryDirectory() as tmp:
            for target in ("alice", "bob", "carol", "dave"):
                order = commander_base.submit_order(
                    Path(tmp), target=target, task="T", text=f"for {target}",
                    sender="human")
                self.assertEqual(order["dispatch_depth"], 1)

    def test_the_environment_is_honoured_by_the_write_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.environ.get(dispatch_depth.ENV_DEPTH)
            os.environ[dispatch_depth.ENV_DEPTH] = "2"
            try:
                with self.assertRaises(dispatch_depth.DispatchDepthExceeded):
                    commander_base.submit_order(Path(tmp), target="alice", task="T",
                                                text="x", sender="human")
            finally:
                if previous is None:
                    os.environ.pop(dispatch_depth.ENV_DEPTH, None)
                else:
                    os.environ[dispatch_depth.ENV_DEPTH] = previous


class CliTests(unittest.TestCase):
    """``coord-dispatch-depth`` is the operator's window into the budget."""

    def _run(self, root, agent, strict=False):
        from argparse import Namespace
        from agent_evolution_protocol import cli
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            cli.coord_dispatch_depth(Namespace(coord_root=Path(root), agent=agent,
                                               strict=strict))
        return json.loads(buffer.getvalue())

    def test_a_fresh_agent_reports_depth_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self._run(tmp, "alice")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["depth"], 0)

    def test_strict_exits_one_when_the_budget_is_spent(self):
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="o1", target="bob", depth=2)
            with self.assertRaises(SystemExit) as caught:
                self._run(tmp, "bob", strict=True)
        self.assertEqual(caught.exception.code, 1)

    def test_the_evidence_names_the_order_that_caused_the_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            _order(tmp, order_id="hop-from-alice", target="bob",
                   sender="alice", depth=2)
            result = self._run(tmp, "bob")
        self.assertEqual(result["evidence"][0]["order_id"], "hop-from-alice")


if __name__ == "__main__":
    unittest.main()
