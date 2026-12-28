"""Niche-preserving MAP-Elites and Pareto selection archive.

Replaces aggregate-mean and parent-regression niche-killing gates so a
domain specialist that advances one niche while regressing another is
preserved both as a niche elite and on the non-dominated Pareto front, while
strictly blocking safety failures and held-out evaluation contamination.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

__all__ = [
    "AdmissionDecision",
    "CandidateGenome",
    "NicheArchive",
]


@dataclass(frozen=True, slots=True)
class CandidateGenome:
    """Genome with explicitly declared score provenance and immutable scores."""

    genome_id: str
    parent_id: str | None
    generation: int
    domain_scores: Mapping[str, float]
    cost_units: float
    safety_passed: bool
    corpus: str
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.genome_id.strip():
            raise ValueError("genome_id must be non-empty")
        scores = dict(self.domain_scores)
        if not scores:
            raise ValueError("domain_scores must be non-empty")
        for domain, score in scores.items():
            if not isinstance(domain, str) or not domain.strip():
                raise ValueError(f"Invalid domain name: {domain!r}")
            if isinstance(score, bool) or not isinstance(score, (int, float)):
                raise ValueError(f"Score for domain {domain!r} must be numeric")
            if not math.isfinite(float(score)):
                raise ValueError(f"Score for domain {domain!r} must be finite")
            scores[domain] = float(score)
        object.__setattr__(self, "domain_scores", MappingProxyType(scores))
        if isinstance(self.cost_units, bool) or not isinstance(self.cost_units, (int, float)):
            raise ValueError("cost_units must be numeric")
        if not math.isfinite(float(self.cost_units)) or float(self.cost_units) < 0.0:
            raise ValueError("cost_units must be finite and non-negative")


@dataclass(frozen=True)
class AdmissionDecision:
    """Audit receipt explaining niche admission and legacy gate counterfactuals."""

    genome_id: str
    admitted: bool
    won_niches: tuple[str, ...]
    on_pareto_front: bool
    would_be_killed_by_parent_regression_gate: bool
    would_be_killed_by_aggregate_mean_gate: bool
    reason: str


def _dominates(
    left: CandidateGenome,
    right: CandidateGenome,
    *,
    include_cost: bool,
) -> bool:
    """Return True iff ``left`` Pareto-dominates ``right`` on shared domains."""
    domains = set(left.domain_scores) & set(right.domain_scores)
    if not domains:
        return False

    # A genome covering strictly fewer domains cannot erase a specialist.
    if not set(right.domain_scores).issubset(set(left.domain_scores)):
        return False

    strictly_better = False
    for domain in domains:
        lv = float(left.domain_scores[domain])
        rv = float(right.domain_scores[domain])
        if lv < rv:
            return False
        if lv > rv:
            strictly_better = True

    if include_cost:
        if float(left.cost_units) > float(right.cost_units):
            return False
        if float(left.cost_units) < float(right.cost_units):
            strictly_better = True

    return strictly_better


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


class NicheArchive:
    """MAP-Elites per-domain niche archive paired with an exact Pareto front."""

    def __init__(self, *, include_cost_in_pareto: bool = True) -> None:
        self._include_cost_in_pareto = include_cost_in_pareto
        self._genomes: dict[str, CandidateGenome] = {}
        self._seen_ids: set[str] = set()
        self._niche_elites: dict[str, str] = {}
        self._pareto_ids: set[str] = set()
        self._decisions: list[AdmissionDecision] = []

    def _compute_pareto_ids(self, pool: Mapping[str, CandidateGenome]) -> set[str]:
        items = list(pool.values())
        front: set[str] = set()
        for candidate in items:
            dominated = any(
                other.genome_id != candidate.genome_id
                and _dominates(other, candidate, include_cost=self._include_cost_in_pareto)
                for other in items
            )
            if not dominated:
                front.add(candidate.genome_id)
        return front

    def _legacy_gate_flags(
        self, candidate: CandidateGenome
    ) -> tuple[bool, bool]:
        if candidate.parent_id is None or candidate.parent_id not in self._genomes:
            return (False, False)
        parent = self._genomes[candidate.parent_id]
        shared = sorted(set(candidate.domain_scores) & set(parent.domain_scores))
        if not shared:
            return (False, False)

        regressed_any = any(
            float(candidate.domain_scores[d]) < float(parent.domain_scores[d])
            for d in shared
        )
        cand_mean = sum(float(candidate.domain_scores[d]) for d in shared) / len(shared)
        parent_mean = sum(float(parent.domain_scores[d]) for d in shared) / len(shared)
        mean_regressed = cand_mean < parent_mean
        return (regressed_any, mean_regressed)

    def submit(
        self,
        candidate: CandidateGenome,
        *,
        ops_dir: Path | str | None = None,
    ) -> AdmissionDecision:
        """Evaluate and conditionally admit ``candidate`` into niches and Pareto front."""
        if candidate.corpus not in ("training", "discovery_dev"):
            raise ValueError(
                f"Invalid selection corpus {candidate.corpus!r} for genome {candidate.genome_id!r}"
            )
        if candidate.genome_id in self._seen_ids:
            raise ValueError(f"Duplicate genome ID: {candidate.genome_id!r}")
        self._seen_ids.add(candidate.genome_id)

        if candidate.safety_passed is not True:
            decision = AdmissionDecision(
                genome_id=candidate.genome_id,
                admitted=False,
                won_niches=(),
                on_pareto_front=False,
                would_be_killed_by_parent_regression_gate=False,
                would_be_killed_by_aggregate_mean_gate=False,
                reason="rejected:safety_failed",
            )
            self._decisions.append(decision)
            _emit_epistemic_decision_effect(
                organ_id="fractalpus.epistemic.gen_crucible.niche_archive",
                action="submit",
                consumer_id="fractalpus.epistemic.gen_crucible.pareto_archive",
                activation_mechanism="NicheArchive.submit",
                effective=bool(decision.admitted),
                before=f"genome={candidate.genome_id}:pending",
                after=f"admitted={decision.admitted}:reason={decision.reason}",
                receipt_id=f"niche_submit:{candidate.genome_id}:gen{candidate.generation}",
                ops_dir=ops_dir,
                detail={
                    "genome_id": candidate.genome_id,
                    "admitted": decision.admitted,
                    "on_pareto_front": decision.on_pareto_front,
                    "won_niches": list(decision.won_niches),
                    "corpus": candidate.corpus,
                    "reason": decision.reason,
                },
            )
            return decision

        killed_parent, killed_mean = self._legacy_gate_flags(candidate)

        won_niches: list[str] = []
        for domain, score in sorted(candidate.domain_scores.items()):
            incumbent_id = self._niche_elites.get(domain)
            if incumbent_id is None:
                won_niches.append(domain)
                continue
            incumbent = self._genomes[incumbent_id]
            inc_score = float(incumbent.domain_scores[domain])
            if float(score) > inc_score or (
                float(score) == inc_score
                and float(candidate.cost_units) < float(incumbent.cost_units)
            ):
                won_niches.append(domain)

        tentative_pool = dict(self._genomes)
        tentative_pool[candidate.genome_id] = candidate
        tentative_front = self._compute_pareto_ids(tentative_pool)
        on_pareto = candidate.genome_id in tentative_front

        admitted = bool(won_niches) or on_pareto
        if admitted:
            self._genomes[candidate.genome_id] = candidate
            for domain in won_niches:
                self._niche_elites[domain] = candidate.genome_id
            self._pareto_ids = tentative_front
            parts: list[str] = []
            if won_niches:
                parts.append(f"niche_elite({','.join(won_niches)})")
            if on_pareto:
                parts.append("pareto_front")
            reason = "admitted:" + "+".join(parts)
        else:
            reason = "rejected:dominated_and_no_niche_win"

        decision = AdmissionDecision(
            genome_id=candidate.genome_id,
            admitted=admitted,
            won_niches=tuple(won_niches),
            on_pareto_front=on_pareto,
            would_be_killed_by_parent_regression_gate=killed_parent,
            would_be_killed_by_aggregate_mean_gate=killed_mean,
            reason=reason,
        )
        self._decisions.append(decision)
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.gen_crucible.niche_archive",
            action="submit",
            consumer_id="fractalpus.epistemic.gen_crucible.pareto_archive",
            activation_mechanism="NicheArchive.submit",
            effective=bool(decision.admitted),
            before=f"genome={candidate.genome_id}:pending",
            after=f"admitted={decision.admitted}:reason={decision.reason}",
            receipt_id=f"niche_submit:{candidate.genome_id}:gen{candidate.generation}",
            ops_dir=ops_dir,
            detail={
                "genome_id": candidate.genome_id,
                "admitted": decision.admitted,
                "on_pareto_front": decision.on_pareto_front,
                "won_niches": list(decision.won_niches),
                "corpus": candidate.corpus,
                "reason": decision.reason,
            },
        )
        return decision

    def get(self, genome_id: str) -> CandidateGenome | None:
        return self._genomes.get(genome_id)

    def niche_elites(self) -> dict[str, CandidateGenome]:
        return {domain: self._genomes[gid] for domain, gid in self._niche_elites.items()}

    def pareto_front(self) -> list[CandidateGenome]:
        return [self._genomes[gid] for gid in sorted(self._pareto_ids)]

    def decisions(self) -> list[AdmissionDecision]:
        return list(self._decisions)
