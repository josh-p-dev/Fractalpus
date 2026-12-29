"""Self-registering cellular CLI command for Sovereign Executive Runtime & Arbitrage.

Strict lazy-import boundary: module top-level imports ONLY Python stdlib and
``CommandSpec`` from ``fractalpus.commands`` so ``fractalpus --help`` and
``wheel_smoke_gate`` incur zero eager import overhead.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec


def _resolve_repo_root(raw: str | None) -> Path:
    if raw:
        return Path(raw).resolve()
    return Path.cwd().resolve()


def _emit(payload: dict[str, Any], *, as_json: bool, text_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True))
        return
    for line in text_lines:
        print(line)


def _load_router(repo_root: Path) -> Any:
    from fractalpus.routing.subscription_arbitrage import (
        DEFAULT_STATE_RELATIVE_PATH,
        SubscriptionArbitrageRouter,
    )

    router = SubscriptionArbitrageRouter()
    state_path = repo_root / DEFAULT_STATE_RELATIVE_PATH
    if state_path.is_file():
        router.load_state(state_path)
    return router


def _build_live_capacities(
    runtime: Any,
    router: Any,
    *,
    repo_root: Path,
) -> tuple[dict[str, Any], list[Any]]:
    from fractalpus.routing.subscription_arbitrage import SubstrateCapacitySignal

    health_map = runtime.probe_all(repo_root=repo_root)
    defaults = {c.substrate_id: c for c in router.build_default_capacities()}
    capacities: list[Any] = []
    seen: set[str] = set()

    for sid, health in health_map.items():
        seen.add(sid)
        base = defaults.get(sid)
        capacities.append(
            SubstrateCapacitySignal(
                substrate_id=sid,
                pricing_tier=health.pricing_tier or (base.pricing_tier if base else "local_standalone"),
                healthy=health.healthy,
                circuit_state=health.circuit_state,
                quota_headroom_ratio=base.quota_headroom_ratio if base else 1.0,
                retry_after_seconds=health.retry_after_seconds,
                observed_latency_ms=health.latency_ms,
                marginal_cost_per_1m_in_usd=base.marginal_cost_per_1m_in_usd if base else 0.0,
                marginal_cost_per_1m_out_usd=base.marginal_cost_per_1m_out_usd if base else 0.0,
                provider_sort=base.provider_sort if base else None,
                metadata={
                    **(dict(base.metadata) if base else {}),
                    **dict(health.metadata),
                    "probe_reason": health.reason,
                },
            )
        )

    for sid, base in defaults.items():
        if sid not in seen:
            capacities.append(base)

    return health_map, capacities


def _cmd_status(args: argparse.Namespace) -> int:
    from fractalpus.sovereign.substrate_runtime import SovereignExecutiveRuntime

    repo_root = _resolve_repo_root(args.repo_root)
    runtime = SovereignExecutiveRuntime.default_runtime(repo_root=repo_root)
    router = _load_router(repo_root)
    health_map = runtime.probe_all(repo_root=repo_root)

    substrates = {sid: h.to_dict() for sid, h in health_map.items()}
    router_state = router.snapshot_state()
    payload = {
        "ok": True,
        "repo_root": str(repo_root),
        "substrates": substrates,
        "arbitrage_router": router_state,
    }
    lines = [f"Sovereign Runtime Status ({repo_root}):"]
    for sid, info in substrates.items():
        state_label = "HEALTHY" if info["healthy"] else "UNAVAILABLE"
        lines.append(
            f"  - {sid}: {state_label} | tier={info['pricing_tier']} "
            f"| circuit={info['circuit_state']} | reason={info['reason']}"
        )
    lines.append(
        f"Arbitrage Router: provider_sort={router_state['openrouter_provider_sort']} "
        f"| daily_budget_usd={router_state['daily_budget_usd']}"
    )
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0


def _cmd_adapters(args: argparse.Namespace) -> int:
    from fractalpus.sovereign.substrate_runtime import SovereignExecutiveRuntime

    repo_root = _resolve_repo_root(args.repo_root)
    runtime = SovereignExecutiveRuntime.default_runtime(repo_root=repo_root)
    health_map = runtime.probe_all(repo_root=repo_root)

    adapter_rows: list[dict[str, Any]] = []
    for adapter in runtime.list_adapters():
        health = health_map.get(adapter.substrate_id)
        adapter_rows.append(
            {
                "substrate_id": adapter.substrate_id,
                "display_name": adapter.display_name,
                "pricing_tier": adapter.pricing_tier,
                "available": bool(health.healthy) if health is not None else False,
                "circuit_state": health.circuit_state if health is not None else "unknown",
                "reason": health.reason if health is not None else "",
            }
        )

    payload = {
        "ok": True,
        "count": len(adapter_rows),
        "adapters": adapter_rows,
    }
    lines = [f"Registered Sovereign Substrates ({len(adapter_rows)}):"]
    for row in adapter_rows:
        avail = "available" if row["available"] else "unavailable"
        lines.append(
            f"  - {row['substrate_id']} ({row['display_name']}): "
            f"{avail} | tier={row['pricing_tier']} | reason={row['reason']}"
        )
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0


def _cmd_route(args: argparse.Namespace) -> int:
    from fractalpus.routing.subscription_arbitrage import ArbitrageTaskSignal
    from fractalpus.sovereign.substrate_runtime import SovereignExecutiveRuntime

    repo_root = _resolve_repo_root(args.repo_root)
    runtime = SovereignExecutiveRuntime.default_runtime(repo_root=repo_root)
    router = _load_router(repo_root)
    _, capacities = _build_live_capacities(runtime, router, repo_root=repo_root)

    task = ArbitrageTaskSignal(
        task_id=str(args.task_id),
        semantic_class=str(args.semantic_class),
        requires_calibrated_s1_gate=bool(args.s1_gate),
        requires_cross_family_peer=bool(args.cross_family_peer),
        requires_deep_agentic_session=bool(args.deep_agentic),
        high_fanout_micro_minds=bool(args.micro_minds),
        estimated_input_tokens=int(args.input_tokens),
        estimated_output_tokens=int(args.output_tokens),
    )
    decision = router.route(task, capacities)
    payload = {
        "ok": True,
        "task": task.to_dict(),
        "decision": decision.to_dict(),
    }
    lines = [
        f"Selected Substrate: {decision.selected_substrate} ({decision.pricing_tier})",
        f"Failover Chain: {' -> '.join(decision.fallback_chain)}",
        f"Estimated Marginal USD: {decision.estimated_marginal_usd:.8f}",
        f"OpenRouter Provider Sort: {decision.openrouter_provider_sort}",
        f"Rationale: {decision.rationale}",
    ]
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0


def _cmd_dispatch(args: argparse.Namespace) -> int:
    from fractalpus.routing.subscription_arbitrage import ArbitrageTaskSignal
    from fractalpus.sovereign.harness_adapter import ExecutiveDispatchRequest
    from fractalpus.sovereign.substrate_runtime import SovereignExecutiveRuntime

    repo_root = _resolve_repo_root(args.repo_root)
    runtime = SovereignExecutiveRuntime.default_runtime(repo_root=repo_root)
    router = _load_router(repo_root)
    _, capacities = _build_live_capacities(runtime, router, repo_root=repo_root)

    task = ArbitrageTaskSignal(
        task_id=str(args.task_id),
        semantic_class=str(args.semantic_class),
    )
    decision = router.route(task, capacities)
    request = ExecutiveDispatchRequest(
        role=str(args.role),
        prompt=str(args.prompt),
        repo_root=str(repo_root),
    )
    exec_result = runtime.dispatch_with_failover(
        request,
        preferred_order=decision.fallback_chain,
        dry_run=bool(args.dry_run),
    )
    payload = {
        "ok": exec_result.ok,
        "decision": decision.to_dict(),
        "execution": exec_result.to_dict(),
    }
    lines = [
        f"Dispatch Status: {'OK' if exec_result.ok else 'FAILED'}",
        f"Substrate Used: {exec_result.substrate_id}",
        f"Attempted: {', '.join(exec_result.attempted_substrates)}",
        f"Failover Events: {len(exec_result.failover_events)}",
        f"Latency (ms): {exec_result.latency_ms}",
    ]
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0 if exec_result.ok else 1


def _cmd_handoff(args: argparse.Namespace) -> int:
    from fractalpus.sovereign.mission_handoff import (
        build_checksummed_handoff,
        read_and_verify_handoff,
        write_handoff_packet,
    )

    repo_root = _resolve_repo_root(args.repo_root)
    if args.verify:
        verify_path = Path(args.verify)
        packet, ok, reason = read_and_verify_handoff(verify_path)
        payload = {
            "ok": ok,
            "mode": "verify",
            "path": str(verify_path),
            "reason": reason,
            "packet": packet.to_dict(),
        }
        lines = [
            f"Handoff Verification ({verify_path}): {'VALID' if ok else 'INVALID'}",
            f"Reason: {reason}",
            f"SHA-256: {packet.sha256}",
        ]
        _emit(payload, as_json=bool(args.json), text_lines=lines)
        return 0 if ok else 1

    if not args.source or not args.target:
        print(
            "error: --source and --target are required unless --verify is provided",
            file=sys.stderr,
        )
        return 2

    packet = build_checksummed_handoff(
        repo_root=repo_root,
        source_substrate=str(args.source),
        target_substrate=str(args.target),
        active_epic=args.epic,
        active_issue=args.issue,
        branch=str(args.branch or ""),
        owned_globs=tuple(args.owned_glob or ()),
    )
    written_path: str | None = None
    if args.out:
        written_path = str(write_handoff_packet(packet, Path(args.out)))

    payload = {
        "ok": True,
        "mode": "build",
        "written_path": written_path,
        "packet": packet.to_dict(),
    }
    lines = [
        f"Mission Handoff: {packet.source_substrate} -> {packet.target_substrate}",
        f"SHA-256: {packet.sha256}",
    ]
    if written_path:
        lines.append(f"Written To: {written_path}")
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0


def _cmd_telemetry(args: argparse.Namespace) -> int:
    from fractalpus.sovereign.harness_telemetry import HarnessTelemetryLogger

    repo_root = _resolve_repo_root(args.repo_root)
    logger = HarnessTelemetryLogger(repo_root=repo_root)
    summary = logger.summarize()
    events = [ev.to_dict() for ev in logger.read_events(limit=args.limit)]
    payload = {
        "ok": True,
        "telemetry_path": str(logger.path),
        "summary": summary,
        "events": events,
    }
    lines = [
        f"Harness Telemetry ({logger.path}):",
        f"  Total Events: {summary['total_events']} | Success Rate: {summary['success_rate']}",
        f"  Failovers: {summary['failover_count']} | Circuit Trips: {summary['circuit_trips']}",
        f"  Latency p50/p95 (ms): {summary['p50_latency_ms']} / {summary['p95_latency_ms']}",
    ]
    _emit(payload, as_json=bool(args.json), text_lines=lines)
    return 0


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    parser.add_argument("--repo-root", default=None, help="Repository root path (default: cwd)")


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "sovereign",
        aliases=["sovereign-runtime"],
        help="Sovereign executive substrate runtime, arbitrage routing, handoffs & telemetry",
    )
    sub = parser.add_subparsers(dest="sovereign_subcommand", metavar="<subcommand>")

    p_status = sub.add_parser("status", help="Probe all substrates and display runtime/router status")
    _add_common_flags(p_status)
    p_status.set_defaults(sovereign_handler=_cmd_status)

    p_adapters = sub.add_parser("adapters", help="List registered executive substrate adapters")
    _add_common_flags(p_adapters)
    p_adapters.set_defaults(sovereign_handler=_cmd_adapters)

    p_route = sub.add_parser("route", help="Route a task via SubscriptionArbitrageRouter")
    p_route.add_argument("--task-id", required=True, help="Task identifier")
    p_route.add_argument(
        "--semantic-class",
        default="general_engineering",
        help="Task semantic class",
    )
    p_route.add_argument("--s1-gate", action="store_true", help="Requires calibrated S1 gate")
    p_route.add_argument("--cross-family-peer", action="store_true", help="Requires cross-family peer")
    p_route.add_argument("--deep-agentic", action="store_true", help="Requires deep agentic session")
    p_route.add_argument("--micro-minds", action="store_true", help="High fanout micro-minds workload")
    p_route.add_argument("--input-tokens", type=int, default=4000, help="Estimated input tokens")
    p_route.add_argument("--output-tokens", type=int, default=1500, help="Estimated output tokens")
    _add_common_flags(p_route)
    p_route.set_defaults(sovereign_handler=_cmd_route)

    p_dispatch = sub.add_parser(
        "dispatch",
        help="Route via arbitrage and execute with circuit-breaker failover",
    )
    p_dispatch.add_argument("--role", required=True, help="Executive role to dispatch")
    p_dispatch.add_argument("--prompt", required=True, help="Prompt or mission instruction")
    p_dispatch.add_argument("--task-id", default="cli-dispatch", help="Task identifier")
    p_dispatch.add_argument(
        "--semantic-class",
        default="general_engineering",
        help="Task semantic class",
    )
    p_dispatch.add_argument("--dry-run", action="store_true", help="Plan dispatch without executing")
    _add_common_flags(p_dispatch)
    p_dispatch.set_defaults(sovereign_handler=_cmd_dispatch)

    p_handoff = sub.add_parser(
        "handoff",
        help="Build, write, or verify a SHA-256 ChecksummedMissionHandoff packet",
    )
    p_handoff.add_argument("--source", default=None, help="Source substrate ID")
    p_handoff.add_argument("--target", default=None, help="Target substrate ID")
    p_handoff.add_argument("--epic", type=int, default=None, help="Active epic number")
    p_handoff.add_argument("--issue", type=int, default=None, help="Active issue number")
    p_handoff.add_argument("--branch", default="", help="Git branch name")
    p_handoff.add_argument("--owned-glob", action="append", default=[], help="Owned glob (repeatable)")
    p_handoff.add_argument("--out", default=None, help="Write handoff packet JSON to this path")
    p_handoff.add_argument("--verify", default=None, help="Verify an existing handoff JSON file")
    _add_common_flags(p_handoff)
    p_handoff.set_defaults(sovereign_handler=_cmd_handoff)

    p_telemetry = sub.add_parser(
        "telemetry",
        help="Read and summarize .ops/runtime/harness_telemetry.jsonl",
    )
    p_telemetry.add_argument("--limit", type=int, default=None, help="Max recent events to include")
    _add_common_flags(p_telemetry)
    p_telemetry.set_defaults(sovereign_handler=_cmd_telemetry)

    parser.set_defaults(func=cmd_sovereign, sovereign_parser=parser)
    return parser


def cmd_sovereign(args: argparse.Namespace) -> int:
    handler = getattr(args, "sovereign_handler", None)
    if handler is None:
        parser = getattr(args, "sovereign_parser", None)
        if parser is not None:
            parser.print_help()
        return 0
    return int(handler(args))


COMMAND_SPEC = CommandSpec(
    name="sovereign",
    aliases=("sovereign-runtime",),
    help="Sovereign executive substrate runtime, arbitrage routing, handoffs & telemetry",
    register_parser=register_parser,
    handler=cmd_sovereign,
    group="sovereign",
)
