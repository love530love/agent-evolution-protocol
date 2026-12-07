"""Capability preconditions: a target that never declared it is unreachable.

The requirement rides inside the existing ``preconditions`` list as
``capability:<name>``, so the published envelope schema does not change and an
order without the prefix behaves exactly as before.  The name must come from
``agent_mcp_registry.CAPABILITIES`` -- a bundle cannot declare anything else.
"""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agent_evolution_protocol.coordination import (agent_mcp_registry, commander,
                                                   dispatch_contract)


WORKSPACE = "W-0123456789abcdef01234567"


def _order(root: Path, **overrides) -> dict:
    payload = {"target": "qoder", "task": "AEP-CAP-1",
               "text": "capability check\nAEP-ACK:EVT-CAP00000001",
               "sender": "kernel", "workspace_id": WORKSPACE,
               "event_id": "EVT-CAP00000001"}
    payload.update(overrides)
    return commander.submit_order(root, **payload)


def _bundle(root: Path, *, declared: list[str]) -> None:
    agent_mcp_registry.register(root, {"agent": "qoder", "fallbacks": ["uia"],
                                       "capabilities": list(declared)})


class RequirementParsingTests(unittest.TestCase):
    def test_only_the_capability_prefix_is_interpreted(self):
        envelope = {"preconditions": ["workspace_bound", "capability:screenshot",
                                      "target_ready", "capability: readback "]}
        self.assertEqual(dispatch_contract.capability_requirements(envelope),
                         ["screenshot", "readback"])

    def test_an_envelope_without_the_prefix_requires_nothing(self):
        self.assertEqual(dispatch_contract.capability_requirements(
            {"preconditions": ["workspace_bound"]}), [])
        self.assertEqual(dispatch_contract.capability_requirements({}), [])

    def test_a_declaration_must_actually_cover_every_requirement(self):
        envelope = {"preconditions": ["capability:screenshot", "capability:readback"]}
        self.assertTrue(dispatch_contract.authorize(
            envelope, declared=["Screenshot", "readback"])["authorized"])
        verdict = dispatch_contract.authorize(envelope, declared=["screenshot"])
        self.assertFalse(verdict["authorized"])
        self.assertEqual(verdict["missing"], ["readback"])
        self.assertEqual(verdict["reason"], "MISSING_REQUIRED_CAPABILITY")

    def test_an_unreadable_bundle_is_not_evidence_of_capability(self):
        verdict = dispatch_contract.authorize(
            {"preconditions": ["capability:screenshot"]}, declared=None)
        self.assertFalse(verdict["authorized"])
        self.assertEqual(verdict["declared"], [])


class DispatchRefusalTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_an_undeclared_capability_refuses_before_any_input(self):
        order = _order(self.root, preconditions=["workspace_bound", "capability:screenshot"])
        result = commander.dispatch(self.root, order=order)
        self.assertEqual(result["state"], "FAILED")
        note = result["attempts"][-1]["note"]
        self.assertIn("DISPATCH_REFUSED:MISSING_REQUIRED_CAPABILITY", note)
        self.assertIn("screenshot", note)
        receipt = result["attempts"][-1]["receipt"]
        self.assertEqual(receipt["signal"], "capability_refused")
        self.assertIn("CAPABILITY_BUNDLE_UNREADABLE", receipt["bundle_note"])

    def test_a_declared_capability_is_not_refused_for_that_reason(self):
        _bundle(self.root, declared=["screenshot"])
        order = _order(self.root, preconditions=["capability:screenshot"])
        result = commander.dispatch(self.root, order=order)
        notes = " ".join(str(item.get("note", "")) for item in result.get("attempts") or [])
        self.assertNotIn("MISSING_REQUIRED_CAPABILITY", notes)

    def test_a_partial_declaration_still_refuses(self):
        _bundle(self.root, declared=["screenshot"])
        order = _order(self.root, preconditions=["capability:screenshot", "capability:readback"])
        result = commander.dispatch(self.root, order=order)
        self.assertEqual(result["state"], "FAILED")
        self.assertIn("missing=readback", result["attempts"][-1]["note"])

    def test_a_name_outside_the_vocabulary_is_reported_as_undeclarable(self):
        order = _order(self.root, preconditions=["capability:desktop-ui"])
        result = commander.dispatch(self.root, order=order)
        receipt = result["attempts"][-1]["receipt"]
        self.assertEqual(receipt["undeclarable"], ["desktop-ui"])
        self.assertIn("undeclarable=desktop-ui", result["attempts"][-1]["note"])

    def test_an_order_without_capability_preconditions_is_untouched(self):
        order = _order(self.root)
        self.assertNotIn("capability:", json.dumps(order["dispatch"]["preconditions"]))
        result = commander.dispatch(self.root, order=order)
        notes = " ".join(str(item.get("note", "")) for item in result.get("attempts") or [])
        self.assertNotIn("MISSING_REQUIRED_CAPABILITY", notes)


if __name__ == "__main__":
    unittest.main()
