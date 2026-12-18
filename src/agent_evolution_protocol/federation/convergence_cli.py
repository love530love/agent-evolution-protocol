"""Read-only module CLI for the CONVERGE primitive.

``python -m agent_evolution_protocol.federation.convergence_cli run --claims <file>``
feeds independent agent claims to the pure ``convergence.converge`` function and
prints the JSON envelope.  It intentionally does NOT add anything to the main
``coord-*`` command surface (the skill manifest stays byte-identical).

This entry point only reads a JSON file of claims, validates arguments and
prints JSON.  It never adopts a result, authenticates an agent, writes to the
collaboration area, launches a subprocess, calls a model or touches the desktop.
All authority to act on the output stays with the caller.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import convergence


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="只读：汇总多 agent 断言，定位矛盾，产出判别实验问题（adopted 恒空）")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser(
        "run", help="从 JSON 文件读取 claims，运行 CONVERGE 并把结果打印为 JSON")
    run.add_argument(
        "--claims", required=True, metavar="FILE",
        help="JSON 文件：数组，每项含 agent/proposition/value/evidence（及可选 note）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        path = Path(args.claims)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            parser.error("claims file must contain a JSON array")
            return 2
        result = convergence.converge(raw)
    except (OSError, ValueError) as exc:
        # Fail closed: malformed file or invalid claim is an argument error,
        # never a silently sanitised partial result.
        parser.error(str(exc))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
