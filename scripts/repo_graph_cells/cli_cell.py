"""Layer 7: Argument parser, summary formatter, and CLI runner for repo_graph."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .constants_cell import emit_summary


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build and query the SQLite FTS5 repository code graph."
    )
    parser.add_argument("--repo", default=".", help="Repository root path (default: .)")
    parser.add_argument(
        "--db",
        default=None,
        help="Optional SQLite DB path (default: <repo>/.ops/cache/code_graph.db)",
    )
    parser.add_argument("--build", action="store_true", help="Perform a clean rebuild")
    parser.add_argument("--search", default=None, help="BM25F symbol search query")
    parser.add_argument(
        "--impact",
        nargs="+",
        default=None,
        help="Relative file paths for reverse-dependency impact",
    )
    parser.add_argument(
        "--impact-tests",
        nargs="+",
        default=None,
        help="Relative file paths for reverse-dependency impacted test discovery",
    )
    parser.add_argument("--callers", default=None, help="List callers for symbol")
    parser.add_argument("--callees", default=None, help="List callees for symbol")
    parser.add_argument("--limit", type=int, default=10, help="Search result limit")
    parser.add_argument("--max-depth", type=int, default=3, help="Impact BFS max depth")
    parser.add_argument("--json", action="store_true", help="Output results as JSON")
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    return parser


def _summarize_output(output: dict[str, object]) -> dict[str, int]:
    """Convert CLI output mapping to compact integer counts."""
    summary: dict[str, int] = {}
    for key, val in output.items():
        if isinstance(val, (list, dict)):
            summary[key] = len(val)
        elif isinstance(val, int) and not isinstance(val, bool):
            summary[key] = val
    return summary


def run_cli(repo_graph_cls: type[Any], argv: list[str] | None = None) -> int:
    """CLI entrypoint for building and querying :class:`RepoGraph`."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    repo_root = Path(args.repo).resolve()
    only_impact_tests = (
        args.db is None
        and args.impact_tests is not None
        and not args.build
        and args.search is None
        and args.impact is None
        and args.callers is None
        and args.callees is None
    )
    if args.db:
        graph = repo_graph_cls(args.db, repo_root=repo_root)
    elif only_impact_tests:
        graph = repo_graph_cls.open_for_impact(repo_root, persist=True)
    else:
        graph = repo_graph_cls.for_repo(repo_root)
    with graph:
        output: dict[str, object] = {}
        if args.build:
            output["built_files"] = graph.build(repo_root)
        if args.search is not None:
            hits = graph.search_bm25f(args.search, limit=args.limit)
            output["search"] = [
                {
                    "qual_id": h.qual_id,
                    "bm25_raw": h.bm25_raw,
                    "normalized": h.normalized,
                    "gap_top2": h.gap_top2,
                    "confidence": h.confidence,
                    "rel_path": h.rel_path,
                    "name": h.name,
                    "kind": h.kind,
                    "line": h.line,
                    "clarity": h.clarity,
                }
                for h in hits
            ]
        if args.impact is not None:
            output["impact"] = sorted(graph.impact(args.impact, max_depth=args.max_depth))
        if args.impact_tests is not None:
            if not graph.is_build_complete():
                graph.build(repo_root)
            res = graph.impact_tests(args.impact_tests, max_depth=args.max_depth)
            output["impacted_files"] = res["impacted_files"]
            output["impacted_tests"] = res["impacted_tests"]
            output["parse_errors"] = res["parse_errors"]
            output["max_depth"] = res["max_depth"]
        if args.callers is not None:
            output["callers"] = graph.callers(args.callers)
        if args.callees is not None:
            output["callees"] = graph.callees(args.callees)

        if not output:
            parser.print_help()
            return 1

        if args.summary:
            summary = _summarize_output(output)
            emit_summary(summary)
        elif args.json:
            print(json.dumps(output, indent=2))
        else:
            for key, val in output.items():
                print(f"{key}: {val}")
    return 0
