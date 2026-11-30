"""A quota reset is a schedule, not a reason to guess.

Only fresh evidence that says EXHAUSTED and names a future reset may hold a
wake.  Every other shape -- available, low, stale, unknown, a missing or passed
reset -- must leave the caller's normal dispatch decision alone.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from agent_evolution_protocol import cli
from agent_evolution_protocol.coalition import capacity
from agent_evolution_protocol.coordination import wake_defer


def _record(root, *, state="EXHAUSTED", resets_at=None, ttl_minutes=60, now=None):
    return capacity.record(
        root, agent="qoder", vendor="qoder", state=state,
        source="smoke-test", evidence=["capacity/status: exhausted"],
        resets_at=resets_at, ttl_minutes=ttl_minutes, now=now)


class CapacityHintTests(unittest.TestCase):
    def test_fresh_exhausted_evidence_with_future_reset_is_a_hint(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = datetime.now(timezone.utc)
            resets = now + timedelta(hours=3)
            _record(root, resets_at=resets, now=now)
            hint = wake_defer.for_capacity(root, "qoder", now=now)
            self.assertEqual(hint["reason"], "CAPACITY_EXHAUSTED")
            self.assertEqual(hint["agent"], "qoder")
            self.assertEqual(hint["defer_until"], resets.isoformat(timespec="milliseconds"))

    def test_passed_or_missing_reset_is_not_a_hint(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = datetime.now(timezone.utc)
            _record(root, resets_at=now - timedelta(minutes=5), now=now)
            self.assertIsNone(wake_defer.for_capacity(root, "qoder", now=now))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = datetime.now(timezone.utc)
            _record(root, resets_at=None, now=now)
            self.assertIsNone(wake_defer.for_capacity(root, "qoder", now=now))

    def test_runnable_and_stale_records_are_not_hints(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = datetime.now(timezone.utc)
            _record(root, state="LOW", resets_at=now + timedelta(hours=1), now=now)
            self.assertIsNone(wake_defer.for_capacity(root, "qoder", now=now))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = datetime.now(timezone.utc)
            _record(root, resets_at=now + timedelta(hours=1), ttl_minutes=1, now=now)
            later = now + timedelta(minutes=5)
            self.assertIsNone(wake_defer.for_capacity(root, "qoder", now=later))

    def test_no_evidence_is_not_a_hint(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(wake_defer.for_capacity(Path(folder), "qoder"))


class CoordWakeHintTests(unittest.TestCase):
    def _wake(self, root, **extra):
        payload = dict(
            coord_root=root, sender="codex", to="qoder", task="T-" + uuid4().hex[:8],
            reason="defer test", budget="bounded", entrypoint="",
            requires_user_auth=False, dry_run=True, allow_new_session=False,
            claim_timeout_seconds=600)
        payload.update(extra)
        cli.coord_wake(cli.argparse.Namespace(**payload))
        files = [path for path in (Path(root) / "wake_queue").glob("*.json")
                 if json.loads(path.read_text(encoding="utf-8"))["task"] == payload["task"].upper()]
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding="utf-8"))

    def test_exhaustion_hint_is_stamped_by_default(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = datetime.now(timezone.utc)
            resets = now + timedelta(hours=2)
            _record(root, resets_at=resets, now=now)
            event = self._wake(root)
            self.assertEqual(event["defer_until"], resets.isoformat(timespec="milliseconds"))
            self.assertEqual(event["defer_reason"], "CAPACITY_EXHAUSTED")

    def test_opt_out_and_explicit_until(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            now = datetime.now(timezone.utc)
            _record(root, resets_at=now + timedelta(hours=2), now=now)
            event = self._wake(root, defer_on_exhaustion=False)
            self.assertNotIn("defer_until", event)
            event = self._wake(root, defer_until="2099-01-01T00:00:00+00:00")
            self.assertEqual(event["defer_until"], "2099-01-01T00:00:00+00:00")
            self.assertEqual(event["defer_reason"], "explicit")

    def test_bad_explicit_until_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(cli.ProtocolError):
                self._wake(Path(folder), defer_until="soon-ish")
            self.assertFalse(list((Path(folder) / "wake_queue").glob("*.json")))


if __name__ == "__main__":
    unittest.main()
