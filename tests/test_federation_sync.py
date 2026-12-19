"""Pull-only read-only federation: snapshot validation, sha256 receipts, cockpit panel."""
from __future__ import annotations

import contextlib
from functools import partial
import hashlib
import http.client
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_evolution_protocol import cli
from agent_evolution_protocol.coordination import (
    cockpit_server, federation_sync, skill_manifest,
)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "coord"
    (root / "messages").mkdir(parents=True)
    return root


def _snapshot_payload(**overrides) -> dict:
    payload = {
        "schema": cockpit_server.STATE_SCHEMA,
        "at": "2026-12-24T01:00:00+00:00",
        "coord_root": "D:/remote/coord",
        "workspace": "D:/remote/ws",
        "liveness": {
            "schema": "aep-liveness-v1",
            "agents": [
                {"agent": "qoder", "state": "ONLINE_IDLE", "reason": "serving_heartbeat",
                 "commander": True, "active_claims": ["T1"]},
                {"agent": "codex", "state": "QUOTA_EXHAUSTED", "reason": "quota_signal",
                 "commander": False, "active_claims": []},
            ],
            "summary": {"agents": 2, "online_idle": 1, "quota_exhausted": 1},
        },
        "feed": {
            "events": [
                {"id": "e1", "at": "2026-12-24T00:59:00+00:00", "category": "agent_result",
                 "actor": "qoder", "text": "T1 done",
                 "raw_hook": {"type": "agent_result", "task": "T1", "verified": True,
                              "outcome": "verified", "evidence": ["pytest: 3 passed", "diff"]}},
                {"id": "e2", "at": "2026-12-24T00:59:30+00:00", "category": "announcement",
                 "actor": "system", "text": "notice"},
            ],
            "counts": {"total": 2, "by_category": {"agent_result": 1, "announcement": 1},
                       "returned": 2},
        },
        "summary": {"agents": 2, "online_idle": 1, "quota_exhausted": 1, "tasks": 1,
                    "claims": 1, "pending_approvals": 0, "feed_events": 2, "held": False},
        "tasks": [{"task": "T1", "phase": "in_progress"}],
        "claims": [{"task": "T1", "agent": "qoder"}],
        "approvals": [],
        "approval_count": 0,
        "hold": {"schema": "aep-global-hold-v1", "held": False, "actor": "",
                 "reason": "", "at": ""},
    }
    payload.update(overrides)
    return payload


def _write_snapshot(path: Path, **overrides) -> bytes:
    raw = json.dumps(_snapshot_payload(**overrides), ensure_ascii=False, indent=2).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def _snapshot_files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def _run_cli(argv: list[str]):
    args = cli.build_parser().parse_args(argv)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = args.func(args)
    return code, buffer.getvalue()


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return


