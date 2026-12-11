"""One name, one envelope: the catalogue composes what already exists.

These tests pin the composition, not the underlying modules -- each of those has
its own suite.  What matters here is which check produces which status, and that
a check which could not run lands on ``UNVERIFIED`` rather than on a verdict it
did not earn.
"""

import unittest
from unittest import mock

from agent_evolution_protocol.coordination import action_catalog as catalog
from agent_evolution_protocol.coordination import action_report as ar
from agent_evolution_protocol.coordination import action_verification as av
from agent_evolution_protocol.coordination import acp_probe


def _ok(name):
    return av.check(name, av.PASS, evidence={})


def _bad(name, reason="WHY"):
    return av.check(name, av.FAIL, evidence={}, reason=reason)


class CatalogueTests(unittest.TestCase):
    def test_the_catalogue_describes_itself(self):
        entries = catalog.catalog()
        self.assertTrue(entries)
        for entry in entries:
            self.assertEqual(set(entry), {"name", "summary", "reads_only",
                                          "requires_apply", "options"})
            self.assertTrue(entry["summary"], entry["name"])

    def test_every_registered_action_is_in_the_catalogue(self):
        self.assertEqual([entry["name"] for entry in catalog.catalog()],
                         catalog.names())

    def test_an_unknown_name_lists_what_does_exist(self):
        with self.assertRaises(catalog.UnknownAction) as caught:
            catalog.resolve("send-everything")
        self.assertIn("diagnose-delivery", str(caught.exception))
        self.assertEqual(caught.exception.known, catalog.names())

    def test_only_actions_that_spawn_are_marked_not_read_only(self):
        for spec in catalog.ACTIONS.values():
            if spec.reads_only:
                self.assertNotIn("command", spec.options,
                                 f"{spec.name} takes a command but claims to only read")


class DiagnoseTests(unittest.TestCase):
    def _run(self, checks):
        with mock.patch.object(catalog, "_presence_check", lambda root, agent: checks[0]), \
                mock.patch.object(catalog, "_channel_check", lambda root, agent: checks[1]), \
                mock.patch.object(catalog, "_cooldown_check", lambda root, agent: checks[2]):
            return catalog.run("diagnose-delivery", root=".", options={"to": "qoder"})

    def test_no_target_is_refused_before_anything_is_read(self):
        payload = catalog.run("diagnose-delivery", root=".", options={})
        self.assertEqual(payload["status"], ar.REFUSED)
        self.assertEqual(payload["why_not"], "NO_TARGET")

    def test_three_passes_are_done(self):
        payload = self._run([_ok("presence"), _ok("channel"), _ok("cooldown")])
        self.assertEqual(payload["status"], ar.DONE)
        self.assertIs(payload["verified"], True)

    def test_the_first_failure_names_the_next_step(self):
        payload = self._run([_bad("presence", "PRESENCE_STALE"), _ok("channel"),
                             _ok("cooldown")])
        self.assertEqual(payload["status"], ar.FAILED)
        self.assertEqual(payload["why_not"], "PRESENCE_STALE")
        self.assertIn("heartbeat", payload["next"])

    def test_an_unreadable_presence_is_unknown_not_failed(self):
        """The payoff of the ``verdict`` fix: a check that did not run cannot pass."""
        payload = self._run([av.check("presence", av.UNKNOWN, evidence={},
                                      reason="NO_PRESENCE_RECORD"),
                             _ok("channel"), _ok("cooldown")])
        self.assertEqual(payload["status"], ar.UNVERIFIED)
        self.assertIsNone(payload["verified"])

    def test_the_blind_spots_are_named(self):
        payload = self._run([_ok("presence"), _ok("channel"), _ok("cooldown")])
        self.assertIn("window", payload["not_checked"])
        self.assertIn("os_process", payload["not_checked"])


