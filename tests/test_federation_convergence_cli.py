"""Tests for the read-only CONVERGE module CLI.

Uses tempfile.mkdtemp rather than pytest's tmp_path fixture: on this Windows
host the shared ``pytest-of-love`` temp root can accumulate a broken junction
from a concurrent pytest process (WinError 448), which fails fixture cleanup
independently of the code under test.
"""
import json
import shutil
import tempfile
from pathlib import Path

import pytest

from agent_evolution_protocol.federation import convergence_cli


class _Tmp:
    """Minimal per-test temp dir with deterministic cleanup."""

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="aep-conv-cli-"))

    def write(self, data):
        path = self.dir / "claims.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def test_run_prints_converge_envelope(capsys):
    tmp = _Tmp()
    try:
        path = tmp.write([
            {"agent": "a", "proposition": "x", "value": "1", "evidence": "VERIFIED"},
            {"agent": "b", "proposition": "x", "value": "2", "evidence": "AGENT_ACK"},
        ])
        assert convergence_cli.main(["run", "--claims", path]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["adopted"] == []
        assert out["propositions"][0]["actionable_contradiction"] is True
        assert out["candidates"][0]["status"] == "NEEDS_DISCRIMINATING_EXPERIMENT"
    finally:
        tmp.close()


def test_bad_claim_fails_closed(capsys):
    tmp = _Tmp()
    try:
        path = tmp.write([
            {"agent": "A", "proposition": "x", "value": "1", "evidence": "VERIFIED"},
        ])
        with pytest.raises(SystemExit) as exc:
            convergence_cli.main(["run", "--claims", path])
        assert exc.value.code == 2
        assert "invalid agent" in capsys.readouterr().err
    finally:
        tmp.close()


def test_non_array_file_fails_closed(capsys):
    tmp = _Tmp()
    try:
        path = tmp.dir / "claims.json"
        path.write_text("{}", encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            convergence_cli.main(["run", "--claims", str(path)])
        assert exc.value.code == 2
        assert "JSON array" in capsys.readouterr().err
    finally:
        tmp.close()
