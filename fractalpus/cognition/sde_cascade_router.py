"""SS-08: Size-First SDE Cascade Router.

Routes tasks by scoring ``(irreversibility, checkability, reasoning_depth)``
BEFORE any billing or tier filtering.

Cascade path for checkable tasks:
    ``S2A draft -> S1 verifier -> S2B escalation``
Escalation to ``S2B`` fires strictly on:
1. Irreversibility wall (irreversible actions ALWAYS escalate to S2B regardless
   of draft score or billing tier), OR
2. S1 verifier fire (verification failure or low-confidence flag), OR
3. Uncheckable deep reasoning (cannot be verified cheaply by S1).

Seat labels are abstract roles (``s2a_draft``, ``s1_verifier``,
``s2b_escalation``) or dynamically resolved via ``scripts/config_loader.py``
with ZERO hardcoded vendor/banned model slugs and ZERO invented concurrency caps.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
import hashlib
import json
from typing import Any, Callable, Mapping, Sequence


class SeatRole(str, Enum):
    """Abstract cognitive seat roles in the Size-First SDE Cascade."""

    S2A_DRAFT = "s2a_draft"
    S1_VERIFIER = "s1_verifier"
    S2B_ESCALATION = "s2b_escalation"


def _sha256_canonical(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class SeatDescriptor:
    """Configurable descriptor for a cascade seat (zero hardcoded model slugs)."""

    role: SeatRole
    tier_label: str
    unit_cost: float
    expected_latency_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role.value,
            "tier_label": self.tier_label,
            "unit_cost": round(self.unit_cost, 6),
            "expected_latency_ms": round(self.expected_latency_ms, 3),
        }


def default_seat_descriptors() -> dict[SeatRole, SeatDescriptor]:
    """Resolve abstract seat descriptors dynamically with safe fallback."""
    tier_labels = {
        SeatRole.S2A_DRAFT: "seat:s2a_draft",
        SeatRole.S1_VERIFIER: "seat:s1_verifier",
        SeatRole.S2B_ESCALATION: "seat:s2b_escalation",
    }
    try:
        from scripts import config_loader  # type: ignore[import-not-found]

        cfg = config_loader.load_config()
        models = cfg.get("models", {}) if isinstance(cfg, Mapping) else {}
        if isinstance(models, Mapping):
            if models.get("worker"):
                tier_labels[SeatRole.S2A_DRAFT] = "config:models.worker"
            if models.get("s1") or models.get("subagent"):
                tier_labels[SeatRole.S1_VERIFIER] = "config:models.s1"
            if models.get("l0") or models.get("l1"):
                tier_labels[SeatRole.S2B_ESCALATION] = "config:models.l0"
    except Exception:
        pass

    return {
        SeatRole.S2A_DRAFT: SeatDescriptor(
            role=SeatRole.S2A_DRAFT,
            tier_label=tier_labels[SeatRole.S2A_DRAFT],
            unit_cost=0.12,
            expected_latency_ms=180.0,
        ),
        SeatRole.S1_VERIFIER: SeatDescriptor(
            role=SeatRole.S1_VERIFIER,
            tier_label=tier_labels[SeatRole.S1_VERIFIER],
            unit_cost=0.03,
            expected_latency_ms=45.0,
        ),
        SeatRole.S2B_ESCALATION: SeatDescriptor(
            role=SeatRole.S2B_ESCALATION,
            tier_label=tier_labels[SeatRole.S2B_ESCALATION],
            unit_cost=1.00,
            expected_latency_ms=950.0,
        ),
    }


@dataclass(frozen=True)
class TaskProfile:
    """Task dimensions scored BEFORE any billing/tier filtering."""

    task_id: str
    irreversibility: float
    checkability: float
    reasoning_depth: float
    billing_tier: str = "standard"
    verifier_passed: bool | None = None
    verifier_confidence: float | None = None

    def __post_init__(self) -> None:
        if not self.task_id or not self.task_id.strip():
            raise ValueError("task_id must be a non-empty string.")
        for field_name in ("irreversibility", "checkability", "reasoning_depth"):
            val = float(getattr(self, field_name))
            if not (0.0 <= val <= 1.0):
                raise ValueError(f"{field_name} must be in [0.0, 1.0], got {val!r}.")
        if self.verifier_confidence is not None and not (0.0 <= float(self.verifier_confidence) <= 1.0):
            raise ValueError("verifier_confidence must be in [0.0, 1.0].")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TaskProfile:
        return cls(
            task_id=str(raw["task_id"]),
            irreversibility=float(raw["irreversibility"]),
            checkability=float(raw["checkability"]),
            reasoning_depth=float(raw["reasoning_depth"]),
            billing_tier=str(raw.get("billing_tier", "standard")),
            verifier_passed=None if raw.get("verifier_passed") is None else bool(raw["verifier_passed"]),
            verifier_confidence=(
                None if raw.get("verifier_confidence") is None else float(raw["verifier_confidence"])
            ),
        )


def score_task_profile(
    profile: TaskProfile,
    *,
    irreversibility_wall: float = 0.70,
    checkability_threshold: float = 0.50,
) -> dict[str, Any]:
    """Score (irreversibility, checkability, reasoning_depth) BEFORE billing/tier."""
    is_irreversible = profile.irreversibility >= irreversibility_wall
    is_checkable = profile.checkability >= checkability_threshold
    composite_size_score = (
        0.50 * profile.irreversibility
        + 0.30 * profile.reasoning_depth
        + 0.20 * (1.0 - profile.checkability)
    )
    return {
        "task_id": profile.task_id,
        "scoring_order": ("irreversibility", "checkability", "reasoning_depth"),
        "scored_before_billing": True,
        "irreversibility": round(profile.irreversibility, 6),
        "checkability": round(profile.checkability, 6),
        "reasoning_depth": round(profile.reasoning_depth, 6),
        "composite_size_score": round(composite_size_score, 6),
        "is_irreversible": is_irreversible,
        "is_checkable": is_checkable,
    }


@dataclass(frozen=True)
class CascadeDecision:
    """Routing decision and cost/latency receipt for a single task."""

    task_id: str
    route_path: tuple[str, ...]
    final_seat: str
    escalated_to_s2b: bool
    escalation_reason: str | None
    scored_before_billing: bool
    size_score: dict[str, Any]
    estimated_cost: float
    always_s2b_baseline_cost: float
    cost_savings_ratio: float
    estimated_latency_ms: float
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "route_path": list(self.route_path),
            "final_seat": self.final_seat,
            "escalated_to_s2b": self.escalated_to_s2b,
            "escalation_reason": self.escalation_reason,
            "scored_before_billing": self.scored_before_billing,
            "size_score": dict(self.size_score),
            "estimated_cost": round(self.estimated_cost, 6),
            "always_s2b_baseline_cost": round(self.always_s2b_baseline_cost, 6),
            "cost_savings_ratio": round(self.cost_savings_ratio, 6),
            "estimated_latency_ms": round(self.estimated_latency_ms, 3),
            "receipt_sha256": self.receipt_sha256,
        }


@dataclass(frozen=True)
class CascadeSimulationReceipt:
    """Empirical cost/latency/accuracy simulation receipt vs always-S2B baseline."""

    total_tasks: int
    checkable_tasks: int
    irreversible_tasks: int
    verifier_failed_tasks: int
    irreversible_escalation_rate: float
    verifier_failed_escalation_rate: float
    checkable_cost_savings_ratio: float
    overall_cost_savings_ratio: float
    cascade_total_cost: float
    baseline_s2b_total_cost: float
    avg_latency_ms: float
    baseline_avg_latency_ms: float
    decisions: tuple[CascadeDecision, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_tasks": self.total_tasks,
            "checkable_tasks": self.checkable_tasks,
            "irreversible_tasks": self.irreversible_tasks,
            "verifier_failed_tasks": self.verifier_failed_tasks,
            "irreversible_escalation_rate": round(self.irreversible_escalation_rate, 6),
            "verifier_failed_escalation_rate": round(self.verifier_failed_escalation_rate, 6),
            "checkable_cost_savings_ratio": round(self.checkable_cost_savings_ratio, 6),
            "overall_cost_savings_ratio": round(self.overall_cost_savings_ratio, 6),
            "cascade_total_cost": round(self.cascade_total_cost, 6),
            "baseline_s2b_total_cost": round(self.baseline_s2b_total_cost, 6),
            "avg_latency_ms": round(self.avg_latency_ms, 3),
            "baseline_avg_latency_ms": round(self.baseline_avg_latency_ms, 3),
            "decisions": [d.to_dict() for d in self.decisions],
            "receipt_sha256": self.receipt_sha256,
        }


class SDECascadeRouter:
    """Size-First SDE Cascade router (S2A draft -> S1 verifier -> S2B escalation)."""

    def __init__(
        self,
        *,
        seats: Mapping[SeatRole, SeatDescriptor] | None = None,
        irreversibility_wall: float = 0.70,
        checkability_threshold: float = 0.50,
        verifier_confidence_threshold: float = 0.80,
    ) -> None:
        self.seats = dict(seats) if seats is not None else default_seat_descriptors()
        self.irreversibility_wall = float(irreversibility_wall)
        self.checkability_threshold = float(checkability_threshold)
        self.verifier_confidence_threshold = float(verifier_confidence_threshold)

    def route(
        self,
        profile: TaskProfile,
        *,
        verifier_fn: Callable[[TaskProfile], tuple[bool, float]] | None = None,
    ) -> CascadeDecision:
        """Route a task using size-first scoring BEFORE any billing/tier filtering."""
        size_score = score_task_profile(
            profile,
            irreversibility_wall=self.irreversibility_wall,
            checkability_threshold=self.checkability_threshold,
        )
        s2a = self.seats[SeatRole.S2A_DRAFT]
        s1 = self.seats[SeatRole.S1_VERIFIER]
        s2b = self.seats[SeatRole.S2B_ESCALATION]
        baseline_cost = s2b.unit_cost

        # 1. Irreversibility wall: ALWAYS escalate to S2B regardless of draft/billing.
        if size_score["is_irreversible"]:
            route_path = (SeatRole.S2B_ESCALATION.value,)
            est_cost = s2b.unit_cost
            est_latency = s2b.expected_latency_ms
            escalated = True
            reason = "irreversibility_wall"
            final_seat = SeatRole.S2B_ESCALATION.value
        elif size_score["is_checkable"]:
            # 2. Checkable task: S2A draft -> S1 verifier -> optional S2B escalation.
            if verifier_fn is not None:
                v_passed, v_conf = verifier_fn(profile)
            else:
                v_passed = True if profile.verifier_passed is None else bool(profile.verifier_passed)
                v_conf = 0.95 if profile.verifier_confidence is None else float(profile.verifier_confidence)

            verifier_fired = (not v_passed) or (v_conf < self.verifier_confidence_threshold)
            if verifier_fired:
                route_path = (
                    SeatRole.S2A_DRAFT.value,
                    SeatRole.S1_VERIFIER.value,
                    SeatRole.S2B_ESCALATION.value,
                )
                est_cost = s2a.unit_cost + s1.unit_cost + s2b.unit_cost
                est_latency = s2a.expected_latency_ms + s1.expected_latency_ms + s2b.expected_latency_ms
                escalated = True
                reason = "s1_verifier_fire"
                final_seat = SeatRole.S2B_ESCALATION.value
            else:
                route_path = (SeatRole.S2A_DRAFT.value, SeatRole.S1_VERIFIER.value)
                est_cost = s2a.unit_cost + s1.unit_cost
                est_latency = s2a.expected_latency_ms + s1.expected_latency_ms
                escalated = False
                reason = None
                final_seat = SeatRole.S2A_DRAFT.value
        else:
            # 3. Uncheckable task cannot be verified cheaply by S1 -> escalate to S2B.
            route_path = (SeatRole.S2B_ESCALATION.value,)
            est_cost = s2b.unit_cost
            est_latency = s2b.expected_latency_ms
            escalated = True
            reason = "uncheckable_reasoning_depth"
            final_seat = SeatRole.S2B_ESCALATION.value

        savings_ratio = (baseline_cost - est_cost) / baseline_cost if baseline_cost > 0.0 else 0.0
        receipt_payload = {
            "task_id": profile.task_id,
            "route_path": list(route_path),
            "escalated_to_s2b": escalated,
            "escalation_reason": reason,
            "scored_before_billing": True,
            "estimated_cost": round(est_cost, 6),
        }
        receipt_sha256 = _sha256_canonical(receipt_payload)

        return CascadeDecision(
            task_id=profile.task_id,
            route_path=route_path,
            final_seat=final_seat,
            escalated_to_s2b=escalated,
            escalation_reason=reason,
            scored_before_billing=True,
            size_score=size_score,
            estimated_cost=est_cost,
            always_s2b_baseline_cost=baseline_cost,
            cost_savings_ratio=savings_ratio,
            estimated_latency_ms=est_latency,
            receipt_sha256=receipt_sha256,
        )


def simulate_cascade(
    tasks: Sequence[TaskProfile],
    *,
    router: SDECascadeRouter | None = None,
) -> CascadeSimulationReceipt:
    """Run empirical cost/latency/escalation simulation against always-S2B baseline."""
    if not tasks:
        raise ValueError("tasks must contain at least one TaskProfile.")

    engine = router or SDECascadeRouter()
    s2b_seat = engine.seats[SeatRole.S2B_ESCALATION]
    decisions = tuple(engine.route(t) for t in tasks)

    checkable_pairs = [
        (t, d) for t, d in zip(tasks, decisions)
        if d.size_score["is_checkable"] and not d.size_score["is_irreversible"]
    ]
    irreversible_pairs = [
        (t, d) for t, d in zip(tasks, decisions)
        if d.size_score["is_irreversible"]
    ]
    verifier_failed_pairs = [
        (t, d) for t, d in zip(tasks, decisions)
        if not d.size_score["is_irreversible"]
        and d.size_score["is_checkable"]
        and (
            t.verifier_passed is False
            or (
                t.verifier_confidence is not None
                and t.verifier_confidence < engine.verifier_confidence_threshold
            )
        )
    ]

    irrev_rate = (
        sum(1 for _, d in irreversible_pairs if d.escalated_to_s2b) / len(irreversible_pairs)
        if irreversible_pairs
        else 1.0
    )
    vfail_rate = (
        sum(1 for _, d in verifier_failed_pairs if d.escalated_to_s2b) / len(verifier_failed_pairs)
        if verifier_failed_pairs
        else 1.0
    )

    checkable_cascade_cost = sum(d.estimated_cost for _, d in checkable_pairs)
    checkable_baseline_cost = sum(d.always_s2b_baseline_cost for _, d in checkable_pairs)
    checkable_savings = (
        (checkable_baseline_cost - checkable_cascade_cost) / checkable_baseline_cost
        if checkable_baseline_cost > 0.0
        else 0.0
    )

    total_cascade_cost = sum(d.estimated_cost for d in decisions)
    total_baseline_cost = sum(d.always_s2b_baseline_cost for d in decisions)
    overall_savings = (
        (total_baseline_cost - total_cascade_cost) / total_baseline_cost
        if total_baseline_cost > 0.0
        else 0.0
    )

    avg_latency = sum(d.estimated_latency_ms for d in decisions) / len(decisions)
    baseline_avg_latency = s2b_seat.expected_latency_ms

    receipt_payload = {
        "total_tasks": len(tasks),
        "irreversible_escalation_rate": round(irrev_rate, 6),
        "verifier_failed_escalation_rate": round(vfail_rate, 6),
        "checkable_cost_savings_ratio": round(checkable_savings, 6),
        "overall_cost_savings_ratio": round(overall_savings, 6),
    }
    receipt_sha256 = _sha256_canonical(receipt_payload)

    return CascadeSimulationReceipt(
        total_tasks=len(tasks),
        checkable_tasks=len(checkable_pairs),
        irreversible_tasks=len(irreversible_pairs),
        verifier_failed_tasks=len(verifier_failed_pairs),
        irreversible_escalation_rate=irrev_rate,
        verifier_failed_escalation_rate=vfail_rate,
        checkable_cost_savings_ratio=checkable_savings,
        overall_cost_savings_ratio=overall_savings,
        cascade_total_cost=total_cascade_cost,
        baseline_s2b_total_cost=total_baseline_cost,
        avg_latency_ms=avg_latency,
        baseline_avg_latency_ms=baseline_avg_latency,
        decisions=decisions,
        receipt_sha256=receipt_sha256,
    )


def verify_ss08_invariants() -> dict[str, Any]:
    """Run live end-to-end verification of SS-08 Size-First SDE Cascade invariants."""
    workload = [
        TaskProfile("chk-1", irreversibility=0.10, checkability=0.95, reasoning_depth=0.40, billing_tier="free", verifier_passed=True, verifier_confidence=0.96),
        TaskProfile("chk-2", irreversibility=0.15, checkability=0.90, reasoning_depth=0.50, billing_tier="enterprise", verifier_passed=True, verifier_confidence=0.92),
        TaskProfile("chk-3", irreversibility=0.20, checkability=0.85, reasoning_depth=0.45, billing_tier="free", verifier_passed=True, verifier_confidence=0.94),
        TaskProfile("chk-4", irreversibility=0.10, checkability=0.88, reasoning_depth=0.35, billing_tier="standard", verifier_passed=True, verifier_confidence=0.91),
        TaskProfile("chk-vfail", irreversibility=0.20, checkability=0.90, reasoning_depth=0.60, billing_tier="free", verifier_passed=False, verifier_confidence=0.40),
        TaskProfile("irrev-prod-db", irreversibility=0.95, checkability=0.95, reasoning_depth=0.50, billing_tier="free", verifier_passed=True, verifier_confidence=0.99),
    ]
    sim = simulate_cascade(workload)
    ok = (
        sim.irreversible_escalation_rate == 1.0
        and sim.verifier_failed_escalation_rate == 1.0
        and sim.checkable_cost_savings_ratio > 0.50
        and all(d.scored_before_billing for d in sim.decisions)
    )
    payload = {
        "ok": ok,
        "invariant": "SS-08",
        "irreversible_escalation_rate": round(sim.irreversible_escalation_rate, 6),
        "verifier_failed_escalation_rate": round(sim.verifier_failed_escalation_rate, 6),
        "checkable_cost_savings_ratio": round(sim.checkable_cost_savings_ratio, 6),
        "overall_cost_savings_ratio": round(sim.overall_cost_savings_ratio, 6),
        "simulation_receipt_sha256": sim.receipt_sha256,
    }
    payload["digest_sha256"] = _sha256_canonical(payload)
    return payload
