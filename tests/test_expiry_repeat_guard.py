"""An expired order is a closed book, not a per-tick chore.

Found while auditing what a dispatch-mode guardian would do to the
``D:\\ShortDramas`` root: ``tick`` re-runs the expiry branch on every order that
is past ``expires_at`` and not in the skip set, and that set does not include
``FAILED``.  An order already marked ``FAILED``/``EXPIRED`` therefore got a fresh
identical attempt row appended every tick -- and ``_record_attempt`` writes both
``commander/state/<id>.json`` and ``commander/inbox/<id>.json`` -- so 56 long-dead
orders turned into ~112 file rewrites per minute, forever, with ``attempts``
uncapped (the worst existing order carried 1,026 rows / 167,695 bytes).
"""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_evolution_protocol.coordination import commander, commander_base

PAST = "2020-01-01T00:00:00+00:00"


def _order(coord, **overrides):
    order = commander.submit_order(Path(coord), target="qoder", task="AEP-EXPIRY-GUARD",
                                  text="do the thing", sender="kernel")
    path = Path(coord) / "commander" / "inbox" / f"{order['id']}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["expires_at"] = PAST
    payload.update(overrides)
    _write(coord, order["id"], payload)
    return order["id"]


def _write(coord, order_id, payload):
    for folder in ("inbox", "state"):
        p = Path(coord) / "commander" / folder / f"{order_id}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def _read(coord, order_id):
    return json.loads((Path(coord) / "commander" / "inbox" / f"{order_id}.json")
                      .read_text(encoding="utf-8"))


def _signature(coord, order_id):
    return {folder: (Path(coord) / "commander" / folder / f"{order_id}.json").stat()
            for folder in ("inbox", "state")}


class ExpiredOrdersAreNotRewrittenTests(unittest.TestCase):
    def setUp(self):
        self._temp = TemporaryDirectory()
        self.coord = str(Path(self._temp.name) / "coordination")
        self.addCleanup(self._temp.cleanup)

    def test_a_tick_does_not_rewrite_an_order_already_marked_expired(self):
        order_id = _order(self.coord, state="FAILED", attempts=[
            {"at": PAST, "state": "FAILED", "transport": "", "receipt": {}, "note": "EXPIRED"}])
        before = _signature(self.coord, order_id)
        for _ in range(3):
            commander.tick(self.coord, perceive_first=False)
        after = _read(self.coord, order_id)
        self.assertEqual(len(after["attempts"]), 1)
        self.assertEqual(after["state"], "FAILED")
        for folder in ("inbox", "state"):
            self.assertEqual((Path(self.coord) / "commander" / folder / f"{order_id}.json")
                             .read_bytes(), (Path(self.coord) / "commander" / folder
                                             / f"{order_id}.json").read_bytes())
            self.assertEqual(before[folder].st_mtime_ns,
                             (Path(self.coord) / "commander" / folder
                              / f"{order_id}.json").stat().st_mtime_ns)

    def test_the_first_pass_still_records_the_expiry_once(self):
        order_id = _order(self.coord, state="DEFERRED", attempts=[
            {"at": PAST, "state": "DEFERRED", "transport": "", "receipt": {},
             "note": "NO_WINDOW: client is not open and launch not authorised"}])
        commander.tick(self.coord, perceive_first=False)
        after = _read(self.coord, order_id)
        self.assertEqual(after["state"], "FAILED")
        self.assertEqual(len(after["attempts"]), 2)
        self.assertEqual(after["attempts"][-1]["note"], "EXPIRED")
        commander.tick(self.coord, perceive_first=False)
        self.assertEqual(len(_read(self.coord, order_id)["attempts"]), 2)


class RepeatedAttemptCapTests(unittest.TestCase):
    """The tick guard is one path; the append itself must also stop growing."""

    def setUp(self):
        self._temp = TemporaryDirectory()
        self.coord = str(Path(self._temp.name) / "coordination")
        self.addCleanup(self._temp.cleanup)

    def test_identical_terminal_notes_stop_appending_at_the_cap(self):
        order_id = _order(self.coord, state="CEASED", attempts=[])
        order = _read(self.coord, order_id)
        for _ in range(commander_base.REPEAT_ATTEMPT_CAP + 4):
            commander_base._record_attempt(Path(self.coord), order, state="CEASED",
                                           note="ceasefire after 3 failed attempts")
        stored = _read(self.coord, order_id)
        self.assertEqual(len(stored["attempts"]), commander_base.REPEAT_ATTEMPT_CAP)

    def test_a_real_state_change_still_records(self):
        order_id = _order(self.coord, state="FAILED", attempts=[])
        order = _read(self.coord, order_id)
        for _ in range(commander_base.REPEAT_ATTEMPT_CAP + 2):
            commander_base._record_attempt(Path(self.coord), order, state="FAILED",
                                           note="EXPIRED")
        self.assertEqual(len(_read(self.coord, order_id)["attempts"]),
                         commander_base.REPEAT_ATTEMPT_CAP)
        commander_base._record_attempt(Path(self.coord), _read(self.coord, order_id),
                                       state="DEPOSITED", note="manual re-drive")
        stored = _read(self.coord, order_id)
        self.assertEqual(len(stored["attempts"]), commander_base.REPEAT_ATTEMPT_CAP + 1)
        self.assertEqual(stored["attempts"][-1]["state"], "DEPOSITED")


class DeferredRowsAreNeverCappedTests(unittest.TestCase):
    """``attempts`` is also a counter: ``_deferred_count`` bounds AUTO_RESUME_LIMIT."""

    def setUp(self):
        self._temp = TemporaryDirectory()
        self.coord = str(Path(self._temp.name) / "coordination")
        self.addCleanup(self._temp.cleanup)

    def test_repeated_deferrals_keep_counting_past_the_cap(self):
        order_id = _order(self.coord, state="DEFERRED", attempts=[])
        order = _read(self.coord, order_id)
        rows = commander_base.AUTO_RESUME_LIMIT
        for _ in range(rows):
            commander_base._record_attempt(Path(self.coord), order, state="DEFERRED",
                                           receipt={"status": "AGENT_BUSY",
                                                    "task_delivered": False})
        stored = _read(self.coord, order_id)
        self.assertEqual(len(stored["attempts"]), rows)
        self.assertEqual(commander_base._deferred_count(stored), rows)
        self.assertFalse(commander_base._auto_resume_due(stored))


if __name__ == "__main__":
    unittest.main()