class PresenceCheckTests(unittest.TestCase):
    def _snapshot(self, rows):
        return mock.patch.object(catalog.presence, "snapshot", lambda root: {"agents": rows})

    def test_no_record_is_unknown(self):
        with self._snapshot([]):
            check = catalog._presence_check(".", "qoder")
        self.assertEqual(check["outcome"], av.UNKNOWN)
        self.assertEqual(check["reason"], "NO_PRESENCE_RECORD")

    def test_online_passes(self):
        with self._snapshot([{"agent": "qoder", "state": "online"}]):
            self.assertEqual(catalog._presence_check(".", "qoder")["outcome"], av.PASS)

    def test_stale_fails_and_says_it_is_not_absence(self):
        with self._snapshot([{"agent": "qoder", "state": "stale", "expires_at": "x"}]):
            check = catalog._presence_check(".", "qoder")
        self.assertEqual(check["outcome"], av.FAIL)
        self.assertEqual(check["reason"], "PRESENCE_STALE")
        self.assertIn("not that the agent left", check["note"])


class ChannelCheckTests(unittest.TestCase):
    def _preflight(self, result):
        return mock.patch.object(catalog.delivery_preflight, "preflight",
                                 lambda root, agent: result)

    def test_ready_passes(self):
        with self._preflight({"readiness": "READY_UNVERIFIED", "route": "uia"}):
            self.assertEqual(catalog._channel_check(".", "a")["outcome"], av.PASS)

    def test_deferred_fails_on_the_first_missing_gate(self):
        with self._preflight({"readiness": "DEFERRED", "missing": ["INPUT_NOT_FOUND"],
                              "route": "uia"}):
            check = catalog._channel_check(".", "a")
        self.assertEqual(check["outcome"], av.FAIL)
        self.assertEqual(check["reason"], "INPUT_NOT_FOUND")

    def test_a_preflight_that_raised_is_unknown(self):
        with mock.patch.object(catalog.delivery_preflight, "preflight",
                               side_effect=KeyError("profile")):
            check = catalog._channel_check(".", "a")
        self.assertEqual(check["outcome"], av.UNKNOWN)
        self.assertEqual(check["reason"], "PREFLIGHT_FAILED")


class CooldownCheckTests(unittest.TestCase):
    def test_an_active_cooldown_fails(self):
        with mock.patch.object(catalog.target_cooldown, "status",
                               lambda root, agent: {"active": True, "seconds_remaining": 120}):
            check = catalog._cooldown_check(".", "a")
        self.assertEqual(check["outcome"], av.FAIL)
        self.assertEqual(check["reason"], "TARGET_COOLDOWN")

    def test_no_cooldown_passes(self):
        with mock.patch.object(catalog.target_cooldown, "status",
                               lambda root, agent: {"active": False, "failures": 0}):
            self.assertEqual(catalog._cooldown_check(".", "a")["outcome"], av.PASS)


class AuditDeliveryTests(unittest.TestCase):
    def _audit(self, result):
        return mock.patch.object(catalog.delivery_audit, "audit",
                                 lambda root, agent="": result)

    def test_nothing_sent_is_unverified_not_a_pass(self):
        with self._audit({"messages": 0}):
            payload = catalog.run("audit-delivery", root=".", options={})
        self.assertEqual(payload["status"], ar.UNVERIFIED)
        self.assertEqual(payload["why_not"], "NO_MESSAGES")

    def test_everything_accepted_is_done(self):
        with self._audit({"messages": 3, "agent_accepted": 3}):
            payload = catalog.run("audit-delivery", root=".", options={})
        self.assertEqual(payload["status"], ar.DONE)

    def test_a_ceased_message_is_not_outstanding(self):
        with self._audit({"messages": 3, "agent_accepted": 2, "ceased": 1}):
            payload = catalog.run("audit-delivery", root=".", options={})
        self.assertEqual(payload["status"], ar.DONE)

    def test_an_unaccepted_message_fails_and_says_what_is_needed(self):
        with self._audit({"messages": 2, "agent_accepted": 1, "ceased": 0,
                          "next_required": {"CLIENT_BOUND": 1}}):
            payload = catalog.run("audit-delivery", root=".", options={})
        self.assertEqual(payload["status"], ar.FAILED)
        self.assertEqual(payload["why_not"], "NOT_ACCEPTED")
        self.assertIn("next_required", payload["next"])


