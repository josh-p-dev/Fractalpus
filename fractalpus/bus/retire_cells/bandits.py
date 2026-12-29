"""Thompson and Pareto bandit updates on verified retire outcomes."""
from __future__ import annotations

import math
import pathlib
from typing import Any

from fractalpus.bus.retire_cells.common import (
    _atomic_write_json_local,
    _log_degraded_hook,
    _read_json_dict_safe,
    _utc_now_iso,
)

def _update_thompson_bandit_on_retire(
    *,
    target_ops: pathlib.Path,
    repo_root: pathlib.Path,
    shift_records: list[dict[str, Any]],
) -> int:
    """Update ContextualThompsonBandit posteriors and persist to routing/thompson_state.json."""
    if not shift_records or not target_ops.exists():
        return 0
    from fractalpus.routing.thompson_bandit import (
        BANDIT_GEARS,
        BanditObservation,
        ContextualThompsonBandit,
        infer_repo_stack,
        measured_cost,
        normalize_complexity_bucket,
    )

    state_path = target_ops / "routing" / "thompson_state.json"
    prev_state = _read_json_dict_safe(state_path)
    prev_obs_count = int(prev_state.get("observation_count") or 0)

    # Feed failed appends through the same keyed replay as durable tier rows.
    # This also recovers the previous gear for a correction with unknown gear.
    bandit = ContextualThompsonBandit()
    bandit.ingest_ops_dir(
        target_ops, unwritten=[rec for rec in shift_records if rec.get("tier_written") is False]
    )
    if bandit.read_errors:
        _log_degraded_hook("thompson_replay", bandit.read_errors[0], ops_dir=target_ops)
        return 0
    updates = 0
    for rec in shift_records:
        if not bool(rec.get("outcome_verified", False)):
            continue
        raw_gear = str(rec.get("active_gear") or "").strip().lower()
        if raw_gear not in BANDIT_GEARS:
            continue
        gear = raw_gear
        cid_str = str(rec.get("conversation_id") or "").strip()
        if cid_str and cid_str in bandit._ingested_conv_source:
            # Replay already applied an observation or an authoritative retraction.
            continue
        owned_globs = rec.get("owned_globs")
        repo_stack = rec.get("repo_stack") or infer_repo_stack(owned_globs=owned_globs, cwd=repo_root)
        complexity_bucket = normalize_complexity_bucket(
            rec.get("complexity_bucket") or rec.get("risk_tier") or gear
        )
        causal_ok = not (
            rec.get("decision_effect_enforced") is True
            and float(rec.get("operational_credit") or 0.0) <= 0.0
        )
        obs = BanditObservation(
            gear=gear,
            level=str(rec.get("level") or "L2"),
            role=str(rec.get("role") or "coordinator"),
            complexity_bucket=complexity_bucket,
            repo_stack=repo_stack,
            pass_at_1=bool(rec.get("passed", False)) and not rec.get("rolled_back") and causal_ok,
            cost_usd=measured_cost(rec),
            latency_s=rec.get("latency_s"),
            source="retire_hook",
            conversation_id=cid_str or None,
            budget_reservation_id=str(rec.get("budget_reservation_id") or "") or None,
        )
        bandit.observe(obs)
        if cid_str:
            bandit.ingested_conversation_ids.add(cid_str)
        updates += 1

    serialized_posteriors: dict[str, dict[str, Any]] = {}
    for ctx_key, bucket in bandit._posteriors.items():
        serialized_posteriors[ctx_key.as_str()] = {
            g: post.to_dict() for g, post in bucket.items()
        }

    total_obs = int(bandit._total_observations)
    # Replay can reverse a win without adding a pull, or retract the last pull.
    if (
        updates == 0
        and total_obs == prev_obs_count
        and serialized_posteriors == prev_state.get("posteriors", {})
        and bandit.pending_tier_outcomes == prev_state.get("pending_tier_outcomes", {})
    ):
        return 0
    effective_updates = updates if updates > 0 else max(0, total_obs - prev_obs_count)
    payload = {
        "schema_version": "1.0",
        "updated_utc": _utc_now_iso(),
        "observation_count": total_obs,
        "total_bandit_observations": total_obs,
        "last_updates": effective_updates,
        "posteriors": serialized_posteriors,
        "pending_tier_outcomes": bandit.pending_tier_outcomes,
    }
    _atomic_write_json_local(state_path, payload)
    return effective_updates


