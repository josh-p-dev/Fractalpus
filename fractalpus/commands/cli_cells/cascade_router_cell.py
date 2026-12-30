"""Self-registering CLI cell for ``fractalpus cascade``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.routing.speculative_cascade import (
    ALL_SUBSTRATES,
    RISK_TIERS,
    CascadeRequest,
    ParetoMeter,
    SpeculativeCascadeRouter,
)


def _emit(payload: Any, *, as_json: bool, text_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        for line in text_lines:
            print(line)


def _parse_available_substrates(raw: str | None) -> tuple[str, ...]:
    if raw is None:
        return ALL_SUBSTRATES
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not items:
        raise ValueError("--available must specify at least one substrate ID.")
    unknown = [s for s in items if s not in ALL_SUBSTRATES]
    if unknown:
        raise ValueError(
            f"Unknown substrate(s): {', '.join(unknown)}. Valid: {', '.join(ALL_SUBSTRATES)}"
        )
    return items


def _handle_route(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    available = _parse_available_substrates(getattr(args, "available", None))
    req = CascadeRequest(
        task_id=str(args.task_id),
        prompt=str(args.prompt),
        risk_tier=str(args.risk_tier),
        deterministic_rule_match=bool(getattr(args, "deterministic", False)),
        safety_check=not bool(getattr(args, "no_safety_check", False)),
        semantic_ambiguity=float(getattr(args, "ambiguity", 0.0)),
        cross_subsystem_coupling=float(getattr(args, "coupling", 0.0)),
        touches_architecture=bool(getattr(args, "touches_architecture", False)),
        shared_contracts=bool(getattr(args, "shared_contracts", False)),
        requires_novel_design=bool(getattr(args, "requires_novel_design", False)),
        required_confidence=float(getattr(args, "required_confidence", 0.8)),
        estimated_input_tokens=int(getattr(args, "input_tokens", 256)),
        estimated_output_tokens=int(getattr(args, "output_tokens", 128)),
        available_substrates=available,
    )
    router = SpeculativeCascadeRouter(
        meter_path=getattr(args, "meter_path", None),
        cache_dir=getattr(args, "cache_dir", None),
        auto_record=not bool(getattr(args, "no_record", False)),
    )
    result = router.route(req)
    entry = result.entry
    payload: dict[str, Any] = {
        "ok": result.ok,
        "final_outcome": entry.final_outcome,
        "selected_substrate": entry.selected_substrate,
        "cost_usd": entry.cost_usd,
        "latency_ms": entry.latency_ms,
        "hosted_api": entry.hosted_api,
        "cache_hit": entry.cache_hit,
        "cache_key_sha256": entry.cache_key_sha256,
        "provider_sort": entry.provider_sort,
        "daily_budget_usd": entry.daily_budget_usd,
        "refused_downgrade": entry.refused_downgrade,
        "downgrade_refusals": [r.to_dict() for r in result.downgrade_refusals],
        "escalation_chain": list(entry.escalation_chain),
        "escalation_reasons": list(entry.escalation_reasons),
        "hops": [h.to_dict() for h in result.hops],
        "entry": entry.to_dict(),
        "output": result.output,
    }
    chain_str = " -> ".join(entry.escalation_chain) if entry.escalation_chain else entry.selected_substrate
    lines = [
        f"task={entry.task_id} outcome={entry.final_outcome} substrate={entry.selected_substrate} ok={result.ok}",
        f"chain={chain_str} cost_usd={entry.cost_usd:.8f} latency_ms={entry.latency_ms:.2f} hosted_api={entry.hosted_api} cache_hit={entry.cache_hit}",
    ]
    if entry.refused_downgrade:
        lines.append(f"refused_downgrade=True refusals={len(result.downgrade_refusals)}")
    if entry.escalation_reasons:
        lines.append(f"reasons={', '.join(entry.escalation_reasons)}")
    _emit(payload, as_json=as_json, text_lines=lines)
    if entry.final_outcome == "refused_downgrade":
        return 2
    return 0 if result.ok else 1


def _handle_meter(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    meter = ParetoMeter(meter_path=getattr(args, "meter_path", None))
    entries = meter.load_entries(limit=getattr(args, "limit", None))
    payload = {
        "ok": True,
        "meter_path": str(meter.meter_path),
        "count": len(entries),
        "entries": [e.to_dict() for e in entries],
    }
    lines = [
        f"{e.timestamp_utc}  {e.task_id}  substrate={e.selected_substrate}  outcome={e.final_outcome}  cost=${e.cost_usd:.8f}  latency={e.latency_ms:.1f}ms  quality={e.quality_score:.2f}  cache_hit={e.cache_hit}"
        for e in entries
    ] or [f"No Pareto meter entries recorded at {meter.meter_path}."]
    _emit(payload, as_json=as_json, text_lines=lines)
    return 0


def _handle_report(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    meter = ParetoMeter(meter_path=getattr(args, "meter_path", None))
    summary = meter.summarize()
    payload = {"ok": True, **summary}
    lines = [
        f"meter_path={summary.get('meter_path')} total_tasks={summary.get('total_tasks', 0)}",
        f"s0_deflected={summary.get('s0_deflected_count', 0)} ({summary.get('s0_deflection_rate', 0.0):.2%}) escalation_rate={summary.get('escalation_rate', 0.0):.2%}",
        f"total_cost_usd=${summary.get('total_cost_usd', 0.0):.8f} mean_cost_usd=${summary.get('mean_cost_usd', 0.0):.8f} mean_latency_ms={summary.get('mean_latency_ms', 0.0):.2f} mean_quality={summary.get('mean_quality_score', 0.0):.3f}",
        f"cache_hits={summary.get('cache_hits', 0)} ({summary.get('cache_hit_rate', 0.0):.2%}) hosted_api_calls={summary.get('hosted_api_calls', 0)} downgrade_refusals={summary.get('downgrade_refusal_count', 0)}",
        f"pareto_frontier_points={len(summary.get('pareto_frontier', []))} daily_budget_usd={summary.get('daily_budget_usd')}",
    ]
    _emit(payload, as_json=as_json, text_lines=lines)
    return 0


def cmd_cascade(args: argparse.Namespace) -> int:
    """Dispatch ``fractalpus cascade`` subcommands."""
    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "cascade_command", ""))
    try:
        if subcmd == "route":
            return _handle_route(args)
        if subcmd == "meter":
            return _handle_meter(args)
        if subcmd == "report":
            return _handle_report(args)
        raise ValueError(f"Unknown cascade subcommand: {subcmd!r}")
    except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
        err_payload = {
            "ok": False,
            "command": f"cascade {subcmd}".strip(),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(err_payload, indent=2, sort_keys=True))
        else:
            sys.stderr.write(f"error (cascade {subcmd}): {type(exc).__name__}: {exc}\n")
        return 1


def _add_meter_json_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--meter-path",
        dest="meter_path",
        default=None,
        help="Override Pareto meter JSONL path.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register ``fractalpus cascade`` subparser."""
    skip = set(skip_cmds or ())
    if "cascade" in skip:
        return

    p_cascade = subparsers.add_parser(
        "cascade",
        help="Route tasks through the 4-System Speculative Execution Cascade and inspect the Pareto meter.",
    )
    c_sub = p_cascade.add_subparsers(dest="cascade_command", required=True)

    p_route = c_sub.add_parser(
        "route",
        help="Route a task through blood_s0 -> jev_s1 -> deepseek_s2a -> gemini_s2b.",
    )
    p_route.add_argument("--task-id", dest="task_id", required=True, help="Task identifier.")
    p_route.add_argument("--prompt", required=True, help="Task prompt text.")
    p_route.add_argument(
        "--risk-tier",
        dest="risk_tier",
        choices=list(RISK_TIERS),
        default="low",
        help="Task risk tier (default: low).",
    )
    p_route.add_argument(
        "--deterministic",
        action="store_true",
        help="Signal deterministic rule match eligible for blood_s0.",
    )
    p_route.add_argument(
        "--no-safety-check",
        dest="no_safety_check",
        action="store_true",
        help="Mark safety check as failed (forces escalation from blood_s0).",
    )
    p_route.add_argument(
        "--ambiguity",
        type=float,
        default=0.0,
        help="Semantic ambiguity score in [0.0, 1.0] (default: 0.0).",
    )
    p_route.add_argument(
        "--coupling",
        type=float,
        default=0.0,
        help="Cross-subsystem coupling score in [0.0, 1.0] (default: 0.0).",
    )
    p_route.add_argument(
        "--touches-architecture",
        dest="touches_architecture",
        action="store_true",
        help="Mark task as touching architecture.",
    )
    p_route.add_argument(
        "--shared-contracts",
        dest="shared_contracts",
        action="store_true",
        help="Mark task as modifying shared contracts.",
    )
    p_route.add_argument(
        "--requires-novel-design",
        dest="requires_novel_design",
        action="store_true",
        help="Mark task as requiring novel design.",
    )
    p_route.add_argument(
        "--required-confidence",
        dest="required_confidence",
        type=float,
        default=0.8,
        help="Minimum confidence threshold for early resolution (default: 0.8).",
    )
    p_route.add_argument(
        "--input-tokens",
        dest="input_tokens",
        type=int,
        default=256,
        help="Estimated input token count for cost accounting (default: 256).",
    )
    p_route.add_argument(
        "--output-tokens",
        dest="output_tokens",
        type=int,
        default=128,
        help="Estimated output token count for cost accounting (default: 128).",
    )
    p_route.add_argument(
        "--available",
        default=None,
        help="Comma-separated available substrate IDs (default: all substrates).",
    )
    p_route.add_argument(
        "--cache-dir",
        dest="cache_dir",
        default=None,
        help="Override S2a SHA-256 disk cache directory.",
    )
    p_route.add_argument(
        "--no-record",
        dest="no_record",
        action="store_true",
        help="Do not append the routing entry to the Pareto meter.",
    )
    _add_meter_json_flags(p_route)
    p_route.set_defaults(func=cmd_cascade)

    p_meter = c_sub.add_parser("meter", help="Load recorded Pareto cascade meter entries.")
    p_meter.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of most recent entries to return.",
    )
    _add_meter_json_flags(p_meter)
    p_meter.set_defaults(func=cmd_cascade)

    p_report = c_sub.add_parser("report", help="Summarize Pareto cascade meter metrics.")
    _add_meter_json_flags(p_report)
    p_report.set_defaults(func=cmd_cascade)


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    """Handle ``fractalpus cascade ...`` directly via standalone parser."""
    if not raw_argv or raw_argv[0] != "cascade":
        return None
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command", required=True)
    register_parser(sub)
    args = parser.parse_args(raw_argv)
    func = getattr(args, "func", None)
    if func is None:
        return 1
    return int(func(args))


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_cascade",
    "register_parser",
    "passthrough_dispatch",
)
