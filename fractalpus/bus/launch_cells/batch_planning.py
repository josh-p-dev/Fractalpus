"""Post-reserve AST conflict cones, capability events, auction ordering, and VOI allocation."""
from __future__ import annotations

import argparse
import pathlib
import uuid
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf


def run_post_reserve_planning(
    args: argparse.Namespace,
    *,
    ob: Any,
    spec_path: pathlib.Path,
    resolved_cwd: pathlib.Path | None,
    manifest: dict[str, Any],
    prepared_lanes: list[dict[str, Any]],
    effective_repo_root: pathlib.Path,
    budget_ops_dir: pathlib.Path,
    allow_overlap: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, Any, Any, list[dict[str, Any]], str]:
    """Run AST conflict cones, capability events, auction ordering, and VOI scout allocation."""
    lf = _lf()
    architect_cones_summary = lf._run_preflight_architect_cones(effective_repo_root, prepared_lanes)
    launch_attempt_id = uuid.uuid4().hex[:12]
    launch_exec_id = f"launch:{spec_path.stem}:{launch_attempt_id}"
    launch_wave_id = str(manifest.get("wave_id") or getattr(args, "wave_id", "") or "").strip() or None
    if architect_cones_summary is not None:
        direct_overlaps = list(architect_cones_summary.get("direct_glob_overlaps") or [])
        safe_parallel = bool(architect_cones_summary.get("safe_for_parallel_dispatch", True))
        reordered = int(architect_cones_summary.get("lanes_reordered", 0) or 0)
        shattered = int(architect_cones_summary.get("lanes_shattered", 0) or 0)
        mitigated = int(architect_cones_summary.get("collisions_mitigated", 0) or 0)
        blocked_dispatch = bool(architect_cones_summary.get("dispatch_blocked", False))
        cones_effective = reordered > 0 or shattered > 0 or mitigated > 0 or blocked_dispatch
        cones_benefit: dict[str, Any] | None = None
        if cones_effective:
            cones_benefit = {
                "collisions_prevented": max(
                    mitigated,
                    reordered + shattered,
                    1 if blocked_dispatch else 0,
                ),
                "lanes_reordered": reordered,
                "lanes_shattered": shattered,
            }
        lf._record_launch_capability_events(
            resolved_cwd,
            capability_id="architect_cones",
            execution_id=f"{launch_exec_id}:architect_cones",
            provenance={
                "lanes_analyzed": architect_cones_summary.get("lanes_analyzed"),
                "direct_glob_overlaps": direct_overlaps,
                "cross_lane_symbol_edges_count": architect_cones_summary.get("cross_lane_symbol_edges_count", 0),
                "safe_for_parallel_dispatch": safe_parallel,
            },
            ops_dir=budget_ops_dir,
            effective=cones_effective,
            wave_id=launch_wave_id,
            measured_benefit=cones_benefit,
        )
    pool_entries = [
        lane.get("entry", {}).get("worktree_pool")
        for lane in prepared_lanes
        if isinstance(lane.get("entry", {}).get("worktree_pool"), dict)
    ]
    if pool_entries:
        reused_count = sum(1 for p in pool_entries if bool(p.get("reused_pool", False)))
        total_saved_ms = sum(
            float(p.get("saved_ms") or 0.0)
            for p in pool_entries
            if bool(p.get("reused_pool", False)) and float(p.get("saved_ms") or 0.0) > 0.0
        )
        pool_effective = reused_count > 0 and total_saved_ms > 0.0
        lf._record_launch_capability_events(
            resolved_cwd,
            capability_id="worktree_pool",
            execution_id=f"{launch_exec_id}:worktree_pool",
            provenance={
                "lanes_with_pool": len(pool_entries),
                "reused_pool": reused_count > 0,
                "reused_lanes": reused_count,
                "saved_ms": round(total_saved_ms, 3),
            },
            ops_dir=budget_ops_dir,
            effective=pool_effective,
            wave_id=launch_wave_id,
            measured_benefit={"saved_ms": round(total_saved_ms, 3)} if pool_effective else None,
        )
    prepared_lanes, auction_warnings = ob._plan_manifest_launch_order_with_auction(
        prepared_lanes,
        repo_root=effective_repo_root,
        ops_dir=budget_ops_dir,
    )
    voi_summary = ob._apply_voi_scout_allocation(
        prepared_lanes,
        repo_root=effective_repo_root,
        ops_dir=budget_ops_dir,
        allow_overlap=allow_overlap,
    )
    voi_skipped_records: list[dict[str, Any]] = []
    if isinstance(voi_summary, dict):
        for sk in voi_summary.get("skipped_scouts") or ():
            if not isinstance(sk, dict):
                continue
            sk_tok = str(sk.get("reservation_token") or "").strip()
            if sk_tok:
                try:
                    ob._remove_reservation_by_token_locked(spec_path, sk_tok)
                except Exception:
                    pass
            voi_skipped_records.append(
                {
                    "slot": str(sk.get("slot") or ""),
                    "conversation_id": "",
                    "status": str(sk.get("status") or "skipped_voi"),
                    "reason": str(sk.get("reason") or "marginal_voi_below_cost"),
                    "net_voi": sk.get("net_voi"),
                }
            )
    return (
        prepared_lanes,
        architect_cones_summary,
        auction_warnings,
        voi_summary,
        voi_skipped_records,
        launch_exec_id,
    )
