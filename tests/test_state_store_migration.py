"""Tests for TASK-001A commit 2 caller migration (v0.7.26).

Covers the migrated call sites: ``cli.atomic_write`` / ``atomic_write_json``,
``cli.coord_task_state``, ``wake_daemon.save_state``,
``coord_supervisor._save_state`` and the conversation-journal cursor write.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    conversation_journal,
    coord_supervisor,
    state_store,
    wake_daemon,
)
from agent_evolution_protocol.coordination.foundation.errors import StorageError

WORKTREE = Path(__file__).resolve().parents[1]


_ATOMIC_WRITER = """
import sys
from agent_evolution_protocol import cli

target = sys.argv[1]
worker = int(sys.argv[2])
rounds = int(sys.argv[3])
for index in range(rounds):
    cli.atomic_write_json(target, {"worker": worker, "round": index, "text": "数据"})
    if index % 3 == 0:
        cli.atomic_write(target, cli.canonical({"worker": worker, "round": index}))
print("ok")
"""

_TASK_STATE_WRITER = """
import contextlib
import io
import sys
from types import SimpleNamespace
from agent_evolution_protocol import cli

root = sys.argv[1]
worker = int(sys.argv[2])
rounds = int(sys.argv[3])
args = SimpleNamespace(
    coord_root=root, agent="codex", task="T-MIGRATE", phase="working",
    goal="worker-%d" % worker, evidence=[], blocked_reason="",
    next_action="", wake_phrase="", human_required=False, stale_after_hours=12,
)
with contextlib.redirect_stdout(io.StringIO()):
    for _ in range(rounds):
        cli.coord_task_state(args)
