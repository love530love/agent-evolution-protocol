"""Acceptance gate for the autonomous coordinator decision layer.

These tests pin the boundaries that make an unattended "duty officer" safe:
read-only by default, no fabricated ACK, at most one dispatch, no retry after a
possible send, stale seats retained but not dispatchable, and a loop verdict
that comes from recomputed evidence rather than from a write receipt.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agent_evolution_protocol.coordination import autonomous_coordinator as ac

REPO = Path(__file__).resolve().parents[1]


def _snapshot(*, online: int = 0, stale: int = 0, deposited: int = 0,
              ack: int = 0, unavailable=None, verdicts=None, closure=None):
    by_state = {}
    if deposited:
        by_state["DEPOSITED"] = deposited
    if ack:
        by_state["AGENT_ACK"] = ack
    return {"schema": ac.SCHEMA, "at": "2026-12-01T00:00:00+00:00",
            "stage": "sense",
            "presence": {"online": online, "stale": stale, "offline": 0},
            "orders": {"by_state": by_state, "total": sum(by_state.values())},
            "unattended_counts": {}, "next_due_at": "",
            "loop_verdicts": verdicts or [], "closure": closure,
            "unavailable": unavailable or {}}


class SenseTests(unittest.TestCase):
    def test_empty_root_sense_writes_nothing_and_records_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = list(root.rglob("*"))
            snap = ac.sense(root)
            self.assertEqual(list(root.rglob("*")), before)
        self.assertEqual(snap["presence"]["online"], 0)
        self.assertEqual(snap["orders"]["total"], 0)
        self.assertIsInstance(snap["unavailable"], dict)

    def test_delegation_events_are_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "delegation" / "inbox"
            inbox.mkdir(parents=True)
            for n in range(6):
                (inbox / f"D{n}.json").write_text(
                    json.dumps({"id": f"D{n}", "from": "a", "to": "b"}),
                    encoding="utf-8")
            events = ac._delegation_events(root, limit=3)
        self.assertEqual([e["event_id"] for e in events], ["D3", "D4", "D5"])


class JudgeTests(unittest.TestCase):
    def test_no_fresh_presence_holds_even_with_work(self):
        verdict = ac.judge(_snapshot(stale=20, deposited=3))
        self.assertEqual(verdict["status"], "HOLD")
        self.assertIn("NO_FRESH_PRESENCE", verdict["blockers"])
        self.assertNotIn("NO_DEPOSITED_ORDER", verdict["blockers"])
        self.assertEqual(verdict["progress"]["stale_seats_retained"], 20)

    def test_stale_is_retained_not_offline(self):
        verdict = ac.judge(_snapshot(stale=9))
        self.assertNotIn("OFFLINE", " ".join(verdict["blockers"]))
        self.assertIn("retained, not offline", verdict["note"])

    def test_ready_requires_fresh_presence_and_order(self):
        verdict = ac.judge(_snapshot(online=2, deposited=1))
        self.assertEqual(verdict["status"], "READY")
        self.assertEqual(verdict["blockers"], [])

    def test_no_anchor_ready_agent_blocks_dispatch(self):
        snap = _snapshot(online=2, deposited=1)
        snap["session_readiness"] = {"ready": [], "blocked_agents": 5}
        verdict = ac.judge(snap)
        self.assertEqual(verdict["status"], "HOLD")
        self.assertIn("NO_ANCHOR_READY_AGENT", verdict["blockers"])
        self.assertEqual(ac.decide(verdict, apply=True)["action"], "hold")

    def test_anchor_ready_agent_allows_dispatch(self):
        snap = _snapshot(online=2, deposited=1)
        snap["session_readiness"] = {"ready": ["qoder"], "blocked_agents": 4}
        verdict = ac.judge(snap)
        self.assertEqual(verdict["status"], "READY")
        self.assertNotIn("NO_ANCHOR_READY_AGENT", verdict["blockers"])

    def test_unverified_loop_blocks_dispatch(self):
        verdict = ac.judge(_snapshot(
            online=2, deposited=1,
            verdicts=[{"event_id": "D1", "verdict": ac.loop_verdict.NOT_VERIFIED,
                       "reasons": ["RECEIPT_NOT_ACK"]}]))
        self.assertEqual(verdict["status"], "HOLD")
        self.assertIn("UNVERIFIED_HANDOFF_LOOP", verdict["blockers"])

    def test_unavailable_source_blocks_dispatch(self):
        verdict = ac.judge(_snapshot(
            online=2, deposited=1,
            unavailable={"closure_audit": "OSError: missing"}))
        self.assertEqual(verdict["status"], "HOLD")
        self.assertIn("CLOSURE_AUDIT_UNAVAILABLE", verdict["blockers"])


class DecideTests(unittest.TestCase):
    def test_dry_run_never_dispatches(self):
        decision = ac.decide(ac.judge(_snapshot(online=2, deposited=1)), apply=False)
        self.assertEqual(decision["action"], "report_only")
        self.assertEqual(decision["dispatch_callable"], "")
        self.assertFalse(decision["will_write"])

    def test_hold_decision_never_dispatches(self):
        decision = ac.decide(ac.judge(_snapshot(stale=20, deposited=1)), apply=True)
        self.assertEqual(decision["action"], "hold")
        self.assertFalse(decision["will_write"])
        self.assertTrue(any(r.startswith("BLOCKED:") for r in decision["reasons"]))

    def test_ready_apply_selects_existing_single_path(self):
        decision = ac.decide(ac.judge(_snapshot(online=1, deposited=1)), apply=True)
        self.assertEqual(decision["action"], "dispatch_once")
        self.assertEqual(decision["dispatch_callable"], "coordinator_tick.tick")


class CycleTests(unittest.TestCase):
    def _no_dispatch(self):
        return mock.patch.object(ac.coordinator_tick, "tick")

    def test_default_cycle_is_read_only_even_with_ready_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(ac, "sense", return_value=_snapshot(
                    online=1, deposited=1)), self._no_dispatch() as dispatch:
                report = ac.cycle(root)
            self.assertEqual(list(root.rglob("*")), [])
            dispatch.assert_not_called()
        self.assertEqual(report["decide"]["action"], "report_only")
        self.assertEqual(report["act"]["status"], "skipped")

    def test_calls_existing_dispatch_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(ac, "sense", return_value=_snapshot(
                    online=1, deposited=1)), self._no_dispatch() as dispatch:
                dispatch.return_value = {"dispatch_path": "commander_tick",
                                         "writes_performed": 2, "stages": []}
                report = ac.cycle(Path(tmp), apply=True)
            dispatch.assert_called_once()
            self.assertEqual(dispatch.call_args.kwargs["apply"], True)
        self.assertEqual(report["act"]["status"], "ok")
        self.assertEqual(report["act"]["dispatch_path"], "commander_tick")
        self.assertEqual(report["loop"]["writes_performed"], 2)

    def test_failed_dispatch_is_not_retried_in_same_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(ac, "sense", return_value=_snapshot(
                    online=1, deposited=1)), self._no_dispatch() as dispatch:
                dispatch.side_effect = RuntimeError("state missing")
                report = ac.cycle(Path(tmp), apply=True)
            dispatch.assert_called_once()
        self.assertEqual(report["act"]["status"], "failed")
        self.assertEqual(report["loop"]["reason"], "DISPATCH_FAILED_NO_RETRY")

    def test_loop_completion_requires_recomputed_closure(self):
        with tempfile.TemporaryDirectory() as tmp:
            ready = _snapshot(online=1, deposited=1)
            closed = {**ready, "closure": {"all_closed": True, "layers_closed": []}}
            with mock.patch.object(ac, "sense", side_effect=[ready, closed]), \
                 self._no_dispatch() as dispatch:
                dispatch.return_value = {"dispatch_path": "commander_tick",
                                         "writes_performed": 1, "stages": []}
                report = ac.cycle(Path(tmp), apply=True)
        self.assertEqual(report["loop"]["verdict"], "COMPLETE")
        self.assertEqual(report["loop"]["reason"], "CLOSURE_ALL_CLOSED")

    def test_serve_is_bounded_and_stops_on_failed_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(ac, "sense", return_value=_snapshot(
                    online=1, deposited=1)), self._no_dispatch() as dispatch:
                dispatch.return_value = {"dispatch_path": "commander_tick",
                                         "writes_performed": 1, "stages": []}
                report = ac.serve(Path(tmp), apply=True, max_ticks=3,
                                  interval=0, sleep_fn=lambda _s: None)
            self.assertEqual(report["ticks"], 3)
            self.assertEqual(report["stopped"], "MAX_TICKS")
            self.assertEqual(dispatch.call_count, 3)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(ac, "sense", return_value=_snapshot(
                    online=1, deposited=1)), self._no_dispatch() as dispatch:
                dispatch.side_effect = RuntimeError("possible send")
                report = ac.serve(Path(tmp), apply=True, max_ticks=5,
                                  interval=0, sleep_fn=lambda _s: None)
            self.assertEqual(report["ticks"], 1)
            self.assertEqual(report["stopped"], "DISPATCH_FAILED_NO_RETRY")

    def test_no_ack_is_minted_by_this_module(self):
        """A pass may only write through the existing dispatch path.

        ``AGENT_ACK`` appears in this module only as a *count* read from an
        existing order, never as a value this module writes.  The meaningful
        assertion is that a mocked dispatcher leaves no files behind and the
        loop never claims completion without a recomputed closure.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ready = _snapshot(online=1, deposited=1)
            with mock.patch.object(ac, "sense", return_value=ready), \
                 self._no_dispatch() as dispatch:
                dispatch.return_value = {"dispatch_path": "commander_tick",
                                         "writes_performed": 1, "stages": []}
                report = ac.cycle(root, apply=True)
            self.assertEqual(list(root.rglob("*")), [])
        self.assertEqual(report["loop"]["verdict"], "NOT_COMPLETE")
        self.assertNotIn("AGENT_ACK", json.dumps(report["act"]))


if __name__ == "__main__":
    unittest.main()
