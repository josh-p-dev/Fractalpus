"""Outcome fitness metrics and niche divergence scoring cell."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fractalpus.specialization import SquadBlueprintV1
from fractalpus.specialization._helpers import normalize_task_family
from fractalpus.specialization.calibration import wilson_ci_95
from fractalpus.squads.speciation_cells.models_cell import (
    GENERIC_SLOT_SUFFIXES,
    SquadFitnessMetrics,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    as_float as _as_float,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    as_str_tuple as _as_str_tuple,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    canon_token as _canon_token,
)


def outcome_matches_squad(outcome: Mapping[str, Any], squad: SquadBlueprintV1) -> bool:
    """Return True if an outcome event belongs to ``squad``.

    Matches by ``squad_id``, ``role_id``, ``overlay_ids`` / ``overlay_id``,
    ``semantic_task_family``, ``task_family``, and non-generic ``slot_suffix``.
    """
    sid = squad.squad_id.strip().lower()
    sid_canon = _canon_token(sid)
    role_id = str(outcome.get("role_id") or "").strip().lower()
    role_canon = _canon_token(role_id)
    out_squad_id = str(outcome.get("squad_id") or "").strip().lower()
    out_squad_canon = _canon_token(out_squad_id)
    if sid and (
        out_squad_id == sid
        or out_squad_canon == sid_canon
        or role_id == sid
        or role_canon == sid_canon
    ):
        return True
    if sid and (role_id.startswith(f"{sid}:") or role_canon.startswith(f"{sid_canon}:")):
        return True

    squad_overlays = {m.overlay_id.strip().lower() for m in squad.members if m.overlay_id}
    out_overlays = {o.strip().lower() for o in _as_str_tuple(outcome.get("overlay_ids"))}
    single_ov = str(outcome.get("overlay_id") or "").strip().lower()
    if single_ov:
        out_overlays.add(single_ov)
    if squad_overlays and out_overlays and (squad_overlays & out_overlays):
        return True

    out_slot = str(outcome.get("slot_suffix") or outcome.get("slot") or "").strip().lower()
    if out_slot:
        out_slot_canon = _canon_token(out_slot)
        for member in squad.members:
            mslot = member.slot_suffix.strip().lower()
            if not mslot:
                continue
            mslot_canon = _canon_token(mslot)
            if out_slot_canon == f"{sid_canon}:{mslot_canon}" or (
                mslot_canon not in GENERIC_SLOT_SUFFIXES and out_slot_canon == mslot_canon
            ):
                return True

    squad_families = {f.strip().lower() for f in squad.task_families if f}
    squad_families_canon = {_canon_token(f) for f in squad_families}
    for fam_key in ("semantic_task_family", "task_family"):
        out_family = str(outcome.get(fam_key) or "").strip().lower()
        if not out_family or out_family == "general":
            continue
        if out_family in squad_families or _canon_token(out_family) in squad_families_canon:
            return True
    return False


def evaluate_squad_fitness_impl(
    squad: SquadBlueprintV1,
    outcomes: Sequence[Mapping[str, Any]],
    *,
    solo_baseline_pass_rate: float = 0.5,
    min_evidence: int = 3,
    min_wilson_promote: float = 0.55,
    emit_effect: Callable[..., Any] | None = None,
) -> SquadFitnessMetrics:
    """Evaluate squad pass rate, Wilson CI, synergy lift, and promotion/prune eligibility."""
    if isinstance(solo_baseline_pass_rate, bool):
        raise TypeError(
            "solo_baseline_pass_rate must be a real number, not bool: "
            f"{solo_baseline_pass_rate!r}"
        )
    baseline_val = float(solo_baseline_pass_rate)
    if not math.isfinite(baseline_val) or not (0.0 <= baseline_val <= 1.0):
        raise ValueError(
            f"solo_baseline_pass_rate must be finite in [0.0, 1.0], got {solo_baseline_pass_rate!r}"
        )
    if isinstance(min_evidence, bool) or int(min_evidence) < 0:
        raise ValueError(f"min_evidence must be a non-negative int, got {min_evidence!r}")
    if isinstance(min_wilson_promote, bool):
        raise TypeError(
            f"min_wilson_promote must be a real number, not bool: {min_wilson_promote!r}"
        )
    wilson_min = float(min_wilson_promote)
    if not math.isfinite(wilson_min) or not (0.0 <= wilson_min <= 1.0):
        raise ValueError(
            f"min_wilson_promote must be finite in [0.0, 1.0], got {min_wilson_promote!r}"
        )

    matched: list[Mapping[str, Any]] = []
    solo: list[Mapping[str, Any]] = []
    for row in outcomes:
        if outcome_matches_squad(row, squad):
            matched.append(row)
        else:
            solo.append(row)

    n_attempts = len(matched)
    n_verified = sum(1 for r in matched if bool(r.get("verified_pass")))
    pass_rate = (n_verified / n_attempts) if n_attempts > 0 else 0.0
    ci_low, ci_high = wilson_ci_95(n_verified, n_attempts)

    if solo:
        solo_n = len(solo)
        solo_ok = sum(1 for r in solo if bool(r.get("verified_pass")))
        eff_baseline = solo_ok / solo_n
        solo_ci_low, _ = wilson_ci_95(solo_ok, solo_n)
    else:
        eff_baseline = max(0.0, min(1.0, float(solo_baseline_pass_rate)))
        if n_attempts > 0:
            solo_ci_low, _ = wilson_ci_95(round(eff_baseline * n_attempts), n_attempts)
        else:
            solo_ci_low = eff_baseline

    synergy_lift = (pass_rate - eff_baseline) if n_attempts > 0 else 0.0
    mean_cost = (
        sum(_as_float(r.get("token_cost_usd", 0.0), 0.0) for r in matched) / n_attempts
        if n_attempts > 0
        else 0.0
    )
    mean_latency = (
        sum(_as_float(r.get("latency_sec", 0.0), 0.0) for r in matched) / n_attempts
        if n_attempts > 0
        else 0.0
    )

    promote_eligible = (
        n_attempts >= min_evidence
        and ci_low >= min_wilson_promote
        and pass_rate >= eff_baseline
    )
    prune_eligible = n_attempts >= min_evidence and (
        ci_high < eff_baseline or pass_rate < eff_baseline
    )

    metrics = SquadFitnessMetrics(
        squad_id=squad.squad_id,
        n_attempts=n_attempts,
        n_verified=n_verified,
        pass_rate=round(pass_rate, 6),
        wilson_ci_low=round(ci_low, 6),
        wilson_ci_high=round(ci_high, 6),
        solo_baseline_pass_rate=round(eff_baseline, 6),
        solo_baseline_wilson_low=round(solo_ci_low, 6),
        synergy_lift=round(synergy_lift, 6),
        mean_cost_usd=round(mean_cost, 6),
        mean_latency_sec=round(mean_latency, 6),
        promote_eligible=promote_eligible,
        prune_eligible=prune_eligible,
    )
    if emit_effect is not None:
        emit_effect(
            action="evaluate_squad_fitness",
            consumer_id="squads.fitness_consumer",
            activation_mechanism="fractalpus.squads.speciation_engine:SpeciationEngine.evaluate_squad_fitness",
            before=f"unevaluated:{squad.squad_id}",
            after=f"evaluated:{squad.squad_id}:promote={promote_eligible}:prune={prune_eligible}",
            receipt_id=f"fitness:{squad.squad_id}:{n_attempts}",
            effective=True,
            detail={
                "squad_id": squad.squad_id,
                "n_attempts": n_attempts,
                "promote_eligible": promote_eligible,
                "prune_eligible": prune_eligible,
            },
        )
    return metrics


def compute_divergence_split_groups(
    squad: SquadBlueprintV1,
    outcomes: Sequence[Mapping[str, Any]],
    *,
    min_branch_evidence: int = 2,
    divergence_threshold: float = 0.25,
) -> tuple[list[str], float]:
    """Identify sorted task families that diverge enough to justify splitting ``squad``."""
    if isinstance(min_branch_evidence, bool) or int(min_branch_evidence) < 1:
        raise ValueError(
            f"min_branch_evidence must be an int >= 1, got {min_branch_evidence!r}"
        )
    if isinstance(divergence_threshold, bool):
        raise TypeError(
            f"divergence_threshold must be a real number, not bool: {divergence_threshold!r}"
        )
    div_val = float(divergence_threshold)
    if not math.isfinite(div_val) or not (0.0 <= div_val <= 1.0):
        raise ValueError(
            f"divergence_threshold must be finite in [0.0, 1.0], got {divergence_threshold!r}"
        )

    matched = [r for r in outcomes if outcome_matches_squad(r, squad)]
    by_family: dict[str, list[Mapping[str, Any]]] = {}
    for row in matched:
        fam = normalize_task_family(row.get("task_family"), default="general")
        by_family.setdefault(fam, []).append(row)

    qualified = {
        fam: rows for fam, rows in by_family.items() if len(rows) >= min_branch_evidence
    }
    if len(qualified) < 2:
        return ([], 0.0)

    rates = {
        fam: sum(1 for r in rows if bool(r.get("verified_pass"))) / len(rows)
        for fam, rows in qualified.items()
    }
    spread = max(rates.values()) - min(rates.values())
    if spread < divergence_threshold:
        return ([], spread)
    return (sorted(qualified), spread)
