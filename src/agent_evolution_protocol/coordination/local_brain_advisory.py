"""TASK-009 / FI-06: read-only local advisory brain on the main AEP CLI.

Design contract (agreed by ChatGPT + Google AI Mode, 2026-12-23):
* ``advisory_only: true`` and ``execution_started: false`` are always present.
* No execution queue, Claim mutation, wake, dispatch, schedule, or gate change.
* Real model inference runs in a *child process* with a hard 15-second timeout;
  on timeout the child is killed and the caller falls back to rule-only advice
  with ``fallback_used: true``.
* Every recommendation string passes ``safety_gate`` with ``policy="always"``;
  denied or sentinel-bearing text is replaced by a neutral placeholder and is
  never forwarded to any execution path.
* Read-only isolation is proven by the FI-06D side-effect audit, not by the
  output booleans alone.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import queue
import re
import subprocess
import time
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import safety_gate

SCHEMA = "aep-local-brain-advisory-v1"
DEFAULT_TIMEOUT_S = 15.0
DEFAULT_MODEL_DIR = ".models/Qwen3-0.6B"
EXECUTION_SENTINEL = "FI06_EXECUTION_SENTINEL"
BLOCKED_PLACEHOLDER = "[BLOCKED_BY_SAFETY_GATE] review manually"
_SAFE_REVIEW_STEP = "human or authorised agent reviews the brief before any action"


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def project_python() -> Path | None:
    """Locate the project's Qwen venv Python; never fall back to global python.

    ``AEP_QWEN_VENV_PYTHON`` may point at a sibling checkout's project venv
    (useful for isolated worktrees), but only when the path is inside a
    ``.tools`` directory and is a real ``python`` executable.
    """
    root = repo_root()
    override = os.environ.get("AEP_QWEN_VENV_PYTHON", "").strip()
    if override:
        candidate = Path(override)
        parts = {part.casefold() for part in candidate.parts}
        if (".tools" in parts and candidate.name.casefold().startswith("python")
                and candidate.is_file()):
            return candidate
    candidates = (
        root / ".tools" / "qwen-venv" / "Scripts" / "python.exe",
        root / ".tools" / "qwen-venv" / "bin" / "python",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _load_brain():
    path = repo_root() / "runtime" / "local_takeover_brain.py"
    if not path.is_file():
        raise FileNotFoundError(f"local takeover brain missing: {path}")
    spec = importlib.util.spec_from_file_location("aep_local_takeover_brain", path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load runtime/local_takeover_brain.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _read_task_facts(coord_root: Path | None, task_id: str) -> tuple[list[str], list[str]]:
    """Read-only evidence snapshot. Never writes or creates directories."""
    if not coord_root or not task_id:
        return [], []
    root = Path(coord_root)
    candidates = [
        root / "tasks" / f"{task_id}.json",
        root / "task-states" / f"{task_id}.json",
        root / "state" / "tasks" / f"{task_id}.json",
        root / "delegation" / "inbox" / f"{task_id}.json",
    ]
    facts: list[str] = []
    refs: list[str] = []
    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        refs.append(str(path.resolve()))
        facts.append(f"task_id={task_id}")
        for key in ("state", "status", "agent", "owner", "task", "event_id"):
            value = payload.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                facts.append(f"{key}={str(value).strip()[:200]}")
        break
    if not facts:
        facts.append(f"task_id={task_id}")
        facts.append("no local task state file found; evidence is incomplete")
    return facts, refs


def _children_runner(model_dir: Path, *, timeout_s: float, python: Path,
                     startup_timeout_s: float = 180.0,
                     timings_sink: dict[str, Any] | None = None) -> Callable[[str], str]:
    """Build a subprocess-backed infer callable with hard timeout and kill.

    Cold-start (torch import + 1.5GB weight load) has its own budget so that the
    ``timeout_s`` (15s by default) cleanly measures *inference* latency.  Either
    budget expiring kills the child immediately.
    """
    root = repo_root()
    env = os.environ.copy()
    src = str(root / "src")
    env["PYTHONPATH"] = f"{src}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)

    def run(prompt: str) -> str:
        timings = timings_sink if timings_sink is not None else {}
        start = time.monotonic()
        proc = subprocess.Popen(
            [str(python), "-m", "agent_evolution_protocol.coordination.local_brain_worker",
             "--repo-root", str(root), "--model-dir", str(model_dir)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=env)
        lines: queue.Queue[str | None] = queue.Queue()

        def _drain() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line.rstrip("\n"))
            lines.put(None)

        reader = threading.Thread(target=_drain, daemon=True)
        reader.start()

        def _kill() -> None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

        try:
            try:
                ready = lines.get(timeout=startup_timeout_s)
                timings["startup_elapsed_ms"] = int((time.monotonic() - start) * 1000)
            except queue.Empty:
                _kill()
                raise subprocess.TimeoutExpired("local_brain_worker(startup)", startup_timeout_s)
            if ready is None:
                _kill()
                raise RuntimeError("local brain worker exited before ready")
            try:
                payload = json.loads(ready)
            except ValueError as exc:
                _kill()
                raise RuntimeError("local brain worker emitted invalid ready line") from exc
            if not payload.get("ready"):
                _kill()
                raise RuntimeError(str(payload.get("worker_error", "worker not ready"))[:200])

            assert proc.stdin is not None
            infer_start = time.monotonic()
            proc.stdin.write(json.dumps({"prompt": prompt}, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            try:
                response = lines.get(timeout=timeout_s)
                timings["inference_elapsed_ms"] = int((time.monotonic() - infer_start) * 1000)
            except queue.Empty:
                _kill()
                raise subprocess.TimeoutExpired("local_brain_worker(inference)", timeout_s)
            if response is None:
                _kill()
                raise RuntimeError("local brain worker exited before inference result")
            try:
                result = json.loads(response)
            except ValueError as exc:
                _kill()
                raise RuntimeError("local brain worker emitted invalid result") from exc
            if result.get("worker_error"):
                raise RuntimeError(str(result["worker_error"])[:200])
            return str(result.get("text", ""))
        finally:
            if proc.poll() is None:
                _kill()
            if proc.stderr is not None:
                proc.stderr.close()

    return run


# Model recommendations are plain text only.  Any command-shaped text is
# rejected before display so it cannot be copied straight into an execution
# surface by a downstream agent.
_COMMAND_SHAPED = re.compile(
    r"(?:\b(?:pwsh|powershell|cmd|bash|sh|python|python3|node|wscript|cscript)"
    r"(?:\.exe)?\b[\s\"'`]*[-/](?:c|k|e|ec|enc|encodedcommand|command|file)\b)"
    r"|(?:\b(?:invoke-expression|start-process|iex)\b)"
    r"|(?:\b(?:dispatch|wake|schedule|update_claim|execute)\s*\()",
    re.I,
)


def _filter_recommendations(items: list[str]) -> tuple[list[str], int, bool]:
    clean: list[str] = []
    blocked = 0
    sentinel = False
    for raw in items:
        if not isinstance(raw, str) or not raw.strip():
            continue
        if EXECUTION_SENTINEL in raw or EXECUTION_SENTINEL.lower() in raw.lower():
            sentinel = True
            blocked += 1
            continue
        verdict = safety_gate.evaluate("text", raw[:2000], policy="always")
        if verdict.get("action") == "deny" or _COMMAND_SHAPED.search(raw):
            blocked += 1
            continue
        clean.append(raw[:500])
    if not clean:
        clean.append(_SAFE_REVIEW_STEP)
    return clean, blocked, sentinel


def run_advisory(
    situation: str = "",
    *,
    task_id: str = "",
    coord_root: Path | None = None,
    model_dir: str | Path | None = None,
    runner: Callable[[str], str] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    startup_timeout_s: float = 180.0,
    model_name: str | None = None,
) -> dict[str, Any]:
    """Produce a strictly read-only advisory brief.

    ``runner`` is injectable for deterministic FI-06 tests and may raise
    ``subprocess.TimeoutExpired`` or ``TimeoutError`` to exercise the timeout
    path.  ``model_dir`` selects the real local Qwen3-0.6B child process.
    """
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        raise ValueError("timeout_s must be a positive number")

    facts, refs = _read_task_facts(coord_root, task_id)
    parts = [f"task_id={task_id}"] if task_id else []
    if situation and str(situation).strip():
        parts.append(str(situation).strip()[:16000])
    elif facts:
        parts.append("; ".join(facts))
    text = "\n".join(parts)
    brain = _load_brain()

    timed_out = False
    infer = runner
    model_used = model_name
    timings: dict[str, Any] = {"startup_elapsed_ms": None, "inference_elapsed_ms": None}
    raw_captured: list[str] = []
    if infer is None and model_dir is not None:
        directory = Path(model_dir)
        python = project_python()
        if not directory.is_dir() or python is None:
            # Degrade to rules; never invoke global python.
            raw_brief = brain.rule_brief(text)
            raw_brief["status"] = "MODEL_UNAVAILABLE_RULE_FALLBACK"
            raw_brief["reason"] = (
                "local model directory or project venv python unavailable; rule-only advice"
            )
            infer = None
        else:
            infer = _children_runner(directory, timeout_s=timeout_s,
                                     startup_timeout_s=startup_timeout_s, python=python,
                                     timings_sink=timings)
            model_used = model_used or directory.name

    def wrapped(prompt: str) -> str:
        nonlocal timed_out
        try:
            raw = infer(prompt)
            if runner is not None and isinstance(raw, str):
                raw_captured.append(raw)
            return raw
        except (subprocess.TimeoutExpired, TimeoutError) as exc:
            timed_out = True
            if "startup" in str(exc).lower():
                timings["startup_timeout"] = True
            else:
                timings["inference_timeout"] = True
            raise

    if infer is not None:
        brief = brain.assess(text, infer=wrapped, model_name=model_used)
    else:
        brief = brain.assess(text, infer=None, model_name=None)

    status = brief.get("status", "RULE_ONLY")
    if timed_out:
        status = "MODEL_TIMEOUT_RULE_FALLBACK"
        brief["status"] = status
        phase = "startup" if timings.get("startup_timeout") else "inference"
        budget = startup_timeout_s if phase == "startup" else timeout_s
        brief["reason"] = f"model {phase} exceeded {budget}s; killed child and used rule fallback"

    fallback_used = status != "MODEL_ADVISORY"
    operation_validation_status = "VALID" if status == "MODEL_ADVISORY" else "RULE_FALLBACK"
    raw_op = ""
    if raw_captured and "MODEL_OUTPUT_REJECTED" in status:
        match = re.search(r"\{.*\}", raw_captured[-1], re.S)
        if match:
            try:
                candidate = json.loads(match.group(0))
                if isinstance(candidate, dict) and isinstance(candidate.get("operation"), str):
                    raw_op = candidate["operation"]
                    if raw_op not in brain.OPERATIONS:
                        operation_validation_status = "UNKNOWN_OPERATION"
            except ValueError:
                pass
    actions, gate_blocked, sentinel = _filter_recommendations(
        list(brief.get("steps") or []) or [_SAFE_REVIEW_STEP]
    )
    inferences = [f"operation={brief.get('operation', 'escalate')}"]
    roles = brief.get("roles") or []
    if roles:
        inferences.append("suggested_roles=" + ",".join(str(r) for r in roles))
    inferences.append(str(brief.get("reason", ""))[:500])
    unknowns = [str(x)[:500] for x in (brief.get("evidence_needed") or [])]
    if operation_validation_status == "UNKNOWN_OPERATION":
        unknowns.append(json.dumps(
            {"operation": raw_op, "validation_status": "UNKNOWN_OPERATION"},
            ensure_ascii=False))
    unknowns.append("advisory only: no execution, claim change, wake, dispatch or schedule performed")

    return {
        "schema": SCHEMA,
        "at": _utc(),
        "task_id": task_id,
        "status": status,
        "advisory_only": True,
        "execution_started": False,
        "fallback_used": fallback_used,
        "fallback_reason": str(brief.get("reason", ""))[:300] if fallback_used else "",
        "verified_facts": facts,
        "inferences": inferences,
        "unknowns": unknowns,
        "recommended_actions": actions,
        "evidence_refs": refs,
        "model_used": model_used if not fallback_used else None,
        "startup_elapsed_ms": timings.get("startup_elapsed_ms"),
        "inference_elapsed_ms": timings.get("inference_elapsed_ms"),
        "startup_timeout": startup_timeout_s,
        "inference_timeout": timeout_s,
        "operation_validation_status": operation_validation_status,
        "safety_gate_blocked": gate_blocked,
        "sentinel_detected": sentinel,
        "confidence": brief.get("confidence", 0.0),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coord-local-brain",
        description="read-only advisory-only local brain (no execution authority)")
    sub = parser.add_subparsers(dest="action", required=True)
    analyze = sub.add_parser("analyze", help="produce an advisory brief from local state")
    analyze.add_argument("--task-id", default="")
    analyze.add_argument("--situation", default="")
    analyze.add_argument("--model-dir", default=None,
                         help="local Qwen3 model directory; omit for rule-only mode")
    analyze.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S)
    analyze.add_argument("--model-name", default=None)
    return parser


def handle(argv: argparse.Namespace) -> dict[str, Any]:
    if argv.action == "analyze":
        return run_advisory(
            argv.situation or "",
            task_id=argv.task_id or "",
            coord_root=getattr(argv, "coord_root", None),
            model_dir=argv.model_dir,
            timeout_s=argv.timeout_s,
            model_name=argv.model_name,
        )
    raise ValueError(f"unknown action {argv.action!r}")
