"""v0.8.1 acceptance: read-only governance doctor, error catalog, evidence coverage, review bundle."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_evolution_protocol.cli import build_parser, main
from agent_evolution_protocol.diagnostics import (
    doctor, error_codes, evidence, release_check, review_bundle, verdict_lint,
)

ROOT = Path(__file__).resolve().parents[1]


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=20, shell=False, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


class ErrorCatalogTests(unittest.TestCase):
    def test_catalog_schema_and_stages(self):
        data = error_codes.catalog()
        self.assertEqual(data["schema"], "aep-error-catalog-v1")
        codes = {row["code"] for row in data["codes"]}
        self.assertIn("AEP-G1-004", codes)
        self.assertIn("AEP-DIAG-001", codes)
        for row in data["codes"]:
            self.assertEqual(row["external_side_effect"] in ("none", "uncertain"), True)
            self.assertTrue(row["suggested_action"])

    def test_format_error_redacts_secrets_and_includes_contract(self):
        text = error_codes.format_error(
            "AEP-G1-004", expected="model_id: qwen3",
            observed="api_key: sk-secret-1234", detail="Bearer abcdef.token",
        )
        self.assertIn("AEP-G1-004", text)
        self.assertIn("Expected:", text)
        self.assertIn("Observed:", text)
        self.assertIn("Decision: DENIED", text)
        self.assertIn("Suggested action:", text)
        self.assertIn("No task execution was authorized.", text)
        self.assertNotIn("sk-secret-1234", text)
        self.assertNotIn("abcdef.token", text)
        self.assertIn("<redacted>", text)

    def test_unknown_code_rejected(self):
        with self.assertRaises(KeyError):
            error_codes.format_error("AEP-UNKNOWN-999")

    def test_redact_secret_variants(self):
        samples = (
            "https://admin:s3cr3t@host.invalid/path",
            '{"API_KEY": "sk-abc123", "password": "p@ss"}',
            "--access-token=tok_98765 --client-secret sec_123",
            "AUTHORIZATION=Bearer abc.def.ghi",
            "api_key: sk-1, password: pw-2",
            "token：\u00a0secret_value_3",
        )
        for sample in samples:
            with self.subTest(sample=sample):
                out = error_codes.redact(sample)
                self.assertIn("<redacted>", out)
                for leaked in ("s3cr3t", "sk-abc123", "p@ss", "tok_98765", "sec_123",
                               "abc.def.ghi", "sk-1", "pw-2", "secret_value_3"):
                    self.assertNotIn(leaked, out)


class DoctorTests(unittest.TestCase):
    def test_baseline_doctor_read_only_and_exact_red_lines(self):
        report = doctor.run_doctor(ROOT)
        self.assertEqual(report["schema"], "aep-governance-doctor-v1")
        self.assertTrue(report["read_only"])
        self.assertEqual(report["mutations"], [])
        self.assertIn(report["status"], ("PASS", "WARN"))
        self.assertEqual(report["evidence"]["commit"], _git(ROOT, "rev-parse", "HEAD"))
        self.assertEqual(report["evidence"]["red_line_sha256"], doctor.RED_LINE_BASELINES)
        self.assertEqual(len(report["evidence"]["canonical_schema_sha256"]), 7)
        self.assertEqual(report["summary"]["fail"], 0)
        self.assertEqual(hashlib.sha256((ROOT / "src/agent_evolution_protocol/coordination/safety_gate.py").read_bytes()).hexdigest(),
                         doctor.RED_LINE_BASELINES["src/agent_evolution_protocol/coordination/safety_gate.py"])

    def test_red_line_tamper_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "src/agent_evolution_protocol/coordination/safety_gate.py"
            target = root / rel
            target.parent.mkdir(parents=True)
            target.write_text('SCHEMA = "aep-safety-gate-v1"\n', encoding="utf-8")
            report = doctor.run_doctor(root)
            red = [c for c in report["checks"] if c["name"] == f"red_line:{rel}"]
            self.assertEqual(len(red), 1)
            self.assertEqual(red[0]["status"], "FAIL")
            self.assertEqual(red[0]["code"], "AEP-DIAG-001")
            self.assertEqual(report["status"], "FAIL")

    def test_literal_schema_ast_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "gate.py"
            p.write_text('SCHEMA = "aep-safety-gate-v1"\n', encoding="utf-8")
            self.assertEqual(doctor._literal_schema(p), "aep-safety-gate-v1")
            p.write_text('SCHEMA = "mutated"\n', encoding="utf-8")
            self.assertEqual(doctor._literal_schema(p), "mutated")

    def test_anchor_pointer_integrity(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            pack = b"hello anchor\n"
            pack_sha = __import__("hashlib").sha256(pack).hexdigest()
            manifest = json.dumps({"cross_lane_isolation_proven": False}, sort_keys=True).encode("utf-8")
            (ws / f"sample.{pack_sha}.txt").write_bytes(pack)
            (ws / f"sample.{pack_sha}.manifest.json").write_bytes(manifest)
            (ws / "sample.latest.json").write_text(json.dumps({
                "pack_sha256": pack_sha,
                "manifest_sha256": __import__("hashlib").sha256(manifest).hexdigest(),
            }), encoding="utf-8")
            report = doctor.run_doctor(ROOT, workspace=ws)
            self.assertEqual(report["evidence"]["anchor_pack_pointers"], 1)
            self.assertTrue(any(c["name"] == "anchor_pointer:sample.latest.json" and c["status"] == "PASS"
                                for c in report["checks"]))
            (ws / f"sample.{pack_sha}.txt").write_bytes(b"tampered\n")
            bad = doctor.run_doctor(ROOT, workspace=ws)
            self.assertEqual(bad["status"], "FAIL")
            self.assertTrue(any(c.get("code") == "AEP-G2-002" for c in bad["checks"]))

    def test_git_commands_disable_optional_locks_and_preserve_index(self):
        calls = []
        real_run = subprocess.run

        def spy_run(cmd, *args, **kwargs):
            calls.append((cmd, kwargs.get("env", {})))
            return real_run(cmd, *args, **kwargs)

        original = doctor.subprocess.run
        doctor.subprocess.run = spy_run
        try:
            doctor.run_doctor(ROOT)
        finally:
            doctor.subprocess.run = original
        self.assertTrue(calls)
        for cmd, env in calls:
            self.assertEqual(cmd[:2], ["git", "--no-optional-locks"])
            self.assertEqual(env.get("GIT_OPTIONAL_LOCKS"), "0")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-q")
            _git(repo, "config", "user.email", "test@example.invalid")
            _git(repo, "config", "user.name", "test")
            (repo / "a.txt").write_text("v1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "init")
            index = repo / ".git" / "index"
            before = hashlib.sha256(index.read_bytes()).hexdigest()
            doctor.run_doctor(repo)
            after = hashlib.sha256(index.read_bytes()).hexdigest()
            self.assertEqual(before, after)
            self.assertFalse((repo / ".git" / "index.lock").exists())

    def test_lock_scan_declares_truncation_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(70):
                (root / f"f{i:03d}.lock").write_text("", encoding="utf-8")
            (root / "escape.lock").symlink_to(root / "f000.lock")
            scan = doctor._scan_locks(root)
            self.assertEqual(scan["count"], doctor.LOCK_SCAN_MAX_FILES)
            self.assertTrue(scan["count_truncated"])
            self.assertTrue(scan["truncated"])
            self.assertEqual(scan["max_depth"], doctor.LOCK_SCAN_MAX_DEPTH)
            self.assertEqual(scan["symlinks_skipped"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            nested_root = Path(tmp)
            nested = nested_root / "a" / "b" / "c"
            nested.mkdir(parents=True)
            (nested / "deep.lock").write_text("", encoding="utf-8")
            scan2 = doctor._scan_locks(nested_root)
            self.assertTrue(scan2["depth_pruned"])
            self.assertTrue(scan2["truncated"])

    def test_anchor_pointer_path_boundary_and_symlink_negative_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            outside = Path(tmp) / "outside"
            ws.mkdir()
            outside.mkdir()
            pack = b"anchor text\n"
            pack_sha = hashlib.sha256(pack).hexdigest()
            (outside / f"sample.{pack_sha}.txt").write_bytes(pack)
            (outside / f"sample.{pack_sha}.manifest.json").write_bytes(b"{}")
            # Point at a symlink escaping workspace
            (ws / f"sample.{pack_sha}.txt").symlink_to(outside / f"sample.{pack_sha}.txt")
            (ws / f"sample.{pack_sha}.manifest.json").symlink_to(outside / f"sample.{pack_sha}.manifest.json")
            (ws / "sample.latest.json").write_text(json.dumps({"pack_sha256": pack_sha}), encoding="utf-8")
            report = doctor.run_doctor(ROOT, workspace=ws)
            self.assertEqual(report["status"], "FAIL")
            self.assertTrue(any(c.get("code") == "AEP-G2-001" and "escaped" in c.get("detail", "")
                                for c in report["checks"]))
            # Symlink pointer itself is rejected
            (ws / "sample.latest.json").unlink()
            (ws / "sample.latest.json").symlink_to(outside / "sample.latest.json")
            report2 = doctor.run_doctor(ROOT, workspace=ws)
            self.assertTrue(any("symlink pointer rejected" in c.get("detail", "")
                                for c in report2["checks"]))
            # Invalid digest format rejected
            (ws / "sample.latest.json").unlink()
            (ws / "sample.latest.json").write_text(json.dumps({"pack_sha256": "../escape"}), encoding="utf-8")
            report3 = doctor.run_doctor(ROOT, workspace=ws)
            self.assertTrue(any("invalid pack_sha256" in c.get("detail", "")
                                for c in report3["checks"]))


class GateLogAttributionTests(unittest.TestCase):
    def test_all_green(self):
        result = evidence.classify_gate_log("4193 passed, 27 skipped, 1455 subtests passed in 614.42s")
        self.assertEqual(result["classification"], "ALL_GREEN")
        self.assertFalse(result["release_blocked"])

    def test_unittest_ok(self):
        result = evidence.classify_gate_log("Ran 2584 tests in 296.942s\n\nOK (skipped=17)")
        self.assertEqual(result["classification"], "ALL_GREEN")
        self.assertFalse(result["release_blocked"])

    def test_known_race_only(self):
        log = "FAILED tests/test_coord_live.py:168::test_coord_live - Timeout\n1 failed, 4192 passed"
        result = evidence.classify_gate_log(log)
        self.assertEqual(result["classification"], "KNOWN_RACE_PASS_WITH_NOTE")
        self.assertFalse(result["release_blocked"])

    def test_non_known_failure_blocks(self):
        log = "FAILED tests/test_cli_adapters.py::test_copilot_resume_garbage_and_timeout\n1 failed, 4192 passed"
        result = evidence.classify_gate_log(log)
        self.assertEqual(result["classification"], "RELEASE_BLOCKED")
        self.assertTrue(result["release_blocked"])

    def test_mixed_failure_blocks(self):
        log = ("FAILED tests/test_coord_live.py:168::test_coord_live\n"
               "FAILED tests/test_model_admission.py::test_x\n2 failed, 4191 passed")
        result = evidence.classify_gate_log(log)
        self.assertEqual(result["classification"], "RELEASE_BLOCKED")

    def test_unparsable_blocks(self):
        result = evidence.classify_gate_log("")
        self.assertEqual(result["classification"], "UNKNOWN_BLOCKED")
        self.assertTrue(result["release_blocked"])

    def test_declared_count_mismatch_blocks(self):
        log = ("FAILED tests/test_coord_live.py:168\n"
               "FAILED tests/test_other.py::test_x\n1 failed, 100 passed in 1.2s")
        result = evidence.classify_gate_log(log)
        self.assertEqual(result["classification"], "UNKNOWN_BLOCKED")
        self.assertTrue(result["release_blocked"])

    def test_duplicate_known_race_items_match_declared_count(self):
        log = ("FAILED tests/test_coord_live.py:168\n"
               "FAILED tests/test_coord_live.py:168\n2 failed, 100 passed in 1.2s")
        result = evidence.classify_gate_log(log)
        self.assertEqual(result["classification"], "KNOWN_RACE_PASS_WITH_NOTE")
        self.assertFalse(result["release_blocked"])

    def test_failure_after_green_summary_blocks(self):
        log = "4193 passed in 10.0s\nFAILED tests/test_other.py::test_x\n"
        result = evidence.classify_gate_log(log)
        self.assertEqual(result["classification"], "RELEASE_BLOCKED")
        self.assertTrue(result["release_blocked"])

    def test_mixed_summary_formats_block(self):
        log = "4193 passed in 10.0s\nRan 1 test in 0.01s\nOK"
        result = evidence.classify_gate_log(log)
        self.assertEqual(result["classification"], "UNKNOWN_BLOCKED")
        self.assertTrue(result["release_blocked"])

    def test_missing_test_totals_block(self):
        result = evidence.classify_gate_log("no tests ran")
        self.assertEqual(result["classification"], "UNKNOWN_BLOCKED")
        self.assertTrue(result["release_blocked"])

    def test_truncated_log_blocks(self):
        result = evidence.classify_gate_log("collecting ... 12 items\n")
        self.assertEqual(result["classification"], "UNKNOWN_BLOCKED")
        self.assertTrue(result["release_blocked"])

    def test_forged_green_with_traceback_blocks(self):
        result = evidence.classify_gate_log("4193 passed in 10.0s\nTraceback (most recent call last):\n")
        self.assertEqual(result["classification"], "UNKNOWN_BLOCKED")
        self.assertTrue(result["release_blocked"])

    def test_unittest_failure_blocks(self):
        log = ("FAIL: test_x (tests.module.Class)\n"
               "Ran 2608 tests in 1394.795s\nFAILED (failures=1, skipped=16)")
        result = evidence.classify_gate_log(log)
        self.assertEqual(result["classification"], "RELEASE_BLOCKED")
        self.assertTrue(result["release_blocked"])


class EvidenceCoverageTests(unittest.TestCase):
    def test_blocked_when_missing(self):
        report = evidence.build_evidence_report(ROOT)
        self.assertEqual(report["schema"], "aep-evidence-coverage-v1")
        self.assertEqual(report["decision"], "BLOCKED")
        self.assertTrue(report["human_authorized_required"])
        self.assertIn("remote_ci", report["missing"])

    def test_ready_when_all_evidence_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = {}
            for label, body in (
                ("pytest", "4193 passed, 27 skipped in 614.42s"),
                ("unittest", "Ran 2584 tests in 296.942s\n\nOK (skipped=17)"),
                ("schema", "7 canonical schemas validated"),
            ):
                p = Path(tmp) / f"{label}.log"
                p.write_text(body, encoding="utf-8")
                logs[label] = p
            report = evidence.build_evidence_report(
                ROOT, commit="45d275aab3b96c763fc50c60860c94026502e09f",
                logs=logs,
                ci_run={"all_matrix_green": True, "zero_reruns": True},
                anchor_pack={"pack_sha256": "a" * 64, "manifest_sha256": "b" * 64},
                dual_ai_review={"both_approve": True},
            )
            self.assertEqual(report["decision"], "READY_FOR_HUMAN_REVIEW")
            self.assertEqual(report["missing"], [])


class ReviewBundleTests(unittest.TestCase):
    def test_split_lines_byte_bound_and_no_line_split(self):
        lines = ["alpha\n", "beta\n", "gamma\n"]
        chunks = review_bundle.split_lines("".join(lines), 12)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(all(len(c.encode("utf-8")) <= 12 for c in chunks))
        self.assertEqual("".join(c + "\n" for c in chunks), "".join(lines))

    def test_oversized_line_rejected(self):
        with self.assertRaises(review_bundle.ReviewBundleError):
            review_bundle.split_lines("x" * 300 + "\n", 100)

    def test_invalid_arguments(self):
        with self.assertRaises(review_bundle.ReviewBundleError):
            review_bundle.build_review_bundle(ROOT, commit="HEAD;rm -rf")
        with self.assertRaises(review_bundle.ReviewBundleError):
            review_bundle.build_review_bundle(ROOT, commit="45d275a", split_bytes=10)
        with self.assertRaises(review_bundle.ReviewBundleError):
            review_bundle.build_review_bundle(ROOT, commit="45d275a", split_bytes=True)
        with self.assertRaises(review_bundle.ReviewBundleError):
            review_bundle.build_review_bundle(ROOT, commit="45d275a", max_chunks=True)
        with self.assertRaises(review_bundle.ReviewBundleError):
            review_bundle.build_review_bundle(ROOT, commit="45d275a", max_chunks=False)

    def test_chinese_utf8_commit_bundle_and_max_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q")
            _git(root, "config", "user.email", "test@example.invalid")
            _git(root, "config", "user.name", "test")
            body = root / "notes.txt"
            body.write_text("基线内容\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "基线")
            for rel in doctor.RED_LINE_BASELINES:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("# placeholder\n", encoding="utf-8")
            body.write_text("\n".join(f"中文审查行 {i:03d} 治理证据" for i in range(80)) + "\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "中文提交")
            commit = _git(root, "rev-parse", "HEAD")
            bundle = review_bundle.build_review_bundle(root, commit=commit, split_bytes=500)
            self.assertGreater(bundle["total_chunks"], 1)
            self.assertTrue(all(len(c.encode("utf-8")) <= 500 for c in bundle["chunks"]))
            joined = "\n".join(bundle["chunks"])
            self.assertIn("中文审查行", joined)
            raw_diff = subprocess.run(
                ["git", "show", "--format=", "--no-ext-diff", "--no-color", "--no-renames", commit],
                cwd=str(root), capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=20, shell=False, check=True,
            ).stdout.replace("\r\n", "\n")
            self.assertEqual(bundle["diff_sha256"], hashlib.sha256(raw_diff.encode("utf-8")).hexdigest())
            with self.assertRaises(review_bundle.ReviewBundleError):
                review_bundle.build_review_bundle(root, commit=commit, split_bytes=500, max_chunks=1)

    def test_exact_commit_bundle_deterministic_and_bounded(self):
        # Self-contained two-commit repo: works on shallow CI checkouts too.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q")
            _git(root, "config", "user.email", "test@example.invalid")
            _git(root, "config", "user.name", "test")
            body = root / "notes.txt"
            body.write_text("base\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "base")
            for rel, expected in doctor.RED_LINE_BASELINES.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("# placeholder\n", encoding="utf-8")
            body.write_text("\n".join(f"line-{i:03d} review payload" for i in range(120)) + "\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "review target")
            commit = _git(root, "rev-parse", "HEAD")
            a = review_bundle.build_review_bundle(root, commit=commit, split_bytes=2800)
            b = review_bundle.build_review_bundle(root, commit=commit, split_bytes=2800)
            self.assertEqual(a["bundle_sha256"], b["bundle_sha256"])
            self.assertEqual(a["commit"], commit)
            self.assertGreater(a["total_chunks"], 1)
            self.assertEqual(a["total_chunks"], len(a["chunks"]))
            self.assertTrue(all(len(c.encode("utf-8")) <= 2800 for c in a["chunks"]))
            self.assertIn("收到 1/", a["chunks"][0])
            self.assertIn("[AEP REVIEW RED LINES]", a["chunks"][0])
            self.assertEqual(set(a["red_line_sha256"]), set(doctor.RED_LINE_BASELINES))
            self.assertTrue(all(len(v) == 64 for v in a["red_line_sha256"].values()))

    def test_footer_protocol(self):
        self.assertIn("收到 1/2", review_bundle.protocol_footer(1, 2))
        self.assertNotIn("不要开始作答", review_bundle.protocol_footer(2, 2))


class VerdictLintTests(unittest.TestCase):
    def test_missing_sections_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "verdict.txt"
            p.write_text("INDEPENDENT_FIRST_ANSWER\nP0 P1 P2\n独立判断\n", encoding="utf-8")
            report = verdict_lint.lint_verdict(p, commit="45d275a")
            self.assertEqual(report["status"], "FORMAT_INVALID")
            self.assertFalse(report["independence_verified"])
            self.assertIn("MILESTONES", report["missing_sections"])


class ReleaseCheckTests(unittest.TestCase):
    def test_unapproved_base_commit_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q")
            _git(root, "config", "user.email", "test@example.invalid")
            _git(root, "config", "user.name", "test")
            (root / "a.txt").write_text("a\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "base")
            base = _git(root, "rev-parse", "HEAD")
            report = release_check.run_release_check(root, base_commit=base)
            self.assertEqual(report["schema"], "aep-release-check-v1")
            self.assertFalse(report["auto_publish"])
            self.assertTrue(report["human_authorized_required"])
            self.assertFalse(report["base_approved"])
            self.assertIn("unapproved_base_commit", report["blockers"])
            self.assertEqual(report["decision"], "BLOCKED")

    def test_approved_baseline_missing_blob_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q")
            _git(root, "config", "user.email", "test@example.invalid")
            _git(root, "config", "user.name", "test")
            (root / "a.txt").write_text("a\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "base")
            report = release_check.run_release_check(root, base_commit=release_check.APPROVED_BASELINE)
            self.assertTrue(report["base_approved"])
            self.assertFalse(report["baseline_blob_available"])
            self.assertIn("baseline_blob_unavailable", report["blockers"])
            self.assertTrue(all(v == "UNAVAILABLE" for v in report["baseline_blob_sha256"].values()))
            self.assertEqual(report["decision"], "BLOCKED")

    def test_approved_baseline_blob_hashes_match_red_lines(self):
        try:
            _git(ROOT, "cat-file", "blob", f"{release_check.APPROVED_BASELINE}:"
                 "src/agent_evolution_protocol/coordination/safety_gate.py")
        except AssertionError:
            self.skipTest("shallow checkout without approved baseline objects")
            return
        report = release_check.run_release_check(ROOT, base_commit=release_check.APPROVED_BASELINE)
        self.assertTrue(report["base_approved"])
        self.assertTrue(report["baseline_blob_available"])
        self.assertEqual(report["baseline_blob_sha256"], doctor.RED_LINE_BASELINES)
        self.assertEqual(report["red_line_diff"], [])
        self.assertTrue(report["safety_gate_schema"]["ok"])
        self.assertEqual(report["head_commit"], _git(ROOT, "rev-parse", "HEAD"))
        self.assertEqual(report["decision"], "BLOCKED")  # evidence logs not supplied
        self.assertIn("evidence_coverage_incomplete", report["blockers"])


class CliIntegrationTests(unittest.TestCase):
    def test_cli_subcommands_registered_and_deterministic(self):
        parser = build_parser()
        self.assertIsNotNone(parser)
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, "-m", "agent_evolution_protocol", "doctor", "--governance"],
            cwd=str(ROOT), env={**env, "PYTHONPATH": str(ROOT / "src")},
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            shell=False, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[:500])
        report = json.loads(proc.stdout)
        self.assertIn(report["status"], ("PASS", "WARN"))
        self.assertEqual(report["summary"]["fail"], 0)
        self.assertTrue(report["read_only"])

    def test_cli_review_lint_exit_codes(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(ROOT / "src")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.txt"
            p.write_text("short", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-m", "agent_evolution_protocol", "review", "lint", str(p)],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60, shell=False, check=False,
            )
            self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
