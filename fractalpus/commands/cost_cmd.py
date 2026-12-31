"""Cellular CLI command: ``fractalpus cost``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.cascade import collect_cascade_telemetry
from fractalpus.commands import CommandSpec
from fractalpus.cost import (
    analyze_swarm_roi_forensics,
    compute_cascade_roi,
    format_cascade_cost_summary,
    format_swarm_roi_forensics_summary,
)
from fractalpus.cost_arbitrage import (
    VALID_SINCE_WINDOWS,
    collect_cost_arbitrage,
    format_cost_summary,
)
from fractalpus.native_cutover.ledger import summarize_native_ledger
from fractalpus.native_cutover.policy import (
    is_native_first_enabled,
    is_native_target_default_on,
)

DEFAULT_ASSUMPTIONS: tuple[str, ...] = (
    "S0 Blood native executions carry $0.00 marginal token cost; latency savings use per-target Python baseline ms defaults when no custom baseline is recorded.",
    "S1 Hosted Jev and S2a OpenRouter :floor costs reflect metered local .ops/ receipts only.",
    "S2b Swarm reflects orchestrated agent tier telemetry recorded in local receipts.",
)

UNMETERED_PROVIDERS: tuple[str, ...] = (
    "subscription_ide_turns",
    "external_unreceipted_api_calls",
)


def _build_s0_cutover_summary(repo_root: str | Path | None) -> dict[str, Any]:
    root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    ledger = summarize_native_ledger(root)
    return {
        "default_on": is_native_first_enabled(),
        "targets": {
            "bus": is_native_target_default_on("bus"),
            "autopilot": is_native_target_default_on("autopilot"),
            "hooks": is_native_target_default_on("hooks"),
        },
        "invoked": ledger.get("invoked", 0),
        "native_count": ledger.get("native_count", ledger.get("effective", 0)),
        "python_fallback_count": ledger.get("python_fallback_count", ledger.get("degraded", 0)),
        "fallback_reasons": dict(ledger.get("fallback_reasons") or {}),
        "total_saved_ms": ledger.get("total_saved_ms", 0.0),
        "by_target": dict(ledger.get("by_target") or {}),
    }


def _build_four_system_roi(
    cascade: dict[str, Any],
    roi: dict[str, Any],
    s0_cutover: dict[str, Any],
) -> dict[str, Any]:
    systems = cascade.get("systems") if isinstance(cascade.get("systems"), dict) else {}
    return {
        "s0_blood": {
            "label": "S0 Blood $0",
            "marginal_token_cost_usd": 0.0,
            "native_count": s0_cutover["native_count"],
            "python_fallback_count": s0_cutover["python_fallback_count"],
            "fallback_reasons": s0_cutover["fallback_reasons"],
            "total_saved_ms": s0_cutover["total_saved_ms"],
            "default_on_targets": s0_cutover["targets"],
        },
        "s1_hosted_jev": {
            "label": "S1 Hosted Jev",
            "telemetry": systems.get("s1_jev") or systems.get("jev") or {},
            "roi": roi.get("s1_jev") or {},
        },
        "s2a_openrouter_floor": {
            "label": "S2a OpenRouter :floor",
            "telemetry": systems.get("s2a_openrouter") or systems.get("openrouter") or {},
            "roi": roi.get("s2a_openrouter") or {},
        },
        "s2b_swarm": {
            "label": "S2b Swarm",
            "telemetry": systems.get("s2b_swarm") or systems.get("swarm") or {},
            "roi": roi.get("s2b_swarm") or {},
        },
    }


def _format_s0_cutover_section(report: dict[str, Any]) -> str:
    s0 = report["s0_cutover"]
    targets = s0["targets"]
    reasons = s0["fallback_reasons"]
    reason_str = ", ".join(f"{k}={v}" for k, v in sorted(reasons.items())) if reasons else "none"
    lines = [
        "",
        "Pure-Blood S0 Default-ON Cutover & 4-System ROI:",
        f"  default_on={s0['default_on']} (bus={targets['bus']}, autopilot={targets['autopilot']}, hooks={targets['hooks']})",
        f"  S0 Blood $0: native={s0['native_count']}, python_fallback={s0['python_fallback_count']}, saved_ms={s0['total_saved_ms']}, fallback_reasons={reason_str}",
        "  4-System Breakdown: S0 Blood $0 | S1 Hosted Jev | S2a OpenRouter :floor | S2b Swarm",
        f"  Assumptions: {' | '.join(report['assumptions'])}",
        f"  Unmetered Providers: {', '.join(report['unmetered_providers'])}",
    ]
    return "\n".join(lines)


def cmd_cost(args: argparse.Namespace) -> int:
    repo_root = getattr(args, "repo", None)
    since = str(getattr(args, "since", "all") or "all")
    report = collect_cost_arbitrage(repo_root=repo_root, since=since)
    cascade = collect_cascade_telemetry(
        repo_root=repo_root,
        since=since,
        jev_chain=report.get("jev_chain"),
    )
    roi = compute_cascade_roi(cascade)
    s0_cutover = _build_s0_cutover_summary(repo_root)
    report["cascade_telemetry"] = cascade
    report["roi"] = roi
    report["s0_cutover"] = s0_cutover
    report["four_system_roi"] = _build_four_system_roi(cascade, roi, s0_cutover)
    report["assumptions"] = list(DEFAULT_ASSUMPTIONS)
    report["unmetered_providers"] = list(UNMETERED_PROVIDERS)
    forensics_enabled = bool(getattr(args, "forensics", False))
    if forensics_enabled:
        report["swarm_roi_forensics"] = analyze_swarm_roi_forensics(
            repo_root=repo_root,
            since=since,
        )
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        base_out = format_cascade_cost_summary(report, base_summary=format_cost_summary(report))
        output = base_out + _format_s0_cutover_section(report)
        if forensics_enabled:
            output += "\n" + format_swarm_roi_forensics_summary(report["swarm_roi_forensics"])
        print(output)
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "cost",
        help="Show unified 4-system cascade cost arbitrage and ROI telemetry from .ops/ receipts.",
    )
    parser.add_argument(
        "--since",
        choices=VALID_SINCE_WINDOWS,
        default="all",
        help="Time window to aggregate (default: all).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Repository root directory to inspect (defaults to cwd).",
    )
    parser.add_argument(
        "--forensics",
        action="store_true",
        default=False,
        help="Include read-only swarm cost and shift-ROI forensics analysis.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON.",
    )
    parser.set_defaults(func=cmd_cost)
    return parser


COMMAND_SPEC = CommandSpec(
    name="cost",
    help="Show unified 4-system cascade cost arbitrage and ROI telemetry from .ops/ receipts.",
    register_parser=register_parser,
    handler=cmd_cost,
    group="observability",
)
