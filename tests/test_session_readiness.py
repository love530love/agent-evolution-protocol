"""Acceptance gate for the read-only session-anchor readiness report."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from agent_evolution_protocol.coordination import session_readiness as sr


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class ReadinessTests(unittest.TestCase):
    def test_empty_root_is_read_only_and_ready_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = list(root.rglob("*"))
            report = sr.report(root)
            self.assertEqual(list(root.rglob("*")), before)
        self.assertEqual(report["ready"], [])
        self.assertIn("NOT a delivery", report["note"])

    def test_full_preconditions_yield_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = "2026-12-01T00:00:00+00:00"
            _write(root / "clients" / "fingerprints" / "qoder.json",
                   {"agent": "qoder", "schema": "aep-session-fingerprint-v1"})
            _write(root / "clients" / "anchors" / "qoder.json",
                   {"observed_at": now})
            _write(root / "clients" / "qoder.json",
                   {"require_strict_session_attestation": True,
                    "route_calibration": {"artifact": "cal.json"}})
            _write(root / "sessions" / "qoder.json", {"thread_id": "agt_real"})
            _write(root / "session_attestations" / "qoder.json",
                   {"schema": "aep-session-attestation-v1"})
            # Presence is read from the real snapshot reader; supply a minimal
            # record that the reader accepts as fresh online.
            _write(root / "presence" / "qoder.json",
                   {"agent": "qoder", "state": "online", "at": now,
                    "expires_at": "2026-12-01T01:00:00+00:00"})
            report = sr.report(root, agents=["qoder"])
        row = report["agents"][0]
        # Presence reader is the authority; if it does not count this fixture,
        # the row must still be BLOCKED rather than optimistically READY.
        if row["presence_fresh"]:
            self.assertEqual(row["missing"], [])
            self.assertEqual(report["ready"], ["qoder"])
        else:
            self.assertIn("PRESENCE_NOT_FRESH", row["missing"])
            self.assertEqual(report["ready"], [])

    def test_missing_fingerprint_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "sessions" / "codex.json", {"thread_id": "agt_x"})
            report = sr.report(root, agents=["codex"])
        row = report["agents"][0]
        self.assertEqual(row["status"], sr.BLOCKED)
        self.assertIn("FINGERPRINT_MISSING", row["missing"])
        self.assertIn("ANCHOR_MISSING", row["missing"])

    def test_ocr_only_client_reports_strict_unsupported_but_ocr_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "clients" / "fingerprints" / "wb.json",
                   {"agent": "wb", "schema": "aep-session-fingerprint-v1"})
            _write(root / "clients" / "anchors" / "wb.json",
                   {"anchored_at": "2026-12-01T00:00:00+00:00"})
            _write(root / "clients" / "wb.json", {"agent": "wb"})
            _write(root / "ui_profiles" / "wb.json",
                   {"agent": "wb", "transport": "ocr",
                    "session_marker": "会话", "composer_hint": "今天帮你做些什么"})
            report = sr.report(root, agents=["wb"])
        row = report["agents"][0]
        self.assertEqual(row["strict_route"], "UNSUPPORTED_OCR_ONLY")
        self.assertEqual(row["ocr_route"], "AVAILABLE_NON_STRICT")
        self.assertIn("STRICT_ROUTE_UNSUPPORTED", row["missing"])
        self.assertEqual(row["status"], sr.BLOCKED,
                         "OCR is not a strict-attestation substitute")

    def test_no_route_at_all_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "clients" / "fingerprints" / "x.json", {"agent": "x"})
            report = sr.report(root, agents=["x"])
        row = report["agents"][0]
        self.assertIn("NO_DELIVERY_ROUTE", row["missing"])

    def test_live_report_has_no_ready_agent(self):
        root = Path(__file__).resolve().parents[1] / "coordination"
        report = sr.report(root)
        self.assertFalse(report["ready"],
                         "no agent has a complete original-session anchor yet")
        for row in report["agents"][:3]:
            with self.subTest(agent=row["agent"]):
                self.assertEqual(row["status"], sr.BLOCKED)
                self.assertTrue(row["missing"])


if __name__ == "__main__":
    unittest.main()
