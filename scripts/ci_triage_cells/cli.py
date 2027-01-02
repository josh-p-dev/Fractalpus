"""CLI parser, Markdown formatter, and entrypoint for 3-Gear CI Failure Triage."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .graveyard_store import ingest_failure_to_graveyard
from .pipeline import classify_failure


def format_markdown(result: dict[str, Any]) -> str:
    """Format a triage result dictionary as a ready-to-launch Markdown sniper brief."""
    brief = result.get("sniper_brief", {})
    anchors = result.get("anchors") or []
    anchor_lines = "\n".join(f"- `{anchor}`" for anchor in anchors) if anchors else "- *(none detected)*"
    snippet = result.get("evidence_snippet") or "(empty)"
    launch_command = brief.get("launch_command", "fractalpus bus launch-sniper")
    prescription = str(result.get("fix_prescription") or "").strip()

    lines = [
        f"# {brief.get('title', 'CI Failure Triage')}",
        "",
        f"- **Engine:** `{result.get('engine', 'unknown')}`",
        f"- **Failure Class:** `{result.get('failure_class', 'unknown')}`",
        f"- **Family ID:** `{result.get('family_id', 'unknown')}`",
        f"- **Confidence:** `{result.get('confidence', 0.0):.2f}`",
        f"- **Matched Rule:** `{result.get('matched_rule', 'unknown')}`",
        f"- **Reason:** {result.get('reason', '')}",
        "",
        "## Anchors",
        anchor_lines,
        "",
        "## Evidence",
        "```text",
        snippet,
        "```",
    ]
    if prescription:
        lines.extend(["", "## S2 Fix Prescription", prescription])
    lines.extend(
        [
            "",
            "## Verification",
            "```bash",
            str(result.get("verification_command", "pytest")),
            "```",
            "",
            "## Launch Sniper",
            "```bash",
            launch_command,
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="3-Gear Composable CI failure triage (S0 facts -> S1 Jev -> S2 OpenRouter)."
    )
    parser.add_argument(
        "input_file",
        nargs="?",
        help="Path to the CI failure log or JSON report.",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read CI failure input from standard input.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        dest="output_format",
        help="Output format (default: json).",
    )
    parser.add_argument(
        "--output",
        help="Optional path to write the rendered output.",
    )
    parser.add_argument(
        "--check-name",
        default="",
        help="Optional failing CI check name.",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "live", "offline"),
        default="auto",
        help="Triage mode: auto (default, live when keys present), live (fail if no keys), or offline (S0 only).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Shorthand for --mode offline (deterministic S0 facts only).",
    )
    parser.add_argument(
        "--max-exploration-turns",
        type=int,
        default=None,
        help="Optional max read-only exploration turns for S2 synthesis.",
    )
    parser.add_argument(
        "--ingest-graveyard",
        action="store_true",
        help="Ingest the classified failure into <repo-root>/.ops/graveyard.jsonl and compile the scar index.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root for architectural context and .ops/graveyard.jsonl (default: cwd).",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    classify_fn: Callable[..., dict[str, Any]] | None = None,
    ingest_fn: Callable[..., dict[str, Any]] | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.input_file and args.stdin:
        print("Error: specify either input_file or --stdin, not both.", file=sys.stderr)
        return 2

    if not args.input_file and not args.stdin:
        print("Error: provide an input_file or pass --stdin.", file=sys.stderr)
        return 2

    if args.stdin:
        raw_text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    else:
        path = Path(args.input_file)
        if not path.exists():
            print(f"Error: input file does not exist: {path}", file=sys.stderr)
            return 2
        raw_text = path.read_text(encoding="utf-8", errors="replace")

    repo_root = Path(args.repo_root) if args.repo_root else Path.cwd()
    do_classify = classify_fn if classify_fn is not None else classify_failure
    result = do_classify(
        raw_text,
        mode=args.mode,
        offline=args.offline,
        check_name=args.check_name,
        repo_root=repo_root,
        max_exploration_turns=args.max_exploration_turns,
    )
    if args.ingest_graveyard:
        do_ingest = ingest_fn if ingest_fn is not None else ingest_failure_to_graveyard
        ingestion = do_ingest(result, raw_text, repo_root)
        result["ingestion"] = ingestion

    if args.output_format == "markdown":
        rendered = format_markdown(result)
    else:
        rendered = json.dumps(result, indent=2) + "\n"

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)

    return 0
