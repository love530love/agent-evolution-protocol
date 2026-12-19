"""Read-only module CLI for command handoff and role briefs.

``python -m agent_evolution_protocol.federation.handoff_cli status`` and
``python -m agent_evolution_protocol.federation.handoff_cli brief`` expose the
two handoff modules to an operator or another agent without adding anything to
the main ``coord-*`` command surface (the skill manifest stays byte-identical).

This entry point only validates arguments and prints JSON. It never calls
``claim`` / ``volunteer`` / ``yield_role`` / ``takeover`` / ``register_role``:
all state changes stay with callers that deliberately invoke those functions.
It reads no collaboration area for ``brief`` (pure logic) and reads only the
handoff state file for ``status``. No subprocess, network, model call or
desktop input is involved.
"""
from __future__ import annotations

import argparse
import json


DEFAULT_ROOT = "coordination"


def build_parser() -> argparse.ArgumentParser:
    """Build the parser, keeping status and brief strictly side-effect free."""
    parser = argparse.ArgumentParser(
        description="只读：查看指挥权状态，或生成跨角色接手简报（JSON 输出）")
    subparsers = parser.add_subparsers(dest="command", required=True)

    status = subparsers.add_parser(
        "status", help="读取指挥权状态机并打印完整可复核的 JSON 状态")
    status.add_argument(
        "--root", default=DEFAULT_ROOT, metavar="DIR",
        help=f"协作根目录，默认 {DEFAULT_ROOT}；状态文件为 <root>/command_handoff/state.json")

    brief = subparsers.add_parser(
        "brief", help="由 role_contract 生成中性接手简报（不写文件、不授权、不执行）")
    brief.add_argument("--role", required=True, help="角色 id，如 commander / scout / github / builder")
    brief.add_argument("--from", dest="from_agent", required=True, help="交出方 agent 名（中性文本）")
    brief.add_argument("--to", dest="to_agent", required=True, help="接手方 agent 名（中性文本）")
    brief.add_argument("--reason", required=True, help="交接原因（中性文本，不得含路径或命令）")
    brief.add_argument("--fanout", action="store_true",
                       help="附加 Sub-Agent 裂变契约（subagent_fanout.required=false）")
    brief.add_argument("--require-fanout", action="store_true",
                       help="高难度任务：附加 subagent_fanout 且 required=true")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Dispatch a read-only subcommand; print its JSON result to stdout."""
    from . import command_handoff
    from ..coordination import role_contract

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            result = command_handoff.status(args.root)
        else:
            fanout = None
            if getattr(args, "require_fanout", False):
                fanout = {"required": True}
            elif getattr(args, "fanout", False):
                fanout = {"required": False}
            result = role_contract.handoff_brief(
                args.role,
                from_agent=args.from_agent,
                to_agent=args.to_agent,
                reason=args.reason,
                subagent_fanout=fanout,
            )
    except ValueError as exc:
        # Fail closed: a bad root/state or a brief carrying paths and shell
        # markers is an argument error, never a silently sanitised result.
        parser.error(str(exc))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
