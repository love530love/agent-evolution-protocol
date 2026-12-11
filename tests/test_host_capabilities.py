"""A capability matrix that separates "found" from "works", and a parser that fails loudly.

Two directions are pinned here.  ``available`` means the tool is on the host;
``exercised`` means it answered once.  Collapsing them would write off a working
tool or, worse, trust one that hangs.  And the geometry parser must never return
zeros for a format it did not understand -- a caller scaling coordinates by a
silent zero lands nowhere.
"""

import unittest
from unittest import mock

from agent_evolution_protocol.coordination import host_capabilities as hc


SAMPLE = """
=== Monitors (1 total) ===

Monitor 1:
  Monitor: XXX2757
  Monitor Instance: 4&26401a7e&12&UID32823
  Monitor Number: 1
  Serial Number: 0
  Virtual Desktop: {605E9B12-E635-4A05-BAB5-5FF6A647812A}
  DPI: 144
  Resolution: 2560x1440
  Work Area: 2560x1392
  Position: (0, 0)
  Selected: True
"""

TWO = SAMPLE + """
Monitor 2:
  Monitor: DELL1234
  DPI: 96
  Resolution: 1920x1080
  Work Area: 1920x1040
  Position: (2560, 0)
"""


class ParseTests(unittest.TestCase):
    def test_a_block_becomes_fields(self):
        monitors = hc.parse_monitors(SAMPLE)
        self.assertEqual(len(monitors), 1)
        self.assertEqual(monitors[0]["Monitor"], "XXX2757")
        self.assertEqual(monitors[0]["Resolution"], "2560x1440")
        self.assertEqual(monitors[0]["label"], "Monitor 1")

    def test_a_monitor_field_is_not_mistaken_for_a_new_block(self):
        monitors = hc.parse_monitors(SAMPLE)
        self.assertEqual(len(monitors), 1, "the 'Monitor: XXX2757' line opened a block")

    def test_two_monitors_stay_apart(self):
        monitors = hc.parse_monitors(TWO)
        self.assertEqual([item["Monitor"] for item in monitors], ["XXX2757", "DELL1234"])

    def test_an_empty_document_yields_nothing(self):
        self.assertEqual(hc.parse_monitors(""), [])

    def test_size_and_point_parsing(self):
        self.assertEqual(hc._size("2560x1440"), (2560, 1440))
        self.assertIsNone(hc._size("garbage"))
        self.assertEqual(hc._point("(0, 0)"), (0, 0))
        self.assertEqual(hc._point("(2560, -100)"), (2560, -100))
        self.assertIsNone(hc._point("nowhere"))


class MonitorsTests(unittest.TestCase):
    def _run(self, text, *, ok=True):
        exe = mock.MagicMock()
        exe.__str__ = lambda self: "fancyzones"
        return mock.patch.object(hc, "_tool", lambda name: "exe"), \
            mock.patch.object(hc, "_run", lambda argv, **kw: {
                "ok": ok, "returncode": 0 if ok else 1, "stdout": text,
                "stderr": "", "elapsed_ms": 1})

    def test_geometry_comes_back_as_numbers(self):
        tool, run = self._run(SAMPLE)
        with tool, run:
            result = hc.monitors()
        self.assertTrue(result["available"])
        monitor = result["monitors"][0]
        self.assertEqual(monitor["resolution"], [2560, 1440])
        self.assertEqual(monitor["work_area"], [2560, 1392])
        self.assertEqual(monitor["dpi"], 144)
        self.assertEqual(monitor["scale"], 1.5)
        self.assertTrue(monitor["complete"])
        self.assertTrue(result["complete"])

    def test_an_unknown_format_is_a_refusal_not_a_zero(self):
        tool, run = self._run("something else entirely")
        with tool, run:
            result = hc.monitors()
        self.assertFalse(result["available"])
        self.assertEqual(result["why_not"], "UNPARSED_FORMAT")
        self.assertEqual(result["monitors"], [])

    def test_a_missing_field_makes_the_row_incomplete(self):
        broken = SAMPLE.replace("  Work Area: 2560x1392\n", "")
        tool, run = self._run(broken)
        with tool, run:
            result = hc.monitors()
        self.assertFalse(result["complete"])
        self.assertFalse(result["monitors"][0]["complete"])
        self.assertIsNone(result["monitors"][0]["work_area"])

    def test_a_missing_tool_is_named(self):
        with mock.patch.object(hc, "_tool", lambda name: None):
            result = hc.monitors()
        self.assertFalse(result["available"])
        self.assertEqual(result["why_not"], "FANCYZONES_CLI_NOT_FOUND")


class MatrixTests(unittest.TestCase):
    def test_every_row_carries_the_three_fields_that_matter(self):
        result = hc.matrix()
        for row in result["capabilities"]:
            self.assertIn(row["available"], (True, False, None))
            self.assertIn(row["method"], ("path", "run", "error"))
            self.assertIn(row["tier"], hc.TIERS)

    def test_rows_are_ordered_strongest_tier_first(self):
        ranks = [hc.TIER_RANK[row["tier"]] for row in hc.matrix()["capabilities"]]
        self.assertEqual(ranks, sorted(ranks))

    def test_a_probe_that_raises_is_an_error_not_an_absence(self):
        def boom():
            raise RuntimeError("probe exploded")

        with mock.patch.object(hc, "CAPABILITIES",
                               (hc.Capability("boom", hc.PROTOCOL, "nothing", boom),)):
            result = hc.matrix()
        self.assertEqual(result["errors"], ["boom"])
        self.assertIsNone(result["capabilities"][0]["available"])
        self.assertNotIn("boom", result["missing"])

    def test_found_is_not_the_same_as_exercised(self):
        with mock.patch.object(hc, "CAPABILITIES", (
                hc.Capability("found-only", hc.PROTOCOL, "x",
                              lambda: {"available": True, "method": "path",
                                       "exercised": False, "why_not": "", "evidence": {}}),)):
            result = hc.matrix()
        self.assertEqual(result["available"], ["found-only"])
        self.assertEqual(result["exercised"], [])
        self.assertEqual(result["unexercised"], ["found-only"])

    def test_the_real_matrix_on_this_host_is_readable(self):
        """Not a portability test: a smoke test that the real probes return rows."""
        result = hc.matrix()
        self.assertTrue(result["capabilities"])
        self.assertEqual(result["errors"], [], result["errors"])
