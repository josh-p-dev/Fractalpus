"""Drop-in CLI command cell for ``fractalpus reachability``."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _load_gate_module() -> Any:
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "reachability_gate.py"
    spec = importlib.util.spec_from_file_location("reachability_gate", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load reachability_gate from {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "reachability",
        help="Run the fast (<2s) AST live-reachability hard-gate across fractalpus/",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root path (default: current directory).",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Git base ref for diff-aware mode (e.g. origin/main).",
    )
    parser.add_argument(
        "--changed-files",
        nargs="+",
        default=None,
        help="Explicit list of changed files for diff-aware mode.",
    )
    parser.add_argument(
        "--full-repo",
        action="store_true",
        help="Run in full-repo reporting mode.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail (exit 1) if any unreachable/violating modules exist.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output.",
    )
    parser.set_defaults(func=cmd_reachability)
    return parser


def cmd_reachability(args: argparse.Namespace) -> int:
    gate = _load_gate_module()
    report = gate.run_reachability_gate(
        repo_root=Path(args.repo_root),
        base=args.base,
        changed_files=args.changed_files,
        full_repo=args.full_repo,
        strict=args.strict,
    )
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(gate._format_text(report))

    if report["mode"] == "diff":
        return 0 if report["ok"] else 1
    if args.strict and not report["ok"]:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reachability")
    subparsers = parser.add_subparsers(dest="_cmd")
    cmd_parser = register_parser(subparsers)
    args = cmd_parser.parse_args(argv)
    return cmd_reachability(args)


COMMAND_SPEC = CommandSpec(
    name="reachability",
    help="Run the fast (<2s) AST live-reachability hard-gate across fractalpus/",
    register_parser=register_parser,
    handler=cmd_reachability,
    group="quality",
)


if __name__ == "__main__":
    raise SystemExit(main())
