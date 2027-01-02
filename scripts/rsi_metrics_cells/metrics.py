"""Group, concurrency, tree depth, and depth-telemetry metric computation."""
from __future__ import annotations

import datetime as _dt
import math
from typing import Any

from fractalpus.strangler_cells.rsi_metrics_helpers import (
    LEVEL_BASE_DEPTH as _LEVEL_BASE_DEPTH,
)
from fractalpus.strangler_cells.rsi_metrics_helpers import (
    _norm_level,
    _norm_role,
)
from scripts.rsi_metrics_cells.common import (
    _CI_FAIL_TEXT_RE,
    _COMPLETED_STATUSES,
    _OPS_HINT_TOKENS,
    _OPS_ROLES,
    _PACKAGING_TEXT_RE,
    _STRATEGY_ROLES,
    _TIER_COST_UNITS,
    _VERIFIER_ROLES,
    _WINDOWS_CI_TEXT_RE,
    _classify_model_tier,
    _is_finite_nonneg_number,
    _parse_iso_utc,
)
from scripts.rsi_metrics_cells.records import (
    _extract_canonical_goals,
    _is_accepted_goal_record,
    _parse_nonneg_int_strict,
)


def _record_start(rec: dict[str, Any]) -> tuple[_dt.datetime | None, str]:
    dt = _parse_iso_utc(rec.get("launch_utc"))
    if dt is not None:
        return dt, "launch_utc"
    dt = _parse_iso_utc(rec.get("created_utc"))
    if dt is not None:
        return dt, "created_utc"
    return None, "none"


def _record_end(rec: dict[str, Any]) -> tuple[_dt.datetime | None, str]:
    dt = _parse_iso_utc(rec.get("completed_utc"))
    if dt is not None:
        return dt, "completed_utc"
    dt = _parse_iso_utc(rec.get("handoff_utc"))
    if dt is not None:
        return dt, "handoff_utc"
    return None, "none"


def _max_concurrency(intervals: list[tuple[_dt.datetime, _dt.datetime]]) -> int | None:
    if not intervals:
        return None
    events: list[tuple[_dt.datetime, int]] = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((end, -1))
    # Process end (-1) before start (+1) at identical timestamps.
    events.sort(key=lambda item: (item[0], item[1]))
    cur = 0
    peak = 0
    for _, delta in events:
        cur += delta
        peak = max(peak, cur)
    return peak


def _classify_ops_or_strategy(rec: dict[str, Any]) -> str:
    role = rec.get("composable_role") or rec.get("role") or ""
    if role in _OPS_ROLES:
        return "ops"
    if role in _STRATEGY_ROLES:
        # Refine generic builder/coordinator slots only when slot clearly denotes ops domain.
        slot_low = (rec.get("slot") or "").lower()
        if any(tok in slot_low for tok in _OPS_HINT_TOKENS):
            return "ops"
        return "strategy"
    slot_low = (rec.get("slot") or "").lower()
    if any(tok in slot_low for tok in _OPS_HINT_TOKENS):
        return "ops"
    tags_low = " ".join(rec.get("tags") or []).lower()
    if any(tok in tags_low for tok in _OPS_HINT_TOKENS):
        return "ops"
    return "unclassified"


def _compute_tree_depths(
    all_records_by_cid: dict[str, dict[str, Any]],
) -> tuple[dict[str, int], int]:
    """Compute cycle-safe tree depth per conversation_id iteratively (L0=0, L1=1, L2=2, L3=3)."""
    memo: dict[str, int] = {}
    cycle_edges: set[tuple[str, str]] = set()
    cycle_members: set[str] = set()

    for start_cid in sorted(all_records_by_cid):
        if start_cid in memo:
            continue
        path: list[str] = []
        path_index: dict[str, int] = {}
        cur = start_cid
        while cur not in memo:
            rec = all_records_by_cid.get(cur)
            if rec is None:
                break
            parent_cid = str(rec.get("parent_conversation_id") or "").strip()
            path_index[cur] = len(path)
            path.append(cur)
            if not parent_cid or parent_cid not in all_records_by_cid:
                break
            if parent_cid == cur:
                cycle_edges.add((cur, parent_cid))
                cycle_members.add(cur)
                break
            if parent_cid in path_index:
                cycle_edges.add((cur, parent_cid))
                cycle_members.update(path[path_index[parent_cid]:])
                cycle_members.add(cur)
                break
            cur = parent_cid

        for node_cid in reversed(path):
            if node_cid in memo:
                continue
            rec = all_records_by_cid[node_cid]
            base = _LEVEL_BASE_DEPTH.get(_norm_level(rec.get("level")), 0)
            parent_cid = str(rec.get("parent_conversation_id") or "").strip()
            if node_cid in cycle_members or not parent_cid or parent_cid not in memo:
                memo[node_cid] = base
            else:
                parent_depth = memo[parent_cid]
                rec_lvl = _norm_level(rec.get("level"))
                parent_lvl = _norm_level((all_records_by_cid.get(parent_cid) or {}).get("level"))
                if rec_lvl and parent_lvl and rec_lvl == parent_lvl:
                    # Lateral shift rotation (e.g. L0 shift2 -> L0 shift1) does not increase org depth.
                    memo[node_cid] = parent_depth
                else:
                    memo[node_cid] = parent_depth + 1

    return memo, len(cycle_edges)


