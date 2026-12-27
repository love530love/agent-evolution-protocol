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
            self.assertEqual(report["status"], "FAIL")
            self.assertIn("MILESTONES", report["missing_sections"])


class ReleaseCheckTests(unittest.TestCase):
    def test_release_check_on_clean_git_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git(root, "init", "-q")
            _git(root, "config", "user.email", "test@example.invalid")
            _git(root, "config", "user.name", "test")
            rel = "src/agent_evolution_protocol/coordination/safety_gate.py"
            target = root / rel
            target.parent.mkdir(parents=True)
            target.write_text('SCHEMA = "aep-safety-gate-v1"\n', encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "baseline")
            base = _git(root, "rev-parse", "HEAD")
            target.write_text('SCHEMA = "aep-safety-gate-v1"\n# comment\n', encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "-q", "-m", "next")
            report = release_check.run_release_check(root, base_commit=base)
            self.assertEqual(report["schema"], "aep-release-check-v1")
            self.assertFalse(report["auto_publish"])
            self.assertTrue(report["human_authorized_required"])
            self.assertEqual(report["red_line_diff"], [rel])
            self.assertIn("red_line_diff_non_empty", report["blockers"])
            self.assertEqual(report["decision"], "BLOCKED")


class CliIntegrationTests(unittest.TestCase):
    def test_cli_subcommands_registered_and_deterministic(self):
        parser = build_parser()
        self.assertIsNotNone(parser)
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, "-m", "agent_evolution_protocol", "doctor", "--governance"],
            cwd=str(ROOT), env={**env, "PYTHONPATH": str(ROOT / "src")},
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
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
