"""Resident agentd service: loopback-only, read-only by default, token-gated writes."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from agent_evolution_protocol.coordination import agentd as ad, commander


def _start(root, *, apply=False, token="test-token"):
    service = ad.Agentd(Path(root), apply=apply, token=token, port=0)
    server = ad.build_server(service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return service, server, service.port


def _get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
        return resp.status, json.loads(resp.read())


def _get_any(port, path):
    """Like _get, but returns the error body instead of raising."""
    try:
        return _get(port, path)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _post(port, path, body=None, token=""):
    data = json.dumps(body or {}).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method="POST",
        headers={"Content-Type": "application/json", "X-AEP-Token": token})
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


class AgentdTests(unittest.TestCase):
    def test_refuses_non_loopback_bind(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                ad.Agentd(Path(tmp), bind="0.0.0.0", port=0)

    def test_read_endpoints_work_without_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp)
            try:
                status, health = _get(port, "/health")
                self.assertEqual(status, 200)
                self.assertEqual(health["mode"], "read-only")
                status, agents = _get(port, "/agents")
                self.assertEqual(status, 200)
                self.assertIn("agents", agents)
                status, readiness = _get(port, "/readiness?agent=qoder")
                self.assertEqual(status, 200)
                self.assertEqual(readiness["agent"], "qoder")
            finally:
                server.shutdown()
                server.server_close()

    def test_dispatch_refused_without_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=False)
            try:
                status, body = _post(port, "/dispatch",
                                     {"target": "qoder", "task": "T", "text": "hello"},
                                     token="test-token")
                self.assertEqual(status, 403)
                self.assertEqual(body["status"], "READ_ONLY")
            finally:
                server.shutdown()
                server.server_close()
            self.assertFalse((Path(tmp) / "commander" / "inbox").exists())

    def test_dispatch_requires_token_when_applied(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                status, body = _post(port, "/dispatch",
                                     {"target": "qoder", "task": "T", "text": "hello"},
                                     token="wrong")
                self.assertEqual(status, 401)
                self.assertEqual(body["status"], "UNAUTHORIZED")
            finally:
                server.shutdown()
                server.server_close()

    def test_dispatch_queues_once_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            payload = {"target": "qoder", "task": "T", "text": "please review",
                       "sender": "agentd", "event_id": "EVT-ABCDEF1234"}
            try:
                status, first = _post(port, "/dispatch", payload, token="test-token")
                self.assertEqual(status, 200)
                self.assertEqual(first["status"], "QUEUED")
                self.assertEqual(first["state"], "DEPOSITED")
                status, second = _post(port, "/dispatch", payload, token="test-token")
                self.assertEqual(status, 200)
                self.assertEqual(second["status"], "ALREADY_QUEUED")
                self.assertEqual(second["order_id"], first["order_id"])
                status, order = _get(port, f"/orders/{first['order_id']}")
                self.assertEqual(status, 200)
                self.assertEqual(order["event_id"], "EVT-ABCDEF1234")
            finally:
                server.shutdown()
                server.server_close()
            self.assertEqual(len(list((Path(tmp) / "commander" / "inbox").glob("*.json"))), 1)

    def test_tick_is_gated_and_calls_the_single_dispatch_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                status, body = _post(port, "/tick", token="wrong")
                self.assertEqual(status, 401)
                with mock.patch.object(commander, "tick",
                                       return_value={"dispatched": [], "perceived": True}) as tick:
                    status, body = _post(port, "/tick", token="test-token")
                    self.assertEqual(status, 200)
                    self.assertEqual(body["status"], "TICKED")
                    tick.assert_called_once()
            finally:
                server.shutdown()
                server.server_close()

    def test_every_request_is_audited(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp)
            try:
                _get(port, "/health")
            finally:
                server.shutdown()
                server.server_close()
            log = Path(tmp) / "agentd" / "requests.jsonl"
            self.assertTrue(log.is_file())
            rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(row["path"] == "/health" and row["status"] == 200 for row in rows))


class AgentdFanoutTests(unittest.TestCase):
    """One event, several targets: queue each, then report each honestly."""

    def test_fanout_queues_one_order_per_target_on_one_shared_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                status, body = _post(port, "/dispatch", {
                    "targets": ["qoder", "codex"], "task": "REVIEW",
                    "text": "please look", "event_id": "EVT-FANOUT01"},
                    token="test-token")
                self.assertEqual(status, 200)
                self.assertEqual(body["status"], "QUEUED")
                self.assertEqual(body["summary"]["targets"], 2)
                self.assertEqual(body["summary"]["queued"], 2)
                self.assertEqual(body["overall"], "ALL_QUEUED")
                self.assertEqual(body["claim"], "ORDER_STATE_ONLY")
                self.assertEqual([row["target"] for row in body["targets"]], ["qoder", "codex"])
                orders = [json.loads(path.read_text(encoding="utf-8"))
                          for path in (Path(tmp) / "commander" / "inbox").glob("*.json")]
                self.assertEqual(len(orders), 2)
                # One event id for every target: the ACK is per agent, the event is not.
                self.assertEqual({order["event_id"] for order in orders}, {"EVT-FANOUT01"})
                self.assertEqual(len({order["id"] for order in orders}), 2)
                status, again = _get(port, "/fanout/EVT-FANOUT01")
                self.assertEqual(status, 200)
                self.assertEqual(again["summary"]["queued"], 2)
            finally:
                server.shutdown()
                server.server_close()

    def test_repeating_a_fanout_returns_the_same_orders(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            payload = {"targets": ["qoder", "codex"], "text": "please look",
                       "event_id": "EVT-FANOUT02"}
            try:
                _post(port, "/dispatch", payload, token="test-token")
                status, second = _post(port, "/dispatch", payload, token="test-token")
                self.assertEqual(status, 200)
                self.assertEqual(second["status"], "ALREADY_QUEUED")
                self.assertEqual(second["summary"]["queued"], 2)
            finally:
                server.shutdown()
                server.server_close()
            self.assertEqual(len(list((Path(tmp) / "commander" / "inbox").glob("*.json"))), 2)

    def test_a_deferred_target_can_be_skipped_without_cancelling_the_fanout(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                status, body = _post(port, "/dispatch", {
                    "targets": ["qoder"], "text": "please look",
                    "event_id": "EVT-FANOUT03", "skip_deferred": True}, token="test-token")
                self.assertEqual(status, 200)
                # An empty coordination root has no delivery route, so the only
                # honest answer is "nothing queued" -- not a silent success.
                self.assertEqual(body["overall"], "NONE_QUEUED")
                self.assertEqual(body["summary"]["queued"], 0)
                self.assertEqual(body["targets"][0]["state"], "SKIPPED")
                self.assertIn("PREFLIGHT_DEFERRED", body["targets"][0]["error"])
            finally:
                server.shutdown()
                server.server_close()
            self.assertFalse(list((Path(tmp) / "commander" / "inbox").glob("*.json")))

    def test_fanout_rejects_two_ways_of_naming_the_recipients(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                status, body = _post(port, "/dispatch", {
                    "target": "qoder", "targets": ["codex"], "text": "x"}, token="test-token")
                self.assertEqual(status, 400)
                self.assertIn("not both", body["error"])
                status, body = _post(port, "/dispatch", {
                    "targets": ["Not A Name"], "text": "x"}, token="test-token")
                self.assertEqual(status, 400)
                self.assertIn("invalid agent name", body["error"])
            finally:
                server.shutdown()
                server.server_close()

    def test_the_limit_is_reported_instead_of_silently_dropping_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                status, body = _post(port, "/dispatch", {
                    "targets": ["qoder", "codex", "codebuddy"], "limit": 2,
                    "text": "please look", "event_id": "EVT-FANOUT04"}, token="test-token")
                self.assertEqual(status, 200)
                self.assertEqual(body["summary"]["targets"], 2)
                self.assertEqual(body["not_selected"], [{"target": "codebuddy", "reason": "LIMIT"}])
            finally:
                server.shutdown()
                server.server_close()

    def test_ready_only_fails_closed_when_nobody_is_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                status, body = _post(port, "/dispatch", {
                    "select": {"ready_only": True}, "text": "please look"}, token="test-token")
                self.assertEqual(status, 400)
                self.assertIn("no target resolved", body["error"])
            finally:
                server.shutdown()
                server.server_close()

    def test_the_fanout_readback_is_live_not_a_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                _post(port, "/dispatch", {
                    "targets": ["qoder"], "text": "please look",
                    "event_id": "EVT-FANOUT05"}, token="test-token")
                status, first = _get(port, "/fanout/EVT-FANOUT05")
                self.assertEqual(first["targets"][0]["state"], "DEPOSITED")
                self.assertFalse(first["targets"][0]["ack"]["accepted"])
                order_path = next((Path(tmp) / "commander" / "inbox").glob("*.json"))
                order = json.loads(order_path.read_text(encoding="utf-8"))
                order["state"] = "CEASED"
                order_path.write_text(json.dumps(order), encoding="utf-8")
                status, second = _get(port, "/fanout/EVT-FANOUT05")
                self.assertEqual(status, 200)
                self.assertEqual(second["targets"][0]["state"], "CEASED")
                self.assertEqual(second["claim"], "ORDER_STATE_ONLY")
            finally:
                server.shutdown()
                server.server_close()

    def test_a_target_that_closed_the_loop_is_counted_even_without_a_bus_event(self):
        # Measured 2026-12-07: workbuddy3 reached AGENT_ACK through a
        # challenge-response profile receipt, the transcript bus carried nothing,
        # and the fan-out still answered "acked: 0".  The order's own persisted
        # evidence is proof; the bus is only one of its sources.
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                _post(port, "/dispatch", {
                    "targets": ["qoder", "codex"], "text": "please look",
                    "event_id": "EVT-FANOUT06"}, token="test-token")
                order_path = next((Path(tmp) / "commander" / "inbox").glob("*.json"))
                order = json.loads(order_path.read_text(encoding="utf-8"))
                order["state"] = "AGENT_ACK"
                order["ack"] = {"at": "2026-12-07T04:11:12+00:00",
                                "evidence": "receipts/EVT-FANOUT06-qoder-profile.json"}
                order_path.write_text(json.dumps(order), encoding="utf-8")
                status, body = _get(port, "/fanout/EVT-FANOUT06")
                self.assertEqual(status, 200)
                acked = [row for row in body["targets"] if row["ack"]["accepted"]]
                self.assertEqual(len(acked), 1)
                self.assertEqual(acked[0]["ack"]["source"], "order_state")
                self.assertEqual(body["summary"]["acked"], 1)
                self.assertEqual(body["overall"], "PARTIAL_ACKED")
                self.assertEqual(body["claim"], "AGENT_ACK")
                self.assertEqual(body["result_claim"], "NOT_CHECKED")
            finally:
                server.shutdown()
                server.server_close()

    def test_an_unknown_fanout_is_a_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp)
            try:
                status, body = _get_any(port, "/fanout/EVT-NOPE")
                self.assertEqual(status, 404)
                self.assertEqual(body["error"], "fanout not found")
            finally:
                server.shutdown()
                server.server_close()

    def test_preconditions_reach_the_envelope_of_every_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                status, body = _post(port, "/dispatch", {
                    "targets": ["qoder", "codex"], "text": "please look",
                    "event_id": "EVT-PRE01",
                    "preconditions": ["workspace_bound", "capability:screenshot"]},
                    token="test-token")
                self.assertEqual(status, 200)
                for row in body["targets"]:
                    status, order = _get(port, f"/orders/{row['order_id']}")
                    self.assertEqual(order["dispatch"]["preconditions"],
                                     ["workspace_bound", "capability:screenshot"])
            finally:
                server.shutdown()
                server.server_close()

    def test_a_malformed_precondition_list_is_one_clear_400(self):
        with tempfile.TemporaryDirectory() as tmp:
            service, server, port = _start(tmp, apply=True)
            try:
                status, body = _post(port, "/dispatch", {
                    "targets": ["qoder"], "text": "x",
                    "preconditions": "capability:screenshot"}, token="test-token")
                self.assertEqual(status, 400)
                self.assertIn("preconditions must be", body["error"])
            finally:
                server.shutdown()
                server.server_close()
            self.assertFalse(list((Path(tmp) / "commander" / "inbox").glob("*.json")))



if __name__ == "__main__":
    unittest.main()