def _tier_cost_unit(rec: dict[str, Any]) -> int:
    model = rec.get("model") or ""
    lvl = _norm_level(rec.get("level"))
    tier = _classify_model_tier(model, level=lvl) if model else "unknown"
    if tier in _TIER_COST_UNITS:
        return _TIER_COST_UNITS[tier]
    if lvl == "L0":
        return 8
    if lvl == "L1":
        return 4
    if lvl == "L2":
        return 2
    if lvl in {"L3", "WORKER"}:
        return 1
    return 1


_PLURAL_COUNTER_KEYS: frozenset[str] = frozenset({"wrong_effects", "reopens", "human_interventions"})


def _count_flag_or_int(rec: dict[str, Any], *keys: str) -> int:
    """Extract a non-negative integer count from the first present bool/int record field."""
    for key in keys:
        val = rec.get(key)
        if val is None:
            continue
        if key in _PLURAL_COUNTER_KEYS:
            parsed = _parse_nonneg_int_strict(val)
            if parsed is not None:
                return parsed
            continue
        if isinstance(val, bool):
            return 1 if val else 0
        if isinstance(val, int) and val >= 0:
            return val
        if isinstance(val, float) and math.isfinite(val) and val >= 0:
            return int(val)
    return 0


def _compute_depth_telemetry(
    recs: list[dict[str, Any]],
    *,
    all_records_by_cid: dict[str, dict[str, Any]],
    depths_by_cid: dict[str, int],
    cycles_detected: int,
    completed_done: int,
) -> dict[str, Any]:
    """Compute depth, L3 utilization, verifier separation, cost/slice, and PILOT/MAST routing telemetry."""
    l3_children_by_parent: dict[str, set[str]] = {}
    verifier_children_by_parent: dict[str, set[str]] = {}
    verifier_siblings_by_parent: dict[str, set[str]] = {}
    for cid, node in all_records_by_cid.items():
        parent_cid = str(node.get("parent_conversation_id") or "").strip()
        lvl = _norm_level(node.get("level"))
        role = _norm_role(node.get("composable_role")) or _norm_role(node.get("role"))
        node_status = str(node.get("status") or "").strip().lower()
        if parent_cid and lvl == "L3":
            l3_children_by_parent.setdefault(parent_cid, set()).add(cid)
        # P1-E4: Only passing/completed independent verifiers count toward verifier_separation_rate.
        if parent_cid and role in _VERIFIER_ROLES and node_status in _COMPLETED_STATUSES:
            verifier_children_by_parent.setdefault(parent_cid, set()).add(cid)
            verifier_siblings_by_parent.setdefault(parent_cid, set()).add(cid)

    max_tree_depth = max((depths_by_cid.get(r["conversation_id"], 0) for r in recs), default=0)
    l3_cids = {r["conversation_id"] for r in recs if _norm_level(r.get("level")) == "L3"}
    l3_convs_count = len(l3_cids)

    l2_total = 0
    l2_with_l3 = 0
    completed_l2_count = 0
    completed_l2_l3_count = 0
    verifier_separated_count = 0
    total_cost_units = 0
    l3_children_total = 0
    l3_subagents_total = 0
    accepted_goal_keys: set[str] = set()
    any_completed_declares_goal = False
    wrong_effects = 0
    reopens = 0
    human_interventions = 0
    accepted_ts_starts: list[_dt.datetime] = []
    accepted_ts_ends: list[_dt.datetime] = []

    delegation_modes: dict[str, int] = {}
    delegation_mode_recorded = 0
    tier_escalation_recorded = 0
    tier_escalated_count = 0
    role_override_recorded = 0
    role_override_count = 0
    mast_buckets: dict[str, int] = {}

    for rec in recs:
        cid = rec["conversation_id"]
        lvl = _norm_level(rec.get("level"))
        status = str(rec.get("status") or "").strip().lower()
        is_completed = bool(rec.get("has_done")) and status in _COMPLETED_STATUSES
        total_cost_units += _tier_cost_unit(rec)
        wrong_effects += _count_flag_or_int(rec, "wrong_effects", "wrong_effect")
        reopens += _count_flag_or_int(rec, "reopens", "reopened")
        human_interventions += _count_flag_or_int(rec, "human_interventions", "human_intervention")

        if is_completed:
            rec_goals = _extract_canonical_goals(rec)
            if rec_goals:
                any_completed_declares_goal = True
            if rec_goals and _is_accepted_goal_record(rec):
                accepted_goal_keys.update(rec_goals)
                start_dt, _ = _record_start(rec)
                end_dt, _ = _record_end(rec)
                if not (start_dt is not None and end_dt is not None and end_dt < start_dt):
                    if start_dt is not None:
                        accepted_ts_starts.append(start_dt)
                    if end_dt is not None:
                        accepted_ts_ends.append(end_dt)

        rec_l3_children = rec.get("l3_children_count")
        rec_l3_subagents = rec.get("l3_subagents_count")
        if isinstance(rec_l3_children, int):
            l3_children_total += rec_l3_children
        if isinstance(rec_l3_subagents, int):
            l3_subagents_total += rec_l3_subagents

        if lvl == "L2":
            l2_total += 1
            has_mode_a_child = bool(l3_children_by_parent.get(cid))
            has_reported_l3 = (isinstance(rec_l3_children, int) and rec_l3_children > 0) or (
                isinstance(rec_l3_subagents, int) and rec_l3_subagents > 0
            )
            if has_mode_a_child or has_reported_l3:
                l2_with_l3 += 1
            if is_completed:
                completed_l2_count += 1

        if lvl in {"L2", "L3"} and is_completed:
            completed_l2_l3_count += 1
            parent_cid = str(rec.get("parent_conversation_id") or "").strip()
            has_child_verifier = any(vcid != cid for vcid in verifier_children_by_parent.get(cid, set()))
            has_sibling_verifier = bool(parent_cid) and any(
                vcid != cid for vcid in verifier_siblings_by_parent.get(parent_cid, set())
            )
            if rec.get("independent_verifier_used") is True or has_child_verifier or has_sibling_verifier:
                verifier_separated_count += 1

        dm = str(rec.get("delegation_mode") or "").strip().lower()
        if dm:
            delegation_mode_recorded += 1
            delegation_modes[dm] = delegation_modes.get(dm, 0) + 1

        if isinstance(rec.get("tier_escalated"), bool):
            tier_escalation_recorded += 1
            if rec["tier_escalated"]:
                tier_escalated_count += 1
        if isinstance(rec.get("role_override_applied"), bool):
            role_override_recorded += 1
            if rec["role_override_applied"]:
                role_override_count += 1
        for bkey, bval in (rec.get("mast_failure_buckets") or {}).items():
            mast_buckets[bkey] = mast_buckets.get(bkey, 0) + int(bval)

    l3_utilization_pct = round((l2_with_l3 / l2_total) * 100.0, 1) if l2_total > 0 else 0.0
    verifier_separation_rate = (
        round((verifier_separated_count / completed_l2_l3_count) * 100.0, 1)
        if completed_l2_l3_count > 0
        else 0.0
    )
    unique_accepted_goals = len(accepted_goal_keys)
    cost_per_accepted_goal = (
        round(total_cost_units / unique_accepted_goals, 4)
        if unique_accepted_goals > 0
        else None
    )
    if unique_accepted_goals > 0:
        cost_per_verified_slice = cost_per_accepted_goal
    elif not any_completed_declares_goal and completed_done > 0:
        cost_per_verified_slice = round(total_cost_units / completed_done, 4)
    else:
        cost_per_verified_slice = None
    verified_goals_per_hour: float | None = None
    if unique_accepted_goals > 0 and accepted_ts_starts and accepted_ts_ends:
        span_seconds = (max(accepted_ts_ends) - min(accepted_ts_starts)).total_seconds()
        if span_seconds > 0:
            verified_goals_per_hour = round(unique_accepted_goals / (span_seconds / 3600.0), 4)
    tier_escalation_rate = (
        round(tier_escalated_count / tier_escalation_recorded, 4)
        if tier_escalation_recorded > 0
        else None
    )
    role_override_rate = (
        round(role_override_count / role_override_recorded, 4)
        if role_override_recorded > 0
        else None
    )

    return {
        "max_tree_depth": max_tree_depth,
        "cycles_detected": cycles_detected,
        "l3_conversations_count": l3_convs_count,
        "l2_total_count": l2_total,
        "l2_with_l3_count": l2_with_l3,
        "completed_l2_count": completed_l2_count,
        "l3_utilization_pct": l3_utilization_pct,
        "l3_children_total": l3_children_total,
        "l3_subagents_total": l3_subagents_total,
        "verifier_separated_count": verifier_separated_count,
        "completed_l2_l3_count": completed_l2_l3_count,
        "verifier_separation_rate": verifier_separation_rate,
        "total_tier_cost_units": total_cost_units,
        "unique_accepted_goals": unique_accepted_goals,
        "cost_per_accepted_goal": cost_per_accepted_goal,
        "cost_per_verified_slice": cost_per_verified_slice,
        "verified_goals_per_hour": verified_goals_per_hour,
        "wrong_effects": wrong_effects,
        "reopens": reopens,
        "human_interventions": human_interventions,
        "delegation_modes": dict(sorted(delegation_modes.items())),
        "delegation_mode_recorded_count": delegation_mode_recorded,
        "tier_escalation_rate": tier_escalation_rate,
        "tier_escalated_count": tier_escalated_count,
        "tier_escalation_recorded_count": tier_escalation_recorded,
        "role_override_rate": role_override_rate,
        "role_override_count": role_override_count,
        "role_override_recorded_count": role_override_recorded,
        "mast_failure_buckets": dict(sorted(mast_buckets.items())),
    }


