"""Regression guard: the local-model launcher must never use global python.

The project convention is explicit: torch/transformers are installed only in
the project-local virtual environment.  A bare ``python`` in the launcher would
silently pick up a global interpreter without those packages (or, worse, a
different CUDA build), so the launcher fails closed instead.
"""
from __future__ import annotations

import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "run-local-model.ps1"
PROJECT_PYTHON = ROOT / ".tools" / "qwen-venv" / "Scripts" / "python.exe"


class LocalModelLauncherTests(unittest.TestCase):
    def test_launcher_references_project_python_only(self):
        text = LAUNCHER.read_text(encoding="utf-8")
        self.assertNotIn("& python ", text)
        self.assertIn(".tools\\qwen-venv\\Scripts\\python.exe", text)
        self.assertIn("refusing to use global python", text)

    def test_launcher_checks_cuda_before_interpreter(self):
        text = LAUNCHER.read_text(encoding="utf-8")
        self.assertLess(
            text.index("CUDA/NVIDIA was not detected"),
            text.index("Project-local Python not found"),
        )

    def test_launcher_exposes_project_src_with_restore(self):
        text = LAUNCHER.read_text(encoding="utf-8")
        self.assertIn("PYTHONPATH", text)
        self.assertIn('Join-Path $repo "src"', text)
        self.assertIn("finally", text)
        self.assertIn("$env:PYTHONPATH = $priorPythonPath", text)

    @unittest.skipUnless(PROJECT_PYTHON.is_file(), "project venv not installed")
    def test_project_python_exists(self):
        self.assertTrue(PROJECT_PYTHON.is_file())


if __name__ == "__main__":
    unittest.main()
