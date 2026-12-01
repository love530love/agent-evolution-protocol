"""Read-only session-anchor readiness report for every roster agent.

The autonomous coordinator needs to know *why* a seat cannot be used, not just
that presence is stale.  This module answers the narrow, evidence-backed
question: **can this agent be dispatched to a unique original session right
now?**  It never focuses, types, clicks, sends, or writes.

It aggregates facts that already exist in the workspace:

* a registered original-session fingerprint (``clients/fingerprints/<agent>.json``);
* a stored anchor (``clients/anchors/<agent>.json``) and whether it is stale;
* a UI profile that opts into strict attestation and references a calibration;
* a persisted session binding (``sessions/<agent>.json``) with a real thread id;
* an expiring presence record that is still fresh.

``READY`` means *these static preconditions* are all met.  It is deliberately
NOT a delivery or ACK claim: a live UIA3 tree, unique markers, a shared lease,
message visibility and a same-event agent ACK are still required at send time.
A missing source is reported as missing, never inferred as present.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

from . import presence, session_attestation

SCHEMA = "aep-session-readiness-v1"
READY = "READY"
BLOCKED = "BLOCKED"
ERRORS = (OSError, ValueError, KeyError, TypeError)
DEFAULT_FRESH_HOURS = 2.0


def _read(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _fresh(value: Any, *, hours: float, now: datetime) -> bool:
    parsed = _parse(value)
    return parsed is not None and now - parsed <= timedelta(hours=hours)


def _profile(root: Path, agent: str) -> dict | None:
    return _read(root / "clients" / f"{agent}.json")


def report(root, *, agents=None, now: datetime | None = None,
           fresh_hours: float = DEFAULT_FRESH_HOURS) -> dict:
    """Return one readiness row per agent.  Purely read-only."""
    root = Path(root)
    now = now or datetime.now(timezone.utc)
    inventory: dict[str, dict[str, Any]] = {}

    for path in sorted((root / "clients" / "fingerprints").glob("*.json")):
        row = _read(path)
        if row and row.get("agent"):
            inventory[str(row["agent"])] = {}
    for path in sorted((root / "clients" / "anchors").glob("*.json")):
        agent = path.stem
        inventory.setdefault(agent, {})
        inventory[agent]["anchor"] = _read(path)
    for path in sorted((root / "sessions").glob("*.json")):
        agent = path.stem
        inventory.setdefault(agent, {})
        inventory[agent]["session"] = _read(path)
    for path in sorted((root / "clients").glob("*.json")):
        agent = path.stem
        if agent in {"fingerprints", "anchors"}:
            continue
        inventory.setdefault(agent, {})
        inventory[agent]["profile"] = _read(path)

    try:
        signals = presence.snapshot(root)
    except ERRORS:
        signals = {"agents": []}
    fresh_agents = {row.get("agent") for row in signals.get("agents") or []
                    if row.get("state") == "online"}

    rows = []
    for agent in sorted(inventory):
        if agents and agent not in agents:
            continue
        data = inventory[agent]
        missing: list[str] = []

        fingerprint = _read(root / "clients" / "fingerprints" / f"{agent}.json")
        if not fingerprint:
            missing.append("FINGERPRINT_MISSING")

        anchor = data.get("anchor")
        if not anchor:
            missing.append("ANCHOR_MISSING")
        elif anchor.get("stale") is True or not _fresh(
                anchor.get("observed_at") or anchor.get("anchored_at")
                or anchor.get("at"),
                hours=fresh_hours, now=now):
            missing.append("ANCHOR_STALE")

        profile = data.get("profile") or {}
        ui = _read(root / "ui_profiles" / f"{agent}.json") or {}
        strict = profile.get("require_strict_session_attestation") is True
        reference = profile.get("route_calibration")
        transport = str(ui.get("transport") or "").strip().lower()

        # A strict route needs a UIA3-capable profile plus a calibration
        # artifact.  An OCR-only client cannot satisfy it by definition: the
        # project explicitly refuses OCR as a strict-attestation substitute.
        if strict and reference:
            strict_route = "CONFIGURED"
        elif transport in {"ocr", "ocr-paste"}:
            strict_route = "UNSUPPORTED_OCR_ONLY"
            missing.append("STRICT_ROUTE_UNSUPPORTED")
        else:
            strict_route = "NOT_CONFIGURED"
            missing.append("STRICT_ATTESTATION_DISABLED")

        if not reference and strict_route != "UNSUPPORTED_OCR_ONLY":
            missing.append("ROUTE_CALIBRATION_MISSING")

        # The OCR fallback is a real delivery route, but never an ACK or
        # completion proof.  Report it separately so a caller can choose it
        # knowingly instead of mistaking it for the strict route.
        ocr_ready = bool(
            transport in {"ocr", "ocr-paste"}
            and str(ui.get("session_marker") or "").strip()
            and (ui.get("composer_hint") or ui.get("composer_hints")))
        ocr_route = "AVAILABLE_NON_STRICT" if ocr_ready else "UNAVAILABLE"
        if strict_route != "CONFIGURED" and not ocr_ready:
            missing.append("NO_DELIVERY_ROUTE")

        session = data.get("session") or {}
        if not str(session.get("thread_id") or "").strip():
            missing.append("SESSION_NOT_BOUND")

        if agent not in fresh_agents:
            missing.append("PRESENCE_NOT_FRESH")

        attestation_path = session_attestation.directory(root) / f"{agent}.json"
        attestation = _read(attestation_path)
        if not attestation:
            missing.append("ATTESTATION_MISSING")

        rows.append({"agent": agent,
                     "status": READY if not missing else BLOCKED,
                     "missing": missing,
                     "strict_attestation": strict,
                     "strict_route": strict_route,
                     "ocr_route": ocr_route,
                     "has_fingerprint": fingerprint is not None,
                     "session_bound": bool(str(session.get("thread_id") or "").strip()),
                     "presence_fresh": agent in fresh_agents})

    return {"schema": SCHEMA,
            "at": now.astimezone(timezone.utc).isoformat(),
            "agents": rows,
            "ready": [row["agent"] for row in rows if row["status"] == READY],
            "note": ("Static preconditions only. READY is NOT a delivery, message-visible, "
                     "ACK, or result claim; a live UIA3 tree, unique markers and a same-event "
                     "agent ACK are still required at send time.")}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read-only session-anchor readiness report")
    parser.add_argument("--coord-root", type=Path, default=Path(".") / "coordination")
    parser.add_argument("--agent", action="append", default=None)
    parser.add_argument("--fresh-hours", type=float, default=DEFAULT_FRESH_HOURS)
    args = parser.parse_args(argv)
    print(json.dumps(report(args.coord_root, agents=args.agent,
                            fresh_hours=args.fresh_hours),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
