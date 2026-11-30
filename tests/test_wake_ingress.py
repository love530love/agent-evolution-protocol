import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import wake_ingress


class WakeIngressTests(unittest.TestCase):
    def _event(self, root: Path, event_id="20261029T000000000000Z-a1b2c3d4"):
        queue = root / "wake_queue"
        queue.mkdir(parents=True)
        event = {
            "id": event_id, "type": "wake_request", "sender": "codex",
            "to": "qoder", "task": "FLAGGEMS-STATUS", "reason": "query",
            "deliver_text": "query battle status", "dry_run": False,
            "requires_user_auth": False, "allow_new_session": False,
        }
        (queue / f"{event_id}.json").write_text(json.dumps(event), encoding="utf-8")
        return event

    def test_preview_is_side_effect_free(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            result = wake_ingress.dispatch_wake(root, event["id"])
            self.assertFalse(result["dispatch_attempted"])
            self.assertTrue((root / "wake_queue" / f"{event['id']}.json").exists())
            self.assertFalse(list((root / "commander").glob("**/*.json")))

    def test_apply_only_creates_one_order_and_dry_run_never_dispatches(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            event["dry_run"] = True
            (root / "wake_queue" / f"{event['id']}.json").write_text(json.dumps(event), encoding="utf-8")
            result = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual("DRY_RUN", result["state"])
            self.assertFalse(list((root / "commander").glob("**/*.json")))
            result2 = wake_ingress.dispatch_wake(root, event["id"])
            self.assertEqual(result, result2)

    def test_apply_is_scoped_and_duplicate_apply_does_not_send_again(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            def fake_dispatch(workspace, *, order):
                return cli.commander._record_attempt(workspace, order, state="MESSAGE_VISIBLE",
                                                     receipt={"task_delivered": True})
            with patch.object(cli.commander, "dispatch", fake_dispatch):
                first = wake_ingress.dispatch_wake(root, event["id"], apply=True)
                self.assertTrue(first["task_delivered"])
                second = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual(first["order_id"], second["order_id"])
            self.assertEqual(1, len(list((root / "commander" / "inbox").glob("*.json"))))
            self.assertEqual("MESSAGE_VISIBLE", second["state"])

    def test_expired_legacy_wake_refuses_dispatch(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            event["at"] = "2020-01-01T00:00:00+00:00"
            (root / "wake_queue" / f"{event['id']}.json").write_text(json.dumps(event), encoding="utf-8")
            with patch.object(cli.commander, "dispatch",
                              side_effect=AssertionError("expired wake must not dispatch")):
                preview = wake_ingress.dispatch_wake(root, event["id"])
                self.assertTrue(preview["expired"])
                self.assertTrue(preview["expiry_assumed"])
                result = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual("EXPIRED_BEFORE_CONSUMPTION", result["state"])
            self.assertFalse(result["dispatch_attempted"])
            self.assertTrue((root / "wake_queue" / f"{event['id']}.json").exists())
            self.assertFalse(list((root / "commander").glob("**/*.json")))

    def test_deferred_wake_is_held_in_queue_not_dispatched(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            event["defer_until"] = "2099-01-01T00:00:00+00:00"
            (root / "wake_queue" / f"{event['id']}.json").write_text(json.dumps(event), encoding="utf-8")
            with patch.object(cli.commander, "dispatch",
                              side_effect=AssertionError("deferred wake must not dispatch")):
                preview = wake_ingress.dispatch_wake(root, event["id"])
                self.assertTrue(preview["deferred"])
                self.assertFalse(preview["defer_until_invalid"])
                result = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual("DEFERRED_UNTIL_RESET", result["state"])
            self.assertFalse(result["dispatch_attempted"])
            self.assertTrue((root / "wake_queue" / f"{event['id']}.json").exists())
            self.assertFalse(list((root / "commander").glob("**/*.json")))

    def test_invalid_defer_holds_instead_of_dispatching(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            event["defer_until"] = "after the quota resets"
            (root / "wake_queue" / f"{event['id']}.json").write_text(json.dumps(event), encoding="utf-8")
            with patch.object(cli.commander, "dispatch",
                              side_effect=AssertionError("invalid defer must not dispatch")):
                preview = wake_ingress.dispatch_wake(root, event["id"])
                self.assertTrue(preview["defer_until_invalid"])
                result = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual("DEFER_UNTIL_INVALID", result["state"])
            self.assertFalse(result["dispatch_attempted"])
            self.assertFalse(list((root / "commander").glob("**/*.json")))

    def test_passed_defer_no_longer_holds(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            event["defer_until"] = "2020-01-01T00:00:00+00:00"
            (root / "wake_queue" / f"{event['id']}.json").write_text(json.dumps(event), encoding="utf-8")

            def fake_dispatch(workspace, *, order):
                return cli.commander._record_attempt(workspace, order, state="MESSAGE_VISIBLE",
                                                     receipt={"task_delivered": True})
            with patch.object(cli.commander, "dispatch", fake_dispatch):
                result = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual("MESSAGE_VISIBLE", result["state"])
            self.assertTrue(result["dispatch_attempted"])

    def test_expired_wake_wins_over_future_defer(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            event["at"] = "2020-01-01T00:00:00+00:00"
            event["defer_until"] = "2099-01-01T00:00:00+00:00"
            (root / "wake_queue" / f"{event['id']}.json").write_text(json.dumps(event), encoding="utf-8")
            result = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual("EXPIRED_BEFORE_CONSUMPTION", result["state"])
            self.assertFalse(result["dispatch_attempted"])

    def test_declared_future_expiry_overrides_old_stamp(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            event["at"] = "2020-01-01T00:00:00+00:00"
            event["expires_at"] = "2099-01-01T00:00:00+00:00"
            (root / "wake_queue" / f"{event['id']}.json").write_text(json.dumps(event), encoding="utf-8")
            preview = wake_ingress.dispatch_wake(root, event["id"])
            self.assertFalse(preview["expired"])
            self.assertFalse(preview["expiry_assumed"])

    def test_cancel_and_apply_share_root_lifecycle(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            event = self._event(root)
            cancelled = wake_ingress.cancel(root, event["id"], actor="codex", reason="superseded")
            self.assertEqual("CANCELLED_BEFORE_CONSUMPTION", cancelled["state"])
            replay = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual("CANCELLED_BEFORE_CONSUMPTION", replay["state"])
            self.assertFalse(replay["dispatch_attempted"])


if __name__ == "__main__":
    unittest.main()
