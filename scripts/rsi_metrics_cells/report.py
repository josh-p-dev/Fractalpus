"""Top-level RSI report builder orchestrating scan, metrics, and recommendations."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.strangler_cells.rsi_metrics_helpers import (
    DEFAULT_MIN_SAMPLES as _DEFAULT_MIN_SAMPLES,
)
from fractalpus.strangler_cells.rsi_metrics_helpers import (
    _natural_wave_key,
    _strip_internal_fields,
    compute_wave_deltas,
    detect_parent_cid_anomalies,
)
from scripts.rsi_metrics_cells.common import (
    _classify_model_tier,
    _utc_now_iso,
)
from scripts.rsi_metrics_cells.metrics import (
    _compute_group_metrics,
    _compute_tree_depths,
    _record_end,
    _record_start,
)
from scripts.rsi_metrics_cells.recommendations import (
    _build_recommendations,
    build_role_scorecards,
    recommend_role_overrides,
)
from scripts.rsi_metrics_cells.scanner import scan_ops_dir


def build_report(
    ops_dir: Path,
    *,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
    cfg: dict[str, Any] | None = None,
    brain_dir: Path | None = None,
) -> dict[str, Any]:
    """Scan ops_dir and produce the complete structured RSI telemetry report."""
    if min_samples < 1:
        raise ValueError(f"min_samples must be >= 1, got {min_samples!r}")
    records_map, stats = scan_ops_dir(ops_dir, brain_dir=brain_dir)
    all_recs = list(records_map.values())
    depths_by_cid, cycles_detected = _compute_tree_depths(records_map)

    root_recs = [r for r in all_recs if r.get("wave") == "root"]
    wave_groups: dict[str, list[dict[str, Any]]] = {}
    for r in all_recs:
        w = r.get("wave") or "root"
        if w != "root":
            wave_groups.setdefault(w, []).append(r)

    waves_metrics: dict[str, dict[str, Any]] = {}
    for w in sorted(wave_groups, key=_natural_wave_key):
        waves_metrics[w] = _compute_group_metrics(
            wave_groups[w],
            scope=f"wave:{w}",
            all_records_by_cid=records_map,
            depths_by_cid=depths_by_cid,
            cycles_detected=cycles_detected,
        )

    root_metrics = _compute_group_metrics(
        root_recs,
        scope="root_l0",
        all_records_by_cid=records_map,
        depths_by_cid=depths_by_cid,
        cycles_detected=cycles_detected,
    )
    overall_metrics = _compute_group_metrics(
        all_recs,
        scope="overall",
        all_records_by_cid=records_map,
        depths_by_cid=depths_by_cid,
        cycles_detected=cycles_detected,
    )
    # Overall wall-clock is intentionally NOT mixed across root L0 + waves; report sum of wave windows separately.
    wave_wall_clocks = [wm["wall_clock_seconds"] for wm in waves_metrics.values() if wm["wall_clock_seconds"] is not None]
    overall_metrics["sum_wave_wall_clock_seconds"] = round(sum(wave_wall_clocks), 2) if wave_wall_clocks else None
    overall_metrics["wall_clock_seconds"] = None
    overall_metrics["parallelism_factor"] = None
    overall_metrics["window_note"] = "Computed per wave only (root/L0 shifts excluded from wave wall-clock and parallelism)."
    # Surface coverage metrics and MAST failure buckets on overall as well as discovery / top-level.
    overall_metrics["transcript_found_count"] = stats["transcript_found_count"]
    overall_metrics["transcript_backfilled_count"] = stats["transcript_backfilled_count"]
    overall_metrics["backfill_coverage_pct"] = stats["backfill_coverage_pct"]
    overall_metrics["telemetry_coverage_pct"] = stats["telemetry_coverage_pct"]
    mast_summary = dict((overall_metrics.get("depth_telemetry") or {}).get("mast_failure_buckets") or {})
    overall_metrics["mast_failure_buckets"] = mast_summary

    recommendations = _build_recommendations(waves_metrics, root_metrics, overall_metrics, all_recs)
    wave_deltas = compute_wave_deltas(waves_metrics)
    parent_cid_anomalies = detect_parent_cid_anomalies(records_map)
    role_scorecards = build_role_scorecards(all_recs, min_samples=min_samples)
    recommended_role_overrides = recommend_role_overrides(
        role_scorecards,
        min_samples=min_samples,
        cfg=cfg,
    )

    # Compact per-shift list (zero secrets, no local drive paths).
    shifts_summary: list[dict[str, Any]] = []
    for r in sorted(all_recs, key=lambda item: (item.get("wave") or "", item.get("launch_utc") or item.get("created_utc") or "", item.get("slot") or "")):
        start_dt, start_src = _record_start(r)
        end_dt, end_src = _record_end(r)
        dur = round((end_dt - start_dt).total_seconds(), 2) if (start_dt and end_dt and end_dt >= start_dt) else None
        shifts_summary.append({
            "conversation_id": r["conversation_id"],
            "parent_conversation_id": r["parent_conversation_id"] or None,
            "wave": r["wave"],
            "slot": r["slot"] or None,
            "level": r["level"] or None,
            "tree_depth": depths_by_cid.get(r["conversation_id"], 0),
            "role": r["composable_role"] or r["role"] or None,
            "model": r["model"] or None,
            "model_tier": _classify_model_tier(r["model"], level=r["level"]) if r["model"] else "unknown",
            "status": r["status"] or ("handed_off" if r["has_handoff"] else "in_progress"),
            "duration_seconds": dur,
            "start_source": start_src,
            "end_source": end_src,
            "steps": r["steps"],
            "step_source": r["step_source"],
            "compactions": r["compactions"],
            "compaction_source": r["compaction_source"],
            "tokens": r["tokens"],
            "token_estimate": r["token_estimate"],
            "token_estimate_source": r["token_estimate_source"],
            "has_transcript": r["has_transcript"],
            "transcript_backfilled": r["transcript_backfilled"],
            "transcript_exit_codes": r["transcript_exit_codes"],
            "error_message_count": r["error_message_count"],
            "trigger_level": r["trigger_level"] or None,
            "l3_children_count": r["l3_children_count"],
            "l3_subagents_count": r["l3_subagents_count"],
            "independent_verifier_used": r["independent_verifier_used"],
            "delegation_mode": r["delegation_mode"] or None,
            "mast_failure_buckets": dict(sorted((r.get("mast_failure_buckets") or {}).items())),
            "has_done": r["has_done"],
            "has_handoff": r["has_handoff"],
        })

    return {
        "schema_version": "1.0",
        "generated_utc": _utc_now_iso(),
        "ops_dir_name": ops_dir.resolve().name,
        "discovery": stats,
        "overall": _strip_internal_fields(overall_metrics),
        "root": _strip_internal_fields(root_metrics),
        "waves": {k: _strip_internal_fields(v) for k, v in waves_metrics.items()},
        "wave_deltas": wave_deltas,
        "mast_failure_buckets": mast_summary,
        "parent_cid_anomalies": parent_cid_anomalies,
        "recommendations": recommendations,
        "role_scorecards": role_scorecards,
        "recommended_role_overrides": recommended_role_overrides,
        "shifts": shifts_summary,
    }
