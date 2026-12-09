"""A project must get one answer to "where do I join?", with its provenance.

The incident these tests encode (2026-12-09, a second project adopting the
protocol): ``aep route`` printed ``coord_root = E:\\Downloads\\...\\coordination``
with ``confidence: high``.  The path was the *computed default*, it did not
exist, and the teammates' real state lived on another drive.  Nothing in the
packet distinguished "discovered" from "invented", so the correct action --
join the existing root -- looked like the risky one.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from agent_evolution_protocol.coordination import join_target


def make_layout(root: Path) -> Path:
    """A directory is not a coordination root until it has a layout."""
    root.mkdir(parents=True, exist_ok=True)
    for marker in join_target.LAYOUT_MARKERS:
        (root / marker).mkdir(exist_ok=True)
    return root


class ResolveTests(unittest.TestCase):
    def test_a_project_with_nothing_gets_ABSENT_and_is_told_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            answer = join_target.resolve(workspace)
            self.assertEqual(answer["verdict"], "ABSENT")
            self.assertEqual(answer["source"], "default")
            self.assertFalse(answer["layout"])
            self.assertFalse(answer["usable"])
            # The path is still named -- callers need it -- but the source
            # field says it was computed, not discovered.
            self.assertEqual(answer["coord_root"], str((workspace / "coordination").resolve()))
            self.assertIn("no coordination root here yet", answer["next"])

    def test_a_project_with_its_own_layout_reports_READY_from_the_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            make_layout(workspace / "coordination")
            answer = join_target.resolve(workspace)
            self.assertEqual(answer["verdict"], "READY")
            self.assertEqual(answer["source"], "default")
            self.assertTrue(answer["layout"])
            self.assertTrue(answer["usable"])

    def test_an_explicit_root_wins_and_is_labelled_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            make_layout(shared)
            answer = join_target.resolve(workspace, explicit=shared)
            self.assertEqual(answer["source"], "explicit")
            self.assertEqual(answer["verdict"], "READY")
            self.assertEqual(answer["coord_root"], str(shared.resolve()))

    def test_the_env_override_is_labelled_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            make_layout(shared)
            answer = join_target.resolve(workspace, env={"AEP_COORD_ROOT": str(shared)})
            self.assertEqual(answer["source"], "env")
            self.assertEqual(answer["verdict"], "READY")

    def test_an_empty_configured_path_does_not_outrank_a_declared_root(self):
        """Layout beats no layout -- the whole point of the precedence order."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            workspace.mkdir()
            make_layout(shared)
            join_target.declare(workspace, shared, task="", actor="tester",
                                note="shared team root", apply=True)
            (workspace / ".aep" / "workspace.json").write_text(
                json.dumps({"coord_root": "coordination"}), encoding="utf-8")
            (workspace / "coordination").mkdir()
            answer = join_target.resolve(workspace)
            self.assertEqual(answer["source"], "declared_join")
            self.assertEqual(answer["coord_root"], str(shared.resolve()))

    def test_a_declared_root_that_lost_its_layout_is_never_a_silent_fallback(self):
        """DECLARED_UNREACHABLE must not degrade into the local default."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            workspace.mkdir()
            make_layout(shared)
            join_target.declare(workspace, shared, actor="tester",
                                note="shared team root", apply=True)
            for marker in join_target.LAYOUT_MARKERS:
                (shared / marker).rmdir()
            answer = join_target.resolve(workspace)
            self.assertEqual(answer["verdict"], "DECLARED_UNREACHABLE")
            self.assertEqual(answer["source"], "declared_join")
            self.assertNotEqual(answer["coord_root"], str((workspace / "coordination").resolve()))
            self.assertIn("declared root is gone", answer["next"])

    def test_a_configured_root_outside_the_workspace_is_reported_not_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, outside = Path(tmp) / "ws", Path(tmp) / "outside"
            workspace.mkdir()
            make_layout(outside)
            (workspace / ".aep").mkdir()
            (workspace / ".aep" / "workspace.json").write_text(
                json.dumps({"coord_root": str(outside)}), encoding="utf-8")
            answer = join_target.resolve(workspace)
            self.assertEqual(answer["verdict"], "OUTSIDE_WORKSPACE")
            self.assertTrue(answer["outside_workspace"])
            # Named so the operator can see what was rejected, but never usable:
            # v0.6.16 stays intact.
            self.assertEqual(answer["coord_root"], str(outside.resolve()))
            self.assertFalse(answer["usable"])
            self.assertIn("coord-join-declare", answer["next"])

    def test_task_presence_is_reported_as_a_fact(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            make_layout(shared)
            (shared / "task_states" / "LANXIAONIU-IP-VI-20261209.json").write_text(
                "{}", encoding="utf-8")
            present = join_target.resolve(workspace, explicit=shared,
                                          task="LANXIAONIU-IP-VI-20261209")
            absent = join_target.resolve(workspace, explicit=shared, task="OTHER-1")
            self.assertTrue(present["task_present"])
            self.assertFalse(absent["task_present"])
            self.assertIn("task state already exists here", present["next"])


class DeclareTests(unittest.TestCase):
    def test_declaring_an_absent_root_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            workspace.mkdir()
            with self.assertRaises(ValueError) as caught:
                join_target.declare(workspace, Path(tmp) / "nope",
                                    actor="tester", note="why")
            self.assertIn("does not exist", str(caught.exception))

    def test_declaring_a_bare_directory_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, bare = Path(tmp) / "ws", Path(tmp) / "bare"
            workspace.mkdir()
            bare.mkdir()
            with self.assertRaises(ValueError) as caught:
                join_target.declare(workspace, bare, actor="tester", note="why")
            self.assertIn("no coordination layout", str(caught.exception))

    def test_declaring_a_task_that_has_no_state_there_is_refused(self):
        """This is the guard that stops "join there" from meaning "start a twin"."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            workspace.mkdir()
            make_layout(shared)
            with self.assertRaises(ValueError) as caught:
                join_target.declare(workspace, shared, task="LANXIAONIU-IP-VI-20261209",
                                    actor="tester", note="why")
            self.assertIn("no state", str(caught.exception))
            self.assertFalse((workspace / join_target.JOIN_FILE).exists())

    def test_an_anonymous_declaration_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            workspace.mkdir()
            make_layout(shared)
            with self.assertRaises(ValueError) as caught:
                join_target.declare(workspace, shared, actor="  ", note="why")
            self.assertIn("anonymous authority", str(caught.exception))

    def test_a_declaration_without_a_reason_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            workspace.mkdir()
            make_layout(shared)
            with self.assertRaises(ValueError) as caught:
                join_target.declare(workspace, shared, actor="tester", note="")
            self.assertIn("note required", str(caught.exception))

    def test_preview_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            workspace.mkdir()
            make_layout(shared)
            result = join_target.declare(workspace, shared, actor="tester", note="why")
            self.assertEqual(result["status"], "PLAN_ONLY")
            self.assertFalse((workspace / join_target.JOIN_FILE).exists())

    def test_apply_writes_a_declaration_that_resolves_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            workspace.mkdir()
            make_layout(shared)
            (shared / "task_states" / "T-1.json").write_text("{}", encoding="utf-8")
            result = join_target.declare(workspace, shared, task="T-1",
                                         actor="tester", note="shared root", apply=True)
            self.assertEqual(result["status"], "DECLARED")
            stored = json.loads((workspace / join_target.JOIN_FILE).read_text(encoding="utf-8"))
            self.assertEqual(stored["schema"], join_target.SCHEMA)
            self.assertEqual(stored["coord_root"], str(shared.resolve()))
            self.assertEqual(stored["declared_by"], "tester")
            answer = join_target.resolve(workspace, task="T-1")
            self.assertEqual(answer["source"], "declared_join")
            self.assertTrue(answer["task_present"])
            self.assertTrue(answer["declared"]["present"])

    def test_a_corrupt_declaration_is_not_a_declaration(self):
        """A half-written pointer must never be read as permission."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / ".aep").mkdir()
            (workspace / join_target.JOIN_FILE).write_text("{not json", encoding="utf-8")
            self.assertEqual(join_target.read_declared(workspace), {})
            answer = join_target.resolve(workspace)
            self.assertEqual(answer["source"], "default")
            self.assertFalse(answer["declared"]["present"])

    def test_a_declaration_with_the_wrong_schema_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / ".aep").mkdir()
            (workspace / join_target.JOIN_FILE).write_text(
                json.dumps({"schema": "something-else", "coord_root": str(workspace)}),
                encoding="utf-8")
            self.assertEqual(join_target.read_declared(workspace), {})


class DeclaredRootTests(unittest.TestCase):
    def test_no_declaration_is_NONE(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, state = join_target.declared_root(Path(tmp))
            self.assertIsNone(root)
            self.assertEqual(state, "NONE")

    def test_a_live_declaration_is_READY(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            workspace.mkdir()
            make_layout(shared)
            join_target.declare(workspace, shared, actor="tester", note="why", apply=True)
            root, state = join_target.declared_root(workspace)
            self.assertEqual(state, "READY")
            self.assertEqual(root, shared.resolve())

    def test_a_declaration_whose_target_vanished_is_UNREACHABLE(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace, shared = Path(tmp) / "ws", Path(tmp) / "shared"
            workspace.mkdir()
            make_layout(shared)
            join_target.declare(workspace, shared, actor="tester", note="why", apply=True)
            for marker in join_target.LAYOUT_MARKERS:
                (shared / marker).rmdir()
            _, state = join_target.declared_root(workspace)
            self.assertEqual(state, "UNREACHABLE")


class AuditTests(unittest.TestCase):
    """Two roots that both look authoritative is a state, not a tie to break."""

    def _root(self, base: Path, name: str) -> Path:
        # Resolved on purpose: on Windows the same directory can be spelled
        # ``C:\Users\RUNNER~1\...`` or ``C:\Users\runneradmin\...``, and the
        # assertions below compare paths as strings.
        root = make_layout(base / name).resolve()
        (root / "claims").mkdir(exist_ok=True)
        return root

    def _state(self, root: Path, task: str, owner: str, at: str) -> None:
        (root / "task_states" / f"{task}.json").write_text(
            json.dumps({"task": task, "owner": owner, "at": at}), encoding="utf-8")

    def _claim(self, root: Path, task: str, agent: str) -> None:
        folder = root / "claims" / task
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "owner.json").write_text(json.dumps({"agent": agent}), encoding="utf-8")

    def test_one_root_is_SINGLE(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a = self._root(base, "a")
            self._state(a, "T-1", "doubao", "2026-12-08T10:00:00+00:00")
            answer = join_target.audit([a, base / "missing"])
            self.assertEqual(answer["verdict"], "SINGLE")
            self.assertEqual(answer["duplicates"], [])
            self.assertEqual(answer["unique_tasks"][str(a)], ["T-1"])

    def test_no_root_with_a_layout_is_NO_LAYOUT_not_SINGLE(self):
        """An empty folder must not read as "no split found"."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "a").mkdir()
            (base / "b").mkdir()
            answer = join_target.audit([base / "a", base / "b"])
            self.assertEqual(answer["verdict"], "NO_LAYOUT")
            self.assertIn("none of these paths", answer["next"])

    def test_the_same_task_in_two_roots_is_SPLIT(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a, b = self._root(base, "a"), self._root(base, "b")
            self._state(a, "T-1", "doubao", "2026-12-08T10:00:00+00:00")
            self._state(b, "T-1", "qoder", "2026-12-09T01:00:00+00:00")
            answer = join_target.audit([a, b])
            self.assertEqual(answer["verdict"], "SPLIT")
            self.assertEqual(len(answer["duplicates"]), 1)
            self.assertEqual(answer["duplicates"][0]["task"], "T-1")

    def test_an_existing_claim_decides_which_copy_is_the_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a, b = self._root(base, "a"), self._root(base, "b")
            self._state(a, "T-1", "doubao", "2026-12-08T10:00:00+00:00")
            self._state(b, "T-1", "qoder", "2026-12-09T01:00:00+00:00")
            self._claim(a, "T-1", "doubao")
            recommend = join_target.audit([a, b])["duplicates"][0]["recommend"]
            self.assertEqual(recommend["action"], "KEEP")
            self.assertEqual(recommend["coord_root"], str(a))
            self.assertIn("holds the claim", recommend["reason"])

    def test_two_different_claimants_are_never_resolved_here(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a, b = self._root(base, "a"), self._root(base, "b")
            self._state(a, "T-1", "doubao", "2026-12-08T10:00:00+00:00")
            self._state(b, "T-1", "qoder", "2026-12-09T01:00:00+00:00")
            self._claim(a, "T-1", "doubao")
            self._claim(b, "T-1", "qoder")
            recommend = join_target.audit([a, b])["duplicates"][0]["recommend"]
            self.assertEqual(recommend["action"], "AMBIGUOUS")
            self.assertEqual(recommend["claimants"], ["doubao", "qoder"])
            self.assertNotIn("coord_root", recommend)

    def test_without_claims_the_earliest_state_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a, b = self._root(base, "a"), self._root(base, "b")
            self._state(a, "T-1", "doubao", "2026-12-08T10:00:00+00:00")
            self._state(b, "T-1", "qoder", "2026-12-09T01:00:00+00:00")
            recommend = join_target.audit([a, b])["duplicates"][0]["recommend"]
            self.assertEqual(recommend["action"], "KEEP")
            self.assertEqual(recommend["coord_root"], str(a))
            self.assertIn("earliest", recommend["reason"])

    def test_two_untimestamped_copies_are_AMBIGUOUS(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a, b = self._root(base, "a"), self._root(base, "b")
            self._state(a, "T-1", "doubao", "")
            self._state(b, "T-1", "qoder", "2026-12-09T01:00:00+00:00")
            recommend = join_target.audit([a, b])["duplicates"][0]["recommend"]
            self.assertEqual(recommend["action"], "AMBIGUOUS")
            self.assertIn("no timestamp", recommend["reason"])

    def test_a_superseded_copy_is_not_counted_as_a_duplicate(self):
        """The convergence path must actually converge."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a, b = self._root(base, "a"), self._root(base, "b")
            self._state(a, "T-1", "doubao", "2026-12-08T10:00:00+00:00")
            (b / "task_states" / "T-1.superseded.json").write_text(
                json.dumps({"task": "T-1", "owner": "qoder"}), encoding="utf-8")
            answer = join_target.audit([a, b])
            self.assertEqual(answer["verdict"], "SINGLE")
            self.assertEqual(answer["duplicates"], [])

    def test_the_next_step_never_tells_anyone_to_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a, b = self._root(base, "a"), self._root(base, "b")
            self._state(a, "T-1", "doubao", "2026-12-08T10:00:00+00:00")
            self._state(b, "T-1", "qoder", "2026-12-09T01:00:00+00:00")
            self._claim(a, "T-1", "doubao")
            answer = join_target.audit([a, b])
            self.assertIn("superseded.json", answer["next"])
            self.assertIn("do not delete", answer["next"])
            self.assertIn("coord-join-declare", answer["next"])

    def test_the_same_root_passed_twice_is_not_a_split_with_itself(self):
        # Two spellings of one directory -- a short 8.3 name on Windows, a
        # trailing separator, a symlink -- must not manufacture a duplicate.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a = self._root(base, "a")
            self._state(a, "T-1", "doubao", "2026-12-08T10:00:00+00:00")
            answer = join_target.audit([a, Path(str(a) + os.sep), a])
            self.assertEqual(answer["verdict"], "SINGLE")
            self.assertEqual(answer["duplicates"], [])
            self.assertEqual(len(answer["roots"]), 1)

    def test_auditing_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a, b = self._root(base, "a"), self._root(base, "b")
            self._state(a, "T-1", "doubao", "2026-12-08T10:00:00+00:00")
            self._state(b, "T-1", "qoder", "2026-12-09T01:00:00+00:00")
            before = sorted(p.name for p in base.rglob("*"))
            join_target.audit([a, b])
            self.assertEqual(before, sorted(p.name for p in base.rglob("*")))


if __name__ == "__main__":
    unittest.main()
