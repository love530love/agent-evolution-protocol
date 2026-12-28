"""v0.8.2 acceptance: provider health ledger, deterministic failover, session handoff."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_evolution_protocol.coordination import (
    _safe_paths,
    model_admission,
    provider_failover,
    provider_health as ph,
    review_transport,
    session_handoff as sh,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-12-29T00:00:00Z"


def _entry(model_id: str, max_tokens: int = 512, status: str = "admitted") -> dict:
    return {
        "admission_id": f"{model_id}-{max_tokens}-{status}",
        "admission_status": status,
        "evaluation_suite_version": "aep-test-v1",
        "evaluation_result_digest": "a" * 64,
        "issued_at": "2026-12-28T00:00:00Z",
        "notes": "test",
        "provider": "lmstudio",
        "model_id": model_id,
        "model_version": f"{model_id}.gguf",
        "quant": "Q4_K_M",
        "enable_thinking": True,
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "prompt_profile_sha256": "b" * 64,
        "model_artifact_sha256": "c" * 64,
    }


def _registry(entries: list[dict]) -> dict:
    return model_admission.validate_registry({"schema": model_admission.SCHEMA, "entries": entries})


def _digest_of(entry: dict) -> str:
    config = {field: entry[field] for field in model_admission.CONFIG_FIELDS}
    return model_admission.config_digest(model_admission.normalize_config(config))


def _event(config_digest: str, *, outcome: str = "success", seq: int = 0,
           at: str = NOW, http_status: int | None = 200, identity_verified: bool = True,
           owner_id: str = "worker-1", retry_after: int | None = None,
           lease_id: str | None = None) -> dict:
    return {
        "schema": ph.EVENT_SCHEMA,
        "source": "host-observed",
        "config_digest": config_digest,
        "outcome": outcome,
        "observed_at_utc": at,
        "observation_seq": seq,
        "identity_verified": identity_verified,
        "owner_id": owner_id,
        "http_status": http_status,
        "retry_after_seconds": retry_after,
        "lease_id": lease_id,
    }


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=20, shell=False, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


def _snapshot_tree(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and ".git" not in path.parts:
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


class ProviderHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.digest = "1" * 64

    def _init(self, **kwargs):
        return ph.init_state_file(self.root, provider="lmstudio", config_digest=self.digest,
                                  now_utc=NOW, **kwargs)

    def test_init_duplicate_and_status_view(self):
        state = self._init()
        self.assertEqual(state["state"], "HEALTHY")
        self.assertEqual(state["revision"], 0)
        view = ph.status_view(self.root, provider="lmstudio", config_digest=self.digest, now_utc=NOW)
        self.assertEqual(view["persisted_state"], "HEALTHY")
        self.assertEqual(view["effective_state"], "HEALTHY")
        self.assertFalse(view["cooldown_elapsed"])
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            self._init()
        self.assertEqual(ctx.exception.detail, "state_exists")

    def test_rate_limited_cooldown_half_open_and_lease_flow(self):
        self._init()
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="rate_limited", seq=0, http_status=429),
            expected_revision=0, now_utc=NOW)
        self.assertEqual(st["state"], "RATE_LIMITED")
        self.assertEqual(st["cooldown_until_utc"], "2026-12-29T00:00:30Z")
        self.assertEqual(st["revision"], 1)
        # cooldown active -> not eligible, no lease allowed
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.acquire_probe_lease(self.root, provider="lmstudio", config_digest=self.digest,
                                   owner_id="w1", now_utc="2026-12-29T00:00:10Z", expected_revision=1)
        self.assertEqual(ctx.exception.detail, "probe_lease_not_allowed")
        half_open_at = "2026-12-29T00:00:30Z"
        self.assertEqual(
            ph.derive_effective_state(st, half_open_at), "HALF_OPEN")
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.record_observation(
                self.root, provider="lmstudio", config_digest=self.digest,
                event=_event(self.digest, seq=1, at=half_open_at),
                expected_revision=1, now_utc=half_open_at)
        self.assertEqual(ctx.exception.detail, "probe_lease_required")
        leased = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="w1",
            now_utc=half_open_at, expected_revision=1)
        lease_id = leased["probe_lease"]["lease_id"]
        self.assertEqual(leased["revision"], 2)
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.acquire_probe_lease(
                self.root, provider="lmstudio", config_digest=self.digest, owner_id="w2",
                now_utc=half_open_at, expected_revision=2)
        self.assertEqual(ctx.exception.detail, "probe_lease_busy")
        healed = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, seq=1, at=half_open_at, lease_id=lease_id, owner_id="w1"),
            expected_revision=2, now_utc=half_open_at)
        self.assertEqual(healed["state"], "HEALTHY")
        self.assertEqual(healed["consecutive_failures"], 0)
        self.assertIsNone(healed["probe_lease"])

    def test_lease_expiry_never_counts_as_failure_and_can_be_taken_over(self):
        self._init()
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="server_error", seq=0, http_status=500),
            expected_revision=0, now_utc=NOW)
        self.assertEqual(st["state"], "HEALTHY")
        self.assertEqual(st["consecutive_failures"], 1)
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="server_error", seq=1, at="2026-12-29T00:00:01Z", http_status=500),
            expected_revision=1, now_utc="2026-12-29T00:00:01Z")
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="server_error", seq=2, at="2026-12-29T00:00:02Z", http_status=500),
            expected_revision=2, now_utc="2026-12-29T00:00:02Z")
        self.assertEqual(st["state"], "DEGRADED")
        cooldown = st["cooldown_until_utc"]
        self.assertEqual(cooldown, "2026-12-29T00:01:02Z")
        leased = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="w1",
            now_utc=cooldown, expected_revision=3, ttl_seconds=10)
        expired_at = "2026-12-29T00:01:20Z"
        before = ph.load_state_file(self.root, provider="lmstudio", config_digest=self.digest)
        self.assertEqual(before["consecutive_failures"], 3)
        taken = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="w2",
            now_utc=expired_at, expected_revision=4, ttl_seconds=10)
        self.assertEqual(taken["probe_lease"]["owner_id"], "w2")
        self.assertEqual(taken["consecutive_failures"], 3)
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.record_observation(
                self.root, provider="lmstudio", config_digest=self.digest,
                event=_event(self.digest, seq=3, at=expired_at, owner_id="w1",
                             lease_id=leased["probe_lease"]["lease_id"]),
                expected_revision=5, now_utc=expired_at)
        self.assertEqual(ctx.exception.detail, "probe_lease_mismatch")

    def test_identity_locked_requires_explicit_reset_and_preserves_indeterminate(self):
        self._init()
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="timeout", seq=0, http_status=None),
            expected_revision=0, now_utc=NOW)
        self.assertEqual(st["last_outcome_certainty"], "INDETERMINATE")
        self.assertEqual(st["indeterminate_count"], 1)
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="identity_mismatch", seq=1,
                         at="2026-12-29T00:00:01Z", http_status=None, identity_verified=False),
            expected_revision=1, now_utc="2026-12-29T00:00:01Z")
        self.assertEqual(st["state"], "IDENTITY_LOCKED")
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.record_observation(
                self.root, provider="lmstudio", config_digest=self.digest,
                event=_event(self.digest, seq=2, at="2026-12-29T00:00:02Z"),
                expected_revision=2, now_utc="2026-12-29T00:00:02Z")
        self.assertEqual(ctx.exception.code, "AEP-H1-003")
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.reset_identity_lock(
                self.root, provider="lmstudio", config_digest=self.digest,
                reason="operator verified", actor="human", now_utc="2026-12-29T00:00:03Z",
                expected_revision=1)
        self.assertEqual(ctx.exception.detail, "revision_conflict")
        reset = ph.reset_identity_lock(
            self.root, provider="lmstudio", config_digest=self.digest,
            reason="operator verified", actor="human", now_utc="2026-12-29T00:00:03Z",
            expected_revision=2)
        self.assertEqual(reset["state"], "HEALTHY")
        self.assertEqual(reset["indeterminate_count"], 1)
        self.assertEqual(reset["reset_actor"], "human")
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.reset_identity_lock(
                self.root, provider="lmstudio", config_digest=self.digest,
                reason="again", now_utc="2026-12-29T00:00:04Z", expected_revision=3)
        self.assertEqual(ctx.exception.detail, "reset_not_allowed")

    def test_strict_event_validation_and_freshness(self):
        self._init()
        bad_cases = [
            dict(_event(self.digest, outcome="success", http_status=429), source="model"),
            dict(_event(self.digest, outcome="success"), extra="x"),
            dict(_event(self.digest, outcome="success", identity_verified=False)),
            dict(_event(self.digest, outcome="rate_limited", http_status=500)),
            dict(_event(self.digest, outcome="success", retry_after=5)),
            dict(_event(self.digest, outcome="timeout", http_status=None, identity_verified=False)),
            dict(_event(self.digest, outcome="success", seq=True)),
            dict(_event(self.digest, outcome="success", at="2026-12-29T00:00:01Z")),
            dict(_event(self.digest, outcome="success", at="2026-02-30T00:00:00Z")),
        ]
        for event in bad_cases:
            with self.subTest(event=event), self.assertRaises(ph.ProviderHealthError):
                ph.record_observation(
                    self.root, provider="lmstudio", config_digest=self.digest,
                    event=event, expected_revision=0, now_utc=NOW)
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, seq=5), expected_revision=0, now_utc=NOW)
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.record_observation(
                self.root, provider="lmstudio", config_digest=self.digest,
                event=_event(self.digest, seq=5), expected_revision=1, now_utc=NOW)
        self.assertEqual(ctx.exception.detail, "stale_observation")

    def test_cas_conflict_does_not_write(self):
        self._init()
        before = _snapshot_tree(self.root)
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.record_observation(
                self.root, provider="lmstudio", config_digest=self.digest,
                event=_event(self.digest, seq=0), expected_revision=9, now_utc=NOW)
        self.assertEqual(ctx.exception.detail, "revision_conflict")
        self.assertEqual(before, _snapshot_tree(self.root))

    def test_concurrent_probe_lease_exactly_one_success(self):
        self._init()
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="rate_limited", seq=0, http_status=429, retry_after=0),
            expected_revision=0, now_utc=NOW)
        self.assertEqual(st["cooldown_until_utc"], NOW)
        results: list[object] = []

        def worker(owner: str):
            try:
                return ph.acquire_probe_lease(
                    self.root, provider="lmstudio", config_digest=self.digest, owner_id=owner,
                    now_utc=NOW, expected_revision=1)
            except ph.ProviderHealthError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, ["w1", "w2"]))
        successes = [r for r in results if isinstance(r, dict)]
        failures = [r for r in results if isinstance(r, ph.ProviderHealthError)]
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(len(failures), 1, results)
        self.assertEqual(failures[0].code, "AEP-H1-002")

    def test_policy_threshold_persisted_and_not_overridable(self):
        self._init(degraded_failure_threshold=2)
        st = ph.load_state_file(self.root, provider="lmstudio", config_digest=self.digest)
        self.assertEqual(st["policy"]["degraded_failure_threshold"], 2)
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="server_error", seq=0, http_status=500),
            expected_revision=0, now_utc=NOW)
        self.assertEqual(st["state"], "HEALTHY")
        st = ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="server_error", seq=1, at="2026-12-29T00:00:01Z", http_status=500),
            expected_revision=1, now_utc="2026-12-29T00:00:01Z")
        self.assertEqual(st["state"], "DEGRADED")

    def test_symlink_state_rejected(self):
        other = self.root / "other.json"
        other.write_text("{}", encoding="utf-8")
        state_dir = self.root / "provider_health"
        state_dir.mkdir()
        link = state_dir / f"lmstudio__{self.digest}.json"
        try:
            link.symlink_to(other)
        except OSError:
            self.skipTest("symlink creation unavailable")
        with self.assertRaises(ph.ProviderHealthError):
            ph.load_state_file(self.root, provider="lmstudio", config_digest=self.digest)


class ProviderFailoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.entries = [_entry("model-a", 512), _entry("model-b", 256), _entry("model-c", 128, "revoked")]
        self.registry = _registry(self.entries)
        self.digests = [_digest_of(e) for e in self.entries]
        for entry, digest in zip(self.entries[:2], self.digests[:2]):
            ph.init_state_file(self.root, provider=entry["provider"], config_digest=digest, now_utc=NOW)

    def _health(self):
        health = {}
        for entry, digest in zip(self.entries[:2], self.digests[:2]):
            try:
                health[digest] = ph.load_state_file(
                    self.root, provider=entry["provider"], config_digest=digest)
            except ph.ProviderHealthError:
                pass
        return health

    def test_primary_stickiness_and_ordering(self):
        plan = provider_failover.select_provider(
            self.registry, self._health(), priority=[self.digests[1], self.digests[0]], now_utc=NOW)
        self.assertTrue(plan["eligible"])
        self.assertEqual(plan["selected"]["config_digest"], self.digests[1])
        self.assertEqual(plan["selected"]["request_config"], {f: self.entries[1][f] for f in model_admission.CONFIG_FIELDS})
        self.assertFalse(plan["selected"]["probe"])
        plan2 = provider_failover.select_provider(
            self.registry, self._health(), priority=[self.digests[0], self.digests[1]], now_utc=NOW)
        self.assertEqual(plan2["selected"]["config_digest"], self.digests[0])

    def test_half_open_loses_to_healthy_and_revoked_excluded(self):
        ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digests[1],
            event=_event(self.digests[1], outcome="rate_limited", seq=0, http_status=429, retry_after=0),
            expected_revision=0, now_utc=NOW)
        health = self._health()
        self.assertEqual(health[self.digests[1]]["cooldown_until_utc"], NOW)
        plan = provider_failover.select_provider(
            self.registry, health, priority=[self.digests[1], self.digests[0]], now_utc=NOW)
        self.assertEqual(plan["selected"]["config_digest"], self.digests[0])
        self.assertFalse(plan["selected"]["probe"])
        revoked = [c for c in plan["candidates"] if c["config_digest"] == self.digests[2]][0]
        self.assertEqual(revoked["ineligible_reason"], "revoked")
        self.assertFalse(revoked["eligible"])

    def test_probe_flag_when_only_half_open(self):
        ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digests[0],
            event=_event(self.digests[0], outcome="rate_limited", seq=0, http_status=429, retry_after=0),
            expected_revision=0, now_utc=NOW)
        # remove the second health record to force HALF_OPEN selection
        (self.root / "provider_health" / f"lmstudio__{self.digests[1]}.json").unlink()
        plan = provider_failover.select_provider(
            self.registry, self._health(), priority=[self.digests[0], self.digests[1]], now_utc=NOW)
        self.assertTrue(plan["eligible"])
        self.assertEqual(plan["selected"]["effective_state"], "HALF_OPEN")
        self.assertTrue(plan["selected"]["probe"])

    def test_missing_health_and_no_eligible(self):
        health = self._health()
        health.pop(self.digests[0])
        health.pop(self.digests[1])
        plan = provider_failover.select_provider(
            self.registry, health, priority=[], now_utc=NOW)
        self.assertFalse(plan["eligible"])
        self.assertIsNone(plan["selected"])
        self.assertEqual(plan["reason_code"], "AEP-H1-004")
        reasons = {c["config_digest"]: c["ineligible_reason"] for c in plan["candidates"]}
        self.assertEqual(reasons[self.digests[0]], "health_record_missing")
        self.assertEqual(reasons[self.digests[2]], "revoked")

    def test_invalid_priority_and_read_only(self):
        before = _snapshot_tree(self.root)
        with self.assertRaises(provider_failover.ProviderFailoverError):
            provider_failover.select_provider(
                self.registry, self._health(), priority=["d" * 64], now_utc=NOW)
        with self.assertRaises(provider_failover.ProviderFailoverError):
            provider_failover.select_provider(
                self.registry, self._health(), priority=[self.digests[0], self.digests[0]], now_utc=NOW)
        provider_failover.select_provider(
            self.registry, self._health(), priority=[self.digests[0]], now_utc=NOW)
        self.assertEqual(before, _snapshot_tree(self.root))
        self.assertTrue(provider_failover.canonical_json({"b": 1, "a": 2}).startswith('{"a":2'))


class SessionHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "test@example.invalid")
        _git(self.repo, "config", "user.name", "test")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "a.txt").write_text("alpha\n", encoding="utf-8")
        (self.repo / "b.txt").write_text("beta\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "base")
        self.out = Path(self.tmp.name) / "out"
        self.out.mkdir()
        self.pack_path = self.out / "handoff.json"

    def _build(self, **kwargs):
        now_utc = kwargs.pop("now_utc", NOW)
        return sh.build_handoff_pack(
            self.repo, out_path=self.pack_path, controlled_files=["docs/a.txt", "b.txt"],
            now_utc=now_utc, **kwargs)

    def test_build_verify_render_and_zero_write_verify(self):
        pack = self._build(delta_summary_lines=["next step"], delta_referenced_files=["b.txt"],
                           target_role="chatgpt")
        self.assertEqual(pack["schema"], sh.SCHEMA)
        self.assertEqual(pack["worktree_clean"], True)
        self.assertEqual([f["path"] for f in pack["controlled_files"]], ["b.txt", "docs/a.txt"])
        report = sh.verify_handoff_pack(self.repo, self.pack_path)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["checked"]["controlled_files"], 2)
        before = _snapshot_tree(self.repo)
        again = sh.verify_handoff_pack(self.repo, self.pack_path)
        self.assertTrue(again["ok"])
        self.assertEqual(before, _snapshot_tree(self.repo))
        r1 = sh.render_handoff_prompt(self.repo, self.pack_path)
        r2 = sh.render_handoff_prompt(self.repo, self.pack_path)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["text"], r2["text"])
        self.assertIn("AEP SESSION HANDOFF v1", r1["text"])
        self.assertEqual(before, _snapshot_tree(self.repo))

    def test_target_exists_and_dirty_worktree(self):
        self._build()
        with self.assertRaises(sh.HandoffError) as ctx:
            self._build()
        self.assertEqual(ctx.exception.detail, "target_exists")
        (self.repo / "untracked.txt").write_text("x", encoding="utf-8")
        other = self.out / "other.json"
        with self.assertRaises(sh.HandoffError) as ctx:
            sh.build_handoff_pack(self.repo, out_path=other, controlled_files=["b.txt"], now_utc=NOW)
        self.assertEqual(ctx.exception.detail, "worktree_dirty")
        self.assertFalse(other.exists())

    def test_tampered_controlled_file_fails_verify(self):
        self._build()
        (self.repo / "docs" / "a.txt").write_text("alpha!\n", encoding="utf-8")
        report = sh.verify_handoff_pack(self.repo, self.pack_path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["errors"][0]["code"], "AEP-H2-003")
        self.assertEqual(report["errors"][0]["path"], "docs/a.txt")

    def test_head_drift_and_expected_commit(self):
        self._build()
        (self.repo / "b.txt").write_text("beta2\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "next")
        report = sh.verify_handoff_pack(self.repo, self.pack_path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["errors"][0]["code"], "AEP-H2-002")
        with self.assertRaises(sh.HandoffError) as ctx:
            sh.build_handoff_pack(
                self.repo, out_path=self.out / "x.json", controlled_files=["b.txt"],
                now_utc=NOW, expected_commit="0" * 40)
        self.assertEqual(ctx.exception.detail, "head_commit_mismatch")

    def test_path_escape_and_symlink_rejected(self):
        with self.assertRaises(sh.HandoffError) as ctx:
            sh.build_handoff_pack(
                self.repo, out_path=self.pack_path, controlled_files=["../outside.txt"], now_utc=NOW)
        self.assertEqual(ctx.exception.code, "AEP-H2-004")
        (self.repo / "link.txt").symlink_to(self.repo / "b.txt")
        with self.assertRaises(sh.HandoffError) as ctx:
            sh.build_handoff_pack(
                self.repo, out_path=self.pack_path, controlled_files=["link.txt"], now_utc=NOW)
        self.assertEqual(ctx.exception.code, "AEP-H2-004")

    def test_anchor_pack_and_review_state_binding(self):
        pack_sha = hashlib.sha256(b"pack body\n").hexdigest()
        manifest = b'{"schema":"aep-anchor-pack-manifest-v1"}\n'
        manifest_sha = hashlib.sha256(manifest).hexdigest()
        anchor_dir = self.repo / "anchor"
        anchor_dir.mkdir()
        (anchor_dir / f"sample.{pack_sha}.txt").write_bytes(b"pack body\n")
        (anchor_dir / f"sample.{pack_sha}.manifest.json").write_bytes(manifest)
        pointer = {
            "schema": "aep-anchor-pack-pointer-v1",
            "pack_file": f"sample.{pack_sha}.txt",
            "manifest_file": f"sample.{pack_sha}.manifest.json",
            "pack_sha256": pack_sha,
            "manifest_sha256": manifest_sha,
            "revision": "1",
        }
        (anchor_dir / "sample.latest.json").write_text(json.dumps(pointer, sort_keys=True), encoding="utf-8")
        state = review_transport.init_state("AEP", "c" * 64, 2)
        state["chunks"][0]["state"] = "ACKED"
        state["chunks"][0]["chunk_sha256"] = "d" * 64
        state["chunks"][0]["ack_text"] = "收到 1/2"
        review_rel = "review_state.json"
        (self.repo / review_rel).write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "anchor and review")
        pack = sh.build_handoff_pack(
            self.repo, out_path=self.pack_path,
            controlled_files=["b.txt", "docs/a.txt", "anchor/sample.latest.json",
                              f"anchor/sample.{pack_sha}.txt", f"anchor/sample.{pack_sha}.manifest.json", review_rel],
            now_utc=NOW, anchor_pointer="anchor/sample.latest.json", review_state=review_rel)
        self.assertEqual(pack["anchor_pack"]["pack_sha256"], pack_sha)
        self.assertEqual(pack["review_state"]["overall"], "ACTIVE")
        self.assertEqual(pack["review_state"]["chunks_acked"], 1)
        report = sh.verify_handoff_pack(self.repo, self.pack_path)
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["checked"]["anchor_pack"])
        self.assertTrue(report["checked"]["review_state"])
        (anchor_dir / f"sample.{pack_sha}.txt").write_bytes(b"tampered\n")
        bad = sh.verify_handoff_pack(self.repo, self.pack_path)
        self.assertFalse(bad["ok"])
        self.assertIn(bad["errors"][0]["code"], ("AEP-H2-001", "AEP-H2-003"))

    def test_invalid_time_precision_rejected(self):
        with self.assertRaises(sh.HandoffError):
            self._build(now_utc="2026-12-29T00:00:00.500Z")


class SchemaAndCliTests(unittest.TestCase):
    def test_new_schema_files_are_strict_and_match_python_field_sets(self):
        cases = {
            "provider-health-v1.schema.json": {
                "schema", "provider", "config_digest", "state", "policy",
                "consecutive_failures", "cooldown_until_utc", "last_outcome",
                "last_outcome_certainty", "indeterminate_count", "last_observed_at_utc",
                "last_observation_seq", "revision", "updated_at_utc",
                "reset_reason", "reset_at_utc", "reset_actor", "probe_lease",
            },
            "provider-health-event-v1.schema.json": {
                "schema", "source", "config_digest", "outcome", "observed_at_utc",
                "observation_seq", "identity_verified", "owner_id", "http_status",
                "retry_after_seconds", "lease_id",
            },
        }
        for name, expected in cases.items():
            data = json.loads((ROOT / "schemas" / name).read_text(encoding="utf-8"))
            self.assertFalse(data.get("additionalProperties", True))
            self.assertEqual(set(data["required"]), expected)
            self.assertEqual(set(data["properties"]), expected)

    def test_cli_provider_health_and_select(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(ROOT / "src")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "coord"
            root.mkdir()
            digest = "e" * 64
            def run(*args):
                return subprocess.run(
                    [sys.executable, "-m", "agent_evolution_protocol", *args],
                    cwd=str(ROOT), env={**env, "PYTHONPATH": str(ROOT / "src")},
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=120, shell=False, check=False,
                )
            proc = run("--coord-root", str(root), "coord-provider-health", "init",
                       "--provider", "lmstudio", "--config-digest", digest, "--now-utc", NOW)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            proc = run("--coord-root", str(root), "coord-provider-health-status",
                       "--provider", "lmstudio", "--config-digest", digest, "--now-utc", NOW)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["status"]["effective_state"], "HEALTHY")

    def test_error_catalog_27_codes(self):
        from agent_evolution_protocol.diagnostics import error_codes

        codes = {row["code"] for row in error_codes.catalog()["codes"]}
        self.assertEqual(len(codes), 27)
        for code in ("AEP-H1-001", "AEP-H1-004", "AEP-H2-001", "AEP-H2-004"):
            self.assertIn(code, codes)


if __name__ == "__main__":
    unittest.main()
