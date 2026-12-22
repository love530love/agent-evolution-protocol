"""Tests for ``coordination.subagent_evidence`` (TASK-002A, v0.7.26).

Covers the independent ``aep-subagent-run-v1`` schema, manifest persistence
and hash recomputation, Windows-safe path containment, three-role physical
separation and the VALID/MISSING/INVALID/INDEPENDENCE_VIOLATION/UNKNOWN
verification matrix including the optional advisory execution fence.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from agent_evolution_protocol.coordination import role_contract
from agent_evolution_protocol.coordination.state_store import ExecutionFenceContext
from agent_evolution_protocol.coordination.subagent_evidence import (
    ROLES,
    SCHEMA_VERSION,
    EvidencePathError,
    EvidenceSchemaError,
    EvidenceStatus,
    ManifestNotFound,
    MissingEvidenceError,
    RunAlreadyExists,
    SubAgentRunManifest,
    check_independence,
    compute_evidence_sha256,
    evidence_root_for,
    has_substantive_evidence,
    is_proper_subsequence,
    read_manifest,
    run_dir,
    session_fingerprint,
    validate_manifest,
    validate_subagent_evidence,
    verify_task_evidence,
    write_manifest,
)

T0 = "2026-12-21T10:00:00Z"
T1 = "2026-12-21T10:05:00Z"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reseal(data: dict) -> dict:
    data = dict(data)
    data["evidence_sha256"] = compute_evidence_sha256(data)
    return data


def _make_dir_link(link_path: Path, target_path: Path) -> bool:
    """Try to create a symlink or Windows junction; return False if blocked."""
    try:
        os.symlink(target_path, link_path, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        try:
            import _winapi  # type: ignore

            create_junction = getattr(_winapi, "CreateJunction", None)
            if callable(create_junction):
                create_junction(str(target_path), str(link_path))
                return True
        except (ImportError, OSError, AttributeError):
            pass
        try:
            import subprocess

            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path),
                 str(target_path)],
                capture_output=True, timeout=15)
            if completed.returncode == 0 and link_path.exists():
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


class _EvidenceCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.workspace = self.tmp / "ws"
        self.workspace.mkdir()
        self.evidence_root = evidence_root_for(self.workspace)
        self.task_id = "TASK-1"
        self.parent_run_id = "parent-run-1"

    def _create_run(
        self,
        run_id: str,
        role_id: str,
        *,
        task_id: str | None = None,
        provider_id: str = "provider-a",
        provider_session_id: str | None = "sess-1",
        parent_run_id: str | None = "parent-run-1",
        context_lineage: list[str] | None = None,
        output_name: str = "result.txt",
        output_content: bytes = b"ok\n",
        raw_content: bytes = b"log\n",
        input_ref: str = "input/brief.txt",
        input_content: bytes = b"brief",
        exit_code: int | None = 0,
        overrides: dict | None = None,
        seal: bool = True,
        write: bool = True,
    ) -> tuple[dict, Path]:
        task_id = task_id or self.task_id
        rd = run_dir(self.evidence_root, task_id, run_id)
        for sub in ("input", "output", "raw", "verification"):
            (rd / sub).mkdir(parents=True, exist_ok=True)
        input_file = rd / input_ref
        input_file.parent.mkdir(parents=True, exist_ok=True)
        input_file.write_bytes(input_content)
        out_file = rd / "output" / output_name
        out_file.write_bytes(output_content)
        (rd / "raw.log").write_bytes(raw_content)
        if context_lineage is None:
            lineage = [parent_run_id] if parent_run_id else []
        else:
            lineage = list(context_lineage)
        data: dict = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "run_id": run_id,
            "attempt_id": f"attempt-{run_id}",
            "fencing_token": 1,
            "role_id": role_id,
            "provider_id": provider_id,
            "provider_session_id": provider_session_id,
            "parent_run_id": parent_run_id,
            "context_lineage": lineage,
            "input_manifest": {"ref": input_ref, "sha256": _sha(input_content)},
            "output_manifest": [{
                "path": f"output/{output_name}",
                "sha256": _sha(output_content),
                "bytes": len(output_content),
            }],
            "started_at": T0,
            "finished_at": T1,
            "exit_code": exit_code,
            "raw_log_ref": "raw.log",
            "evidence_sha256": "",
        }
        if overrides:
            data.update(overrides)
        if seal and not data.get("evidence_sha256"):
            data["evidence_sha256"] = compute_evidence_sha256(data)
        if write:
            write_manifest(self.evidence_root, data)
        return data, rd

    def _three_roles(self) -> dict[str, dict]:
        impl, _ = self._create_run(
            "run-impl", "implementer",
            provider_id="provider-a", provider_session_id="sess-impl")
        ver, _ = self._create_run(
            "run-ver", "verifier",
            provider_id="provider-b", provider_session_id="sess-ver")
        crit, _ = self._create_run(
            "run-crit", "self_critic",
            provider_id="provider-c", provider_session_id="sess-crit")
        return {"implementer": impl, "verifier": ver, "self_critic": crit}

    def _write_manifest_raw(self, run_path: Path, data: dict) -> None:
        (run_path / "manifest.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    def _read_manifest_json(self, run_path: Path) -> dict:
        return json.loads((run_path / "manifest.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Schema and canonical hash
# --------------------------------------------------------------------------- #
class TestSchema(_EvidenceCase):
    def test_constants_and_fanout_contract_separation(self) -> None:
        self.assertEqual(SCHEMA_VERSION, "aep-subagent-run-v1")
        self.assertEqual(ROLES, ("implementer", "verifier", "self_critic"))
        self.assertNotEqual(SCHEMA_VERSION, role_contract.SCHEMA_FANOUT)
        self.assertNotEqual(SCHEMA_VERSION, role_contract.SCHEMA_BRIEF)
        fanout = role_contract.subagent_fanout_spec(required=True)
        self.assertEqual(fanout["schema"], role_contract.SCHEMA_FANOUT)
        for field in ("run_id", "provider_session_id", "context_lineage",
                      "evidence_sha256"):
            self.assertNotIn(field, fanout)
        brief = role_contract.handoff_brief(
            "commander", from_agent="a", to_agent="b", reason="test",
            subagent_fanout=True)
        self.assertNotIn("schema_version", brief["subagent_fanout"])
        self.assertNotIn("run_id", brief["subagent_fanout"])

    def test_round_trip_seal_and_nullable_fields(self) -> None:
        data, _ = self._create_run(
            "run-impl", "implementer", provider_session_id=None,
            exit_code=None, write=False)
        outcome = validate_manifest(data)
        self.assertTrue(outcome.valid, outcome.details)
        manifest = SubAgentRunManifest.from_dict(data)
        self.assertEqual(manifest.to_dict(), data)
        self.assertEqual(manifest.seal().evidence_sha256,
                         manifest.evidence_sha256)
        self.assertIsNone(manifest.provider_session_id)
        self.assertIsNone(manifest.exit_code)
        for sentinel in (None, "", "UNKNOWN"):
            with self.subTest(sentinel=sentinel):
                candidate = dict(data, provider_session_id=sentinel)
                candidate = _reseal(candidate)
                self.assertTrue(validate_manifest(candidate).valid)

    def test_missing_and_unknown_schema_version_rejected(self) -> None:
        data, _ = self._create_run("run-impl", "implementer", write=False)
        missing = {k: v for k, v in data.items() if k != "schema_version"}
        outcome = validate_manifest(missing)
        self.assertFalse(outcome.valid)
        self.assertEqual(outcome.reason_code, "SCHEMA_VERSION_INVALID")
        unknown = dict(data, schema_version="aep-subagent-run-v2")
        unknown = _reseal(unknown)
        outcome = validate_manifest(unknown)
        self.assertFalse(outcome.valid)
        self.assertEqual(outcome.reason_code, "SCHEMA_VERSION_INVALID")
        with self.assertRaises(EvidenceSchemaError):
            SubAgentRunManifest.from_dict(unknown)

    def test_invalid_fields_rejected(self) -> None:
        base, _ = self._create_run("run-impl", "implementer", write=False)

        def mutated(**changes):
            candidate = dict(base)
            candidate.update(changes)
            return candidate

        cases = {
            "unknown_role": mutated(role_id="auditor"),
            "missing_field": {k: v for k, v in base.items()
                              if k != "output_manifest"},
            "unknown_field": mutated(extra="nope"),
            "naive_timestamp": mutated(started_at="2026-12-21T10:00:00"),
            "non_utc_timestamp": mutated(started_at="2026-12-21T18:00:00+08:00"),
            "reversed_timestamps": mutated(
                started_at=T1, finished_at=T0),
            "bad_sha256": mutated(
                output_manifest=[{"path": "output/result.txt",
                                  "sha256": "A" * 64, "bytes": 3}]),
            "lineage_self_reference": mutated(
                context_lineage=["parent-run-1", "run-impl"]),
            "bad_exit_code": mutated(exit_code="0"),
            "bool_exit_code": mutated(exit_code=True),
            "bad_fencing_token": mutated(fencing_token=0),
            "unsafe_task_id": mutated(task_id="CON"),
            "unsafe_run_id": mutated(run_id="COM1"),
            "long_provider_id": mutated(provider_id="p" * 500),
            "lineage_not_list": mutated(context_lineage="parent-run-1"),
            "output_path_escape": mutated(
                output_manifest=[{"path": "../escape.txt",
                                  "sha256": _sha(b"x"), "bytes": 1}]),
            "output_duplicate_path": mutated(
                output_manifest=[
                    {"path": "output/result.txt", "sha256": _sha(b"ok\n"),
                     "bytes": 3},
                    {"path": "output/result.txt", "sha256": _sha(b"ok\n"),
                     "bytes": 3},
                ]),
            "input_manifest_extra": mutated(
                input_manifest={"ref": "input/brief.txt",
                                "sha256": _sha(b"brief"), "extra": 1}),
        }
        for name, candidate in cases.items():
            with self.subTest(case=name):
                if name not in ("missing_field", "unknown_field"):
                    candidate = _reseal(candidate)
                outcome = validate_manifest(candidate)
                self.assertFalse(outcome.valid, f"{name} unexpectedly valid")
                with self.assertRaises(EvidenceSchemaError):
                    SubAgentRunManifest.from_dict(candidate)

    def test_tampered_evidence_sha256_rejected(self) -> None:
        data, _ = self._create_run("run-impl", "implementer", write=False)
        tampered = dict(data, evidence_sha256="0" * 64)
        outcome = validate_manifest(tampered)
        self.assertFalse(outcome.valid)
        self.assertEqual(outcome.reason_code, "EVIDENCE_SHA256_MISMATCH")

    def test_compute_evidence_sha256_canonical_formula(self) -> None:
        data, _ = self._create_run("run-impl", "implementer", write=False)
        without = {k: v for k, v in data.items() if k != "evidence_sha256"}
        canonical = json.dumps(
            without, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False).encode("utf-8")
        self.assertEqual(compute_evidence_sha256(data),
                         hashlib.sha256(canonical).hexdigest())
        # The evidence_sha256 key itself never participates in the digest.
        self.assertEqual(compute_evidence_sha256(dict(data, evidence_sha256="x")),
                         compute_evidence_sha256(data))
        changed = dict(without, exit_code=7)
        self.assertNotEqual(compute_evidence_sha256(changed),
                            compute_evidence_sha256(data))
        with self.assertRaises(EvidenceSchemaError):
            compute_evidence_sha256("not-a-mapping")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Persistence, layout and path containment
# --------------------------------------------------------------------------- #
class TestPersistenceAndPaths(_EvidenceCase):
    def test_write_creates_layout_and_read_round_trips(self) -> None:
        data, rd = self._create_run("run-impl", "implementer")
        manifest_path = rd / "manifest.json"
        self.assertTrue(manifest_path.is_file())
        for sub in ("input", "output", "raw", "verification"):
            self.assertTrue((rd / sub).is_dir(), sub)
        manifest = read_manifest(self.evidence_root, self.task_id, "run-impl")
        self.assertEqual(manifest.to_dict(), data)
        self.assertEqual(manifest.evidence_sha256,
                         compute_evidence_sha256(data))

    def test_write_manifest_refuses_overwrite_of_completed_run(self) -> None:
        data, rd = self._create_run("run-impl", "implementer")
        original = (rd / "manifest.json").read_bytes()
        changed = dict(data, exit_code=9)
        changed = _reseal(changed)
        with self.assertRaises(RunAlreadyExists):
            write_manifest(self.evidence_root, changed)
        self.assertEqual((rd / "manifest.json").read_bytes(), original)
        # Re-execution with a new run_id is allowed.
        new_data, _ = self._create_run("run-impl-2", "implementer")
        self.assertTrue(validate_manifest(new_data).valid)

    def test_read_manifest_detects_missing_and_corrupt(self) -> None:
        with self.assertRaises(ManifestNotFound):
            read_manifest(self.evidence_root, self.task_id, "missing-run")
        data, rd = self._create_run("run-impl", "implementer")
        (rd / "manifest.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(EvidenceSchemaError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-impl")
        self.assertEqual(caught.exception.reason_code, "MANIFEST_UNPARSEABLE")

    def test_read_manifest_detects_missing_files_and_hash_size_mismatch(self) -> None:
        data, rd = self._create_run("run-impl", "implementer")
        out_file = rd / "output" / "result.txt"
        out_file.write_bytes(b"tampered!\n")
        with self.assertRaises(EvidenceSchemaError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-impl")
        self.assertEqual(caught.exception.reason_code, "OUTPUT_HASH_MISMATCH")
        out_file.unlink()
        with self.assertRaises(MissingEvidenceError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-impl")
        self.assertEqual(caught.exception.reason_code, "EVIDENCE_FILE_MISSING")
        out_file.write_bytes(b"ok\n")
        (rd / "raw.log").unlink()
        with self.assertRaises(MissingEvidenceError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-impl")
        self.assertEqual(caught.exception.reason_code, "RAW_LOG_MISSING")
        (rd / "raw.log").write_bytes(b"log\n")

        # Byte-size mismatch with a matching hash.
        size_bad = dict(data)
        size_bad["output_manifest"] = [{
            "path": "output/result.txt",
            "sha256": _sha(b"ok\n"),
            "bytes": 99,
        }]
        size_bad = _reseal(size_bad)
        self._write_manifest_raw(rd, size_bad)
        with self.assertRaises(EvidenceSchemaError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-impl")
        self.assertEqual(caught.exception.reason_code, "OUTPUT_SIZE_MISMATCH")

    def test_read_manifest_detects_tampered_manifest_hash(self) -> None:
        _, rd = self._create_run("run-impl", "implementer")
        data = self._read_manifest_json(rd)
        data["evidence_sha256"] = "f" * 64
        self._write_manifest_raw(rd, data)
        with self.assertRaises(EvidenceSchemaError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-impl")
        self.assertEqual(caught.exception.reason_code,
                         "EVIDENCE_SHA256_MISMATCH")

    def test_unsafe_names_rejected(self) -> None:
        bad_names = [
            "", ".", "..", "a/b", "a\\b", "CON", "con.txt", "PRN", "AUX",
            "NUL", "COM1", "com9", "LPT1", "LPT9", "run.", "run ",
            " run", "a:b", "a..b", "tab\tname",
        ]
        for bad in bad_names:
            with self.subTest(name=bad):
                with self.assertRaises(EvidencePathError) as caught:
                    run_dir(self.evidence_root, bad, "run-1")
                self.assertEqual(caught.exception.reason_code, "UNSAFE_NAME")
                with self.assertRaises(EvidencePathError) as caught:
                    run_dir(self.evidence_root, "TASK-1", bad)
                self.assertEqual(caught.exception.reason_code, "UNSAFE_NAME")

    def test_prefix_confusion_task_1_vs_task_10(self) -> None:
        self._create_run("run-1", "implementer", task_id="TASK-10")
        path_1 = run_dir(self.evidence_root, "TASK-1", "run-1")
        path_10 = run_dir(self.evidence_root, "TASK-10", "run-1")
        self.assertEqual(path_1.parent.name, "TASK-1")
        self.assertEqual(path_10.parent.name, "TASK-10")
        self.assertNotEqual(path_1.parent, path_10.parent)
        result = verify_task_evidence(
            "TASK-1", self.evidence_root, ["implementer"])
        self.assertEqual(result.status, EvidenceStatus.MISSING)
        self.assertEqual(result.reason_code, "MANIFEST_MISSING")

    def test_manifest_relative_path_escape_variants_rejected(self) -> None:
        base, _ = self._create_run("run-impl", "implementer", write=False)
        bad_paths = [
            "", ".", "..", "../escape.txt", "output/../../escape.txt",
            "/etc/passwd", "C:/Windows/win.ini", "C:\\Windows\\win.ini",
            "\\\\server\\share\\x", "//server/share/x", "output\\result.txt",
            "output/a:b", "CON", "output/con.txt", "output/result.txt.",
            "output/result .txt ", "output//result.txt",
        ]
        for bad in bad_paths:
            with self.subTest(path=bad):
                candidate = dict(base)
                candidate["output_manifest"] = [{
                    "path": bad, "sha256": _sha(b"x"), "bytes": 1}]
                candidate = _reseal(candidate)
                outcome = validate_manifest(candidate)
                self.assertFalse(outcome.valid)
                self.assertEqual(outcome.reason_code, "PATH_ESCAPE",
                                 outcome.details)
                # Same rule applies on write and on read.
                with self.assertRaises(EvidencePathError):
                    write_manifest(self.evidence_root, candidate)
        for field in ("raw_log_ref",):
            candidate = _reseal(dict(base, **{field: "../raw.log"}))
            self.assertFalse(validate_manifest(candidate).valid)
        candidate = _reseal(dict(
            base, input_manifest={"ref": "../brief.txt",
                                  "sha256": _sha(b"brief")}))
        self.assertFalse(validate_manifest(candidate).valid)

    def test_read_time_path_escape_in_manifest_rejected(self) -> None:
        data, rd = self._create_run("run-impl", "implementer")
        tampered = dict(data)
        tampered["output_manifest"] = [{
            "path": "../outside.txt", "sha256": _sha(b"x"), "bytes": 1}]
        tampered = _reseal(tampered)
        self._write_manifest_raw(rd, tampered)
        with self.assertRaises(EvidencePathError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-impl")
        self.assertEqual(caught.exception.reason_code, "PATH_ESCAPE")

    def test_symlink_or_junction_escape_rejected_if_creatable(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_bytes(b"secret\n")

        # Case 1: a linked task directory escaping the evidence root.
        self.evidence_root.mkdir(parents=True, exist_ok=True)
        link_task = self.evidence_root / "TASK-LINK"
        if not _make_dir_link(link_task, outside):
            self.skipTest("symlink/junction creation not permitted on this machine")
        with self.assertRaises(EvidencePathError) as caught:
            run_dir(self.evidence_root, "TASK-LINK", "run-1")
        self.assertEqual(caught.exception.reason_code, "PATH_ESCAPE")

        # Case 2: a linked file inside output/ pointing outside the run dir.
        data, rd = self._create_run("run-impl", "implementer")
        link_file = rd / "output" / "link.txt"
        if not _make_dir_link(link_file, outside):
            try:
                os.symlink(secret, link_file)
            except (OSError, NotImplementedError):
                self.skipTest("file symlink creation not permitted")
        tampered = dict(data)
        tampered["output_manifest"] = [{
            "path": "output/link.txt",
            "sha256": _sha(b"secret\n"),
            "bytes": len(b"secret\n"),
        }]
        tampered = _reseal(tampered)
        self._write_manifest_raw(rd, tampered)
        with self.assertRaises(EvidencePathError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-impl")
        self.assertEqual(caught.exception.reason_code, "PATH_ESCAPE")
        result = verify_task_evidence(
            self.task_id, self.evidence_root, ["implementer"])
        self.assertEqual(result.status, EvidenceStatus.INVALID)
        self.assertEqual(result.reason_code, "PATH_ESCAPE")


# --------------------------------------------------------------------------- #
# Independence
# --------------------------------------------------------------------------- #
class TestIndependence(_EvidenceCase):
    def test_three_role_fanout_valid_and_same_parent_siblings_allowed(self) -> None:
        manifests = self._three_roles()
        result = check_independence(manifests)
        self.assertEqual(result.status, EvidenceStatus.VALID)
        self.assertEqual(result.reason_code, "INDEPENDENCE_OK")
        for manifest in manifests.values():
            self.assertEqual(manifest["context_lineage"],
                             [self.parent_run_id])

        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.VALID)
        self.assertEqual(verdict.reason_code, "EVIDENCE_VALID")
        self.assertEqual(set(verdict.details["run_ids"]),
                         set(ROLES))
        self.assertEqual(
            verdict.details["manifest_sha256_by_role"],
            {role: data["evidence_sha256"]
             for role, data in manifests.items()})

    def test_chain_derivation_violation(self) -> None:
        impl, _ = self._create_run(
            "run-impl", "implementer", provider_id="p1",
            provider_session_id="s-impl")
        ver, _ = self._create_run(
            "run-ver", "verifier", provider_id="p2",
            provider_session_id="s-ver",
            context_lineage=[self.parent_run_id, "run-impl"])
        crit, _ = self._create_run(
            "run-crit", "self_critic", provider_id="p3",
            provider_session_id="s-crit")
        manifests = {
            "implementer": impl, "verifier": ver, "self_critic": crit}
        result = check_independence(manifests)
        self.assertEqual(result.status,
                         EvidenceStatus.INDEPENDENCE_VIOLATION)
        self.assertEqual(result.reason_code, "CHAIN_DERIVATION")

        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status,
                         EvidenceStatus.INDEPENDENCE_VIOLATION)
        self.assertEqual(verdict.reason_code, "CHAIN_DERIVATION")

    def test_proper_subsequence_rules(self) -> None:
        self.assertTrue(is_proper_subsequence(["p"], ["p", "q"]))
        self.assertTrue(is_proper_subsequence(["q"], ["p", "q"]))
        self.assertTrue(is_proper_subsequence(["p", "q"], ["p", "q", "r"]))
        self.assertFalse(is_proper_subsequence(["p"], ["p"]))
        self.assertFalse(is_proper_subsequence([], ["p"]))
        self.assertFalse(is_proper_subsequence(["p", "q"], ["p", "q"]))
        self.assertFalse(is_proper_subsequence(["q", "p"], ["p", "q"]))
        self.assertFalse(is_proper_subsequence(["p", "x"], ["p", "q"]))

    def test_same_run_id_and_same_provider_session_violations(self) -> None:
        impl, _ = self._create_run(
            "run-impl", "implementer", provider_id="p1",
            provider_session_id="s-1", write=False)
        # Same run_id across two role manifests -> violation in check_independence.
        ver_same_run = dict(
            impl, role_id="verifier", provider_id="p2",
            provider_session_id="s-2")
        ver_same_run = _reseal(ver_same_run)
        result = check_independence({
            "implementer": impl, "verifier": ver_same_run})
        self.assertEqual(result.status,
                         EvidenceStatus.INDEPENDENCE_VIOLATION)
        self.assertEqual(result.reason_code, "SAME_RUN_ID")

        # Same provider_session_id across roles -> violation.
        ver_same_session = dict(
            impl, run_id="run-ver", role_id="verifier",
            provider_id="p1", provider_session_id="s-1")
        ver_same_session = _reseal(ver_same_session)
        result = check_independence({
            "implementer": impl, "verifier": ver_same_session})
        self.assertEqual(result.status,
                         EvidenceStatus.INDEPENDENCE_VIOLATION)
        self.assertEqual(result.reason_code, "SAME_PROVIDER_SESSION")

        # End-to-end: same provider_session_id in real evidence dirs.
        self._create_run(
            "run-impl", "implementer", provider_id="p1",
            provider_session_id="shared-session")
        self._create_run(
            "run-ver", "verifier", provider_id="p2",
            provider_session_id="shared-session")
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root,
            ["implementer", "verifier"])
        self.assertEqual(verdict.status,
                         EvidenceStatus.INDEPENDENCE_VIOLATION)
        self.assertEqual(verdict.reason_code, "SAME_PROVIDER_SESSION")

    def test_missing_session_credential_is_unknown_never_valid(self) -> None:
        for sentinel in (None, "", "UNKNOWN"):
            with self.subTest(sentinel=sentinel):
                manifests = {}
                for index, role in enumerate(ROLES):
                    data, _ = self._create_run(
                        f"run-{role}-{index}", role,
                        provider_id=f"provider-{index}",
                        provider_session_id=sentinel)
                    manifests[role] = data
                result = check_independence(manifests)
                self.assertEqual(result.status, EvidenceStatus.UNKNOWN)
                self.assertEqual(result.reason_code,
                                 "SESSION_CREDENTIAL_UNAVAILABLE")
                verdict = verify_task_evidence(
                    self.task_id, self.evidence_root, list(ROLES),
                    task_context={"run_ids": {
                        role: manifests[role]["run_id"] for role in ROLES}})
                self.assertEqual(verdict.status, EvidenceStatus.UNKNOWN)
                self.assertNotEqual(verdict.status, EvidenceStatus.VALID)
                self.assertEqual(verdict.reason_code,
                                 "SESSION_CREDENTIAL_UNAVAILABLE")
                # Remove the extra evidence runs for the next sentinel.
                for role in ROLES:
                    rd = run_dir(self.evidence_root, self.task_id,
                                 manifests[role]["run_id"])
                    shutil.rmtree(rd)

    def test_one_missing_session_credential_is_unknown(self) -> None:
        impl, _ = self._create_run(
            "run-impl", "implementer", provider_id="p1",
            provider_session_id="s-1")
        ver, _ = self._create_run(
            "run-ver", "verifier", provider_id="p2",
            provider_session_id="UNKNOWN")
        result = check_independence({
            "implementer": impl, "verifier": ver})
        self.assertEqual(result.status, EvidenceStatus.UNKNOWN)
        self.assertEqual(result.reason_code,
                         "SESSION_CREDENTIAL_UNAVAILABLE")

    def test_session_fingerprint_formula(self) -> None:
        expected = hashlib.sha256(b"provider-a\x00sess-1").hexdigest()
        self.assertEqual(session_fingerprint("provider-a", "sess-1"), expected)
        self.assertEqual(
            session_fingerprint("provider-a", None),
            hashlib.sha256(b"provider-a\x00").hexdigest())
        self.assertNotEqual(session_fingerprint("provider-a", "sess-1"),
                            session_fingerprint("provider-b", "sess-1"))


# --------------------------------------------------------------------------- #
# verify_task_evidence negative matrix
# --------------------------------------------------------------------------- #
class TestVerifyTaskEvidence(_EvidenceCase):
    def test_valid_via_explicit_manifests_mapping_and_sequence(self) -> None:
        manifests = self._three_roles()
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            manifests=manifests)
        self.assertEqual(verdict.status, EvidenceStatus.VALID)
        self.assertFalse(verdict.details["fence_checked"])
        self.assertTrue(verdict.details["fence_skipped"])
        self.assertIn("skipped", verdict.details["fence_note"])

        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            manifests=list(manifests.values()))
        self.assertEqual(verdict.status, EvidenceStatus.VALID)

        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            manifests={role: manifests[role]["run_id"] for role in ROLES})
        self.assertEqual(verdict.status, EvidenceStatus.VALID)

    def test_missing_manifest_for_required_role(self) -> None:
        self._create_run("run-impl", "implementer",
                         provider_id="p1", provider_session_id="s-1")
        self._create_run("run-ver", "verifier",
                         provider_id="p2", provider_session_id="s-2")
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.MISSING)
        self.assertEqual(verdict.reason_code, "MANIFEST_MISSING")
        self.assertEqual(verdict.details["missing_roles"], ["self_critic"])

        # Missing manifest.json inside an otherwise present run directory.
        self._create_run("run-crit", "self_critic",
                         provider_id="p3", provider_session_id="s-3")
        crit_dir = run_dir(self.evidence_root, self.task_id, "run-crit")
        (crit_dir / "manifest.json").unlink()
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.MISSING)

        # Missing listed output file.
        self._create_run("run-crit", "self_critic",
                         provider_id="p3", provider_session_id="s-3")
        # The directory exists with an old manifest removed above; write a new
        # run instead so the run id is distinct.
        self._create_run("run-crit-2", "self_critic",
                         provider_id="p3", provider_session_id="s-3")
        (crit_dir / "manifest.json").write_text(
            (run_dir(self.evidence_root, self.task_id, "run-crit-2")
             / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8")
        # Copied manifest carries run-crit-2's run_id into run-crit's dir.
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)

    def test_missing_output_file_maps_to_missing(self) -> None:
        self._three_roles()
        (run_dir(self.evidence_root, self.task_id, "run-ver")
         / "output" / "result.txt").unlink()
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.MISSING)
        self.assertEqual(verdict.reason_code, "EVIDENCE_FILE_MISSING")

    def test_hash_mismatch_and_tampered_manifest_hash_invalid(self) -> None:
        manifests = self._three_roles()
        ver_dir = run_dir(self.evidence_root, self.task_id, "run-ver")
        (ver_dir / "output" / "result.txt").write_bytes(b"tampered\n")
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "OUTPUT_HASH_MISMATCH")

        (ver_dir / "output" / "result.txt").write_bytes(b"ok\n")
        data = self._read_manifest_json(ver_dir)
        data["evidence_sha256"] = "a" * 64
        self._write_manifest_raw(ver_dir, data)
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "EVIDENCE_SHA256_MISMATCH")

        # Unparseable manifest.json -> INVALID.
        (ver_dir / "manifest.json").write_text("{broken", encoding="utf-8")
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "MANIFEST_UNPARSEABLE")
        self.assertTrue(manifests)

    def test_valid_manifest_copied_into_another_run_dir_rejected(self) -> None:
        self._three_roles()
        source = run_dir(self.evidence_root, self.task_id, "run-ver")
        target = run_dir(self.evidence_root, self.task_id, "run-ver-copy")
        shutil.copytree(source, target)
        with self.assertRaises(EvidenceSchemaError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-ver-copy")
        self.assertEqual(caught.exception.reason_code, "RUN_DIR_MISMATCH")
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "RUN_DIR_MISMATCH")

    def test_manifest_for_other_task_in_directory_rejected(self) -> None:
        data, _ = self._create_run("run-other", "implementer",
                                   task_id="TASK-2")
        source = run_dir(self.evidence_root, "TASK-2", "run-other")
        target = run_dir(self.evidence_root, self.task_id, "run-other")
        shutil.copytree(source, target)
        with self.assertRaises(EvidenceSchemaError) as caught:
            read_manifest(self.evidence_root, self.task_id, "run-other")
        self.assertEqual(caught.exception.reason_code, "TASK_ID_MISMATCH")
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, ["implementer"])
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "TASK_ID_MISMATCH")

    def test_duplicate_run_id_in_manifest_list_invalid(self) -> None:
        manifests = self._three_roles()
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, ["implementer", "verifier"],
            manifests=[manifests["implementer"],
                       manifests["implementer"]])
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "DUPLICATE_RUN_ID")

    def test_empty_evidence_and_verification_payloads_not_valid(self) -> None:
        self.assertFalse(has_substantive_evidence({}, {}))
        self.assertFalse(has_substantive_evidence([], {"a": {}}))
        self.assertFalse(has_substantive_evidence("", None))
        self.assertTrue(has_substantive_evidence({"a": 1}, {}))

        result = validate_subagent_evidence({}, {"task_id": self.task_id})
        self.assertEqual(result.status, EvidenceStatus.INVALID)

        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, [], manifests={})
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "NO_REQUIRED_ROLES")

        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES), manifests={})
        self.assertEqual(verdict.status, EvidenceStatus.MISSING)

        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            task_context={"task_id": self.task_id,
                          "evidence": {}, "verification": {}})
        self.assertEqual(verdict.status, EvidenceStatus.MISSING)
        self.assertNotEqual(verdict.status, EvidenceStatus.VALID)
        self.assertTrue(verdict.details.get("evidence_payload_ignored"))

    def test_validate_subagent_evidence_task_and_role_binding(self) -> None:
        manifests = self._three_roles()
        impl = manifests["implementer"]
        good = validate_subagent_evidence(
            impl, {"task_id": self.task_id,
                   "required_roles": list(ROLES)})
        self.assertEqual(good.status, EvidenceStatus.VALID)
        self.assertEqual(good.manifest_sha256, impl["evidence_sha256"])
        self.assertFalse(good.details["fence_checked"])
        self.assertTrue(good.details["fence_skipped"])

        wrong_task = validate_subagent_evidence(
            impl, {"task_id": "TASK-2"})
        self.assertEqual(wrong_task.status, EvidenceStatus.INVALID)
        self.assertEqual(wrong_task.reason_code, "TASK_ID_MISMATCH")

        wrong_role = validate_subagent_evidence(
            impl, {"task_id": self.task_id,
                   "required_roles": ["verifier"]})
        self.assertEqual(wrong_role.status, EvidenceStatus.INVALID)
        self.assertEqual(wrong_role.reason_code, "ROLE_NOT_REQUIRED")


# --------------------------------------------------------------------------- #
# Optional advisory execution fence
# --------------------------------------------------------------------------- #
class TestExecutionFence(_EvidenceCase):
    def _fence(self, *, task_id: str | None = None, attempt_id: str = "A1",
               token: int = 1, run_id: str = "run-impl") -> ExecutionFenceContext:
        return ExecutionFenceContext(
            task_id=task_id or self.task_id,
            attempt_id=attempt_id,
            fencing_token=token,
            run_id=run_id,
        )

    def _snapshot(self, *, task_id: str | None = None,
                  attempt_id: str = "A1", token: int = 1,
                  fenced: bool = False, session_id: str = "run-impl",
                  max_token: int | None = None) -> dict:
        task = task_id or self.task_id
        snapshot: dict = {
            "attempts": {
                attempt_id: {
                    "id": attempt_id,
                    "task_id": task,
                    "fencing_token": token,
                    "fenced": fenced,
                    "session_id": session_id,
                    "outcome": None,
                    "ended_ts": None,
                },
            },
        }
        if max_token is not None:
            snapshot["task_max_token"] = {task: max_token}
        return snapshot

    def _context(self, snapshot=None, *, provider=None) -> dict:
        if provider is None:
            if snapshot is None:
                snapshot = self._snapshot()
            provider = lambda _root: snapshot  # noqa: E731
        return {
            "task_id": self.task_id,
            "coord_root": self.workspace,
            "snapshot_provider": provider,
        }

    def test_valid_fence_passes_and_is_recorded(self) -> None:
        self._three_roles()
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            task_context=self._context(),
            execution_fence=self._fence())
        self.assertEqual(verdict.status, EvidenceStatus.VALID)
        self.assertTrue(verdict.details["fence_checked"])
        self.assertEqual(verdict.details["fence_audit_tag"], "fence_verified")
        self.assertTrue(verdict.details["fence_verified"])

        impl = read_manifest(self.evidence_root, self.task_id, "run-impl")
        single = validate_subagent_evidence(
            impl, self._context(), execution_fence=self._fence())
        self.assertEqual(single.status, EvidenceStatus.VALID)
        self.assertTrue(single.details["fence_checked"])

    def test_stale_fencing_token_maps_to_invalid(self) -> None:
        self._three_roles()
        fenced_snapshot = self._snapshot(fenced=True)
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            task_context=self._context(fenced_snapshot),
            execution_fence=self._fence())
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "STALE_FENCING_TOKEN")

        stale_max = self._snapshot(max_token=2)
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            task_context=self._context(stale_max),
            execution_fence=self._fence())
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "STALE_FENCING_TOKEN")

        impl = read_manifest(self.evidence_root, self.task_id, "run-impl")
        single = validate_subagent_evidence(
            impl, self._context(fenced_snapshot), execution_fence=self._fence())
        self.assertEqual(single.status, EvidenceStatus.INVALID)
        self.assertEqual(single.reason_code, "STALE_FENCING_TOKEN")

    def test_wrong_task_and_unknown_attempt_map_to_stale_execution_fence(self) -> None:
        self._three_roles()
        wrong_task_fence = self._fence(task_id="TASK-OTHER")
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            task_context=self._context(),
            execution_fence=wrong_task_fence)
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "STALE_EXECUTION_FENCE")

        # Attempt recorded for another task in the ledger.
        other_task_snapshot = self._snapshot(task_id="TASK-OTHER")
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            task_context=self._context(other_task_snapshot),
            execution_fence=self._fence())
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "STALE_EXECUTION_FENCE")

        # Unknown attempt id.
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            task_context=self._context(),
            execution_fence=self._fence(attempt_id="A999"))
        self.assertEqual(verdict.status, EvidenceStatus.INVALID)
        self.assertEqual(verdict.reason_code, "STALE_EXECUTION_FENCE")

    def test_none_fence_is_skipped_and_noted(self) -> None:
        self._three_roles()
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES))
        self.assertEqual(verdict.status, EvidenceStatus.VALID)
        self.assertFalse(verdict.details["fence_checked"])
        self.assertTrue(verdict.details["fence_skipped"])
        self.assertIn("execution_fence not provided",
                      verdict.details["fence_note"])
        self.assertNotIn("fence_verified", verdict.details)

    def test_unverifiable_ledger_maps_to_unknown(self) -> None:
        self._three_roles()

        def broken_provider(_root):
            raise OSError("ledger unreadable")

        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            task_context=self._context(provider=broken_provider),
            execution_fence=self._fence())
        self.assertEqual(verdict.status, EvidenceStatus.UNKNOWN)
        self.assertEqual(verdict.reason_code, "FENCE_UNVERIFIABLE")

        # No ledger store locatable from coord_root.
        bare = self.tmp / "bare"
        bare.mkdir()
        verdict = verify_task_evidence(
            self.task_id, self.evidence_root, list(ROLES),
            task_context={"task_id": self.task_id, "coord_root": bare},
            execution_fence=self._fence())
        self.assertEqual(verdict.status, EvidenceStatus.UNKNOWN)
        self.assertEqual(verdict.reason_code, "FENCE_UNVERIFIABLE")

        impl = read_manifest(self.evidence_root, self.task_id, "run-impl")
        single = validate_subagent_evidence(
            impl, {"task_id": self.task_id, "coord_root": bare},
            execution_fence=self._fence())
        self.assertEqual(single.status, EvidenceStatus.UNKNOWN)
        self.assertEqual(single.reason_code, "FENCE_UNVERIFIABLE")


if __name__ == "__main__":
    unittest.main()