class CensusTests(unittest.TestCase):
    def _census(self, result):
        return mock.patch.object(catalog.process_census, "census",
                                 lambda root, **kw: result)

    def test_a_scan_that_could_not_run_is_not_an_idle_machine(self):
        """POSIX returns UNAVAILABLE with no ``scanned`` field at all."""
        with self._census({"status": "UNAVAILABLE", "processes": []}):
            payload = catalog.run("census", root=".", options={})
        self.assertEqual(payload["status"], ar.UNVERIFIED)
        self.assertEqual(payload["why_not"], "UNAVAILABLE")

    def test_an_empty_scan_is_a_broken_instrument(self):
        with self._census({"status": "OK", "scanned": 0, "processes": []}):
            payload = catalog.run("census", root=".", options={})
        self.assertEqual(payload["status"], ar.UNVERIFIED)
        self.assertEqual(payload["why_not"], "NOTHING_SCANNED")

    def test_a_real_scan_is_done(self):
        with self._census({"status": "OK", "scanned": 809, "attributed": 0,
                           "totals": {}, "reap_candidates": []}):
            payload = catalog.run("census", root=".", options={})
        self.assertEqual(payload["status"], ar.DONE)
        self.assertEqual(payload["evidence"]["scanned"], 809)

    def test_reap_candidates_are_questions_not_orders(self):
        with self._census({"status": "OK", "scanned": 10, "attributed": 1,
                           "totals": {}, "reap_candidates": [42]}):
            payload = catalog.run("census", root=".", options={})
        self.assertIn("person", payload["next"])


class AcpHandshakeTests(unittest.TestCase):
    def _handshake(self, result):
        return mock.patch.object(catalog.acp_probe, "handshake",
                                 lambda command, **kw: result)

    def test_ready_is_done(self):
        with self._handshake({"status": acp_probe.READY, "elapsed_seconds": 6.4}):
            payload = catalog.run("acp-handshake", root=".",
                                  options={"command": ["opencode", "acp"]})
        self.assertEqual(payload["status"], ar.DONE)

    def test_a_refusal_from_the_program_is_a_failure(self):
        with self._handshake({"status": acp_probe.NO_HANDSHAKE}):
            payload = catalog.run("acp-handshake", root=".", options={"command": ["x"]})
        self.assertEqual(payload["status"], ar.FAILED)
        self.assertEqual(payload["why_not"], acp_probe.NO_HANDSHAKE)

    def test_a_timeout_is_unknown_not_a_no(self):
        with self._handshake({"status": acp_probe.TIMEOUT}):
            payload = catalog.run("acp-handshake", root=".", options={"command": ["x"]})
        self.assertEqual(payload["status"], ar.UNVERIFIED)

    def test_a_missing_program_is_unknown_not_a_no(self):
        with self._handshake({"status": acp_probe.UNAVAILABLE}):
            payload = catalog.run("acp-handshake", root=".", options={"command": ["x"]})
        self.assertEqual(payload["status"], ar.UNVERIFIED)

    def test_no_command_is_refused_before_spawning(self):
        payload = catalog.run("acp-handshake", root=".", options={})
        self.assertEqual(payload["status"], ar.REFUSED)
        self.assertEqual(payload["why_not"], "NO_COMMAND")


