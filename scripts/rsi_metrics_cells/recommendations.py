"""Role scorecards, override recommendations, and wave-level recommendations."""
from __future__ import annotations

import math
import statistics
from pathlib import Path
from typing import Any

from fractalpus.strangler_cells.rsi_metrics_helpers import (
    DEFAULT_MIN_SAMPLES as _DEFAULT_MIN_SAMPLES,
)
from fractalpus.strangler_cells.rsi_metrics_helpers import (
    _is_number,
    _norm_level,
    _norm_role,
)
from scripts.rsi_metrics_cells.common import (
    _COMPLETED_STATUSES,
    _FAILED_OR_BLOCKED_STATUSES,
    _LIGHTWEIGHT_ROLES,
    _SCORECARD_DOWNGRADE_MIN_TELEMETRY,
    _SCORECARD_HIGH_COMPACTION_RATE,
    _SCORECARD_HIGH_HANDOFF_RATE,
    _SCORECARD_HIGH_SUCCESS,
    _SCORECARD_LIGHT_COST_MAX,
    _SCORECARD_LIGHT_STEPS_MAX,
    _SCORECARD_LOW_SUCCESS,
    _TIER_COST_RANK,
    _WAVE_NUM_RE,
    _classify_model_tier,
    _is_finite_nonneg_number,
    _load_config_loader,
)
from scripts.rsi_metrics_cells.metrics import (
    _classify_ops_or_strategy,
    _record_end,
    _record_start,
)


def _is_l3_epoch_wave(wave_name: str, wave_records: list[dict[str, Any]]) -> bool:
    """Return True only for L3-epoch waves (wave >= 6 or explicit L3 schema present)."""
    m = _WAVE_NUM_RE.search(wave_name)
    if m and int(m.group(1)) >= 6:
        return True
    for r in wave_records:
        if _norm_level(r.get("level")) == "L3":
            return True
        if r.get("l3_children_count") is not None or r.get("l3_subagents_count") is not None:
            return True
    return False