print("ok")
"""


def _state_args(root: Path, *, agent: str = "codex", task: str = "T1",
                phase: str = "working", goal: str = "migrated") -> SimpleNamespace:
    return SimpleNamespace(
        coord_root=root, agent=agent, task=task, phase=phase, goal=goal,
        evidence=[], blocked_reason="", next_action="", wake_phrase="",
        human_required=False, stale_after_hours=12,
    )


class _MigrationCase(unittest.TestCase):
    def setUp(self) -> None:
        state_store.reset_lock_stack()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        state_store.reset_lock_stack()

    def _write_claim(self, root: Path, task: str, agent: str) -> Path:
        claim = root / "claims" / task / "owner.json"
        claim.parent.mkdir(parents=True, exist_ok=True)
        claim.write_text(json.dumps({"task": task, "agent": agent}), encoding="utf-8")
        return claim

    def _run_workers(self, script: str, argv_per_worker: list[list[str]]) -> None:
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        processes = [
            subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", script, *argv],
                cwd=str(WORKTREE), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for argv in argv_per_worker
        ]
        for process in processes:
            stdout, stderr = process.communicate(timeout=60)
            self.assertEqual(
                process.returncode, 0,
                f"worker failed: stdout={stdout!r} stderr={stderr!r}")


class TestCliAtomicWriteMigration(_MigrationCase):
    def test_concurrent_processes_write_valid_json_without_tmp_leftovers(self) -> None:
        target = self.tmp / "data" / "state.json"
        self._run_workers(
            _ATOMIC_WRITER,
            [[str(target), str(worker), "25"] for worker in range(3)],
        )
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertIn(payload["worker"], {0, 1, 2})
        self.assertIn(payload["round"], set(range(25)))
        leftovers = [p.name for p in target.parent.iterdir()
                     if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_foreign_fixed_tmp_is_untouched(self) -> None:
        target = self.tmp / "data" / "state.json"
        target.parent.mkdir(parents=True)
        fixed = target.with_name(target.name + ".tmp")
        fixed.write_text("foreign fixed-tmp sentinel", encoding="utf-8")

        cli.atomic_write_json(target, {"ok": True})

        self.assertEqual(fixed.read_text(encoding="utf-8"),
                         "foreign fixed-tmp sentinel")
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"ok": True})
        self.assertEqual(
            sorted(p.name for p in target.parent.iterdir()
                   if p.name.endswith(".tmp")),
            [fixed.name],
        )

    def test_failed_replace_keeps_original_and_removes_tmp(self) -> None:
        target = self.tmp / "data" / "state.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps({"original": True}), encoding="utf-8")

        with mock.patch(
            "agent_evolution_protocol.coordination.foundation.io.os.replace",
            side_effect=OSError("replace failed"),
        ):
            with self.assertRaises(StorageError):
                cli.atomic_write_json(target, {"new": True})

        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"original": True})
        self.assertEqual(
            [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")],
            [],
        )

    def test_cleanup_failure_does_not_mask_primary_exception(self) -> None:
        target = self.tmp / "data" / "state.json"
        target.parent.mkdir(parents=True)
        target.write_text("original", encoding="utf-8")

        with mock.patch(
            "agent_evolution_protocol.coordination.foundation.io.os.replace",
            side_effect=OSError("primary replace failure"),
        ), mock.patch.object(Path, "unlink", side_effect=OSError("cleanup failure")):
            with self.assertRaises(StorageError) as caught:
                cli.atomic_write(target, b"new")

        self.assertIn("primary replace failure", str(caught.exception))
        self.assertEqual(target.read_text(encoding="utf-8"), "original")


class TestCoordTaskStateMigration(_MigrationCase):
    def test_owner_read_and_task_state_write_happen_inside_l3_lock(self) -> None:
        root = (self.tmp / "coord").resolve()
        self._write_claim(root, "T1", "codex")
        lock_calls: list[tuple[Path, str]] = []
        read_levels: list[tuple[int, ...]] = []
        write_calls: list[tuple[tuple[int, ...], Path, str]] = []
        original_lock = state_store.state_lock
        original_write = state_store.write_json_state
        original_read = cli.read_json

        @contextlib.contextmanager
        def wrapped_lock(lock_root, domain="state", *, timeout=None):
            lock_calls.append((Path(lock_root).resolve(), domain))
            with original_lock(lock_root, domain, timeout=timeout):
                yield

        def wrapped_read(path):
            read_levels.append(state_store.current_levels())
            return original_read(path)

        def wrapped_write(path, data, **kwargs):
            write_calls.append((
                state_store.current_levels(),
                Path(kwargs.get("root")).resolve(),
                kwargs.get("domain"),
            ))
            return original_write(path, data, **kwargs)

        with mock.patch.object(state_store, "state_lock", wrapped_lock), \
                mock.patch.object(state_store, "write_json_state", wrapped_write), \
                mock.patch.object(cli, "read_json", wrapped_read):
            with contextlib.redirect_stdout(io.StringIO()):
                cli.coord_task_state(_state_args(root, task="T1", goal="inside-lock"))

        self.assertTrue(lock_calls)
        self.assertTrue(all(call == (root, "state") for call in lock_calls))
        self.assertEqual(read_levels, [(3,)])
        self.assertEqual(len(write_calls), 1)
        levels, call_root, domain = write_calls[0]
        self.assertEqual(levels, (3,))
        self.assertEqual(call_root, root)
        self.assertEqual(domain, "state")
        self.assertTrue((root / "state" / ".lock").exists())
        self.assertEqual(
            json.loads((root / "task_states" / "T1.json").read_text(encoding="utf-8"))["goal"],
            "inside-lock",
        )
        self.assertEqual(list(root.rglob("*.tmp")), [])

    def test_stale_owner_and_incomplete_claim_still_rejected(self) -> None:
        root = self.tmp / "coord"
        self._write_claim(root, "T1", "codex")
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(cli.ProtocolError, "TASK_CLAIM_CONFLICT"):
                cli.coord_task_state(_state_args(root, agent="qoder", task="T1"))
        self.assertFalse((root / "task_states" / "T1.json").exists())

        (root / "claims" / "T2").mkdir(parents=True)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(cli.ProtocolError, "TASK_CLAIM_PENDING"):
                cli.coord_task_state(_state_args(root, task="T2"))
        self.assertFalse((root / "task_states" / "T2.json").exists())
        self.assertEqual(list(root.rglob("*.tmp")), [])

    def test_concurrent_processes_leave_valid_task_state_without_tmp(self) -> None:
        root = self.tmp / "coord"
        self._write_claim(root, "T-MIGRATE", "codex")
        self._run_workers(
            _TASK_STATE_WRITER,
            [[str(root), str(worker), "15"] for worker in range(3)],
        )
        payload = json.loads(
            (root / "task_states" / "T-MIGRATE.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["task"], "T-MIGRATE")
        self.assertEqual(payload["owner"], "codex")
        self.assertEqual(payload["phase"], "working")
        self.assertIn(payload["goal"], {"worker-0", "worker-1", "worker-2"})
        self.assertEqual(list(root.rglob("*.tmp")), [])


class TestDaemonAndSupervisorStateMigration(_MigrationCase):
    def test_wake_daemon_save_state_routes_through_state_store(self) -> None:
        root = self.tmp / "coord"
        root.mkdir()
        state = {"schema": wake_daemon.WATCH_SCHEMA,
                 "agents": {"qoder": {"handled": ["event-1"]}}}
        calls: list[tuple[Path, Path, str]] = []
        original = state_store.write_json_state

        def wrapped(path, data, **kwargs):
            calls.append((Path(path), Path(kwargs["root"]), kwargs.get("domain")))
            return original(path, data, **kwargs)

        with mock.patch.object(state_store, "write_json_state", wrapped):
            wake_daemon.save_state(root, state)

        self.assertEqual(len(calls), 1)
        path, call_root, domain = calls[0]
        self.assertEqual(path, wake_daemon.state_path(root))
        self.assertEqual(call_root.resolve(), root.resolve())
        self.assertEqual(domain, "state")
        self.assertEqual(
            json.loads(wake_daemon.state_path(root).read_text(encoding="utf-8")),
            state,
        )
        self.assertTrue((root / "state" / ".lock").exists())
        self.assertEqual(list(root.rglob("*.tmp")), [])

    def test_coord_supervisor_save_state_routes_through_state_store(self) -> None:
        root = (self.tmp / "coord").resolve()
        root.mkdir()
        supervisor = coord_supervisor.Supervisor(
            root, workspace=self.tmp, enable_cockpit=False,
            enable_evolution=False, stream=io.StringIO())
        calls: list[tuple[Path, Path, str]] = []
        original = state_store.write_json_state

        def wrapped(path, data, **kwargs):
            calls.append((Path(path), Path(kwargs["root"]), kwargs.get("domain")))
            return original(path, data, **kwargs)

        with mock.patch.object(state_store, "write_json_state", wrapped):
            supervisor._save_state()

        self.assertEqual(len(calls), 1)
        path, call_root, domain = calls[0]
        self.assertEqual(path, coord_supervisor.state_path(root))
        self.assertEqual(call_root.resolve(), root.resolve())
        self.assertEqual(domain, "state")
        payload = json.loads(
            coord_supervisor.state_path(root).read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], coord_supervisor.STATE_SCHEMA)
        self.assertTrue(payload["updated_at"])
        self.assertTrue((root / "state" / ".lock").exists())
        self.assertEqual(list(root.rglob("*.tmp")), [])


class TestConversationJournalMigration(_MigrationCase):
    def test_append_is_unchanged_and_acknowledge_cursor_uses_state_lock(self) -> None:
        root = self.tmp / "coord"
        event = conversation_journal.append_event(
            root, room="test", actor="qoder", source="test", kind="message", text="hi")
        self.assertTrue(
            (conversation_journal.archive_root(root) / "events" /
             f"{event['id']}.json").is_file())
        self.assertEqual(list(root.rglob("*.tmp")), [])

        second = conversation_journal.append_event(
            root, room="test", actor="qoder", source="test", kind="message", text="bye")
        with contextlib.redirect_stdout(io.StringIO()):
            conversation_journal.acknowledge(root, agent="qoder", through=second["id"])
        self.assertEqual(conversation_journal.cursor_for(root, "qoder"), second["id"])
        self.assertTrue((root / "state" / ".lock").exists())
        with self.assertRaisesRegex(ValueError, "backwards"):
            conversation_journal.acknowledge(root, agent="qoder", through=event["id"])
        self.assertEqual(list(root.rglob("*.tmp")), [])


class TestCliAtomicWriteByteExact(_MigrationCase):
    def test_atomic_write_is_byte_exact_on_windows(self) -> None:
        # Original atomic_write wrote raw bytes; text mode on Windows would
        # translate \n to \r\n and change file hashes across platforms.
        target = self.tmp / "raw" / "lf.txt"
        cli.atomic_write(target, b"line1\nline2\n")
        self.assertEqual(target.read_bytes(), b"line1\nline2\n")

    def test_atomic_write_keeps_crlf_and_non_utf8_bytes(self) -> None:
        crlf = self.tmp / "raw" / "crlf.txt"
        cli.atomic_write(crlf, b"a\r\nb\r\n")
        self.assertEqual(crlf.read_bytes(), b"a\r\nb\r\n")
        binary = self.tmp / "raw" / "bin.dat"
        cli.atomic_write(binary, b"\xff\xfe\x00raw")
        self.assertEqual(binary.read_bytes(), b"\xff\xfe\x00raw")
        self.assertEqual(list(self.tmp.rglob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
