# cli-only-intentional: reason=pure synergy card synthesizer invoked by CLI/tests and wave-boundary checks; runtime seam wiring tracked separately expiry=2027-06-30
"""Cross-organ synergy synthesizer and deterministic wave-injection card emitter.

Detects high-leverage pairwise and triadic organ compositions (both known
frontier archetypes like ``reopen_radar`` + ``belief_dag`` + ``voi_planner``
and general discovered complementary organ clusters) and emits concrete
``SynergyProposal`` wave-injection cards ranked deterministically by
behavioral leverage.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Any

from fractalpus.eval.self_perception import OrganPerceptionNode, SelfPerceptionSnapshot


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _require_finite_score(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a finite number in [0.0, 1.0]")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        raise ValueError(f"{field_name} must be a finite number in [0.0, 1.0]")
    return numeric


@dataclass(frozen=True)
class SynergyProposal:
    """Concrete wave-injection card proposing a cross-organ composition."""

    proposal_id: str
    arity: int  # 2 (pairwise) or 3 (triadic)
    organs: tuple[str, ...]
    organ_files: tuple[str, ...]
    archetype: str
    behavioral_leverage: float
    rationale: str
    suggested_wave_action: str

    def __post_init__(self) -> None:
        _require_non_empty_str(self.proposal_id, "proposal_id")
        _require_non_empty_str(self.archetype, "archetype")
        _require_non_empty_str(self.rationale, "rationale")
        _require_non_empty_str(self.suggested_wave_action, "suggested_wave_action")
        if isinstance(self.arity, bool) or not isinstance(self.arity, int) or self.arity < 2:
            raise ValueError("arity must be an integer >= 2")
        if not isinstance(self.organs, tuple) or any(
            not isinstance(o, str) or not o.strip() for o in self.organs
        ):
            raise ValueError("organs must be a tuple of non-empty strings")
        if not isinstance(self.organ_files, tuple) or any(
            not isinstance(f, str) or not f.strip() for f in self.organ_files
        ):
            raise ValueError("organ_files must be a tuple of non-empty strings")
        if len(self.organs) != self.arity or len(self.organ_files) != self.arity:
            raise ValueError("organs and organ_files lengths must match arity")
        _require_finite_score(self.behavioral_leverage, "behavioral_leverage")

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "arity": self.arity,
            "organs": list(self.organs),
            "organ_files": list(self.organ_files),
            "archetype": self.archetype,
            "behavioral_leverage": round(self.behavioral_leverage, 4),
            "rationale": self.rationale,
            "suggested_wave_action": self.suggested_wave_action,
        }


_KNOWN_ARCHETYPES: tuple[tuple[str, tuple[str, ...], float, str], ...] = (
    (
        "epistemic_reopen_triage_triad",
        ("reopen_radar", "belief_dag", "voi_planner"),
        0.96,
        "Combines reopen regression detection with belief-DAG causal propagation and VOI-ranked next action selection.",
    ),
    (
        "unhollow_specialize_shatter_portal",
        ("unhollow_engine", "specialist_forge", "self_perception"),
        0.94,
        "Chains AST unhollowing with disjoint specialist forging and wave-boundary utilization feedback.",
    ),
    (
        "scar_driven_perception_governance",
        ("astra_scar_ingestor", "self_perception", "unhollow_engine"),
        0.91,
        "Feeds deduplicated peer-review scars directly into live organ perception and hollow-stub detection.",
    ),
)

_COMPLEMENTARY_CAP_PAIRS: dict[frozenset[str], tuple[str, float]] = {
    frozenset({"perception", "reasoning"}): ("perception_to_reasoning_bridge", 0.82),
    frozenset({"reasoning", "actuation"}): ("reasoning_to_actuation_pipeline", 0.84),
    frozenset({"perception", "actuation"}): ("closed_loop_reflex_arc", 0.80),
    frozenset({"governance", "actuation"}): ("guarded_actuation_gate", 0.79),
    frozenset({"governance", "perception"}): ("scar_informed_sensing", 0.77),
    frozenset({"governance", "reasoning"}): ("invariant_constrained_planning", 0.78),
}


def synthesize_synergies(
    source: SelfPerceptionSnapshot | Sequence[OrganPerceptionNode],
    *,
    min_leverage: float = 0.70,
) -> list[SynergyProposal]:
    """Discover pairwise and triadic cross-organ synergies ranked deterministically."""
    threshold = _require_finite_score(min_leverage, "min_leverage")
    if isinstance(source, SelfPerceptionSnapshot):
        organs = list(source.organs)
    elif isinstance(source, (str, bytes)) or not isinstance(source, Sequence):
        raise TypeError(
            "source must be a SelfPerceptionSnapshot or a sequence of OrganPerceptionNode"
        )
    else:
        organs = list(source)
        for idx, item in enumerate(organs):
            if not isinstance(item, OrganPerceptionNode):
                raise TypeError(
                    f"source[{idx}] must be an OrganPerceptionNode instance"
                )
    if len(organs) < 2:
        return []

    by_name: dict[str, OrganPerceptionNode] = {o.organ_name: o for o in organs}
    proposals: dict[str, SynergyProposal] = {}

    # 1. Known high-leverage triadic archetypes
    for archetype_name, required_names, base_leverage, rationale in _KNOWN_ARCHETYPES:
        matched = [by_name[n] for n in required_names if n in by_name]
        if len(matched) == len(required_names):
            unrealized_bonus = 0.01 * sum(
                1 for o in matched if o.status == "UNREALIZED_POTENTIAL"
            )
            leverage = min(1.0, base_leverage + unrealized_bonus)
            ordered_names = tuple(o.organ_name for o in matched)
            ordered_files = tuple(o.file_path for o in matched)
            pid = f"syn-triad-{'__'.join(sorted(ordered_names))}"
            proposals[pid] = SynergyProposal(
                proposal_id=pid,
                arity=len(matched),
                organs=ordered_names,
                organ_files=ordered_files,
                archetype=archetype_name,
                behavioral_leverage=leverage,
                rationale=rationale,
                suggested_wave_action=(
                    f"Wire triadic composition ({' -> '.join(ordered_names)}) into a single wave-boundary adapter."
                ),
            )

    # 2. General discovered triadic clusters (perception + reasoning + actuation)
    sorted_organs = sorted(organs, key=lambda o: (o.organ_name, o.file_path))
    for trio in combinations(sorted_organs, 3):
        caps_union = set().union(*(o.capabilities for o in trio))
        if {"perception", "reasoning", "actuation"}.issubset(caps_union):
            # Ensure each organ contributes a distinct primary capability
            if len({o.capabilities[0] for o in trio if o.capabilities}) < 3:
                continue
            names = tuple(o.organ_name for o in trio)
            pid = f"syn-triad-{'__'.join(sorted(names))}"
            if pid in proposals:
                continue
            unrealized_count = sum(1 for o in trio if o.status == "UNREALIZED_POTENTIAL")
            leverage = min(0.95, 0.86 + 0.02 * unrealized_count)
            if leverage >= threshold:
                proposals[pid] = SynergyProposal(
                    proposal_id=pid,
                    arity=3,
                    organs=names,
                    organ_files=tuple(o.file_path for o in trio),
                    archetype="discovered_sense_plan_act_triad",
                    behavioral_leverage=leverage,
                    rationale=(
                        f"Discovered complementary sense-plan-act triad across {', '.join(names)} "
                        f"({unrealized_count} unrealized-potential organ(s))."
                    ),
                    suggested_wave_action=(
                        f"Compose {', '.join(names)} as an autonomic closed-loop wave reflex."
                    ),
                )

    # 3. Pairwise complementary organ compositions
    for left, right in combinations(sorted_organs, 2):
        left_caps = set(left.capabilities)
        right_caps = set(right.capabilities)
        best_pair: tuple[str, float] | None = None
        for lc in left_caps:
            for rc in right_caps:
                if lc == rc:
                    continue
                pair_info = _COMPLEMENTARY_CAP_PAIRS.get(frozenset({lc, rc}))
                if pair_info is not None and (best_pair is None or pair_info[1] > best_pair[1]):
                    best_pair = pair_info
        if best_pair is None:
            continue
        archetype_label, base_score = best_pair
        unrealized_count = sum(
            1 for o in (left, right) if o.status == "UNREALIZED_POTENTIAL"
        )
        cross_domain_bonus = 0.03 if left.domain != right.domain else 0.0
        leverage = min(0.93, base_score + cross_domain_bonus + 0.02 * unrealized_count)
        if leverage < threshold:
            continue
        names = (left.organ_name, right.organ_name)
        pid = f"syn-pair-{'__'.join(sorted(names))}"
        if pid in proposals:
            continue
        proposals[pid] = SynergyProposal(
            proposal_id=pid,
            arity=2,
            organs=names,
            organ_files=(left.file_path, right.file_path),
            archetype=archetype_label,
            behavioral_leverage=leverage,
            rationale=(
                f"Complementary {archetype_label} connecting {left.organ_name} "
                f"({','.join(left.capabilities)}) with {right.organ_name} ({','.join(right.capabilities)})."
            ),
            suggested_wave_action=(
                f"Inject pairwise adapter bridging {left.organ_name} and {right.organ_name}."
            ),
        )

    ranked = sorted(
        proposals.values(),
        key=lambda p: (-round(p.behavioral_leverage, 6), -p.arity, p.proposal_id),
    )
    return ranked