@contextmanager
def _http_dir(directory: Path):
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(_QuietHandler, directory=str(directory)))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class TestPullLocal:
    def test_pull_from_file_records_hash_summary_and_receipt(self, tmp_path):
        root = _root(tmp_path)
        source = tmp_path / "remote" / "snapshot.json"
        raw = _write_snapshot(source)
        record = federation_sync.pull(
            root, peer_name="GPU-01", source=str(source), now="2026-12-24T02:00:00+00:00")
        assert record["schema"] == federation_sync.PEER_SCHEMA
        assert record["peer_name"] == "gpu-01"
        assert record["source_kind"] == "file"
        assert record["source_resolved"] == str(source.resolve())
        assert record["source_sha256"] == hashlib.sha256(raw).hexdigest()
        assert record["fetched_at"] == "2026-12-24T02:00:00+00:00"
        assert record["snapshot_at"] == "2026-12-24T01:00:00+00:00"
        assert record["snapshot_schema"] == federation_sync.SNAPSHOT_SCHEMA
        assert record["read_only"] is True
        remote = record["remote"]
        assert remote["coord_root"] == "D:/remote/coord"
        assert remote["workspace"] == "D:/remote/ws"
        assert [row["agent"] for row in remote["liveness"]["agents"]] == ["qoder", "codex"]
        assert remote["liveness"]["agents"][0]["active_claims"] == ["T1"]
        assert remote["liveness"]["summary"]["online_idle"] == 1
        assert remote["feed"]["counts"]["total"] == 2
        assert [row["id"] for row in remote["feed"]["events"]] == ["e1", "e2"]
        assert remote["tasks"] == 1 and remote["claims"] == 1
        assert remote["approval_count"] == 0
        assert remote["hold"] == {"held": False, "reason": "", "at": ""}
        assert record["verify_receipts"] == [{
            "event_id": "e1", "at": "2026-12-24T00:59:00+00:00", "actor": "qoder",
            "task": "T1", "verified": True, "outcome": "verified", "evidence_count": 2}]
        assert record["receipt"] == {
            "schema": federation_sync.RECEIPT_SCHEMA, "peer_name": "gpu-01",
            "source": str(source), "source_kind": "file",
            "source_sha256": record["source_sha256"], "snapshot_schema_ok": True,
            "fetched_at": "2026-12-24T02:00:00+00:00"}
        stored = json.loads(federation_sync.peer_path(root, "gpu-01").read_text(encoding="utf-8"))
        assert stored == record
        receipts = federation_sync.read_receipts(root)
        assert len(receipts) == 1
        assert receipts[0]["source_sha256"] == record["source_sha256"]
        assert list(federation_sync.peers_dir(root).glob("*.tmp")) == []

    def test_pull_never_touches_local_ledgers(self, tmp_path):
        root = _root(tmp_path)
        (root / "messages" / "letter.json").write_text('{"id": "m1"}', encoding="utf-8")
        (root / "task_states").mkdir()
        (root / "task_states" / "T1.json").write_text('{"task": "T1"}', encoding="utf-8")
        (root / "claims" / "T1").mkdir(parents=True)
        (root / "claims" / "T1" / "owner.json").write_text('{"agent": "qoder"}', encoding="utf-8")
        (root / "events.jsonl").write_text('{"event": "x"}\n', encoding="utf-8")
        before = _snapshot_files(root)
        source = tmp_path / "snapshot.json"
        _write_snapshot(source)
        federation_sync.pull(root, peer_name="gpu-01", source=str(source))
        after = _snapshot_files(root)
        for name, body in before.items():
            assert after[name] == body
        added = set(after) - set(before)
        assert added == {
            "federation/peers/gpu-01.json", "federation/pull_receipts.jsonl"}

    def test_pull_from_shared_directory_candidates(self, tmp_path):
        root = _root(tmp_path)
        shared = tmp_path / "share"
        _write_snapshot(shared / "cockpit-state.json")
        _write_snapshot(shared / "other.json")
        record = federation_sync.pull(root, peer_name="dir-1", source=str(shared))
        assert record["source_kind"] == "directory"
        assert record["source_resolved"].endswith("cockpit-state.json")

        shared2 = tmp_path / "share2"
        _write_snapshot(shared2 / "state.json")
        record = federation_sync.pull(root, peer_name="dir-2", source=str(shared2))
        assert record["source_resolved"].endswith("state.json")

        shared3 = tmp_path / "share3"
        _write_snapshot(shared3 / "gpu-03.json")
        _write_snapshot(shared3 / "zzz.json")
        record = federation_sync.pull(root, peer_name="gpu-03", source=str(shared3))
        assert record["source_resolved"].endswith("gpu-03.json")

        shared4 = tmp_path / "share4"
        _write_snapshot(shared4 / "weird-name.json")
        record = federation_sync.pull(root, peer_name="dir-4", source=str(shared4))
        assert record["source_resolved"].endswith("weird-name.json")

    def test_ambiguous_or_missing_directory_is_refused(self, tmp_path):
        root = _root(tmp_path)
        empty = tmp_path / "empty"
        empty.mkdir()
        with pytest.raises(federation_sync.FederationError):
            federation_sync.pull(root, peer_name="p", source=str(empty))
        two = tmp_path / "two"
        _write_snapshot(two / "a.json")
        _write_snapshot(two / "b.json")
        with pytest.raises(federation_sync.FederationError):
            federation_sync.pull(root, peer_name="p", source=str(two))
        with pytest.raises(federation_sync.FederationError):
            federation_sync.pull(root, peer_name="p", source=str(tmp_path / "missing.json"))
        assert not federation_sync.peers_dir(root).exists()

    def test_pull_replaces_previous_snapshot_for_same_peer(self, tmp_path):
        root = _root(tmp_path)
        source = tmp_path / "snap.json"
        first_raw = _write_snapshot(source)
        first = federation_sync.pull(root, peer_name="gpu-01", source=str(source),
                                     now="2026-12-24T02:00:00+00:00")
        second_raw = _write_snapshot(source, at="2026-12-24T03:00:00+00:00",
                                     summary={"agents": 1})
        second = federation_sync.pull(root, peer_name="gpu-01", source=str(source),
                                      now="2026-12-24T03:00:00+00:00")
        assert first["source_sha256"] != second["source_sha256"]
        assert second["source_sha256"] == hashlib.sha256(second_raw).hexdigest()
        stored = json.loads(federation_sync.peer_path(root, "gpu-01").read_text(encoding="utf-8"))
        assert stored["source_sha256"] == second["source_sha256"]
        assert stored["snapshot_at"] == "2026-12-24T03:00:00+00:00"
        assert len(federation_sync.read_receipts(root)) == 2
        assert first_raw != second_raw