class ApplyGateTests(unittest.TestCase):
    """No shipped action needs --apply yet; the gate must still work."""

    def _spec(self):
        return catalog.Action("pretend", "an action that needs confirmation",
                              lambda root, options: ar.report("pretend", verified=True),
                              reads_only=False, requires_apply=True)

    def test_without_apply_it_refuses_and_says_how(self):
        with mock.patch.dict(catalog.ACTIONS, {"pretend": self._spec()}):
            payload = catalog.run("pretend", root=".")
        self.assertEqual(payload["status"], ar.REFUSED)
        self.assertEqual(payload["why_not"], "NEEDS_APPLY")
        self.assertIn("--apply", payload["next"])

    def test_with_apply_it_runs(self):
        with mock.patch.dict(catalog.ACTIONS, {"pretend": self._spec()}):
            payload = catalog.run("pretend", root=".", apply=True)
        self.assertEqual(payload["status"], ar.DONE)


class FleetTests(unittest.TestCase):
    """The sweep reads presence once, and says how complete its picture is."""

    def _snapshot(self, names):
        calls = []

        def snapshot(root):
            calls.append(1)
            return {"agents": [{"agent": name, "state": "online"} for name in names]}

        return snapshot, calls

    def test_the_presence_directory_is_read_once_per_sweep(self):
        """Measured 2026-12-11: one snapshot costs 2.1-3.3 s for 20 agents.

        Reading it per agent made a 12-agent sweep take 61 s, which is the
        difference between a hub decision and a coffee break.
        """
        snapshot, calls = self._snapshot(["a", "b", "c"])
        with mock.patch.object(catalog.presence, "snapshot", snapshot), \
                mock.patch.object(catalog, "_channel_check", lambda root, agent: _ok("channel")), \
                mock.patch.object(catalog, "_cooldown_check", lambda root, agent: _ok("cooldown")):
            payload = catalog.run("fleet", root=".", options={})
        self.assertEqual(len(calls), 1, "presence was read once per agent")
        self.assertEqual(payload["evidence"]["counts"]["total"], 3)

    def test_no_agents_is_unverified_not_an_empty_success(self):
        snapshot, _ = self._snapshot([])
        with mock.patch.object(catalog.presence, "snapshot", snapshot):
            payload = catalog.run("fleet", root=".", options={})
        self.assertEqual(payload["status"], ar.UNVERIFIED)
        self.assertEqual(payload["why_not"], "NO_AGENTS")

    def test_a_reachable_agent_is_named(self):
        snapshot, _ = self._snapshot(["qoder"])
        with mock.patch.object(catalog.presence, "snapshot", snapshot), \
                mock.patch.object(catalog, "_channel_check", lambda root, agent: _ok("channel")), \
                mock.patch.object(catalog, "_cooldown_check", lambda root, agent: _ok("cooldown")):
            payload = catalog.run("fleet", root=".", options={})
        self.assertEqual(payload["status"], ar.DONE)
        self.assertEqual(payload["evidence"]["reachable"], ["qoder"])
        self.assertIn("1 of 1", payload["summary"])

    def test_an_unjudged_agent_makes_the_picture_incomplete(self):
        snapshot, _ = self._snapshot(["ghost"])
        with mock.patch.object(catalog.presence, "snapshot",
                               lambda root: {"agents": []}), \
                mock.patch.object(catalog, "_channel_check", lambda root, agent: _ok("channel")), \
                mock.patch.object(catalog, "_cooldown_check", lambda root, agent: _ok("cooldown")):
            payload = catalog.run("fleet", root=".", options={"to": "ghost"})
        self.assertEqual(payload["status"], ar.UNVERIFIED)
        self.assertEqual(payload["evidence"]["unknown"], ["ghost"])

    def test_a_named_target_does_not_need_discovery(self):
        with mock.patch.object(catalog.presence, "snapshot",
                               lambda root: {"agents": []}), \
                mock.patch.object(catalog, "_channel_check", lambda root, agent: _ok("channel")), \
                mock.patch.object(catalog, "_cooldown_check", lambda root, agent: _ok("cooldown")):
            payload = catalog.run("fleet", root=".", options={"to": "qoder"})
        self.assertEqual(payload["evidence"]["counts"]["total"], 1)

    def test_the_limit_caps_the_sweep(self):
        snapshot, _ = self._snapshot(["a", "b", "c", "d"])
        with mock.patch.object(catalog.presence, "snapshot", snapshot), \
                mock.patch.object(catalog, "_channel_check", lambda root, agent: _ok("channel")), \
                mock.patch.object(catalog, "_cooldown_check", lambda root, agent: _ok("cooldown")):
            payload = catalog.run("fleet", root=".", options={"limit": 2})
        self.assertEqual(payload["evidence"]["counts"]["total"], 2)


