"""Unread mail rides with desktop dispatches too (coord-send / wake).

Each test names the production change that would make it fail:
- dropping the injection from ``coord-send --dispatch`` or ``wake_ingress``
  (tests 1 and 3)
- letting a raw stamp id / AEP-ACK / task marker from a letter body reach the
  typed text so ``dispatch_gate`` refuses the order at ``one_event_id``
  (tests 2 and 4)
- mutating the mailbox body or the prompt when there is no unread mail
  (tests 1 and 3, second halves)
"""
from __future__ import annotations

import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import dispatch_gate, inbox_gate, wake_ingress

MAIL_OLD = "20261217T010203040506Z-0a1b2c3d"
MAIL_NEW = "20261218T143823341227Z-2f748fd9"
PROFILE = {"agent": "qoder"}


def make_root(base: Path) -> Path:
    root = base / "coordination"
    for folder in ("messages", "acks", "sessions"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    return root


def write_mail(root: Path, agent: str, message_id: str, *, sender="codex",
               topic="OLD-TASK", text="旧信正文") -> None:
    folder = root / "messages" / agent
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{message_id}.json").write_text(json.dumps({
        "id": message_id, "at": "2026-12-18T14:00:00Z", "sender": sender, "to": agent,
        "topic": topic, "kind": "proposal", "text": text,
    }, ensure_ascii=False), encoding="utf-8")


class CoordSendInjectionTests(unittest.TestCase):
    def _send(self, root: Path, *, to="qoder", text="please ack", topic="AEP-TASK-1"):
        args = Namespace(sender="kernel", to=to, text=text, text_file=None,
                         topic=topic, kind="notice", dispatch=True, mailbox_only=False,
                         allow_launch=False, coord_root=str(root))
        with patch.object(cli.commander, "dispatch", return_value={"state": "DEFERRED"}):
            cli.coord_send(args)

    def _stored(self, root: Path) -> dict:
        for path in sorted((root / "messages" / "qoder").glob("*.json"), reverse=True):
            message = json.loads(path.read_text(encoding="utf-8"))
            if "desktop_delivery" in message:
                return message
        raise AssertionError("no dispatched message stored")

    def _order(self, root: Path, stored: dict) -> dict:
        order_id = stored["desktop_delivery"]["order_id"]
        return json.loads((cli.commander._root(root) / "inbox" / f"{order_id}.json")
                          .read_text(encoding="utf-8"))

    def test_unread_letter_is_prepended_to_the_dispatched_order_not_the_mailbox_body(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            write_mail(root, "qoder", MAIL_OLD)
            self._send(root)
            stored = self._stored(root)
            self.assertEqual(stored["text"], "please ack")
            self.assertEqual(stored["desktop_delivery"]["inbox_injected"], [MAIL_OLD])
            order = self._order(root, stored)
            self.assertIn("未读信箱", order["text"])
            self.assertIn("coord-inbox --agent qoder --ack", order["text"])
            self.assertIn("please ack", order["text"])
            # the injected block must not refuse the order at the gate
            verdict = dispatch_gate.check(order, profile=PROFILE)
            self.assertEqual(verdict["verdict"], "send", verdict["detail"])

    def test_hostile_letter_body_cannot_trip_the_dispatch_gate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            write_mail(root, "qoder", MAIL_OLD,
                       text=f"见 {MAIL_NEW} 与 AEP-ACK 和 [AEP:T-9]；还有 EVT-ABCDEF123456")
            self._send(root)
            stored = self._stored(root)
            order = self._order(root, stored)
            self.assertNotIn(MAIL_OLD, order["text"])
            self.assertNotIn(MAIL_NEW, order["text"])
            self.assertNotIn("EVT-ABCDEF123456", order["text"])
            verdict = dispatch_gate.check(order, profile=PROFILE)
            self.assertEqual(verdict["verdict"], "send", verdict["detail"])
            # the mailbox letter itself is untouched
            letter = json.loads((root / "messages" / "qoder" / f"{MAIL_OLD}.json")
                                .read_text(encoding="utf-8"))
            self.assertIn(MAIL_NEW, letter["text"])

    def test_no_other_unread_means_no_block_is_injected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            self._send(root)
            stored = self._stored(root)
            self.assertNotIn("inbox_injected", stored["desktop_delivery"])
            order = self._order(root, stored)
            self.assertNotIn("未读信箱", order["text"])
            self.assertTrue(order["text"].startswith("please ack"))


class WakeInjectionTests(unittest.TestCase):
    def _event(self, root: Path, event_id="20261029T000000000000Z-a1b2c3d4") -> dict:
        queue = root / "wake_queue"
        queue.mkdir(parents=True, exist_ok=True)
        event = {
            "id": event_id, "type": "wake_request", "sender": "codex",
            "to": "qoder", "task": "FLAGGEMS-STATUS", "reason": "query",
            "deliver_text": "query battle status", "dry_run": False,
            "requires_user_auth": False, "allow_new_session": False,
        }
        (queue / f"{event_id}.json").write_text(json.dumps(event), encoding="utf-8")
        return event

    def test_wake_delivery_carries_unread_mail_and_still_passes_the_gate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_mail(root, "qoder", MAIL_OLD,
                       text=f"旧信正文，引用 {MAIL_NEW} 和 AEP-ACK")
            event = self._event(root)

            def fake_dispatch(workspace, *, order):
                return cli.commander._record_attempt(workspace, order, state="MESSAGE_VISIBLE",
                                                     receipt={"task_delivered": True})

            with patch.object(cli.commander, "dispatch", fake_dispatch):
                result = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual(result["inbox_injected"], [MAIL_OLD])
            orders = list((root / "commander" / "inbox").glob("*.json"))
            self.assertEqual(len(orders), 1)
            order = json.loads(orders[0].read_text(encoding="utf-8"))
            self.assertIn("未读信箱", order["text"])
            self.assertIn("query battle status", order["text"])
            self.assertNotIn(MAIL_NEW, order["text"])
            verdict = dispatch_gate.check(order, profile=PROFILE)
            self.assertEqual(verdict["verdict"], "send", verdict["detail"])

    def test_wake_without_unread_mail_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            event = self._event(root)

            def fake_dispatch(workspace, *, order):
                return cli.commander._record_attempt(workspace, order, state="MESSAGE_VISIBLE",
                                                     receipt={"task_delivered": True})

            with patch.object(cli.commander, "dispatch", fake_dispatch):
                result = wake_ingress.dispatch_wake(root, event["id"], apply=True)
            self.assertEqual(result["inbox_injected"], [])
            order = json.loads(next((root / "commander" / "inbox").glob("*.json"))
                               .read_text(encoding="utf-8"))
            self.assertNotIn("未读信箱", order["text"])
            self.assertTrue(order["text"].startswith("query battle status"))


class GateSafetyTests(unittest.TestCase):
    def test_desktop_block_never_contains_an_id_the_gate_counts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            write_mail(root, "qoder", MAIL_OLD, text=f"见 {MAIL_NEW} 与 [AEP:T-1] 与 AEP-ACK")
            block = inbox_gate.render_block(
                inbox_gate.collect_unread([root], "qoder"), agent="qoder", mode="desktop", root=root)
            self.assertEqual(dispatch_gate.EVENT.findall(block), [])
            self.assertEqual(dispatch_gate.TASK_MARKER.findall(block), [])
            self.assertNotIn("AEP-ACK", block)


if __name__ == "__main__":
    unittest.main()
