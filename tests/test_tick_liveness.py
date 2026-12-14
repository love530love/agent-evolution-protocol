"""A tick in progress is liveness, not a hang.

Reported symptom (2026-12-14): the resident loop kept restarting, kept opening
window reads, and never got past its first tick.

Cause: the loop only stamped its heartbeat when a tick *finished*.  A tick that
perceives every client costs about as much as the loop interval itself, so the
gap between heartbeats was ``interval + duration`` -- measured at 120 s on a
60 s loop -- while the guardian's staleness window is 90 s.  Every healthy child
was therefore judged hung and terminated after one tick, and each restart opened
a fresh burst of client windows.

The fix is a heartbeat at the top of each tick, so the gap is
``max(interval, duration)``.  That makes the watchdog stricter, not looser: a
tick that genuinely hangs still trips staleness 90 s after it began.

The stamp reuses the pre-existing ``STARTED`` status rather than inventing
``TICK_STARTED``, and these tests say why: a guardian running older code treats
any status outside its whitelist as ``HEARTBEAT_FAILED`` and terminates the
child, so a clearer name would be a landmine on every host that upgrades the
supervisor before the guardian.  ``tick`` distinguishes the two records.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from agent_evolution_protocol.coordination import (
    resident_guardian,
    resident_status,
    supervisor,
)


class _Child:
    """The guardian only needs a PID to prove the heartbeat is this child's."""

    pid = 4321


def _heartbeat_path(root: Path) -> Path:
    return Path(root) / "runtime" / "aep-supervisor.heartbeat.json"


def _write_heartbeat(root: Path, **fields) -> None:
    path = _heartbeat_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": "aep-supervisor-heartbeat-v1", "pid": _Child.pid, **fields}
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_the_loop_reports_before_it_works(tmp_path):
    """The heartbeat on disk must be fresh while the tick body is still running."""
    output = StringIO()
    seen = []

    def fake_tick(root, *, perceive_first=True):
        seen.append(json.loads(_heartbeat_path(root).read_text(encoding="utf-8")))
        return {"at": "2026-12-14T00:00:00+00:00", "dispatched": [],
                "perceived": {"skipped": True}}

    with patch.object(supervisor.commander, "tick", side_effect=fake_tick), \
         patch.object(supervisor.time, "sleep"):
        assert supervisor.watch(tmp_path, interval_seconds=60, max_ticks=2,
                                stream=output) == 0

    # Two ticks, two stamps, each written before the tick body ran.
    assert [row["tick"] for row in seen] == [1, 2]
    assert {row["status"] for row in seen} == {"STARTED"}


def test_the_stamp_carries_the_fields_the_status_plane_reads(tmp_path):
    """A tick-start record must not look like a degraded host.

    ``resident_status`` derives ``desktop_mode`` from the heartbeat's ``mode``
    and ``dispatch_enabled`` and reports ``UNVERIFIED`` when they disagree.  A
    liveness stamp that omitted them would flap the control plane to HOLD for
    the whole duration of every tick.
    """
    output = StringIO()
    captured = {}

    def fake_tick(root, *, perceive_first=True):
        row = json.loads(_heartbeat_path(root).read_text(encoding="utf-8"))
        now = datetime.now(timezone.utc)
        captured["plane"] = resident_status._plane(
            "desktop", row, now=now, max_age_seconds=90.0)
        return {"at": now.isoformat(), "dispatched": [], "perceived": {"skipped": True}}

    with patch.object(supervisor.commander, "tick", side_effect=fake_tick), \
         patch.object(supervisor.time, "sleep"):
        supervisor.watch(tmp_path, interval_seconds=60, max_ticks=1, stream=output)

    assert captured["plane"]["heartbeat_fresh"] is True
    assert captured["plane"]["heartbeat"]["mode"] == "dispatch"
    assert captured["plane"]["heartbeat"]["dispatch_enabled"] is True


def test_a_running_guardian_accepts_the_stamp(tmp_path):
    """The stamp must be a status every deployed guardian already trusts."""
    now = datetime.now(timezone.utc)
    _write_heartbeat(tmp_path, status="STARTED", tick=3, at=now.isoformat())
    assert resident_guardian._read_child_heartbeat(
        tmp_path, child=_Child(), now=now, stale_after_seconds=90.0,
        startup_deadline=now) == ("HEALTHY", "")


def test_the_guardian_still_calls_a_genuinely_stuck_tick_unhealthy(tmp_path):
    # The stamp must not become a way to hide a hang: a tick that began 120 s
    # ago is exactly what the staleness window exists to catch.
    now = datetime.now(timezone.utc)
    _write_heartbeat(tmp_path, status="STARTED", tick=9,
                     at=(now - timedelta(seconds=120)).isoformat())
    assert resident_guardian._read_child_heartbeat(
        tmp_path, child=_Child(), now=now, stale_after_seconds=90.0,
        startup_deadline=now) == ("UNHEALTHY", "HEARTBEAT_STALE")


def test_the_log_shows_one_start_stamp_per_tick(tmp_path):
    output = StringIO()
    with patch.object(supervisor.commander, "tick", return_value={
            "at": "2026-12-14T00:00:00+00:00", "dispatched": [],
            "perceived": {"skipped": True}}), \
            patch.object(supervisor.time, "sleep"):
        supervisor.watch(tmp_path, interval_seconds=60, max_ticks=2, stream=output)
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [row["status"] for row in rows] == [
        "STARTED",            # process start, tick 0
        "STARTED", "TICK_COMPLETED",
        "STARTED", "TICK_COMPLETED",
    ]
    assert [row.get("tick") for row in rows] == [0, 1, 1, 2, 2]