class TestPullHttp:
    def test_pull_from_http_url(self, tmp_path):
        root = _root(tmp_path)
        served = tmp_path / "served"
        raw = _write_snapshot(served / "remote.json")
        with _http_dir(served) as port:
            url = f"http://127.0.0.1:{port}/remote.json"
            record = federation_sync.pull(root, peer_name="cloud-1", source=url,
                                          timeout=5.0)
        assert record["source_kind"] == "http"
        assert record["source"] == url
        assert record["source_resolved"] == url
        assert record["source_sha256"] == hashlib.sha256(raw).hexdigest()
        assert federation_sync.peer_path(root, "cloud-1").is_file()

    def test_http_error_writes_nothing(self, tmp_path):
        root = _root(tmp_path)
        served = tmp_path / "served"
        served.mkdir()
        with _http_dir(served) as port:
            url = f"http://127.0.0.1:{port}/missing.json"
            with pytest.raises(federation_sync.FederationError):
                federation_sync.pull(root, peer_name="cloud-1", source=url, timeout=5.0)
        assert not federation_sync.peers_dir(root).exists()
        assert not federation_sync.receipts_path(root).exists()

    def test_non_http_scheme_is_treated_as_a_path(self, tmp_path):
        root = _root(tmp_path)
        with pytest.raises(federation_sync.FederationError):
            federation_sync.pull(root, peer_name="cloud-1", source="ftp://example.invalid/snap.json")

    def test_oversized_snapshot_is_refused(self, tmp_path):
        root = _root(tmp_path)
        source = tmp_path / "snap.json"
        _write_snapshot(source)
        with pytest.raises(federation_sync.FederationError):
            federation_sync.pull(root, peer_name="big", source=str(source), max_bytes=64)
        assert not federation_sync.peers_dir(root).exists()


class TestValidation:
    @pytest.mark.parametrize("payload", [
        {"schema": "aep-other-v1"},
        {"liveness": []},
        {"feed": "nope"},
        {"summary": []},
        {"at": ""},
        {"at": None},
    ])
    def test_schema_gate_refuses_bad_snapshots(self, tmp_path, payload):
        root = _root(tmp_path)
        source = tmp_path / "bad.json"
        source.write_text(json.dumps(_snapshot_payload(**payload)), encoding="utf-8")
        with pytest.raises(federation_sync.FederationError):
            federation_sync.pull(root, peer_name="bad", source=str(source))
        assert not federation_sync.peers_dir(root).exists()
        assert not federation_sync.receipts_path(root).exists()

    def test_non_json_and_non_object_are_refused(self, tmp_path):
        root = _root(tmp_path)
        bad = tmp_path / "bad.json"
        for raw in (b"", b"not json", b"[1, 2]", b"\xff\xfe"):
            bad.write_bytes(raw)
            with pytest.raises(federation_sync.FederationError):
                federation_sync.pull(root, peer_name="bad", source=str(bad))

    @pytest.mark.parametrize("name", ["", "  ", "../evil", "a/b", "a\\b", "..", "...", "a b", "-lead"])
    def test_unsafe_peer_names_are_refused(self, tmp_path, name):
        root = _root(tmp_path)
        source = tmp_path / "snap.json"
        _write_snapshot(source)
        with pytest.raises(federation_sync.FederationError):
            federation_sync.pull(root, peer_name=name, source=str(source))
        assert not federation_sync.peers_dir(root).exists()

    def test_empty_source_is_refused(self, tmp_path):
        root = _root(tmp_path)
        with pytest.raises(federation_sync.FederationError):
            federation_sync.pull(root, peer_name="p", source="")

    def test_snapshot_schema_matches_cockpit(self):
        assert federation_sync.SNAPSHOT_SCHEMA == cockpit_server.STATE_SCHEMA