def _build_recommendations(
    waves: dict[str, dict[str, Any]],
    root: dict[str, Any],
    overall: dict[str, Any],
    records: list[dict[str, Any]],
) -> list[dict[str, str]]:
    recs: list[dict[str, str]] = []
    records_by_wave: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        w = str(r.get("wave") or "root")
        records_by_wave.setdefault(w, []).append(r)

    comp = overall["compactions"]
    if comp["recorded_count"] == 0 and comp["total_count"] > 0:
        recs.append({
            "priority": "P1",
            "category": "telemetry_gap",
            "finding": f"Compaction count is not recorded on 0/{comp['total_count']} conversations.",
            "action": "Emit numeric `compactions` in DONE.json and SHIFT_HANDOFF.json so rotation thresholds can be tuned empirically.",
        })

    ci = overall["ci_catch_rate"]
    if ci["reported_count"] == 0 and ci["total_count"] > 0:
        extra = ""
        if ci["text_failure_mentions"] > 0:
            extra = f" ({ci['text_failure_mentions']} record(s) mention CI failures in prose)"
        recs.append({
            "priority": "P1",
            "category": "telemetry_gap",
            "finding": f"Structured CI catch booleans are not recorded on 0/{ci['total_count']} conversations{extra}.",
            "action": "Add explicit `ci_caught`/`ci_failed` booleans to DONE.json when PR/CI checks complete.",
        })

    o2s = overall["ops_to_strategy_ratio"]
    if o2s["method"] == "conversation_proxy":
        recs.append({
            "priority": "P1",
            "category": "telemetry_gap",
            "finding": f"ops_to_strategy_ratio uses conversation_proxy because explicit ops_steps/strategy_steps are missing (0/{o2s['total_count']}).",
            "action": "Record `steps`, `ops_steps`, and `strategy_steps` per shift to separate coordinator strategy cost from bookkeeping.",
        })

    # Yellow/red step-budget rotations.
    for r in records:
        if r.get("has_handoff") and r.get("trigger_level") in {"yellow", "red"}:
            step_txt = f"steps={r['steps']} ({r['step_source']})" if _is_number(r.get("steps")) else "steps=N/A"
            recs.append({
                "priority": "P0" if r["trigger_level"] == "red" else "P1",
                "category": "shift_rotation",
                "finding": f"{r['slot'] or r['conversation_id'][:8]} triggered {r['trigger_level'].upper()} rotation ({step_txt}).",
                "action": "Offload mechanical ops (board seeding, wave closeout, hygiene checks) to single-shot CLIs and cheap worker roles (`chief_of_staff`).",
            })

    # Wave-specific checks.
    for wave_name, wm in sorted(waves.items()):
        pf = wm["parallelism_factor"]
        if wm["completed_done_count"] >= 2 and pf is not None and pf < 1.5:
            recs.append({
                "priority": "P1",
                "category": "parallelism",
                "finding": f"{wave_name} parallelism_factor is {pf:.2f}x (<1.50x target) across {wm['conversations_total']} conversations.",
                "action": "Partition `owned_globs` disjointly pre-flight and launch independent L2 slots in parallel.",
            })
        elif wm["completed_done_count"] == 0 and wm["conversations_total"] > 0:
            recs.append({
                "priority": "P2",
                "category": "in_progress",
                "finding": f"{wave_name} has {wm['conversations_total']} active conversation(s) with 0 completed DONE.json files yet.",
                "action": "Re-run rsi_metrics.py after wave closeout to compare wall-clock and parallelism deltas.",
            })
        dt = wm.get("depth_telemetry") or {}
        if (
            _is_l3_epoch_wave(wave_name, records_by_wave.get(wave_name, []))
            and int(dt.get("completed_l2_count") or 0) >= 3
            and float(dt.get("l3_utilization_pct") or 0.0) == 0.0
        ):
            recs.append({
                "priority": "P1",
                "category": "l3_underutilization",
                "finding": (
                    f"{wave_name} completed {dt['completed_l2_count']} L2 shift(s) with 0.0% L3 utilization "
                    f"(max_tree_depth={dt.get('max_tree_depth', 0)})."
                ),
                "action": (
                    "Decompose multi-file or multi-concern L2 work via Mode A top-level L3 conversations "
                    "(`org_bus.py launch-one --level L3`) or Mode B atomic scoped subagents (`swarm`/`invoke_subagent`)."
                ),
            })

    # Cheap-role routing opportunity (check non-L0 Neon Medium share vs ops/worker tasks).
    ops_on_l1 = [
        r for r in records
        if r.get("level") == "L1" and _classify_model_tier(r.get("model") or "") == "l1"
        and _classify_ops_or_strategy(r) == "ops"
    ]
    if ops_on_l1:
        slots = ", ".join(sorted({r["slot"] or r["conversation_id"][:8] for r in ops_on_l1})[:4])
        recs.append({
            "priority": "P1",
            "category": "cost_routing",
            "finding": f"{len(ops_on_l1)} ops-heavy L1 shift(s) ran on L1 Neon Medium ({slots}).",
            "action": "Route ops/bookkeeping coordinators (`chief_of_staff`, `hygiene`, `verifier`) to the `worker` tier via role-aware routing.",
        })

    # Text signals for recurring friction themes.
    sig = overall.get("_text_signals") or {}
    if sig.get("windows_ci_mentions", 0) > 0:
        recs.append({
            "priority": "P0",
            "category": "cross_os_ci",
            "finding": f"{sig['windows_ci_mentions']} record(s) mention Windows CI/BOM/symlink friction.",
            "action": "Keep UTF-8-sig decoding and NTFS junction/symlink tests enforced in cross-OS CI before tagging releases.",
        })
    if sig.get("packaging_mentions", 0) > 0:
        recs.append({
            "priority": "P2",
            "category": "packaging",
            "finding": f"{sig['packaging_mentions']} record(s) note wheel/sdist/pyproject.toml packaging warnings.",
            "action": "Bundle plugin data files in pyproject.toml/MANIFEST.in and promote release.yml warnings to hard assertions.",
        })

    # Cap to top 8, sorted by priority.
    prio_rank = {"P0": 0, "P1": 1, "P2": 2}
    recs.sort(key=lambda item: (prio_rank.get(item["priority"], 9), item["category"]))
    if not recs:
        recs.append({
            "priority": "P2",
            "category": "healthy",
            "finding": "All tracked telemetry fields are populated and no bottleneck threshold tripped.",
            "action": "Continue monitoring wave-over-wave deltas after the next RSI cycle.",
        })
    return recs[:8]


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    pos = (len(sorted_vals) - 1) * pct
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = pos - lo
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac, 2)


