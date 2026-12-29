"""Row parsing and gear-resolution helpers for ThompsonIOMixin."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fractalpus.routing.bandit_cells.ledger import (
    _clamp_unit_float,
    _resolve_verified_pass_at_1,
    _safe_float,
    measured_cost,
)
from fractalpus.routing.bandit_cells.models import (
    _COMPLEXITY_MAP,
    BanditObservation,
    normalize_complexity_bucket,
)


def _resolve_row_gear(
    raw_gear: str,
    conv_id: str,
    latest_gear_by_conv: dict[str, str],
    latest_obs_by_conv: dict[str, BanditObservation | None],
    default_gears: Sequence[str],
) -> str | None:
    """Resolve and validate a row's gear, recording retractions on unknown gears."""
    gear = str(raw_gear or "").strip().lower()
    if gear in default_gears and conv_id:
        latest_gear_by_conv[conv_id] = gear
    elif (gear == "unknown" or gear not in default_gears) and conv_id:
        gear = latest_gear_by_conv.get(conv_id, "")
    if gear == "unknown" or gear not in default_gears:
        if conv_id:
            latest_obs_by_conv[conv_id] = None
        return None
    return gear


def parse_routing_ledger_obs(
    row: Mapping[str, Any],
    *,
    gear: str,
    pass_at_1: bool,
    conv_id_raw: str,
    prev_obs: BanditObservation | None,
    budget_actuals: Mapping[str, float] | None,
) -> BanditObservation:
    """Build a ``BanditObservation`` from a validated ``routing_ledger.jsonl`` row."""
    input_features = (
        row.get("input_features")
        if isinstance(row.get("input_features"), Mapping)
        else {}
    )
    selected = row.get("selected") if isinstance(row.get("selected"), Mapping) else {}
    res_id = row.get("budget_reservation_id")
    cost_usd: float | None = None
    if budget_actuals and res_id is not None and str(res_id) in budget_actuals:
        cost_usd = _safe_float(budget_actuals.get(str(res_id)))
    if cost_usd is None:
        cost_usd = measured_cost(row, prev_obs)

    latency_s: float | None = None
    for lat_key in ("latency_s", "wall_seconds"):
        if row.get(lat_key) is not None:
            latency_s = _safe_float(row.get(lat_key))
            if latency_s is not None:
                break
    if latency_s is None and row.get("latency_ms") is not None:
        lat_ms = _safe_float(row.get("latency_ms"))
        if lat_ms is not None:
            latency_s = lat_ms / 1000.0

    return BanditObservation(
        gear=gear,
        level=str(row.get("level") or input_features.get("level") or selected.get("level") or "worker"),
        role=str(row.get("role") or row.get("role_id") or input_features.get("role") or selected.get("role") or "worker"),
        complexity_bucket=normalize_complexity_bucket(
            row.get("complexity_bucket") or row.get("risk_tier") or gear
        ),
        repo_stack=str(row.get("repo_stack") or "unknown"),
        pass_at_1=pass_at_1,
        cost_usd=cost_usd,
        latency_s=latency_s,
        epistemic_uncertainty=_clamp_unit_float(row.get("epistemic_uncertainty")),
        source=str(row.get("schema_version") or "routing_ledger"),
        conversation_id=conv_id_raw or None,
        budget_reservation_id=str(res_id) if res_id is not None else None,
    )


def parse_tier_outcome_obs(
    row: Mapping[str, Any],
    *,
    gear: str,
    conv_id: str,
    prev_obs: BanditObservation | None,
    budget_actuals: Mapping[str, float],
) -> BanditObservation | None:
    """Build a ``BanditObservation`` from a validated ``tier_outcomes.jsonl`` row."""
    pass_at_1 = _resolve_verified_pass_at_1(
        row,
        fallback_keys=("verified_pass", "merged", "first_pass_ci"),
    )
    if pass_at_1 is None:
        return None
    res_id = row.get("budget_reservation_id")
    cost_usd = (
        budget_actuals.get(str(res_id))
        if res_id and str(res_id) in budget_actuals
        else measured_cost(row, prev_obs)
    )
    if cost_usd is None:
        cost_usd = _safe_float(row.get("cost_per_merged_pr_usd"))
    raw_bucket = row.get("complexity_bucket")
    if not raw_bucket:
        raw_risk = str(row.get("risk_tier") or "").strip().lower()
        raw_bucket = raw_risk if raw_risk in _COMPLEXITY_MAP else gear
    return BanditObservation(
        gear=gear,
        level=str(row.get("level") or "worker"),
        role=str(row.get("role") or "worker"),
        complexity_bucket=normalize_complexity_bucket(raw_bucket),
        repo_stack=str(row.get("repo_stack") or "unknown"),
        pass_at_1=bool(pass_at_1),
        cost_usd=cost_usd,
        latency_s=_safe_float(row.get("wall_seconds") or row.get("latency_s")),
        source="tier_outcomes",
        conversation_id=conv_id or None,
        budget_reservation_id=str(res_id) if res_id else None,
    )
