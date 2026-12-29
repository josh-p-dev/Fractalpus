"""SS-31 Memory-Cone Prevented-Disaster Trust Updater (Cassandra Paradox Cure).

In naive outcome-only scoring, an accurate warning that causes an agent to alter
its plan and prevent a disaster is penalized as a false positive (the Cassandra
paradox: warning=high_risk, outcome=success).

This module implements an intervention-aware trust updater with:
- Strict trust increase on ``HEEDED_AND_PREVENTED`` (prevented-disaster credit)
- Strict trust decrease on repeated ``IGNORED_SUCCEEDED`` (true cry-wolf false alarms)
- Principled handling of ``IGNORED_FAILED`` (validated hazard) and
  ``HEEDED_STILL_FAILED`` (partial/insufficient mitigation)
- Counterfactual regret bounds (lower/upper regret comparing intervened vs
  counterfactual baseline failure risk)
- Explicit naive-vs-intervention-aware delta proving the Cassandra paradox cure
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fractalpus.eval.plan_delta_detector import (
    HEEDED_AND_PREVENTED,
    HEEDED_STILL_FAILED,
    IGNORED_FAILED,
    IGNORED_SUCCEEDED,
    NO_WARNING,
    PlanDeltaReceipt,
)

MIN_TRUST_WEIGHT: float = 0.05
MAX_TRUST_WEIGHT: float = 1.0


def _clamp(value: float, lo: float = MIN_TRUST_WEIGHT, hi: float = MAX_TRUST_WEIGHT) -> float:
    return max(lo, min(hi, float(value)))


@dataclass
class MemoryConeTrustState:
    """Mutable trust and counterfactual regret state for a memory-cone source."""

    source_id: str
    trust_weight: float = 0.50
    naive_trust_weight: float = 0.50
    prevented_disasters: int = 0
    cry_wolf_count: int = 0
    validated_hazards: int = 0
    partial_mitigations: int = 0
    baseline_runs: int = 0
    cumulative_regret_lower: float = 0.0
    cumulative_regret_upper: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "trust_weight": round(self.trust_weight, 6),
            "naive_trust_weight": round(self.naive_trust_weight, 6),
            "naive_vs_aware_delta": round(self.trust_weight - self.naive_trust_weight, 6),
            "prevented_disasters": self.prevented_disasters,
            "cry_wolf_count": self.cry_wolf_count,
            "validated_hazards": self.validated_hazards,
            "partial_mitigations": self.partial_mitigations,
            "baseline_runs": self.baseline_runs,
            "cumulative_regret_lower": round(self.cumulative_regret_lower, 6),
            "cumulative_regret_upper": round(self.cumulative_regret_upper, 6),
        }


@dataclass(frozen=True)
class TrustUpdateReceipt:
    """Auditable receipt for a single SS-31 memory-cone trust update."""

    source_id: str
    warning_id: str | None
    classification: str
    previous_trust_weight: float
    new_trust_weight: float
    trust_delta: float
    previous_naive_weight: float
    new_naive_weight: float
    naive_vs_aware_delta: float
    regret_lower_bound: float
    regret_upper_bound: float
    cassandra_paradox_cured: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "warning_id": self.warning_id,
            "classification": self.classification,
            "previous_trust_weight": round(self.previous_trust_weight, 6),
            "new_trust_weight": round(self.new_trust_weight, 6),
            "trust_delta": round(self.trust_delta, 6),
            "previous_naive_weight": round(self.previous_naive_weight, 6),
            "new_naive_weight": round(self.new_naive_weight, 6),
            "naive_vs_aware_delta": round(self.naive_vs_aware_delta, 6),
            "regret_lower_bound": round(self.regret_lower_bound, 6),
            "regret_upper_bound": round(self.regret_upper_bound, 6),
            "cassandra_paradox_cured": self.cassandra_paradox_cured,
        }


class MemoryInterventionCreditUpdater:
    """SS-31 intervention-aware trust updater for memory-cone warnings."""

    def __init__(
        self,
        *,
        initial_trust: float = 0.50,
        prevented_boost: float = 0.12,
        validated_hazard_boost: float = 0.08,
        cry_wolf_penalty: float = 0.10,
        partial_mitigation_delta: float = -0.02,
    ) -> None:
        self._initial_trust = _clamp(initial_trust)
        self._prevented_boost = float(prevented_boost)
        self._validated_hazard_boost = float(validated_hazard_boost)
        self._cry_wolf_penalty = float(cry_wolf_penalty)
        self._partial_mitigation_delta = float(partial_mitigation_delta)
        self._states: dict[str, MemoryConeTrustState] = {}

    def get_state(self, source_id: str) -> MemoryConeTrustState:
        if source_id not in self._states:
            self._states[source_id] = MemoryConeTrustState(
                source_id=source_id,
                trust_weight=self._initial_trust,
                naive_trust_weight=self._initial_trust,
            )
        return self._states[source_id]

    def update(
        self,
        receipt: PlanDeltaReceipt | Mapping[str, Any],
        *,
        source_id: str | None = None,
        baseline_failure_risk: float = 0.70,
    ) -> TrustUpdateReceipt:
        """Apply an intervention-aware trust update from a PlanDeltaReceipt."""
        if isinstance(receipt, PlanDeltaReceipt):
            data = receipt.to_dict()
        else:
            data = dict(receipt)

        resolved_source = source_id or str(data.get("source") or "memory_cone")
        warning_id = data.get("warning_id")
        classification = str(data.get("classification") or NO_WARNING)
        predicted_risk = max(0.0, min(1.0, float(data.get("predicted_risk", 0.80))))
        baseline_risk = max(0.0, min(1.0, float(baseline_failure_risk)))

        state = self.get_state(resolved_source)
        prev_trust = state.trust_weight
        prev_naive = state.naive_trust_weight

        # Counterfactual regret bounds: comparing intervened outcome vs baseline risk
        if classification == HEEDED_AND_PREVENTED:
            # Strictly increase trust (bounded smoothly toward MAX_TRUST_WEIGHT)
            step = self._prevented_boost * (1.0 - prev_trust * 0.5)
            new_trust = _clamp(prev_trust + max(0.02, step))
            # Naive outcome-only scorer sees (warning + success) as a false positive
            new_naive = _clamp(prev_naive - self._cry_wolf_penalty)
            state.prevented_disasters += 1
            # Negative regret = net risk prevented relative to counterfactual baseline
            regret_lo = -baseline_risk
            regret_hi = -min(baseline_risk, predicted_risk) * 0.5
        elif classification == IGNORED_SUCCEEDED:
            # Repeated cry-wolf warnings strictly decrease trust weight
            escalation = 1.0 + 0.15 * state.cry_wolf_count
            new_trust = _clamp(prev_trust - self._cry_wolf_penalty * escalation)
            new_naive = _clamp(prev_naive - self._cry_wolf_penalty)
            state.cry_wolf_count += 1
            regret_lo = 0.0
            regret_hi = predicted_risk
        elif classification == IGNORED_FAILED:
            # Validated hazard: warning was right, agent ignored it and failed
            step = self._validated_hazard_boost * (1.0 - prev_trust * 0.5)
            new_trust = _clamp(prev_trust + max(0.01, step))
            new_naive = _clamp(prev_naive + self._validated_hazard_boost)
            state.validated_hazards += 1
            regret_lo = 0.0
            regret_hi = 0.0
        elif classification == HEEDED_STILL_FAILED:
            # Partial mitigation: do not punish as false positive, small bounded adjustment
            new_trust = _clamp(prev_trust + self._partial_mitigation_delta)
            new_naive = _clamp(prev_naive + self._validated_hazard_boost * 0.5)
            state.partial_mitigations += 1
            regret_lo = 0.0
            regret_hi = max(0.0, 1.0 - baseline_risk)
        else:
            # NO_WARNING baseline run
            new_trust = prev_trust
            new_naive = prev_naive
            state.baseline_runs += 1
            regret_lo = 0.0
            regret_hi = 0.0

        state.trust_weight = new_trust
        state.naive_trust_weight = new_naive
        state.cumulative_regret_lower += regret_lo
        state.cumulative_regret_upper += regret_hi

        cassandra_cured = (
            classification == HEEDED_AND_PREVENTED
            and new_trust > prev_trust
            and new_naive < prev_naive
        )

        return TrustUpdateReceipt(
            source_id=resolved_source,
            warning_id=str(warning_id) if warning_id is not None else None,
            classification=classification,
            previous_trust_weight=prev_trust,
            new_trust_weight=new_trust,
            trust_delta=new_trust - prev_trust,
            previous_naive_weight=prev_naive,
            new_naive_weight=new_naive,
            naive_vs_aware_delta=new_trust - new_naive,
            regret_lower_bound=regret_lo,
            regret_upper_bound=regret_hi,
            cassandra_paradox_cured=cassandra_cured,
        )

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {sid: st.to_dict() for sid, st in sorted(self._states.items())}
