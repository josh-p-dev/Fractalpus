"""Independent uplift verification gate for autonomous faculty activation.

Pure Python 3.10+ standard library implementation.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fractalpus.faculty_formation.clusterer import (
    DEFAULT_MIN_CLUSTER_EPISODES,
    FrictionEpisode,
)
from fractalpus.faculty_formation.proposer import (
    FacultySpec,
    load_faculty_registry,
    propose_faculty,
    save_faculty_registry,
    validate_faculty_firewall,
)

GateStatus = Literal["activated", "rejected", "no_faculty_formed"]

__all__ = [
    "GateDecision",
    "GateStatus",
    "UpliftReceipt",
    "evaluate_and_persist_faculty",
    "verify_independent_uplift",
]


@dataclass(frozen=True)
class UpliftReceipt:
    """Evidence receipt from an independent uplift evaluation."""

    faculty_id: str
    baseline_score: float
    candidate_score: float
    uplift_delta: float
    verifier_id: str
    sample_size: int
    independent: bool
    verified_utc: str
    evidence_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "faculty_id": self.faculty_id,
            "baseline_score": self.baseline_score,
            "candidate_score": self.candidate_score,
            "uplift_delta": self.uplift_delta,
            "verifier_id": self.verifier_id,
            "sample_size": self.sample_size,
            "independent": self.independent,
            "verified_utc": self.verified_utc,
            "evidence_ref": self.evidence_ref,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> UpliftReceipt:
        return cls(
            faculty_id=str(payload["faculty_id"]),
            baseline_score=float(payload["baseline_score"]),
            candidate_score=float(payload["candidate_score"]),
            uplift_delta=float(payload["uplift_delta"]),
            verifier_id=str(payload["verifier_id"]),
            sample_size=int(payload["sample_size"]),
            independent=bool(payload["independent"]),
            verified_utc=str(payload["verified_utc"]),
            evidence_ref=str(payload.get("evidence_ref", "")),
        )


@dataclass(frozen=True)
class GateDecision:
    """Result of evaluating a proposed faculty against the independent uplift gate."""

    status: GateStatus
    activated: bool
    faculty: FacultySpec | None
    uplift_delta: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "activated": self.activated,
            "faculty": self.faculty.to_dict() if self.faculty is not None else None,
            "uplift_delta": self.uplift_delta,
            "reason": self.reason,
        }


def _reject(spec: FacultySpec, delta: float, reason: str) -> GateDecision:
    rejected_spec = replace(spec, status="rejected", uplift_delta=delta if math.isfinite(delta) else None)
    return GateDecision(
        status="rejected",
        activated=False,
        faculty=rejected_spec,
        uplift_delta=delta if math.isfinite(delta) else 0.0,
        reason=reason,
    )


def verify_independent_uplift(
    spec: FacultySpec,
    receipt: UpliftReceipt | None,
) -> GateDecision:
    """Activate ``spec`` only when backed by a valid, independent positive uplift receipt."""
    if receipt is None:
        return _reject(spec, 0.0, "Missing independent uplift receipt.")

    if not spec.firewall_valid:
        return _reject(spec, 0.0, "Faculty spec did not pass firewall validation.")

    fw_ok, fw_violations = validate_faculty_firewall(spec)
    if not fw_ok:
        return _reject(
            spec,
            0.0,
            f"Faculty spec failed firewall re-validation: {', '.join(fw_violations)}",
        )

    if receipt.faculty_id != spec.faculty_id:
        return _reject(
            spec,
            0.0,
            f"Receipt faculty_id '{receipt.faculty_id}' does not match '{spec.faculty_id}'.",
        )

    if not receipt.independent:
        return _reject(spec, 0.0, "Self-certification rejected: receipt is not independent.")

    verifier_id = receipt.verifier_id.strip()
    if not verifier_id:
        return _reject(spec, 0.0, "Missing verifier_id on uplift receipt.")

    if verifier_id == spec.role_name.strip():
        return _reject(
            spec,
            0.0,
            f"Self-verification rejected: verifier_id '{verifier_id}' matches role_name.",
        )

    if receipt.sample_size <= 0:
        return _reject(spec, 0.0, "Uplift receipt sample_size must be > 0.")

    if not (
        math.isfinite(receipt.baseline_score)
        and math.isfinite(receipt.candidate_score)
        and math.isfinite(receipt.uplift_delta)
    ):
        return _reject(spec, 0.0, "Uplift receipt contains non-finite numeric values.")

    computed_delta = receipt.candidate_score - receipt.baseline_score
    if not math.isfinite(computed_delta):
        return _reject(spec, 0.0, "Computed uplift delta is non-finite.")

    if computed_delta <= 0.0 or receipt.uplift_delta <= 0.0:
        return _reject(
            spec,
            computed_delta,
            f"Insufficient uplift: computed_delta={computed_delta:.6f}, "
            f"reported_delta={receipt.uplift_delta:.6f} (must be > 0).",
        )

    active_spec = replace(spec, status="active", uplift_delta=computed_delta)
    return GateDecision(
        status="activated",
        activated=True,
        faculty=active_spec,
        uplift_delta=computed_delta,
        reason=(
            f"Faculty {spec.faculty_id} activated with independent uplift "
            f"+{computed_delta:.6f} verified by {verifier_id} "
            f"(n={receipt.sample_size})."
        ),
    )


def evaluate_and_persist_faculty(
    episodes: Sequence[FrictionEpisode],
    receipt_or_fn: UpliftReceipt | Callable[[FacultySpec], UpliftReceipt | None] | None,
    registry_path: Path | str,
    *,
    min_episodes: int = DEFAULT_MIN_CLUSTER_EPISODES,
    ttl_days: int = 30,
    now_utc: datetime | None = None,
) -> GateDecision:
    """Propose, gate, and atomically persist a faculty evaluation outcome."""
    proposal = propose_faculty(
        episodes,
        min_episodes=min_episodes,
        ttl_days=ttl_days,
        now_utc=now_utc,
    )
    if proposal.status == "no_faculty_formed" or proposal.faculty is None:
        return GateDecision(
            status="no_faculty_formed",
            activated=False,
            faculty=None,
            uplift_delta=0.0,
            reason=proposal.reason,
        )

    if proposal.status == "firewall_rejected":
        registry = load_faculty_registry(registry_path)
        registry[proposal.faculty.faculty_id] = proposal.faculty
        save_faculty_registry(registry_path, registry)
        return GateDecision(
            status="rejected",
            activated=False,
            faculty=proposal.faculty,
            uplift_delta=0.0,
            reason=proposal.reason,
        )

    receipt = receipt_or_fn(proposal.faculty) if callable(receipt_or_fn) else receipt_or_fn
    decision = verify_independent_uplift(proposal.faculty, receipt)
    if decision.faculty is not None:
        registry = load_faculty_registry(registry_path)
        registry[decision.faculty.faculty_id] = decision.faculty
        save_faculty_registry(registry_path, registry)
    return decision
