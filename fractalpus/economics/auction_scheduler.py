"""Continuous Value-Per-Dollar-Per-Conflict-Cone Auction Scheduler.

Replaces static wave batching with continuous asynchronous slot-release clearing
for ``#unlimited`` swarms: every available compute slot claims the highest-value
disjoint, dependency-ready task immediately with zero serial wave barriers.

Concurrency is governed strictly by:
- Disjoint conflict cones (glob prefixes/wildcards + optional AST symbols)
- Real task dependency DAGs
- Live host resource telemetry (free RAM, CPU headroom, remaining budget, HTTP 429)
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
import fnmatch
import os
import pathlib
import time
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.economics.pareto_bandit import (
    ParetoBandit,
    TradeoffVector,
    parse_tradeoff_vector,
    resolve_economics_provenance,
)
from fractalpus import jev_adapter

__all__ = [
    "ActiveLease",
    "BidScore",
    "ConflictCone",
    "ContinuousAuctionScheduler",
    "HOSTED_JEV_ENDPOINT",
    "HostResourceTelemetry",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "TaskBid",
    "bid_from_dict",
    "estimate_bid_jev_overhead_usd",
    "lease_to_dict",
    "refine_bid_urgency_with_jev",
    "score_to_dict",
    "telemetry_from_dict",
]

_WILDCARD_CHARS = ("*", "?", "[")


def _emit_auction_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    resolved_provenance = resolve_economics_provenance(provenance)
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.economics.auction_scheduler"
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
        "provenance": resolved_provenance,
        "crash_count": 1 if crashed else 0,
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
            phase=f"economics:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=resolved_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _normalize_glob(pattern: str) -> str:
    norm = pattern.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    while "//" in norm:
        norm = norm.replace("//", "/")
    return norm.rstrip("/") if norm != "/" else norm


def _static_prefix(pattern: str) -> str:
    """Return the longest directory/path prefix before any wildcard token."""
    parts = pattern.split("/")
    prefix_parts: list[str] = []
    for part in parts:
        if any(ch in part for ch in _WILDCARD_CHARS):
            break
        prefix_parts.append(part)
    return "/".join(prefix_parts)


def _has_wildcard(pattern: str) -> bool:
    return any(ch in pattern for ch in _WILDCARD_CHARS)


def _path_is_under(path: str, prefix: str) -> bool:
    if not prefix:
        return True
    return path == prefix or path.startswith(prefix + "/")


def globs_overlap(glob_a: str, glob_b: str) -> bool:
    """Return True if two glob/path patterns can match a common file."""
    a = _normalize_glob(glob_a)
    b = _normalize_glob(glob_b)
    if not a or not b:
        return False
    if a == b:
        return True
    if a in ("**", "*") or b in ("**", "*"):
        return True

    # Direct fnmatch in either direction handles concrete path vs wildcard.
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True

    # Handle `dir/**` recursive prefix containment explicitly.
    for pat, other in ((a, b), (b, a)):
        if pat.endswith("/**"):
            base = pat[:-3]
            if _path_is_under(other, base) or _path_is_under(_static_prefix(other), base):
                return True

    # If neither has wildcards, they only overlap if one is a directory prefix of the other.
    a_wild = _has_wildcard(a)
    b_wild = _has_wildcard(b)
    if not a_wild and not b_wild:
        return _path_is_under(a, b) or _path_is_under(b, a)

    # Compare static prefixes when wildcards are present.
    pref_a = _static_prefix(a)
    pref_b = _static_prefix(b)
    if not pref_a or not pref_b:
        return True
    if not (_path_is_under(pref_a, pref_b) or _path_is_under(pref_b, pref_a)):
        return False

    # Same-directory non-recursive wildcards (e.g. `src/*.py` vs `src/*.md`):
    # if both have no `**` and share the exact same parent directory, check suffix compatibility.
    if "**" not in a and "**" not in b:
        dir_a, _, leaf_a = a.rpartition("/")
        dir_b, _, leaf_b = b.rpartition("/")
        if dir_a == dir_b:
            if fnmatch.fnmatchcase(leaf_a, leaf_b) or fnmatch.fnmatchcase(leaf_b, leaf_a):
                return True
            # Disjoint extensions like `*.py` vs `*.md`
            if (
                leaf_a.startswith("*.")
                and leaf_b.startswith("*.")
                and not _has_wildcard(leaf_a[2:])
                and not _has_wildcard(leaf_b[2:])
                and leaf_a != leaf_b
            ):
                return False
        else:
            # Non-recursive wildcards in different directories cannot overlap.
            return False

    return True


def symbols_overlap(sym_a: str, sym_b: str) -> bool:
    """Return True if two dotted AST symbol identifiers overlap."""
    a = sym_a.strip()
    b = sym_b.strip()
    if not a or not b:
        return False
    return a == b or a.startswith(b + ".") or b.startswith(a + ".")


@dataclass(frozen=True, slots=True)
class ConflictCone:
    """Write-surface footprint of a candidate task (globs + optional AST symbols)."""

    owned_globs: tuple[str, ...] = ()
    ast_symbols: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "owned_globs",
            tuple(_normalize_glob(g) for g in self.owned_globs if str(g).strip()),
        )
        object.__setattr__(
            self,
            "ast_symbols",
            tuple(str(s).strip() for s in self.ast_symbols if str(s).strip()),
        )

    def overlap_score(self, other: ConflictCone) -> float:
        """Compute non-negative overlap intensity with another conflict cone.

        Returns ``0.0`` when strictly disjoint, or ``> 0.0`` proportional to
        the number of overlapping globs and AST symbols.
        """
        glob_hits = 0
        for g_a in self.owned_globs:
            if any(globs_overlap(g_a, g_b) for g_b in other.owned_globs):
                glob_hits += 1

        sym_hits = 0
        for s_a in self.ast_symbols:
            if any(symbols_overlap(s_a, s_b) for s_b in other.ast_symbols):
                sym_hits += 1

        if glob_hits == 0 and sym_hits == 0:
            return 0.0
        return float(glob_hits) + 0.5 * float(sym_hits)

    def overlaps(self, other: ConflictCone) -> bool:
        """Return True iff this cone intersects ``other``."""
        return self.overlap_score(other) > 0.0


@dataclass(frozen=True, slots=True)
class HostResourceTelemetry:
    """Live host resource signals governing admission (zero invented slot caps)."""

    free_ram_gb: float = 16.0
    min_ram_per_task_gb: float = 0.5
    cpu_headroom_pct: float = 100.0
    min_cpu_headroom_pct: float = 5.0
    budget_remaining_usd: float | None = None
    rate_limited_429: bool = False
    retry_after_seconds: float = 0.0


def estimate_bid_jev_overhead_usd(
    input_tokens: int = 0,
    output_tokens: int = 0,
    *,
    cache_hit: bool = False,
) -> float:
    """Estimate hosted Jev triage overhead using SSOT TypeSafe Std 2027 pricing."""
    if input_tokens <= 0 and output_tokens <= 0:
        return 0.0
    cost = estimate_hosted_jev_cost_usd(
        input_tokens,
        output_tokens,
        cache_hit=cache_hit,
    )
    return float(cost or 0.0)


@dataclass(frozen=True, slots=True)
class TaskBid:
    """Candidate task bid entering the continuous auction scheduler."""

    task_id: str
    expected_value: float
    estimated_cost_usd: float
    conflict_cone: ConflictCone = field(default_factory=ConflictCone)
    priority: float = 1.0
    dependencies: tuple[str, ...] = ()
    age_seconds: float = 0.0
    jev_urgency_score: float | None = None
    estimated_ram_gb: float = 0.5
    estimated_jev_input_tokens: int = 0
    estimated_jev_output_tokens: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    lane_level: str = "L3"
    candidate_arms: tuple[str, ...] = ()
    tradeoff_vector: TradeoffVector | None = None
    wait_cycles: int = 0

    def __post_init__(self) -> None:
        if not str(self.task_id).strip():
            raise ValueError("task_id must be a non-empty string")
        object.__setattr__(self, "dependencies", tuple(str(d) for d in self.dependencies))
        object.__setattr__(self, "lane_level", str(self.lane_level or "L3"))
        object.__setattr__(
            self,
            "candidate_arms",
            tuple(str(a) for a in self.candidate_arms if str(a).strip()),
        )
        object.__setattr__(self, "wait_cycles", max(0, int(self.wait_cycles)))

    @property
    def total_estimated_cost_usd(self) -> float:
        """Base task cost plus any hosted Jev triage overhead."""
        jev_overhead = estimate_bid_jev_overhead_usd(
            self.estimated_jev_input_tokens,
            self.estimated_jev_output_tokens,
        )
        return max(0.0, float(self.estimated_cost_usd)) + jev_overhead


@dataclass(frozen=True, slots=True)
class BidScore:
    """Computed auction score and eligibility diagnostics for a candidate bid."""

    task_id: str
    value_per_dollar_per_cone: float
    adjusted_value: float
    effective_cost_usd: float
    conflict_penalty: float
    aging_boost: float
    jev_urgency_multiplier: float
    blocked_by_dependencies: tuple[str, ...]
    overlapping_leases: tuple[str, ...]
    eligible: bool
    selected_arm: str | None = None
    marginal_voi: float = 0.0
    pareto_frontier_selected: bool = False
    starvation_boost: float = 1.0


@dataclass(frozen=True, slots=True)
class ActiveLease:
    """Active running lease granted by the continuous auction scheduler."""

    task_id: str
    bid: TaskBid
    claimed_at: float
    score: BidScore
    selected_arm: str | None = None
    marginal_voi: float = 0.0
    pareto_frontier_selected: bool = False
    starvation_boost: float = 1.0


def refine_bid_urgency_with_jev(bid: TaskBid) -> float | None:
    """Optionally refine bid urgency via hosted ``jev-1.16.0`` when configured.

    Falls back cleanly to ``bid.jev_urgency_score`` (deterministic) when
    ``JEV_API_KEY`` is unset or hosted Jev is unavailable.
    """
    if not jev_adapter.is_configured():
        return bid.jev_urgency_score
    try:
        state = {
            "task_id": bid.task_id,
            "expected_value": bid.expected_value,
            "estimated_cost_usd": bid.total_estimated_cost_usd,
            "priority": bid.priority,
            "age_seconds": bid.age_seconds,
            "owned_globs": list(bid.conflict_cone.owned_globs),
        }
        questions = [
            {
                "id": "high_urgency",
                "type": "noul",
                "instructions": (
                    "Is this engineering task high-urgency relative to its cost and age?"
                ),
            }
        ]
        decision = jev_adapter.ask_pack(
            state,
            questions,
            caller_scope="fractalpus.economics.auction_scheduler",
        )
        if getattr(decision, "status", None) == "ok":
            answers = getattr(decision, "answers", None) or {}
            raw = answers.get("high_urgency")
            if isinstance(raw, dict) and "prob" in raw:
                return max(0.0, min(1.0, float(raw["prob"])))
            if isinstance(raw, (int, float)):
                return max(0.0, min(1.0, float(raw)))
    except Exception:
        return bid.jev_urgency_score
    return bid.jev_urgency_score


class ContinuousAuctionScheduler:
    """Continuous Value-Per-Dollar-Per-Conflict-Cone Auction Scheduler.

    Supports asynchronous slot-release clearing (``claim_next``, ``release_lease``,
    ``clear_batch``) with zero serial wave barriers and zero invented slot caps.
    """

    def __init__(
        self,
        *,
        aging_half_life_seconds: float = 300.0,
        aging_weight: float = 0.5,
        cost_epsilon: float = 1e-6,
        conflict_penalty_weight: float = 1.0,
        use_jev_refinement: bool = False,
        completed_tasks: Iterable[str] = (),
        pareto_bandit: ParetoBandit | None = None,
        starvation_boost_per_cycle: float = 0.5,
        starvation_exponent: float = 1.5,
    ) -> None:
        if aging_half_life_seconds <= 0.0:
            raise ValueError("aging_half_life_seconds must be positive")
        if cost_epsilon <= 0.0:
            raise ValueError("cost_epsilon must be positive")
        self.aging_half_life_seconds = float(aging_half_life_seconds)
        self.aging_weight = float(aging_weight)
        self.cost_epsilon = float(cost_epsilon)
        self.conflict_penalty_weight = float(conflict_penalty_weight)
        self.use_jev_refinement = bool(use_jev_refinement)
        self.pareto_bandit = pareto_bandit
        self.starvation_boost_per_cycle = float(starvation_boost_per_cycle)
        self.starvation_exponent = float(starvation_exponent)

        self._pending: dict[str, TaskBid] = {}
        self._active: dict[str, ActiveLease] = {}
        self._completed: set[str] = set(str(t) for t in completed_tasks)

    @property
    def pending_bids(self) -> dict[str, TaskBid]:
        return dict(self._pending)

    @property
    def active_leases(self) -> dict[str, ActiveLease]:
        return dict(self._active)

    @property
    def completed_tasks(self) -> frozenset[str]:
        return frozenset(self._completed)

    def submit_bid(self, bid: TaskBid) -> None:
        """Add or update a candidate task bid in the auction pool."""
        if bid.task_id in self._active:
            raise ValueError(f"Task {bid.task_id!r} already holds an active lease")
        if bid.task_id in self._completed:
            return
        self._pending[bid.task_id] = bid

    def submit_bids(self, bids: Iterable[TaskBid]) -> None:
        """Add multiple candidate task bids."""
        for bid in bids:
            self.submit_bid(bid)

    def tick_aging(
        self,
        *,
        only_eligible: bool = True,
        exclude_task_id: str | None = None,
    ) -> int:
        """Increment ``wait_cycles`` on pending bids and return the count aged."""
        aged = 0
        for task_id, bid in list(self._pending.items()):
            if exclude_task_id is not None and task_id == exclude_task_id:
                continue
            if only_eligible and not self.score_bid(bid).eligible:
                continue
            self._pending[task_id] = replace(bid, wait_cycles=bid.wait_cycles + 1)
            aged += 1
        return aged

    def score_bid(
        self,
        bid: TaskBid,
        *,
        include_pending_contention: bool = False,
    ) -> BidScore:
        """Score a candidate bid by value-per-dollar-per-conflict-cone."""
        unmet_deps = tuple(d for d in bid.dependencies if d not in self._completed)

        overlapping_leases: list[str] = []
        active_penalty = 0.0
        for lease_id, lease in self._active.items():
            ov = bid.conflict_cone.overlap_score(lease.bid.conflict_cone)
            if ov > 0.0:
                overlapping_leases.append(lease_id)
                active_penalty += ov

        pending_penalty = 0.0
        if include_pending_contention:
            for other_id, other_bid in self._pending.items():
                if other_id == bid.task_id:
                    continue
                pending_penalty += 0.25 * bid.conflict_cone.overlap_score(
                    other_bid.conflict_cone
                )

        conflict_penalty = active_penalty + pending_penalty

        aging_boost = 1.0 + self.aging_weight * (
            max(0.0, float(bid.age_seconds)) / self.aging_half_life_seconds
        )
        starvation_boost = 1.0 + self.starvation_boost_per_cycle * (
            max(0, bid.wait_cycles) ** self.starvation_exponent
        )

        selected_arm: str | None = None
        marginal_voi = 0.0
        pareto_frontier_selected = False
        arm_cost_usd = 0.0
        if self.pareto_bandit is not None:
            if bid.candidate_arms:
                eligible_arms = [
                    a for a in bid.candidate_arms if a in self.pareto_bandit.arm_ids
                ]
            else:
                eligible_arms = list(self.pareto_bandit.arm_ids)
            if eligible_arms:
                decision = self.pareto_bandit.select_pareto_arm(
                    tradeoff_vector=bid.tradeoff_vector,
                    eligible_arms=eligible_arms,
                )
                selected_arm = decision.arm_id
                pareto_frontier_selected = True
                marginal_voi = self.pareto_bandit.compute_marginal_voi(
                    selected_arm,
                    expected_task_value=bid.expected_value,
                    tradeoff_vector=bid.tradeoff_vector,
                    eligible_arms=eligible_arms,
                )
                arm_cost_usd = self.pareto_bandit.get_arm(selected_arm).cost_mean_usd

        urgency = bid.jev_urgency_score
        if self.use_jev_refinement and urgency is None:
            urgency = refine_bid_urgency_with_jev(bid)

        if urgency is None:
            jev_multiplier = 1.0
        else:
            clamped = max(0.0, min(1.0, float(urgency)))
            jev_multiplier = 0.5 + clamped

        adjusted_value = (
            (max(0.0, float(bid.expected_value)) + marginal_voi)
            * max(0.01, float(bid.priority))
            * aging_boost
            * starvation_boost
            * jev_multiplier
        )
        effective_cost = max(self.cost_epsilon, bid.total_estimated_cost_usd + arm_cost_usd)
        value_per_dollar_per_cone = (
            adjusted_value
            / effective_cost
            / (1.0 + self.conflict_penalty_weight * conflict_penalty)
        )

        eligible = (len(unmet_deps) == 0) and (len(overlapping_leases) == 0)

        return BidScore(
            task_id=bid.task_id,
            value_per_dollar_per_cone=round(value_per_dollar_per_cone, 10),
            adjusted_value=round(adjusted_value, 10),
            effective_cost_usd=round(effective_cost, 10),
            conflict_penalty=round(conflict_penalty, 10),
            aging_boost=round(aging_boost, 10),
            jev_urgency_multiplier=round(jev_multiplier, 10),
            blocked_by_dependencies=unmet_deps,
            overlapping_leases=tuple(sorted(overlapping_leases, key=str)),
            eligible=eligible,
            selected_arm=selected_arm,
            marginal_voi=round(marginal_voi, 10),
            pareto_frontier_selected=pareto_frontier_selected,
            starvation_boost=round(starvation_boost, 10),
        )

    def rank_bids(self, *, include_pending_contention: bool = False) -> list[BidScore]:
        """Return all pending bids ranked deterministically by auction score."""
        scores = [
            self.score_bid(bid, include_pending_contention=include_pending_contention)
            for bid in self._pending.values()
        ]
        scores.sort(key=lambda s: (-s.value_per_dollar_per_cone, str(s.task_id)))
        return scores

    def can_admit(
        self,
        bid: TaskBid,
        telemetry: HostResourceTelemetry | None = None,
    ) -> tuple[bool, str | None]:
        """Check live host resource telemetry before granting a lease."""
        if telemetry is None:
            return True, None
        if telemetry.rate_limited_429 or telemetry.retry_after_seconds > 0.0:
            return False, "rate_limited_429"
        if telemetry.cpu_headroom_pct < telemetry.min_cpu_headroom_pct:
            return False, "insufficient_cpu_headroom"

        active_ram = sum(
            max(0.0, lease.bid.estimated_ram_gb) for lease in self._active.values()
        )
        needed_ram = max(telemetry.min_ram_per_task_gb, max(0.0, bid.estimated_ram_gb))
        if (telemetry.free_ram_gb - active_ram) < needed_ram:
            return False, "insufficient_ram"

        if telemetry.budget_remaining_usd is not None:
            active_cost = sum(
                lease.bid.total_estimated_cost_usd for lease in self._active.values()
            )
            if (active_cost + bid.total_estimated_cost_usd) > telemetry.budget_remaining_usd:
                return False, "insufficient_budget"

        return True, None

    def claim_next(
        self,
        telemetry: HostResourceTelemetry | None = None,
    ) -> ActiveLease | None:
        """Immediately claim the highest-scoring eligible, resource-admissible bid."""
        pending_before = len(self._pending)
        ranked = self.rank_bids()
        eligible_task_ids = [score.task_id for score in ranked if score.eligible]
        for score in ranked:
            if not score.eligible:
                continue
            bid = self._pending[score.task_id]
            ok, _reason = self.can_admit(bid, telemetry)
            if not ok:
                continue
            del self._pending[score.task_id]
            lease = ActiveLease(
                task_id=bid.task_id,
                bid=bid,
                claimed_at=time.time(),
                score=score,
                selected_arm=score.selected_arm,
                marginal_voi=score.marginal_voi,
                pareto_frontier_selected=score.pareto_frontier_selected,
                starvation_boost=score.starvation_boost,
            )
            self._active[bid.task_id] = lease
            for other_id in eligible_task_ids:
                if other_id != bid.task_id and other_id in self._pending:
                    other_bid = self._pending[other_id]
                    self._pending[other_id] = replace(
                        other_bid, wait_cycles=other_bid.wait_cycles + 1
                    )
            _emit_auction_decision_effect(
                action="claim_next",
                consumer_id="fractalpus.org_bus.slot_claimer",
                activation_mechanism=(
                    "fractalpus.economics.auction_scheduler:"
                    "ContinuousAuctionScheduler.claim_next"
                ),
                before=f"pending:{pending_before}",
                after=f"leased:{lease.task_id}",
                receipt_id=(
                    f"auction_claim:{lease.task_id}:"
                    f"{round(lease.score.value_per_dollar_per_cone, 6)}"
                ),
                effective=True,
                detail={
                    "task_id": lease.task_id,
                    "score": lease.score.value_per_dollar_per_cone,
                    "pending_before": pending_before,
                    "active_count": len(self._active),
                },
            )
            return lease
        if pending_before > 0:
            _emit_auction_decision_effect(
                action="claim_next",
                consumer_id="fractalpus.org_bus.slot_claimer",
                activation_mechanism=(
                    "fractalpus.economics.auction_scheduler:"
                    "ContinuousAuctionScheduler.claim_next"
                ),
                before=f"pending:{pending_before}",
                after="no_lease_claimed",
                receipt_id=f"auction_claim:none:pending={pending_before}",
                effective=False,
                detail={
                    "pending_before": pending_before,
                    "active_count": len(self._active),
                },
            )
        return None

    def clear_batch(
        self,
        telemetry: HostResourceTelemetry | None = None,
    ) -> list[ActiveLease]:
        """Continuously claim all disjoint, ready, resource-admissible bids."""
        pending_before = len(self._pending)
        claimed: list[ActiveLease] = []
        while True:
            lease = self.claim_next(telemetry)
            if lease is None:
                break
            claimed.append(lease)
        _emit_auction_decision_effect(
            action="clear_batch",
            consumer_id="fractalpus.org_bus.batch_dispatcher",
            activation_mechanism=(
                "fractalpus.economics.auction_scheduler:"
                "ContinuousAuctionScheduler.clear_batch"
            ),
            before=f"pending:{pending_before}",
            after=f"claimed:{len(claimed)}",
            receipt_id=(
                f"auction_clear:{len(claimed)}:"
                f"{','.join(str(lease.task_id) for lease in claimed[:5]) or 'none'}"
            ),
            effective=bool(claimed),
            detail={
                "claimed_count": len(claimed),
                "pending_before": pending_before,
                "pending_after": len(self._pending),
            },
        )
        return claimed

    def release_lease(
        self,
        task_id: str,
        *,
        completed: bool = True,
        requeue: bool = False,
        realized_quality: float | None = None,
        realized_cost_usd: float | None = None,
        realized_latency_ms: float | None = None,
        surrogate_reward: float | None = None,
    ) -> bool:
        """Release an active lease; immediately unblocks dependents and overlapping cones."""
        lease = self._active.pop(task_id, None)
        if lease is None:
            return False
        if (
            self.pareto_bandit is not None
            and lease.selected_arm is not None
            and (
                realized_quality is not None
                or realized_cost_usd is not None
                or realized_latency_ms is not None
                or surrogate_reward is not None
            )
        ):
            self.pareto_bandit.update(
                lease.selected_arm,
                direct_reward=realized_quality,
                surrogate_reward=surrogate_reward,
                cost_usd=0.0 if realized_cost_usd is None else realized_cost_usd,
                latency_ms=realized_latency_ms,
            )
        if completed:
            self._completed.add(task_id)
        elif requeue:
            self._pending[task_id] = lease.bid
        status_prefix = (
            "completed:"
            if completed
            else ("requeued:" if requeue else "released:")
        )
        _emit_auction_decision_effect(
            action="release_lease",
            consumer_id="fractalpus.org_bus.slot_claimer",
            activation_mechanism=(
                "fractalpus.economics.auction_scheduler:"
                "ContinuousAuctionScheduler.release_lease"
            ),
            before=f"active:{task_id}",
            after=f"{status_prefix}{task_id}",
            receipt_id=f"auction_release:{task_id}:completed={int(completed)}",
            effective=True,
            detail={
                "task_id": task_id,
                "completed": bool(completed),
                "requeue": bool(requeue),
            },
        )
        return True

    def status_snapshot(self) -> dict[str, Any]:
        """Return a deterministic JSON-serializable snapshot of scheduler state."""
        ranked = self.rank_bids()
        return {
            "pending_count": len(self._pending),
            "active_count": len(self._active),
            "completed_count": len(self._completed),
            "active_leases": [
                lease_to_dict(self._active[k]) for k in sorted(self._active, key=str)
            ],
            "completed_tasks": sorted(self._completed, key=str),
            "ranked_pending": [score_to_dict(s) for s in ranked],
        }


def bid_from_dict(raw: Mapping[str, Any]) -> TaskBid:
    """Deserialize a ``TaskBid`` from a JSON-compatible mapping."""
    cone_raw = raw.get("conflict_cone")
    if isinstance(cone_raw, Mapping):
        globs = tuple(str(g) for g in cone_raw.get("owned_globs", ()))
        symbols = tuple(str(s) for s in cone_raw.get("ast_symbols", ()))
    else:
        globs = tuple(str(g) for g in raw.get("owned_globs", ()))
        symbols = tuple(str(s) for s in raw.get("ast_symbols", ()))

    jev_urgency = raw.get("jev_urgency_score")
    tv_raw = raw.get("tradeoff_vector")
    if isinstance(tv_raw, TradeoffVector):
        tradeoff_vector: TradeoffVector | None = tv_raw
    elif isinstance(tv_raw, str) and tv_raw.strip():
        tradeoff_vector = parse_tradeoff_vector(tv_raw)
    elif isinstance(tv_raw, Mapping):
        tradeoff_vector = TradeoffVector(
            w_quality=float(tv_raw.get("w_quality", 0.6)),
            w_cost=float(tv_raw.get("w_cost", 0.25)),
            w_latency=float(tv_raw.get("w_latency", 0.15)),
        )
    elif isinstance(tv_raw, (list, tuple)) and len(tv_raw) == 3:
        tradeoff_vector = TradeoffVector(
            w_quality=float(tv_raw[0]),
            w_cost=float(tv_raw[1]),
            w_latency=float(tv_raw[2]),
        )
    else:
        tradeoff_vector = None
    return TaskBid(
        task_id=str(raw["task_id"]),
        expected_value=float(raw["expected_value"]),
        estimated_cost_usd=float(raw.get("estimated_cost_usd", 0.0)),
        conflict_cone=ConflictCone(owned_globs=globs, ast_symbols=symbols),
        priority=float(raw.get("priority", 1.0)),
        dependencies=tuple(str(d) for d in raw.get("dependencies", ())),
        age_seconds=float(raw.get("age_seconds", 0.0)),
        jev_urgency_score=None if jev_urgency is None else float(jev_urgency),
        estimated_ram_gb=float(raw.get("estimated_ram_gb", 0.5)),
        estimated_jev_input_tokens=int(raw.get("estimated_jev_input_tokens", 0)),
        estimated_jev_output_tokens=int(raw.get("estimated_jev_output_tokens", 0)),
        metadata=dict(raw.get("metadata") or {}),
        lane_level=str(raw.get("lane_level", "L3") or "L3"),
        candidate_arms=tuple(str(a) for a in raw.get("candidate_arms", ())),
        tradeoff_vector=tradeoff_vector,
        wait_cycles=max(0, int(raw.get("wait_cycles", 0))),
    )


def telemetry_from_dict(raw: Mapping[str, Any]) -> HostResourceTelemetry:
    """Deserialize ``HostResourceTelemetry`` from a JSON-compatible mapping."""
    budget = raw.get("budget_remaining_usd")
    return HostResourceTelemetry(
        free_ram_gb=float(raw.get("free_ram_gb", 16.0)),
        min_ram_per_task_gb=float(raw.get("min_ram_per_task_gb", 0.5)),
        cpu_headroom_pct=float(raw.get("cpu_headroom_pct", 100.0)),
        min_cpu_headroom_pct=float(raw.get("min_cpu_headroom_pct", 5.0)),
        budget_remaining_usd=None if budget is None else float(budget),
        rate_limited_429=bool(raw.get("rate_limited_429", False)),
        retry_after_seconds=float(raw.get("retry_after_seconds", 0.0)),
    )


def score_to_dict(score: BidScore) -> dict[str, Any]:
    """Serialize a ``BidScore`` to a deterministic JSON-compatible dict."""
    return {
        "task_id": score.task_id,
        "value_per_dollar_per_cone": score.value_per_dollar_per_cone,
        "adjusted_value": score.adjusted_value,
        "effective_cost_usd": score.effective_cost_usd,
        "conflict_penalty": score.conflict_penalty,
        "aging_boost": score.aging_boost,
        "jev_urgency_multiplier": score.jev_urgency_multiplier,
        "blocked_by_dependencies": list(score.blocked_by_dependencies),
        "overlapping_leases": list(score.overlapping_leases),
        "eligible": score.eligible,
        "selected_arm": score.selected_arm,
        "marginal_voi": score.marginal_voi,
        "pareto_frontier_selected": score.pareto_frontier_selected,
        "starvation_boost": score.starvation_boost,
    }


def lease_to_dict(lease: ActiveLease) -> dict[str, Any]:
    """Serialize an ``ActiveLease`` to a deterministic JSON-compatible dict."""
    return {
        "task_id": lease.task_id,
        "owned_globs": list(lease.bid.conflict_cone.owned_globs),
        "ast_symbols": list(lease.bid.conflict_cone.ast_symbols),
        "score": score_to_dict(lease.score),
        "selected_arm": lease.selected_arm,
        "marginal_voi": lease.marginal_voi,
        "pareto_frontier_selected": lease.pareto_frontier_selected,
        "starvation_boost": lease.starvation_boost,
    }
