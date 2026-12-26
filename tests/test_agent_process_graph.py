"""Acceptance for the read-only agent process graph and advisory Phase 3.

All fixtures are synthetic snapshots.  No test starts, stops or signals a
monitored process; every verdict must carry action="report" and Argus is an
optional second source whose absence degrades cleanly.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import agent_process_graph as apg
from agent_evolution_protocol.coordination import argus_bridge as ab
from agent_evolution_protocol.coordination import governance, process_census

BASE = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)


def ts(seconds: float) -> str:
    return (BASE + timedelta(seconds=seconds)).isoformat(timespec="microseconds").replace("+00:00", "Z")


def entry(pid: int, parent: int, exe: str = "python.exe") -> dict:
    return {"pid": pid, "parent_pid": parent, "exe": exe}


class GraphFixture(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.root = Path(self._folder.name)
        self.listing = [
            entry(100, 1, "pythonw.exe"),       # job member + argv stamp + live lease (chain root)
            entry(101, 100, "pwsh.exe"),        # shim shell, parent chain
            entry(102, 101, "python.exe"),      # grandchild, parent chain
            entry(200, 1),                      # argv stamp + live lease
            entry(201, 200, "pwsh.exe"),        # shim shell, parent chain
            entry(202, 201),                    # grandchild, parent chain
            entry(300, 1),                      # argv stamp + expired lease
            entry(400, 1),                      # argv stamp + no lease store
            entry(500, 1),                      # reused parent PID (newer than its child)
            entry(501, 500),                    # older child -> orphan_root
            entry(600, 1),                      # exact ledger match
            entry(601, 1),                      # ledger pid with stale started_at
            entry(700, 1),                      # job member
            entry(701, 700),                    # escaped child (not in job)
            entry(800, 1, "aep_supervisor.exe"),  # name-like-AEP, NO evidence
            entry(900, 1, "chrome.exe"),        # foreign client root 1
            entry(901, 900, "chrome.exe"),
            entry(910, 1, "chrome.exe"),        # foreign client root 2
        ]
        self.lines = {
            100: "pythonw.exe -m supervisor --aep-owner=aep:resident:live1",
            200: "python.exe -m agentd --aep-owner=aep:agentd:live2",
            300: "python.exe -m worker --aep-owner=aep:worker:expired1",
            400: "python.exe -m worker --aep-owner=aep:worker:nolstore",
            800: "aep_supervisor.exe --looks-like-aep",
        }
        self.starts = {
            100: BASE, 101: BASE + timedelta(seconds=2), 102: BASE + timedelta(seconds=4),
            200: BASE, 201: BASE + timedelta(seconds=3), 202: BASE + timedelta(seconds=6),
            300: BASE, 400: BASE,
            500: BASE + timedelta(seconds=100), 501: BASE + timedelta(seconds=10),
            600: BASE, 601: BASE + timedelta(seconds=50),
            700: BASE, 701: BASE + timedelta(seconds=2),
            800: BASE, 900: BASE, 901: BASE + timedelta(seconds=1), 910: BASE,
        }
        self.job_members = {100, 101, 102, 700}
        self.ledger = [
            {"pid": 600, "started_at": ts(0), "agent": "aep",
             "role": "aep_component:wake", "execution_id": "exec-600"},
            {"pid": 601, "started_at": ts(0), "agent": "aep",
             "role": "aep_component:evolution", "execution_id": "exec-601"},
        ]
        self.overview = {
            "source": ab.SOURCE,
            "status": ab.OK,
            "argusVersion": "0.9.2",
            "protocolVersion": "2025-06-18",
            "sampledAt": ts(120),
            "sampleAgeSeconds": 1.0,
            "queriedAt": ts(121),
            "freshness": "OK",
            "cpu": {"usagePercent": 91.5, "logicalProcessors": 16},
            "memoryMiB": {"usedPercent": 95.0},
            "perProcessNetwork": False,
        }
        self.argus_process = {
            100: {"status": ab.OK, "pid": 100, "startedAt": ts(0),
                  "cpuPercent": 40.0, "privateMemoryMiB": 300.0,
                  "diskReadKiBps": 10.0, "diskWriteKiBps": 2.0,
                  "networkReceiveKiBps": 5.0, "networkSendKiBps": 1.0,
                  "threads": 20, "handles": 300, "suspectedLeak": False,
                  "path": "C:\\AEP\\pythonw.exe", "signature": "valid",
                  "children": {"count": 5, "names": ["pwsh.exe"]}},
            101: {"status": ab.OK, "pid": 101, "startedAt": ts(2),
                  "cpuPercent": 5.0, "privateMemoryMiB": 50.0,
                  "diskReadKiBps": 1.0, "diskWriteKiBps": 0.5,
                  "networkReceiveKiBps": None, "networkSendKiBps": None,
                  "threads": 4, "handles": 40},
            102: {"status": ab.OK, "pid": 102, "startedAt": ts(4),
                  "cpuPercent": 110.0, "privateMemoryMiB": 120.0,
                  "diskReadKiBps": 2.0, "diskWriteKiBps": 1.0,
                  "networkReceiveKiBps": 3.0, "networkSendKiBps": 0.5,
                  "threads": 8, "handles": 90, "suspectedLeak": True},
            200: {"status": ab.OK, "pid": 200, "startedAt": ts(0),
                  "cpuPercent": None, "privateMemoryMiB": 80.0,
                  "threads": None, "handles": 100},
            201: {"status": ab.NOT_FOUND, "reason": "No process with PID 201"},
            800: {"status": ab.OK, "pid": 800, "path": "C:\\AEP\\aep_supervisor.exe",
                  "signature": "valid", "cpuPercent": 2.0},
        }
        process_census.write_lease(self.root, agent="aep", task="resident", nonce="live1")
        process_census.write_lease(self.root, agent="aep", task="agentd", nonce="live2")
        process_census.write_lease(self.root, agent="aep", task="worker",
                                   nonce="expired1", ttl_seconds=1,
                                   now=BASE - timedelta(seconds=10))
        # The live leases were written relative to real wall clock, so refresh
        # them relative to `now` when building snapshots.

    def providers(self, *, argus_ok: bool = True, job_known: bool = True):
        def cmdline(pid: int):
            return self.lines.get(pid, "unrelated.exe")

        def started(pid: int):
            return self.starts.get(pid)

        def job_members():
            if not job_known:
                return None, "UNKNOWN: no job_members record"
            return set(self.job_members), "supervisor/audit.jsonl"

        return {
            "processes": lambda: list(self.listing),
            "command_line": cmdline,
            "started_at": started,
            "job_members": job_members,
            "ledger": lambda: list(self.ledger),
            "argus_overview": (lambda: dict(self.overview)) if argus_ok else (
                lambda: {"source": ab.SOURCE, "status": ab.NOT_INSTALLED,
                         "reason": "argus.exe not found", "freshness": "UNKNOWN",
                         "argusVersion": None, "protocolVersion": None,
                         "sampledAt": None, "sampleAgeSeconds": None}),
            "argus_process": (lambda pid: dict(self.argus_process.get(
                pid, {"status": ab.OK, "pid": pid}))) if argus_ok else (
                lambda pid: {"status": ab.NOT_INSTALLED, "reason": "argus.exe not found"}),
        }

    def graph(self, *, argus_ok: bool = True, job_known: bool = True, **kwargs):
        # Leases must be live at snapshot `now` AND claimed before process starts
        # (R11 P1-A created_at monotonicity check against synthetic BASE starts).
        now = kwargs.setdefault("now", BASE + timedelta(seconds=120))
        claim_at = now - timedelta(seconds=130)  # BASE - 10s
        process_census.write_lease(self.root, agent="aep", task="resident",
                                   nonce="live1", pid=100, now=claim_at)
        process_census.write_lease(self.root, agent="aep", task="agentd",
                                   nonce="live2", pid=200, now=claim_at)
        process_census.write_lease(self.root, agent="aep", task="worker",
                                   nonce="expired1", pid=300, ttl_seconds=1,
                                   now=claim_at)
        return apg.build_snapshot(self.root, providers=self.providers(
            argus_ok=argus_ok, job_known=job_known), **kwargs)

    def nodes(self, snapshot: dict) -> dict[int, dict]:
        return {node["pid"]: node for node in snapshot["nodes"]}


class GraphStructureTests(GraphFixture):
    def test_schema_and_all_verdicts_are_report_only(self):
        graph = self.graph()
        self.assertEqual(graph["schema"], "aep-agent-process-graph-v1")
        self.assertEqual(graph["status"], apg.STATUS_OK)
        self.assertEqual(graph["summary"]["total"], len(self.listing))
        self.assertTrue(all(n["action"] == "report" for n in graph["nodes"]))
        self.assertTrue(all(t["root"]["action"] == "report" for t in graph["trees"]))
        self.assertTrue(all(a["action"] == "report" for a in graph["alerts"]))
        self.assertTrue(all("kill" not in str(a.get("action", "")).lower()
                            for a in graph["alerts"]))

    def test_job_evidence_is_strongest_and_parent_chain_covers_shim_grandchild(self):
        nodes = self.nodes(self.graph())
        self.assertEqual(nodes[100]["evidence"], apg.EVIDENCE_JOB)
        self.assertEqual(nodes[100]["owner"]["agent"], "aep")
        self.assertEqual(nodes[100]["provenance"]["source"], "supervisor/audit.jsonl")
        self.assertEqual(nodes[101]["evidence"], apg.EVIDENCE_JOB)
        self.assertEqual(nodes[200]["evidence"], apg.EVIDENCE_ARGV_LEASE)
        self.assertFalse(nodes[200]["owner_authoritative"])
        self.assertEqual(nodes[201]["evidence"], apg.EVIDENCE_NONE)
        self.assertNotIn("root_evidence", nodes[201]["provenance"])
        self.assertEqual(nodes[202]["evidence"], apg.EVIDENCE_NONE)
        # R12: advisory argv+lease evidence never propagates to children.
        self.assertEqual(nodes[101]["evidence"], apg.EVIDENCE_JOB)
        self.assertEqual(nodes[102]["evidence"], apg.EVIDENCE_JOB)
        self.assertTrue(nodes[102]["owner_authoritative"])

    def test_argv_lease_evidence_matches_process_census_verdicts(self):
        nodes = self.nodes(self.graph())
        self.assertEqual(nodes[200]["evidence"], apg.EVIDENCE_ARGV_LEASE)
        self.assertEqual(nodes[200]["confidence"], "low")
        self.assertEqual(nodes[200]["verdict"], process_census.KEEP)
        self.assertEqual(nodes[201]["evidence"], apg.EVIDENCE_NONE)
        self.assertEqual(nodes[201]["verdict"], process_census.FOREIGN)
        self.assertEqual(nodes[300]["verdict"], process_census.REAP_CANDIDATE)
        self.assertEqual(nodes[400]["verdict"], process_census.REAP_CANDIDATE)

    def test_stamped_process_with_no_lease_store_is_attributed_no_lease(self):
        with tempfile.TemporaryDirectory() as empty:
            providers = self.providers()
            providers["processes"] = lambda: [entry(400, 1)]
            providers["command_line"] = lambda pid: "python.exe --aep-owner=aep:worker:nolstore"
            graph = apg.build_snapshot(empty, providers=providers)
            nodes = self.nodes(graph)
            self.assertEqual(nodes[400]["verdict"], process_census.ATTRIBUTED_NO_LEASE)
            # R11 P1-A: an argv stamp without a live, bound lease is NOT lease evidence.
            self.assertEqual(nodes[400]["evidence"], apg.EVIDENCE_NONE)
            self.assertEqual(nodes[400]["provenance"]["unverified_reason"], "lease_not_live")

    def test_argv_stamp_binding_rejects_forged_or_mismatched_lease(self):
        """R11 P1-A: stamp alone never grants EVIDENCE_ARGV_LEASE."""
        import json
        for mutate, expected_reason in (
            (lambda p: p.update({"agent": "evil"}), "lease_agent_mismatch"),
            (lambda p: p.update({"nonce": "other"}), "lease_nonce_mismatch"),
            (lambda p: p.update({"token": "--aep-owner=forged"}), "lease_token_mismatch"),
            (lambda p: p.update({"pid": 999999}), "lease_pid_mismatch"),
            (lambda p: p.update({"created_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}),
             "process_born_before_lease"),
        ):
            now = datetime.now(timezone.utc)
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                process_census.write_lease(root, agent="aep", task="resident",
                                           nonce="live1", pid=200, now=now)
                lease_file = root / process_census.LEASE_DIR / "live1.lease"
                payload = json.loads(lease_file.read_text(encoding="utf-8"))
                mutate(payload)
                lease_file.write_text(json.dumps(payload), encoding="utf-8")
                providers = self.providers()
                providers["processes"] = lambda: [entry(200, 1)]
                providers["command_line"] = lambda pid: "python.exe --aep-owner=aep:resident:live1"
                providers["started_at"] = lambda pid: now
                graph = apg.build_snapshot(root, providers=providers, now=now)
                nodes = self.nodes(graph)
                self.assertEqual(nodes[200]["evidence"], apg.EVIDENCE_NONE, expected_reason)
                self.assertEqual(nodes[200]["provenance"]["unverified_reason"], expected_reason)
                self.assertNotEqual(nodes[200]["verdict"], process_census.KEEP)

    def test_r12_lease_identity_fields_are_mandatory_and_explicit_utc(self):
        """R12 P1-A: missing/unparseable pid or created_at can never pass."""
        now = datetime.now(timezone.utc)
        cases = (
            ("pid", lambda p: p.pop("pid"), "lease_pid_missing"),
            ("pid_null", lambda p: p.update({"pid": None}), "lease_pid_missing"),
            ("pid_str", lambda p: p.update({"pid": "200"}), "lease_pid_invalid"),
            ("created_at", lambda p: p.pop("created_at"), "lease_created_at_missing"),
            ("created_at_blank", lambda p: p.update({"created_at": "  "}),
             "lease_created_at_invalid_or_naive"),
            ("created_at_naive", lambda p: p.update(
                {"created_at": (now - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S")}),
             "lease_created_at_invalid_or_naive"),
            ("schema", lambda p: p.update({"schema": "forged-v0"}), "lease_schema_mismatch"),
        )
        for _label, mutate, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    process_census.write_lease(root, agent="aep", task="resident",
                                               nonce="live1", pid=200, now=now)
                    lease_file = root / process_census.LEASE_DIR / "live1.lease"
                    payload = json.loads(lease_file.read_text(encoding="utf-8"))
                    mutate(payload)
                    lease_file.write_text(json.dumps(payload), encoding="utf-8")
                    providers = self.providers()
                    providers["processes"] = lambda: [entry(200, 1)]
                    providers["command_line"] = lambda pid: "python.exe --aep-owner=aep:resident:live1"
                    providers["started_at"] = lambda pid: now - timedelta(seconds=1)
                    graph = apg.build_snapshot(root, providers=providers, now=now)
                    nodes = self.nodes(graph)
                    self.assertEqual(nodes[200]["evidence"], apg.EVIDENCE_NONE)
                    self.assertEqual(nodes[200]["provenance"]["unverified_reason"], expected_reason)
                    self.assertFalse(nodes[200]["owner_authoritative"])
                    self.assertNotEqual(nodes[200]["verdict"], process_census.KEEP)

    def test_r12_forged_lease_is_advisory_only_and_never_authoritative(self):
        """R12 P1-A: a self-written matching lease is corroboration, not proof."""
        graph = self.graph()
        nodes = self.nodes(graph)
        self.assertEqual(graph["trust_boundary"]["lease_authentication"],
                         apg.LEASE_AUTHENTICATION)
        self.assertFalse(graph["trust_boundary"]["argv_lease_authoritative"])
        self.assertFalse(nodes[200]["provenance"]["authoritative"])
        self.assertTrue(nodes[200]["provenance"]["advisory_only"])
        self.assertFalse(nodes[200]["owner_authoritative"])
        self.assertEqual(nodes[200]["provenance"]["lease_authentication"],
                         apg.LEASE_AUTHENTICATION)
        self.assertTrue(nodes[100]["owner_authoritative"])
        self.assertEqual(nodes[100]["evidence"], apg.EVIDENCE_JOB)
        self.assertTrue(nodes[600]["owner_authoritative"])
        self.assertEqual(nodes[600]["evidence"], apg.EVIDENCE_LEDGER)

    def test_ledger_exact_match_and_stale_identity(self):
        nodes = self.nodes(self.graph())
        self.assertEqual(nodes[600]["evidence"], apg.EVIDENCE_LEDGER)
        self.assertEqual(nodes[600]["role"], "aep_component:wake")
        self.assertEqual(nodes[600]["provenance"]["execution_id"], "exec-600")
        self.assertTrue(nodes[601]["pid_reuse_suspect"])
        self.assertEqual(nodes[601]["evidence"], apg.EVIDENCE_NONE)

    def test_name_similarity_and_argus_attributes_never_attribute(self):
        nodes = self.nodes(self.graph())
        self.assertEqual(nodes[800]["exe"], "aep_supervisor.exe")
        self.assertEqual(nodes[800]["evidence"], apg.EVIDENCE_NONE)
        self.assertEqual(nodes[800]["verdict"], process_census.FOREIGN)
        self.assertIn("argus_attribute_not_evidence", nodes[800]["provenance"])
        self.assertFalse(any(n["owner"] for n in nodes.values() if n["pid"] == 800))

    def test_parent_pid_reuse_breaks_edge_and_marks_orphan(self):
        nodes = self.nodes(self.graph())
        self.assertEqual(nodes[501]["edge_status"], "broken_parent_reused")
        self.assertTrue(nodes[501]["parent_reused"])
        self.assertTrue(nodes[501]["orphan_root"])
        self.assertTrue(nodes[500]["pid_reuse_suspect"])
        self.assertEqual(nodes[501]["evidence"], apg.EVIDENCE_NONE)

    def test_escaped_child_is_reported_not_attributed_by_job(self):
        graph = self.graph()
        nodes = self.nodes(graph)
        self.assertTrue(nodes[701]["escaped_child"])
        self.assertIn("escaped_child_reason", nodes[701]["provenance"])
        self.assertEqual(nodes[701]["evidence"], apg.EVIDENCE_NONE)
        self.assertTrue(any(a["kind"] == "escaped_child" and a["pid"] == 701
                            for a in graph["alerts"]))
        # When Job membership is UNKNOWN, no false escaped-child claim.
        unknown = self.nodes(self.graph(job_known=False))
        self.assertFalse(unknown[701]["escaped_child"])

    def test_duplicate_client_trees_are_redundant_suspect_report_only(self):
        nodes = self.nodes(self.graph())
        self.assertEqual(nodes[900]["verdict"], process_census.REDUNDANT_SUSPECT)
        self.assertEqual(nodes[910]["verdict"], process_census.REDUNDANT_SUSPECT)
        self.assertTrue(nodes[900]["duplicate_tree_suspect"])
        self.assertEqual(nodes[900]["action"], "report")


class ArgusFusionAndUtilizationTests(GraphFixture):
    def test_argus_started_at_drift_marks_low_confidence_and_keeps_aep_primary(self):
        self.argus_process[700] = {"status": ab.OK, "pid": 700,
                                   "startedAt": ts(90), "cpuPercent": 1.0}
        nodes = self.nodes(self.graph())
        self.assertTrue(nodes[700]["identity_drift"])
        self.assertEqual(nodes[700]["confidence"], "low")
        self.assertEqual(nodes[700]["started_at"], ts(0))
        self.assertEqual(nodes[700]["started_at_source"], "aep")

    def test_argus_only_started_at_is_low_confidence(self):
        self.starts.pop(800)
        self.argus_process[800] = {"status": ab.OK, "pid": 800,
                                   "startedAt": ts(5), "cpuPercent": 2.0}
        nodes = self.nodes(self.graph())
        self.assertEqual(nodes[800]["started_at"], ts(5))
        self.assertEqual(nodes[800]["started_at_source"], "argus")
        self.assertEqual(nodes[800]["confidence"], "low")

    def test_argus_children_cross_check_reports_possible_escape(self):
        nodes = self.nodes(self.graph())
        self.assertTrue(nodes[100]["possible_escaped_or_reused"])
        self.assertEqual(nodes[100]["provenance"]["argus_children_cross_check"]["argus_count"], 5)

    def test_tree_utilization_never_zero_fills_missing_fields(self):
        graph = self.graph()
        tree = next(t for t in graph["trees"] if t["root"]["pid"] == 100)
        util = tree["utilization"]
        self.assertTrue(util["partial"])
        self.assertEqual(util["cpuPercent"], 155.0)  # 40 + 5 + 110
        self.assertEqual(util["privateMemoryMiB"], 470.0)
        self.assertEqual(util["threads"], 32.0)
        self.assertIsNone(util["workingSetMiB"])
        self.assertEqual(util["missing_fields"]["workingSetMiB"], [100, 101, 102])
        self.assertTrue(util["over_limit"]["cpuPercent"])  # 155 > 16 logical processors
        self.assertIsNone(util["networkReceiveKiBps"])
        self.assertEqual(util["reason"], "Argus perProcessNetwork=false")
        # Tree 200 includes a PID for which Argus answered NOT_FOUND: no zero-fill.
        other = next(t for t in graph["trees"] if t["root"]["pid"] == 200)
        other_util = other["utilization"]
        self.assertTrue(other_util["partial"])
        self.assertIsNone(other_util["cpuPercent"])
        # R12: children 201/202 have no authoritative owner and are not in tree 200.
        self.assertEqual(other_util["missing_fields"]["cpuPercent"], [200])
        self.assertEqual(other_util["privateMemoryMiB"], 80.0)
        self.assertNotIn("privateMemoryMiB", other_util["missing_fields"])

    def test_budget_and_leak_alerts_are_advisory(self):
        graph = self.graph()
        kinds = {a["kind"] for a in graph["alerts"]}
        self.assertIn("cpu_budget_pressure", kinds)
        self.assertIn("memory_budget_pressure", kinds)
        self.assertIn("runaway_cpu", kinds)
        self.assertIn("suspected_leak", kinds)
        self.assertIn("escaped_child", kinds)
        self.assertIn("orphan_root", kinds)
        self.assertTrue(all(a["advisory"] and a["action"] == "report"
                            for a in graph["alerts"]))

    def test_unknown_never_triggers_budget_alert(self):
        self.overview["cpu"] = {"usagePercent": None}
        self.overview["memoryMiB"] = {"usedPercent": None}
        self.argus_process = {}
        graph = self.graph()
        kinds = {a["kind"] for a in graph["alerts"]}
        self.assertNotIn("cpu_budget_pressure", kinds)
        self.assertNotIn("memory_budget_pressure", kinds)
        self.assertNotIn("runaway_cpu", kinds)

    def test_no_argus_graph_is_complete_and_declares_not_installed(self):
        graph = self.graph(argus_ok=False)
        self.assertEqual(graph["status"], apg.STATUS_OK)
        self.assertEqual(graph["sources"]["argus"]["status"], ab.NOT_INSTALLED)
        self.assertIsNone(graph["sources"]["argus"]["overview"])
        self.assertEqual(graph["summary"]["attributed"], sum(1 for n in graph["nodes"] if n["owner"]))
        self.assertGreaterEqual(len(graph["trees"]), 3)
        for tree in graph["trees"]:
            util = tree["utilization"]
            self.assertTrue(util["partial"])
            for field in apg.UTILIZATION_FIELDS:
                self.assertIsNone(util[field])
        kinds = {a["kind"] for a in graph["alerts"]}
        self.assertNotIn("cpu_budget_pressure", kinds)
        self.assertNotIn("suspected_leak", kinds)

    def test_key_is_pid_and_started_at(self):
        nodes = self.nodes(self.graph())
        self.assertEqual(nodes[100]["key"], f"100@{ts(0)}")
        self.assertEqual(nodes[500]["key"], f"500@{ts(100)}")


class GovernanceAdvisoryAndCliTests(GraphFixture):
    def test_optional_evidence_never_changes_authorization_outcome(self):
        graph = self.graph()
        request = {"type": "read_only", "by": "aep", "target": "agent-A",
                   "rationale": "capacity advisory"}
        baseline = governance.assess_intervention(request)
        evidence = apg.advisory_evidence(graph, target="agent-A")
        enriched = governance.assess_intervention(request, process_graph_evidence=evidence)
        for key in ("tier", "status", "automatic_application", "required_review"):
            self.assertEqual(enriched[key], baseline[key])
        self.assertFalse(enriched["process_graph_advisory"]["authorization_changed"])
        self.assertEqual(enriched["process_graph_advisory"]["status"], "OK")

    def test_unknown_evidence_fails_open_to_original_logic(self):
        request = {"type": "dispatch_change", "by": "aep", "target": "agent-A",
                   "rationale": "test", "evidence_paths": ["p.json"],
                   "reviewers": ["alice"]}
        baseline = governance.assess_intervention(request)
        unknown = {"status": "UNKNOWN", "argus_status": "NOT_INSTALLED", "alerts": []}
        enriched = governance.assess_intervention(request, process_graph_evidence=unknown)
        self.assertEqual(enriched, {**baseline, "process_graph_advisory": {
            "authorization_changed": False, "status": "UNKNOWN",
            "argus_status": "NOT_INSTALLED", "alerts": []}})

    def test_no_kill_verbs_in_graph_source_or_verdicts(self):
        source = Path(apg.__file__).read_text(encoding="utf-8")
        for forbidden in ("taskkill", "TerminateProcess", "os.kill("):
            self.assertNotIn(forbidden, source)
        graph = self.graph()
        text = json.dumps(graph, ensure_ascii=False)
        for forbidden in ("taskkill", "terminate", "kill_process", '"kill"'):
            self.assertNotIn(forbidden, text)

    def test_cli_coord_agent_processes_json_tree_and_utilization(self):
        process_census.write_lease(self.root, agent="aep", task="resident",
                                   nonce="live1", now=BASE - timedelta(seconds=10))
        with mock.patch.object(apg, "process_census", apg.process_census), \
                mock.patch.object(cli, "coord_root", lambda args: self.root), \
                mock.patch.object(apg.process_census, "processes", lambda: list(self.listing)), \
                mock.patch.object(apg.process_census, "command_line",
                                  lambda pid: self.lines.get(pid, "unrelated.exe")), \
                mock.patch.object(apg.process_identity, "started_at",
                                  lambda pid: self.starts.get(pid)), \
                mock.patch.object(apg, "_default_job_members",
                                  lambda root: (set(self.job_members), "test:job")), \
                mock.patch.object(apg, "_default_ledger", lambda root: list(self.ledger)):
            buffer = io.StringIO()
            with mock.patch.dict(os.environ, {"AEP_ARGUS_EXE": str(self.root / "absent.exe")}), \
                    mock.patch.object(sys, "argv", ["aep", "coord-agent-processes", "--json",
                                                    "--tree", "--include-utilization"]), \
                    contextlib.redirect_stdout(buffer):
                code = cli.main()
        self.assertEqual(code, 0, buffer.getvalue())
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["schema"], "aep-agent-process-graph-v1")
        self.assertEqual(payload["sources"]["argus"]["status"], ab.NOT_INSTALLED)
        self.assertIn("trees", payload)
        self.assertNotIn("nodes", payload)
        self.assertTrue(all(n["action"] == "report"
                            for t in payload["trees"] for n in t["nodes"]))


if __name__ == "__main__":
    unittest.main()
