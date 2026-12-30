"""Drop-in CLI command cell for ``fractalpus blood status`` / ``blood-status``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import register_command

_HELP = "Report Pure-Blood (.blood) conversion coverage, telemetry, and regression gate status"


def _build_parser(name: str, subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        name,
        aliases=("blood-status",),
        help=_HELP,
        description=_HELP,
    )
    parser.add_argument(
        "subcommand",
        nargs="?",
        default="status",
        choices=("status",),
        help="Subcommand (default: status)",
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Repository root to audit")
    parser.add_argument("--ledger", type=Path, default=None, help="Override capability_ledger.jsonl path")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON report")
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Exit non-zero if the automated hot-path regression gate fails",
    )
    parser.add_argument(
        "--max-fallback-rate",
        type=float,
        default=0.10,
        help="Maximum allowed fallback rate per domain before flagging regression (default: 0.10)",
    )
    parser.add_argument(
        "--max-consecutive-degraded",
        type=int,
        default=3,
        help="Maximum allowed consecutive degraded events per domain (default: 3)",
    )
    parser.set_defaults(func=cmd_blood_status)
    return parser


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    return _build_parser("blood", subparsers)


def _format_human_report(report: dict[str, Any]) -> str:
    summary = report["summary"]
    gate = "PASS" if report["gate_passed"] else "FAIL"
    lines = [
        f"Blood Conversion Scorecard  gate={gate}",
        (
            f"  crates: {summary['compiled_crates']}/{summary['total_crates']} compiled "
            f"({summary['compilation_coverage_ratio']:.1%}), "
            f"active_native={summary['active_native_crates']}, "
            f"degraded={summary['degraded_crates']}"
        ),
        (
            f"  telemetry: ledger_present={report['ledger_present']} "
            f"events={report['terminal_event_count']} "
            f"domains={len(report['domains'])}"
        ),
    ]
    for norm_domain, metrics in report["domains"].items():
        lat = metrics["native_latency_ms"]
        p50 = f"{lat['p50_ms']:.2f}ms" if lat["p50_ms"] is not None else "n/a"
        p95 = f"{lat['p95_ms']:.2f}ms" if lat["p95_ms"] is not None else "n/a"
        speedup = f"{metrics['speedup_factor']:.2f}x" if metrics["speedup_factor"] is not None else "n/a"
        rss = f"{metrics['rss_savings_mb']:.2f}MB" if metrics["rss_savings_mb"] is not None else "n/a"
        lines.append(
            f"  domain {norm_domain}: calls={metrics['total_calls']} "
            f"hit={metrics['native_hit_rate']:.1%} p50={p50} p95={p95} "
            f"speedup={speedup} rss_saved={rss}"
        )
    if report["regressions"]:
        lines.append(f"  regressions ({len(report['regressions'])}):")
        for reg in report["regressions"]:
            lines.append(f"    [{reg['severity']}] {reg['domain']} ({reg['kind']}): {reg['message']}")
    return "\n".join(lines)


@register_command(
    name="blood",
    help=_HELP,
    aliases=("blood-status",),
    register_parser=register_parser,
    group="native",
)
def cmd_blood_status(args: argparse.Namespace) -> int:
    from fractalpus.telemetry.blood_conversion_audit import audit_blood_conversion

    report = audit_blood_conversion(
        args.repo_root,
        ledger_path=args.ledger,
        max_fallback_rate=args.max_fallback_rate,
        max_consecutive_degraded=args.max_consecutive_degraded,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_human_report(report))
    if args.fail_on_regression and not report["gate_passed"]:
        return 1
    return 0