def _update_pareto_bandit_on_retire(
    *,
    target_ops: pathlib.Path,
    shift_records: list[dict[str, Any]],
) -> int:
    """Update ParetoBandit with retired shift outcomes and persist to routing/pareto_bandit_state.json."""
    if not shift_records or not target_ops.exists():
        return 0
    from fractalpus.economics.pareto_bandit import ArmSpec, ParetoBandit
    from fractalpus.routing.thompson_bandit import measured_cost, tier_outcome_rows

    state_path = target_ops / "routing" / "pareto_bandit_state.json"
    pb = ParetoBandit()

    # Rebuild ParetoBandit from deduplicated latest-per-conversation verified outcomes
    # so rollback corrections supersede earlier successes instead of double-counting pulls/spend.
    canonical_by_cid: dict[str, dict[str, Any]] = {}
    unkeyed_verified: list[dict[str, Any]] = []
    try:
        history, _ = tier_outcome_rows(target_ops)
    except (OSError, UnicodeError):
        return 0

    fresh = [
        rec for rec in shift_records
        if rec.get("outcome_verified") is True and rec.get("retirement_only") is not True
    ]
    if not fresh:
        return 0
    history.extend(fresh)
    for rec in history:
        if rec.get("outcome_verified") is not True or rec.get("retirement_only") is True:
            continue
        rec_cid = str(rec.get("conversation_id") or "").strip()
        cost = measured_cost(rec)
        if cost is None and rec_cid in canonical_by_cid:
            cost = measured_cost(canonical_by_cid[rec_cid])
        if cost is not None:
            rec = {**rec, "actual_usd": cost}
        if rec_cid:
            canonical_by_cid[rec_cid] = rec
        else:
            unkeyed_verified.append(rec)

    dedup_records = list(canonical_by_cid.values()) + unkeyed_verified
    applied_records = 0
    for rec in dedup_records:
        try:
            if rec.get("rolled_back") is True:
                direct_reward = 0.0
            elif (
                rec.get("decision_effect_enforced") is True
                and float(rec.get("operational_credit") or 0.0) <= 0.0
            ):
                direct_reward = 0.0
            elif rec.get("reward_scalar") is not None and not isinstance(rec.get("reward_scalar"), bool):
                direct_reward = float(rec.get("reward_scalar"))
            else:
                direct_reward = 1.0 if bool(rec.get("passed", False)) else 0.0
            if not math.isfinite(direct_reward):
                continue
            raw_usd = rec.get("actual_usd")
            if raw_usd is None or isinstance(raw_usd, bool):
                cost_usd = 0.0
            else:
                cost_usd = float(raw_usd)
                if not math.isfinite(cost_usd) or cost_usd < 0.0:
                    continue
            raw_lat = rec.get("latency_s") if rec.get("latency_s") is not None else rec.get("wall_seconds")
            if raw_lat is None or isinstance(raw_lat, bool):
                latency_ms = None
            else:
                lat_val = float(raw_lat)
                if not math.isfinite(lat_val) or lat_val < 0.0:
                    continue
                latency_ms = lat_val * 1000.0
                if not math.isfinite(latency_ms):
                    continue
        except (TypeError, ValueError, OverflowError):
            # Quarantine malformed/overflowing historical measurements individually.
            continue

        model_val = str(rec.get("model") or "").strip()
        level_val = str(rec.get("level") or "L2").strip()
        gear_val = str(rec.get("active_gear") or "unknown").strip()
        arm_id = model_val or f"{level_val}:{gear_val}"
        if arm_id not in pb.arm_ids:
            pb.register_arm(ArmSpec(arm_id=arm_id))
        pb.update(
            arm_id,
            direct_reward=direct_reward,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
        )
        applied_records += 1

    if applied_records == 0:
        return 0

    updates = len(fresh)

    arms_out: dict[str, dict[str, Any]] = {}
    for arm_id in pb.arm_ids:
        m = pb.get_arm(arm_id)
        arms_out[arm_id] = {
            "direct_mean": round(m.direct_mean, 6),
            "direct_weight": round(m.direct_weight, 6),
            "cost_mean_usd": round(m.cost_mean_usd, 8),
            "cost_weight": round(m.cost_weight, 6),
            "latency_mean_ms": round(m.latency_mean_ms, 3),
            "latency_weight": round(m.latency_weight, 6),
            "n_pulls": int(m.n_pulls),
            "n_direct": int(m.n_direct),
        }

    payload = {
        "schema_version": "1.0",
        "updated_utc": _utc_now_iso(),
        "total_steps": int(pb.total_steps),
        "total_spend_usd": round(pb.total_spend_usd, 8),
        "lambda_t": round(pb.lambda_t, 6),
        "arms": arms_out,
        "pareto_frontier": [pt.to_dict() for pt in pb.pareto_frontier()],
    }
    _atomic_write_json_local(state_path, payload)
    return updates
