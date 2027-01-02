"""CLI for disjoint headless Claude missions."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs
from fractalpus.smartscripts.s2_providers.claude_code import ClaudeCodeProvider

COMMAND_NAME = "claude-pool"
HELP = "Run disjoint headless Claude missions"


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(COMMAND_NAME, help=HELP)
    actions = parser.add_subparsers(dest="action", required=True)
    status = actions.add_parser(
        "status", help="Report local Claude CLI availability and CPU/RAM headroom"
    )
    explain = actions.add_parser(
        "explain", help="Explain claude-pool invariants, fencing, and Auto-Scar compilation"
    )
    run = actions.add_parser(
        "run",
        help="Dispatch a JSON manifest",
        description=(
            'Supply a JSON list or {"missions": [...]}. Each entry needs slot (or alias id / '
            'mission_id), mode, and prompt. cwd defaults to ".". Writable challenger missions also '
            "need owned_globs. Relative cwd and output_path use the current directory."
        ),
    )
    run.add_argument("--manifest", type=Path, required=True)
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate without dispatching or writing receipts",
    )
    audit = actions.add_parser("audit-pr", help="Audit the branch diff in a read-only pass")
    audit.add_argument("--cwd", type=Path, required=True)
    audit.add_argument("--base", default="origin/main")
    audit.add_argument("--effort", default="medium")
    for action in (status, explain, run, audit):
        action.add_argument("--json", action="store_true")
        action.set_defaults(func=cmd_claude_pool)
    return parser


def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    from fractalpus.claude_pool import (
        ClaudeMissionSpec,
        claude_pool_explain,
        claude_pool_status,
        run_claude_pool,
    )
    from fractalpus.claude_pool.dispatcher import parse_mission_spec

    if args.action == "status":
        provider = ClaudeCodeProvider()
        report = claude_pool_status()
        report["s2_provider"] = {
            "provider_id": provider.provider_id,
            "available": provider.is_available(cwd=Path.cwd()),
        }
        return report

    if args.action == "explain":
        provider = ClaudeCodeProvider()
        report = claude_pool_explain()
        report["s2_provider"] = {
            "provider_id": provider.provider_id,
            "available": provider.is_available(cwd=Path.cwd()),
        }
        return report

    if args.action == "audit-pr":
        if not re.fullmatch(r"\w[\w./-]*", args.base) or ".." in args.base:
            raise ValueError("Invalid base ref")
        base = subprocess.run(
            ["git", "merge-base", args.base, "HEAD"],
            check=False,
            cwd=args.cwd,
            capture_output=True,
            **headless_subprocess_kwargs(),
        )
        if base.returncode:
            raise ValueError(f"No merge base for {args.base} and HEAD in {args.cwd}")
        audit = ClaudeMissionSpec(
            slot="audit-pr",
            mode="audit",
            cwd=".",
            effort=args.effort,
            prompt=(
                f"Run git diff {args.base}...HEAD -- and audit the PR for correctness, "
                "regressions and missing tests. Cite exact file:line evidence. "
                "Report a failed diff explicitly."
            ),
        )
        return run_claude_pool([audit], repo_root=args.cwd)

    data = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    if isinstance(data, list):
        data = {"missions": data}
    if not isinstance(data, dict) or not isinstance(data.get("missions"), list):
        raise TypeError("Expected a JSON array of missions or an object with a missions array")
    return run_claude_pool(
        [parse_mission_spec(m, index=i) for i, m in enumerate(data["missions"])],
        repo_root=Path.cwd(),
        dry_run=args.dry_run,
        requested_concurrency=data.get("max_concurrency"),
    )


def cmd_claude_pool(args: argparse.Namespace) -> int:
    try:
        report = _dispatch(args)
    except (OSError, ValueError, TypeError) as exc:
        report = {"ok": False, "error": str(exc)}
    if args.action == "explain" and not args.json and report.get("ok"):
        s2_info = report.get("s2_provider") or {}
        cli_state = "available" if s2_info.get("available") else "not detected"
        print(f"WHAT: {report.get('what', '')}")
        print(f"HOW: {report.get('how', '')}")
        print(f"WHY: {report.get('why', '')}")
        print(f"CLAUDE CLI: {cli_state} ({s2_info.get('provider_id', 'claude_code')})")
        print(
            "USAGE: fractalpus claude-pool status | "
            "fractalpus claude-pool run --manifest <path> --dry-run"
        )
    elif args.json or "missions" not in report:
        print(json.dumps(report, indent=None if args.json else 2))
    else:
        for item in report["missions"]:
            state = "planned" if report["dry_run"] else "completed"
            print(f"{item['slot']}  {item.get('error', state)}  {item.get('output_path', '')}")
    return 0 if report["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name=COMMAND_NAME,
    help=HELP,
    register_parser=register_parser,
    handler=cmd_claude_pool,
    group="orchestration",
)
