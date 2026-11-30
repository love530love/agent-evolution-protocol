"""A promised deliverable is a fact about this filesystem, or it is nothing.

Each test fixes one way the morning-after question -- "is the result here, and
is it the one we asked for?" -- can be answered wrong, and checks that the
verifier reports the honest status instead of a flattering one.
"""
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from agent_evolution_protocol.coordination import result_contract


def _write(root: Path, name: str, data: bytes) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _contract(*items):
    return {"schema": result_contract.SCHEMA, "deliverables": list(items)}


class VerifiedDeliverableTests(unittest.TestCase):
    def test_file_matching_declared_hash_is_verified(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = b"final report\n"
            _write(root, "out/report.md", data)
            report = result_contract.verify(
                _contract({"path": "out/report.md",
                           "sha256": "sha256:" + sha256(data).hexdigest()}),
                root=root)
            self.assertTrue(report["verified"])
            item = report["deliverables"][0]
            self.assertEqual(item["status"], result_contract.VERIFIED)
            self.assertEqual(item["bytes"], len(data))
            self.assertEqual(report["counts"], {"total": 1, "verified": 1, "failed": 0})

    def test_json_keys_and_minimum_size_are_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _write(root, "out/result.json", json.dumps({"status": "ok", "items": [1]}).encode())
            report = result_contract.verify(
                _contract({"path": "out/result.json", "required_keys": ["status", "items"],
                           "min_bytes": 4}), root=root)
            self.assertTrue(report["verified"])

    def test_undeclared_hash_still_reports_the_observed_digest(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = b"artifact"
            _write(root, "artifact.bin", data)
            report = result_contract.verify(_contract({"path": "artifact.bin"}), root=root)
            self.assertTrue(report["verified"])
            self.assertEqual(report["deliverables"][0]["sha256"],
                             "sha256:" + sha256(data).hexdigest())

    def test_absolute_path_is_checked_where_it_points(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = _write(root, "elsewhere/deep.txt", b"x")
            report = result_contract.verify(_contract({"path": str(target)}), root=root / "out")
            self.assertTrue(report["verified"])


class FailedDeliverableTests(unittest.TestCase):
    def test_missing_file_is_not_a_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            report = result_contract.verify(_contract({"path": "out/none.md"}), root=folder)
            self.assertFalse(report["verified"])
            self.assertEqual(report["deliverables"][0]["status"], result_contract.MISSING)

    def test_directory_is_not_a_regular_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "out").mkdir()
            report = result_contract.verify(_contract({"path": "out"}), root=root)
            self.assertEqual(report["deliverables"][0]["status"], result_contract.NOT_A_FILE)

    def test_hash_mismatch_reports_both_digests(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = b"actual content"
            _write(root, "report.md", data)
            report = result_contract.verify(
                _contract({"path": "report.md", "sha256": "a" * 64}), root=root)
            item = report["deliverables"][0]
            self.assertEqual(item["status"], result_contract.HASH_MISMATCH)
            self.assertEqual(item["declared"]["sha256"], "sha256:" + "a" * 64)
            self.assertEqual(item["sha256"], "sha256:" + sha256(data).hexdigest())

    def test_oversized_minimum_and_missing_keys_fail_honestly(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _write(root, "small.json", b"{}")
            _write(root, "result.json", json.dumps({"status": "ok"}).encode())
            small = result_contract.verify(
                _contract({"path": "small.json", "min_bytes": 10}), root=root)
            self.assertEqual(small["deliverables"][0]["status"], result_contract.TOO_SMALL)
            keys = result_contract.verify(
                _contract({"path": "result.json", "required_keys": ["status", "items"]}), root=root)
            item = keys["deliverables"][0]
            self.assertEqual(item["status"], result_contract.KEYS_MISSING)
            self.assertEqual(item["missing_keys"], ["items"])

    def test_non_json_file_cannot_satisfy_required_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _write(root, "notjson.txt", b"plain text")
            report = result_contract.verify(
                _contract({"path": "notjson.txt", "required_keys": ["status"]}), root=root)
            self.assertEqual(report["deliverables"][0]["status"], result_contract.INVALID_JSON)


class ContractValidationTests(unittest.TestCase):
    def test_unknown_fields_are_rejected_instead_of_ignored(self):
        with self.assertRaises(ValueError):
            result_contract.normalize({"schema": result_contract.SCHEMA,
                                       "deliverables": [{"path": "a", "weight": 2}]})
        with self.assertRaises(ValueError):
            result_contract.normalize({"schema": result_contract.SCHEMA,
                                       "deliverables": [{"path": "a"}], "extra": True})

    def test_empty_or_malformed_contracts_never_verify(self):
        for value in (None, [], {}, {"schema": "other", "deliverables": [{"path": "a"}]},
                      {"schema": result_contract.SCHEMA, "deliverables": []},
                      {"schema": result_contract.SCHEMA, "deliverables": [{"path": " "}]},
                      {"schema": result_contract.SCHEMA, "deliverables": [{"path": "a", "sha256": "xyz"}]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                result_contract.verify(value)

    def test_mixed_mission_deliverables_become_one_contract(self):
        contract = result_contract.from_mission(
            {"deliverables": ["out/report.md", {"path": "out/result.json", "required_keys": ["status"]}]})
        self.assertEqual([row["path"] for row in contract["deliverables"]],
                         ["out/report.md", "out/result.json"])
        self.assertEqual(contract["deliverables"][1]["required_keys"], ["status"])


if __name__ == "__main__":
    unittest.main()
