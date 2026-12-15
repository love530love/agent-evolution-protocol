"""coord-triage: one read-only answer to "what waits on me, across every root".

Each test here names the production change that would make it fail:
- dropping a root from the scan (test 1)
- keeping ``unread_messages``' silent ``except ProtocolError: continue`` (tests 2 and 4)
- flattening stale tasks into one list without ``human_required`` (test 3)
- letting the age gate hide a task that is blocked and waiting on a person (test 5)
"""
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from agent_evolution_protocol import cli


def make_root(temporary):
    root = Path(temporary) / "coordination"
    for name in ("messages", "acks", "sessions", "task_states"):
        (root / name).mkdir(parents=True, exist_ok=True)
    return root


def write_mail(root, agent, name, body):
    folder = root / "messages" / agent
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(body), encoding="utf-8")


def write_task(root, name, **fields):
    state = {"task": name, "owner": "qoder", "phase": "working",
             "at": "2026-12-15T00:00:00Z", "goal": "g", "evidence": [],
             "blocked_reason": "", "next_action": "n", "wake_phrase": "@wake qoder",
             "human_required": False, "stale_after_hours": 12}
    state.update(fields)
    (root / "task_states").mkdir(parents=True, exist_ok=True)
    (root / "task_states" / f"{name}.json").write_text(json.dumps(state), encoding="utf-8")


class CoordinationTriageTest(unittest.TestCase):
    def triage(self, roots, agent="qoder"):
        with redirect_stdout(StringIO()) as output:
            cli.coord_triage(SimpleNamespace(coord_root=roots[0], agent=agent, root=roots, limit=5))
        return json.loads(output.getvalue())

    def test_triage_merges_unread_mail_from_two_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            first = make_root(temporary)
            second = Path(temporary) / "other"
            (second / "coordination").mkdir(parents=True)
            for name in ("messages", "acks", "sessions", "task_states"):
                (second / "coordination" / name).mkdir(parents=True, exist_ok=True)
            write_mail(first, "qoder", "20261215T010000000000Z-aaaaaaaa.json",
                       {"id": "20261215T010000000000Z-aaaaaaaa", "to": "qoder", "sender": "doubao",
                        "topic": "FROM-FIRST", "kind": "update", "text": "a", "at": "2026-12-15T01:00:00Z"})
            write_mail(second / "coordination", "qoder", "20261215T020000000000Z-bbbbbbbb.json",
                       {"id": "20261215T020000000000Z-bbbbbbbb", "to": "qoder", "sender": "workbuddyai",
                        "topic": "FROM-SECOND", "kind": "update", "text": "b", "at": "2026-12-15T02:00:00Z"})
            report = self.triage([first, second / "coordination"])
            self.assertEqual(2, report["summary"]["unread_mail"])
            self.assertEqual({"FROM-FIRST", "FROM-SECOND"},
                             {topic["topic"] for row in report["roots"] for topic in row["unread_topics"]})

    def test_triage_reports_unreadable_mail_instead_of_dropping_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(temporary)
            write_mail(root, "qoder", "20261215T010000000000Z-aaaaaaaa.json",
                       {"id": "20261215T010000000000Z-aaaaaaaa", "to": "qoder", "sender": "doubao",
                        "topic": "GOOD", "kind": "update", "text": "a", "at": "2026-12-15T01:00:00Z"})
            (root / "messages" / "qoder" / "20261215T030000000000Z-cccccccc.json").write_text(
                '{"id": "20261215T030000000000Z-cccccccc", "text": ', encoding="utf-8")
            report = self.triage([root])
            row = report["roots"][0]
            self.assertEqual(1, row["unread_mail"])
            self.assertEqual(1, len(row["unreadable_mail"]))
            self.assertIn("cccccccc", row["unreadable_mail"][0]["path"])
            self.assertTrue(row["unreadable_mail"][0]["error"])

    def test_triage_separates_human_required_tasks_from_teammate_actionable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(temporary)
            write_task(root, "TASK-HUMAN", phase="blocked", at="2026-11-01T00:00:00Z",
                       human_required=True, next_action="wait for the user")
            write_task(root, "TASK-TEAM", phase="needs-review", at="2026-11-01T00:00:00Z",
                       next_action="wait for teammate critique")
            report = self.triage([root])
            row = report["roots"][0]
            self.assertEqual({"TASK-HUMAN", "TASK-TEAM"}, {item["task"] for item in row["stale_tasks"]})
            self.assertEqual(["TASK-TEAM"], [item["task"] for item in row["teammate_actionable"]])
            self.assertEqual(1, report["summary"]["human_required"])
            self.assertEqual(1, report["summary"]["teammate_actionable"])

    def test_digest_surfaces_unreadable_mail_count(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(temporary)
            (root / "messages" / "qoder").mkdir(parents=True, exist_ok=True)
            (root / "messages" / "qoder" / "20261215T030000000000Z-cccccccc.json").write_text(
                '{"id": "20261215T030000000000Z-cccccccc", "text": ', encoding="utf-8")
            with redirect_stdout(StringIO()) as output:
                cli.coord_digest(SimpleNamespace(coord_root=root, agent="qoder", limit=20,
                                                 samples=2, preview_chars=240))
            report = json.loads(output.getvalue())
            self.assertEqual(0, report["unread_count"])
            self.assertEqual(1, len(report["unreadable"]))
            self.assertIn("cccccccc", report["unreadable"][0]["path"])


    def test_triage_still_reports_a_task_that_is_blocked_but_not_yet_stale(self):
        # EP05-DEMO-CUT-20261213 vanished from the live reading the moment its own
        # timestamp was refreshed to record why it was blocked: age fell below
        # stale_after_hours, so the age gate hid the one task waiting on a person.
        with tempfile.TemporaryDirectory() as temporary:
            root = make_root(temporary)
            fresh = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            write_task(root, "TASK-FRESH-BLOCKED", phase="blocked", at=fresh,
                       human_required=True, next_action="wait for the user")
            report = self.triage([root])
            row = report["roots"][0]
            self.assertEqual([], row["stale_tasks"], "just touched, so the age gate must not fire")
            self.assertEqual(["TASK-FRESH-BLOCKED"],
                             [item["task"] for item in row["human_required_now"]])
            self.assertEqual(1, report["summary"]["human_required"])


if __name__ == "__main__":
    unittest.main()