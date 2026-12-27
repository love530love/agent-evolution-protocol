"""R19 G3 acceptance: deterministic chunk transport state machine and serialized CAS."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_evolution_protocol.coordination import review_transport as rt

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PKG = "a" * 64
H1 = "1" * 64
H2 = "2" * 64
H3 = "3" * 64
VERDICT = "总体判断：方向成立。\n" + ("详细论证内容。" * 20) + "\n结论：允许推进。"


def run_cli(args, cwd=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-B", "-m", "agent_evolution_protocol", *args],
        cwd=str(cwd or ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )


class InitAndValidationTests(unittest.TestCase):
    def test_init_state_shape_and_validation(self):
        state = rt.init_state("R19", PKG, 2)
        self.assertEqual(state["schema"], rt.SCHEMA)
        self.assertEqual(state["revision"], 0)
        self.assertEqual(state["overall_state"], "ACTIVE")
        self.assertEqual([c["index"] for c in state["chunks"]], [1, 2])
        self.assertTrue(all(c["state"] == "PENDING" for c in state["chunks"]))
        self.assertEqual(rt.validate_state(state), state)
        for bad in (("", PKG, 2), ("R19", "A" * 64, 2), ("R19", PKG, 0), ("R19", PKG, True)):
            with self.subTest(bad=bad):
                with self.assertRaises(rt.ReviewTransportError):
                    rt.init_state(*bad)

    def test_corrupt_and_missing_state_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            with self.assertRaises(rt.ReviewTransportError) as ctx:
                rt.load_state_file(missing)
            self.assertEqual(ctx.exception.reason, "state_missing")
            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{not json", encoding="utf-8")
            with self.assertRaises(rt.ReviewTransportError) as ctx:
                rt.load_state_file(corrupt)
            self.assertEqual(ctx.exception.reason, "invalid_state")
            bad_schema = Path(tmp) / "bad_schema.json"
            bad_schema.write_text(json.dumps({"schema": "wrong"}), encoding="utf-8")
            with self.assertRaises(rt.ReviewTransportError):
                rt.load_state_file(bad_schema)


class MarkSentTests(unittest.TestCase):
    def test_sent_idempotence_conflict_and_bounds(self):
        state = rt.init_state("R19", PKG, 2)
        r = rt.mark_sent(state, 1, H1)
        self.assertTrue(r["ok"])
        self.assertTrue(r["changed"])
        self.assertEqual(r["state"]["revision"], 1)
        self.assertEqual(r["state"]["chunks"][0]["state"], "SENT")
        again = rt.mark_sent(r["state"], 1, H1)
        self.assertTrue(again["ok"])
        self.assertFalse(again["changed"])
        self.assertEqual(again["reason"], "already_sent")
        self.assertEqual(again["state"]["revision"], 1)
        conflict = rt.mark_sent(r["state"], 1, H2)
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason"], "conflicting_chunk_digest")
        self.assertEqual(conflict["state"]["revision"], 1)
        self.assertEqual(rt.mark_sent(state, 0, H1)["reason"], "invalid_index")
        self.assertEqual(rt.mark_sent(state, 3, H1)["reason"], "invalid_index")
        self.assertEqual(rt.mark_sent(state, 1, "bad")["reason"], "invalid_chunk_digest")
        self.assertEqual(rt.mark_sent(state, 1, "A" * 64)["reason"], "invalid_chunk_digest")

    def test_invalid_transition_after_ack_or_finalize(self):
        state = rt.init_state("R19", PKG, 1)
        sent = rt.mark_sent(state, 1, H1)["state"]
        acked = rt.mark_acked(sent, 1, "收到 1/1")["state"]
        self.assertEqual(rt.mark_sent(acked, 1, H1)["reason"], "invalid_transition")
        finalized = rt.finalize_with_verdict(acked, VERDICT, ["总体判断", "结论"], min_chars=20)["state"]
        self.assertEqual(rt.mark_sent(finalized, 1, H1)["reason"], "already_finalized")
        self.assertEqual(rt.mark_acked(finalized, 1, "收到 1/1")["reason"], "already_finalized")


class MarkAckedTests(unittest.TestCase):
    def test_ack_requires_sent_marker_and_length_limit(self):
        state = rt.init_state("R19", PKG, 2)
        self.assertEqual(rt.mark_acked(state, 1, "收到 1/2")["reason"], "chunk_not_sent")
        sent = rt.mark_sent(state, 1, H1)["state"]
        self.assertEqual(rt.mark_acked(sent, 1, "收到 2/2")["reason"], "invalid_ack")
        self.assertEqual(rt.mark_acked(sent, 1, "好的")["reason"], "invalid_ack")
        too_long = "收到 1/2 " + "x" * 60
        self.assertEqual(rt.mark_acked(sent, 1, too_long)["reason"], "ack_too_long")
        ok = rt.mark_acked(sent, 1, " 收到 1/2 ")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["state"]["chunks"][0]["state"], "ACKED")
        self.assertEqual(ok["state"]["chunks"][0]["ack_text"], "收到 1/2")
        self.assertEqual(ok["state"]["revision"], 2)
        again = rt.mark_acked(ok["state"], 1, "收到 1/2")
        self.assertTrue(again["ok"])
        self.assertFalse(again["changed"])
        self.assertEqual(again["reason"], "already_acked")
        self.assertEqual(rt.mark_acked(ok["state"], 1, "收到 1/2 ok")["reason"], "conflicting_ack")

    def test_negative_or_decorated_ack_text_is_rejected(self):
        state = rt.init_state("R19", PKG, 2)
        sent = rt.mark_sent(state, 1, H1)["state"]
        for bad in ("未收到 1/2", "尚未收到 1/2", "实际上没有收到 1/2", "收到 1/2，但内容不完整",
                    "收到 1/2 ok", "prefix 收到 1/2", "收到 2/2", "收到 1/3"):
            with self.subTest(bad=bad):
                result = rt.mark_acked(sent, 1, bad)
                self.assertFalse(result["ok"])
                self.assertEqual(result["reason"], "invalid_ack")
                self.assertEqual(result["state"]["revision"], 1)
                self.assertEqual(result["state"]["chunks"][0]["state"], "SENT")

    def test_out_of_order_ack_for_sent_chunks_is_allowed(self):
        state = rt.init_state("R19", PKG, 2)
        state = rt.mark_sent(state, 1, H1)["state"]
        state = rt.mark_sent(state, 2, H2)["state"]
        ack2 = rt.mark_acked(state, 2, "收到 2/2")
        self.assertTrue(ack2["ok"])
        ack1 = rt.mark_acked(ack2["state"], 1, "收到 1/2")
        self.assertTrue(ack1["ok"])
        self.assertEqual([c["state"] for c in ack1["state"]["chunks"]], ["ACKED", "ACKED"])


class FinalizeTests(unittest.TestCase):
    def test_semantic_convergence_marks_unacked_sent_chunks_superseded(self):
        state = rt.init_state("R19", PKG, 2)
        state = rt.mark_sent(state, 1, H1)["state"]
        state = rt.mark_sent(state, 2, H2)["state"]
        acked = rt.mark_acked(state, 1, "收到 1/2")["state"]
        result = rt.finalize_with_verdict(acked, VERDICT, ["总体判断", "结论"], min_chars=20)
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "finalized")
        self.assertEqual(result["superseded_chunks"], 1)
        final = result["state"]
        self.assertEqual(final["overall_state"], "FINALIZED")
        self.assertEqual(final["chunks"][0]["state"], "ACKED")
        self.assertEqual(final["chunks"][1]["state"], "SUPERSEDED_BY_FINAL")
        self.assertEqual(final["chunks"][1]["superseded_by_final_sha256"], final["verdict_sha256"])
        self.assertEqual(final["finalized_by"], rt.FINALIZED_BY)
        self.assertEqual(final["convergence_reason"], rt.CONVERGENCE_REASON)
        self.assertEqual(final["revision"], 4)
        rt.validate_state(final)

        again = rt.finalize_with_verdict(final, VERDICT, ["总体判断", "结论"], min_chars=20)
        self.assertTrue(again["ok"])
        self.assertFalse(again["changed"])
        self.assertEqual(again["reason"], "already_finalized")
        self.assertEqual(again["state"]["revision"], 4)
        conflict = rt.finalize_with_verdict(final, VERDICT + "x", ["总体判断", "结论"], min_chars=20)
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason"], "conflicting_final_verdict")

    def test_finalize_rejects_pending_short_missing_or_out_of_order_markers(self):
        state = rt.init_state("R19", PKG, 2)
        state = rt.mark_sent(state, 1, H1)["state"]
        pending = rt.finalize_with_verdict(state, VERDICT, ["总体判断", "结论"], min_chars=20)
        self.assertFalse(pending["ok"])
        self.assertEqual(pending["reason"], "chunks_not_sent")

        both = rt.mark_sent(state, 2, H2)["state"]
        short = rt.finalize_with_verdict(both, "太短", ["总体判断"], min_chars=20)
        self.assertEqual(short["reason"], "incomplete_verdict")
        missing = rt.finalize_with_verdict(both, VERDICT, ["总体判断", "不存在的章节"], min_chars=20)
        self.assertEqual(missing["reason"], "incomplete_verdict")
        wrong_order = rt.finalize_with_verdict(both, VERDICT, ["结论", "总体判断"], min_chars=20)
        self.assertEqual(wrong_order["reason"], "incomplete_verdict")
        bad_args = rt.finalize_with_verdict(both, VERDICT, [], min_chars=20)
        self.assertEqual(bad_args["reason"], "invalid_arguments")
        self.assertEqual(both["revision"], 2)
        self.assertEqual([c["state"] for c in both["chunks"]], ["SENT", "SENT"])

    def test_crlf_and_lf_verdicts_hash_identically(self):
        state = rt.init_state("R19", PKG, 1)
        state = rt.mark_sent(state, 1, H1)["state"]
        lf = VERDICT.replace("\n", "\n")
        crlf = VERDICT.replace("\n", "\r\n")
        r1 = rt.finalize_with_verdict(state, lf, ["总体判断", "结论"], min_chars=20)
        r2 = rt.finalize_with_verdict(state, crlf, ["总体判断", "结论"], min_chars=20)
        self.assertEqual(r1["state"]["verdict_sha256"], r2["state"]["verdict_sha256"])


class StateFileCasTests(unittest.TestCase):
    def test_update_requires_expected_revision_and_writes_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            created = rt.create_state_file(path, tag_prefix="R19", package_sha256=PKG, total_chunks=2)
            self.assertTrue(created["ok"])
            self.assertTrue(path.exists())
            with self.assertRaises(rt.ReviewTransportError) as ctx:
                rt.create_state_file(path, tag_prefix="R19", package_sha256=PKG, total_chunks=2)
            self.assertEqual(ctx.exception.reason, "state_exists")

            with self.assertRaises(TypeError):
                rt.update_state_file(path, lambda s: rt.mark_sent(s, 1, H1))

            conflict = rt.update_state_file(
                path, lambda s: rt.mark_sent(s, 1, H1), expected_revision=7)
            self.assertFalse(conflict["ok"])
            self.assertEqual(conflict["reason"], "revision_conflict")
            self.assertEqual(rt.load_state_file(path)["revision"], 0)

            ok = rt.update_state_file(
                path, lambda s: rt.mark_sent(s, 1, H1), expected_revision=0)
            self.assertTrue(ok["ok"])
            self.assertEqual(rt.load_state_file(path)["revision"], 1)
            self.assertEqual(rt.load_state_file(path)["chunks"][0]["chunk_sha256"], H1)

            idem = rt.update_state_file(
                path, lambda s: rt.mark_sent(s, 1, H1), expected_revision=1)
            self.assertTrue(idem["ok"])
            self.assertFalse(idem["changed"])
            self.assertEqual(rt.load_state_file(path)["revision"], 1)

    def test_atomic_replace_failure_leaves_previous_state_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            rt.create_state_file(path, tag_prefix="R19", package_sha256=PKG, total_chunks=1)
            before = path.read_bytes()
            with patch.object(rt, "_atomic_replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    rt.update_state_file(
                        path, lambda s: rt.mark_sent(s, 1, H1), expected_revision=0)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(rt.load_state_file(path)["revision"], 0)

    def test_cli_end_to_end_and_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "state.json"
            verdict_path = Path(tmp) / "verdict.txt"
            verdict_path.write_text(VERDICT, encoding="utf-8")
            proc = run_cli(["coord-review-state", "init", "--state", str(path), "--tag-prefix", "R19",
                            "--package-sha256", PKG, "--total-chunks", "2"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = run_cli(["coord-review-state", "sent", "--state", str(path), "--index", "1",
                            "--chunk-sha256", H1, "--expected-revision", "0"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = run_cli(["coord-review-state", "sent", "--state", str(path), "--index", "2",
                            "--chunk-sha256", H2, "--expected-revision", "1"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = run_cli(["coord-review-state", "ack", "--state", str(path), "--index", "1",
                            "--ack-text", "收到 1/2", "--expected-revision", "2"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = run_cli(["coord-review-state", "finalize", "--state", str(path),
                            "--verdict-file", str(verdict_path),
                            "--required-marker", "总体判断", "--required-marker", "结论",
                            "--min-chars", "20", "--expected-revision", "3"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["state"]["overall_state"], "FINALIZED")
            self.assertEqual(payload["state"]["chunks"][1]["state"], "SUPERSEDED_BY_FINAL")

            proc = run_cli(["coord-review-state", "sent", "--state", str(path), "--index", "1",
                            "--chunk-sha256", H1, "--expected-revision", "4"])
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(json.loads(proc.stdout)["reason"], "already_finalized")

            proc = run_cli(["coord-review-state", "sent", "--state", str(path), "--index", "1",
                            "--chunk-sha256", H1])
            self.assertEqual(proc.returncode, 2)
            proc = run_cli(["coord-review-state", "sent", "--state", str(Path(tmp) / "missing.json"),
                            "--index", "1", "--chunk-sha256", H1, "--expected-revision", "0"])
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(json.loads(proc.stdout)["reason"], "state_missing")

    def test_lock_timeout_is_bounded_and_leaves_state_unchanged(self):
        holder_script = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "from agent_evolution_protocol.coordination import review_transport as rt\n"
            "with rt._state_lock(Path(sys.argv[1]), timeout=5.0):\n"
            "    print('READY', flush=True)\n"
            "    time.sleep(1.5)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            rt.create_state_file(path, tag_prefix="R19", package_sha256=PKG, total_chunks=1)
            env = os.environ.copy()
            env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
            env["PYTHONIOENCODING"] = "utf-8"
            holder = subprocess.Popen(
                [sys.executable, "-B", "-c", holder_script, str(path)],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                ready = holder.stdout.readline().strip()
                self.assertEqual(ready, "READY", holder.stderr.read() if ready != "READY" else "")
                with self.assertRaises(rt.ReviewTransportError) as ctx:
                    rt.update_state_file(path, lambda s: rt.mark_sent(s, 1, H1),
                                         expected_revision=0, lock_timeout=0.05)
                self.assertEqual(ctx.exception.reason, "lock_timeout")
                self.assertEqual(rt.load_state_file(path)["revision"], 0)
            finally:
                holder.communicate(timeout=30)
            self.assertEqual(holder.returncode, 0)

    def test_corrupt_state_file_is_never_overwritten_by_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{corrupt", encoding="utf-8")
            before = path.read_bytes()
            proc = run_cli(["coord-review-state", "sent", "--state", str(path), "--index", "1",
                            "--chunk-sha256", H1, "--expected-revision", "0"])
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(json.loads(proc.stdout)["reason"], "invalid_state")
            self.assertEqual(path.read_bytes(), before)

    def test_two_processes_same_revision_at_most_one_wins_without_lost_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            rt.create_state_file(path, tag_prefix="R19", package_sha256=PKG, total_chunks=2)
            env = os.environ.copy()
            env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
            commands = [
                [sys.executable, "-B", "-m", "agent_evolution_protocol", "coord-review-state",
                 "sent", "--state", str(path), "--index", "1", "--chunk-sha256", digest,
                 "--expected-revision", "0"]
                for digest in (H1, H2)
            ]
            procs = [subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for cmd in commands]
            outputs = [proc.communicate(timeout=120) for proc in procs]
            results = [(proc.returncode, json.loads(out[0])) for proc, out in zip(procs, outputs)]
            codes = sorted(code for code, _ in results)
            self.assertEqual(codes, [0, 1], results)
            winner_digest = None
            for code, payload in results:
                if code == 0:
                    self.assertTrue(payload["ok"])
                    winner_digest = payload["state"]["chunks"][0]["chunk_sha256"]
                else:
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["reason"], "revision_conflict")
            final = rt.load_state_file(path)
            self.assertEqual(final["revision"], 1)
            self.assertEqual(final["chunks"][0]["state"], "SENT")
            self.assertEqual(final["chunks"][0]["chunk_sha256"], winner_digest)
            self.assertIn(winner_digest, (H1, H2))
            self.assertEqual(final["chunks"][1]["state"], "PENDING")

    def test_nonfinite_and_invalid_lock_timeout_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            rt.create_state_file(path, tag_prefix="R19", package_sha256=PKG, total_chunks=1)
            for bad in (float("inf"), float("-inf"), float("nan"), -1, "1", True):
                with self.assertRaises(rt.ReviewTransportError) as ctx:
                    rt.update_state_file(path, lambda s: rt.mark_sent(s, 1, H1),
                                         expected_revision=0, lock_timeout=bad)
                self.assertEqual(ctx.exception.reason, "invalid_arguments")
            self.assertEqual(rt.load_state_file(path)["revision"], 0)

    def test_non_contention_os_error_is_lock_failed_without_retry(self):
        import errno
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            rt.create_state_file(path, tag_prefix="R19", package_sha256=PKG, total_chunks=1)
            target = "fcntl.flock" if os.name != "nt" else "msvcrt.locking"
            with patch.object(rt, "_lock_contention", return_value=False), \
                    patch(target, side_effect=OSError(errno.EIO, "device error")):
                with self.assertRaises(rt.ReviewTransportError) as ctx:
                    rt.update_state_file(path, lambda s: rt.mark_sent(s, 1, H1),
                                         expected_revision=0, lock_timeout=5.0)
            self.assertEqual(ctx.exception.reason, "lock_failed")
            self.assertEqual(rt.load_state_file(path)["revision"], 0)

    def test_lock_contention_classifier_distinguishes_contention(self):
        import errno
        self.assertTrue(rt._lock_contention(OSError(errno.EACCES, "locked")))
        self.assertTrue(rt._lock_contention(OSError(errno.EAGAIN, "locked")))
        self.assertFalse(rt._lock_contention(OSError(errno.EIO, "device error")))
        if os.name == "nt":
            from types import SimpleNamespace
            self.assertTrue(rt._lock_contention(SimpleNamespace(errno=None, winerror=33)))
            self.assertTrue(rt._lock_contention(SimpleNamespace(errno=None, winerror=170)))
            self.assertFalse(rt._lock_contention(SimpleNamespace(errno=None, winerror=6)))


if __name__ == "__main__":
    unittest.main()
