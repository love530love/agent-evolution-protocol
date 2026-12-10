"""The census may be wrong in one direction only: it may leave an orphan alone.

Every test here is written from that asymmetry.  A ``REAP_CANDIDATE`` that
fires on a guess would be a kill order for somebody else's program, so the
tests spend most of their effort proving the opposite: no lease store means no
verdict, unreadable means no verdict, and a missing stamp means the process is
not AEP's to judge at all.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from agent_evolution_protocol.coordination import process_census as pc

NOW = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
OWNER = {"agent": "aep", "task": "resident", "nonce": "n1"}


class _TempRoot(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.root = Path(self._folder.name)

    def tearDown(self):
        self._folder.cleanup()


# --------------------------------------------------------------------------- #
# argv stamp
# --------------------------------------------------------------------------- #
class StampTests(unittest.TestCase):
    def test_a_stamp_round_trips_through_the_parser(self):
        token = pc.stamp("aep", task="resident", nonce="abc123")
        self.assertEqual(token, "--aep-owner=aep:resident:abc123")
        self.assertEqual(pc.parse_stamp(token),
                         {"agent": "aep", "task": "resident", "nonce": "abc123"})

    def test_an_empty_task_is_representable(self):
        self.assertEqual(pc.parse_stamp(pc.stamp("aep", task="", nonce="n1")),
                         {"agent": "aep", "task": "", "nonce": "n1"})

    def test_the_stamp_is_found_inside_a_real_command_line(self):
        line = ("pythonw.exe -m agent_evolution_protocol.coordination.supervisor "
                "--coord-root K:\\x --guardian-managed --aep-owner=aep:resident:deadbeef")
        self.assertEqual(pc.parse_stamp(line)["nonce"], "deadbeef")

    def test_a_command_line_without_the_flag_is_not_evidence(self):
        self.assertIsNone(pc.parse_stamp("python.exe -m pytest -q"))
        self.assertIsNone(pc.parse_stamp(""))
        self.assertIsNone(pc.parse_stamp(None))

    def test_the_flag_without_a_value_is_not_evidence(self):
        # The token was truncated by a quoting bug.  Guessing an owner from a
        # half-token would attribute somebody else's process to AEP.
        self.assertIsNone(pc.parse_stamp("python.exe --aep-owner"))
        self.assertIsNone(pc.parse_stamp("python.exe --aep-owner="))
        self.assertIsNone(pc.parse_stamp("python.exe --aep-owner=nocolons"))

    def test_an_agent_name_that_cannot_be_printed_is_refused(self):
        for bad in ("AEP", "", None, "with space"):
            with self.assertRaises(ValueError):
                pc.stamp(bad, nonce="n1")

    def test_a_task_that_would_break_the_token_is_refused(self):
        for bad in ("two words", "has:colon", "tab\there"):
            with self.assertRaises(ValueError):
                pc.stamp("aep", task=bad, nonce="n1")

    def test_a_nonce_outside_the_alphabet_is_refused(self):
        for bad in ("has space", "slash/es", "colon:ed", "\u00fcmlaut"):
            with self.assertRaises(ValueError):
                pc.stamp("aep", nonce=bad)

    def test_stamped_leaves_the_callers_list_alone(self):
        original = ["python.exe", "-m", "mod"]
        result = pc.stamped(original, "aep", task="t", nonce="n")
        self.assertEqual(original, ["python.exe", "-m", "mod"])
        self.assertEqual(result[-1], "--aep-owner=aep:t:n")
        self.assertEqual(len(result), len(original) + 1)


# --------------------------------------------------------------------------- #
# entrypoint acceptance
# --------------------------------------------------------------------------- #
class OwnerArgumentTests(unittest.TestCase):
    """A stamp that kills its own process would be worse than no stamp."""

    def test_an_aep_entrypoint_accepts_the_stamp_it_is_given(self):
        parser = argparse.ArgumentParser()
        pc.add_owner_argument(parser)
        self.assertEqual(parser.parse_args(["--aep-owner=aep:resident:abc"]).aep_owner,
                         "aep:resident:abc")

    def test_the_flag_is_optional(self):
        parser = argparse.ArgumentParser()
        pc.add_owner_argument(parser)
        self.assertEqual(parser.parse_args([]).aep_owner, "")

    def test_the_stamp_is_hidden_from_help_output(self):
        parser = argparse.ArgumentParser()
        pc.add_owner_argument(parser)
        self.assertNotIn("--aep-owner", parser.format_help())

    def test_the_supervisor_parser_accepts_a_real_stamp(self):
        # The Guardian appends this to the supervisor's argv.  If the parser
        # rejected it, the resident host would exit 2 on every start -- which
        # is why the flag is registered rather than merely tolerated.
        from agent_evolution_protocol.coordination import supervisor
        parser = argparse.ArgumentParser()
        supervisor.process_census.add_owner_argument(parser)
        token = pc.stamp("aep", task="resident", nonce="0123456789abcdef")
        self.assertEqual(parser.parse_args([token]).aep_owner,
                         "aep:resident:0123456789abcdef")


# --------------------------------------------------------------------------- #
# leases
# --------------------------------------------------------------------------- #
class LeaseTests(_TempRoot):
    def test_a_missing_store_is_reported_as_no_store_not_as_absent(self):
        # "Nobody ever wrote a lease" and "the lease is gone" are different
        # facts.  Collapsing them is how a census starts guessing.
        self.assertEqual(pc.read_lease(self.root, "n1", now=NOW),
                         {"store": False, "state": "NO_STORE"})

    def test_a_lease_written_now_is_live(self):
        written = pc.write_lease(self.root, agent="aep", task="resident",
                                 nonce="n1", pid=4242, now=NOW)
        self.assertEqual(written["state"], "LIVE")
        state = pc.read_lease(self.root, "n1", now=NOW)
        self.assertEqual(state["state"], "LIVE")
        self.assertEqual(state["owner"], "aep:resident:n1")
        payload = json.loads(Path(written["path"]).read_text(encoding="utf-8"))
        self.assertEqual(payload["pid"], 4242)

    def test_a_lease_past_its_expiry_is_expired(self):
        pc.write_lease(self.root, agent="aep", task="resident", nonce="n1",
                       ttl_seconds=60, now=NOW)
        later = NOW + timedelta(seconds=61)
        self.assertEqual(pc.read_lease(self.root, "n1", now=later)["state"], "EXPIRED")

    def test_a_missing_lease_in_an_existing_store_is_absent(self):
        pc.write_lease(self.root, agent="aep", task="resident", nonce="n1", now=NOW)
        self.assertEqual(pc.read_lease(self.root, "other", now=NOW)["state"], "ABSENT")

    def test_an_unparseable_lease_is_unreadable_not_absent(self):
        folder = self.root / pc.LEASE_DIR
        folder.mkdir()
        (folder / "n1.lease").write_text("{not json", encoding="utf-8")
        self.assertEqual(pc.read_lease(self.root, "n1", now=NOW)["state"], "UNREADABLE")

    def test_a_lease_without_an_expiry_is_unreadable(self):
        folder = self.root / pc.LEASE_DIR
        folder.mkdir()
        (folder / "n1.lease").write_text(json.dumps({"owner": "aep:resident:n1"}),
                                        encoding="utf-8")
        self.assertEqual(pc.read_lease(self.root, "n1", now=NOW)["state"], "UNREADABLE")

    def test_write_lease_refuses_an_owner_whose_stamp_would_not_parse(self):
        with self.assertRaises(ValueError):
            pc.write_lease(self.root, agent="aep", nonce="bad nonce", now=NOW)
        self.assertFalse((self.root / pc.LEASE_DIR).exists())

    def test_write_lease_refuses_a_non_positive_ttl(self):
        with self.assertRaises(ValueError):
            pc.write_lease(self.root, agent="aep", nonce="n1", ttl_seconds=0, now=NOW)

    def test_no_staging_file_is_left_behind(self):
        pc.write_lease(self.root, agent="aep", nonce="n1", now=NOW)
        names = [p.name for p in (self.root / pc.LEASE_DIR).iterdir()]
        self.assertEqual(names, ["n1.lease"])

    def test_release_removes_the_claim(self):
        pc.write_lease(self.root, agent="aep", nonce="n1", now=NOW)
        self.assertTrue(pc.release_lease(self.root, "n1"))
        self.assertEqual(pc.read_lease(self.root, "n1", now=NOW)["state"], "ABSENT")

    def test_release_of_a_missing_claim_is_not_an_error(self):
        self.assertFalse(pc.release_lease(self.root, "never-written"))

    def test_release_refuses_a_nonce_it_would_not_have_written(self):
        self.assertFalse(pc.release_lease(self.root, "../escape"))

    def test_ensure_does_not_rewrite_while_half_the_ttl_remains(self):
        first = pc.write_lease(self.root, agent="aep", nonce="n1",
                               ttl_seconds=600, now=NOW)
        again = pc.ensure_lease(self.root, agent="aep", nonce="n1",
                                ttl_seconds=600, now=NOW + timedelta(seconds=10))
        self.assertEqual(again["expires_at"], first["expires_at"])

    def test_ensure_renews_once_the_lease_is_past_its_half_life(self):
        first = pc.write_lease(self.root, agent="aep", nonce="n1",
                               ttl_seconds=600, now=NOW)
        later = NOW + timedelta(seconds=400)
        again = pc.ensure_lease(self.root, agent="aep", nonce="n1",
                                ttl_seconds=600, now=later)
        self.assertNotEqual(again["expires_at"], first["expires_at"])
        self.assertEqual(pc.read_lease(self.root, "n1", now=later)["state"], "LIVE")

    def test_ensure_writes_a_claim_that_never_existed(self):
        again = pc.ensure_lease(self.root, agent="aep", nonce="fresh", now=NOW)
        self.assertEqual(again["state"], "LIVE")
        self.assertTrue((self.root / pc.LEASE_DIR / "fresh.lease").is_file())


# --------------------------------------------------------------------------- #
# verdicts
# --------------------------------------------------------------------------- #
def _entry(exe="python.exe", pid=100, parent=1):
    return {"pid": pid, "parent_pid": parent, "exe": exe}


class VerdictTests(unittest.TestCase):
    def _judge(self, entry=None, owner=None, lease=None, roots=1):
        return pc._verdict(entry or _entry(), owner, lease, roots=roots)

    def test_a_stamped_process_with_a_live_lease_is_kept(self):
        result = self._judge(owner=OWNER, lease={"store": True, "state": "LIVE",
                                                 "expires_at": "2026-12-11T09:00:00+00:00"})
        self.assertEqual(result["verdict"], pc.KEEP)

    def test_a_stamped_process_with_an_expired_lease_is_a_candidate(self):
        self.assertEqual(self._judge(owner=OWNER, lease={"store": True, "state": "EXPIRED"})["verdict"],
                         pc.REAP_CANDIDATE)

    def test_a_stamped_process_with_no_lease_at_all_is_a_candidate(self):
        self.assertEqual(self._judge(owner=OWNER, lease={"store": True, "state": "ABSENT"})["verdict"],
                         pc.REAP_CANDIDATE)

    def test_a_stamped_process_is_never_reaped_without_a_lease_store(self):
        # The owner may simply never have written leases.  We know the process
        # is ours; we do not know whether it should still be alive.
        self.assertEqual(self._judge(owner=OWNER, lease={"store": False, "state": "NO_STORE"})["verdict"],
                         pc.ATTRIBUTED_NO_LEASE)

    def test_an_unreadable_lease_is_not_treated_as_dead(self):
        self.assertEqual(self._judge(owner=OWNER, lease={"store": True, "state": "UNREADABLE"})["verdict"],
                         pc.ATTRIBUTED_NO_LEASE)

    def test_an_unstamped_interpreter_is_unattributed_not_reapable(self):
        self.assertEqual(self._judge(_entry("pythonw.exe"), None,
                                     {"store": True, "state": "NOT_APPLICABLE"})["verdict"],
                         pc.UNATTRIBUTED)

    def test_a_client_program_is_foreign_not_reapable(self):
        self.assertEqual(self._judge(_entry("WorkBuddy-app.exe"), None,
                                     {"store": True, "state": "NOT_APPLICABLE"})["verdict"],
                         pc.FOREIGN)

    def test_an_unrelated_binary_is_foreign(self):
        self.assertEqual(self._judge(_entry("explorer.exe"), None,
                                     {"store": True, "state": "NOT_APPLICABLE"})["verdict"],
                         pc.FOREIGN)

    def test_two_independent_client_trees_are_a_redundancy_suspect(self):
        self.assertEqual(self._judge(_entry("WorkBuddy-app.exe"), None,
                                     {"store": True, "state": "NOT_APPLICABLE"}, roots=2)["verdict"],
                         pc.REDUNDANT_SUSPECT)

    def test_a_shared_runtime_with_many_roots_is_not_redundancy(self):
        # Two hosts embedding WebView2 is normal; calling it redundancy would
        # bury the one real duplicate under a hundred false ones.
        self.assertEqual(self._judge(_entry("msedgewebview2.exe"), None,
                                     {"store": True, "state": "NOT_APPLICABLE"}, roots=41)["verdict"],
                         pc.FOREIGN)

    def test_no_verdict_ever_carries_a_kill_verb(self):
        for owner in (None, OWNER):
            for lease in ({"store": True, "state": "LIVE"},
                          {"store": True, "state": "EXPIRED"},
                          {"store": False, "state": "NO_STORE"}):
                self.assertEqual(self._judge(owner=owner, lease=lease)["action"], "report")


# --------------------------------------------------------------------------- #
# root counting
# --------------------------------------------------------------------------- #
class RootCountTests(unittest.TestCase):
    def test_children_of_the_same_executable_are_not_separate_trees(self):
        listing = [_entry("chrome.exe", pid=1, parent=999),
                   _entry("chrome.exe", pid=2, parent=1),
                   _entry("chrome.exe", pid=3, parent=1)]
        self.assertEqual(pc._root_counts(listing), {"chrome.exe": 1})

    def test_two_unrelated_trees_are_counted_separately(self):
        listing = [_entry("app.exe", pid=1, parent=10),
                   _entry("app.exe", pid=2, parent=20),
                   _entry("app.exe", pid=3, parent=2)]
        self.assertEqual(pc._root_counts(listing), {"app.exe": 2})

    def test_an_empty_listing_counts_nothing(self):
        self.assertEqual(pc._root_counts([]), {})


# --------------------------------------------------------------------------- #
# census
# --------------------------------------------------------------------------- #
class _WindowsShim:
    """``os`` as ``process_census`` sees it when the census is available.

    ``census`` is Windows-only, but the *classification* logic is not, and it is
    the part worth testing on every CI leg.  Patching the real ``os.name``
    would make ``pathlib`` build WindowsPath objects on Linux, so only this
    module's reference is replaced -- and only the two attributes it touches.
    """

    name = "nt"

    @staticmethod
    def getpid():
        return os.getpid()


class CensusTests(_TempRoot):
    def _census(self, *args, **kwargs):
        with mock.patch.object(pc, "os", _WindowsShim):
            return pc.census(*args, **kwargs)

    def test_the_census_never_writes_and_never_stops(self):
        before = sorted(p.name for p in self.root.iterdir())
        with mock.patch.object(pc, "processes", return_value=[_entry()]), \
                mock.patch.object(pc, "command_line", return_value="python.exe -m pytest"):
            result = self._census(self.root)
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["reap_candidates"], [])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)

    def test_a_stamped_process_with_a_live_lease_is_counted_as_kept(self):
        pc.write_lease(self.root, agent="aep", task="resident", nonce="n1")
        with mock.patch.object(pc, "processes", return_value=[_entry("pythonw.exe", pid=77)]), \
                mock.patch.object(pc, "command_line",
                                  return_value="pythonw.exe -m mod --aep-owner=aep:resident:n1"):
            result = self._census(self.root)
        self.assertEqual(result["attributed"], 1)
        self.assertEqual(result["totals"], {pc.KEEP: 1})

    def test_a_stamped_process_whose_lease_was_released_is_a_candidate(self):
        pc.write_lease(self.root, agent="aep", task="resident", nonce="n1")
        pc.release_lease(self.root, "n1")
        with mock.patch.object(pc, "processes", return_value=[_entry("pythonw.exe", pid=77)]), \
                mock.patch.object(pc, "command_line",
                                  return_value="pythonw.exe -m mod --aep-owner=aep:resident:n1"):
            result = self._census(self.root)
        self.assertEqual(result["reap_candidates"], [77])

    def test_an_unreadable_command_line_is_not_evidence_of_no_stamp(self):
        # A protected process must not become a REAP_CANDIDATE just because we
        # were not allowed to look at it.
        with mock.patch.object(pc, "processes", return_value=[_entry("svchost.exe", pid=5)]), \
                mock.patch.object(pc, "command_line", return_value=None):
            result = self._census(self.root)
        row = result["processes"][0]
        self.assertFalse(row["command_line_read"])
        self.assertIsNone(row["owner"])
        self.assertEqual(result["reap_candidates"], [])

    def test_the_verdict_filter_narrows_the_rows(self):
        with mock.patch.object(pc, "processes",
                               return_value=[_entry("explorer.exe", pid=1),
                                             _entry("python.exe", pid=2)]), \
                mock.patch.object(pc, "command_line", return_value="x.exe"):
            result = self._census(self.root, verdict=pc.UNATTRIBUTED)
        self.assertEqual([row["pid"] for row in result["processes"]], [2])

    def test_off_windows_the_census_declares_itself_unavailable(self):
        # The path is built before the patch: ``os.name`` decides the flavour
        # ``pathlib`` instantiates, and a PosixPath cannot exist on Windows.
        root = self.root
        with mock.patch.object(pc.os, "name", "posix"):
            result = pc.census(root)
        self.assertEqual(result["status"], "UNAVAILABLE")
        self.assertEqual(result["processes"], [])

    def test_the_note_states_that_a_candidate_is_a_question(self):
        with mock.patch.object(pc, "processes", return_value=[]):
            note = self._census(self.root)["note"]
        self.assertIn("never stops a process", note)


# --------------------------------------------------------------------------- #
# real spawn points
# --------------------------------------------------------------------------- #
class SpawnPointTests(_TempRoot):
    """A stamp nobody writes is a promise, not evidence.

    These tests bind the module to the three places AEP actually starts a
    long-lived process.  Without them the census would keep reporting
    ``attributed: 0`` and the whole file would be decoration.
    """

    def test_the_resident_supervisor_is_stamped_with_the_guardian_run_id(self):
        from agent_evolution_protocol.coordination import resident_guardian
        command = resident_guardian._child_command(
            self.root, interval_seconds=5, observe_only=False, no_perceive=False,
            nonce="run-abc")
        self.assertEqual(pc.parse_stamp(command[-1]),
                         {"agent": "aep", "task": "resident", "nonce": "run-abc"})

    def test_the_supervisor_command_is_unchanged_when_no_nonce_is_given(self):
        # Existing callers and tests build the command without a nonce; the
        # stamp must be additive, never a rewrite of the arguments.
        from agent_evolution_protocol.coordination import resident_guardian
        command = resident_guardian._child_command(
            self.root, interval_seconds=5, observe_only=True, no_perceive=False)
        self.assertFalse(any(arg.startswith(pc.STAMP_FLAG) for arg in command))

    def test_the_guardian_claims_and_then_drops_the_nonce(self):
        from agent_evolution_protocol.coordination import resident_guardian

        seen = {}

        def spawn(command):
            # A lease written *after* the child exists would be a receipt, not a
            # claim: a crash in between would leave it unattributable.
            seen["lease_at_spawn"] = sorted(p.stem for p in
                                            (self.root / pc.LEASE_DIR).glob("*.lease"))
            return _FakeProcess(4242)

        resident_guardian.watch(self.root, interval_seconds=5, max_ticks=1,
                                spawn=spawn, sleep=lambda seconds: None,
                                job_factory=lambda name: _FakeJob(name))
        self.assertIn("lease_at_spawn", seen, "the guardian never spawned a child")
        self.assertEqual(seen["lease_at_spawn"], [])
        # Released on the way out, so a surviving stamped child cannot inherit a
        # claim that says its dead owner is still alive.
        self.assertEqual(list((self.root / pc.LEASE_DIR).glob("*.lease")), [])

    def test_the_guardian_writes_the_claim_once_the_child_has_a_pid(self):
        from agent_evolution_protocol.coordination import resident_guardian

        observed = {}

        def spawn(command):
            return _FakeProcess(4242)

        original = resident_guardian.process_census.write_lease

        def spy(root, **kwargs):
            observed["nonce"] = kwargs.get("nonce")
            observed["pid"] = kwargs.get("pid")
            return original(root, **kwargs)

        with mock.patch.object(resident_guardian.process_census, "write_lease", spy):
            resident_guardian.watch(self.root, interval_seconds=5, max_ticks=1,
                                    spawn=spawn, sleep=lambda seconds: None,
                                    job_factory=lambda name: _FakeJob(name))
        self.assertEqual(observed.get("pid"), 4242)
        self.assertEqual(len(observed.get("nonce") or ""), 32)

    def test_the_resident_agentd_is_stamped_and_claimed(self):
        from agent_evolution_protocol.coordination import agentd_guard

        captured = {}

        def fake_popen(command, **kwargs):
            captured["command"] = list(command)
            return _FakeProcess(5150)

        with mock.patch.object(agentd_guard.subprocess, "Popen", fake_popen):
            agentd_guard._default_spawn(self.root)
        parsed = pc.parse_stamp(captured["command"][-1])
        self.assertEqual(parsed, {"agent": "aep", "task": "agentd",
                                  "nonce": agentd_guard.OWNER_NONCE})
        self.assertEqual(pc.read_lease(self.root, agentd_guard.OWNER_NONCE)["state"],
                         "LIVE")

    def test_the_agentd_claim_is_renewed_only_while_the_service_is_fresh(self):
        from agent_evolution_protocol.coordination import agentd_guard

        with mock.patch.object(agentd_guard, "status",
                               return_value={"fresh": True, "serving": True,
                                             "port_open": True, "age_seconds": 1}):
            agentd_guard.ensure(self.root)
        self.assertEqual(pc.read_lease(self.root, agentd_guard.OWNER_NONCE)["state"],
                         "LIVE")

    def test_a_dead_agentd_does_not_keep_renewing_its_claim(self):
        from agent_evolution_protocol.coordination import agentd_guard

        stale = {"fresh": False, "serving": False, "port_open": False,
                 "age_seconds": 999, "restarts_in_window": 0}
        with mock.patch.object(agentd_guard, "status", return_value=dict(stale)), \
                mock.patch.object(agentd_guard, "_newest_restart_age", return_value=0.0):
            agentd_guard.ensure(self.root)
        # Nothing was spawned because the restart grace has not passed, and no
        # claim was written: a lease must never be renewed by a dead service.
        self.assertFalse((self.root / pc.LEASE_DIR
                          / f"{agentd_guard.OWNER_NONCE}.lease").exists())

    def test_the_desktop_probe_worker_carries_a_stamp(self):
        from agent_evolution_protocol.coordination import desktop_providers
        from agent_evolution_protocol.coordination import windows_job

        captured = {}

        def fake_popen(command, **kwargs):
            captured["command"] = list(command)
            return _FakeProcess(6161)

        def fake_run(command, **kwargs):
            captured["command"] = list(command)
            return _FakeCompleted(command)

        profile = {"sdk_python": sys.executable, "command": "x"}
        # Both branches are patched so the stamp is checked on every CI leg:
        # Windows takes the Job path, POSIX takes ``subprocess.run``.
        with mock.patch.object(windows_job, "Job", _FakeJob), \
                mock.patch.object(desktop_providers.subprocess, "Popen", fake_popen), \
                mock.patch.object(desktop_providers.subprocess, "run", fake_run):
            desktop_providers._run_probe_worker(profile, self.root / "p.json",
                                                timeout=5, root=self.root)
        parsed = pc.parse_stamp(" ".join(captured["command"]))
        self.assertEqual(parsed["agent"], "aep")
        self.assertEqual(parsed["task"], "desktopprobe")
        # Released on every exit path, so a finished probe leaves no claim.
        self.assertEqual(list((self.root / pc.LEASE_DIR).glob("*.lease")), [])


class _FakeJob:
    """Stand-in for a Windows Job Object: it records membership, nothing more."""

    def __init__(self, name="fake"):
        self.name = name
        self.members = []
        self.closed = False

    @classmethod
    def create(cls, name):
        return cls(name)

    @classmethod
    def open(cls, name):
        return None

    def assign_process(self, pid):
        self.members.append(pid)

    def assign_current_process(self):
        return None

    def active_processes(self):
        return []

    def terminate(self):
        return None

    def close(self):
        self.closed = True


class _FakeProcess:
    def __init__(self, pid):
        self.pid = pid
        self._code = None
        self.stdout = None
        self.stderr = None

    def poll(self):
        return self._code

    def terminate(self):
        self._code = 15

    def kill(self):
        self._code = 9

    def wait(self, timeout=None):
        return 0 if self._code is None else self._code

    def communicate(self, timeout=None):
        return ("{}", "")

    @property
    def returncode(self):
        return self._code


class _FakeCompleted:
    """``subprocess.run`` result for the POSIX probe path."""

    def __init__(self, command):
        self.args = command
        self.returncode = 0
        self.stdout = "{}"
        self.stderr = ""


# --------------------------------------------------------------------------- #
# native helpers
# --------------------------------------------------------------------------- #
class NativeTests(unittest.TestCase):

    def test_a_nonsense_pid_is_refused_rather_than_opened(self):
        for bad in (0, -1, True, "1", None):
            self.assertIsNone(pc.command_line(bad))
    def test_processes_returns_the_documented_shape(self):
        if os.name != "nt":
            self.skipTest("Toolhelp is Windows-only")
        listing = pc.processes()
        self.assertTrue(listing, "this host must report at least one process")
        self.assertEqual(set(listing[0]), {"pid", "parent_pid", "exe"})

    def test_a_real_command_line_can_be_read_for_this_process(self):
        if os.name != "nt":
            self.skipTest("NtQueryInformationProcess is Windows-only")
        line = pc.command_line(os.getpid())
        self.assertTrue(isinstance(line, str) and line)
