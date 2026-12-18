"""live_channel: sub-second notification bus beside the mailbox.

Each test names the production change that would make it fail:
- losing seq monotonicity or the after-cursor filter (test 1)
- silently dropping a corrupt event line (test 2)
- returning events for another agent or not advancing the cursor past them (test 3)
- a wait that does not wake on a concurrent publish, or ignores its deadline (tests 4, 5)
- matching a reply by topic instead of ``in_reply_to`` (test 6)
- presence that cannot tell fresh from stale or offline (test 7)
- metrics keeping the first row instead of the latest (test 8)
- a live message that is not a real mailbox letter / cannot be ACKed (test 9)
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent_evolution_protocol.coordination import inbox_gate, live_channel

MAIL_A = "20261218T143823341227Z-2f748fd9"
MAIL_B = "20261217T010203040506Z-0a1b2c3d"


def make_root(base: Path) -> Path:
    root = base / "coordination"
    for folder in ("messages", "acks", "sessions"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    return root


class EventLogTests(unittest.TestCase):
    def test_publish_assigns_monotonic_seq_and_reads_after_cursor(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            first = live_channel.publish(root, kind="message", sender="codex", to="qoder",
                                         topic="T-1", text="one", message_id=MAIL_A)
            second = live_channel.publish(root, kind="reply", sender="qoder", to="codex",
                                          topic="T-1", text="two", in_reply_to=MAIL_A)
            self.assertEqual((first["seq"], second["seq"]), (1, 2))
            self.assertEqual([e["seq"] for e in live_channel.read_events(root, 0)], [1, 2])
            self.assertEqual([e["seq"] for e in live_channel.read_events(root, 1)], [2])
            self.assertEqual(live_channel.last_seq(root), 2)
            self.assertEqual([e["seq"] for e in live_channel.tail(root, limit=1)], [2])
            with self.assertRaises(ValueError):
                live_channel.publish(root, kind="bogus", sender="codex", to="qoder")
            with self.assertRaises(ValueError):
                live_channel.publish(root, kind="message", sender="../x", to="qoder")

    def test_corrupt_line_is_counted_not_hidden(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            live_channel.publish(root, kind="message", sender="codex", to="qoder", text="ok")
            with live_channel.events_path(root).open("a", encoding="utf-8") as handle:
                handle.write("{not json\n")
            events, corrupt = live_channel.scan_events(root, 0)
            self.assertEqual([e["seq"] for e in events], [1])
            self.assertEqual(corrupt, 1)
            result = live_channel.wait(root, "qoder", after_seq=1, timeout=0)
            self.assertEqual(result["corrupt"], 1)

    def test_wait_returns_only_events_for_agent_and_advances_cursor(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            live_channel.publish(root, kind="message", sender="qoder", to="codex", text="for codex")
            live_channel.publish(root, kind="message", sender="codex", to="qoder", text="for qoder")
            live_channel.publish(root, kind="message", sender="codex", to="*", text="broadcast")
            result = live_channel.wait(root, "qoder", after_seq=0, timeout=0)
            self.assertFalse(result["timed_out"])
            self.assertEqual([e["text"] for e in result["events"]], ["for qoder", "broadcast"])
            self.assertEqual(result["next"], 3)  # cursor passed the event for codex too
            # nothing new: an immediate second wait times out without replaying
            again = live_channel.wait(root, "qoder", after_seq=result["next"], timeout=0)
            self.assertTrue(again["timed_out"])
            self.assertEqual(again["events"], [])

    def test_wait_wakes_on_a_concurrent_publish(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))

            def writer():
                time.sleep(0.25)
                live_channel.publish(root, kind="message", sender="codex", to="qoder", text="now")

            thread = threading.Thread(target=writer, daemon=True)
            thread.start()
            started = time.monotonic()
            result = live_channel.wait(root, "qoder", after_seq=0, timeout=5.0, poll_interval=0.05)
            elapsed = time.monotonic() - started
            thread.join(timeout=5)
            self.assertFalse(result["timed_out"])
            self.assertEqual([e["text"] for e in result["events"]], ["now"])
            self.assertLess(elapsed, 3.0)

    def test_wait_timeout_reports_elapsed_time(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            result = live_channel.wait(root, "qoder", after_seq=0, timeout=0.2, poll_interval=0.05)
            self.assertTrue(result["timed_out"])
            self.assertEqual(result["events"], [])
            self.assertGreaterEqual(result["waited_s"], 0.15)

    def test_wait_for_reply_matches_in_reply_to_not_topic(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            live_channel.publish(root, kind="reply", sender="qoder", to="codex", topic="T",
                                 text="wrong thread", in_reply_to=MAIL_B)
            missed = live_channel.wait_for_reply(root, "codex", in_reply_to=MAIL_A,
                                                 after_seq=0, timeout=0)
            self.assertIsNone(missed["reply"])
            live_channel.publish(root, kind="reply", sender="qoder", to="codex", topic="T",
                                 text="right thread", in_reply_to=MAIL_A)
            hit = live_channel.wait_for_reply(root, "codex", in_reply_to=MAIL_A,
                                              after_seq=missed["next"], timeout=0)
            self.assertIsNotNone(hit["reply"])
            self.assertEqual(hit["reply"]["text"], "right thread")


class PresenceAndMetricsTests(unittest.TestCase):
    def test_heartbeat_fresh_stale_and_clear(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            live_channel.heartbeat(root, "qoder", adapter="qodercli", ttl_s=5.0)
            row = live_channel.presence_of(root, "qoder")
            self.assertTrue(row["fresh"])
            self.assertEqual(row["adapter"], "qodercli")
            self.assertLess(row["age_s"], 5.0)
            stale = live_channel.presence_of(root, "qoder", now=time.time() + 60)
            self.assertFalse(stale["fresh"])
            live_channel.clear_presence(root, "qoder")
            offline = live_channel.presence_of(root, "qoder")
            self.assertFalse(offline["fresh"])
            self.assertEqual(offline["state"], "offline")
            self.assertEqual([r["agent"] for r in live_channel.presence_rows(root)], ["qoder"])

    def test_last_metrics_keeps_the_latest_row_per_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            live_channel.record_metric(root, {"agent": "qoder", "total_s": 1.0, "receipt": "VISIBLE"})
            live_channel.record_metric(root, {"agent": "qoder", "total_s": 0.5, "receipt": "VISIBLE"})
            live_channel.record_metric(root, {"agent": "copilot", "total_s": 2.0, "receipt": "FAILED"})
            latest = live_channel.last_metrics(root)
            self.assertEqual(latest["qoder"]["total_s"], 0.5)
            self.assertEqual(latest["copilot"]["receipt"], "FAILED")

    def test_live_message_is_a_mailbox_letter_that_can_be_acked(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            message = live_channel.write_message(root, sender="codex", receiver="qoder",
                                                 topic="T-LIVE", kind="question", text="在吗？")
            event = live_channel.publish_message(root, message)
            self.assertEqual(event["kind"], "message")
            self.assertEqual(event["message_id"], message["id"])
            self.assertEqual(event["text"], "在吗？")
            unread = inbox_gate.scan(root, "qoder")["unread"]
            self.assertEqual([item["id"] for item in unread], [message["id"]])
            inbox_gate.record_ack(root, "qoder", message["id"], via="test")
            self.assertEqual(inbox_gate.scan(root, "qoder")["unread"], [])


if __name__ == "__main__":
    unittest.main()
