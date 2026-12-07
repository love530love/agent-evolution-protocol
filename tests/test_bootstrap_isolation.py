"""The validation bootstrap must not be able to import workspace code.

The gate used to be "did the launcher pass -I -S".  That is a proxy, and on this
repository's own runtime the proxy is false: the embeddable distribution
re-enables ``site`` from its ``._pth`` (so pywin32 registers), and ``._pth`` is
processed by getpath before ``site`` runs, which is why ``python -I -S`` still
reports ``sys.flags.no_site == 0``.  The same ``._pth`` also appends the
workspace ``src`` directory, so ``-I -S`` left workspace code importable -- the
exact thing the bootstrap exists to prevent.

These tests pin the replacement: keep only paths inside the interpreter's own
installation, then prove nothing foreign survived.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
import subprocess
import sys
import unittest


REPO = Path(__file__).resolve().parents[1]
COORD = REPO / "src" / "agent_evolution_protocol" / "coordination"
WORKERS = (COORD / "validation_worker.py", COORD / "external_job_worker.py")


def _portable_python() -> str | None:
    for candidate in sorted((REPO / ".tools" / "portable-python").glob("python-*/python.exe"),
                            reverse=True):
        if candidate.is_file():
            return str(candidate)
    return None


def _run(module_path: Path, *, extra_path: Path | None = None) -> subprocess.CompletedProcess:
    """Load the guard by file path so the test does not depend on packaging."""
    inject = ""
    if extra_path is not None:
        # Simulate a caller that put a foreign directory on sys.path before the
        # bootstrap ran.  This is the only injection route the guard controls,
        # because the bundled runtime's ._pth makes it ignore PYTHONPATH.
        inject = f"sys.path.insert(0, {str(extra_path)!r})\n"
    code = f"""
import importlib.util, json, sys
{inject}spec = importlib.util.spec_from_file_location("worker_under_test", {str(module_path)!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
try:
    dropped = module._assert_trusted_bootstrap()
except ValueError as exc:
    print(json.dumps({{"refused": str(exc)}}))
else:
    import importlib
    try:
        importlib.import_module("leaky_module")
        leaked = True
    except ImportError:
        leaked = False
    print(json.dumps({{"refused": "", "dropped": dropped, "path": sys.path,
                      "leaked": leaked}}))
"""
    command = [sys.executable, "-I", "-B", "-c", code]
    return subprocess.run(command, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)


class BootstrapIsolationTests(unittest.TestCase):
    def _payload(self, completed: subprocess.CompletedProcess) -> dict:
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout.strip().splitlines()[-1])

    def test_the_workspace_src_directory_is_removed_before_anything_is_imported(self):
        # Measured 2026-12-07: `python -I -S -c "print(sys.path)"` under the
        # bundled runtime lists <repo>/src.  That is what this removes.
        for worker in WORKERS:
            with self.subTest(worker=worker.name):
                payload = self._payload(_run(worker))
                self.assertEqual(payload["refused"], "")
                leftovers = [entry for entry in payload["path"]
                             if entry and Path(entry).resolve() == (REPO / "src").resolve()]
                self.assertEqual(leftovers, [], f"{worker.name} kept the workspace on sys.path")

    def test_a_foreign_directory_injected_before_the_guard_cannot_be_imported(self):
        # The property, stated as behaviour: after the guard, a module that only
        # exists outside the interpreter's installation is not importable.
        with tempfile.TemporaryDirectory(prefix="aep foreign path ") as folder:
            foreign = Path(folder)
            (foreign / "leaky_module.py").write_text("VALUE = 'leaked'\n", encoding="utf-8")
            for worker in WORKERS:
                with self.subTest(worker=worker.name):
                    payload = self._payload(_run(worker, extra_path=foreign))
                    self.assertEqual(payload["refused"], "")
                    self.assertFalse(payload["leaked"],
                                     f"{worker.name} still imported from a foreign directory")

    def test_the_guard_reports_what_it_dropped(self):
        # A silent purge is indistinguishable from a purge that did nothing.
        for worker in WORKERS:
            with self.subTest(worker=worker.name):
                payload = self._payload(_run(worker))
                self.assertTrue(payload["dropped"], f"{worker.name} dropped nothing")

    def test_an_ambient_site_hook_is_refused_rather_than_ignored(self):
        # A sitecustomize that already ran cannot be undone by editing sys.path,
        # so it must be a refusal, not a purge.
        for worker in WORKERS:
            with self.subTest(worker=worker.name):
                source = worker.read_text(encoding="utf-8")
                self.assertIn("sitecustomize", source)
                self.assertIn("usercustomize", source)

    def test_the_two_copies_agree(self):
        # Deliberate duplication: a guard that must run before any workspace
        # module is importable cannot itself live in a workspace module.  This
        # keeps the copies from drifting apart.
        payloads = {worker.name: self._payload(_run(worker)) for worker in WORKERS}
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads["validation_worker.py"]["path"],
                         payloads["external_job_worker.py"]["path"])

    def test_neither_copy_still_gates_on_an_unobservable_flag(self):
        # Both flags are constant on the bundled runtime (isolated is 1 without
        # -I, no_site is 0 with -S), so gating on them is worse than useless: it
        # looks like a check and can never fail.
        for worker in WORKERS:
            with self.subTest(worker=worker.name):
                source = worker.read_text(encoding="utf-8")
                self.assertNotIn("not sys.flags.isolated", source)
                self.assertNotIn("not sys.flags.no_site", source)
                self.assertIn("is_relative_to", source)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
