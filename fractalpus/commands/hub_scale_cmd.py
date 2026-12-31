"""Self-registering CLI command cell for ``fractalpus hub-scale``.

Runs the Multi-Project Hub N-repo scale stress crucible (Issue #4981):
provisions N sterile temporary git repos, enrolls them concurrently into ONE
single-process ``MultiRepoAutopilotHub``, and verifies RSS delta, p95 tick
latency, zero timeouts, and cryptographic cross-repo isolation.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec

DEFAULT_REPO_COUNT: int = 20
DEFAULT_TICKS: int = 3
DEFAULT_MAX_RSS_DELTA_MB: float = 100.0
DEFAULT_MAX_P95_MS: float = 500.0


def _format_human_summary(report: dict[str, Any]) -> str:
    ok = bool(report.get("ok"))
    status = "PASS" if ok else "FAIL"
    lines = [
        f"hub-scale: {status}",
        f"  repos: {report.get('enrolled_count', 0)}/{report.get('repo_count', 0)} enrolled",
        f"  ticks: {report.get('ticks_executed', 0)} executed ({report.get('ticks_requested', 0)} passes)",
        (
            f"  rss_delta_mb: {report.get('rss_delta_mb')} / {report.get('max_rss_delta_mb')} "
            f"(before={report.get('rss_before_mb')}MB, after={report.get('rss_after_mb')}MB)"
        ),
        (
            f"  tick_latency_ms: p50={report.get('p50_tick_ms')} "
            f"p95={report.get('p95_tick_ms')}/{report.get('max_p95_ms')} "
            f"max={report.get('max_tick_ms')}"
        ),
        f"  timeouts: {report.get('timeouts', 0)}",
        f"  isolation_verified: {report.get('isolation_verified')}",
        f"  temp_cleaned: {report.get('temp_cleaned')}",
        f"  total_elapsed_ms: {report.get('total_elapsed_ms')}",
    ]
    if report.get("error"):
        lines.append(f"  error: {report['error']}")
    return "\n".join(lines)


def cmd_hub_scale(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.hub_scale_crucible import run_hub_scale_crucible

    report = run_hub_scale_crucible(
        repo_count=int(args.repos),
        ticks=int(args.ticks),
        max_rss_delta_mb=float(args.max_rss_delta_mb),
        max_p95_ms=float(args.max_p95_ms),
        keep_temp=bool(args.keep_temp),
    )
    if args.json_out:
        print(json.dumps(report, indent=2))
    else:
        print(_format_human_summary(report))
    return 0 if report.get("ok") else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "hub-scale",
        help="Run the Multi-Project Hub N-repo scale stress crucible.",
    )
    parser.add_argument(
        "--repos",
        type=int,
        default=DEFAULT_REPO_COUNT,
        help=f"Number of sterile temporary git repos to enroll (default: {DEFAULT_REPO_COUNT}).",
    )
    parser.add_argument(
        "--ticks",
        type=int,
        default=DEFAULT_TICKS,
        help=f"Number of round-robin hub tick passes to execute (default: {DEFAULT_TICKS}).",
    )
    parser.add_argument(
        "--max-rss-delta-mb",
        type=float,
        default=DEFAULT_MAX_RSS_DELTA_MB,
        help=f"Maximum allowed RSS delta in MB (default: {DEFAULT_MAX_RSS_DELTA_MB}).",
    )
    parser.add_argument(
        "--max-p95-ms",
        type=float,
        default=DEFAULT_MAX_P95_MS,
        help=f"Maximum allowed p95 tick latency in ms (default: {DEFAULT_MAX_P95_MS}).",
    )
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help="Keep the temporary crucible workspace after completion.",
    )
    parser.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        help="Emit the full crucible report as JSON.",
    )
    parser.set_defaults(func=cmd_hub_scale)
    return parser


COMMAND_SPEC = CommandSpec(
    name="hub-scale",
    help="Run the Multi-Project Hub N-repo scale stress crucible.",
    register_parser=register_parser,
    handler=cmd_hub_scale,
    group="autopilot",
)
