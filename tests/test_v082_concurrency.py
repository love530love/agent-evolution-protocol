"""v0.8.2 concurrency, fault-injection and cross-platform path evidence.

Covers the evidence gaps raised by independent review:
* H1 probe-lease fencing across real OS processes (acquisition race, expired
  takeover, stale holder fencing, config change, crash-then-takeover, bypass).
* H2 snapshot injection at every observable boundary and output atomicity.
* Windows junction/symlink/8.3/hardlink/final-path-API behaviour.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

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

_H1_RUNNER = r"""
import json, os, sys, time
from pathlib import Path
from agent_evolution_protocol.coordination import provider_health as ph
mode, root_s, provider, digest, payload_s = sys.argv[1:6]
root = Path(root_s)
payload = json.loads(payload_s)
barrier = payload.get("barrier_dir")
if barrier:
    bdir = Path(barrier)
    (bdir / ("ready_" + payload["owner_id"])).write_text(str(os.getpid()), encoding="utf-8")
    deadline = time.time() + 30
    while not (bdir / "go").exists():
        if time.time() > deadline:
            raise SystemExit("barrier timeout")
        time.sleep(0.002)
try:
    if mode == "acquire":
        st = ph.acquire_probe_lease(
            root, provider=provider, config_digest=digest,
            owner_id=payload["owner_id"], now_utc=payload["now_utc"],
            expected_revision=payload["expected_revision"],
            ttl_seconds=payload.get("ttl", 30))
        print(json.dumps({"ok": True, "state": st}, sort_keys=True))
    elif mode == "acquire_crash":
        ph.acquire_probe_lease(
            root, provider=provider, config_digest=digest,
            owner_id=payload["owner_id"], now_utc=payload["now_utc"],
            expected_revision=payload["expected_revision"],
            ttl_seconds=payload.get("ttl", 30))
        os._exit(0)
    elif mode == "record":
        st = ph.record_observation(
            root, provider=provider, config_digest=digest,
            event=payload["event"], expected_revision=payload["expected_revision"],
            now_utc=payload["now_utc"])
        print(json.dumps({"ok": True, "state": st}, sort_keys=True))
    elif mode == "hold_lock":
        from agent_evolution_protocol.coordination import _safe_paths
        state_dir = root / "provider_health"
        with _safe_paths.file_lock(state_dir, f"{provider}__{digest}.json.lock"):
            Path(payload["marker"]).write_text("locked", encoding="utf-8")
            time.sleep(payload.get("hold_seconds", 0.8))
        print(json.dumps({"ok": True}, sort_keys=True))
    else:
        raise SystemExit("unknown mode")
except ph.ProviderHealthError as exc:
    print(json.dumps({"ok": False, "code": exc.code, "detail": exc.detail}, sort_keys=True))
    sys.exit(3)
