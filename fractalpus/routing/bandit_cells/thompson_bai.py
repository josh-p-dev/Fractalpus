"""BAI racing and PersonaLLM dyad selection mixin for ContextualThompsonBandit."""

from __future__ import annotations

from collections.abc import Sequence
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
