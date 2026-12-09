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


if __name__ == "__main__":
    unittest.main()