"""


def _event(digest: str, *, outcome: str = "success", seq: int = 0, at: str = NOW,
           http_status: int | None = 200, identity_verified: bool = True,
           owner_id: str = "worker-1", retry_after: int | None = None,
           lease_id: str | None = None) -> dict:
    return {
        "schema": ph.EVENT_SCHEMA,
        "source": "host-observed",
        "config_digest": digest,
        "outcome": outcome,
        "observed_at_utc": at,
        "observation_seq": seq,
        "identity_verified": identity_verified,
        "owner_id": owner_id,
        "http_status": http_status,
        "retry_after_seconds": retry_after,
        "lease_id": lease_id,
    }


def _h1_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(ROOT / "src")
    return env


def _h1_args(mode: str, root: Path, digest: str, payload: dict) -> list[str]:
    return [sys.executable, "-c", _H1_RUNNER, mode, str(root), "lmstudio", digest,
            json.dumps(payload, sort_keys=True)]


def _h1_run(mode: str, root: Path, digest: str, payload: dict) -> tuple[int, dict]:
    proc = subprocess.run(
        _h1_args(mode, root, digest, payload), cwd=str(ROOT), env=_h1_env(),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, shell=False, check=False,
    )
    out = proc.stdout.strip()
    data = json.loads(out.splitlines()[-1]) if out else {}
    return proc.returncode, data


def _h1_popen(mode: str, root: Path, digest: str, payload: dict) -> subprocess.Popen:
    return subprocess.Popen(
        _h1_args(mode, root, digest, payload), cwd=str(ROOT), env=_h1_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", shell=False,
    )


def _finish(proc: subprocess.Popen) -> tuple[int, dict]:
    out, _ = proc.communicate(timeout=120)
    data = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
    return proc.returncode, data


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=20, shell=False, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


def _tree_digest(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if path.is_file() and ".git" not in path.parts:
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


class ProviderHealthMultiprocessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.digest = "1" * 64
        ph.init_state_file(self.root, provider="lmstudio", config_digest=self.digest, now_utc=NOW)

    def _half_open(self, *, retry_after: int = 0) -> dict:
        return ph.record_observation(
            self.root, provider="lmstudio", config_digest=self.digest,
            event=_event(self.digest, outcome="rate_limited", seq=0, http_status=429,
                         retry_after=retry_after),
            expected_revision=0, now_utc=NOW)

    def _state(self) -> dict:
        return ph.load_state_file(self.root, provider="lmstudio", config_digest=self.digest)

    def test_multiprocess_simultaneous_acquire_exactly_one_success(self):
        st = self._half_open()
        self.assertEqual(st["revision"], 1)
        barrier = self.root / "barrier"
        barrier.mkdir()
        payloads = [
            {"owner_id": "w1", "now_utc": NOW, "expected_revision": 1, "ttl": 30,
             "barrier_dir": str(barrier)},
            {"owner_id": "w2", "now_utc": NOW, "expected_revision": 1, "ttl": 30,
             "barrier_dir": str(barrier)},
        ]
        procs = [_h1_popen("acquire", self.root, self.digest, p) for p in payloads]
        deadline = time.time() + 30
        while time.time() < deadline:
            if (barrier / "ready_w1").exists() and (barrier / "ready_w2").exists():
                break
            time.sleep(0.005)
        self.assertTrue((barrier / "ready_w1").exists() and (barrier / "ready_w2").exists())
        (barrier / "go").write_text("go", encoding="utf-8")
        results = [_finish(p) for p in procs]
        successes = [data for rc, data in results if rc == 0 and data.get("ok")]
        failures = [data for rc, data in results if rc != 0]
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(len(failures), 1, results)
        self.assertEqual(failures[0]["code"], "AEP-H1-002")
        self.assertIn(failures[0]["detail"], ("revision_conflict", "probe_lease_busy"))
        final = self._state()
        self.assertEqual(final["revision"], 2)
        self.assertEqual(final["probe_lease"]["owner_id"],
                         successes[0]["state"]["probe_lease"]["owner_id"])
        self.assertEqual(final["consecutive_failures"], 1)

    def test_multiprocess_lock_contention_serializes(self):
        self._half_open()
        marker = self.root / "lock_held.marker"
        holder = _h1_popen("hold_lock", self.root, self.digest, {
            "marker": str(marker), "hold_seconds": 0.5, "owner_id": "holder"})
        deadline = time.time() + 30
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.005)
        self.assertTrue(marker.exists(), "holder did not acquire the lock in time")
        started = time.monotonic()
        leased = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="waiter",
            now_utc=NOW, expected_revision=1, ttl_seconds=30)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertEqual(leased["probe_lease"]["owner_id"], "waiter")
        rc, data = _finish(holder)
        self.assertEqual(rc, 0, data)

    def test_multiprocess_expired_takeover_fences_old_holder(self):
        self._half_open()
        lease1 = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="w1",
            now_utc=NOW, expected_revision=1, ttl_seconds=10)
        self.assertEqual(lease1["revision"], 2)
        lease2 = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="w2",
            now_utc="2026-12-29T00:00:20Z", expected_revision=2, ttl_seconds=10)
        self.assertEqual(lease2["revision"], 3)
        self.assertEqual(lease2["probe_lease"]["owner_id"], "w2")
        self.assertEqual(lease2["consecutive_failures"], 1)  # expiry never counts as failure
        stale_event = _event(
            self.digest, seq=1, at="2026-12-29T00:00:20Z", owner_id="w1",
            lease_id=lease1["probe_lease"]["lease_id"])
        before = self._state()
        # Stale revision -> CAS conflict; current revision -> lease mismatch.
        rc1, data1 = _h1_run("record", self.root, self.digest, {
            "event": stale_event, "expected_revision": 2, "now_utc": "2026-12-29T00:00:20Z"})
        self.assertNotEqual(rc1, 0)
        self.assertEqual(data1["detail"], "revision_conflict")
        rc2, data2 = _h1_run("record", self.root, self.digest, {
            "event": stale_event, "expected_revision": 3, "now_utc": "2026-12-29T00:00:20Z"})
        self.assertNotEqual(rc2, 0)
        self.assertEqual(data2["detail"], "probe_lease_mismatch")
        self.assertEqual(before, self._state())
        fresh_event = _event(
            self.digest, seq=1, at="2026-12-29T00:00:20Z", owner_id="w2",
            lease_id=lease2["probe_lease"]["lease_id"])
        rc3, data3 = _h1_run("record", self.root, self.digest, {
            "event": fresh_event, "expected_revision": 3, "now_utc": "2026-12-29T00:00:20Z"})
        self.assertEqual(rc3, 0, data3)
        self.assertEqual(data3["state"]["state"], "HEALTHY")
        self.assertEqual(data3["state"]["revision"], 4)

    def test_multiprocess_old_and_new_holder_submit_race(self):
        self._half_open()
        lease1 = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="w1",
            now_utc=NOW, expected_revision=1, ttl_seconds=10)
        lease2 = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="w2",
            now_utc="2026-12-29T00:00:20Z", expected_revision=2, ttl_seconds=10)
        old_event = _event(self.digest, seq=1, at="2026-12-29T00:00:20Z", owner_id="w1",
                           lease_id=lease1["probe_lease"]["lease_id"])
        new_event = _event(self.digest, seq=1, at="2026-12-29T00:00:20Z", owner_id="w2",
                           lease_id=lease2["probe_lease"]["lease_id"])
        procs = [
            _h1_popen("record", self.root, self.digest, {
                "event": old_event, "expected_revision": 3, "now_utc": "2026-12-29T00:00:20Z"}),
            _h1_popen("record", self.root, self.digest, {
                "event": new_event, "expected_revision": 3, "now_utc": "2026-12-29T00:00:20Z"}),
        ]
        results = [_finish(p) for p in procs]
        winners = [data for rc, data in results if rc == 0 and data.get("ok")]
        losers = [data for rc, data in results if rc != 0]
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(len(losers), 1, results)
        self.assertEqual(winners[0]["state"]["state"], "HEALTHY")
        self.assertEqual(winners[0]["state"]["last_observation_seq"], 1)
        self.assertEqual(self._state()["revision"], 4)

    def test_multiprocess_config_change_rejects_old_lease(self):
        self._half_open()
        lease = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="w1",
            now_utc=NOW, expected_revision=1, ttl_seconds=30)
        other_digest = "2" * 64
        before = self._state()
        rc, data = _h1_run("record", self.root, self.digest, {
            "event": _event(other_digest, seq=1, owner_id="w1",
                            lease_id=lease["probe_lease"]["lease_id"]),
            "expected_revision": 2, "now_utc": NOW})
        self.assertNotEqual(rc, 0)
        self.assertEqual(data["detail"], "event_config_digest_mismatch")
        self.assertEqual(before, self._state())
        # A different config tuple has no state file; the old lease cannot create one.
        rc2, data2 = _h1_run("record", self.root, other_digest, {
            "event": _event(other_digest, seq=1, owner_id="w1",
                            lease_id=lease["probe_lease"]["lease_id"]),
            "expected_revision": 2, "now_utc": NOW})
        self.assertNotEqual(rc2, 0)
        self.assertEqual(data2["code"], "AEP-H1-001")
        self.assertFalse((self.root / "provider_health" / f"lmstudio__{other_digest}.json").exists())

    def test_multiprocess_crash_after_acquire_then_new_process_takeover(self):
        self._half_open()
        rc, data = _h1_run("acquire_crash", self.root, self.digest, {
            "owner_id": "crashed", "now_utc": NOW, "expected_revision": 1, "ttl": 5})
        self.assertEqual(rc, 0, data)
        crashed = self._state()
        self.assertEqual(crashed["probe_lease"]["owner_id"], "crashed")
        self.assertEqual(crashed["revision"], 2)
        view = ph.status_view(self.root, provider="lmstudio", config_digest=self.digest,
                              now_utc="2026-12-29T00:00:03Z")
        self.assertTrue(view["probe_lease_active"])
        view_late = ph.status_view(self.root, provider="lmstudio", config_digest=self.digest,
                                   now_utc="2026-12-29T00:00:10Z")
        self.assertFalse(view_late["probe_lease_active"])
        rc2, data2 = _h1_run("acquire", self.root, self.digest, {
            "owner_id": "successor", "now_utc": "2026-12-29T00:00:10Z",
            "expected_revision": 2, "ttl": 10})
        self.assertEqual(rc2, 0, data2)
        self.assertEqual(data2["state"]["probe_lease"]["owner_id"], "successor")
        self.assertEqual(data2["state"]["revision"], 3)
        self.assertEqual(data2["state"]["consecutive_failures"], 1)
        rc3, data3 = _h1_run("record", self.root, self.digest, {
            "event": _event(self.digest, seq=1, at="2026-12-29T00:00:10Z", owner_id="successor",
                            lease_id=data2["state"]["probe_lease"]["lease_id"]),
            "expected_revision": 3, "now_utc": "2026-12-29T00:00:10Z"})
        self.assertEqual(rc3, 0, data3)
        self.assertEqual(data3["state"]["state"], "HEALTHY")

    def test_no_state_mutation_bypasses_half_open_lease(self):
        self._half_open()
        lease = ph.acquire_probe_lease(
            self.root, provider="lmstudio", config_digest=self.digest, owner_id="w1",
            now_utc=NOW, expected_revision=1, ttl_seconds=30)
        before = self._state()
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.init_state_file(self.root, provider="lmstudio", config_digest=self.digest, now_utc=NOW)
        self.assertEqual(ctx.exception.detail, "state_exists")
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.reset_identity_lock(
                self.root, provider="lmstudio", config_digest=self.digest,
                reason="no lock", now_utc=NOW, expected_revision=lease["revision"])
        self.assertEqual(ctx.exception.detail, "reset_not_allowed")
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.transition_health_state(
                before, _event(self.digest, seq=1), now_utc=NOW)
        self.assertEqual(ctx.exception.detail, "probe_lease_required")
        with self.assertRaises(ph.ProviderHealthError) as ctx:
            ph.record_observation(
                self.root, provider="lmstudio", config_digest=self.digest,
                event=_event(self.digest, seq=1), expected_revision=lease["revision"], now_utc=NOW)
        self.assertEqual(ctx.exception.detail, "probe_lease_required")
        self.assertEqual(before, self._state())


class SessionHandoffInjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "test@example.invalid")
        _git(self.repo, "config", "user.name", "test")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "a.txt").write_text("alpha\n", encoding="utf-8")
        (self.repo / "b.txt").write_text("beta\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "base")
        self.out = self.base / "out"
        self.out.mkdir()
        self.pack_path = self.out / "handoff.json"

    def _build(self, **kwargs):
        return sh.build_handoff_pack(
            self.repo, out_path=self.pack_path,
            controlled_files=["docs/a.txt", "b.txt"], now_utc=NOW, **kwargs)

    def _assert_failed_clean(self, exc: Exception):
        self.assertFalse(self.pack_path.exists())
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertTrue(isinstance(exc, sh.HandoffError))

    def test_change_after_first_snapshot_detected(self):
        original = sh._collect_snapshot
        calls = {"n": 0}

        def wrapper(*args, **kwargs):
            snap = original(*args, **kwargs)
            calls["n"] += 1
            if calls["n"] == 1:
                (self.repo / "docs" / "a.txt").write_text("alpha changed\n", encoding="utf-8")
            return snap

        with mock.patch.object(sh, "_collect_snapshot", side_effect=wrapper):
            with self.assertRaises(sh.HandoffError) as ctx:
                self._build()
        self.assertIn(ctx.exception.code, ("AEP-H2-002", "AEP-H2-003"))
        self._assert_failed_clean(ctx.exception)

    def test_change_during_second_stage_read_detected(self):
        original = sh.safe_read_bytes
        calls = {"n": 0}

        def wrapper(base, relative, **kwargs):
            data = original(base, relative, **kwargs)
            calls["n"] += 1
            if calls["n"] == 3:  # stage 2 first controlled file read just completed
                (self.repo / "docs" / "a.txt").write_text("alpha during stage2\n", encoding="utf-8")
            return data

        with mock.patch.object(sh, "safe_read_bytes", side_effect=wrapper):
            with self.assertRaises(sh.HandoffError) as ctx:
                self._build()
        self.assertIn(ctx.exception.code, ("AEP-H2-002", "AEP-H2-003"))
        self._assert_failed_clean(ctx.exception)

    def test_change_after_second_snapshot_before_publish_detected(self):
        original = sh._collect_snapshot
        calls = {"n": 0}

        def wrapper(*args, **kwargs):
            snap = original(*args, **kwargs)
            calls["n"] += 1
            if calls["n"] == 2:
                (self.repo / "b.txt").write_text("beta after stage2\n", encoding="utf-8")
            return snap

        with mock.patch.object(sh, "_collect_snapshot", side_effect=wrapper):
            with self.assertRaises(sh.HandoffError) as ctx:
                self._build()
        self.assertIn(ctx.exception.code, ("AEP-H2-002", "AEP-H2-003"))
        self._assert_failed_clean(ctx.exception)

    def test_change_after_final_check_is_caught_by_verify(self):
        original_publish = sh.atomic_publish_no_clobber

        def publish_wrapper(directory, filename, data, **kwargs):
            (self.repo / "b.txt").write_text("beta after final check\n", encoding="utf-8")
            return original_publish(directory, filename, data, **kwargs)

        with mock.patch.object(sh, "atomic_publish_no_clobber", side_effect=publish_wrapper):
            pack = self._build()
        self.assertEqual(pack["controlled_files"][0]["path"], "b.txt")
        report = sh.verify_handoff_pack(self.repo, self.pack_path)
        self.assertFalse(report["ok"])
        self.assertEqual(report["errors"][0]["code"], "AEP-H2-003")

    def test_existing_target_never_overwritten(self):
        self.pack_path.write_text("keep me\n", encoding="utf-8")
        with self.assertRaises(sh.HandoffError) as ctx:
            self._build()
        self.assertEqual(ctx.exception.detail, "target_exists")
        self.assertEqual(self.pack_path.read_text(encoding="utf-8"), "keep me\n")
        self.assertEqual(list(self.out.iterdir()), [self.pack_path])

    def test_anchor_pointer_and_pack_read_mix_detected(self):
        pack_sha = hashlib.sha256(b"pack body\n").hexdigest()
        manifest = b'{"schema":"aep-anchor-pack-manifest-v1"}\n'
        manifest_sha = hashlib.sha256(manifest).hexdigest()
        anchor_dir = self.repo / "anchor"
        anchor_dir.mkdir()
        pack_rel = f"anchor/sample.{pack_sha}.txt"
        manifest_rel = f"anchor/sample.{pack_sha}.manifest.json"
        pointer_rel = "anchor/sample.latest.json"
        (self.repo / pack_rel).write_bytes(b"pack body\n")
        (self.repo / manifest_rel).write_bytes(manifest)
        pointer = {
            "schema": "aep-anchor-pack-pointer-v1",
            "pack_file": f"sample.{pack_sha}.txt",
            "manifest_file": f"sample.{pack_sha}.manifest.json",
            "pack_sha256": pack_sha,
            "manifest_sha256": manifest_sha,
            "revision": "1",
        }
        (self.repo / pointer_rel).write_text(json.dumps(pointer, sort_keys=True), encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "anchor")
        original = sh.safe_read_bytes
        state = {"mutated": False}

        def wrapper(base, relative, **kwargs):
            data = original(base, relative, **kwargs)
            if relative == pointer_rel and not state["mutated"]:
                state["mutated"] = True
                (self.repo / pack_rel).write_bytes(b"pack body changed\n")
            return data

        with mock.patch.object(sh, "safe_read_bytes", side_effect=wrapper):
            with self.assertRaises(sh.HandoffError) as ctx:
                self._build(anchor_pointer=pointer_rel)
        self.assertEqual(ctx.exception.code, "AEP-H2-001")
        self.assertEqual(ctx.exception.detail, "anchor_pack_sha_mismatch")
        self._assert_failed_clean(ctx.exception)

    def test_review_state_change_between_read_and_validate_detected(self):
        state = review_transport.init_state("AEP", "c" * 64, 2)
        review_rel = "review_state.json"
        review_path = self.repo / review_rel
        review_path.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "review")
        original = sh.review_transport.validate_state

        def wrapper(obj):
            validated = original(obj)
            review_path.write_text(json.dumps(validated, sort_keys=True, indent=2), encoding="utf-8")
            return validated

        with mock.patch.object(sh.review_transport, "validate_state", side_effect=wrapper):
            with self.assertRaises(sh.HandoffError) as ctx:
                self._build(review_state=review_rel)
        self.assertIn(ctx.exception.code, ("AEP-H2-001", "AEP-H2-002"))
        self._assert_failed_clean(ctx.exception)

    def test_verify_render_zero_side_effects_and_repeatable(self):
        self._build(delta_summary_lines=["next"], delta_referenced_files=["b.txt"])
        repo_before = _tree_digest(self.repo)
        out_before = _tree_digest(self.out)
        report = sh.verify_handoff_pack(self.repo, self.pack_path)
        self.assertTrue(report["ok"], report)
        self.assertEqual(repo_before, _tree_digest(self.repo))
        self.assertEqual(out_before, _tree_digest(self.out))
        first = sh.render_handoff_prompt(self.repo, self.pack_path)
        second = sh.render_handoff_prompt(self.repo, self.pack_path)
        self.assertTrue(first["ok"])
        self.assertEqual(first["text"], second["text"])
        self.assertEqual(repo_before, _tree_digest(self.repo))
        self.assertEqual(out_before, _tree_digest(self.out))

    def test_json_key_order_does_not_change_digest_or_render(self):
        pack = self._build()
        first = sh.render_handoff_prompt(self.repo, self.pack_path)
        self.assertTrue(first["ok"])
        reordered = dict(reversed(list(pack.items())))
        self.pack_path.write_text(
            json.dumps(reordered, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report = sh.verify_handoff_pack(self.repo, self.pack_path)
        self.assertTrue(report["ok"], report)
        second = sh.render_handoff_prompt(self.repo, self.pack_path)
        self.assertTrue(second["ok"])
        self.assertEqual(first["text"], second["text"])

    def test_missing_malformed_oversize_pack_errors_are_structured(self):
        cases = {
            "missing.json": (None, "AEP-H2-001"),
            "invalid_utf8.json": (b"\xff\xfe\x00", "AEP-H2-001"),
            "malformed.json": (b"{not json", "AEP-H2-001"),
            "duplicate.json": (b'{"a":1,"a":2}', "AEP-H2-001"),
            "oversize.json": (b"x" * (sh.MAX_PACK_BYTES + 1), "AEP-H2-001"),
        }
        for name, (content, expected_code) in cases.items():
            path = self.out / name
            if content is not None:
                path.write_bytes(content)
            with self.subTest(name=name):
                report = sh.verify_handoff_pack(self.repo, path)
                self.assertFalse(report["ok"])
                self.assertEqual(report["errors"][0]["code"], expected_code)
                rendered = sh.render_handoff_prompt(self.repo, path)
                self.assertFalse(rendered["ok"])
                self.assertEqual(rendered["errors"][0]["code"], expected_code)


class PosixAncestorSymlinkTests(unittest.TestCase):
    @unittest.skipUnless(os.name != "nt", "POSIX-only ancestor symlink evidence")
    def test_posix_ancestor_symlink_rejected_across_h1_h2_and_locks(self):
        digest = "1" * 64
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            (outside / "sub").mkdir()
            (outside / "sub" / "secret.txt").write_bytes(b"secret\n")
            link = base / "rootlink"
            link.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                _safe_paths.safe_read_bytes(link / "sub", "secret.txt", max_bytes=1024)
            self.assertEqual(ctx.exception.detail, "symlink_or_reparse_rejected")
            with self.assertRaises(_safe_paths.PathSafetyError) as ctx2:
                with _safe_paths.file_lock(link / "sub", "x.lock"):
                    pass
            self.assertEqual(ctx2.exception.detail, "symlink_or_reparse_rejected")

            coord_real = outside / "coord"
            coord_real.mkdir()
            coord_link = link / "coord"
            with self.assertRaises(ph.ProviderHealthError) as ctx3:
                ph.init_state_file(coord_link, provider="lmstudio", config_digest=digest, now_utc=NOW)
            self.assertEqual(ctx3.exception.detail, "symlink_or_reparse_rejected")
            self.assertFalse((coord_real / "provider_health").exists())
            ph.init_state_file(coord_real, provider="lmstudio", config_digest=digest, now_utc=NOW)
            with self.assertRaises(ph.ProviderHealthError) as ctx4:
                ph.load_state_file(coord_link, provider="lmstudio", config_digest=digest)
            self.assertEqual(ctx4.exception.detail, "symlink_or_reparse_rejected")
            with self.assertRaises(ph.ProviderHealthError) as ctx5:
                ph.record_observation(
                    coord_link, provider="lmstudio", config_digest=digest,
                    event=_event(digest, outcome="rate_limited", seq=0, http_status=429,
                                 retry_after=0),
                    expected_revision=0, now_utc=NOW)
            self.assertEqual(ctx5.exception.detail, "symlink_or_reparse_rejected")

            repo_real = outside / "repo"
            repo_real.mkdir()
            _git(repo_real, "init", "-q")
            _git(repo_real, "config", "user.email", "test@example.invalid")
            _git(repo_real, "config", "user.name", "test")
            (repo_real / "b.txt").write_bytes(b"beta\n")
            _git(repo_real, "add", ".")
            _git(repo_real, "commit", "-q", "-m", "base")
            out_real = outside / "out"
            out_real.mkdir()
            repo_link = link / "repo"
            with self.assertRaises(sh.HandoffError) as ctx6:
                sh.build_handoff_pack(
                    repo_link, out_path=out_real / "p.json", controlled_files=["b.txt"],
                    now_utc=NOW)
            self.assertEqual(ctx6.exception.code, "AEP-H2-004")
            self.assertEqual(ctx6.exception.detail, "symlink_or_reparse_rejected")
            self.assertFalse((out_real / "p.json").exists())
            out_link = link / "out"
            with self.assertRaises(sh.HandoffError) as ctx7:
                sh.build_handoff_pack(
                    repo_real, out_path=out_link / "p.json", controlled_files=["b.txt"],
                    now_utc=NOW)
            self.assertEqual(ctx7.exception.code, "AEP-H2-004")
            self.assertIn(ctx7.exception.detail, ("output_directory_unsafe", "symlink_or_reparse_rejected"))
            self.assertFalse((out_real / "p.json").exists())
            sh.build_handoff_pack(
                repo_real, out_path=out_real / "ok.json", controlled_files=["b.txt"],
                now_utc=NOW)
            report = sh.verify_handoff_pack(repo_link, out_real / "ok.json")
            self.assertFalse(report["ok"])
            self.assertEqual(report["errors"][0]["code"], "AEP-H2-004")


class DirectoryIdentityBindingTests(unittest.TestCase):
    """Deterministic stat/open TOCTOU evidence (R26 P1).

    A real race cannot be scheduled deterministically, so these tests simulate
    the two observable divergences an attacker's replacement creates:

    * the component ``stat`` seen by the verifier belongs to a different inode
      than the directory that ``open`` actually returns (simulated by
      intercepting ``os.stat`` for one component name), and
    * ``Path.resolve()`` returns a different directory than the one whose
      identity was verified (simulated by intercepting ``Path.resolve``).

    Both must fail closed with an identity error, on every H1/H2 entry point.
    """

    @unittest.skipUnless(os.name != "nt", "POSIX-only dir_fd identity evidence")
    def test_posix_component_stat_open_identity_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            victim = base / "victim"
            victim.mkdir()
            (victim / "f.txt").write_bytes(b"data\n")
            decoy = base / "decoy"
            decoy.mkdir()
            decoy_stat = os.stat(decoy)

            real_stat = os.stat

            def swapped_stat(path, *args, **kwargs):
                if kwargs.get("dir_fd") is not None and path == "victim":
                    return decoy_stat
                return real_stat(path, *args, **kwargs)

            # 1. verify_directory: the walk must reject the divergence.
            with mock.patch.object(os, "stat", swapped_stat):
                with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                    _safe_paths.verify_directory(victim)
                self.assertEqual(ctx.exception.detail, "directory_identity_mismatch")

                # 2. file_lock (H1): base walk hits the same divergence.
                with self.assertRaises(_safe_paths.PathSafetyError) as ctx2:
                    with _safe_paths.file_lock(victim, "x.lock"):
                        pass
                self.assertEqual(ctx2.exception.detail, "directory_identity_mismatch")

                # 3. safe_read_bytes with an intermediate component (H1/H2 read path).
                with self.assertRaises(_safe_paths.PathSafetyError) as ctx3:
                    _safe_paths.safe_read_bytes(base, "victim/f.txt", max_bytes=1024)
                self.assertEqual(ctx3.exception.detail, "directory_identity_mismatch")

            # Without the simulated divergence the same entries must succeed,
            # proving the rejection came from the identity check itself.
            _safe_paths.verify_directory(victim)
            with _safe_paths.file_lock(victim, "y.lock"):
                pass
            data, _st = _safe_paths.safe_read_bytes(base, "victim/f.txt", max_bytes=1024)
            self.assertEqual(data, b"data\n")

    def test_verified_root_identity_binding_rejected(self):
        # Path.resolve() returning a different directory than the verified
        # identity must fail closed (simulated resolve-side swap).
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            repo.mkdir()
            (repo / "a.txt").write_bytes(b"alpha\n")
            decoy = base / "decoy"
            decoy.mkdir()
            out = base / "out"
            out.mkdir()
            with mock.patch.object(Path, "resolve", lambda self, **kwargs: decoy):
                with self.assertRaises(sh.HandoffError) as ctx:
                    sh.build_handoff_pack(
                        repo, out_path=out / "p.json", controlled_files=["a.txt"],
                        now_utc=NOW)
            self.assertEqual(ctx.exception.code, "AEP-H2-004")
            self.assertEqual(ctx.exception.detail, "verified_root_identity_mismatch")
            self.assertFalse((out / "p.json").exists())


class VerifiedRootIdentityContinuityTests(unittest.TestCase):
    """R27 P1/P2 evidence: the verified root identity stays bound to actual use.

    A real same-privilege replacement cannot be scheduled deterministically, so
    these tests inject the two observable divergences:

    * a root whose current identity differs from the verified identity must be
      rejected by ``safe_read_bytes`` and by ``_git_state`` (real checks, both
      platforms), and
    * a replacement that happens after ``_verified_root`` returns but before
      the first use is simulated by intercepting ``directory_identity`` so it
      reports the decoy identity from the third call onward -- every entry
      point (build, verify, render) must fail closed.
    """

    def test_safe_read_bytes_expected_root_identity_anchored(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dir_a = base / "a"
            dir_a.mkdir()
            (dir_a / "f.txt").write_bytes(b"alpha\n")
            (dir_a / "sub").mkdir()
            (dir_a / "sub" / "nested.txt").write_bytes(b"nested\n")
            dir_b = base / "b"
            dir_b.mkdir()
            identity_a = _safe_paths.directory_identity(dir_a)
            identity_b = _safe_paths.directory_identity(dir_b)
            data, _st = _safe_paths.safe_read_bytes(
                dir_a, "f.txt", max_bytes=1024, expected_root_identity=identity_a)
            self.assertEqual(data, b"alpha\n")
            # Nested path: the intermediate walk must not confuse the root
            # anchor with the intermediate directory identity (R28 regression).
            data, _st = _safe_paths.safe_read_bytes(
                dir_a, "sub/nested.txt", max_bytes=1024, expected_root_identity=identity_a)
            self.assertEqual(data, b"nested\n")
            with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                _safe_paths.safe_read_bytes(
                    dir_a, "f.txt", max_bytes=1024, expected_root_identity=identity_b)
            self.assertEqual(ctx.exception.detail, "verified_root_identity_mismatch")
            with self.assertRaises(_safe_paths.PathSafetyError) as ctx2:
                _safe_paths.safe_read_bytes(
                    dir_a, "sub/nested.txt", max_bytes=1024, expected_root_identity=identity_b)
            self.assertEqual(ctx2.exception.detail, "verified_root_identity_mismatch")

    def test_git_state_identity_checks_bound_around_subprocess(self):
        git_called = {"n": 0}
        real_git = sh._git

        def counting_git(root, *args):
            git_called["n"] += 1
            return real_git(root, *args)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _git(repo, "init", "-q")
            _git(repo, "config", "user.email", "test@example.invalid")
            _git(repo, "config", "user.name", "test")
            (repo / "a.txt").write_bytes(b"alpha\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "base")
            decoy = Path(tmp) / "decoy"
            decoy.mkdir()
            real_identity = sh.directory_identity(repo)
            decoy_identity = sh.directory_identity(decoy)

            # Wrong expected identity: pre-check must reject before git runs.
            with mock.patch.object(sh, "_git", counting_git):
                with self.assertRaises(sh.HandoffError) as ctx:
                    sh._git_state(repo, decoy_identity)
            self.assertEqual(ctx.exception.code, "AEP-H2-004")
            self.assertEqual(ctx.exception.detail, "verified_root_identity_mismatch")
            self.assertEqual(git_called["n"], 0)

            # Correct expected identity: git runs and state is returned.
            with mock.patch.object(sh, "_git", counting_git):
                state = sh._git_state(repo, real_identity)
            self.assertTrue(state["worktree_clean"])
            self.assertGreater(git_called["n"], 0)

            # Replacement during git (post-check divergence): results rejected.
            before = git_called["n"]
            with mock.patch.object(sh, "_git", counting_git), \
                 mock.patch.object(sh, "directory_identity",
                                   mock.Mock(side_effect=[real_identity, decoy_identity])):
                with self.assertRaises(sh.HandoffError) as ctx2:
                    sh._git_state(repo, real_identity)
            self.assertEqual(ctx2.exception.detail, "verified_root_identity_mismatch")
            self.assertEqual(git_called["n"], before + 3)

    def _inject_replacement_after_verification(self, repo: Path, decoy: Path):
        """Return a patched directory_identity that reports the decoy identity
        from the third call onward (simulating a replacement after
        ``_verified_root`` returned, before the first use)."""
        real = sh.directory_identity
        decoy_identity = real(decoy)
        calls = {"n": 0}

        def swapped(base, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] <= 2:
                return real(base, *args, **kwargs)
            return decoy_identity

        return swapped

    def _make_repo(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "test@example.invalid")
        _git(repo, "config", "user.name", "test")
        (repo / "a.txt").write_bytes(b"alpha\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "base")
        return repo

    def test_build_rejects_replacement_after_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            decoy = base / "decoy"
            decoy.mkdir()
            out = base / "out"
            out.mkdir()
            with mock.patch.object(sh, "directory_identity",
                                   self._inject_replacement_after_verification(repo, decoy)):
                with self.assertRaises(sh.HandoffError) as ctx:
                    sh.build_handoff_pack(
                        repo, out_path=out / "p.json", controlled_files=["a.txt"],
                        now_utc=NOW)
            self.assertEqual(ctx.exception.code, "AEP-H2-004")
            self.assertEqual(ctx.exception.detail, "verified_root_identity_mismatch")
            self.assertFalse((out / "p.json").exists())

    def test_verify_and_render_reject_replacement_after_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = self._make_repo(base)
            out = base / "out"
            out.mkdir()
            decoy = base / "decoy"
            decoy.mkdir()
            pack = sh.build_handoff_pack(
                repo, out_path=out / "p.json", controlled_files=["a.txt"], now_utc=NOW)
            report_ok = sh.verify_handoff_pack(repo, out / "p.json")
            self.assertTrue(report_ok["ok"])
            for entry in (sh.verify_handoff_pack, sh.render_handoff_prompt):
                with mock.patch.object(sh, "directory_identity",
                                       self._inject_replacement_after_verification(repo, decoy)):
                    result = entry(repo, out / "p.json")
                self.assertFalse(result["ok"])
                self.assertEqual(result["errors"][0]["code"], "AEP-H2-004")
                self.assertEqual(result["errors"][0]["detail"],
                                 "verified_root_identity_mismatch")
            # Without injection the same entries still verify cleanly.
            self.assertTrue(sh.verify_handoff_pack(repo, out / "p.json")["ok"])
            self.assertEqual(sh.build_handoff_pack(
                repo, out_path=out / "q.json", controlled_files=["a.txt"],
                now_utc=NOW)["handoff_sha256"], pack["handoff_sha256"])

    @unittest.skipUnless(os.name == "nt", "Windows zero-ino identity policy")
    def test_windows_directory_identity_zero_ino_rejected(self):
        fake = mock.Mock()
        fake.st_mode = 0o40755  # S_IFDIR | 0o755
        fake.st_dev = 1
        fake.st_ino = 0
        fake.st_file_attributes = 0
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "d").mkdir()
            with mock.patch.object(_safe_paths, "_lstat_checked", mock.Mock(return_value=fake)):
                with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                    _safe_paths.directory_identity(base / "d")
            self.assertEqual(ctx.exception.detail, "identity_unverifiable")
            # Control: a real directory identity is verifiable and non-zero.
            identity = _safe_paths.directory_identity(base / "d")
            self.assertNotEqual(identity[1], 0)

    @unittest.skipUnless(os.name == "nt", "Windows pre/post read identity evidence")
    def test_windows_read_rejects_real_root_replacement_during_open(self):
        # R30 P1-2: a REAL A->B directory replacement executed at the file-open
        # injection point.  The read then actually opens B's file (file-level
        # identity checks all pass, because the path now IS B), and only the
        # post-read root identity re-check catches it -- no replaced-directory
        # content reaches the caller.  Real os.open/os.lstat are preserved.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dir_a = base / "a"
            dir_a.mkdir()
            (dir_a / "f.txt").write_bytes(b"content-from-a\n")
            dir_b = base / "b"
            dir_b.mkdir()
            (dir_b / "f.txt").write_bytes(b"content-from-b\n")
            identity_a = _safe_paths.directory_identity(dir_a)
            real_open = os.open
            state = {"swapped": False}

            def swapping_open(path, *args, **kwargs):
                # Inject the real replacement exactly at the file-open moment,
                # before the kernel resolves the path.
                if not state["swapped"] and os.path.normcase(os.path.abspath(str(path))) == \
                        os.path.normcase(os.path.abspath(str(dir_a / "f.txt"))):
                    os.rename(dir_a, base / "a_old")
                    os.rename(dir_b, dir_a)
                    state["swapped"] = True
                return real_open(path, *args, **kwargs)

            with mock.patch.object(os, "open", swapping_open):
                with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                    _safe_paths.safe_read_bytes(
                        dir_a, "f.txt", max_bytes=1024, expected_root_identity=identity_a)
            self.assertEqual(ctx.exception.detail, "verified_root_identity_mismatch")
            self.assertTrue(state["swapped"])
            # Restore the original layout so TemporaryDirectory can clean up.
            if state["swapped"]:
                os.rename(dir_a, dir_b)
                os.rename(base / "a_old", dir_a)
            # Control: after restore, the verified root reads its own content.
            data, _st = _safe_paths.safe_read_bytes(
                dir_a, "f.txt", max_bytes=1024, expected_root_identity=identity_a)
            self.assertEqual(data, b"content-from-a\n")

    @unittest.skipUnless(os.name == "nt", "Windows pre/post read identity evidence")
    def test_windows_read_rejects_midread_root_replacement(self):
        # Unit-level evidence for the post-read reject branch: the read result
        # is discarded when the post-read identity check observes divergence
        # (simulated via intercepted lstat; see the real-replacement test above
        # for the end-to-end evidence).
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dir_a = base / "a"
            dir_a.mkdir()
            (dir_a / "f.txt").write_bytes(b"secret-from-a\n")
            dir_b = base / "b"
            dir_b.mkdir()
            (dir_b / "f.txt").write_bytes(b"secret-from-b\n")
            identity_a = _safe_paths.directory_identity(dir_a)
            identity_b = _safe_paths.directory_identity(dir_b)
            real_open = os.open
            real_lstat = os.lstat
            state = {"opened": False}

            def tracking_open(path, *args, **kwargs):
                result = real_open(path, *args, **kwargs)
                if str(path).replace("/", "\\").lower().endswith("\\a\\f.txt"):
                    state["opened"] = True
                return result

            def swapped_lstat(path, *args, **kwargs):
                if state["opened"] and os.path.abspath(str(path)) == os.path.abspath(str(dir_a)):
                    return real_lstat(dir_b)
                return real_lstat(path, *args, **kwargs)

            with mock.patch.object(os, "open", tracking_open), \
                 mock.patch.object(os, "lstat", swapped_lstat):
                with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                    _safe_paths.safe_read_bytes(
                        dir_a, "f.txt", max_bytes=1024, expected_root_identity=identity_a)
            self.assertEqual(ctx.exception.detail, "verified_root_identity_mismatch")
            # Control without the injected post-read divergence: the read
            # succeeds and returns the verified root's content.
            data, _st = _safe_paths.safe_read_bytes(
                dir_a, "f.txt", max_bytes=1024, expected_root_identity=identity_a)
            self.assertEqual(data, b"secret-from-a\n")

    def test_platform_guarantee_contract_is_documented(self):
        # VETO guard: the Windows path-level checks must never be described as
        # equivalent to POSIX fd identity anchoring, and the residual windows
        # must stay explicitly documented in both module docstrings.
        sp_doc = " ".join((_safe_paths.__doc__ or "").split())
        sh_doc = " ".join((sh.__doc__ or "").split())
        self.assertIn("does NOT provide the same continuous handle-level identity binding",
                      sp_doc)
        self.assertIn("not claimed to be eliminated", sp_doc)
        self.assertIn("verification-time identity anchoring only", sp_doc)
        # The first platform statement must be qualified per-platform: no
        # unconditional fd-anchoring claim may survive in the handoff docstring
        # (R30 P1-1).
        self.assertIn("POSIX reads compare the identity of the actually opened base fd",
                      sh_doc)
        self.assertIn("verification-time anchoring only", sh_doc)
        self.assertIn("not equivalent to POSIX", sh_doc)
        self.assertIn("not claimed to be eliminated", sh_doc)
        self.assertNotIn("Every subsequent file read is anchored to that identity", sh_doc)
        # R31 P1: the same per-platform grading must hold in _verified_root's
        # own docstring -- no unconditional cross-platform binding claim.
        vr_doc = " ".join((sh._verified_root.__doc__ or "").split())
        self.assertIn("no cross-platform continuous identity binding is claimed", vr_doc)
        self.assertIn("POSIX reads are anchored to the identity of the actually opened base fd", vr_doc)
        self.assertIn("pre-open/post-read path identity checks only", vr_doc)
        self.assertIn("not claimed to be eliminated", vr_doc)
        self.assertNotIn("every subsequent git/file operation on the root receives it", vr_doc)


class WindowsPathSafetyTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows-only path safety evidence")
    def test_windows_normalization_variants(self):
        self.assertEqual(
            _safe_paths._normalize_windows_path(r"\\?\C:\Temp\Mixed\Path"),
            os.path.normcase(os.path.abspath(r"C:\Temp\Mixed\Path")))
        self.assertEqual(
            _safe_paths._normalize_windows_path(r"\\?\UNC\server\share\dir"),
            os.path.normcase(os.path.abspath(r"\\server\share\dir")))
        self.assertEqual(
            _safe_paths._normalize_windows_path(r"C:\Temp\A\..\B"),
            _safe_paths._normalize_windows_path(r"C:\Temp\B"))

    @unittest.skipUnless(os.name == "nt", "Windows-only path safety evidence")
    def test_windows_junction_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "root"
            outside = Path(tmp) / "outside"
            base.mkdir()
            outside.mkdir()
            (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
            junction = base / "junction"
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                capture_output=True, text=True, timeout=30, shell=False, check=False)
            if proc.returncode != 0:
                self.skipTest(f"junction creation unavailable: {proc.stderr.strip()}")
            with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                _safe_paths.safe_read_bytes(base, "junction/secret.txt", max_bytes=1024)
            self.assertEqual(ctx.exception.detail, "symlink_or_reparse_rejected")
            with self.assertRaises(_safe_paths.PathSafetyError) as ctx2:
                _safe_paths.safe_read_bytes(junction, "secret.txt", max_bytes=1024)
            self.assertEqual(ctx2.exception.detail, "symlink_or_reparse_rejected")

    @unittest.skipUnless(os.name == "nt", "Windows-only path safety evidence")
    def test_windows_file_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "target.txt"
            target.write_text("secret\n", encoding="utf-8")
            link = base / "link.txt"
            try:
                link.symlink_to(target)
            except OSError as exc:
                self.skipTest(f"file symlink creation unavailable: {exc}")
            with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                _safe_paths.safe_read_bytes(base, "link.txt", max_bytes=1024)
            self.assertEqual(ctx.exception.detail, "symlink_or_reparse_rejected")

    @unittest.skipUnless(os.name == "nt", "Windows-only path safety evidence")
    def test_windows_short_path_read(self):
        import ctypes
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "long_directory_name_for_8_3_check_123456"
            base.mkdir()
            target = base / "LongFileName.txt"
            target.write_bytes(b"short path\n")
            buffer = ctypes.create_unicode_buffer(1024)
            size = ctypes.windll.kernel32.GetShortPathNameW(str(base), buffer, len(buffer))
            self.assertGreater(size, 0)
            short_base = Path(buffer.value)
            if short_base.name == base.name:
                self.skipTest("8.3 short names unavailable on this volume")
            self.assertNotEqual(short_base.name, base.name)
            self.assertEqual(
                _safe_paths._normalize_windows_path(os.path.realpath(str(base))),
                _safe_paths._normalize_windows_path(os.path.realpath(str(short_base))))
            data, _ = _safe_paths.safe_read_bytes(short_base, "LongFileName.txt", max_bytes=1024)
            self.assertEqual(data, b"short path\n")

    @unittest.skipUnless(os.name == "nt", "Windows-only path safety evidence")
    def test_windows_case_insensitive_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "LongFileName.txt").write_bytes(b"case insensitive\n")
            data, _ = _safe_paths.safe_read_bytes(base, "longfilename.txt", max_bytes=1024)
            self.assertEqual(data, b"case insensitive\n")

    @unittest.skipUnless(os.name == "nt", "Windows-only path safety evidence")
    def test_windows_hardlink_allowed_and_identity_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            original = base / "original.txt"
            original.write_bytes(b"hard link\n")
            link = base / "alias.txt"
            os.link(original, link)
            data, st = _safe_paths.safe_read_bytes(base, "alias.txt", max_bytes=1024)
            self.assertEqual(data, b"hard link\n")
            self.assertGreater(st.st_nlink, 1)

    @unittest.skipUnless(os.name == "nt", "Windows-only path safety evidence")
    def test_windows_final_path_api_failure_and_mismatch_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "f.txt").write_text("data\n", encoding="utf-8")
            other = _safe_paths._normalize_windows_path(str(base / "other.txt"))
            with mock.patch.object(_safe_paths, "_windows_final_path", return_value=other):
                with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                    _safe_paths.safe_read_bytes(base, "f.txt", max_bytes=1024)
            self.assertEqual(ctx.exception.detail, "final_path_mismatch")
            with mock.patch.object(
                _safe_paths, "_windows_final_path",
                side_effect=_safe_paths.PathSafetyError("identity_unverifiable", path="api"),
            ):
                with self.assertRaises(_safe_paths.PathSafetyError) as ctx2:
                    _safe_paths.safe_read_bytes(base, "f.txt", max_bytes=1024)
            self.assertEqual(ctx2.exception.detail, "identity_unverifiable")

    @unittest.skipUnless(os.name != "nt", "POSIX-only base symlink evidence")
    def test_posix_symlink_base_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            (real / "f.txt").write_text("data\n", encoding="utf-8")
            link = Path(tmp) / "link"
            link.symlink_to(real, target_is_directory=True)
            with self.assertRaises(_safe_paths.PathSafetyError) as ctx:
                _safe_paths.safe_read_bytes(link, "f.txt", max_bytes=1024)
            self.assertEqual(ctx.exception.detail, "symlink_or_reparse_rejected")


if __name__ == "__main__":
    unittest.main()
