"""Cellular CLI command: ``fractalpus ship-sharded``.

Exposes sharded Chief-of-Staff (CoS) pool operations without modifying central
CLI wiring:
- ``status``  : live ``@cos-1..@cos-N`` shards, PR leases, governor telemetry, scaling posture
- ``scale``   : compute a hardware-governed scaling plan via ``CosShardPool.plan_scaling``
- ``claim``   : atomically claim an exclusive PR lease via ``PRLeaseRegistry.claim_pr``
- ``renew``   : renew an active PR lease via ``PRLeaseRegistry.renew_lease``
- ``release`` : release a PR lease via ``PRLeaseRegistry.release_lease``
- ``reap``    : reap expired PR leases via ``PRLeaseRegistry.reap_expired_leases``
- ``route``   : route ``#pr-ready`` PRs across registered shards via ``CosShardPool.route_pr_ready``
- ``verify``  : run shard pre-checks and Fleet SmartScripts via ``CosShardPool.run_shard_precheck_and_ops``
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _resolve_path(value: str | None) -> Path | None:
    if not value:
        return None
    return Path(value).expanduser().resolve()


def _to_plain(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if isinstance(obj, list):
        return [_to_plain(item) for item in obj]
    if isinstance(obj, tuple):
        return [_to_plain(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k): _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, Path):
        return str(obj)
    return obj


def _parse_smartscripts(raw: list[str] | None) -> tuple[str, ...]:
    if not raw:
        return ("merge-closeout", "retire-and-prune", "ci-unblock")
    parsed: list[str] = []
    for entry in raw:
        for item in str(entry).split(","):
            name = item.strip()
            if name and name not in parsed:
                parsed.append(name)
    return tuple(parsed)


def _wants_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False) or getattr(args, "json_global", False))


def _emit(payload: dict[str, Any], *, as_json: bool, summary_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(_to_plain(payload), indent=2, sort_keys=True))
    else:
        for line in summary_lines:
            print(line)


def _make_pool(args: argparse.Namespace) -> Any:
    from fractalpus.autopilot.cos_shard_pool import CosShardPool

    return CosShardPool(
        repo_root=_resolve_path(getattr(args, "repo", None)),
        ops_dir=_resolve_path(getattr(args, "ops_dir", None)),
        leases_dir=_resolve_path(getattr(args, "leases_dir", None)),
    )


def _make_registry(args: argparse.Namespace) -> Any:
    from fractalpus.autopilot.pr_lease_registry import PRLeaseRegistry

    return PRLeaseRegistry(
        leases_dir=_resolve_path(getattr(args, "leases_dir", None)),
        repo_root=_resolve_path(getattr(args, "repo", None)),
    )


def _cmd_status(args: argparse.Namespace) -> int:
    pool = _make_pool(args)
    registry = pool.lease_registry
    include_expired = bool(getattr(args, "include_expired", False))

    shards = pool.discover_shards()
    leases = registry.list_leases(include_expired=include_expired)
    active_leases = [lease for lease in leases if not lease.is_expired()]
    expired_leases = [lease for lease in leases if lease.is_expired()]
    governor_telemetry = pool.governor.evaluate()
    scaling_posture = pool.plan_scaling(
        open_prs=len(active_leases),
        current_shards=len(shards),
    )

    payload = {
        "command": "ship-sharded status",
        "shards": _to_plain(shards),
        "shard_count": len(shards),
        "leases": _to_plain(leases),
        "active_lease_count": len(active_leases),
        "expired_lease_count": len(expired_leases),
        "governor": _to_plain(governor_telemetry),
        "scaling_posture": _to_plain(scaling_posture),
    }
    summary = [
        f"CoS Shards: {len(shards)} active | Leases: {len(active_leases)} active, {len(expired_leases)} expired",
        f"Governor: can_spawn={governor_telemetry.get('can_spawn')} cpu={governor_telemetry.get('cpu_percent')}% "
        f"free_ram_gb={governor_telemetry.get('free_ram_gb')} reason={governor_telemetry.get('reason')}",
        f"Scaling: demand={getattr(scaling_posture, 'queue_demand', 0)} "
        f"spawn_delta={getattr(scaling_posture, 'spawn_delta', 0)} "
        f"backpressure={getattr(scaling_posture, 'backpressure_active', False)}",
    ]
    _emit(payload, as_json=_wants_json(args), summary_lines=summary)
    return 0


def _cmd_scale(args: argparse.Namespace) -> int:
    pool = _make_pool(args)
    apply_mode = bool(getattr(args, "apply", False))
    dry_run = not apply_mode if apply_mode else bool(getattr(args, "dry_run", True))

    plan = pool.plan_scaling(
        open_prs=int(getattr(args, "open_prs", 0)),
        pending_pr_ready_events=int(getattr(args, "pending_events", 0)),
        active_l1_lanes=int(getattr(args, "active_l1", 0)),
        prs_per_shard_target=getattr(args, "prs_per_shard", None),
    )
    plan_dict = _to_plain(plan)
    payload = {
        "command": "ship-sharded scale",
        "dry_run": dry_run,
        "apply": apply_mode,
        "plan": plan_dict,
    }
    summary = [
        f"Scale plan ({'apply' if apply_mode else 'dry-run'}): "
        f"active_shards={plan_dict.get('active_shards', 0)} "
        f"queue_demand={plan_dict.get('queue_demand', 0)} "
        f"spawn_delta={plan_dict.get('spawn_delta', 0)} "
        f"backpressure={plan_dict.get('backpressure_active', False)}",
        f"Next shards: {plan_dict.get('next_shard_ids', [])}",
    ]
    _emit(payload, as_json=_wants_json(args), summary_lines=summary)
    return 0


def _cmd_claim(args: argparse.Namespace) -> int:
    registry = _make_registry(args)
    result = registry.claim_pr(
        int(args.pr),
        str(args.shard),
        conversation_id=str(getattr(args, "cid", "") or ""),
        ttl_sec=getattr(args, "ttl", None),
        action=str(getattr(args, "action", "review_and_merge") or "review_and_merge"),
    )
    payload = _to_plain(result)
    acquired = bool(getattr(result, "acquired", False))
    summary = [
        f"Claim PR #{args.pr} for {args.shard}: "
        f"{'ACQUIRED' if acquired else 'REJECTED'} (reason={getattr(result, 'reason', '')})"
    ]
    _emit(payload, as_json=_wants_json(args), summary_lines=summary)
    return 0 if acquired else 1


def _cmd_renew(args: argparse.Namespace) -> int:
    registry = _make_registry(args)
    result = registry.renew_lease(
        int(args.pr),
        str(args.shard),
        lease_token=str(getattr(args, "token", "") or ""),
        ttl_sec=getattr(args, "ttl", None),
    )
    payload = _to_plain(result)
    acquired = bool(getattr(result, "acquired", False))
    summary = [
        f"Renew PR #{args.pr} for {args.shard}: "
        f"{'RENEWED' if acquired else 'REJECTED'} (reason={getattr(result, 'reason', '')})"
    ]
    _emit(payload, as_json=_wants_json(args), summary_lines=summary)
    return 0 if acquired else 1


def _cmd_release(args: argparse.Namespace) -> int:
    registry = _make_registry(args)
    result = registry.release_lease(
        int(args.pr),
        str(args.shard),
        lease_token=str(getattr(args, "token", "") or ""),
        force=bool(getattr(args, "force", False)),
    )
    payload = _to_plain(result) if isinstance(result, dict) else {"result": _to_plain(result)}
    released = bool(payload.get("ok") or payload.get("released"))
    summary = [
        f"Release PR #{args.pr} for {args.shard}: "
        f"{'RELEASED' if released else 'REJECTED'} (reason={payload.get('reason', '')})"
    ]
    _emit(payload, as_json=_wants_json(args), summary_lines=summary)
    return 0 if released else 1


def _cmd_reap(args: argparse.Namespace) -> int:
    registry = _make_registry(args)
    reaped = registry.reap_expired_leases()
    payload = {
        "command": "ship-sharded reap",
        "reaped_count": len(reaped),
        "reaped": _to_plain(reaped),
    }
    summary = [f"Reaped {len(reaped)} expired PR lease(s)."]
    _emit(payload, as_json=_wants_json(args), summary_lines=summary)
    return 0


def _cmd_route(args: argparse.Namespace) -> int:
    pool = _make_pool(args)
    pr_numbers = [int(pr) for pr in (getattr(args, "pr", None) or [])]
    result = pool.route_pr_ready(
        pr_numbers,
        ttl_sec=getattr(args, "ttl", None),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    payload = _to_plain(result) if isinstance(result, dict) else {"result": _to_plain(result)}
    routed = payload.get("routed", payload.get("decisions", []))
    summary = [
        f"Routed {len(pr_numbers)} PR(s) (dry_run={bool(getattr(args, 'dry_run', False))}): "
        f"{len(routed)} decision(s), woke_l0={payload.get('woke_l0', False)}"
    ]
    _emit(payload, as_json=_wants_json(args), summary_lines=summary)
    return 0


def run_verify(
    args: argparse.Namespace,
    *,
    pool: Any | None = None,
    ci_jobs_payload: dict[str, Any] | list[dict[str, Any]] | None = None,
    auto_file_ci_issue: bool = True,
) -> int:
    active_pool = pool if pool is not None else _make_pool(args)
    execute = bool(getattr(args, "execute", False))
    dry_run = False if execute else bool(getattr(args, "dry_run", True))
    smartscripts = _parse_smartscripts(getattr(args, "smartscripts", None))
    token = getattr(args, "token", None)
    route_id = getattr(args, "route_id", None)
    if route_id is not None:
        # Never fall back to a new claim on a stale or missing dispatch.
        lease = active_pool.lease_registry.inspect_lease(int(args.pr))
        token = lease.lease_token if lease and route_id and lease.metadata.get("route_id") == route_id else ""

    receipt = active_pool.run_shard_precheck_and_ops(
        int(args.pr),
        str(args.shard),
        lease_token=token,
        lane_id=getattr(args, "lane_id", ""),
        done_json_path=getattr(args, "done_json_path", ""),
        conversation_id=str(getattr(args, "cid", "") or ""),
        smartscripts=smartscripts,
        dry_run=dry_run,
        repo_root=_resolve_path(getattr(args, "repo", None)),
    )
    payload = _to_plain(receipt)
    ok = bool(getattr(receipt, "ok", False))
    if not dry_run:
        try:
            from fractalpus.ci_bottleneck_sensor import scan_pr_ci_bottlenecks

            ops_dir = _resolve_path(getattr(args, "ops_dir", None)) or (
                (_resolve_path(getattr(args, "repo", None)) or Path.cwd()) / ".ops"
            )
            ci_scan = scan_pr_ci_bottlenecks(
                repo="josh-p-dev/Fractalpus",
                pr_number=int(args.pr),
                ops_dir=ops_dir,
                auto_file_issue=auto_file_ci_issue,
                jobs_payload=ci_jobs_payload,
            )
            if isinstance(payload, dict):
                payload["ci_bottleneck_scan"] = ci_scan
        except Exception:
            pass
    summary = [
        f"Verify PR #{args.pr} on {args.shard} (dry_run={dry_run}): "
        f"{'OK' if ok else 'FAILED'} (reason={getattr(receipt, 'reason', '')})"
    ]
    _emit(payload, as_json=_wants_json(args), summary_lines=summary)
    return 0 if ok else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    return run_verify(args)


def _add_common_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON output.")


def register_ship_sharded_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register ``fractalpus ship-sharded`` and its subcommands."""
    parser = subparsers.add_parser(
        "ship-sharded",
        help="Manage sharded Chief-of-Staff (@cos-1..@cos-N) pool, leases, routing, and verification.",
    )
    parser.add_argument("--json", dest="json_global", action="store_true", default=False, help="Emit JSON output.")
    sub = parser.add_subparsers(dest="ship_sharded_action", metavar="<action>")

    # 1. status
    p_status = sub.add_parser("status", help="Show live @cos shards, PR leases, governor telemetry, and scaling posture.")
    p_status.add_argument("--ops-dir", default=None, help="Override .ops directory.")
    p_status.add_argument("--leases-dir", default=None, help="Override PR leases directory.")
    p_status.add_argument("--repo", default=None, help="Override repository root.")
    p_status.add_argument("--include-expired", action="store_true", default=False, help="Include expired leases.")
    _add_common_json_flag(p_status)
    p_status.set_defaults(func=_cmd_status)

    # 2. scale
    p_scale = sub.add_parser("scale", help="Compute a hardware-governed scaling plan for the CoS shard pool.")
    p_scale.add_argument("--open-prs", type=int, default=0, help="Count of open PRs awaiting CoS attention.")
    p_scale.add_argument("--active-l1", type=int, default=0, help="Count of active L1 lanes producing PRs.")
    p_scale.add_argument("--pending-events", type=int, default=0, help="Count of pending #pr-ready events.")
    p_scale.add_argument("--prs-per-shard", type=float, default=None, help="Target PRs per shard ratio.")
    p_scale.add_argument("--dry-run", action="store_true", default=True, help="Plan only without spawning (default).")
    p_scale.add_argument("--apply", action="store_true", default=False, help="Mark scaling plan for apply mode.")
    p_scale.add_argument("--ops-dir", default=None, help="Override .ops directory.")
    p_scale.add_argument("--leases-dir", default=None, help="Override PR leases directory.")
    p_scale.add_argument("--repo", default=None, help="Override repository root.")
    _add_common_json_flag(p_scale)
    p_scale.set_defaults(func=_cmd_scale)

    # 3. claim
    p_claim = sub.add_parser("claim", help="Atomically claim an exclusive lease on a PR.")
    p_claim.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_claim.add_argument("--shard", type=str, required=True, help="Shard identifier (e.g. @cos-1).")
    p_claim.add_argument("--cid", type=str, default="", help="Conversation ID owning the shard.")
    p_claim.add_argument("--ttl", type=float, default=None, help="Lease TTL in seconds.")
    p_claim.add_argument("--action", type=str, default="review_and_merge", help="Lease action label.")
    p_claim.add_argument("--leases-dir", default=None, help="Override PR leases directory.")
    _add_common_json_flag(p_claim)
    p_claim.set_defaults(func=_cmd_claim)

    # 4. renew
    p_renew = sub.add_parser("renew", help="Renew an active PR lease.")
    p_renew.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_renew.add_argument("--shard", type=str, required=True, help="Shard identifier.")
    p_renew.add_argument("--token", required=True, help="Lease token returned by claim or route.")
    p_renew.add_argument("--ttl", type=float, default=None, help="New lease TTL in seconds.")
    p_renew.add_argument("--leases-dir", default=None, help="Override PR leases directory.")
    _add_common_json_flag(p_renew)
    p_renew.set_defaults(func=_cmd_renew)

    # 5. release
    p_release = sub.add_parser("release", help="Release an active PR lease.")
    p_release.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_release.add_argument("--shard", type=str, required=True, help="Shard identifier.")
    ownership = p_release.add_mutually_exclusive_group(required=True)
    ownership.add_argument("--token", help="Lease token returned by claim or route.")
    ownership.add_argument("--force", action="store_true", help="Force release regardless of token.")
    p_release.add_argument("--leases-dir", default=None, help="Override PR leases directory.")
    _add_common_json_flag(p_release)
    p_release.set_defaults(func=_cmd_release)

    # 6. reap
    p_reap = sub.add_parser("reap", help="Reap expired PR leases.")
    p_reap.add_argument("--leases-dir", default=None, help="Override PR leases directory.")
    _add_common_json_flag(p_reap)
    p_reap.set_defaults(func=_cmd_reap)

    # 7. route
    p_route = sub.add_parser("route", help="Route #pr-ready pull requests across registered CoS shards.")
    p_route.add_argument("--pr", action="append", type=int, default=[], help="PR number to route (repeatable).")
    p_route.add_argument("--ops-dir", default=None, help="Override .ops directory.")
    p_route.add_argument("--leases-dir", default=None, help="Override PR leases directory.")
    p_route.add_argument("--ttl", type=float, default=None, help="Lease TTL in seconds.")
    p_route.add_argument("--dry-run", action="store_true", default=False, help="Simulate routing without claiming.")
    _add_common_json_flag(p_route)
    p_route.set_defaults(func=_cmd_route)

    # 8. verify
    p_verify = sub.add_parser("verify", help="Run shard pre-checks and Fleet SmartScripts for a PR.")
    p_verify.add_argument("--pr", type=int, required=True, help="Pull request number.")
    p_verify.add_argument("--shard", type=str, required=True, help="Shard identifier.")
    handoff = p_verify.add_mutually_exclusive_group()
    handoff.add_argument("--token", help="Use the existing lease_token from route --json or claim --json.")
    handoff.add_argument("--route-id", help="Resolve the route_id in a PR_READY message against the local lease.")
    p_verify.add_argument("--lane-id", default="", help="Lane for retire-and-prune.")
    p_verify.add_argument("--done-json-path", default="", help="Completion evidence for retire-and-prune.")
    p_verify.add_argument("--cid", type=str, default="", help="Conversation ID owning the shard.")
    p_verify.add_argument(
        "--smartscripts",
        action="append",
        default=None,
        help="Fleet SmartScripts to run (comma-separated or repeatable).",
    )
    p_verify.add_argument("--dry-run", action="store_true", default=True, help="Run in dry-run mode (default).")
    p_verify.add_argument("--execute", action="store_true", default=False, help="Execute without dry-run.")
    p_verify.add_argument("--repo", default=None, help="Override repository root.")
    p_verify.add_argument("--ops-dir", default=None, help="Override .ops directory.")
    p_verify.add_argument("--leases-dir", default=None, help="Override PR leases directory.")
    _add_common_json_flag(p_verify)
    p_verify.set_defaults(func=_cmd_verify)

    parser.set_defaults(func=cmd_ship_sharded, _ship_sharded_parser=parser)
    return parser


def cmd_ship_sharded(args: argparse.Namespace) -> int:
    """Dispatch ``fractalpus ship-sharded <action>``."""
    action = getattr(args, "ship_sharded_action", None)
    if not action:
        parser = getattr(args, "_ship_sharded_parser", None)
        if parser is not None:
            parser.print_help()
        return 1

    dispatch = {
        "status": _cmd_status,
        "scale": _cmd_scale,
        "claim": _cmd_claim,
        "renew": _cmd_renew,
        "release": _cmd_release,
        "reap": _cmd_reap,
        "route": _cmd_route,
        "verify": _cmd_verify,
    }
    handler = dispatch.get(action)
    if handler is None:
        return 1
    return handler(args)


COMMAND_SPEC = CommandSpec(
    name="ship-sharded",
    help="Manage sharded Chief-of-Staff (@cos-1..@cos-N) pool, leases, routing, and verification.",
    register_parser=register_ship_sharded_parser,
    handler=cmd_ship_sharded,
    group="autopilot",
)
