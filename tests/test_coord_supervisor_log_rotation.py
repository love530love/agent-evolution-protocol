"""Supervisor child-log size rotation: 5MB cap, 3 backups, stdlib only."""
from __future__ import annotations

from pathlib import Path

from agent_evolution_protocol.coordination import coord_supervisor


class _FakeProc:
    pid = 4321

    def poll(self):
        return None


def _fake_popen(cmd, **kwargs):
    return _FakeProc()


def test_defaults_are_five_megabytes_and_three_backups():
    assert coord_supervisor.LOG_MAX_BYTES == 5 * 1024 * 1024
    assert coord_supervisor.LOG_BACKUPS == 3
    assert "rotate_log" in coord_supervisor.__all__
    assert "LOG_MAX_BYTES" in coord_supervisor.__all__
    assert "LOG_BACKUPS" in coord_supervisor.__all__


def test_rotate_log_missing_file_is_tolerated(tmp_path):
    target = tmp_path / "wake.log"
    assert coord_supervisor.rotate_log(target) is False
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_rotate_log_below_limit_does_not_rotate(tmp_path):
    target = tmp_path / "wake.log"
    target.write_bytes(b"small")
    assert coord_supervisor.rotate_log(target, max_bytes=100, backups=3) is False
    assert target.read_bytes() == b"small"
    assert not (tmp_path / "wake.1.log").exists()


def test_rotate_log_at_limit_renames_to_dot_one(tmp_path):
    target = tmp_path / "wake.log"
    target.write_bytes(b"x" * 100)
    assert coord_supervisor.rotate_log(target, max_bytes=100, backups=3) is True
    assert not target.exists()
    backup = tmp_path / "wake.1.log"
    assert backup.read_bytes() == b"x" * 100
    assert not (tmp_path / "wake.2.log").exists()


def test_rotate_log_shifts_and_keeps_at_most_three_backups(tmp_path):
    target = tmp_path / "cockpit.log"
    target.write_bytes(b"generation-0")
    for generation in range(1, 5):
        assert coord_supervisor.rotate_log(target, max_bytes=1, backups=3) is True
        target.write_bytes(f"generation-{generation}".encode())
    # Four rotations after the initial file: .1 is newest, .3 is oldest kept,
    # and no .4 exists.
    assert (tmp_path / "cockpit.1.log").read_bytes() == b"generation-3"
    assert (tmp_path / "cockpit.2.log").read_bytes() == b"generation-2"
    assert (tmp_path / "cockpit.3.log").read_bytes() == b"generation-1"
    assert not (tmp_path / "cockpit.4.log").exists()


def test_rotate_log_zero_backups_truncates_by_removing(tmp_path):
    target = tmp_path / "evolution.log"
    target.write_bytes(b"x" * 50)
    assert coord_supervisor.rotate_log(target, max_bytes=10, backups=0) is True
    assert not target.exists()
    assert not list(tmp_path.glob("evolution.*.log"))


def test_rotate_log_preserves_extension_naming_for_dotted_component(tmp_path):
    target = tmp_path / "component.v2.log"
    target.write_bytes(b"x" * 50)
    assert coord_supervisor.rotate_log(target, max_bytes=10, backups=2) is True
    assert (tmp_path / "component.v2.1.log").exists()


def test_start_component_rotates_oversized_log_before_opening(tmp_path):
    root = tmp_path / "coord"
    root.mkdir()
    log_file = coord_supervisor.log_path(root, "wake")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    oversized = b"x" * coord_supervisor.LOG_MAX_BYTES
    log_file.write_bytes(oversized)

    sup = coord_supervisor.Supervisor(
        root, workspace=tmp_path, popen_factory=_fake_popen, python="PY")
    sup._prepare_state()
    sup._start_component("wake", ["PY", "-m", "agent_evolution_protocol"], 100.0)
    try:
        backup = log_file.with_name("wake.1.log")
        assert backup.is_file()
        assert backup.stat().st_size == len(oversized)
        # The freshly opened live log starts empty instead of appending to 5MB.
        assert log_file.is_file()
        assert log_file.stat().st_size == 0
    finally:
        sup._close_handle("wake")


def test_start_component_keeps_small_log_untouched(tmp_path):
    root = tmp_path / "coord"
    root.mkdir()
    log_file = coord_supervisor.log_path(root, "cockpit")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_bytes(b"existing line\n")

    sup = coord_supervisor.Supervisor(
        root, workspace=tmp_path, popen_factory=_fake_popen, python="PY")
    sup._prepare_state()
    sup._start_component("cockpit", ["PY", "-m", "agent_evolution_protocol"], 100.0)
    try:
        assert not log_file.with_name("cockpit.1.log").exists()
        assert log_file.read_bytes() == b"existing line\n"
    finally:
        sup._close_handle("cockpit")


def test_rotate_log_returns_false_on_directory_path(tmp_path):
    folder = tmp_path / "not-a-file.log"
    folder.mkdir()
    assert coord_supervisor.rotate_log(folder) is False
