"""Acceptance gate for the autonomous coordinator fault-injection drill."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from agent_evolution_protocol.coordination import autonomous_drill as ad


class DrillTests(unittest.TestCase):
    def test_drill_passes_all_checks_in_isolated_root(self):
        result = ad.run()
        self.assertEqual(result["verdict"], "PASS", result.get("error", ""))
        for name, ok in result["checks"].items():
            with self.subTest(check=name):
                self.assertTrue(ok)
        self.assertTrue(result["owned_temp_dir"])
        self.assertIn("not a real agent ack", result["note"].lower())

    def test_replay_into_explicit_root_is_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "replay"
            result = ad.run(root)
            self.assertEqual(result["verdict"], "PASS")
            self.assertFalse(result["owned_temp_dir"])
            self.assertEqual(result["isolated_root"], str(root))

    def test_cli_command_is_registered(self):
        from agent_evolution_protocol.cli import build_parser
        parser = build_parser()
        self.assertIn("coord-autonomous-drill",
                      parser._subparsers._group_actions[0].choices)


if __name__ == "__main__":
    unittest.main()
