"""Fault-injection drill: the autonomous coordinator duty loop.

Exercises the *real* ``autonomous_coordinator`` decision layer in an isolated
coordination root.  It never touches the live ``coordination/`` directory,
never sends a desktop message, and never fabricates an ACK.  The dispatcher is
replaced by a deterministic in-memory ledger so the drill can assert its call
count; no CLI subprocess, model, timer, or desktop driver is involved.

Hard properties asserted by ``run()``:

  1. Empty evidence -> HOLD, no dispatch, zero writes.
  2. Stale-only presence -> HOLD (stale seats are retained, not "offline").
  3. Fresh presence + one DEPOSITED order -> READY, dry-run still does not send.
  4. ``apply`` calls the single dispatch path exactly once.
  5. A dispatch failure is recorded, never retried in the same pass.
  6. Loop COMPLETE requires recomputed ``closure.all_closed``; a successful
     write alone stays NOT_COMPLETE.
  7. The module never mints an ACK or VERIFIED value itself.

The result is a replayable state-machine drill, NOT a real cross-vendor agent
having accepted work and NOT a desktop delivery.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
from unittest import mock

from . import autonomous_coordinator as ac

SCHEMA = "aep-autonomous-drill-v1"
_DRILL = "fault-injection-drill"


def _snapshot(*, online=0, stale=0, deposited=0, closure=None, unavailable=None):
    by_state = {"DEPOSITED": deposited} if deposited else {}
    return {"schema": ac.SCHEMA, "at": "2026-12-01T00:00:00+00:00",
            "stage": "sense",
            "presence": {"online": online, "stale": stale, "offline": 0},
            "orders": {"by_state": by_state, "total": sum(by_state.values())},
            "unattended_counts": {}, "next_due_at": "", "loop_verdicts": [],
            "closure": closure, "unavailable": unavailable or {}}


def _dispatch_ledger(calls: list, *, fail: bool = False):
    def fake(*args, **kwargs):
        calls.append({"args": args, "kwargs": dict(kwargs)})
        if fail:
            raise RuntimeError(f"{_DRILL}: dispatch halted after possible input")
        return {"dispatch_path": "commander_tick", "writes_performed": 1,
                "stages": [{"stage": "dispatch", "status": "ok"}]}
    return fake


def run(root: Path | None = None) -> dict:
    """Run the drill against the real decision layer in an isolated root."""
    owned = root is None
    coord = Path(root) if root is not None else Path(
        tempfile.mkdtemp(prefix="aep-autonomous-drill-"))
    checks: dict[str, bool] = {}
    observations: dict[str, dict] = {}
    try:
        # 1. Empty evidence: judge holds, no dispatch, no writes.
        calls: list = []
        with mock.patch.object(ac, "sense", return_value=_snapshot()), \
             mock.patch.object(ac.coordinator_tick, "tick",
                               side_effect=_dispatch_ledger(calls)):
            empty = ac.cycle(coord)
        checks["empty_holds"] = empty["judge"]["status"] == "HOLD"
        checks["empty_no_dispatch"] = len(calls) == 0
        checks["empty_no_writes"] = empty["loop"]["writes_performed"] == 0
        observations["empty"] = {"judge": empty["judge"]["status"],
                                 "blockers": empty["judge"]["blockers"]}

        # 2. Stale-only presence: retained seats still block dispatch.
        calls = []
        with mock.patch.object(ac, "sense", return_value=_snapshot(stale=7, deposited=1)), \
             mock.patch.object(ac.coordinator_tick, "tick",
                               side_effect=_dispatch_ledger(calls)):
            stale = ac.cycle(coord, apply=True)
        checks["stale_blocks_dispatch"] = stale["decide"]["action"] == "hold"
        checks["stale_seats_retained"] = (
            stale["judge"]["progress"]["stale_seats_retained"] == 7)
        checks["stale_never_called_offline"] = "OFFLINE" not in " ".join(
            stale["judge"]["blockers"])
        observations["stale"] = {"judge": stale["judge"]["status"],
                                 "blockers": stale["judge"]["blockers"]}

        # 3. Ready evidence but no --apply: report only.
        ready = _snapshot(online=1, deposited=1)
        calls = []
        with mock.patch.object(ac, "sense", return_value=ready), \
             mock.patch.object(ac.coordinator_tick, "tick",
                               side_effect=_dispatch_ledger(calls)):
            dry = ac.cycle(coord)
        checks["ready_is_ready"] = dry["judge"]["status"] == "READY"
        checks["dry_run_reports_only"] = dry["decide"]["action"] == "report_only"
        checks["dry_run_no_dispatch"] = len(calls) == 0
        observations["ready_dry"] = {"decide": dry["decide"]["action"]}

        # 4. apply: exactly one dispatch call, with apply=True forwarded.
        calls = []
        with mock.patch.object(ac, "sense", return_value=ready), \
             mock.patch.object(ac.coordinator_tick, "tick",
                               side_effect=_dispatch_ledger(calls)):
            applied = ac.cycle(coord, apply=True)
        checks["apply_dispatches_once"] = len(calls) == 1
        checks["apply_flag_forwarded"] = bool(calls[0]["kwargs"].get("apply")) if calls else False
        checks["apply_reports_path"] = applied["act"]["dispatch_path"] == "commander_tick"
        checks["write_without_closure_not_complete"] = (
            applied["loop"]["verdict"] == "NOT_COMPLETE")
        observations["apply"] = {"act": applied["act"]["status"],
                                 "loop": applied["loop"]["verdict"]}

        # 5. Failed dispatch: recorded, never retried in the same pass.
        calls = []
        with mock.patch.object(ac, "sense", return_value=ready), \
             mock.patch.object(ac.coordinator_tick, "tick",
                               side_effect=_dispatch_ledger(calls, fail=True)):
            failed = ac.cycle(coord, apply=True)
        checks["failed_dispatch_recorded"] = failed["act"]["status"] == "failed"
        checks["failed_dispatch_not_retried"] = len(calls) == 1
        checks["failed_no_replay_reason"] = (
            failed["loop"]["reason"] == "DISPATCH_FAILED_NO_RETRY")
        observations["failure"] = {"act": failed["act"]["status"],
                                   "reason": failed["loop"]["reason"]}

        # 6. Completion requires recomputed closure, not just a write.
        closed = _snapshot(online=1, deposited=1,
                           closure={"all_closed": True, "layers_closed": []})
        calls = []
        with mock.patch.object(ac, "sense", side_effect=[ready, closed]), \
             mock.patch.object(ac.coordinator_tick, "tick",
                               side_effect=_dispatch_ledger(calls)):
            complete = ac.cycle(coord, apply=True)
        checks["closure_completes_loop"] = complete["loop"]["verdict"] == "COMPLETE"

        # 7. No ACK/VERIFIED minted: an apply pass writes no file itself.
        scratch = Path(tempfile.mkdtemp(prefix="aep-autonomous-drill-nowrite-"))
        with mock.patch.object(ac, "sense", return_value=ready), \
             mock.patch.object(ac.coordinator_tick, "tick",
                               side_effect=_dispatch_ledger([])):
            ac.cycle(scratch, apply=True)
        checks["no_self_written_files"] = list(scratch.rglob("*")) == []

        passed = all(checks.values())
        return {
            "schema": SCHEMA, "verdict": "PASS" if passed else "FAIL",
            "isolated_root": str(coord), "owned_temp_dir": owned,
            "checks": checks, "observations": observations,
            "note": ("Simulated fault injection with the real autonomous coordinator "
                     "decision layer. Not a real agent ACK, not a desktop delivery, not "
                     "proof that any client accepted work. Dispatch was replaced by a "
                     "deterministic ledger to assert the call count."),
        }
    except Exception as exc:  # a drill failure is a result, not a crash
        return {"schema": SCHEMA, "verdict": "FAIL", "isolated_root": str(coord),
                "owned_temp_dir": owned, "checks": checks,
                "error": f"{type(exc).__name__}: {exc}",
                "note": "Drill aborted; isolated root retained for post-mortem."}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Autonomous coordinator fault-injection drill")
    parser.add_argument("--coord-root", type=Path, default=None,
                        help="replay into a specific isolated root instead of a temp dir")
    args = parser.parse_args(argv)
    result = run(args.coord_root)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
