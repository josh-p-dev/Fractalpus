"""Cellular CLI command cell for the anti-mock tautology & anti-cement gate."""

from __future__ import annotations

from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.quality.anti_mock_tautology_gate import (
    format_text_report,
    run_anti_mock_gate,
)


def register_parser(subparsers: Any) -> Any:
    """Register the ``anti-mock-gate`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "anti-mock-gate",
        help="Run AST anti-cement, anti-mock-tautology (TDD_THEATER), and invented-cap PR gate.",
    )
    parser.add_argument(
        "--files",
        nargs="+",
        default=None,
        help="Explicit Python files to scan",
    )
    parser.add_argument(
        "--changed-files",
        nargs="+",
        default=None,
        help="Changed file paths to filter and scan",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Git base ref for diff scanning",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit structured JSON report",
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="Output format (json or text)",
    )
    parser.set_defaults(func=cmd_anti_mock_gate)
    return parser


def cmd_anti_mock_gate(args: Any) -> int:
    """Execute the anti-mock tautology gate and print the formatted report."""
    report = run_anti_mock_gate(
        repo_root=getattr(args, "repo_root", "."),
        files=getattr(args, "files", None),
        changed_files=getattr(args, "changed_files", None),
        base_ref=getattr(args, "base", None),
    )
    if getattr(args, "json_output", False) or getattr(args, "format", "json") == "json":
        print(report.to_json(indent=2))
    else:
        print(format_text_report(report))
    return report.exit_code()


COMMAND_SPEC = CommandSpec(
    name="anti-mock-gate",
    help="Run AST anti-cement, anti-mock-tautology (TDD_THEATER), and invented-cap PR gate.",
    register_parser=register_parser,
    handler=cmd_anti_mock_gate,
    group="quality",
)
