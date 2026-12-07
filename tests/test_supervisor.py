from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_evolution_protocol.coordination import supervisor, unattended_queue


def test_watch_owns_one_python_tick_loop_and_writes_a_heartbeat():
    with TemporaryDirectory() as folder:
        output = StringIO()
        with patch.object(supervisor.commander, "tick", return_value={
            "at": "2026-11-14T12:00:00+00:00", "dispatched": [{"order": "x"}],
            "perceived": {"skipped": True},
        }) as tick, patch.object(supervisor.time, "sleep"):
            result = supervisor.watch(Path(folder), interval_seconds=15, max_ticks=2,
                                      perceive_first=False, stream=output)
        assert result == 0
        assert tick.call_count == 2
        assert all(call.kwargs == {"perceive_first": False} for call in tick.call_args_list)
        assert '"status": "STARTED"' in output.getvalue()
        heartbeat = Path(folder) / "runtime" / "aep-supervisor.heartbeat.json"
        assert '"status": "TICK_COMPLETED"' in heartbeat.read_text(encoding="utf-8")
        assert '"process_started_at"' in heartbeat.read_text(encoding="utf-8")


def test_main_reports_an_existing_owner_without_starting_another_loop(tmp_path):
    with patch.object(supervisor, "watch", side_effect=supervisor.AlreadyRunning("held")), \
         patch("sys.argv", ["supervisor", "--coord-root", str(tmp_path)]):
        assert supervisor.main() == 0


def test_guardian_managed_main_reports_an_existing_owner_as_temporary_failure(tmp_path):
    with patch.object(supervisor, "watch", side_effect=supervisor.AlreadyRunning("held")), \
         patch("sys.argv", ["supervisor", "--coord-root", str(tmp_path), "--guardian-managed"]):
        assert supervisor.main() == 75


def test_watch_rejects_invalid_intervals_before_starting_a_loop(tmp_path):
    for interval, ticks in ((0, 0), (1, -1)):
        try:
            supervisor.watch(tmp_path, interval_seconds=interval, max_ticks=ticks)
        except ValueError:
            pass
        else:  # pragma: no cover - assertion clarity
            raise AssertionError("invalid supervisor settings were accepted")


def test_observe_only_reads_ack_evidence_without_calling_desktop_dispatch(tmp_path):
    output = StringIO()
    with patch.object(supervisor.commander, "tick") as tick, \
            patch.object(supervisor.commander, "check_acks", return_value={"acked": []}) as check:
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=1,
                                dispatch=False, stream=output) == 0
    assert tick.call_count == 0
    assert check.call_count == 1
    heartbeat = (tmp_path / "runtime" / "aep-supervisor.heartbeat.json").read_text(encoding="utf-8")
    assert '"mode": "observe-only"' in heartbeat
    assert '"dispatch_enabled": false' in heartbeat
    assert '"delivery_claim": "NONE"' in heartbeat
    tick = json.loads(output.getvalue().splitlines()[-1])
    assert tick["dispatch_enabled"] is False
    assert tick["delivery_claim"] == "NONE"


def test_failed_dispatch_tick_keeps_mode_and_non_delivery_claim(tmp_path):
    output = StringIO()
    with patch.object(supervisor.commander, "tick", side_effect=RuntimeError("boom")):
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=1,
                                dispatch=True, stream=output) == 0
    tick = json.loads(output.getvalue().splitlines()[-1])
    assert tick["status"] == "TICK_FAILED"
    assert tick["mode"] == "dispatch"
    assert tick["dispatch_enabled"] is True
    assert tick["delivery_claim"] == "NONE"


def _enqueue_local(root: Path) -> Path:
    workspace = root / "workspace"
    workspace.mkdir()
    unattended_queue.enqueue(root, {
        "task_id": "L1", "workspace": str(workspace), "goal": "local",
        "argv": [sys.executable, "-c",
                 "from pathlib import Path; Path('out.txt').write_text('x', encoding='utf-8')"],
        "expected_outputs": ["out.txt"]})
    return workspace


def test_a_tick_that_dispatched_nothing_runs_one_local_task(tmp_path):
    _enqueue_local(tmp_path)
    output = StringIO()
    with patch.object(supervisor.commander, "tick", return_value={
            "at": "2026-11-27T12:00:00+00:00", "dispatched": [],
            "perceived": {"skipped": True}}), patch.object(supervisor.time, "sleep"):
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=1,
                                perceive_first=False, local_queue=True,
                                stream=output) == 0
    assert unattended_queue.status(tmp_path)["counts"]["SUCCEEDED"] == 1
    tick = json.loads(output.getvalue().splitlines()[-1])
    assert tick["local"] == {"state": "SUCCEEDED", "task_id": "L1", "error": ""}