def _dominant_tier(tiers_observed: dict[str, int]) -> str:
    known = [(tier, count) for tier, count in tiers_observed.items() if tier in _TIER_COST_RANK and count > 0]
    if not known:
        return ""
    known.sort(key=lambda item: (-item[1], _TIER_COST_RANK[item[0]]))
    return known[0][0]


def _evaluate_role_tier(
    role_key: str,
    *,
    sample_size: int,
    terminal_count: int,
    success_rate: float | None,
    compactions_mean: float | None,
    handoff_count: int,
    steps_mean: float | None,
    cost_mean: float | None,
    tiers_observed: dict[str, int],
    min_samples: int,
    recorded_steps: int = 0,
    recorded_cost_or_tokens: int = 0,
) -> tuple[str | None, str]:
    if sample_size < min_samples:
        return None, f"insufficient samples ({sample_size}/{min_samples})"
    if terminal_count == 0 or success_rate is None:
        return None, f"no terminal outcomes recorded (0/{sample_size})"

    can_downgrade = (
        recorded_steps >= _SCORECARD_DOWNGRADE_MIN_TELEMETRY
        and recorded_cost_or_tokens >= _SCORECARD_DOWNGRADE_MIN_TELEMETRY
    )
    downgrade_gate_reason = (
        f"downgrade gated: recorded_steps={recorded_steps}/{_SCORECARD_DOWNGRADE_MIN_TELEMETRY}, "
        f"recorded_cost_or_tokens={recorded_cost_or_tokens}/{_SCORECARD_DOWNGRADE_MIN_TELEMETRY}"
    )

    dom_tier = _dominant_tier(tiers_observed)
    handoff_rate = handoff_count / sample_size if sample_size > 0 else 0.0
    high_friction = (
        (compactions_mean is not None and compactions_mean >= _SCORECARD_HIGH_COMPACTION_RATE)
        or handoff_rate >= _SCORECARD_HIGH_HANDOFF_RATE
    )
    comp_txt = f"{compactions_mean:.2f}" if compactions_mean is not None else "N/A"
    light_profile = (
        role_key in _LIGHTWEIGHT_ROLES
        or (
            steps_mean is not None
            and steps_mean <= _SCORECARD_LIGHT_STEPS_MAX
            and (cost_mean is None or cost_mean <= _SCORECARD_LIGHT_COST_MAX)
        )
    )

    if dom_tier in {"", "worker", "l3", "l3_subagent"}:
        label = dom_tier or "unspecified"
        if success_rate < _SCORECARD_LOW_SUCCESS:
            return (
                "l2",
                f"escalate {label}->l2: success_rate={success_rate:.2f} (<{_SCORECARD_LOW_SUCCESS:.2f}) across {terminal_count}/{sample_size} terminal runs",
            )
        if high_friction:
            return (
                "l2",
                f"escalate {label}->l2: high friction (compactions_mean={comp_txt}, handoff_rate={handoff_rate:.2f})",
            )
        if success_rate >= _SCORECARD_HIGH_SUCCESS:
            return (
                "worker",
                f"success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs on worker tier",
            )
        return (
            "worker",
            f"moderate success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs; retain worker tier",
        )

    if dom_tier == "l2":
        if success_rate < _SCORECARD_LOW_SUCCESS:
            return (
                "l1",
                f"escalate l2->l1: success_rate={success_rate:.2f} (<{_SCORECARD_LOW_SUCCESS:.2f}) across {terminal_count}/{sample_size} terminal runs",
            )
        if high_friction and role_key not in _LIGHTWEIGHT_ROLES:
            return (
                "l1",
                f"escalate l2->l1: high friction (compactions_mean={comp_txt}, handoff_rate={handoff_rate:.2f})",
            )
        if success_rate >= _SCORECARD_HIGH_SUCCESS and light_profile:
            if not can_downgrade:
                return "l2", f"retain l2 ({downgrade_gate_reason})"
            return (
                "worker",
                f"downgrade l2->worker: success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs with lightweight profile",
            )
        return (
            "l2",
            f"success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs on l2 tier",
        )

    if dom_tier == "l1":
        if success_rate >= _SCORECARD_HIGH_SUCCESS and role_key in _LIGHTWEIGHT_ROLES:
            if not can_downgrade:
                return "l1", f"retain l1 ({downgrade_gate_reason})"
            return (
                "worker",
                f"downgrade l1->worker: success_rate={success_rate:.2f} on lightweight role",
            )
        if success_rate >= _SCORECARD_HIGH_SUCCESS and role_key != "coordinator":
            if not can_downgrade:
                return "l1", f"retain l1 ({downgrade_gate_reason})"
            if steps_mean is not None and steps_mean <= _SCORECARD_LIGHT_STEPS_MAX and (
                cost_mean is None or cost_mean <= _SCORECARD_LIGHT_COST_MAX
            ):
                return (
                    "worker",
                    f"downgrade l1->worker: success_rate={success_rate:.2f} with low steps/cost",
                )
            return (
                "l2",
                f"downgrade l1->l2: success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs",
            )
        return (
            "l1",
            f"success_rate={success_rate:.2f} across {terminal_count}/{sample_size} terminal runs on l1 tier",
        )

    if dom_tier == "l0":
        return None, "observed on L0 tier only; excluded from child role_overrides"

    return None, f"unmapped dominant tier {dom_tier!r}"


