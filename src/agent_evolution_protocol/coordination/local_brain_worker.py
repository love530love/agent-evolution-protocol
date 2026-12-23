"""Isolated child process for local Qwen3 advisory inference (TASK-009).

Two-phase line protocol on stdin/stdout:
1. Load the local model, then emit ``{"ready": true}`` and flush.
2. Read one JSON-encoded prompt line, run one inference, emit one JSON-encoded
   ``{"text": "..."}`` line and exit.

It never imports coordination state, never writes files, and never executes a
tool.  The parent kills this process when either the cold-start budget or the
15-second inference budget expires.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path


def _load_takeover_brain(repo_root: Path):
    module_path = repo_root / "runtime" / "local_takeover_brain.py"
    if not module_path.is_file():
        raise FileNotFoundError(f"local takeover brain missing: {module_path}")
    spec = importlib.util.spec_from_file_location("aep_local_takeover_brain", module_path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load runtime/local_takeover_brain.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="isolated local advisory inference worker")
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--max-new-tokens", type=int, default=320)
    args = parser.parse_args(argv)

    try:
        brain = _load_takeover_brain(Path(args.repo_root))
        infer = brain.local_infer_factory(args.model_dir, max_new_tokens=args.max_new_tokens)
        sys.stdout.write(json.dumps({"ready": True}) + "\n")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            return 2
        prompt = json.loads(line)["prompt"]
        text = infer(prompt)
        sys.stdout.write(json.dumps({"text": text}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 0
    except Exception as exc:  # noqa: BLE001 - structured diagnostic, never a traceback
        sys.stdout.write(json.dumps({"worker_error": f"{type(exc).__name__}: {exc}"},
                                    ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
