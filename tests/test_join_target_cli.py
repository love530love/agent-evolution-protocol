"""CLI-level guarantees for "where does this project join?".

These exercise the real parser and the real handlers, because the failure being
designed out was a *packet* that looked authoritative -- a unit test of the
resolver alone would not have caught it.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import join_target


def make_layout(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for marker in join_target.LAYOUT_MARKERS:
        (root / marker).mkdir(exist_ok=True)
    return root


def run(argv: list[str]) -> dict:
    args = cli.build_parser().parse_args(argv)
    with redirect_stdout(StringIO()) as output:
        args.func(args)
    return json.loads(output.getvalue())


class JoinWhereCliTest(unittest.TestCase):
    def test_the_parser_knows_the_command(self):
        args = cli.build_parser().parse_args(["coord-join-where", "--task", "T-1"])
        self.assertEqual(args.task, "T-1")
        self.assertFalse(args.strict)

    def test_an_empty_project_is_reported_absent_and_strict_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            answer = run(["coord-join-where", "--workspace", str(workspace), "--task", "T-1"])
            self.assertEqual(answer["verdict"], "ABSENT")
            self.assertEqual(answer["source"], "default")
            self.assertFalse(answer["usable"])
            args = cli.build_parser().parse_args(
                ["coord-join-where", "--workspace", str(workspace), "--strict"])
            with redirect_stdout(StringIO()), self.assertRaises(SystemExit) as caught:
                args.func(args)
            self.assertEqual(caught.exception.code, 1)

    def test_a_declared_root_is_reported_with_its_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace, shared = Path(temporary) / "ws", Path(temporary) / "shared"
            workspace.mkdir()
            make_layout(shared)
            (shared / "task_states" / "T-1.json").write_text("{}", encoding="utf-8")
            run(["coord-join-declare", "--workspace", str(workspace),
                 "--coord-root", str(shared), "--task", "T-1",
                 "--actor", "tester", "--note", "shared team root", "--apply"])
            answer = run(["coord-join-where", "--workspace", str(workspace), "--task", "T-1"])
            self.assertEqual(answer["source"], "declared_join")
            self.assertEqual(answer["verdict"], "READY")
            self.assertTrue(answer["task_present"])

    def test_strict_passes_on_a_ready_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            make_layout(workspace / "coordination")
            args = cli.build_parser().parse_args(
                ["coord-join-where", "--workspace", str(workspace), "--strict"])
            with redirect_stdout(StringIO()):
                args.func(args)  # must not raise

    def test_the_command_is_read_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            run(["coord-join-where", "--workspace", str(workspace)])
            self.assertEqual([], list(workspace.iterdir()))


class JoinDeclareCliTest(unittest.TestCase):
    def test_declaring_an_absent_root_is_a_protocol_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            args = cli.build_parser().parse_args(
                ["coord-join-declare", "--workspace", str(workspace),
                 "--coord-root", str(workspace / "missing"), "--actor", "tester",
                 "--note", "why", "--apply"])
            with redirect_stdout(StringIO()), self.assertRaises(cli.ProtocolError):
                args.func(args)

    def test_a_task_without_state_there_cannot_be_declared(self):
        """The guard that stops "join there" from becoming "start a twin"."""
        with tempfile.TemporaryDirectory() as temporary:
            workspace, shared = Path(temporary) / "ws", Path(temporary) / "shared"
            workspace.mkdir()
            make_layout(shared)
            args = cli.build_parser().parse_args(
                ["coord-join-declare", "--workspace", str(workspace),
                 "--coord-root", str(shared), "--task", "LANXIAONIU-IP-VI-20261209",
                 "--actor", "qoder", "--note", "looks like the team root", "--apply"])
            with redirect_stdout(StringIO()), self.assertRaises(cli.ProtocolError) as caught:
                args.func(args)
            self.assertIn("no state", str(caught.exception))
            self.assertFalse((workspace / join_target.JOIN_FILE).exists())

    def test_preview_then_apply(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace, shared = Path(temporary) / "ws", Path(temporary) / "shared"
            workspace.mkdir()
            make_layout(shared)
            preview = run(["coord-join-declare", "--workspace", str(workspace),
                           "--coord-root", str(shared), "--actor", "tester",
                           "--note", "shared team root"])
            self.assertEqual(preview["status"], "PLAN_ONLY")
            self.assertFalse((workspace / join_target.JOIN_FILE).exists())
            applied = run(["coord-join-declare", "--workspace", str(workspace),
                           "--coord-root", str(shared), "--actor", "tester",
                           "--note", "shared team root", "--apply"])
            self.assertEqual(applied["status"], "DECLARED")
            self.assertTrue((workspace / join_target.JOIN_FILE).is_file())


class ConfiguredRootHonoursDeclarationTests(unittest.TestCase):
    @staticmethod
    def status_args(workspace: Path, coord_root=None):
        from types import SimpleNamespace
        return SimpleNamespace(workspace=workspace, coord_root=coord_root)

    def test_a_declaration_makes_other_commands_use_that_root(self):
        """Declaring must actually change where commands read, or it is a note."""
        with tempfile.TemporaryDirectory() as temporary:
            workspace, shared = Path(temporary) / "ws", Path(temporary) / "shared"
            workspace.mkdir()
            make_layout(shared)
            join_target.declare(workspace, shared, actor="tester", note="why", apply=True)
            args = self.status_args(workspace)
            self.assertEqual(cli.coord_root(args), shared.resolve())

    def test_a_declaration_whose_target_lost_its_layout_raises_instead_of_falling_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace, shared = Path(temporary) / "ws", Path(temporary) / "shared"
            workspace.mkdir()
            make_layout(shared)
            join_target.declare(workspace, shared, actor="tester", note="why", apply=True)
            for marker in join_target.LAYOUT_MARKERS:
                (shared / marker).rmdir()
            args = self.status_args(workspace)
            with self.assertRaises(cli.ProtocolError) as caught:
                cli.coord_root(args)
            self.assertIn("no longer usable", str(caught.exception))
            self.assertIn("second home for the same task", str(caught.exception))

    def test_an_explicit_root_still_beats_the_declaration(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace, shared, other = (Path(temporary) / "ws", Path(temporary) / "shared",
                                        Path(temporary) / "other")
            workspace.mkdir()
            make_layout(shared)
            make_layout(other)
            join_target.declare(workspace, shared, actor="tester", note="why", apply=True)
            args = self.status_args(workspace, other)
            self.assertEqual(cli.coord_root(args), other.resolve())

    def test_a_workspace_is_recognised_from_a_subdirectory_by_its_declaration(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace, shared = Path(temporary) / "ws", Path(temporary) / "shared"
            workspace.mkdir()
            make_layout(shared)
            join_target.declare(workspace, shared, actor="tester", note="why", apply=True)
            nested = workspace / "a" / "b"
            nested.mkdir(parents=True)
            previous = Path.cwd()
            try:
                import os
                os.chdir(nested)
                from types import SimpleNamespace
                self.assertEqual(cli.workspace_root(SimpleNamespace(workspace=None)),
                                 workspace.resolve())
            finally:
                os.chdir(previous)


class RouteProvenanceTest(unittest.TestCase):
    def route(self, workspace: Path, **extra) -> dict:
        argv = ["route", "--agent", "qoder", "--workspace", str(workspace),
                "--intent", "请加入这个工作区协作"]
        args = cli.build_parser().parse_args(argv)
        for key, value in extra.items():
            setattr(args, key, value)
        with redirect_stdout(StringIO()) as output:
            args.func(args)
        return json.loads(output.getvalue())

    def test_route_names_the_provenance_of_its_coord_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            packet = self.route(Path(temporary))
            self.assertEqual(packet["coord_root_source"], "default")
            self.assertFalse(packet["coord_root_exists"])
            self.assertFalse(packet["coord_root_layout"])
            self.assertEqual(packet["join"]["verdict"], "ABSENT")

    def test_route_refuses_to_look_confident_about_a_root_that_is_not_there(self):
        """The exact 2026-12-09 packet: high confidence, empty root."""
        with tempfile.TemporaryDirectory() as temporary:
            packet = self.route(Path(temporary))
            self.assertTrue(any("not a working coordination root" in item
                                for item in packet["blockers"]),
                            packet["blockers"])
            self.assertTrue(any("coord-join-where" in item for item in packet["blockers"]),
                            packet["blockers"])

    def test_a_real_root_produces_no_join_blocker(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            make_layout(workspace / "coordination")
            packet = self.route(workspace)
            self.assertEqual(packet["coord_root_layout"], True)
            self.assertFalse(any("not a working coordination root" in item
                                 for item in packet["blockers"]), packet["blockers"])


if __name__ == "__main__":
    unittest.main()
