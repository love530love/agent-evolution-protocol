import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from agent_evolution_protocol.coordination import improvement as gate


class ImprovementTests(unittest.TestCase):
    def test_lifecycle_and_guards(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            evidence = root / "test.txt"
            evidence.write_text("baseline and test", encoding="utf-8")
            request = dict(author="author", change="fix", acceptance="tests pass",
                           rollback="restore old version", scope="sandbox", evidence=[str(evidence)])
            proposal = gate.propose(root, request)
            identity = proposal["id"]
            self.assertEqual(identity, gate.propose(root, request)["id"])
            def move(state, actor, kind=None):
                return gate.advance(root, identity, state=state, actor=actor,
                                    evidence=[str(evidence)], note="verified in sandbox",
                                    reviewer_kind=kind)
            with self.assertRaises(ValueError):
                move("ADOPTED", "author")
            move("VALIDATED", "validator")
            with self.assertRaises(ValueError):
                move("REVIEWED", "validator")
            with self.assertRaises(ValueError):
                move("REVIEWED", "reviewer")          # a name alone is not a review
            move("REVIEWED", "reviewer", "human")
            move("TRIAL", "operator")
            move("ADOPTED", "operator")
            evidence.write_text("changed", encoding="utf-8")
            final = move("ROLLED_BACK", "operator")
            self.assertFalse(final["deployment_performed"])
            with self.assertRaises(ValueError):
                move("TRIAL", "operator")

    def test_tampering_and_invalid_identity(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(ValueError):
                gate.status(root, "../outside")
            evidence = root / "proof"
            evidence.write_text("ok")
            row = gate.propose(root, dict(author="a", change="b", acceptance="c",
                               rollback="d", scope="e", evidence=[str(evidence)]))
            evidence.write_text("edited")
            with self.assertRaises(ValueError):
                gate.advance(root, row["id"], state="VALIDATED", actor="v",
                             evidence=[str(evidence)], note="test")
            path = root / "improvements" / row["id"] / "000000.json"
            path.write_text(path.read_text().replace('"PROPOSED"', '"ADOPTED"'))
            with self.assertRaises(ValueError):
                gate.status(root, row["id"])


class ReviewerKindTests(unittest.TestCase):
    """A different actor name is not a second opinion.

    ``advance`` already refused a reviewer whose name appeared earlier, which a
    script satisfies by passing a different string.  These tests pin the field
    that records what kind of review actually happened, and the three-way
    distinction between "scripted", "not scripted" and "cannot be proven".
    """

    def _proposal(self, root):
        evidence = root / "proof.txt"
        evidence.write_text("baseline", encoding="utf-8")
        identity = gate.propose(root, dict(author="author", change="fix", acceptance="tests",
                                          rollback="restore", scope="sandbox",
                                          evidence=[str(evidence)]))["id"]
        gate.advance(root, identity, state="VALIDATED", actor="validator",
                     evidence=[str(evidence)], note="validated")
        return identity, str(evidence)

    def test_reviewed_without_a_kind_is_refused(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            identity, evidence = self._proposal(root)
            with self.assertRaises(ValueError) as caught:
                gate.advance(root, identity, state="REVIEWED", actor="reviewer",
                             evidence=[evidence], note="looks fine")
            self.assertIn("reviewer_kind", str(caught.exception))

    def test_an_unknown_kind_is_refused(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            identity, evidence = self._proposal(root)
            with self.assertRaises(ValueError):
                gate.advance(root, identity, state="REVIEWED", actor="reviewer",
                             evidence=[evidence], note="x", reviewer_kind="vibes")

    def test_a_kind_on_a_non_review_stage_is_refused(self):
        """Sprinkling the flag must not create a false impression of coverage."""
        with TemporaryDirectory() as temp:
            root = Path(temp)
            identity, evidence = self._proposal(root)
            gate.advance(root, identity, state="REVIEWED", actor="reviewer",
                         evidence=[evidence], note="reviewed", reviewer_kind="human")
            with self.assertRaises(ValueError):
                gate.advance(root, identity, state="TRIAL", actor="operator",
                             evidence=[evidence], note="x", reviewer_kind="scripted")

    def test_a_scripted_review_says_so_afterwards(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            identity, evidence = self._proposal(root)
            gate.advance(root, identity, state="REVIEWED", actor="fixture-reviewer",
                         evidence=[evidence], note="scripted exercise",
                         reviewer_kind="scripted")
            final = gate.status(root, identity)
            self.assertEqual(final["reviewer_kind"], "scripted")
            self.assertIs(final["scripted_review"], True)

    def test_an_independent_review_is_not_marked_scripted(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            identity, evidence = self._proposal(root)
            gate.advance(root, identity, state="REVIEWED", actor="reviewer",
                         evidence=[evidence], note="read the diff", reviewer_kind="agent-session")
            final = gate.status(root, identity)
            self.assertIs(final["scripted_review"], False)

    def test_a_review_recorded_before_the_field_existed_is_unknown(self):
        """Old journals must stay readable, and must not be guessed at."""
        with TemporaryDirectory() as temp:
            root = Path(temp)
            identity, evidence = self._proposal(root)
            gate.advance(root, identity, state="REVIEWED", actor="reviewer",
                         evidence=[evidence], note="legacy", reviewer_kind="human")
            # Simulate a journal written before this field existed by rewriting the
            # REVIEWED row without it and re-sealing the chain.
            folder = root / "improvements" / identity
            for path in sorted(folder.glob("*.json")):
                row = json.loads(path.read_text(encoding="utf-8"))
                if row["state"] != "REVIEWED":
                    continue
                row.pop("reviewer_kind", None)
                row.pop("sha256")
                row["sha256"] = gate._hash(row)
                path.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
            final = gate.status(root, identity)
            self.assertEqual(final["reviewer_kind"], "")
            self.assertIsNone(final["scripted_review"])
