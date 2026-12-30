"""BAI racing and PersonaLLM dyad selection mixin for ContextualThompsonBandit."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.specialization.bai_racing import (
    DEFAULT_BAI_ALPHA,
    DEFAULT_BAI_RHO,
    NormalMixtureBAIRacer,
    parse_bai_arm_key,
)
from fractalpus.specialization.personas import (
    MAKINO_SAKAI_A2_ORION,
    RLHF_AGREEABLE_BASELINE,
    BigFiveVector,
    compile_persona_prompt,
)

DEFAULT_BAI_PROMOTION_MIN_SAMPLES: int = 3
DEFAULT_BAI_REGRESSION_DROP_THRESHOLD: float = 0.25


def _build_race_snapshot(
    race_key: str,
    racer: NormalMixtureBAIRacer,
    arm_history: Mapping[str, Sequence[float]],
    *,
    min_promotion_samples: int = DEFAULT_BAI_PROMOTION_MIN_SAMPLES,
    regression_drop_threshold: float = DEFAULT_BAI_REGRESSION_DROP_THRESHOLD,
) -> dict[str, Any]:
    """Build a strict JSON-serializable ACTIVE BAI race snapshot with promotion & regression guards."""
    arms_out: list[dict[str, Any]] = []
    regression_alerts: list[str] = []
    active_ids = list(racer.active_arms)
    eliminated_ids = list(racer.eliminated_arms)
    raw_stats: dict[str, dict[str, Any]] = {}

    all_arm_ids = list(dict.fromkeys([*active_ids, *eliminated_ids]))
    for aid in all_arm_ids:
        st = racer.arm_stats(aid)
        raw_stats[aid] = st
        n = int(st.get("n", 0))
        mean = float(st.get("mean", 0.0))
        width_raw = float(st.get("width", math.inf))
        finite_width = math.isfinite(width_raw)
        width_val = round(width_raw, 6) if finite_width else None
        ci_lower = round(mean - width_raw, 6) if finite_width else None
        ci_upper = round(mean + width_raw, 6) if finite_width else None

        scores = list(arm_history.get(aid) or ())
        regression_alert = False
        if n >= max(2, int(min_promotion_samples)) and len(scores) >= 2:
            mid = len(scores) // 2
            earlier = scores[:mid]
            later = scores[mid:]
            if earlier and later:
                earlier_mean = sum(earlier) / len(earlier)
                later_mean = sum(later) / len(later)
                if earlier_mean - later_mean >= float(regression_drop_threshold):
                    regression_alert = True
                    regression_alerts.append(aid)

        arms_out.append(
            {
                "arm_id": aid,
                "status": str(st.get("status", "ACTIVE")),
                "n": n,
                "mean": round(mean, 6),
                "width": width_val,
                "ci_lower": ci_lower,
                "ci_upper": ci_upper,
                "regression_alert": regression_alert,
            }
        )

    demoted_arms = list(dict.fromkeys([*eliminated_ids, *regression_alerts]))

    winner = racer.winner
    promotion_eligible = False
    promoted_arm: str | None = None
    if (
        winner is not None
        and winner in raw_stats
        and int(raw_stats[winner].get("n", 0)) >= 1
        and winner not in regression_alerts
    ):
        promotion_eligible = True
        promoted_arm = winner
    elif active_ids:
        sorted_active = sorted(
            active_ids,
            key=lambda aid: (float(raw_stats[aid]["mean"]), int(raw_stats[aid]["n"])),
            reverse=True,
        )
        lead_id = sorted_active[0]
        lead_st = raw_stats[lead_id]
        lead_mean = float(lead_st["mean"])
        lead_n = int(lead_st["n"])
        lead_width = float(lead_st["width"])
        lead_ci_lower = (lead_mean - lead_width) if math.isfinite(lead_width) else None
        if len(sorted_active) == 1:
            if lead_n >= int(min_promotion_samples) and lead_id not in regression_alerts:
                promotion_eligible = True
                promoted_arm = lead_id
        else:
            runner_id = sorted_active[1]
            runner_mean = float(raw_stats[runner_id]["mean"])
            if (
                lead_mean > runner_mean
                and lead_n >= int(min_promotion_samples)
                and lead_id not in regression_alerts
                and lead_ci_lower is not None
                and lead_ci_lower > runner_mean
            ):
                promotion_eligible = True
                promoted_arm = lead_id

    return {
        "race_key": race_key,
        "mode": "ACTIVE",
        "min_promotion_samples": int(min_promotion_samples),
        "winner": winner,
        "promotion_eligible": promotion_eligible,
        "promoted_arm": promoted_arm,
        "active_arms": active_ids,
        "eliminated_arms": eliminated_ids,
        "demoted_arms": demoted_arms,
        "regression_alerts": regression_alerts,
        "arms": arms_out,
    }


def _extract_joined_entries(joined_summary: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = joined_summary.get("joined")
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [item for item in raw if isinstance(item, Mapping)]  # type: ignore[misc]
    return []


def hydrate_bai_from_ledger(
    ops_dir: str | Path | None = None,
    *,
    ledger_path: str | Path | None = None,
    sigma: float = 1.0,
    rho: float = DEFAULT_BAI_RHO,
    alpha: float = DEFAULT_BAI_ALPHA,
    min_promotion_samples: int = DEFAULT_BAI_PROMOTION_MIN_SAMPLES,
    regression_drop_threshold: float = DEFAULT_BAI_REGRESSION_DROP_THRESHOLD,
) -> dict[str, Any]:
    """Hydrate ACTIVE NormalMixtureBAIRacers from the joined DecisionContractV1->DecisionEffectV1 ledger."""
    from fractalpus.routing.decision_ledger import join_decision_ledger

    joined_summary = join_decision_ledger(ops_dir=ops_dir, ledger_path=ledger_path)
    entries = _extract_joined_entries(joined_summary)

    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for entry in entries:
        rk = str(entry.get("race_key") or "").strip()
        aid = str(entry.get("arm_id") or "").strip()
        if not rk or not aid:
            continue
        grouped.setdefault(rk, []).append(entry)

    races: dict[str, NormalMixtureBAIRacer] = {}
    race_snapshots: dict[str, dict[str, Any]] = {}
    for rk, rk_entries in grouped.items():
        arm_ids = list(
            dict.fromkeys(str(e.get("arm_id") or "").strip() for e in rk_entries if str(e.get("arm_id") or "").strip())
        )
        if not arm_ids:
            continue
        racer = NormalMixtureBAIRacer(arm_ids, sigma=sigma, rho=rho, alpha=alpha)
        arm_history: dict[str, list[float]] = {aid: [] for aid in arm_ids}
        for e in rk_entries:
            aid = str(e.get("arm_id") or "").strip()
            raw_score = e.get("behavioral_delta_score")
            if raw_score is None:
                raw_score = e.get("score")
            if raw_score is None or isinstance(raw_score, bool):
                continue
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(score):
                continue
            decision_id = str(e.get("decision_id") or "").strip() or None
            res = racer.record(aid, score, observation_id=decision_id)
            if not res.get("deduplicated"):
                arm_history.setdefault(aid, []).append(score)
        races[rk] = racer
        race_snapshots[rk] = _build_race_snapshot(
            rk,
            racer,
            arm_history,
            min_promotion_samples=min_promotion_samples,
            regression_drop_threshold=regression_drop_threshold,
        )

    return {
        "mode": "ACTIVE",
        "races": races,
        "race_snapshots": race_snapshots,
        "ledger": joined_summary,
    }


def record_decision_effect_to_bai(
    effect_row: Mapping[str, Any],
    *,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    bandit: Any = None,
    race_key: str | None = None,
    arm_id: str | None = None,
) -> dict[str, Any]:
    """Feed a DecisionEffectV1 row into an in-memory bandit racer (if provided) and return a fresh snapshot."""
    decision_id = str(effect_row.get("decision_id") or "").strip() or None
    raw_score = effect_row.get("behavioral_delta_score")
    if raw_score is None:
        raw_score = effect_row.get("score")
    rk = str(race_key or effect_row.get("race_key") or "").strip() or None
    aid = str(arm_id or effect_row.get("arm_id") or "").strip() or None

    if bandit is not None and rk and aid and raw_score is not None and not isinstance(raw_score, bool):
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            score = math.nan
        if math.isfinite(score):
            racers = getattr(bandit, "_bai_racers", None)
            if isinstance(racers, dict):
                racer = racers.get(rk)
                if racer is None:
                    racer = NormalMixtureBAIRacer([aid])
                    racers[rk] = racer
                else:
                    racer.register_arm(aid)
                racer.record(aid, score, observation_id=decision_id)

    try:
        return bai_status_snapshot(ops_dir=ops_dir, ledger_path=ledger_path, race_key=rk)
    except (ImportError, KeyError, OSError, TypeError, ValueError):
        return {
            "schema_version": "bai_status_snapshot_v1",
            "mode": "ACTIVE",
            "ledger_path": str(ledger_path) if ledger_path is not None else "",
            "contracts_count": 0,
            "effects_count": 0,
            "joined_count": 0,
            "pending_contracts_count": 0,
            "orphaned_effects_count": 0,
            "corrupt_lines_count": 0,
            "total_races": 0,
            "races": {},
        }


def bai_status_snapshot(
    ops_dir: str | Path | None = None,
    *,
    ledger_path: str | Path | None = None,
    race_key: str | None = None,
    sigma: float = 1.0,
    rho: float = DEFAULT_BAI_RHO,
    alpha: float = DEFAULT_BAI_ALPHA,
    min_promotion_samples: int = DEFAULT_BAI_PROMOTION_MIN_SAMPLES,
    regression_drop_threshold: float = DEFAULT_BAI_REGRESSION_DROP_THRESHOLD,
) -> dict[str, Any]:
    """Return a strict JSON-serializable ACTIVE BAI status snapshot hydrated from the decision ledger."""
    hydrated = hydrate_bai_from_ledger(
        ops_dir=ops_dir,
        ledger_path=ledger_path,
        sigma=sigma,
        rho=rho,
        alpha=alpha,
        min_promotion_samples=min_promotion_samples,
        regression_drop_threshold=regression_drop_threshold,
    )
    ledger = hydrated.get("ledger") or {}
    all_snaps = hydrated.get("race_snapshots") or {}
    filter_key = str(race_key or "").strip()
    if filter_key:
        races_out = {filter_key: all_snaps[filter_key]} if filter_key in all_snaps else {}
    else:
        races_out = dict(all_snaps)

    return {
        "schema_version": "bai_status_snapshot_v1",
        "mode": "ACTIVE",
        "ledger_path": str(ledger.get("ledger_path") or (ledger_path if ledger_path is not None else "")),
        "contracts_count": int(ledger.get("contracts_count", 0)),
        "effects_count": int(ledger.get("effects_count", 0)),
        "joined_count": int(ledger.get("joined_count", 0)),
        "pending_contracts_count": int(ledger.get("pending_contracts_count", 0)),
        "orphaned_effects_count": int(ledger.get("orphaned_effects_count", 0)),
        "corrupt_lines_count": int(
            ledger.get("corrupt_lines_count", ledger.get("corrupt_lines", 0))
        ),
        "min_promotion_samples": int(min_promotion_samples),
        "total_races": len(all_snaps),
        "races": races_out,
    }


class ThompsonBAIMixin:
    """Best-Arm Identification racing and persona dyad prompt compilation."""

    def register_bai_race(
        self,
        race_key: str,
        arm_ids: Sequence[str],
        *,
        sigma: float = 1.0,
        rho: float = DEFAULT_BAI_RHO,
        alpha: float = DEFAULT_BAI_ALPHA,
        epsilon: float = 0.0,
        placebo_arm_id: str | None = None,
        negative_ledger_path: str | Path | None = None,
    ) -> NormalMixtureBAIRacer:
        """Register an ACTIVE-by-default NormalMixtureBAIRacer for ``race_key``."""
        key = str(race_key or "").strip()
        if not key:
            raise ValueError("race_key must be non-empty")
        neg_path = negative_ledger_path
        if neg_path is None and self._ops_dir is not None:
            neg_path = self._ops_dir / "specialization" / "negative_ledger.jsonl"
        racer = NormalMixtureBAIRacer(
            arm_ids,
            sigma=sigma,
            rho=rho,
            alpha=alpha,
            epsilon=epsilon,
            placebo_arm_id=placebo_arm_id,
            negative_ledger_path=neg_path,
        )
        self._bai_racers[key] = racer
        return racer

    def get_bai_racer(self, race_key: str) -> NormalMixtureBAIRacer | None:
        return self._bai_racers.get(str(race_key or "").strip())

    def record_bai_outcome(self, race_key: str, arm_id: str, score: float) -> dict[str, Any]:
        racer = self._bai_racers.get(str(race_key or "").strip())
        if racer is None:
            raise KeyError(f"No BAI racer registered for {race_key!r}")
        return racer.record(arm_id, score)

    def active_bai_arms(self, race_key: str) -> tuple[str, ...]:
        racer = self._bai_racers.get(str(race_key or "").strip())
        if racer is None:
            return ()
        return racer.active_arms

    def select_persona_dyad_prompt(
        self,
        race_key: str,
        *,
        seat: str = "a_2",
        regime: str = "divergent",
        craft_lens: str = "",
    ) -> dict[str, Any]:
        """Select the leading active BAI dyad arm and compile its PersonaLLM prompt."""
        racer = self._bai_racers.get(str(race_key or "").strip())
        chosen_arm = ""
        if racer is not None and racer.active_arms:
            chosen_arm = racer.winner or min(
                racer.active_arms,
                key=lambda aid: (racer.arm_stats(aid)["n"], -racer.arm_stats(aid)["mean"]),
            )
        pair_id, _, _ = parse_bai_arm_key(chosen_arm) if chosen_arm else ("", "", "")
        parts = pair_id.split("__") if "__" in pair_id else []
        if len(parts) == 2 and len(parts[0]) == 5 and len(parts[1]) == 5:
            raw_code = parts[0] if str(seat).strip().lower() == "a_1" else parts[1]
            vec = BigFiveVector.from_profile(raw_code)
        else:
            vec = RLHF_AGREEABLE_BASELINE if str(seat).strip().lower() == "a_1" else MAKINO_SAKAI_A2_ORION
        prompt = compile_persona_prompt(
            vec.pole_code,
            seat=seat,
            regime=regime,
            craft_lens=craft_lens,
        )
        return {
            "arm_id": chosen_arm or f"{RLHF_AGREEABLE_BASELINE.pole_code}__{MAKINO_SAKAI_A2_ORION.pole_code}",
            "pole_code": vec.pole_code,
            "pole_label": vec.pole_label,
            "seat": str(seat),
            "regime": str(regime),
            "prompt": prompt,
        }

    def hydrate_bai_from_ledger(
        self,
        ops_dir: str | Path | None = None,
        *,
        ledger_path: str | Path | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Hydrate ``self._bai_racers`` from the joined decision ledger."""
        result = hydrate_bai_from_ledger(
            ops_dir if ops_dir is not None else self._ops_dir,
            ledger_path=ledger_path,
            **kwargs,
        )
        races = result.get("races")
        if isinstance(races, dict):
            self._bai_racers.update(races)
        return result

    def bai_status_snapshot(
        self,
        ops_dir: str | Path | None = None,
        *,
        ledger_path: str | Path | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Return a strict JSON-serializable ACTIVE BAI status snapshot from the decision ledger."""
        return bai_status_snapshot(
            ops_dir if ops_dir is not None else self._ops_dir,
            ledger_path=ledger_path,
            **kwargs,
        )