def build_role_scorecards(
    records: list[dict[str, Any]],
    *,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
) -> dict[str, dict[str, Any]]:
    """Aggregate empirical per-role scorecards with strict null-vs-0 semantics."""
    if min_samples < 1:
        raise ValueError(f"min_samples must be >= 1, got {min_samples!r}")

    grouped: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        role_key = _norm_role(rec.get("composable_role")) or _norm_role(rec.get("role")) or "unspecified"
        grouped.setdefault(role_key, []).append(rec)

    scorecards: dict[str, dict[str, Any]] = {}
    for role_key in sorted(grouped):
        recs = grouped[role_key]
        sample_size = len(recs)
        completed_count = 0
        failed_or_blocked_count = 0
        handoff_count = 0
        durations: list[float] = []
        steps_vals: list[float] = []
        comp_vals: list[float] = []
        cost_vals: list[float] = []
        token_vals: list[float] = []
        recorded_cost_or_tokens = 0
        models_observed: dict[str, int] = {}
        tiers_observed: dict[str, int] = {}

        for rec in recs:
            status = str(rec.get("status") or "").strip().lower()
            has_handoff = bool(rec.get("has_handoff")) or status == "handed_off"
            if has_handoff:
                handoff_count += 1
            if status in _COMPLETED_STATUSES:
                completed_count += 1
            elif status in _FAILED_OR_BLOCKED_STATUSES:
                failed_or_blocked_count += 1

            start_dt, _ = _record_start(rec)
            end_dt, _ = _record_end(rec)
            if start_dt is not None and end_dt is not None and end_dt >= start_dt:
                durations.append((end_dt - start_dt).total_seconds())
            elif _is_finite_nonneg_number(rec.get("duration_seconds")):
                durations.append(float(rec["duration_seconds"]))

            if _is_finite_nonneg_number(rec.get("steps")):
                steps_vals.append(float(rec["steps"]))
            if _is_finite_nonneg_number(rec.get("compactions")):
                comp_vals.append(float(rec["compactions"]))
            has_cost = _is_finite_nonneg_number(rec.get("cost_usd"))
            has_tokens = _is_finite_nonneg_number(rec.get("tokens"))
            if has_cost:
                cost_vals.append(float(rec["cost_usd"]))
            if has_tokens:
                token_vals.append(float(rec["tokens"]))
            if has_cost or has_tokens:
                recorded_cost_or_tokens += 1

            model = str(rec.get("model") or "").strip()
            if model:
                models_observed[model] = models_observed.get(model, 0) + 1
                tier = _classify_model_tier(model, level=str(rec.get("level") or ""))
                tiers_observed[tier] = tiers_observed.get(tier, 0) + 1

        terminal_count = completed_count + failed_or_blocked_count
        success_rate = round(completed_count / terminal_count, 4) if terminal_count > 0 else None

        durations_sorted = sorted(durations)
        dur_block = {
            "recorded": len(durations_sorted),
            "mean": round(statistics.fmean(durations_sorted), 2) if durations_sorted else None,
            "median": round(statistics.median(durations_sorted), 2) if durations_sorted else None,
            "p90": _percentile(durations_sorted, 0.90),
        }

        if steps_vals:
            s_raw = sum(steps_vals)
            steps_total: int | float | None = int(s_raw) if float(s_raw).is_integer() else round(s_raw, 2)
            steps_mean: float | None = round(statistics.fmean(steps_vals), 2)
        else:
            steps_total = None
            steps_mean = None

        comp_mean = round(statistics.fmean(comp_vals), 2) if comp_vals else None

        if cost_vals:
            cost_total: float | None = round(sum(cost_vals), 6)
            cost_mean: float | None = round(statistics.fmean(cost_vals), 6)
        else:
            cost_total = None
            cost_mean = None

        if token_vals:
            t_raw = sum(token_vals)
            tokens_total: int | float | None = int(t_raw) if float(t_raw).is_integer() else round(t_raw, 2)
            tokens_mean: float | None = round(statistics.fmean(token_vals), 2)
        else:
            tokens_total = None
            tokens_mean = None

        if sample_size == 0:
            confidence = "none"
        elif sample_size < min_samples:
            confidence = "low"
        elif sample_size < 10:
            confidence = "medium"
        else:
            confidence = "high"

        rec_tier, rec_reason = _evaluate_role_tier(
            role_key,
            sample_size=sample_size,
            terminal_count=terminal_count,
            success_rate=success_rate,
            compactions_mean=comp_mean,
            handoff_count=handoff_count,
            steps_mean=steps_mean,
            cost_mean=cost_mean,
            tiers_observed=tiers_observed,
            min_samples=min_samples,
            recorded_steps=len(steps_vals),
            recorded_cost_or_tokens=recorded_cost_or_tokens,
        )

        scorecards[role_key] = {
            "role": role_key,
            "sample_size": sample_size,
            "terminal_count": terminal_count,
            "completed_count": completed_count,
            "failed_or_blocked_count": failed_or_blocked_count,
            "handoff_count": handoff_count,
            "recorded_steps": len(steps_vals),
            "recorded_cost_or_tokens": recorded_cost_or_tokens,
            "success_rate": success_rate,
            "duration_seconds": dur_block,
            "steps": {"recorded": len(steps_vals), "mean": steps_mean, "total": steps_total},
            "compactions": {"recorded": len(comp_vals), "mean": comp_mean},
            "cost_usd": {"recorded": len(cost_vals), "total": cost_total, "mean": cost_mean},
            "tokens": {"recorded": len(token_vals), "total": tokens_total, "mean": tokens_mean},
            "models_observed": dict(sorted(models_observed.items())),
            "tiers_observed": dict(sorted(tiers_observed.items())),
            "confidence": confidence,
            "recommended_tier": rec_tier,
            "recommended_reason": rec_reason,
        }

    return scorecards