def _compute_group_metrics(
    recs: list[dict[str, Any]],
    *,
    scope: str,
    all_records_by_cid: dict[str, dict[str, Any]] | None = None,
    depths_by_cid: dict[str, int] | None = None,
    cycles_detected: int = 0,
) -> dict[str, Any]:
    total = len(recs)
    starts: list[_dt.datetime] = []
    ends: list[_dt.datetime] = []
    paired_durations: list[float] = []
    intervals: list[tuple[_dt.datetime, _dt.datetime]] = []

    by_level: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_model_counts: dict[str, int] = {}
    by_tier_counts: dict[str, int] = {}
    model_recorded = 0

    handoffs_count = 0
    trigger_levels: dict[str, int] = {}
    compaction_vals: list[float] = []

    ci_reported = 0
    ci_failed_count = 0
    ci_caught_count = 0
    ci_text_mentions = 0
    windows_ci_mentions = 0
    packaging_mentions = 0

    l0_l1_total = 0
    l0_l1_steps_vals: list[float] = []
    step_sources: dict[str, int] = {}
    all_steps_reported = 0

    completed_done = 0
    completed_issue_ids: set[int] = set()
    ops_steps_vals: list[float] = []
    strategy_steps_vals: list[float] = []
    ops_convs = 0
    strategy_convs = 0
    unclassified_convs = 0

    for rec in recs:
        lvl = rec.get("level") or "UNKNOWN"
        by_level[lvl] = by_level.get(lvl, 0) + 1

        if rec.get("has_done") and rec.get("status"):
            st = rec["status"]
        elif rec.get("has_handoff"):
            st = "handed_off"
        else:
            st = "in_progress"
        by_status[st] = by_status.get(st, 0) + 1

        if rec.get("has_done") and str(rec.get("status") or "").strip().lower() in _COMPLETED_STATUSES:
            completed_done += 1
            for num in rec.get("issues") or []:
                completed_issue_ids.add(num)

        start_dt, _ = _record_start(rec)
        end_dt, _ = _record_end(rec)
        # P1-E9: Guard reversed timestamps (end_dt < start_dt) by excluding the invalid interval.
        if not (start_dt is not None and end_dt is not None and end_dt < start_dt):
            if start_dt is not None:
                starts.append(start_dt)
            if end_dt is not None:
                ends.append(end_dt)
            if start_dt is not None and end_dt is not None:
                paired_durations.append((end_dt - start_dt).total_seconds())
                intervals.append((start_dt, end_dt))

        model = rec.get("model") or ""
        if model:
            model_recorded += 1
            model_key = model
            tier_key = _classify_model_tier(model, level=lvl)
        else:
            model_key = "unrecorded"
            tier_key = "unknown"
        by_model_counts[model_key] = by_model_counts.get(model_key, 0) + 1
        by_tier_counts[tier_key] = by_tier_counts.get(tier_key, 0) + 1

        if rec.get("has_handoff"):
            handoffs_count += 1
            tl = rec.get("trigger_level") or "unspecified"
            trigger_levels[tl] = trigger_levels.get(tl, 0) + 1

        if _is_finite_nonneg_number(rec.get("compactions")):
            compaction_vals.append(float(rec["compactions"]))

        has_ci_bool = any(isinstance(rec.get(k), bool) for k in ("ci_caught", "ci_failed", "ci_passed"))
        if has_ci_bool:
            ci_reported += 1
            # P1-E5: Count failures and caught failures accurately; ci_failed=True & ci_caught=False yields 0.0, not 1.0.
            if rec.get("ci_failed") is True:
                ci_failed_count += 1
                if rec.get("ci_caught") is True:
                    ci_caught_count += 1

        text_blob = "\n".join(
            (rec.get("open_tensions") or [])
            + (rec.get("unresolved_tensions") or [])
            + (rec.get("verified_receipts") or [])
        )
        if text_blob:
            if _CI_FAIL_TEXT_RE.search(text_blob):
                ci_text_mentions += 1
            if _WINDOWS_CI_TEXT_RE.search(text_blob):
                windows_ci_mentions += 1
            if _PACKAGING_TEXT_RE.search(text_blob):
                packaging_mentions += 1

        if _is_finite_nonneg_number(rec.get("steps")):
            all_steps_reported += 1
            src = rec.get("step_source") or "explicit"
            step_sources[src] = step_sources.get(src, 0) + 1

        if lvl in {"L0", "L1"}:
            l0_l1_total += 1
            if _is_finite_nonneg_number(rec.get("steps")):
                l0_l1_steps_vals.append(float(rec["steps"]))

        if _is_finite_nonneg_number(rec.get("ops_steps")):
            ops_steps_vals.append(float(rec["ops_steps"]))
        if _is_finite_nonneg_number(rec.get("strategy_steps")):
            strategy_steps_vals.append(float(rec["strategy_steps"]))

        cls = _classify_ops_or_strategy(rec)
        if cls == "ops":
            ops_convs += 1
        elif cls == "strategy":
            strategy_convs += 1
        else:
            unclassified_convs += 1

    wall_clock_seconds: float | None = None
    window_start_utc: str | None = None
    window_end_utc: str | None = None
    if starts and ends:
        min_start = min(starts)
        max_end = max(ends)
        if max_end >= min_start:
            wall_clock_seconds = round((max_end - min_start).total_seconds(), 2)
            window_start_utc = min_start.strftime("%Y-%m-%dT%H:%M:%SZ")
            window_end_utc = max_end.strftime("%Y-%m-%dT%H:%M:%SZ")

    sum_child_seconds = round(sum(paired_durations), 2) if paired_durations else None
    parallelism_factor: float | None = None
    if wall_clock_seconds is not None and wall_clock_seconds > 0 and sum_child_seconds is not None:
        parallelism_factor = round(sum_child_seconds / wall_clock_seconds, 2)

    def _pct_map(counts: dict[str, int], denom: int) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for k in sorted(counts):
            c = counts[k]
            out[k] = {
                "count": c,
                "pct": round((c / denom) * 100.0, 1) if denom > 0 else 0.0,
            }
        return out

    l0_l1_steps_total: int | float | None = None
    if l0_l1_steps_vals:
        raw_sum = sum(l0_l1_steps_vals)
        l0_l1_steps_total = int(raw_sum) if float(raw_sum).is_integer() else round(raw_sum, 2)
    l0_l1_step_efficiency: float | None = None
    if l0_l1_steps_total is not None and l0_l1_steps_total > 0:
        l0_l1_step_efficiency = round(completed_done / l0_l1_steps_total, 4)

    proxy_ratio: float | None = round(ops_convs / strategy_convs, 4) if strategy_convs > 0 else None
    explicit_ops_strat = bool(ops_steps_vals and strategy_steps_vals)
    explicit_step_ratio: float | None = None
    if explicit_ops_strat:
        strat_sum = sum(strategy_steps_vals)
        ops_sum = sum(ops_steps_vals)
        explicit_step_ratio = round(ops_sum / strat_sum, 4) if strat_sum > 0 else None
        ops_to_strategy_ratio: dict[str, Any] = {
            "value": explicit_step_ratio,
            "method": "explicit_steps",
            "proxy_ratio": proxy_ratio,
            "explicit_step_ratio": explicit_step_ratio,
            "ops_value": ops_sum,
            "strategy_value": strat_sum,
            "ops_conversations": ops_convs,
            "strategy_conversations": strategy_convs,
            "unclassified_conversations": unclassified_convs,
            "recorded_count": min(len(ops_steps_vals), len(strategy_steps_vals)),
            "total_count": total,
        }
    else:
        ops_to_strategy_ratio = {
            "value": proxy_ratio,
            "method": "conversation_proxy",
            "proxy_ratio": proxy_ratio,
            "explicit_step_ratio": None,
            "ops_conversations": ops_convs,
            "strategy_conversations": strategy_convs,
            "unclassified_conversations": unclassified_convs,
            "explicit_steps_recorded_count": 0,
            "total_count": total,
        }

    if all_records_by_cid is None:
        all_records_by_cid = {r["conversation_id"]: r for r in recs}
    if depths_by_cid is None:
        depths_by_cid, cycles_detected = _compute_tree_depths(all_records_by_cid)
    depth_telemetry = _compute_depth_telemetry(
        recs,
        all_records_by_cid=all_records_by_cid,
        depths_by_cid=depths_by_cid,
        cycles_detected=cycles_detected,
        completed_done=completed_done,
    )

    return {
        "scope": scope,
        "conversations_total": total,
        "by_level": dict(sorted(by_level.items())),
        "by_status": dict(sorted(by_status.items())),
        "completed_done_count": completed_done,
        "completed_issue_ids_count": len(completed_issue_ids),
        "unique_accepted_goals": depth_telemetry["unique_accepted_goals"],
        "cost_per_accepted_goal": depth_telemetry["cost_per_accepted_goal"],
        "verified_goals_per_hour": depth_telemetry["verified_goals_per_hour"],
        "wrong_effects": depth_telemetry["wrong_effects"],
        "reopens": depth_telemetry["reopens"],
        "human_interventions": depth_telemetry["human_interventions"],
        "window_start_utc": window_start_utc,
        "window_end_utc": window_end_utc,
        "wall_clock_seconds": wall_clock_seconds,
        "sum_child_duration_seconds": sum_child_seconds,
        "paired_duration_coverage": {"recorded": len(paired_durations), "total": total},
        "parallelism_factor": parallelism_factor,
        "max_concurrent_shifts": _max_concurrency(intervals),
        "depth_telemetry": depth_telemetry,
        "model_tier_mix": {
            "coverage": {"recorded": model_recorded, "total": total},
            "by_model": _pct_map(by_model_counts, total),
            "by_tier": _pct_map(by_tier_counts, total),
        },
        "rotation": {
            "shift_handoffs_count": handoffs_count,
            "rotation_rate": round(handoffs_count / total, 4) if total > 0 else None,
            "trigger_levels": dict(sorted(trigger_levels.items())),
        },
        "compactions": {
            "avg_per_shift": round(sum(compaction_vals) / len(compaction_vals), 2) if compaction_vals else None,
            "total": sum(compaction_vals) if compaction_vals else None,
            "recorded_count": len(compaction_vals),
            "total_count": total,
        },
        "ci_catch_rate": {
            "value": (
                round(ci_caught_count / ci_failed_count, 4)
                if ci_failed_count > 0
                else (0.0 if ci_reported > 0 else None)
            ),
            "caught_count": ci_caught_count,
            "failed_count": ci_failed_count,
            "reported_count": ci_reported,
            "total_count": total,
            "source": "explicit" if ci_reported > 0 else "none",
            "text_failure_mentions": ci_text_mentions,
        },
        "l0_l1_step_efficiency": {
            "value": l0_l1_step_efficiency,
            "completed_done_count": completed_done,
            "l0_l1_steps_total": l0_l1_steps_total,
            "l0_l1_steps_recorded_count": len(l0_l1_steps_vals),
            "l0_l1_total_count": l0_l1_total,
            "all_steps_recorded_count": all_steps_reported,
            "step_sources": dict(sorted(step_sources.items())),
        },
        "ops_to_strategy_ratio": ops_to_strategy_ratio,
        "_text_signals": {
            "windows_ci_mentions": windows_ci_mentions,
            "packaging_mentions": packaging_mentions,
        },
    }
