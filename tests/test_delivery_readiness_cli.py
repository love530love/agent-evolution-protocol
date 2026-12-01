"""The delivery-readiness command must stay read-only and fail closed."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from agent_evolution_protocol.coordination import delivery_preflight


class DeliveryReadinessTests(unittest.TestCase):
    def test_empty_root_defers_without_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = list(root.rglob("*"))
            report = delivery_preflight.preflight(root, "workbuddy_ai")
            self.assertEqual(list(root.rglob("*")), before)
        self.assertEqual(report["readiness"], "DEFERRED")
        self.assertFalse(report["ui_input_performed"])
        self.assertTrue(report["advisory_only"])
        self.assertTrue(report["missing"])
        self.assertIn("PROFILE_MISSING", report["missing"])

    def test_cli_command_is_registered(self):
        from agent_evolution_protocol.cli import build_parser
        parser = build_parser()
        choices = parser._subparsers._group_actions[0].choices
        self.assertIn("coord-delivery-readiness", choices)


if __name__ == "__main__":
    unittest.main()
