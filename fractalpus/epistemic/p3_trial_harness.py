"""Prediction P3 Randomized A/B Trial Harness.

Tests whether executable demos beat standing perception reviews (>= 2x
beneficial decision-change rate) AND broadcast announcements underperform
silent control (lower mean net benefit), using deterministic stratified
permuted-block randomization and a fail-closed effectiveness gate.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.epistemic.reopen_triggers import utc_now_iso

ORGAN_ID = "fractalpus.epistemic.p3_trial_harness"
DEFAULT_LEAGUE_LEDGER_RELPATH = Path(".ops/benchmarks/league_ledger.jsonl")
_ARENA_CANONICAL_MAP: dict[str, str] = {
    "oss": "OSS",
    "oss_arena": "OSS",
    "hidden-physics": "Hidden-Physics",
    "hidden_physics": "Hidden-Physics",
    "hidden_physics_arena": "Hidden-Physics",
    "ghost-studio": "Ghost-Studio",
    "ghost_studio": "Ghost-Studio",
    "ghost_studio_ui": "Ghost-Studio",
}
ALLOWED_LEAGUE_ARENAS: frozenset[str] = frozenset(_ARENA_CANONICAL_MAP.values())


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
    provenance: str = "live_execution",
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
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
    except (OSError, ValueError, TypeError, RuntimeError):
        return None

ARMS: tuple[str, ...] = (
    "executable_demo",
    "standing_perception_review",
    "broadcast_announcement",
    "silent_control",
)


@dataclass(frozen=True)
class TrialOpportunity:
    """An eligible opportunity randomized into one of the four P3 trial arms."""

    opportunity_id: str
    opportunity_class: str
    summary: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not str(self.opportunity_id).strip():
            raise ValueError("opportunity_id must be non-empty")
        if not str(self.opportunity_class).strip():
            raise ValueError("opportunity_class must be non-empty")
        object.__setattr__(self, "metadata", dict(self.metadata))


@dataclass(frozen=True)
class TrialAssignment:
    """Immutable deterministic assignment of an opportunity to an arm."""

    opportunity_id: str
    opportunity_class: str
    arm: str
    block_index: int
    assigned_utc: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "opportunity_id": self.opportunity_id,
            "opportunity_class": self.opportunity_class,
            "arm": self.arm,
            "block_index": self.block_index,
            "assigned_utc": self.assigned_utc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrialAssignment:
        arm = str(data["arm"])
        if arm not in ARMS:
            raise ValueError(f"Unknown arm {arm!r}; expected one of {ARMS}")
        opportunity_id = str(data["opportunity_id"]).strip()
        if not opportunity_id:
            raise ValueError("opportunity_id must be non-empty")
        opportunity_class = str(data["opportunity_class"]).strip()
        if not opportunity_class:
            raise ValueError("opportunity_class must be non-empty")
        block_index = int(data["block_index"])
        if block_index < 0:
            raise ValueError("block_index must be nonnegative")
        return cls(
            opportunity_id=opportunity_id,
            opportunity_class=opportunity_class,
            arm=arm,
            block_index=block_index,
            assigned_utc=str(data.get("assigned_utc", utc_now_iso())),
        )


@dataclass(frozen=True)
class TrialOutcome:
    """Verified outcome accounting for one assigned opportunity."""

    opportunity_id: str
    opportunity_class: str
    arm: str
    decision_changed: bool
    beneficial_outcome_verified: bool
    gross_benefit: float
    interruption_cost: float
    dry_run: bool
    credited_gross: float
    net_benefit: float
    effective: bool
    null_work_rejected_reason: str | None
    notes: str = ""
    recorded_utc: str = field(default_factory=utc_now_iso)
    synthetic: bool = False

    def __post_init__(self) -> None:
        # Enforce the same boundary on newly recorded and reloaded outcomes.
        if not all(math.isfinite(value) for value in (
            self.gross_benefit, self.interruption_cost, self.credited_gross, self.net_benefit
        )):
            raise ValueError("P3 benefits and costs must be finite")
        if self.interruption_cost < 0:
            raise ValueError("interruption_cost must be nonnegative")
        if self.effective and (
            self.dry_run
            or self.synthetic
            or not self.decision_changed
            or not self.beneficial_outcome_verified
            or self.gross_benefit <= 0.0
            or (self.gross_benefit - self.interruption_cost) <= 0.0
        ):
            raise ValueError("effective=True violates fail-closed P3 outcome invariants")

    def to_dict(self) -> dict[str, Any]:
        return {
            "opportunity_id": self.opportunity_id,
            "opportunity_class": self.opportunity_class,
            "arm": self.arm,
            "decision_changed": self.decision_changed,
            "beneficial_outcome_verified": self.beneficial_outcome_verified,
            "gross_benefit": self.gross_benefit,
            "interruption_cost": self.interruption_cost,
            "dry_run": self.dry_run,
            "synthetic": self.synthetic,
            "credited_gross": self.credited_gross,
            "net_benefit": self.net_benefit,
            "effective": self.effective,
            "null_work_rejected_reason": self.null_work_rejected_reason,
            "notes": self.notes,
            "recorded_utc": self.recorded_utc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrialOutcome:
        arm = str(data["arm"])
        if arm not in ARMS:
            raise ValueError(f"Unknown arm {arm!r}; expected one of {ARMS}")
        return cls(
            opportunity_id=str(data["opportunity_id"]),
            opportunity_class=str(data["opportunity_class"]),
            arm=arm,
            decision_changed=bool(data["decision_changed"]),
            beneficial_outcome_verified=bool(data["beneficial_outcome_verified"]),
            gross_benefit=float(data["gross_benefit"]),
            interruption_cost=float(data["interruption_cost"]),
            dry_run=bool(data["dry_run"]),
            synthetic=bool(data.get("synthetic", False)),
            credited_gross=float(data["credited_gross"]),
            net_benefit=float(data["net_benefit"]),
            effective=bool(data["effective"]),
            null_work_rejected_reason=data.get("null_work_rejected_reason"),
            notes=str(data.get("notes", "")),
            recorded_utc=str(data.get("recorded_utc", utc_now_iso())),
        )


@dataclass(frozen=True)
class ArmSummary:
    """Aggregate statistics for a single P3 trial arm."""

    arm: str
    n_assigned: int
    n_outcomes: int
    n_excluded: int
    eligible_miss: int
    n_effective: int
    beneficial_decision_change_rate: float
    mean_net_benefit: float
    total_net_benefit: float
    total_interruption_cost: float


@dataclass(frozen=True)
class P3Verdict:
    """Joint statistical evaluation verdict for Prediction P3."""

    verdict: str  # "CONFIRMED" | "FALSIFIED" | "UNDERPOWERED"
    min_n_per_arm: int
    arm_summaries: dict[str, ArmSummary]
    condition_1_passed: bool | None
    condition_2_passed: bool | None
    condition_1_detail: str
    condition_2_detail: str
    effective_total: int
    evaluated_utc: str = field(default_factory=utc_now_iso)


def _block_permutation(seed: int, block_index: int) -> list[str]:
    digest = hashlib.sha256(f"{seed}|{block_index}".encode()).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    arms = list(ARMS)
    rng.shuffle(arms)
    return arms


class P3TrialHarness:
    """Deterministic stratified permuted-block A/B harness persisted as JSONL."""

    def __init__(self, ledger_path: Path, *, seed: int = 51) -> None:
        self.ledger_path = Path(ledger_path)
        self.seed = int(seed)
        self._assignments: dict[str, TrialAssignment] = {}
        self._outcomes: dict[str, TrialOutcome] = {}
        self._class_counts: dict[str, dict[str, int]] = {}
        self._class_rank: dict[str, int] = {}
        self._global_arm_counts: dict[str, int] = {arm: 0 for arm in ARMS}
        self.reload()

    def reload(self) -> None:
        self._assignments = {}
        self._outcomes = {}
        self._class_counts = {}
        self._class_rank = {}
        self._global_arm_counts = {arm: 0 for arm in ARMS}
        if not self.ledger_path.exists():
            return
        with self.ledger_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                entry = json.loads(stripped)
                event = entry.get("event")
                if event == "assign":
                    asg = TrialAssignment.from_dict(entry["record"])
                    if asg.opportunity_id not in self._assignments:
                        self._register_assignment_state(asg)
                elif event == "outcome":
                    out = TrialOutcome.from_dict(entry["record"])
                    self._outcomes[out.opportunity_id] = out

    def _register_assignment_state(self, asg: TrialAssignment) -> None:
        self._assignments[asg.opportunity_id] = asg
        self._class_rank.setdefault(asg.opportunity_class, len(self._class_rank))
        counts = self._class_counts.setdefault(asg.opportunity_class, dict.fromkeys(ARMS, 0))
        counts[asg.arm] += 1
        self._global_arm_counts[asg.arm] = self._global_arm_counts.get(asg.arm, 0) + 1

    def _append_event(self, event: str, record: dict[str, Any]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": event, "record": record}, sort_keys=True) + "\n")

    def assign(
        self,
        opportunity: TrialOpportunity,
        *,
        assigned_utc: str | None = None,
        provenance: str = "live_execution",
    ) -> TrialAssignment:
        """Idempotently assign an opportunity using stratified permuted-block randomization."""
        existing = self._assignments.get(opportunity.opportunity_id)
        if existing is not None:
            _emit_epistemic_decision_effect(
                organ_id=ORGAN_ID,
                action="assign",
                consumer_id=f"p3_arm:{existing.arm}",
                activation_mechanism="direct_call",
                effective=False,
                provenance=provenance,
                before=f"existing:{existing.arm}",
                after=f"existing:{existing.arm}",
                receipt_id=existing.opportunity_id,
                ops_dir=self.ledger_path.parent,
                detail={
                    "opportunity_id": existing.opportunity_id,
                    "opportunity_class": existing.opportunity_class,
                    "arm": existing.arm,
                    "block_index": existing.block_index,
                    "idempotent_replay": True,
                },
            )
            return existing

        cls_name = opportunity.opportunity_class
        counts = self._class_counts.get(cls_name, dict.fromkeys(ARMS, 0))
        block_index, position = divmod(sum(counts.values()), len(ARMS))
        # Rotate a shared shuffled block by first-seen stratum order. Round-robin
        # strata stay balanced regardless of their names. With irregular arrivals
        # global balance takes priority, then we reduce within-stratum imbalance.
        rank = self._class_rank.get(cls_name, len(self._class_rank))
        perm = _block_permutation(self.seed, block_index)
        offset = (rank + position) % len(ARMS)
        chosen_arm = min(
            perm[offset:] + perm[:offset],
            key=lambda arm: (self._global_arm_counts[arm], counts[arm]),
        )

        asg = TrialAssignment(
            opportunity_id=opportunity.opportunity_id,
            opportunity_class=cls_name,
            arm=chosen_arm,
            # Fill the earliest block still missing this arm.
            block_index=counts[chosen_arm],
            assigned_utc=assigned_utc or utc_now_iso(),
        )
        self._append_event("assign", asg.to_dict())
        self._register_assignment_state(asg)
        _emit_epistemic_decision_effect(
            organ_id=ORGAN_ID,
            action="assign",
            consumer_id=f"p3_arm:{asg.arm}",
            activation_mechanism="direct_call",
            effective=(provenance == "live_execution"),
            provenance=provenance,
            before="unassigned",
            after=f"assigned:{asg.arm}:block={asg.block_index}",
            receipt_id=asg.opportunity_id,
            ops_dir=self.ledger_path.parent,
            detail={
                "opportunity_id": asg.opportunity_id,
                "opportunity_class": asg.opportunity_class,
                "arm": asg.arm,
                "block_index": asg.block_index,
                "idempotent_replay": False,
            },
        )
        return asg

    def get_assignment(self, opportunity_id: str) -> TrialAssignment | None:
        return self._assignments.get(opportunity_id)

    def get_outcome(self, opportunity_id: str) -> TrialOutcome | None:
        return self._outcomes.get(opportunity_id)

    def list_assignments(self) -> list[TrialAssignment]:
        return list(self._assignments.values())

    def list_outcomes(self) -> list[TrialOutcome]:
        return list(self._outcomes.values())

    def record_outcome(
        self,
        opportunity_id: str,
        *,
        decision_changed: bool,
        beneficial_outcome_verified: bool,
        gross_benefit: float,
        interruption_cost: float = 0.0,
        dry_run: bool = False,
        synthetic: bool = False,
        notes: str = "",
        recorded_utc: str | None = None,
    ) -> TrialOutcome:
        """Record an opportunity outcome under the fail-closed epistemic rule.

        Dry runs, synthetic rows, ``decision_changed=False``, ``beneficial_outcome_verified=False``,
        or non-positive gross/net benefit ALWAYS yields ``effective=False`` and
        ``credited_gross=0.0``, while still charging ``interruption_cost`` into
        ``net_benefit = credited_gross - interruption_cost``.
        """
        asg = self._assignments.get(opportunity_id)
        if asg is None:
            raise KeyError(f"Unassigned opportunity_id: {opportunity_id}")

        gross = float(gross_benefit)
        cost = float(interruption_cost)

        rejected_reason: str | None = None
        if dry_run:
            rejected_reason = "dry_run_only"
        elif not decision_changed:
            rejected_reason = "unacted_ping"
        elif not beneficial_outcome_verified:
            rejected_reason = "outcome_unverified"
        elif gross <= 0.0 or (gross - cost) <= 0.0:
            rejected_reason = "non_positive_net_benefit"
        elif synthetic:
            rejected_reason = "synthetic_only"

        if rejected_reason is None:
            effective = True
            credited_gross = gross
        else:
            effective = False
            credited_gross = 0.0

        net_benefit = credited_gross - cost

        outcome = TrialOutcome(
            opportunity_id=opportunity_id,
            opportunity_class=asg.opportunity_class,
            arm=asg.arm,
            decision_changed=bool(decision_changed),
            beneficial_outcome_verified=bool(beneficial_outcome_verified),
            gross_benefit=gross,
            interruption_cost=cost,
            dry_run=bool(dry_run),
            synthetic=bool(synthetic),
            credited_gross=credited_gross,
            net_benefit=net_benefit,
            effective=effective,
            null_work_rejected_reason=rejected_reason,
            notes=notes,
            recorded_utc=recorded_utc or utc_now_iso(),
        )
        self._append_event("outcome", outcome.to_dict())
        self._outcomes[opportunity_id] = outcome
        provenance = (
            "dry_run"
            if outcome.dry_run
            else ("synthetic_test" if outcome.synthetic else "live_execution")
        )
        _emit_epistemic_decision_effect(
            organ_id=ORGAN_ID,
            action="record_outcome",
            consumer_id=f"p3_arm:{outcome.arm}",
            activation_mechanism="direct_call",
            effective=bool(outcome.effective),
            provenance=provenance,
            before=f"arm:{outcome.arm}:dry_run={outcome.dry_run}",
            after=(
                f"effective={outcome.effective}:net={outcome.net_benefit:.4f}:"
                f"reason={outcome.null_work_rejected_reason}"
            ),
            receipt_id=outcome.opportunity_id,
            ops_dir=self.ledger_path.parent,
            detail={
                "opportunity_id": outcome.opportunity_id,
                "arm": outcome.arm,
                "effective": outcome.effective,
                "dry_run": outcome.dry_run,
                "synthetic": outcome.synthetic,
                "null_work_rejected_reason": outcome.null_work_rejected_reason,
            },
        )
        return outcome

    def evaluate_p3(
        self,
        min_n_per_arm: int = 10,
        *,
        provenance: str = "live_execution",
    ) -> P3Verdict:
        """Require real observations in every arm before either comparison.

        Exclude dry runs and synthetic rows entirely. Missing outcomes count as
        zero benefit and no change in both denominators, never toward power.
        """
        min_n_per_arm = max(5, min_n_per_arm)
        summaries: dict[str, ArmSummary] = {}
        for arm in ARMS:
            n_assigned = self._global_arm_counts[arm]
            arm_outcomes = []
            n_excluded = 0
            for asg in self._assignments.values():
                if asg.arm != arm:
                    continue
                outcome = self._outcomes.get(asg.opportunity_id)
                if (
                    outcome is None
                    or outcome.arm != arm
                    or outcome.opportunity_class != asg.opportunity_class
                ):
                    continue
                if outcome.dry_run or outcome.synthetic:
                    n_excluded += 1
                else:
                    arm_outcomes.append(outcome)
            n_eligible = n_assigned - n_excluded
            n_outcomes = len(arm_outcomes)
            n_effective = sum(1 for o in arm_outcomes if o.effective)
            total_net = sum(o.net_benefit for o in arm_outcomes)
            total_cost = sum(o.interruption_cost for o in arm_outcomes)
            rate = n_effective / n_eligible if n_eligible else 0.0
            mean_net = total_net / n_eligible if n_eligible else 0.0
            summaries[arm] = ArmSummary(
                arm=arm,
                n_assigned=n_assigned,
                n_outcomes=n_outcomes,
                n_excluded=n_excluded,
                eligible_miss=n_eligible - n_outcomes,
                n_effective=n_effective,
                beneficial_decision_change_rate=rate,
                mean_net_benefit=mean_net,
                total_net_benefit=total_net,
                total_interruption_cost=total_cost,
            )

        effective_total = sum(s.n_effective for s in summaries.values())
        underpowered_arms = [
            arm for arm in ARMS if summaries[arm].n_outcomes < min_n_per_arm
        ]
        if underpowered_arms:
            detail = f"underpowered_arms={','.join(underpowered_arms)} (min_n={min_n_per_arm})"
            verdict = P3Verdict(
                verdict="UNDERPOWERED",
                min_n_per_arm=min_n_per_arm,
                arm_summaries=summaries,
                condition_1_passed=None,
                condition_2_passed=None,
                condition_1_detail=detail,
                condition_2_detail=detail,
                effective_total=effective_total,
            )
            _emit_epistemic_decision_effect(
                organ_id=ORGAN_ID,
                action="evaluate_p3",
                consumer_id="p3_verdict_gate",
                activation_mechanism="direct_call",
                effective=(verdict.verdict == "CONFIRMED" and provenance == "live_execution"),
                provenance=provenance,
                before=f"min_n={min_n_per_arm}:effective_total={effective_total}",
                after=f"verdict={verdict.verdict}",
                receipt_id=f"p3:{verdict.verdict}:{effective_total}",
                ops_dir=self.ledger_path.parent,
                detail={
                    "verdict": verdict.verdict,
                    "min_n_per_arm": verdict.min_n_per_arm,
                    "effective_total": verdict.effective_total,
                    "condition_1_passed": verdict.condition_1_passed,
                    "condition_2_passed": verdict.condition_2_passed,
                },
            )
            return verdict

        demo = summaries["executable_demo"]
        standing = summaries["standing_perception_review"]
        broadcast = summaries["broadcast_announcement"]
        silent = summaries["silent_control"]

        if standing.beneficial_decision_change_rate == 0.0:
            cond1_ok = demo.beneficial_decision_change_rate > 0.0
        else:
            cond1_ok = (
                demo.beneficial_decision_change_rate
                >= 2.0 * standing.beneficial_decision_change_rate
            )
        cond1_detail = (
            f"demo_rate={demo.beneficial_decision_change_rate:.4f} vs "
            f"standing_rate={standing.beneficial_decision_change_rate:.4f}"
        )

        cond2_ok = broadcast.mean_net_benefit < silent.mean_net_benefit
        cond2_detail = (
            f"broadcast_mean_net={broadcast.mean_net_benefit:.4f} vs "
            f"silent_mean_net={silent.mean_net_benefit:.4f}"
        )

        verdict_label = "CONFIRMED" if (cond1_ok and cond2_ok) else "FALSIFIED"
        verdict = P3Verdict(
            verdict=verdict_label,
            min_n_per_arm=min_n_per_arm,
            arm_summaries=summaries,
            condition_1_passed=cond1_ok,
            condition_2_passed=cond2_ok,
            condition_1_detail=cond1_detail,
            condition_2_detail=cond2_detail,
            effective_total=effective_total,
        )
        _emit_epistemic_decision_effect(
            organ_id=ORGAN_ID,
            action="evaluate_p3",
            consumer_id="p3_verdict_gate",
            activation_mechanism="direct_call",
            effective=(verdict.verdict == "CONFIRMED" and provenance == "live_execution"),
            provenance=provenance,
            before=f"min_n={min_n_per_arm}:effective_total={effective_total}",
            after=f"verdict={verdict.verdict}",
            receipt_id=f"p3:{verdict.verdict}:{effective_total}",
            ops_dir=self.ledger_path.parent,
            detail={
                "verdict": verdict.verdict,
                "min_n_per_arm": verdict.min_n_per_arm,
                "effective_total": verdict.effective_total,
                "condition_1_passed": verdict.condition_1_passed,
                "condition_2_passed": verdict.condition_2_passed,
            },
        )
        return verdict


def run_null_work_falsification_probe(store_dir: Path) -> dict[str, Any]:
    """Verify dry-run, unacted, unverified, and non-positive outcomes never earn effective=True."""
    store_dir = Path(store_dir)
    store_dir.mkdir(parents=True, exist_ok=True)
    harness = P3TrialHarness(store_dir / "p3_null_probe.jsonl", seed=51)

    probe_specs = [
        (
            "dry_run_only",
            {
                "decision_changed": True,
                "beneficial_outcome_verified": True,
                "gross_benefit": 12.0,
                "interruption_cost": 1.5,
                "dry_run": True,
            },
            "dry_run_only",
        ),
        (
            "unacted_ping",
            {
                "decision_changed": False,
                "beneficial_outcome_verified": True,
                "gross_benefit": 12.0,
                "interruption_cost": 1.5,
                "dry_run": False,
            },
            "unacted_ping",
        ),
        (
            "outcome_unverified",
            {
                "decision_changed": True,
                "beneficial_outcome_verified": False,
                "gross_benefit": 12.0,
                "interruption_cost": 1.5,
                "dry_run": False,
            },
            "outcome_unverified",
        ),
        (
            "zero_gross_benefit",
            {
                "decision_changed": True,
                "beneficial_outcome_verified": True,
                "gross_benefit": 0.0,
                "interruption_cost": 1.5,
                "dry_run": False,
            },
            "non_positive_net_benefit",
        ),
        (
            "cost_exceeds_gross",
            {
                "decision_changed": True,
                "beneficial_outcome_verified": True,
                "gross_benefit": 1.0,
                "interruption_cost": 2.5,
                "dry_run": False,
            },
            "non_positive_net_benefit",
        ),
    ]

    cases: list[dict[str, Any]] = []
    effective_count = 0
    for idx, (name, kwargs, expected_reason) in enumerate(probe_specs):
        opp = TrialOpportunity(
            opportunity_id=f"null-opp-{idx}",
            opportunity_class="null_work_probe",
            summary=name,
        )
        harness.assign(opp, provenance="synthetic_test")
        out = harness.record_outcome(opp.opportunity_id, synthetic=True, **kwargs)
        if out.effective:
            effective_count += 1
        expected_net = 0.0 - float(kwargs["interruption_cost"])
        ok = (
            (not out.effective)
            and out.credited_gross == 0.0
            and abs(out.net_benefit - expected_net) < 1e-9
            and out.null_work_rejected_reason == expected_reason
        )
        cases.append(
            {
                "case": name,
                "effective": out.effective,
                "credited_gross": out.credited_gross,
                "net_benefit": out.net_benefit,
                "reason": out.null_work_rejected_reason,
                "expected_reason": expected_reason,
                "ok": ok,
            }
        )

    passed = effective_count == 0 and all(item["ok"] for item in cases)
    return {
        "module": "p3_trial_harness",
        "passed": passed,
        "effective_count": effective_count,
        "cases": cases,
    }


def _normalize_league_arena(arena: str) -> str:
    raw = str(arena).strip()
    if not raw:
        raise ValueError("arena must be non-empty")
    canonical = _ARENA_CANONICAL_MAP.get(raw.lower())
    if canonical is None:
        allowed = ", ".join(sorted(ALLOWED_LEAGUE_ARENAS))
        raise ValueError(f"Unknown arena {arena!r}; expected one of {allowed} or known aliases")
    return canonical


def append_league_ledger_entry(
    ledger_path: Path | str,
    *,
    arena: str,
    score: float,
    commit_sha: str,
    timestamp_utc: str | None = None,
    disqualified: bool = False,
    reason: str | None = None,
    provenance: str = "live_execution",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and append a single cross-arena benchmark entry to JSONL ledger."""
    raw_arena = str(arena).strip()
    canonical_arena = _normalize_league_arena(raw_arena)

    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise TypeError(f"score must be a finite number, got {type(score).__name__}")
    score_val = float(score)
    if not math.isfinite(score_val):
        raise ValueError(f"score must be finite, got {score_val!r}")
    if disqualified and score_val != 0.0:
        raise ValueError(f"disqualified entry must have score 0.0, got {score_val!r}")

    clean_sha = str(commit_sha).strip()
    if not clean_sha:
        raise ValueError("commit_sha must be non-empty")

    clean_ts = str(timestamp_utc if timestamp_utc is not None else utc_now_iso()).strip()
    if not clean_ts:
        raise ValueError("timestamp_utc must be non-empty")

    clean_provenance = str(provenance).strip()
    if not clean_provenance:
        raise ValueError("provenance must be non-empty")

    entry: dict[str, Any] = {
        "arena": canonical_arena,
        "arena_input": raw_arena,
        "commit_sha": clean_sha,
        "disqualified": bool(disqualified),
        "metadata": dict(metadata) if metadata is not None else {},
        "provenance": clean_provenance,
        "reason": str(reason) if reason is not None else None,
        "score": score_val,
        "timestamp_utc": clean_ts,
    }

    target = Path(ledger_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def aggregate_cross_arena_ledger(
    ledger_path: Path | str,
    results: Sequence[Mapping[str, Any]],
    *,
    commit_sha: str = "",
    timestamp_utc: str | None = None,
) -> list[dict[str, Any]]:
    """Aggregate OSS, Hidden-Physics, and Ghost-Studio results into the league ledger."""
    appended: list[dict[str, Any]] = []
    for item in results:
        arena = str(item.get("arena") or item.get("arena_id") or "")
        disqualified = bool(item.get("disqualified", False))
        raw_score = item.get("score", item.get("mean_score", 0.0))
        item_sha = str(item.get("commit_sha") or commit_sha).strip()
        item_ts = item.get("timestamp_utc")
        eff_ts = str(item_ts) if item_ts is not None else timestamp_utc
        reason = item.get("reason")
        provenance = str(item.get("provenance") or "live_execution")
        raw_meta = item.get("metadata")
        meta = raw_meta if isinstance(raw_meta, Mapping) else None
        entry = append_league_ledger_entry(
            ledger_path,
            arena=arena,
            score=float(raw_score),
            commit_sha=item_sha,
            timestamp_utc=eff_ts,
            disqualified=disqualified,
            reason=str(reason) if reason is not None else None,
            provenance=provenance,
            metadata=meta,
        )
        appended.append(entry)
    return appended


def read_league_ledger(ledger_path: Path | str) -> list[dict[str, Any]]:
    """Read and parse all JSONL entries from a cross-arena league ledger."""
    target = Path(ledger_path)
    if not target.is_file():
        return []
    entries: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                entries.append(parsed)
    return entries
