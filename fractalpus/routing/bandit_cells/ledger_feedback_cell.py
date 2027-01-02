"""Leaf cell for calibrating and replaying verified routing ledger feedback.

Depends only on stdlib + ``bandit_cells.ledger`` + ``bandit_cells.models`` to
avoid circular imports under cold/re-entrant module loading.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.routing.bandit_cells.complexity_bucket_leaf import (
    normalize_complexity_bucket,
)
from fractalpus.routing.bandit_cells.ledger import (
    _is_verified_outcome_row,
    _parse_strict_outcome_bool,
    _safe_float,
)
from fractalpus.routing.bandit_cells.models import (
    BANDIT_GEARS,
    BanditObservation,
)

__all__ = [
    "calibrate_outcome_reward",
    "extract_verified_feedback_rows",
    "replay_routing_ledger_feedback",
]


def _extract_bool_flag(
    row: Mapping[str, Any],
    meta: Mapping[str, Any],
    keys: tuple[str, ...],
) -> bool:
    for key in keys:
        for src in (row, meta):
            val = src.get(key)
            if isinstance(val, bool) and val:
                return True
            if isinstance(val, str) and _parse_strict_outcome_bool(val) is True:
                return True
    return False


def _extract_int_count(
    row: Mapping[str, Any],
    meta: Mapping[str, Any],
    keys: tuple[str, ...],
) -> int:
    for key in keys:
        for src in (row, meta):
            val = src.get(key)
            if val is None or isinstance(val, bool):
                continue
            try:
                parsed = int(val)
            except (TypeError, ValueError):
                continue
            if parsed > 0:
                return parsed
    return 0


def calibrate_outcome_reward(row: Mapping[str, Any]) -> tuple[float | None, bool, str]:
    """Calibrate a routing ledger row into ``(reward, verified, reason)``.

    Never returns ``1.0`` for unverified, in-flight, retirement-only, or
    decision-only rows. Penalizes stalled, sniper-rescued, CI-bounced, and
    rolled-back outcomes with ``0.0``.
    """
    if not isinstance(row, Mapping) or not _is_verified_outcome_row(row):
        return (None, False, "unverified_or_inflight")

    raw_meta = row.get("metadata")
    meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}

    if _extract_bool_flag(row, meta, ("stalled", "lane_stalled", "timed_out")):
        return (0.0, True, "stalled")

    if _extract_bool_flag(row, meta, ("sniper_rescued", "sniper_fix", "required_sniper")):
        return (0.0, True, "sniper_rescued")
    if _extract_int_count(row, meta, ("sniper_interventions", "sniper_fixes", "sniper_rescues")) >= 1:
        return (0.0, True, "sniper_rescued")

    if _extract_int_count(row, meta, ("ci_bounces", "ci_retries", "ci_failures")) >= 1:
        return (0.0, True, "ci_bounce")

    if _extract_bool_flag(row, meta, ("rolled_back", "rework_reopen")):
        return (0.0, True, "rolled_back")

    explicit_pass_at_1 = _parse_strict_outcome_bool(row.get("pass_at_1"))
    for key in ("pass_at_1", "verified_pass", "first_pass_merge", "passed", "outcome"):
        if key not in row or row[key] is None:
            continue
        parsed = _parse_strict_outcome_bool(row[key])
        if parsed is None:
            continue
        if parsed is False:
            return (0.0, True, "failed")
        if key == "passed" and explicit_pass_at_1 is False:
            return (0.0, True, "not_first_pass")
        return (1.0, True, "first_pass_green_merge")

    verdict = str(row.get("verifier_verdict") or "").strip().upper()
    if verdict == "FAIL":
        return (0.0, True, "verifier_fail")
    if verdict == "PASS" and row.get("verified_non_pr_outcome") is True:
        return (1.0, True, "first_pass_green_merge")

    return (None, False, "missing_outcome")


_TIER_TO_DEFAULT_GEAR: dict[str, str] = {
    "eco": "eco",
    "cruise": "cruise",
    "high": "high",
    "overdrive": "overdrive",
    "l0": "overdrive",
    "peer_sniper": "overdrive",
    "l1": "high",
    "l2": "cruise",
    "l3": "cruise",
    "l3_subagent": "cruise",
    "worker": "cruise",
    "subagent": "cruise",
}


def _extract_gear(row: Mapping[str, Any]) -> str:
    for key in ("active_gear", "selected_gear", "gear"):
        raw = str(row.get(key) or "").strip().lower()
        if raw in BANDIT_GEARS:
            return raw
    for key in ("model_tier", "tier"):
        raw = str(row.get(key) or "").strip().lower()
        if raw in BANDIT_GEARS:
            return raw
        mapped = _TIER_TO_DEFAULT_GEAR.get(raw)
        if mapped:
            return mapped
    return "cruise"


def _extract_model(row: Mapping[str, Any], meta: Mapping[str, Any]) -> str:
    for src in (row, meta):
        for key in ("model", "selected_model"):
            val = str(src.get(key) or "").strip()
            if val:
                return val
    return ""


def _extract_latency_s(row: Mapping[str, Any]) -> float:
    for key in ("latency_s", "duration_s"):
        val = _safe_float(row.get(key))
        if val is not None:
            return val
    ms = _safe_float(row.get("latency_ms"))
    if ms is not None:
        return ms / 1000.0
    return 0.0


def _extract_cost_usd(row: Mapping[str, Any]) -> float:
    for key in ("token_cost_usd", "actual_usd", "cost_usd"):
        val = _safe_float(row.get(key))
        if val is not None:
            return val
    return 0.0


def extract_verified_feedback_rows(ledger_path: Path | str) -> dict[str, Any]:
    """Read a JSONL routing ledger safely and return calibrated verified rows."""
    target = Path(ledger_path)
    total_lines = 0
    valid_lines = 0
    invalid_lines_skipped = 0
    verified_samples = 0
    unverified_skipped = 0
    positive_rewards = 0
    negative_rewards = 0
    normalized_rows: list[dict[str, Any]] = []

    if target.is_file():
        text = target.read_text(encoding="utf-8-sig", errors="replace")
        for raw_line in text.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            total_lines += 1
            try:
                obj = json.loads(stripped)
            except ValueError:
                invalid_lines_skipped += 1
                continue
            if not isinstance(obj, dict):
                invalid_lines_skipped += 1
                continue
            valid_lines += 1
            reward, verified, reason = calibrate_outcome_reward(obj)
            if not verified or reward is None:
                unverified_skipped += 1
                continue
            verified_samples += 1
            passed = reward >= 1.0
            if passed:
                positive_rewards += 1
            else:
                negative_rewards += 1
            raw_meta = obj.get("metadata")
            meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
            resolved_gear = _extract_gear(obj)
            normalized_rows.append(
                {
                    "gear": resolved_gear,
                    "active_gear": resolved_gear,
                    "model": _extract_model(obj, meta),
                    "outcome_verified": True,
                    "timestamp_utc": str(obj.get("timestamp_utc") or "").strip(),
                    "level": str(obj.get("level") or meta.get("level") or "L2").strip() or "L2",
                    "role": str(obj.get("role") or "builder").strip() or "builder",
                    "complexity_bucket": normalize_complexity_bucket(
                        obj.get("complexity_bucket") or meta.get("complexity_bucket") or "medium"
                    ),
                    "repo_stack": str(obj.get("repo_stack") or meta.get("repo_stack") or "unknown").strip() or "unknown",
                    "pass_at_1": passed,
                    "reward": float(reward),
                    "reason": reason,
                    "cost_usd": _extract_cost_usd(obj),
                    "latency_s": _extract_latency_s(obj),
                    "conversation_id": str(obj.get("conversation_id") or "").strip() or None,
                    "source": str(obj.get("source") or "routing_ledger").strip() or "routing_ledger",
                    "pr_number": obj.get("pr_number") if isinstance(obj.get("pr_number"), int) else None,
                    "ci_bounces": _extract_int_count(obj, meta, ("ci_bounces", "ci_retries", "ci_failures")),
                    "sniper_rescued": (
                        _extract_bool_flag(obj, meta, ("sniper_rescued", "sniper_fix", "required_sniper"))
                        or _extract_int_count(obj, meta, ("sniper_interventions", "sniper_fixes", "sniper_rescues")) >= 1
                    ),
                    "stalled": _extract_bool_flag(obj, meta, ("stalled", "lane_stalled", "timed_out")),
                    "raw": obj,
                }
            )

    return {
        "ledger_path": str(target),
        "total_lines": total_lines,
        "valid_lines": valid_lines,
        "invalid_lines_skipped": invalid_lines_skipped,
        "verified_samples": verified_samples,
        "unverified_skipped": unverified_skipped,
        "positive_rewards": positive_rewards,
        "negative_rewards": negative_rewards,
        "rows": normalized_rows,
    }


def replay_routing_ledger_feedback(
    ledger_path: Path | str,
    *,
    bandit: Any = None,
    calibrator: Any = None,
) -> dict[str, Any]:
    """Replay verified routing ledger outcomes into a bandit and/or calibrator."""
    extracted = extract_verified_feedback_rows(ledger_path)
    rows: list[dict[str, Any]] = extracted["rows"]

    bandit_ingested = 0
    calibrator_ingested = 0
    bandit_calibrator = getattr(bandit, "calibrator", None) if bandit is not None else None
    should_record_calibrator = calibrator is not None and calibrator is not bandit_calibrator

    if bandit is not None and hasattr(bandit, "invalid_lines_skipped"):
        bandit.invalid_lines_skipped = int(getattr(bandit, "invalid_lines_skipped", 0)) + extracted["invalid_lines_skipped"]

    arm_stats: dict[str, dict[str, Any]] = {}
    for row in rows:
        gear = row["gear"]
        stats = arm_stats.setdefault(gear, {"n": 0.0, "reward_sum": 0.0, "model": ""})
        stats["n"] += 1.0
        stats["reward_sum"] += row["reward"]
        if not stats["model"] and row.get("model"):
            stats["model"] = str(row["model"])

        if bandit is not None:
            obs = BanditObservation(
                gear=gear,
                level=row["level"],
                role=row["role"],
                complexity_bucket=row["complexity_bucket"],
                repo_stack=row["repo_stack"],
                pass_at_1=row["pass_at_1"],
                cost_usd=row["cost_usd"],
                latency_s=row["latency_s"],
                source=row["source"],
                conversation_id=row["conversation_id"],
            )
            bandit.observe(obs)
            if hasattr(bandit, "verified_samples"):
                bandit.verified_samples = int(getattr(bandit, "verified_samples", 0)) + 1
            if hasattr(bandit, "routing_ledger_samples"):
                bandit.routing_ledger_samples = int(getattr(bandit, "routing_ledger_samples", 0)) + 1
            bandit_ingested += 1
            if bandit_calibrator is not None and calibrator is bandit_calibrator:
                calibrator_ingested += 1

        if should_record_calibrator:
            from fractalpus.routing.thompson_reward_calibrator import (
                MergeOutcomeTelemetry,
            )

            calibrator.record(
                MergeOutcomeTelemetry(
                    arm=gear,
                    passed=row["pass_at_1"],
                    latency_s=row["latency_s"],
                    cost_usd=row["cost_usd"],
                    merged=row["pass_at_1"],
                    pr_number=row["pr_number"],
                    outcome_verified=True,
                    pass_at_1=row["pass_at_1"],
                    ci_bounces=row["ci_bounces"],
                    sniper_rescued=row["sniper_rescued"],
                    stalled=row["stalled"],
                )
            )
            calibrator_ingested += 1

    verified_samples = extracted["verified_samples"]
    mean_reward = (
        extracted["positive_rewards"] / verified_samples
        if verified_samples > 0
        else 0.0
    )

    arm_posteriors: dict[str, dict[str, Any]] = {}
    for gear, stats in sorted(arm_stats.items()):
        empirical_mean = stats["reward_sum"] / stats["n"] if stats["n"] > 0 else 0.0
        alpha = 1.0 + stats["reward_sum"]
        beta = 1.0 + (stats["n"] - stats["reward_sum"])
        observations = int(stats["n"])
        if bandit_calibrator is not None:
            snap = bandit_calibrator.posterior(gear)
            alpha = snap.alpha
            beta = snap.beta
            observations = snap.observations
        elif calibrator is not None:
            snap = calibrator.posterior(gear)
            alpha = snap.alpha
            beta = snap.beta
            observations = snap.observations
        denom = alpha + beta
        arm_posteriors[gear] = {
            "observations": observations,
            "alpha": round(alpha, 6),
            "beta": round(beta, 6),
            "posterior_mean": round(alpha / denom if denom > 0.0 else 0.5, 6),
            "empirical_mean_reward": round(empirical_mean, 6),
            "model": str(stats.get("model") or ""),
        }

    return {
        "ledger_path": extracted["ledger_path"],
        "total_lines": extracted["total_lines"],
        "valid_lines": extracted["valid_lines"],
        "invalid_lines_skipped": extracted["invalid_lines_skipped"],
        "verified_samples": verified_samples,
        "unverified_skipped": extracted["unverified_skipped"],
        "positive_rewards": extracted["positive_rewards"],
        "negative_rewards": extracted["negative_rewards"],
        "mean_reward": round(mean_reward, 6),
        "bandit_ingested": bandit_ingested,
        "calibrator_ingested": calibrator_ingested,
        "arm_posteriors": arm_posteriors,
    }
