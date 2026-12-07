"""Resident elevated executor: elevation as a property, not a per-dispatch ritual.

The problem this exists to remove
---------------------------------
AEP needed a UAC click for every elevated dispatch.  That is not a nuisance, it
is a P0 defect: an unattended long-running task that stops whenever a human is
not sitting in front of the machine is not unattended.  The click was never the
requirement -- the requirement is "the executor's integrity level must be at
least the target's", and that can be satisfied once, at install time, by a
resident process.

Why a scheduled task and not a Windows service
----------------------------------------------
UI Automation can only drive windows in the interactive session.  A service runs
in session 0 and cannot see the user's desktop, so it would be elevated and
useless.  A task with ``RunLevel Highest`` + ``LogonType Interactive`` runs with
a full token *inside* the user's session, which is exactly what is needed.

What it is allowed to do
------------------------
Deliberately narrow, because a standing elevated loop is a standing capability:

* it never creates orders -- it only consumes ones a human or a coordinator
  already deposited;
* it only touches targets declared in ``coordination/elevated_targets.json``,
  so adding a target is a reviewable file change, not a code change;
* it applies the same gates the per-order worker applies (``DEPOSITED``, not
  expired, ``allow_launch`` false, no receipt yet), so a refusal still comes
  from the audited worker and still lands in a receipt;
* it dispatches at most one order per tick and writes a line either way.

Nothing here weakens a boundary; it moves *when* the boundary is crossed from
"every dispatch" to "once, with a UAC the human actually sees".
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import time

__all__ = ["is_elevated", "load_targets", "eligible_orders", "run_once", "main"]

SCHEMA = "aep-elevated-executor-tick-v1"
TARGETS_FILE = "elevated_targets.json"


def is_elevated() -> bool:
    """True when this process holds an elevated token.

    ``IsUserAnAdmin`` answers the question that matters here -- "can this
    process drive a higher-integrity window" -- without importing pywin32, which
    would make the executor depend on the capability layer it is meant to run
    before.
    """
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # pragma: no cover - a broken shell32 is not elevated
        return False


def _parse_iso(text: str) -> datetime | None:
    """Parse an order timestamp; ``fromisoformat`` rejects ``Z`` before 3.11."""
    if not text:
        return None
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def load_targets(coord_root: Path, repo: Path | None = None) -> list[str]:
    """Targets the resident executor may drive, from a reviewable file.

    Two locations, operator first: ``<coord_root>/elevated_targets.json`` is a
    local override and is gitignored, so a machine can widen or narrow the set
    without a commit; ``<repo>/runtime/elevated_targets.json`` is the shipped
    default so a fresh clone is not silently inert.  An absent or corrupt file
    means *nobody*, not everybody: a standing elevated loop must fail closed.
    """
    candidates = [Path(coord_root) / TARGETS_FILE]
    if repo is not None:
        candidates.append(Path(repo) / "runtime" / TARGETS_FILE)
    for path in candidates:
        if not path.is_file():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        targets = record.get("targets") if isinstance(record, dict) else record
        if not isinstance(targets, list):
            return []
        return [str(item).strip() for item in targets if str(item).strip()]
    return []


def eligible_orders(coord_root: Path, targets: list[str], *, now: datetime | None = None) -> list[dict]:
    """Orders this executor may dispatch right now, oldest first."""
    if not targets:
        return []
    moment = now or datetime.now(timezone.utc)
    inbox = Path(coord_root) / "commander" / "inbox"
    receipts = Path(coord_root) / "commander" / "receipts" / "elevated"
    allowed = {name.lower() for name in targets}
    found: list[dict] = []
    try:
        entries = sorted(inbox.glob("*.json"))
    except OSError:
        return []
    for path in entries:
        try:
            order = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if str(order.get("state", "")) != "DEPOSITED":
            continue
        if str(order.get("target", "")).lower() not in allowed:
            continue
        if order.get("allow_launch") is True:
            continue
        expires = _parse_iso(str(order.get("expires_at", "")))
        if expires is not None and expires <= moment:
            continue
        order_id = str(order.get("id", ""))
        if not order_id:
            continue
        # A receipt is the executor's own "already handled" marker, and the
        # worker refuses to overwrite one, so mirror that here instead of
        # spawning a process that is certain to fail.
        if (receipts / f"{order_id}.json").is_file():
            continue
        found.append({"path": str(path), "order": order})
    return found


def _log(coord_root: Path, text: str) -> None:
    log = Path(coord_root) / "runtime" / "aep-elevated-executor.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.is_file() and log.stat().st_size > 5 * 1024 * 1024:
            os.replace(log, log.with_name(log.name + ".1"))
        with log.open("a", encoding="utf-8", errors="replace", buffering=1) as handle:
            handle.write(f"{datetime.now().astimezone().isoformat()} {text}\n")
    except OSError:
        pass


def run_once(coord_root: Path, repo: Path, python: str, *, dry_run: bool = False) -> dict:
    """Dispatch at most one eligible order; return a machine-readable tick."""
    targets = load_targets(coord_root, repo)
    orders = eligible_orders(coord_root, targets)
    tick = {
        "schema": SCHEMA,
        "at": datetime.now(timezone.utc).isoformat(),
        "coord_root": str(coord_root),
        "targets": targets,
        "elevated": is_elevated(),
        "eligible": len(orders),
        "dispatched": None,
        "skipped_reason": "",
    }
    if not targets:
        tick["skipped_reason"] = "NO_DECLARED_TARGETS"
        return tick
    if not orders:
        tick["skipped_reason"] = "NOTHING_ELIGIBLE"
        return tick
    order = orders[0]["order"]
    order_id = str(order["id"])
    event_id = str(order["event_id"])
    receipt = Path(coord_root) / "commander" / "receipts" / "elevated" / f"{order_id}.json"
    worker = Path(repo) / "scripts" / "run-elevated-desktop-order.ps1"
    command = [
        "pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(worker),
        "-OrderId", order_id, "-EventId", event_id,
        "-ReceiptPath", str(receipt), "-CoordRoot", str(coord_root),
        "-Python", python, "-Apply",
    ]
    tick["dispatched"] = {"order_id": order_id, "event_id": event_id, "target": order.get("target")}
    if dry_run:
        tick["skipped_reason"] = "DRY_RUN"
        return tick
    try:
        completed = subprocess.run(command, cwd=str(repo), capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=300)
        tick["worker_exit"] = completed.returncode
        _log(coord_root, f"dispatch order={order_id} target={order.get('target')} exit={completed.returncode}")
        if completed.returncode != 0:
            tail = (completed.stdout + completed.stderr).strip().splitlines()[-6:]
            _log(coord_root, "worker output: " + " | ".join(tail))
    except (OSError, subprocess.SubprocessError) as exc:
        tick["worker_exit"] = -1
        tick["skipped_reason"] = f"WORKER_FAILED: {exc}"
        _log(coord_root, f"dispatch order={order_id} failed: {exc}")
    return tick


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aep-elevated-executor",
        description="Resident elevated dispatcher for the AEP order ledger.")
    parser.add_argument("--coord-root", type=Path, required=True)
    parser.add_argument("--repo", type=Path, default=None)
    parser.add_argument("--python", default="")
    parser.add_argument("--interval-seconds", type=float, default=30.0)
    parser.add_argument("--max-ticks", type=int, default=0, help="0 means run until stopped")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parents[1]
    python = args.python or sys.executable
    coord_root = Path(args.coord_root).resolve()

    if not is_elevated():
        # Refusing loudly is the point: a non-elevated "executor" would look
        # healthy in the task list and silently fail every dispatch, which is a
        # worse outcome than not running at all.
        print(json.dumps({"schema": SCHEMA, "status": "REFUSED",
                          "reason": "NOT_ELEVATED: register the task with RunLevel Highest"},
                         ensure_ascii=False))
        return 2

    _log(coord_root, f"=== executor start interval={args.interval_seconds}s dry_run={args.dry_run} "
                     f"python={python} repo={repo} ===")
    ticks = 0
    while True:
        tick = run_once(coord_root, repo, python, dry_run=args.dry_run)
        print(json.dumps(tick, ensure_ascii=False), flush=True)
        ticks += 1
        if args.once or (args.max_ticks and ticks >= args.max_ticks):
            return 0
        time.sleep(max(1.0, args.interval_seconds))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
