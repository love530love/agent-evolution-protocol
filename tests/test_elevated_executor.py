"""The resident elevated executor must fail closed and pick only what it owns.

These tests never elevate and never dispatch: the selection logic is the part
that can be wrong in a way nobody notices until 03:00, so that is the part that
gets pinned here.
"""
from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock


REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "aep-elevated-executor.py"

# Patched by the restore tests.  Imported here, not read off the executor
# module, because ``restore_target`` imports it lazily inside the function.
from agent_evolution_protocol.coordination import uia3


def _module():
    spec = importlib.util.spec_from_file_location("aep_elevated_executor", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


EXECUTOR = _module()


def _order(root: Path, order_id: str, *, target="qoder", state="DEPOSITED",
           allow_launch=False, expires_in_minutes=30) -> dict:
    expires = (datetime.now(timezone.utc) + timedelta(minutes=expires_in_minutes)).isoformat()
    order = {"id": order_id, "event_id": "EVT-" + order_id[-8:].upper(), "target": target,
             "state": state, "allow_launch": allow_launch, "expires_at": expires}
    inbox = root / "commander" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / f"{order_id}.json").write_text(json.dumps(order), encoding="utf-8")
    return order


def _receipt(root: Path, order_id: str) -> None:
    folder = root / "commander" / "receipts" / "elevated"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{order_id}.json").write_text(json.dumps({"state": "EXECUTOR_STARTED"}), encoding="utf-8")


class TargetDeclarationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="aep executor ")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_an_absent_declaration_means_nobody_not_everybody(self):
        # A standing elevated loop that defaults to "all targets" is a standing
        # vulnerability; failing closed is the only defensible default.
        self.assertEqual(EXECUTOR.load_targets(self.root), [])

    def test_a_list_form_and_an_object_form_both_work(self):
        (self.root / "elevated_targets.json").write_text(json.dumps(["qoder", "other"]), encoding="utf-8")
        self.assertEqual(EXECUTOR.load_targets(self.root), ["qoder", "other"])
        (self.root / "elevated_targets.json").write_text(
            json.dumps({"schema": "x", "targets": ["qoder"]}), encoding="utf-8")
        self.assertEqual(EXECUTOR.load_targets(self.root), ["qoder"])

    def test_a_corrupt_declaration_is_not_treated_as_permission(self):
        (self.root / "elevated_targets.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(EXECUTOR.load_targets(self.root), [])

    def test_the_shipped_default_keeps_a_fresh_clone_from_being_inert(self):
        # coordination/ is gitignored, so the operator override cannot ship.  The
        # default lives under runtime/ (tracked) or a clone would have an
        # executor that correctly refuses to do anything, forever.
        shipped = REPO / "runtime" / "elevated_targets.json"
        self.assertTrue(shipped.is_file())
        self.assertIn("qoder", EXECUTOR.load_targets(self.root, REPO))

    def test_a_local_override_wins_over_the_shipped_default(self):
        (self.root / "elevated_targets.json").write_text(
            json.dumps({"targets": ["only-this-one"]}), encoding="utf-8")
        self.assertEqual(EXECUTOR.load_targets(self.root, REPO), ["only-this-one"])


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="aep executor select ")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def ids(self, targets=("qoder",)):
        return [row["order"]["id"] for row in EXECUTOR.eligible_orders(self.root, list(targets))]

    def test_a_deposited_order_for_a_declared_target_is_eligible(self):
        _order(self.root, "a1")
        self.assertEqual(self.ids(), ["a1"])

    def test_an_undeclared_target_is_never_eligible(self):
        _order(self.root, "a1", target="workbuddy3")
        self.assertEqual(self.ids(), [])

    def test_an_expired_order_is_skipped(self):
        _order(self.root, "a1", expires_in_minutes=-1)
        self.assertEqual(self.ids(), [])

    def test_an_order_that_permits_launch_is_skipped(self):
        # Launching a client is a different, larger capability than typing into
        # one that is already open.
        _order(self.root, "a1", allow_launch=True)
        self.assertEqual(self.ids(), [])

    def test_an_order_that_is_not_deposited_is_skipped(self):
        _order(self.root, "a1", state="SENT")
        self.assertEqual(self.ids(), [])

    def test_an_order_that_already_has_a_receipt_is_skipped(self):
        _order(self.root, "a1")
        _receipt(self.root, "a1")
        self.assertEqual(self.ids(), [])

    def test_no_declared_targets_short_circuits_before_touching_the_inbox(self):
        _order(self.root, "a1")
        self.assertEqual(self.ids(targets=()), [])

    def test_a_malformed_order_file_does_not_stop_the_scan(self):
        _order(self.root, "a1")
        (self.root / "commander" / "inbox" / "broken.json").write_text("{oops", encoding="utf-8")
        self.assertEqual(self.ids(), ["a1"])


class TickTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="aep executor tick ")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_no_targets_is_reported_rather_than_silently_idle(self):
        # A repo stub without the shipped default, so this measures the fail-closed
        # path rather than the shipped one.
        bare = self.root / "bare-repo"
        bare.mkdir()
        tick = EXECUTOR.run_once(self.root, bare, "python", dry_run=True)
        self.assertEqual(tick["skipped_reason"], "NO_DECLARED_TARGETS")
        self.assertEqual(tick["schema"], EXECUTOR.SCHEMA)

    def test_nothing_eligible_is_reported(self):
        (self.root / "elevated_targets.json").write_text(json.dumps({"targets": ["qoder"]}), encoding="utf-8")
        tick = EXECUTOR.run_once(self.root, REPO, "python", dry_run=True)
        self.assertEqual(tick["skipped_reason"], "NOTHING_ELIGIBLE")

    def test_dry_run_names_the_order_and_writes_no_receipt(self):
        (self.root / "elevated_targets.json").write_text(json.dumps({"targets": ["qoder"]}), encoding="utf-8")
        _order(self.root, "a1")
        tick = EXECUTOR.run_once(self.root, REPO, "python", dry_run=True)
        self.assertEqual(tick["skipped_reason"], "DRY_RUN")
        self.assertEqual(tick["dispatched"]["order_id"], "a1")
        self.assertFalse((self.root / "commander" / "receipts" / "elevated" / "a1.json").exists())

    def test_only_one_order_is_dispatched_per_tick(self):
        # One per tick keeps a burst of orders from becoming a burst of windows
        # fighting for the foreground.
        (self.root / "elevated_targets.json").write_text(json.dumps({"targets": ["qoder"]}), encoding="utf-8")
        _order(self.root, "a1")
        _order(self.root, "a2")
        tick = EXECUTOR.run_once(self.root, REPO, "python", dry_run=True)
        self.assertEqual(tick["eligible"], 2)
        self.assertEqual(tick["dispatched"]["order_id"], "a1")


class RefusalTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "token elevation is a Windows question")
    def test_a_normal_process_refuses_and_says_why(self):
        completed = subprocess.run(
            [os.sys.executable, "-B", str(SCRIPT), "--coord-root", str(REPO / "coordination"), "--once"],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        if EXECUTOR.is_elevated():  # a genuinely elevated runner is allowed to proceed
            self.assertNotEqual(payload.get("status"), "REFUSED")
        else:
            self.assertEqual(completed.returncode, 2)
            self.assertEqual(payload["status"], "REFUSED")
            self.assertIn("NOT_ELEVATED", payload["reason"])

    def test_the_registration_script_refuses_a_normal_token(self):
        # Creating a RunLevel Highest task is denied to a normal token; claiming
        # otherwise would hide the only real precondition.
        script = (REPO / "scripts" / "register-elevated-executor-task.ps1").read_text(encoding="utf-8")
        for token in ("NOT_ELEVATED", "RunLevel Highest", "-LogonType Interactive",
                      "ExecutionTimeLimit", "IgnoreNew", "elevated_targets.json"):
            with self.subTest(token=token):
                self.assertIn(token, script)
        self.assertTrue(all(byte < 128 for byte in script.encode("ascii", "replace")))


class WindowRestoreTests(unittest.TestCase):
    """A folded window is the wall after UIPI; these pin the honest answer."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="aep restore ")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_a_pid_without_windows_is_an_empty_answer_not_an_error(self):
        if os.name != "nt":
            self.skipTest("'no windows for this pid' is a Windows-only statement")
        result = EXECUTOR.restore_window(0)
        self.assertEqual(result["restored"], 0)
        self.assertEqual(result["still_iconic"], 0)
        self.assertEqual(result["windows"], [])
        self.assertNotIn("error", result)

    def test_off_windows_the_restore_says_it_cannot_run(self):
        # The mirror of the test above: off Windows there is no "no windows for
        # this pid", there is only "this is not a Windows host".  Saying so is
        # the honest answer; returning zeros would read as a successful restore.
        if os.name == "nt":
            self.skipTest("this assertion is about the non-Windows path")
        result = EXECUTOR.restore_window(0)
        self.assertEqual(result["error"], "NOT_WINDOWS")
        self.assertEqual(result["restored"], 0)

    def test_every_result_carries_the_verification_counter(self):
        # "restored" without "still_iconic" is how the 15:2x run claimed success
        # while the window stayed folded.  The counter must always be present.
        result = EXECUTOR.restore_window(0)
        for key in ("pid", "windows", "restored", "activated", "still_iconic"):
            with self.subTest(key=key):
                self.assertIn(key, result)

    def test_the_restore_verifies_instead_of_trusting_showwindow(self):
        # ShowWindow's BOOL means "was visible", not "is now visible", and a
        # higher-integrity target silently ignores the request.  Only a second
        # IsIconic tells the truth, so the source must contain it.
        source = SCRIPT.read_text(encoding="utf-8")
        for token in ("iconic_after", "refused-by-target", "still_iconic",
                      "SW_SHOWNOACTIVATE", "SW_RESTORE"):
            with self.subTest(token=token):
                self.assertIn(token, source)

    def test_restoring_does_not_activate_when_it_does_not_have_to(self):
        # Unattended dispatch must not yank a window in front of whoever is
        # typing; the no-activate call comes first and escalation is conditional.
        source = SCRIPT.read_text(encoding="utf-8")
        quiet = source.index("SW_SHOWNOACTIVATE)")
        loud = source.index("SW_RESTORE)")
        self.assertLess(quiet, loud)

    def test_a_missing_profile_is_named_not_guessed(self):
        result = EXECUTOR.restore_target(self.root, "nobody")
        self.assertEqual(result["status"], "NO_PROFILE")
        self.assertEqual(result["restored"], 0)
        self.assertEqual(result["pids"], [])

    def _write_profile(self, name: str, payload: dict) -> None:
        profiles = self.root / "ui_profiles"
        profiles.mkdir(parents=True, exist_ok=True)
        (profiles / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_a_broken_profile_is_named_not_guessed(self):
        # Half a profile must not become "no windows to restore": those are
        # different facts and only one of them is worth fixing.
        self._write_profile("ghost", {"process": "aep-no-such-process-12345.exe"})
        result = EXECUTOR.restore_target(self.root, "ghost")
        self.assertEqual(result["status"], "PROFILE_UNREADABLE")
        self.assertIn("error", result)
        self.assertEqual(result["restored"], 0)

    def test_a_profile_that_matches_no_process_is_not_a_restore(self):
        # The resolver is patched on purpose.  What this test is about is the
        # branch "profile is valid, no pid matches", not "this host happens to
        # have psutil installed" -- CI installs only ``.[test]``, so psutil is
        # absent there and the real resolver would raise before reaching it.
        self._write_profile("ghost", {
            "agent": "ghost",
            "process": "aep-no-such-process-12345.exe",
            "title": "Ghost",
            # Platform-neutral on purpose: an absolute Windows path is not
            # absolute on POSIX, and this test must mean the same thing on both.
            "exe": str(self.root / "aep-no-such-process-12345.exe"),
            "session_marker": "ghost-session",
            "model_marker": "ghost-model",
            "transport": "uia",
        })
        with mock.patch.object(uia3, "pids_for_profile", return_value=[]):
            result = EXECUTOR.restore_target(self.root, "ghost")
        self.assertEqual(result["status"], "NO_PROCESS")
        self.assertEqual(result["restored"], 0)
        self.assertEqual(result["pids"], [])

    def test_a_resolver_that_cannot_run_is_not_a_broken_profile(self):
        # Measured in CI on both ubuntu-latest and windows-latest: ``psutil`` is
        # in the ``windows`` extra, the test job installs only ``.[test]``, and
        # ``_pids_for`` raised ImportError.  Folding that into
        # PROFILE_UNREADABLE points an operator at a file that is perfectly
        # valid, so the two facts must stay distinguishable.
        self._write_profile("ghost", {
            "agent": "ghost",
            "process": "aep-no-such-process-12345.exe",
            "title": "Ghost",
            "exe": str(self.root / "aep-no-such-process-12345.exe"),
            "session_marker": "ghost-session",
            "model_marker": "ghost-model",
            "transport": "uia",
        })
        with mock.patch.object(uia3, "pids_for_profile",
                               side_effect=ImportError("No module named 'psutil'")):
            result = EXECUTOR.restore_target(self.root, "ghost")
        self.assertEqual(result["status"], "RESOLVER_UNAVAILABLE")
        self.assertIn("psutil", result["error"])
        self.assertIn("windows", result["remedy"])
        self.assertEqual(result["restored"], 0)

    @unittest.skipUnless(os.name == "nt", "window handles are a Windows question")
    def test_the_cli_refuses_to_restore_from_a_normal_token(self):
        completed = subprocess.run(
            [os.sys.executable, "-B", str(SCRIPT), "--coord-root", str(self.root),
             "--restore-target", "qoder"],
            capture_output=True, text=True, encoding="utf-8", timeout=60)
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        if EXECUTOR.is_elevated():
            self.assertNotEqual(payload.get("status"), "REFUSED")
        else:
            self.assertEqual(completed.returncode, 2)
            self.assertEqual(payload["status"], "REFUSED")
            self.assertIn("NOT_ELEVATED", payload["reason"])

    def test_the_worker_restores_before_it_reads(self):
        # Ordering is the whole point: restoring after the read would leave the
        # 237x39 report in place and look like a permission problem forever.
        worker = (REPO / "scripts" / "run-elevated-desktop-order.ps1").read_text(encoding="utf-8")
        restore_at = worker.index("--restore-target")
        observe_at = worker.index("coord-uia\", \"observe")
        self.assertLess(restore_at, observe_at)
        self.assertIn("window_restore", worker)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
