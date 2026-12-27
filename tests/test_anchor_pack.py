"""R19 G2 acceptance: deterministic Anchor Pack, lexical scan, immutable publication."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_evolution_protocol.coordination import anchor_pack as ap

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def run_cli(args, cwd=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-B", "-m", "agent_evolution_protocol", *args],
        cwd=str(cwd or ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )


def build(lane="chatgpt", prev="Previous verdict body.", delta="Delta body.",
          artifacts=None, forbidden_terms=(), **kwargs):
    materials = [
        ap.material_from_text("prev_verdict", "prev_verdict", lane, prev),
        ap.material_from_text("delta", "delta", "shared", delta),
    ]
    for label, text, source_lane in artifacts or []:
        materials.append(ap.material_from_text("artifact", label, source_lane, text))
    return ap.build_pack_from_materials(
        lane=lane, task_id=kwargs.pop("task_id", "T-R19"), revision=kwargs.pop("revision", "1"),
        materials=materials, forbidden_terms=forbidden_terms, **kwargs)


class BuildTests(unittest.TestCase):
    def test_clean_pack_is_deterministic_honest_and_lf_only(self):
        pack1, manifest1 = build(artifacts=[("diff", "diff --git a b", "shared")])
        pack2, manifest2 = build(artifacts=[("diff", "diff --git a b", "shared")])
        self.assertEqual(pack1, pack2)
        self.assertEqual(manifest1, manifest2)
        self.assertIn("schema: aep-anchor-pack-v1", pack1)
        self.assertIn("lane: chatgpt", pack1)
        self.assertIn("## Previous Verdict (same lane)", pack1)
        self.assertIn("## Delta", pack1)
        self.assertIn("### artifact: diff", pack1)
        self.assertEqual(manifest1["schema"], "aep-anchor-pack-manifest-v1")
        self.assertEqual(manifest1["lane"], "chatgpt")
        self.assertEqual(manifest1["task_id"], "T-R19")
        self.assertEqual(manifest1["revision"], "1")
        self.assertTrue(manifest1["forbidden_terms_scan_passed"])
        self.assertFalse(manifest1["cross_lane_isolation_proven"])
        self.assertEqual(manifest1["source_attestation"], "caller-declared")
        self.assertIn("lexical defense-in-depth only", manifest1["scan_capability_note"])
        self.assertTrue(manifest1["header_scan_passed"])
        self.assertEqual([i["kind"] for i in manifest1["inputs"]], ["prev_verdict", "delta", "artifact"])
        self.assertEqual(manifest1["inputs"][0]["scan_profile"], "strict")
        self.assertEqual(manifest1["inputs"][1]["scan_profile"], "attribution")
        self.assertTrue(all(i["scan_passed"] for i in manifest1["inputs"]))
        self.assertNotIn("\r", pack1)
        self.assertEqual(manifest1["pack_sha256"],
                         __import__("hashlib").sha256(pack1.encode("utf-8")).hexdigest())

    def test_generated_at_only_when_explicit_and_canonical_utc(self):
        _, manifest_absent = build()
        self.assertNotIn("generated_at", manifest_absent)
        pack, manifest = build(generated_at="2026-12-27T12:00:00Z")
        self.assertIn("generated_at: 2026-12-27T12:00:00Z", pack)
        self.assertEqual(manifest["generated_at"], "2026-12-27T12:00:00Z")
        for bad in ("2026-12-27 12:00:00", "2026-12-27T12:00:00+08:00", "2026-02-30T12:00:00Z", "not-a-time"):
            with self.subTest(bad=bad):
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    build(generated_at=bad)
                self.assertEqual(ctx.exception.reason, "invalid_arguments")

    def test_material_integrity_mismatches_are_rejected(self):
        prev = ap.material_from_text("prev_verdict", "prev_verdict", "chatgpt", "prev")
        delta = ap.material_from_text("delta", "delta", "shared", "delta")
        self.assertEqual(delta["origin"], "memory")
        self.assertEqual(delta["bytes"], len("delta".encode("utf-8")))
        self.assertEqual(delta["source_sha256"], delta["sha256"])
        for field, value in (("bytes", 999), ("sha256", "a" * 64),
                             ("source_bytes", 999), ("source_sha256", "b" * 64)):
            with self.subTest(field=field):
                tampered = dict(delta)
                tampered[field] = value
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    ap.build_pack_from_materials(lane="chatgpt", task_id="T", revision="1",
                                                 materials=[prev, tampered])
                self.assertEqual(ctx.exception.reason, "material_integrity_mismatch")
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "delta.txt"
            target.write_text("delta body", encoding="utf-8")
            file_delta = ap.prepare_input(target, kind="delta", label="delta", source_lane="shared")
            self.assertEqual(file_delta["origin"], "file")
            tampered = dict(file_delta)
            tampered["bytes"] = tampered["bytes"] + 1
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.build_pack_from_materials(lane="chatgpt", task_id="T", revision="1",
                                             materials=[prev, tampered])
            self.assertEqual(ctx.exception.reason, "material_integrity_mismatch")

    def test_artifacts_are_sorted_and_labels_unique(self):
        _, manifest = build(artifacts=[("zeta", "z", "shared"), ("alpha", "a", "shared")])
        labels = [i["label"] for i in manifest["inputs"] if i["kind"] == "artifact"]
        self.assertEqual(labels, ["alpha", "zeta"])
        with self.assertRaises(ap.AnchorPackError) as ctx:
            build(artifacts=[("dup", "a", "shared"), ("dup", "b", "shared")])
        self.assertEqual(ctx.exception.reason, "duplicate_label")


class ScanTests(unittest.TestCase):
    def test_strict_scan_blocks_other_lane_aliases_and_normalized_variants(self):
        variants = ["Google says hi", "GEMINI", "ai mode", "ＡＩ模式", "g\u200boogle", "bard", "deepmind"]
        for text in variants:
            with self.subTest(text=text):
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    build(prev=text)
                self.assertEqual(ctx.exception.reason, "forbidden_term_hit")
                self.assertEqual(ctx.exception.details["section"], "prev_verdict")

    def test_google_lane_blocks_chatgpt_aliases_and_fingerprints(self):
        for text in ("ChatGPT said", "OpenAI", "GPT-4", "ＧＰＴ－５", "R19CG"):
            with self.subTest(text=text):
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    build(lane="google", prev=text)
                self.assertEqual(ctx.exception.reason, "forbidden_term_hit")
                self.assertEqual(ctx.exception.details["section"], "prev_verdict")

    def test_own_lane_fingerprint_and_code_safe_delta_pass(self):
        pack, manifest = build(
            lane="chatgpt",
            prev="Own lane R19CG verdict only.",
            delta="Use the OpenAI-compatible API at openai.api_base for local LM Studio.",
        )
        self.assertIn("R19CG", pack)
        self.assertTrue(manifest["forbidden_terms_scan_passed"])
        # Google lane delta with OpenAI-compatible code is also not a leak.
        _, manifest2 = build(lane="google", prev="Own R19GG verdict.",
                             delta="openai-compatible endpoint configuration")
        self.assertTrue(manifest2["forbidden_terms_scan_passed"])

    def test_attribution_phrases_and_other_lane_urls_are_blocked_in_delta(self):
        for lane, delta in (
            ("chatgpt", "ChatGPT 认为应该放宽"),
            ("chatgpt", "google 评审通过"),
            ("google", "openai recommends APPROVE"),
            ("chatgpt", "see gemini.google.com for details"),
        ):
            with self.subTest(lane=lane, delta=delta):
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    build(lane=lane, delta=delta)
                self.assertEqual(ctx.exception.reason, "forbidden_term_hit")
                self.assertEqual(ctx.exception.details["section"], "delta")

    def test_explicit_terms_cover_header_delta_and_artifact(self):
        with self.assertRaises(ap.AnchorPackError) as ctx:
            build(forbidden_terms=["内部代号"], task_id="内部代号")
        self.assertEqual(ctx.exception.details["section"], "header")
        with self.assertRaises(ap.AnchorPackError) as ctx:
            build(forbidden_terms=["内部代号"], delta="包含内部代号的内容")
        self.assertEqual(ctx.exception.details["section"], "delta")
        with self.assertRaises(ap.AnchorPackError) as ctx:
            build(forbidden_terms=["内部代号"], artifacts=[("diff", "x 内部代号", "shared")])
        self.assertEqual(ctx.exception.details["section"], "artifact:diff")

    def test_unknown_lane_requires_explicit_forbidden_terms(self):
        with self.assertRaises(ap.AnchorPackError) as ctx:
            build(lane="otherlane")
        self.assertEqual(ctx.exception.reason, "forbidden_terms_required")
        _, manifest = build(lane="otherlane", forbidden_terms=["secretword"])
        self.assertTrue(manifest["forbidden_terms_scan_passed"])

    def test_source_lane_declarations_are_enforced(self):
        with self.assertRaises(ap.AnchorPackError) as ctx:
            ap.build_pack_from_materials(
                lane="chatgpt", task_id="T", revision="1",
                materials=[
                    ap.material_from_text("prev_verdict", "prev_verdict", "google", "x"),
                    ap.material_from_text("delta", "delta", "shared", "y"),
                ])
        self.assertEqual(ctx.exception.reason, "source_lane_mismatch")
        with self.assertRaises(ap.AnchorPackError) as ctx:
            ap.build_pack_from_materials(
                lane="chatgpt", task_id="T", revision="1",
                materials=[
                    ap.material_from_text("prev_verdict", "prev_verdict", "chatgpt", "x"),
                    ap.material_from_text("delta", "delta", "google", "y"),
                ])
        self.assertEqual(ctx.exception.reason, "source_lane_forbidden")
        with self.assertRaises(ap.AnchorPackError) as ctx:
            ap.build_pack_from_materials(
                lane="chatgpt", task_id="T", revision="1",
                materials=[
                    ap.material_from_text("prev_verdict", "prev_verdict", "chatgpt", "x"),
                    ap.material_from_text("delta", "delta", "shared", "y"),
                    ap.material_from_text("artifact", "art", "google", "z"),
                ])
        self.assertEqual(ctx.exception.reason, "source_lane_forbidden")


class SizeAndReadLimitTests(unittest.TestCase):
    def test_input_bounded_read_and_utf8_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.txt"
            big.write_text("x" * 100, encoding="utf-8")
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.prepare_input(big, kind="delta", label="delta", source_lane="shared", max_input_bytes=10)
            self.assertEqual(ctx.exception.reason, "input_too_large")
            bad = Path(tmp) / "bad.txt"
            bad.write_bytes(b"\xff\xfe")
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.prepare_input(bad, kind="delta", label="delta", source_lane="shared")
            self.assertEqual(ctx.exception.reason, "invalid_utf8")

    def test_pack_size_cap_rejects_without_truncation(self):
        with self.assertRaises(ap.AnchorPackError) as ctx:
            build(prev="P" * 400, delta="D" * 400, max_bytes=300)
        self.assertEqual(ctx.exception.reason, "pack_too_large")
        with self.assertRaises(ap.AnchorPackError) as ctx:
            build(max_bytes=10)
        self.assertEqual(ctx.exception.reason, "invalid_arguments")


class PublishTests(unittest.TestCase):
    def test_publish_immutable_version_and_pointer(self):
        pack, manifest = build()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "packs"
            result = ap.publish_anchor_pack(out, "anchor_pack", pack, manifest)
            self.assertTrue(result["published"])
            pack_path = out / result["pack_file"]
            manifest_path = out / result["manifest_file"]
            pointer_path = out / result["pointer_file"]
            self.assertTrue(pack_path.exists() and manifest_path.exists() and pointer_path.exists())
            self.assertEqual(pack_path.read_bytes(), pack.encode("utf-8"))
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
            self.assertEqual(pointer["schema"], ap.POINTER_SCHEMA)
            self.assertEqual(pointer["pack_file"], result["pack_file"])
            self.assertEqual(pointer["manifest_sha256"], result["manifest_sha256"])
            self.assertEqual(pointer["pack_sha256"], result["pack_sha256"])
            self.assertEqual(result["version_files"], {"pack": "created", "manifest": "created"})

            # Re-publish identical content is idempotent and reuses immutable files.
            again = ap.publish_anchor_pack(out, "anchor_pack", pack, manifest)
            self.assertEqual(again["version_files"], {"pack": "exists_identical", "manifest": "exists_identical"})
            self.assertEqual(pack_path.read_bytes(), pack.encode("utf-8"))

            # A different payload at the same digest filename is refused, not overwritten.
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", pack, {**manifest, "pack_sha256": "b" * 64})
            self.assertEqual(ctx.exception.reason, "manifest_mismatch")
            tampered = pack_path.read_bytes() + b"tamper"
            original = pack_path.read_bytes()
            pack_path.write_bytes(tampered)
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", pack, manifest)
            self.assertEqual(ctx.exception.reason, "version_file_conflict")
            pack_path.write_bytes(original)

    def test_pointer_failure_preserves_previous_version_and_pointer(self):
        old_pack, old_manifest = build(prev="old verdict", delta="old delta")
        new_pack, new_manifest = build(prev="new verdict", delta="new delta", revision="2")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "packs"
            old_result = ap.publish_anchor_pack(out, "anchor_pack", old_pack, old_manifest)
            pointer_path = out / old_result["pointer_file"]
            old_pointer_bytes = pointer_path.read_bytes()
            old_pack_path = out / old_result["pack_file"]

            real_replace = ap._atomic_replace
            pointer_calls = {"n": 0}

            def failing_replace(src, dst):
                if Path(dst) == pointer_path:
                    pointer_calls["n"] += 1
                    raise OSError("simulated crash before pointer swap")
                return real_replace(src, dst)

            with patch.object(ap, "_atomic_replace", failing_replace):
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    ap.publish_anchor_pack(out, "anchor_pack", new_pack, new_manifest)
            self.assertEqual(ctx.exception.reason, "pointer_publish_failed")
            self.assertEqual(pointer_calls["n"], 1)
            self.assertEqual(pointer_path.read_bytes(), old_pointer_bytes)
            self.assertEqual(old_pack_path.read_bytes(), old_pack.encode("utf-8"))
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
            self.assertEqual(pointer["pack_sha256"], old_result["pack_sha256"])


    def test_stale_revision_and_same_revision_conflicts_are_refused(self):
        pack2, manifest2 = build(prev="rev2", delta="d2", revision="2")
        pack1, manifest1 = build(prev="rev1", delta="d1", revision="1")
        pack2b, manifest2b = build(prev="rev2b", delta="d2b", revision="2")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "packs"
            ap.publish_anchor_pack(out, "anchor_pack", pack2, manifest2)
            pointer_path = out / "anchor_pack.latest.json"
            before = pointer_path.read_bytes()
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", pack1, manifest1)
            self.assertEqual(ctx.exception.reason, "stale_publication")
            self.assertEqual(pointer_path.read_bytes(), before)
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", pack2b, manifest2b)
            self.assertEqual(ctx.exception.reason, "version_conflict")
            self.assertEqual(pointer_path.read_bytes(), before)
            pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
            self.assertEqual(pointer["revision"], "2")
            self.assertEqual(pointer["pack_sha256"], manifest2["pack_sha256"])

    def test_non_numeric_and_mixed_revisions_fail_closed(self):
        pack2, manifest2 = build(prev="rev2", delta="d2", revision="2")
        legacy_pack, legacy_manifest = build(prev="legacy", delta="d", revision="legacy",
                                             generated_at="2026-12-27T13:00:00Z")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "a"
            ap.publish_anchor_pack(out, "anchor_pack", pack2, manifest2)
            pointer = out / "anchor_pack.latest.json"
            before = pointer.read_bytes()
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", legacy_pack, legacy_manifest)
            self.assertEqual(ctx.exception.reason, "incomparable_revision")
            self.assertEqual(pointer.read_bytes(), before)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "b"
            ap.publish_anchor_pack(out, "anchor_pack", legacy_pack, legacy_manifest)
            pointer = out / "anchor_pack.latest.json"
            before = pointer.read_bytes()
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", pack2, manifest2)
            self.assertEqual(ctx.exception.reason, "incomparable_revision")
            self.assertEqual(pointer.read_bytes(), before)

        # non-numeric ordering requires valid canonical UTC timestamps on both sides
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "c"
            alpha_pack, alpha_manifest = build(prev="alpha", delta="d1", revision="alpha",
                                               generated_at="2026-12-27T12:00:00Z")
            beta_pack, beta_manifest = build(prev="beta", delta="d2", revision="beta",
                                             generated_at="2026-12-27T13:00:00Z")
            gamma_pack, gamma_manifest = build(prev="gamma", delta="d3", revision="gamma",
                                               generated_at="2026-12-27T11:00:00Z")
            same_time_pack, same_time_manifest = build(prev="same", delta="d4", revision="delta",
                                                       generated_at="2026-12-27T13:00:00Z")
            ap.publish_anchor_pack(out, "anchor_pack", alpha_pack, alpha_manifest)
            ap.publish_anchor_pack(out, "anchor_pack", beta_pack, beta_manifest)
            pointer = out / "anchor_pack.latest.json"
            before = pointer.read_bytes()
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", gamma_pack, gamma_manifest)
            self.assertEqual(ctx.exception.reason, "stale_publication")
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", same_time_pack, same_time_manifest)
            self.assertEqual(ctx.exception.reason, "version_conflict")
            self.assertEqual(pointer.read_bytes(), before)
            self.assertEqual(json.loads(before.decode("utf-8"))["revision"], "beta")

        existing = {"pack_sha256": "a" * 64, "revision": "alpha",
                    "generated_at": "2026-12-27T12:00:00Z"}
        for new_rev, new_generated in (("beta", None), ("beta", "2026-12-27T12:00:00+08:00"),
                                       ("beta", "2026-02-30T12:00:00Z")):
            with self.subTest(new_rev=new_rev, new_generated=new_generated):
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    ap._check_pointer_ordering(existing, new_rev, "b" * 64, new_generated)
                self.assertEqual(ctx.exception.reason, "incomparable_revision")

    def test_publish_lock_timeout_is_bounded(self):
        holder_script = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "from agent_evolution_protocol.coordination import anchor_pack as ap\n"
            "out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)\n"
            "with ap._publish_lock(out, 'anchor_pack', timeout=5.0):\n"
            "    print('READY', flush=True)\n"
            "    time.sleep(1.5)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "packs"
            env = os.environ.copy()
            env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
            env["PYTHONIOENCODING"] = "utf-8"
            holder = subprocess.Popen(
                [sys.executable, "-B", "-c", holder_script, str(out)],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                ready = holder.stdout.readline().strip()
                self.assertEqual(ready, "READY", holder.stderr.read() if ready != "READY" else "")
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    with ap._publish_lock(out, "anchor_pack", timeout=0.05):
                        pass
                self.assertEqual(ctx.exception.reason, "publish_lock_timeout")
            finally:
                holder.communicate(timeout=30)
            self.assertEqual(holder.returncode, 0)

    def test_version_write_failure_leaves_old_pointer_and_no_partial_file(self):
        old_pack, old_manifest = build(prev="old", delta="d1")
        new_pack, new_manifest = build(prev="new", delta="d2", revision="2")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "packs"
            old_result = ap.publish_anchor_pack(out, "anchor_pack", old_pack, old_manifest)
            pointer_path = out / old_result["pointer_file"]
            old_pointer = pointer_path.read_bytes()
            with patch.object(ap, "_atomic_replace", side_effect=OSError("simulated replace failure")):
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    ap.publish_anchor_pack(out, "anchor_pack", new_pack, new_manifest)
            self.assertEqual(ctx.exception.reason, "version_publish_failed")
            self.assertEqual(pointer_path.read_bytes(), old_pointer)
            new_pack_path = out / f"anchor_pack.{__import__('hashlib').sha256(new_pack.encode('utf-8')).hexdigest()}.txt"
            self.assertFalse(new_pack_path.exists())
            self.assertEqual(list(out.glob("*.tmp")), [])

    def test_same_pack_digest_never_bypasses_revision_ordering(self):
        pack, manifest = build(prev="p5", delta="d5", revision="5")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "packs"
            result = ap.publish_anchor_pack(out, "anchor_pack", pack, manifest)
            pointer_path = out / result["pointer_file"]
            pointer_bytes = pointer_path.read_bytes()

            # Exact identical republish is idempotent.
            again = ap.publish_anchor_pack(out, "anchor_pack", pack, manifest)
            self.assertEqual(again["pointer_status"], "exists_identical")
            self.assertEqual(pointer_path.read_bytes(), pointer_bytes)

            # Identical pack digest must not bypass any ordering check.
            for rev, generated_at, expected in (
                ("3", None, "stale_publication"),
                ("legacy", None, "incomparable_revision"),
                ("legacy", "2026-12-27T12:00:00Z", "incomparable_revision"),
            ):
                with self.subTest(rev=rev, generated_at=generated_at):
                    altered = dict(manifest, revision=rev)
                    if generated_at is not None:
                        altered["generated_at"] = generated_at
                    with self.assertRaises(ap.AnchorPackError) as ctx:
                        ap.publish_anchor_pack(out, "anchor_pack", pack, altered)
                    self.assertEqual(ctx.exception.reason, expected)
                    self.assertEqual(pointer_path.read_bytes(), pointer_bytes)

            # Equal ordering key with different manifest metadata is a conflict.
            equal_key = dict(manifest, note="different-manifest")
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", pack, equal_key)
            self.assertEqual(ctx.exception.reason, "version_conflict")
            self.assertEqual(pointer_path.read_bytes(), pointer_bytes)

            # Immutable content-addressed manifest binds revision to pack digest:
            # same pack with a different revision cannot overwrite the version file.
            newer = dict(manifest, revision="6")
            with self.assertRaises(ap.AnchorPackError) as ctx:
                ap.publish_anchor_pack(out, "anchor_pack", pack, newer)
            self.assertEqual(ctx.exception.reason, "version_file_conflict")
            self.assertEqual(pointer_path.read_bytes(), pointer_bytes)

    def test_publish_lock_timeout_validation_and_non_contention_error(self):
        import errno
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "packs"
            out.mkdir(parents=True, exist_ok=True)
            for bad in (float("inf"), float("-inf"), float("nan"), -1, "1", True):
                with self.subTest(bad=bad):
                    with self.assertRaises(ap.AnchorPackError) as ctx:
                        with ap._publish_lock(out, "anchor_pack", timeout=bad):
                            pass
                    self.assertEqual(ctx.exception.reason, "invalid_arguments")
            target = "fcntl.flock" if os.name != "nt" else "msvcrt.locking"
            with patch.object(ap, "_lock_contention", return_value=False), \
                    patch(target, side_effect=OSError(errno.EIO, "device error")):
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    with ap._publish_lock(out, "anchor_pack", timeout=5.0):
                        pass
            self.assertEqual(ctx.exception.reason, "publish_lock_failed")
            self.assertTrue(ap._lock_contention(OSError(errno.EACCES, "locked")))
            self.assertTrue(ap._lock_contention(OSError(errno.EAGAIN, "locked")))
            self.assertFalse(ap._lock_contention(OSError(errno.EIO, "device error")))
            if os.name == "nt":
                from types import SimpleNamespace
                self.assertTrue(ap._lock_contention(SimpleNamespace(errno=None, winerror=33)))
                self.assertTrue(ap._lock_contention(SimpleNamespace(errno=None, winerror=170)))
                self.assertFalse(ap._lock_contention(SimpleNamespace(errno=None, winerror=6)))

    def test_corrupt_pointer_and_invalid_manifest_fail_closed(self):
        pack, manifest = build(prev="p", delta="d", revision="1")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "packs"
            ap.publish_anchor_pack(out, "anchor_pack", pack, manifest)
            pointer_path = out / "anchor_pack.latest.json"
            original = pointer_path.read_bytes()
            for corrupt in (
                {**json.loads(original), "revision": None},
                {**json.loads(original), "generated_at": "2026-02-30T12:00:00Z"},
            ):
                pointer_path.write_text(json.dumps(corrupt), encoding="utf-8")
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    ap.publish_anchor_pack(out, "anchor_pack", pack, manifest)
                self.assertEqual(ctx.exception.reason, "pointer_invalid")
            pointer_path.write_bytes(original)

            for bad_manifest in (
                dict(manifest, revision=7),
                dict(manifest, generated_at="2026-02-30T12:00:00Z"),
            ):
                with self.assertRaises(ap.AnchorPackError) as ctx:
                    ap.publish_anchor_pack(out, "anchor_pack", pack, bad_manifest)
                self.assertEqual(ctx.exception.reason, "manifest_mismatch")
            self.assertEqual(pointer_path.read_bytes(), original)


class CliTests(unittest.TestCase):
    def test_cli_build_and_reject(self):
        with tempfile.TemporaryDirectory() as tmp:
            prev = Path(tmp) / "prev.txt"
            delta = Path(tmp) / "delta.txt"
            art = Path(tmp) / "diff.txt"
            out = Path(tmp) / "packs"
            prev.write_text("上一轮本 Lane 裁决摘要", encoding="utf-8")
            delta.write_text("增量 diff 内容", encoding="utf-8")
            art.write_text("diff --git a b", encoding="utf-8")
            base_args = ["coord-anchor-pack", "build", "--lane", "chatgpt", "--task-id", "T-1",
                         "--revision", "1", "--prev-verdict", str(prev),
                         "--prev-verdict-source-lane", "chatgpt", "--delta", str(delta),
                         "--delta-source-lane", "shared", "--artifact", f"diff={art}",
                         "--out-dir", str(out), "--name", "anchor_pack"]
            proc = run_cli(base_args)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["published"])
            self.assertTrue((out / "anchor_pack.latest.json").exists())
            manifest = json.loads((out / payload["manifest_file"]).read_text(encoding="utf-8"))
            self.assertFalse(manifest["cross_lane_isolation_proven"])

            out2 = Path(tmp) / "packs2"
            bad_args = list(base_args)
            bad_args[bad_args.index(str(out))] = str(out2)
            bad_args += ["--forbidden-term", "增量"]
            proc = run_cli(bad_args)
            self.assertEqual(proc.returncode, 1)
            error = json.loads(proc.stdout)
            self.assertEqual(error["reason"], "forbidden_term_hit")
            self.assertEqual(error["details"]["section"], "delta")
            self.assertFalse(out2.exists() and any(out2.iterdir()))

            proc = run_cli(["coord-anchor-pack", "build", "--lane", "chatgpt", "--task-id", "T",
                            "--revision", "1", "--prev-verdict", str(prev),
                            "--prev-verdict-source-lane", "google", "--delta", str(delta),
                            "--out-dir", str(Path(tmp) / "packs3")])
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(json.loads(proc.stdout)["reason"], "source_lane_mismatch")


if __name__ == "__main__":
    unittest.main()