class TestListAndCockpit:
    def test_list_peers_flags_stale_and_is_read_only(self, tmp_path):
        root = _root(tmp_path)
        first = tmp_path / "a.json"
        second = tmp_path / "b.json"
        _write_snapshot(first, at="2026-12-24T01:00:00+00:00")
        _write_snapshot(second, at="2026-12-24T05:00:00+00:00")
        federation_sync.pull(root, peer_name="alpha", source=str(first),
                             now="2026-12-24T01:05:00+00:00")
        federation_sync.pull(root, peer_name="beta", source=str(second),
                             now="2026-12-24T05:05:00+00:00")
        before = _snapshot_files(root)
        listing = federation_sync.list_peers(root, now="2026-12-24T05:10:00+00:00",
                                             stale_seconds=3600)
        assert _snapshot_files(root) == before
        assert listing["schema"] == federation_sync.LIST_SCHEMA
        assert listing["count"] == 2
        rows = {row["peer_name"]: row for row in listing["peers"]}
        assert list(rows) == ["alpha", "beta"]
        assert rows["alpha"]["stale"] is True
        assert rows["beta"]["stale"] is False
        assert rows["alpha"]["source_sha256"]
        assert rows["alpha"]["liveness"]["summary"]["online_idle"] == 1
        assert rows["alpha"]["verify_receipts"][0]["verified"] is True
        assert rows["alpha"]["approvals"] == 0
        assert rows["alpha"]["tasks"] == 1
        assert rows["alpha"]["claims"] == 1

    def test_cockpit_collect_state_includes_peers_without_touching_summary(self, tmp_path):
        root = _root(tmp_path)
        source = tmp_path / "snap.json"
        _write_snapshot(source)
        federation_sync.pull(root, peer_name="gpu-01", source=str(source),
                             now="2026-12-24T02:00:00+00:00")
        before = _snapshot_files(root)
        state = cockpit_server.collect_state(
            root, liveness={"agents": [], "summary": {}}, now="2026-12-24T02:00:00+00:00")
        assert _snapshot_files(root) == before
        assert state["schema"] == cockpit_server.STATE_SCHEMA
        assert state["summary"] == {
            "agents": 0, "online_idle": 0, "quota_exhausted": 0, "tasks": 0,
            "claims": 0, "pending_approvals": 0, "feed_events": 0, "held": False}
        assert [row["peer_name"] for row in state["peers"]] == ["gpu-01"]
        peer = state["peers"][0]
        assert peer["stale"] is False
        assert peer["source_kind"] == "file"
        assert peer["source_sha256"]
        assert peer["liveness"]["summary"]["online_idle"] == 1
        assert peer["verify_receipts"][0]["verified"] is True
        assert peer["tasks"] == 1 and peer["claims"] == 1 and peer["approvals"] == 0

    def test_cockpit_collect_state_without_peers_is_empty_list(self, tmp_path):
        root = _root(tmp_path)
        state = cockpit_server.collect_state(root, liveness={"agents": [], "summary": {}})
        assert state["peers"] == []

    def test_cockpit_page_has_remote_peers_panel(self):
        page = cockpit_server.render_page("tok-xyz")
        assert "联邦节点（Remote Peers）" in page
        assert 'id="peersPanel"' in page
        assert "renderPeers" in page
        assert 'id="peers"' in page
        assert "coord-federate pull" in page
        assert '"tok-xyz"' in page

    def test_cockpit_api_state_returns_peers(self, tmp_path):
        root = _root(tmp_path)
        source = tmp_path / "snap.json"
        _write_snapshot(source)
        federation_sync.pull(root, peer_name="gpu-01", source=str(source),
                             now="2026-12-24T02:00:00+00:00")
        server = cockpit_server.create_server(root, host="127.0.0.1", port=0, token="t")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                                  daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", int(server.server_address[1]), timeout=5)
            conn.request("GET", "/api/state")
            response = conn.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert response.status == 200
        assert [row["peer_name"] for row in payload["peers"]] == ["gpu-01"]


class TestCliAndManifest:
    def test_cli_pull_and_list(self, tmp_path):
        root = _root(tmp_path)
        source = tmp_path / "snap.json"
        _write_snapshot(source)
        code, output = _run_cli([
            "--coord-root", str(root), "coord-federate", "pull",
            "--peer-name", "win-02", "--source", str(source)])
        assert code == 0
        payload = json.loads(output)
        assert payload["schema"] == federation_sync.PEER_SCHEMA
        assert payload["peer_name"] == "win-02"
        assert payload["source_kind"] == "file"
        code, output = _run_cli(["--coord-root", str(root), "coord-federate", "list"])
        assert code == 0
        listing = json.loads(output)
        assert listing["count"] == 1
        assert listing["peers"][0]["peer_name"] == "win-02"
        assert listing["peers"][0]["source_sha256"] == payload["source_sha256"]

    def test_cli_refuses_bad_source(self, tmp_path):
        root = _root(tmp_path)
        with pytest.raises(cli.ProtocolError):
            _run_cli(["--coord-root", str(root), "coord-federate", "pull",
                      "--peer-name", "win-02", "--source", str(tmp_path / "nope.json")])
        assert not federation_sync.peers_dir(root).exists()

    def test_manifest_risks_are_declared_safe_direction(self):
        assert skill_manifest.risk_of("coord-supervisor") == skill_manifest.MUTATING
        assert skill_manifest.risk_of("coord-federate") == skill_manifest.MUTATING
        assert "coord-federate" not in skill_manifest.READ_ONLY_COMMANDS
        assert "coord-supervisor" not in skill_manifest.READ_ONLY_COMMANDS
        manifest = skill_manifest.build()
        rows = {row["name"]: row for row in manifest["commands"]}
        assert rows["coord-supervisor"]["documented"] is True
        assert rows["coord-federate"]["documented"] is True
        assert rows["coord-federate"]["subcommands"] == ["list", "pull"]
