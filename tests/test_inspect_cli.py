import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination.cluster_kernel import ClusterKernel


class InspectCliTest(unittest.TestCase):
    def test_t132_detects_owner_split_and_expired_wake_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            coord = root / "coord"
            claim = coord / "claims" / "T132" / "owner.json"
            claim.parent.mkdir(parents=True)
            claim.write_text(json.dumps({"task": "T132", "agent": "workbuddy"}), encoding="utf-8")
            state = coord / "task_states" / "T132.json"
            state.parent.mkdir(parents=True)
            state.write_text(json.dumps({"task": "T132", "owner": "qoder", "phase": "working"}), encoding="utf-8")
            receipt = coord / "wake_pending" / "w1.json"
            receipt.parent.mkdir(parents=True)
            receipt.write_text(json.dumps({"id": "w1", "task": "T132", "claim_deadline": "2020-01-01T00:00:00+00:00"}), encoding="utf-8")
            out = StringIO()
            with redirect_stdout(out):
                cli.inspect_system(SimpleNamespace(coord_root=coord, kernel_root=root / "kernel", stale_wake_hours=24, checkpoint_limit=5, markdown=False))
            report = json.loads(out.getvalue())
            self.assertEqual(1, report["summary"]["claim_state_conflicts"])
            self.assertEqual(1, report["summary"]["expired_wake_receipts"])
            self.assertEqual("T132", report["claim_state_conflicts"][0]["task"])

    def test_inspect_reports_hazards_and_recommendations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            coord = root / "coord"
            kernel = root / "kernel"
            cli.coord_bootstrap(SimpleNamespace(coord_root=coord))
            cli.coord_wake(SimpleNamespace(
                coord_root=coord,
                sender="codex",
                to="qoder",
                task="T125",
                reason="test",
                budget="bounded",
                entrypoint="",
                requires_user_auth=False,
                dry_run=True,
                allow_new_session=False,
                claim_timeout_seconds=600,
            ))
            cli.kernel_op_reserve(SimpleNamespace(
                kernel_root=kernel,
                operation_key="op:1",
                request_json='{"task":"T125"}',
                request_file=None,
            ))
            cli.kernel_op_transition(SimpleNamespace(
                kernel_root=kernel,
                operation_key="op:1",
                state="STARTED",
                evidence_json='{"started":true}',
            ))
            cli.kernel_op_transition(SimpleNamespace(
                kernel_root=kernel,
                operation_key="op:1",
                state="UNKNOWN",
                evidence_json='{"timeout":true}',
            ))

            out = StringIO()
            with redirect_stdout(out):
                cli.inspect_system(SimpleNamespace(
                    coord_root=coord,
                    kernel_root=kernel,
                    stale_wake_hours=0,
                    checkpoint_limit=5,
                    markdown=False,
                ))
            report = json.loads(out.getvalue())
            self.assertEqual(1, report["summary"]["wake_queue"])
            self.assertEqual(1, report["summary"]["unknown_operations"])
            self.assertTrue(report["summary"]["missing_sticky_session_ids"])
            self.assertTrue(any("UNKNOWN" in item for item in report["recommendations"]))

            out = StringIO()
            with redirect_stdout(out):
                cli.inspect_system(SimpleNamespace(
                    coord_root=coord,
                    kernel_root=kernel,
                    stale_wake_hours=0,
                    checkpoint_limit=5,
                    markdown=True,
                ))
            self.assertIn("Agent Evolution Runbook", out.getvalue())

    def test_claim_and_lease_expiry_classification(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            coord = root / "coord"
            kernel_root = root / "kernel"
            rows = {
                "T1": {"task": "T1", "agent": "qoder", "at": "2026-01-01T00:00:00+00:00",
                       "expires_at": "2099-01-01T00:00:00+00:00"},
                "T2": {"task": "T2", "agent": "codex"},
                "T3": {"task": "T3", "agent": "workbuddy", "at": "2026-01-01T00:00:00+00:00",
                       "expires_at": "2026-01-02T00:00:00+00:00"},
            }
            for task, row in rows.items():
                owner = coord / "claims" / task / "owner.json"
                owner.parent.mkdir(parents=True)
                owner.write_text(json.dumps(row), encoding="utf-8")
            kernel = ClusterKernel(kernel_root)
            kernel.append("LEASE_ACQUIRED", lease_type="TASK_WRITE_LEASE", resource="r-active",
                          executor_id="qoder", lease_epoch=1, expires_at="2099-01-01T00:00:00+00:00")
            kernel.append("LEASE_ACQUIRED", lease_type="TASK_WRITE_LEASE", resource="r-expired",
                          executor_id="codex", lease_epoch=1, expires_at="2026-01-01T00:00:00+00:00")

            out = StringIO()
            with redirect_stdout(out):
                cli.inspect_system(SimpleNamespace(
                    coord_root=coord, kernel_root=kernel_root,
                    stale_wake_hours=24, checkpoint_limit=5, markdown=False))
            report = json.loads(out.getvalue())
            self.assertEqual(1, report["summary"]["active_leases"])
            self.assertEqual(1, report["summary"]["expired_leases"])
            self.assertEqual(1, report["summary"]["active_claims"])
            self.assertEqual(1, report["summary"]["expired_claims"])
            self.assertEqual(1, report["summary"]["undated_claims"])
            states = {item["task"]: item["claim_state"] for item in report["claims"]}
            self.assertEqual({"T1": "ACTIVE", "T2": "UNDATED", "T3": "EXPIRED"}, states)
            self.assertTrue(any("Expired leases" in item for item in report["recommendations"]))
            self.assertTrue(any("renewed or released" in item for item in report["recommendations"]))

    def test_wake_requests_carry_deadlines(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            coord = root / "coord"
            cli.coord_bootstrap(SimpleNamespace(coord_root=coord))
            out = StringIO()
            with redirect_stdout(out):
                cli.coord_wake(SimpleNamespace(
                    coord_root=coord, sender="codex", to="qoder", task="T126",
                    reason="deadline test", budget="one-shot", entrypoint="",
                    requires_user_auth=False, dry_run=False, allow_new_session=False,
                    claim_timeout_seconds=600))
            event = json.loads(out.getvalue())
            self.assertTrue(event["expires_at"])
            legacy = coord / "wake_queue" / "legacy-stale.json"
            legacy.write_text(json.dumps({"id": "legacy-stale", "type": "wake_request",
                                          "at": "2026-01-01T00:00:00+00:00",
                                          "sender": "codex", "to": "qoder",
                                          "task": "T127", "reason": "old"}), encoding="utf-8")

            out = StringIO()
            with redirect_stdout(out):
                cli.inspect_system(SimpleNamespace(
                    coord_root=coord, kernel_root=root / "kernel",
                    stale_wake_hours=24, checkpoint_limit=5, markdown=False))
            report = json.loads(out.getvalue())
            by_id = {item["id"]: item for item in report["wake_queue"]}
            self.assertFalse(by_id[event["id"]]["expired"])
            self.assertFalse(by_id[event["id"]]["expiry_assumed"])
            self.assertTrue(by_id["legacy-stale"]["expired"])
            self.assertTrue(by_id["legacy-stale"]["expiry_assumed"])
            self.assertEqual(1, report["summary"]["expired_wake"])


if __name__ == "__main__":
    unittest.main()