def test_the_local_queue_is_off_by_default_and_once_an_order_went_out(tmp_path):
    _enqueue_local(tmp_path)
    sent = {"at": "2026-11-27T12:00:00+00:00", "dispatched": [{"order": "x"}],
            "perceived": {"skipped": True}}
    with patch.object(supervisor.commander, "tick", return_value=sent), \
            patch.object(supervisor.time, "sleep"):
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=1,
                                perceive_first=False, stream=StringIO()) == 0
    assert unattended_queue.status(tmp_path)["counts"]["QUEUED"] == 1
    with patch.object(supervisor.commander, "tick", return_value=sent), \
            patch.object(supervisor.time, "sleep"):
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=1,
                                perceive_first=False, local_queue=True,
                                stream=StringIO()) == 0
    assert unattended_queue.status(tmp_path)["counts"]["QUEUED"] == 1


def test_observe_only_never_runs_the_local_queue(tmp_path):
    _enqueue_local(tmp_path)
    with patch.object(supervisor.commander, "check_acks", return_value={"acked": []}), \
            patch.object(supervisor.time, "sleep"):
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=1,
                                dispatch=False, local_queue=True,
                                stream=StringIO()) == 0
    assert unattended_queue.status(tmp_path)["counts"]["QUEUED"] == 1


def _tick_result(**overrides):
    payload = {"at": "2026-12-06T12:00:00+00:00", "dispatched": [],
               "perceived": {"skipped": True}}
    payload.update(overrides)
    return payload


def test_the_guard_is_off_for_library_callers(tmp_path):
    with patch.object(supervisor.agentd_guard, "ensure",
                      return_value={"status": "DISABLED"}) as guard, \
            patch.object(supervisor.commander, "tick", return_value=_tick_result()), \
            patch.object(supervisor.time, "sleep"):
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=1,
                                perceive_first=False, stream=StringIO()) == 0
    assert guard.call_args.kwargs == {"enabled": False}


def test_the_guard_state_reaches_the_heartbeat(tmp_path):
    with patch.object(supervisor.agentd_guard, "ensure",
                      return_value={"status": "ALIVE"}) as guard, \
            patch.object(supervisor.commander, "tick", return_value=_tick_result()), \
            patch.object(supervisor.time, "sleep"):
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=1,
                                perceive_first=False, ensure_agentd=True,
                                stream=StringIO()) == 0
    assert guard.call_args.kwargs == {"enabled": True}
    heartbeat = json.loads(
        (tmp_path / "runtime" / "aep-supervisor.heartbeat.json").read_text(encoding="utf-8"))
    assert heartbeat["agentd"] == "ALIVE"


def test_a_failing_tick_still_reports_the_guard_state(tmp_path):
    with patch.object(supervisor.agentd_guard, "ensure",
                      return_value={"status": "STARTED"}), \
            patch.object(supervisor.commander, "tick", side_effect=RuntimeError("boom")), \
            patch.object(supervisor.time, "sleep"):
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=1,
                                ensure_agentd=True, stream=StringIO()) == 0
    heartbeat = json.loads(
        (tmp_path / "runtime" / "aep-supervisor.heartbeat.json").read_text(encoding="utf-8"))
    assert heartbeat["status"] == "TICK_FAILED"
    assert heartbeat["agentd"] == "STARTED"


def test_main_keeps_the_guard_on_unless_it_is_disabled(tmp_path):
    for extra, expected in (([], True), (["--no-agentd-guard"], False)):
        with patch.object(supervisor, "watch", return_value=0) as watch, \
                patch("sys.argv", ["supervisor", "--coord-root", str(tmp_path), *extra]):
            assert supervisor.main() == 0
        assert watch.call_args.kwargs["ensure_agentd"] is expected


def test_a_failing_heartbeat_write_does_not_end_the_resident_loop(tmp_path):
    """Two consecutive OSErrors used to escape the loop and end the host."""
    output = StringIO()
    with patch.object(supervisor, "_heartbeat", side_effect=OSError("disk stalled")), \
            patch.object(supervisor.commander, "tick", return_value=_tick_result()), \
            patch.object(supervisor.time, "sleep"):
        assert supervisor.watch(tmp_path, interval_seconds=1, max_ticks=2,
                                perceive_first=False, stream=output) == 0
    assert output.getvalue().count("HEARTBEAT_WRITE_FAILED") >= 2
    assert "disk stalled" in output.getvalue()