class SelfCheckTests(unittest.TestCase):
    """`self-check` answers "can this machine work", not "who is online"."""

    def _run(self, *, runtime=None, matrix=None, join=None, workspace="C:/ws"):
        runtime = runtime if runtime is not None else {"self_sufficient": True,
                                                      "verdict": "SELF_SUFFICIENT",
                                                      "checks": {}}
        matrix = matrix if matrix is not None else {"available": ["uia"], "errors": [],
                                                    "exercised": ["uia"]}
        join = join if join is not None else {"usable": True, "verdict": "READY",
                                             "coord_root": "C:/ws/coordination"}
        from agent_evolution_protocol.coordination import join_target, runtime_portability
        with mock.patch.object(runtime_portability, "inspect_runtime_dir",
                               lambda path: runtime), \
                mock.patch.object(catalog.host_capabilities, "matrix", lambda: matrix), \
                mock.patch.object(join_target, "resolve", lambda path: join):
            return catalog.run("self-check", root=".", options={"workspace": workspace})

    def test_all_three_checks_pass_is_done(self):
        payload = self._run()
        self.assertEqual(payload["status"], ar.DONE)
        self.assertEqual([c["check"] for c in payload["checks"]],
                         ["runtime", "capabilities", "coordination"])

    def test_a_host_interpreter_is_a_failure_with_its_own_reason(self):
        payload = self._run(runtime={"self_sufficient": False,
                                     "verdict": "UNVERIFIED",
                                     "checks": {"runtime_inside_repo": {"ok": False}}})
        self.assertEqual(payload["status"], ar.FAILED)
        self.assertEqual(payload["why_not"], "HOST_INTERPRETER")
        self.assertEqual(payload["checks"][0]["evidence"]["failed_checks"],
                         ["runtime_inside_repo"])

    def test_a_probe_that_raised_is_a_failure_not_a_missing_capability(self):
        payload = self._run(matrix={"available": ["uia"], "errors": ["etw"],
                                    "exercised": []})
        self.assertEqual(payload["status"], ar.FAILED)
        self.assertEqual(payload["why_not"], "PROBE_ERROR")

    def test_a_directory_that_is_not_a_coordination_root_fails(self):
        payload = self._run(join={"usable": False, "verdict": "NO_LAYOUT",
                                  "coord_root": "C:/ws/coordination"})
        self.assertEqual(payload["status"], ar.FAILED)
        self.assertEqual(payload["why_not"], "NO_LAYOUT")

    def test_without_a_workspace_the_answer_is_unknown_not_pass(self):
        payload = self._run(workspace="")
        self.assertEqual(payload["status"], ar.UNVERIFIED)
        self.assertEqual(payload["why_not"], "NO_WORKSPACE")

    def test_it_does_not_sweep_the_fleet(self):
        """"Can this machine work" is 0.1 s; "who is online" is 12 s."""
        with mock.patch.object(catalog.presence, "snapshot",
                               side_effect=AssertionError("self-check swept the fleet")):
            payload = self._run()
        self.assertEqual(payload["status"], ar.DONE)
        self.assertIn("fleet", payload["not_checked"])
