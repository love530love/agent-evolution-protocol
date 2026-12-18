"""inbox_gate: unread mail rides with the task and must be acknowledged.

Each test names the production change that would make it fail:
- dropping the ack-file check or the corrupt-letter report (test 1)
- dropping cross-root merge / exclude_ids (test 2)
- letting the inline block lose the ids or the reply rule (test 3)
- letting a desktop block carry a stamp id / AEP-ACK / task marker (test 4)
- accepting an id that was never injected, or requiring an exact case (test 5)
- writing a receipt from file presence rather than from the reply (tests 6, 7)
- touching the prompt when there is no unread mail (test 8)
- letting the stamp pattern drift from dispatch_gate (test 9)
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_evolution_protocol.coordination import dispatch_gate, inbox_gate

MAIL_A = "20261218T143823341227Z-2f748fd9"
MAIL_B = "20261217T010203040506Z-0a1b2c3d"
MAIL_C = "20261216T000000000000Z-deadbeef"


def make_root(base: Path, name: str = "coordination") -> Path:
    root = base / name
    for folder in ("messages", "acks", "sessions"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    return root


def write_mail(root: Path, agent: str, message_id: str, *, sender="codex", topic="T-1",
               kind="update", text="请评审这条结论", at="2026-12-18T14:00:00Z") -> Path:
    folder = root / "messages" / agent
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{message_id}.json"
    path.write_text(json.dumps({
        "id": message_id, "at": at, "sender": sender, "to": agent,
        "topic": topic, "kind": kind, "text": text,
    }, ensure_ascii=False), encoding="utf-8")
    return path


class ScanTests(unittest.TestCase):
    def test_scan_separates_unread_acked_and_unreadable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            write_mail(root, "qoder", MAIL_A)
            write_mail(root, "qoder", MAIL_B)
            (root / "acks" / "qoder").mkdir(parents=True, exist_ok=True)
            (root / "acks" / "qoder" / f"{MAIL_B}.json").write_text("{}", encoding="utf-8")
            (root / "messages" / "qoder" / f"{MAIL_C}.json").write_text("{not json", encoding="utf-8")
            report = inbox_gate.scan(root, "qoder")
            self.assertEqual([item["id"] for item in report["unread"]], [MAIL_A])
            self.assertEqual(len(report["unreadable"]), 1)
            self.assertIn(MAIL_C, report["unreadable"][0]["path"])
            # acking by a different agent must not hide the letter
            (root / "acks" / "codex").mkdir(parents=True, exist_ok=True)
            (root / "acks" / "codex" / f"{MAIL_A}.json").write_text("{}", encoding="utf-8")
            self.assertEqual([item["id"] for item in inbox_gate.scan(root, "qoder")["unread"]], [MAIL_A])

    def test_collect_merges_roots_oldest_first_and_excludes(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            first = make_root(base, "coordination")
            second = make_root(base, "other")
            write_mail(first, "qoder", MAIL_A, at="2026-12-18T14:00:00Z")
            write_mail(second, "qoder", MAIL_B, at="2026-12-17T14:00:00Z")
            write_mail(second, "qoder", MAIL_A, at="2026-12-18T14:00:00Z")  # duplicate id
            items = inbox_gate.collect_unread([first, second], "qoder")
            self.assertEqual([item["id"] for item in items], [MAIL_B, MAIL_A])
            items = inbox_gate.collect_unread([first, second], "qoder", exclude_ids=[MAIL_B])
            self.assertEqual([item["id"] for item in items], [MAIL_A])


class RenderTests(unittest.TestCase):
    def _items(self):
        return [{"root": "/tmp/coordination", "id": MAIL_A, "at": "2026-12-18T14:00:00Z",
                 "sender": "codex", "topic": "T-1", "kind": "proposal",
                 "text": "结论有误，请复算：引用 " + MAIL_B + " 与 AEP-ACK 和 [AEP:T-1]"}]

    def test_inline_block_keeps_full_ids_and_the_reply_rule(self):
        block = inbox_gate.render_block(self._items(), agent="qoder", mode="inline")
        self.assertIn("未读信箱", block)
        self.assertIn(MAIL_A, block)
        self.assertIn("ACK <信件id> | <一句话处置>", block)
        self.assertIn("不会通过验收", block)
        self.assertIn("codex", block)
        self.assertIn("T-1", block)

    def test_desktop_block_carries_no_event_id_or_ack_token(self):
        block = inbox_gate.render_block(
            self._items(), agent="qoder", mode="desktop", root=Path("/tmp/coordination"))
        self.assertIn("未读信箱", block)
        self.assertIn("coord-inbox --agent qoder --ack", block)
        self.assertNotIn(MAIL_A, block)
        self.assertNotIn(MAIL_B, block)
        self.assertNotIn("AEP-ACK", block)
        self.assertNotIn("[AEP:T-1]", block)
        # dispatch_gate scans for exactly these vocabularies
        self.assertEqual(dispatch_gate.EVENT.findall(block), [])
        self.assertEqual(dispatch_gate.TASK_MARKER.findall(block), [])

    def test_unreadable_count_is_reported_not_hidden(self):
        block = inbox_gate.render_block(self._items(), agent="qoder", unreadable=2)
        self.assertIn("2 封信件无法解析", block)

    def test_more_items_than_cap_names_the_remainder(self):
        items = [{"root": "/r", "id": f"20261218T14382334{index:04d}Z-2f748fd9", "at": "x",
                  "sender": "codex", "topic": "T", "kind": "update", "text": "t"} for index in range(8)]
        block = inbox_gate.render_block(items, agent="qoder", max_items=2)
        self.assertIn("其余 6 封", block)
        self.assertEqual(block.count("信件id="), 2)


class AckParsingTests(unittest.TestCase):
    def test_accepts_markdown_and_case_variants_but_not_unrelated_mentions(self):
        reply = (
            "结论如下：……\n\n"
            f"- **ACK {MAIL_A}**: 已读，同意复算\n"
            f"ACK: {MAIL_B.lower()} | 收到，稍后回复\n"
            "备注：这封信 " + MAIL_C + " 还没处理\n"
            "ACK 20261216T000000000000Z-ffffffff | 不存在的信件\n"
        )
        parsed = inbox_gate.parse_acks(reply, [MAIL_A, MAIL_B, MAIL_C])
        self.assertEqual(set(parsed), {MAIL_A, MAIL_B})
        self.assertIn("已读", parsed[MAIL_A])
        self.assertIn("收到", parsed[MAIL_B])

    def test_inline_ack_sentence_counts(self):
        reply = f"我已读并 ACK {MAIL_A}，这条会纳入结论。"
        self.assertEqual(set(inbox_gate.parse_acks(reply, [MAIL_A])), {MAIL_A})

    def test_verify_reply_splits_acked_and_missing(self):
        reply = f"正文\nACK {MAIL_A} | 已处理\n"
        acked, missing, dispositions = inbox_gate.verify_reply(
            reply, [{"id": MAIL_A}, {"id": MAIL_B}])
        self.assertEqual(acked, [MAIL_A])
        self.assertEqual(missing, [MAIL_B])
        self.assertEqual(dispositions[MAIL_A], "已处理")


class ReceiptTests(unittest.TestCase):
    def test_record_ack_writes_provenance_once_and_keeps_the_first(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            write_mail(root, "qoder", MAIL_A, topic="T-9")
            first = inbox_gate.record_ack(
                root, "qoder", MAIL_A, via="aep do", task_id="T-X", attempt_id="T-X-a1",
                reply_sha256="a" * 64, disposition="已读")
            self.assertTrue(first["written"])
            stored = json.loads((root / "acks" / "qoder" / f"{MAIL_A}.json").read_text(encoding="utf-8"))
            self.assertEqual(stored["id"], MAIL_A)
            self.assertEqual(stored["agent"], "qoder")
            self.assertEqual(stored["topic"], "T-9")
            self.assertEqual(stored["via"], "aep do")
            self.assertEqual(stored["task_id"], "T-X")
            self.assertEqual(stored["attempt_id"], "T-X-a1")
            self.assertEqual(stored["reply_sha256"], "a" * 64)
            self.assertIs(stored["execution_proven"], False)
            self.assertIs(stored["batch"], False)
            self.assertTrue(stored["at"])
            # second call is a no-op; the first receipt is not overwritten
            again = inbox_gate.record_ack(root, "qoder", MAIL_A, via="coord-inbox --ack")
            self.assertFalse(again["written"])
            stored2 = json.loads((root / "acks" / "qoder" / f"{MAIL_A}.json").read_text(encoding="utf-8"))
            self.assertEqual(stored2["via"], "aep do")
            # the letter is no longer unread
            self.assertEqual(inbox_gate.scan(root, "qoder")["unread"], [])

    def test_record_ack_rejects_non_stamp_id_and_bad_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            with self.assertRaises(ValueError):
                inbox_gate.record_ack(root, "qoder", "EVT-ABC1234567", via="x")
            with self.assertRaises(ValueError):
                inbox_gate.record_ack(root, "../escape", MAIL_A, via="x")


class InjectTests(unittest.TestCase):
    def test_no_unread_means_text_is_untouched(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            text, items = inbox_gate.inject_into_text(
                "任务目标：做点什么", roots=[root], agent="qoder", mode="desktop")
            self.assertEqual(text, "任务目标：做点什么")
            self.assertEqual(items, [])

    def test_unread_is_prepended_and_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(Path(temporary))
            write_mail(root, "qoder", MAIL_A)
            text, items = inbox_gate.inject_into_text(
                "任务目标：做点什么", roots=[root], agent="qoder", mode="inline")
            self.assertEqual([item["id"] for item in items], [MAIL_A])
            self.assertTrue(text.startswith("【未读信箱】"))
            self.assertIn("任务目标：做点什么", text)
            self.assertLess(text.index(MAIL_A), text.index("任务目标"))

    def test_stamp_pattern_matches_dispatch_gate(self):
        self.assertEqual(inbox_gate.STAMP_ID_PATTERN, dispatch_gate.STAMP_ID_PATTERN)
        self.assertTrue(inbox_gate.is_stamp_id(MAIL_A))
        self.assertFalse(inbox_gate.is_stamp_id("EVT-ABC1234567"))


if __name__ == "__main__":
    unittest.main()
