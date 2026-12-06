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


if __name__ == "__main__":
    unittest.main()