def recommend_role_overrides(
    scorecards: dict[str, dict[str, Any]],
    *,
    min_samples: int = _DEFAULT_MIN_SAMPLES,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive banned-model-safe `models.role_overrides` recommendations from scorecards."""
    if min_samples < 1:
        raise ValueError(f"min_samples must be >= 1, got {min_samples!r}")

    config_loader = _load_config_loader()
    default_cfg: dict[str, Any] | None = None
    if config_loader is not None:
        default_cfg = config_loader.load_config(Path.cwd())
    loaded_cfg = cfg if cfg is not None else default_cfg

    def _resolve_candidate(cand: str) -> str:
        low = cand.strip().lower()
        if config_loader is None:
            return cand.strip()
        if low in {"l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"}:
            return config_loader.resolve_model(low, cfg=loaded_cfg)
        return config_loader.resolve_model_alias(cand.strip(), loaded_cfg)

    def _is_banned_candidate(cand: str, resolved: str) -> bool:
        if cand.strip().lower() == "l0":
            return True
        if config_loader is None:
            return False
        for target in (cand, resolved):
            banned, _ = config_loader.is_model_banned(target, allow_l0=False, cfg=loaded_cfg)
            if banned:
                return True
            if cfg is not None and not isinstance(cfg.get("banned_models"), dict) and default_cfg is not None:
                banned_def, _ = config_loader.is_model_banned(target, allow_l0=False, cfg=default_cfg)
                if banned_def:
                    return True
        return False

    role_overrides: dict[str, str] = {}
    skipped_low_confidence: list[str] = []

    for role_key in sorted(scorecards):
        card = scorecards[role_key]
        if not isinstance(card, dict):
            skipped_low_confidence.append(role_key)
            continue
        sample_size = int(card.get("sample_size") or 0)
        if sample_size < min_samples:
            skipped_low_confidence.append(role_key)
            continue

        cand = str(card.get("recommended_tier") or "").strip()
        if not cand:
            terminal_count = int(card.get("terminal_count") or 0)
            sr = card.get("success_rate")
            comp_mean = (card.get("compactions") or {}).get("mean") if isinstance(card.get("compactions"), dict) else None
            steps_block = card.get("steps") if isinstance(card.get("steps"), dict) else {}
            cost_block = card.get("cost_usd") if isinstance(card.get("cost_usd"), dict) else {}
            tok_block = card.get("tokens") if isinstance(card.get("tokens"), dict) else {}
            steps_mean = steps_block.get("mean")
            cost_mean = cost_block.get("mean")
            rec_steps = int(card.get("recorded_steps") if _is_finite_nonneg_number(card.get("recorded_steps")) else (steps_block.get("recorded") or 0))
            rec_cost_or_tok = int(
                card.get("recorded_cost_or_tokens")
                if _is_finite_nonneg_number(card.get("recorded_cost_or_tokens"))
                else max(int(cost_block.get("recorded") or 0), int(tok_block.get("recorded") or 0))
            )
            tiers_obs = card.get("tiers_observed") if isinstance(card.get("tiers_observed"), dict) else {}
            evaluated, _ = _evaluate_role_tier(
                role_key,
                sample_size=sample_size,
                terminal_count=terminal_count,
                success_rate=float(sr) if _is_finite_nonneg_number(sr) else None,
                compactions_mean=float(comp_mean) if _is_finite_nonneg_number(comp_mean) else None,
                handoff_count=int(card.get("handoff_count") or 0),
                steps_mean=float(steps_mean) if _is_finite_nonneg_number(steps_mean) else None,
                cost_mean=float(cost_mean) if _is_finite_nonneg_number(cost_mean) else None,
                tiers_observed=tiers_obs,
                min_samples=min_samples,
                recorded_steps=rec_steps,
                recorded_cost_or_tokens=rec_cost_or_tok,
            )
            cand = evaluated or ""
        if not cand:
            continue

        resolved = _resolve_candidate(cand)
        if _is_banned_candidate(cand, resolved):
            continue
        role_overrides[role_key] = cand

    return {
        "min_samples": min_samples,
        "role_overrides": role_overrides,
        "skipped_low_confidence": skipped_low_confidence,
    }
