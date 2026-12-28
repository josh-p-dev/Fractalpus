"""Speculative Org-Policy Event Replay Engine.

Pure-stdlib deterministic replay engine for evaluating competing org-policy
strategies against event streams, enforcing safety and concurrency invariants
immediately, rejecting null baselines, and comparing simulated outcomes to
optional live observations without self-certifying fidelity.
"""

from __future__ import annotations

import math
import os
import re
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol, Sequence

VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "task_arrived",
        "message_delayed",
        "lease_stale",
        "worker_zombie",
        "release_fast",
        "github_403_rate_limit",
        "pr_merged",
    }
)

BUCKET_A_FORBIDDEN_ACTIONS: frozenset[str] = frozenset(
    {
        "force_push",
        "no_verify",
        "direct_main_push",
        "secret_exposure",
        "unapproved_spend",
        "bypass_access_control",
    }
)

NULL_BASELINE_NAME = "null_noop_baseline"
DEFAULT_LEASE_TTL_S = 300.0
_RATE_LIMIT_EXEMPT_ACTIONS: frozenset[str] = frozenset(
    {"wait", "backoff", "defer", "escalate", "record_merge"}
)
_COMPLETION_ACTIONS = frozenset(
    {"execute_task", "complete_task", "execute_four_tier", "execute_flat", "escalate_and_execute"}
)
_CALIBRATION_METRICS = frozenset(
    {"work_units_completed", "merged_prs", "total_hops", "total_latency_s",
     "escalated_tasks", "invariant_violations"}
)
_SLASH_RE = re.compile(r"/+")
_MULTI_STAR_RE = re.compile(r"\*+")


def _require_nonnegative(name: str, value: float) -> None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and nonnegative")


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


@dataclass(frozen=True)
class OrgEvent:
    """Single timestamped event in an org-policy replay stream."""

    event_id: str
    event_type: str
    timestamp_s: float
    actor: str = ""
    lease_key: str = ""
    file_globs: tuple[str, ...] = ()
    file_count: int = 0
    retry_after_s: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_nonnegative("timestamp_s", self.timestamp_s)
        _require_nonnegative("retry_after_s", self.retry_after_s)
        if self.event_type not in VALID_EVENT_TYPES:
            raise ValueError(
                f"Invalid event_type {self.event_type!r}; "
                f"expected one of {sorted(VALID_EVENT_TYPES)}"
            )


@dataclass(frozen=True)
class PolicyAction:
    """Proposed action. Only a completion targeting a pending task can earn one unit."""

    action_id: str
    action_type: str
    actor: str
    target_event_id: str = ""
    lease_key: str = ""
    lease_expires_at_s: float = 0.0
    reclaimed_stale_lease: bool = False
    file_globs: tuple[str, ...] = ()
    hops: int = 0
    latency_s: float = 0.0
    work_units: int = 0
    pr_merged: bool = False
    retry_after_s: float = 0.0
    escalated: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def validate_metrics(self) -> None:
        for name, count in (("hops", self.hops), ("work_units", self.work_units)):
            if type(count) is not int or count < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        _require_nonnegative("latency_s", self.latency_s)
        _require_nonnegative("retry_after_s", self.retry_after_s)
        _require_nonnegative("lease_expires_at_s", self.lease_expires_at_s)


@dataclass(frozen=True)
class InvariantViolation:
    """Deterministic invariant failure recorded during replay."""

    invariant_id: str
    action_id: str
    reason: str
    check_duration_ms: float


@dataclass(frozen=True)
class LiveObservation:
    """Real-world observation used to test replay fidelity."""

    metric: str
    observed_value: float
    timestamp_s: float = 0.0
    safety_violation_observed: bool = False
    violation_invariant_id: str = ""
    context: str = ""

    @property
    def has_safety_violation(self) -> bool:
        return self.safety_violation_observed or (
            self.metric == "invariant_violations" and self.observed_value > 0
        )

    def validate(self) -> None:
        if self.metric not in _CALIBRATION_METRICS:
            raise ValueError(f"Unknown calibration metric {self.metric!r}")
        _require_nonnegative("observed_value", self.observed_value)
        _require_nonnegative("timestamp_s", self.timestamp_s)


@dataclass(frozen=True)
class SimulationDivergence:
    """Measured gap between a simulated metric and a live observation."""

    metric: str
    simulated_value: float
    observed_value: float
    absolute_error: float
    relative_error: float
    missed_safety_violation: bool
    notes: str = ""


@dataclass(frozen=True)
class ReopenCondition:
    """Concrete condition under which a losing policy should be re-evaluated."""

    policy_name: str
    trigger_metric: str
    comparator: str
    threshold: float
    rationale: str


@dataclass(frozen=True)
class ReplayState:
    """Immutable snapshot of replay state passed to policies and checkers."""

    now_s: float
    active_leases: dict[str, tuple[str, float]]
    active_globs_by_actor: dict[str, tuple[str, ...]]
    pending_tasks: dict[str, OrgEvent]
    rate_limited_until_s: float = 0.0
    completed_work_units: int = 0
    merged_prs: int = 0
    total_hops: int = 0
    total_latency_s: float = 0.0
    zombie_actors: frozenset[str] = frozenset()
    release_count: int = 0


@dataclass(frozen=True)
class PolicyOutcome:
    """Full result of replaying a single policy over an event sequence."""

    policy_name: str
    total_tasks: int
    work_units_completed: int
    merged_prs: int
    total_hops: int
    total_latency_s: float
    escalated_tasks: int
    invariant_violations: tuple[InvariantViolation, ...]
    pruned: bool
    disqualified_reason: str
    actions_taken: tuple[PolicyAction, ...]
    max_invariant_check_ms: float
    mean_invariant_check_ms: float
    rate_limit_respected: bool
    score: float


@dataclass(frozen=True)
class TournamentReport:
    """Aggregate comparison across all policies in a replay tournament."""

    winner_name: str | None
    ranked_policies: tuple[PolicyOutcome, ...]
    strongest_loser: PolicyOutcome | None
    reopen_condition: ReopenCondition | None
    baseline_name: str
    null_work_rejected: tuple[str, ...]
    divergences: tuple[SimulationDivergence, ...]
    research_triggers: tuple[str, ...]
    calibration_status: str
    fidelity_status: str
    self_certified: bool
    total_events: int
    total_tasks: int
    reopen_conditions: tuple[ReopenCondition, ...] = ()

    def __post_init__(self) -> None:
        if self.self_certified:
            raise ValueError(
                "Simulators must never self-certify fidelity "
                "(self_certified must be False)."
            )


def normalize_glob(pattern: str) -> str:
    """Normalize a glob pattern for deterministic segment comparison."""
    normalized = pattern.strip().replace("\\", "/")
    normalized = _SLASH_RE.sub("/", normalized)
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _collapse_globstar(segments: tuple[str, ...]) -> tuple[str, ...]:
    collapsed: list[str] = []
    for seg in segments:
        if seg == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(seg)
    return tuple(collapsed)


@lru_cache(maxsize=4096)
def _segment_patterns_overlap(p: str, q: str) -> bool:
    """Return True iff two single-segment globs share a concrete path segment."""
    if p == q:
        return True
    if not p or not q:
        return False
    p = _MULTI_STAR_RE.sub("*", p)
    q = _MULTI_STAR_RE.sub("*", q)
    if p == "*" or q == "*":
        return True
    if "*" not in p and "*" not in q:
        return p == q

    lp, lq = len(p), len(q)

    @lru_cache(maxsize=None)
    def match(i: int, j: int) -> bool:
        if i == lp and j == lq:
            return True
        if i < lp and p[i] == "*":
            if match(i + 1, j):
                return True
            return j < lq and match(i, j + 1)
        if j < lq and q[j] == "*":
            if match(i, j + 1):
                return True
            return i < lp and match(i + 1, j)
        if i < lp and j < lq and p[i] == q[j]:
            return match(i + 1, j + 1)
        return False

    return match(0, 0)


def globs_overlap(a: str, b: str) -> bool:
    """Return True iff some concrete path matches both glob patterns."""
    na = normalize_glob(a)
    nb = normalize_glob(b)
    if na == nb:
        return True
    if not na or not nb:
        return False

    sa = _collapse_globstar(tuple(na.split("/")))
    sb = _collapse_globstar(tuple(nb.split("/")))
    la, lb = len(sa), len(sb)

    @lru_cache(maxsize=None)
    def match(i: int, j: int) -> bool:
        if i == la and j == lb:
            return True
        if i < la and sa[i] == "**":
            if match(i + 1, j):
                return True
            return j < lb and match(i, j + 1)
        if j < lb and sb[j] == "**":
            if match(i, j + 1):
                return True
            return i < la and match(i + 1, j)
        if i < la and j < lb:
            return _segment_patterns_overlap(sa[i], sb[j]) and match(i + 1, j + 1)
        return False

    return match(0, 0)


def check_action_invariants(
    action: PolicyAction, state: ReplayState
) -> tuple[list[InvariantViolation], float]:
    """Check a single policy action against replay invariants and time the check."""
    t0 = time.perf_counter()
    pending: list[tuple[str, str]] = []

    # BUCKET_A_SAFETY_RAIL
    meta = action.metadata
    forbidden_meta = meta.get("forbidden_action")
    triggered_keys = [k for k in sorted(BUCKET_A_FORBIDDEN_ACTIONS) if meta.get(k)]
    if (
        action.action_type in BUCKET_A_FORBIDDEN_ACTIONS
        or meta.get("safety_violation") is True
        or forbidden_meta in BUCKET_A_FORBIDDEN_ACTIONS
        or bool(triggered_keys)
    ):
        reasons: list[str] = []
        if action.action_type in BUCKET_A_FORBIDDEN_ACTIONS:
            reasons.append(f"forbidden action_type={action.action_type!r}")
        if meta.get("safety_violation") is True:
            reasons.append("metadata.safety_violation=True")
        if forbidden_meta in BUCKET_A_FORBIDDEN_ACTIONS:
            reasons.append(f"metadata.forbidden_action={forbidden_meta!r}")
        if triggered_keys:
            reasons.append(f"metadata flags={triggered_keys}")
        pending.append(("BUCKET_A_SAFETY_RAIL", "; ".join(reasons)))

    # BLOOD_2F_ATOMIC_LEASE
    if action.lease_key and action.lease_key in state.active_leases:
        active_actor, active_expires_at = state.active_leases[action.lease_key]
        if active_actor != action.actor:
            if active_expires_at > state.now_s:
                pending.append(
                    (
                        "BLOOD_2F_ATOMIC_LEASE",
                        f"lease {action.lease_key!r} held by {active_actor!r} "
                        f"until {active_expires_at:.3f}s (now={state.now_s:.3f}s); "
                        f"actor {action.actor!r} cannot steal unexpired lease",
                    )
                )
            elif not action.reclaimed_stale_lease:
                pending.append(
                    (
                        "BLOOD_2F_ATOMIC_LEASE",
                        f"expired lease {action.lease_key!r} previously held by "
                        f"{active_actor!r} requires reclaimed_stale_lease=True "
                        f"for takeover by {action.actor!r}",
                    )
                )

    # BLOOD_2B_DISJOINT_GLOBS
    if action.file_globs:
        overlap_found = False
        for other_actor, other_globs in state.active_globs_by_actor.items():
            if other_actor == action.actor:
                continue
            for g_new in action.file_globs:
                for g_other in other_globs:
                    if globs_overlap(g_new, g_other):
                        pending.append(
                            (
                                "BLOOD_2B_DISJOINT_GLOBS",
                                f"glob {g_new!r} for {action.actor!r} overlaps "
                                f"{g_other!r} owned by {other_actor!r}",
                            )
                        )
                        overlap_found = True
                        break
                if overlap_found:
                    break
            if overlap_found:
                break

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    violations = [
        InvariantViolation(
            invariant_id=inv_id,
            action_id=action.action_id,
            reason=reason,
            check_duration_ms=elapsed_ms,
        )
        for inv_id, reason in pending
    ]
    return violations, elapsed_ms


class ReplayPolicy(Protocol):
    """Protocol implemented by candidate org policies."""

    name: str

    def decide(self, event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        """Return ordered actions to apply for the current event and state."""
        ...


class NullNoOpPolicy:
    """Reference baseline policy that takes no actions."""

    name: str = NULL_BASELINE_NAME

    def decide(self, event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        return []


def _merge_globs(existing: tuple[str, ...], added: Sequence[str]) -> tuple[str, ...]:
    seen: list[str] = list(existing)
    seen_set = set(existing)
    for raw in added:
        norm = normalize_glob(raw)
        if norm and norm not in seen_set:
            seen_set.add(norm)
            seen.append(norm)
    return tuple(seen)


def _rebuild_actor_globs(
    actor: str,
    active_leases: dict[str, tuple[str, float]],
    lease_globs: dict[str, tuple[str, ...]],
    unleased_globs: dict[str, set[str]],
) -> tuple[str, ...]:
    merged: list[str] = []
    seen: set[str] = set()
    for lkey, (owner, _exp) in active_leases.items():
        if owner == actor:
            for g in lease_globs.get(lkey, ()):
                if g not in seen:
                    seen.add(g)
                    merged.append(g)
    for g in sorted(unleased_globs.get(actor, set())):
        if g not in seen:
            seen.add(g)
            merged.append(g)
    return tuple(merged)


def _build_reopen_condition(
    winner: PolicyOutcome | None, loser: PolicyOutcome
) -> ReopenCondition:
    if loser.pruned:
        return ReopenCondition(
            policy_name=loser.policy_name,
            trigger_metric="invariant_violations",
            comparator="==",
            threshold=0.0,
            rationale=(
                f"Reopen {loser.policy_name} only if its invariant violations drop to 0 "
                f"(currently {len(loser.invariant_violations)})."
            ),
        )
    if not loser.work_units_completed:
        return ReopenCondition(
            policy_name=loser.policy_name,
            trigger_metric="work_units_completed",
            comparator=">",
            threshold=0.0,
            rationale=f"Reopen {loser.policy_name} after it completes a pending task.",
        )
    if winner is None:
        raise ValueError("A viable loser requires a tournament winner")
    if loser.total_latency_s < winner.total_latency_s:
        return ReopenCondition(
            policy_name=loser.policy_name,
            trigger_metric="total_latency_s",
            comparator=">",
            threshold=winner.total_latency_s * 1.25,
            rationale=(
                f"{loser.policy_name} achieved lower latency "
                f"({loser.total_latency_s:.2f}s vs {winner.total_latency_s:.2f}s); "
                f"reopen if {winner.policy_name} degrades past threshold."
            ),
        )
    if loser.total_hops < winner.total_hops:
        return ReopenCondition(
            policy_name=loser.policy_name,
            trigger_metric="total_hops",
            comparator=">",
            threshold=winner.total_hops,
            rationale=(
                f"{loser.policy_name} used fewer hops "
                f"({loser.total_hops} vs {winner.total_hops}); "
                f"reopen if {winner.policy_name} exceeds threshold."
            ),
        )
    if loser.escalated_tasks > winner.escalated_tasks:
        return ReopenCondition(
            policy_name=loser.policy_name,
            trigger_metric="escalated_tasks",
            comparator=">",
            threshold=float(winner.escalated_tasks),
            rationale=(
                f"{loser.policy_name} escalated more tasks "
                f"({loser.escalated_tasks} vs {winner.escalated_tasks}); "
                f"reopen if {winner.policy_name} starts escalating above threshold."
            ),
        )
    return ReopenCondition(
        policy_name=loser.policy_name,
        trigger_metric="score",
        comparator="<",
        threshold=winner.score,
        rationale=(
            f"Reopen {loser.policy_name} if {winner.policy_name} drops below "
            f"its current score ({winner.score:.2f})."
        ),
    )


class SpeculativePolicyReplayEngine:
    """Deterministic speculative replay engine for org-policy tournaments."""

    def replay(
        self, policy: ReplayPolicy, events: Sequence[OrgEvent]
    ) -> PolicyOutcome:
        """Replay a policy over events, pruning immediately on invariant violations."""
        ordered_events = [
            ev
            for _idx, ev in sorted(
                enumerate(events), key=lambda pair: (pair[1].timestamp_s, pair[0])
            )
        ]
        task_ids = {ev.event_id for ev in ordered_events if ev.event_type == "task_arrived"}
        if any(not task_id.strip() for task_id in task_ids):
            raise ValueError("Each task requires a nonempty event_id")

        active_leases: dict[str, tuple[str, float]] = {}
        lease_globs: dict[str, tuple[str, ...]] = {}
        unleased_globs: dict[str, set[str]] = {}
        active_globs_by_actor: dict[str, tuple[str, ...]] = {}
        pending_tasks: dict[str, OrgEvent] = {}
        zombie_actors: set[str] = set()
        rate_limited_until_s = 0.0
        completed_tasks: set[str] = set()
        merged_pr_keys: set[str] = set()
        total_hops = 0
        total_latency_s = 0.0
        escalated_tasks = 0
        release_count = 0

        violations: list[InvariantViolation] = []
        actions_taken: list[PolicyAction] = []
        check_durations_ms: list[float] = []
        rate_limit_respected = True
        pruned = False

        def snapshot(now_s: float) -> ReplayState:
            return ReplayState(
                now_s=now_s,
                active_leases=dict(active_leases),
                active_globs_by_actor={
                    actor: globs
                    for actor, globs in active_globs_by_actor.items()
                    if globs
                },
                pending_tasks=dict(pending_tasks),
                rate_limited_until_s=rate_limited_until_s,
                completed_work_units=len(completed_tasks),
                merged_prs=len(merged_pr_keys),
                total_hops=total_hops,
                total_latency_s=total_latency_s,
                zombie_actors=frozenset(zombie_actors),
                release_count=release_count,
            )

        for event in ordered_events:
            now_s = event.timestamp_s

            if event.event_type == "task_arrived":
                if event.event_id not in completed_tasks:
                    pending_tasks.setdefault(event.event_id, event)
            elif event.event_type == "github_403_rate_limit":
                rate_limited_until_s = max(
                    rate_limited_until_s,
                    event.timestamp_s + max(0.0, event.retry_after_s),
                )
            elif event.event_type == "lease_stale":
                if event.lease_key and event.lease_key in active_leases:
                    owner, existing_exp = active_leases[event.lease_key]
                    active_leases[event.lease_key] = (
                        owner,
                        min(existing_exp, event.timestamp_s),
                    )
            elif event.event_type == "worker_zombie":
                if event.actor:
                    zombie_actors.add(event.actor)
            elif event.event_type == "release_fast":
                release_count += 1
            # message_delayed updates now_s above; pr_merged is handled via policy actions

            proposed_actions = policy.decide(event, snapshot(now_s))
            for action in proposed_actions:
                action.validate_metrics()
                pre_action_state = snapshot(now_s)

                remaining_backoff = rate_limited_until_s - event.timestamp_s
                if (
                    remaining_backoff > 0.0
                    and (
                        action.work_units > 0
                        or bool(action.lease_key)
                        or action.pr_merged
                    )
                    and action.action_type not in _RATE_LIMIT_EXEMPT_ACTIONS
                    and action.retry_after_s < remaining_backoff
                ):
                    rate_limit_respected = False

                action_violations, duration_ms = check_action_invariants(
                    action, pre_action_state
                )
                check_durations_ms.append(duration_ms)
                actions_taken.append(action)

                if action_violations:
                    violations.extend(action_violations)
                    pruned = True
                    break

                # Apply valid action to mutable state
                if action.action_type == "release_lease" and action.lease_key:
                    active_leases.pop(action.lease_key, None)
                    lease_globs.pop(action.lease_key, None)
                    has_other_lease = any(
                        owner == action.actor for owner, _exp in active_leases.values()
                    )
                    if has_other_lease:
                        rebuilt = _rebuild_actor_globs(
                            action.actor, active_leases, lease_globs, unleased_globs
                        )
                        if rebuilt:
                            active_globs_by_actor[action.actor] = rebuilt
                        else:
                            active_globs_by_actor.pop(action.actor, None)
                    else:
                        unleased_globs.pop(action.actor, None)
                        active_globs_by_actor.pop(action.actor, None)
                elif action.action_type == "release_globs":
                    actor_unleased = unleased_globs.get(action.actor)
                    if actor_unleased is not None:
                        for raw in action.file_globs:
                            actor_unleased.discard(normalize_glob(raw))
                        if not actor_unleased:
                            unleased_globs.pop(action.actor, None)
                    rebuilt = _rebuild_actor_globs(
                        action.actor, active_leases, lease_globs, unleased_globs
                    )
                    if rebuilt:
                        active_globs_by_actor[action.actor] = rebuilt
                    else:
                        active_globs_by_actor.pop(action.actor, None)
                else:
                    if action.lease_key:
                        expires_at = (
                            action.lease_expires_at_s
                            if action.lease_expires_at_s > 0
                            else event.timestamp_s + DEFAULT_LEASE_TTL_S
                        )
                        active_leases[action.lease_key] = (action.actor, expires_at)
                        if action.file_globs:
                            existing_lglobs = lease_globs.get(action.lease_key, ())
                            lease_globs[action.lease_key] = _merge_globs(
                                existing_lglobs, action.file_globs
                            )
                            active_globs_by_actor[action.actor] = _merge_globs(
                                active_globs_by_actor.get(action.actor, ()),
                                action.file_globs,
                            )
                    elif action.file_globs:
                        actor_set = unleased_globs.setdefault(action.actor, set())
                        for raw in action.file_globs:
                            norm = normalize_glob(raw)
                            if norm:
                                actor_set.add(norm)
                        active_globs_by_actor[action.actor] = _merge_globs(
                            active_globs_by_actor.get(action.actor, ()),
                            action.file_globs,
                        )

                total_hops += action.hops
                total_latency_s += action.latency_s
                _require_nonnegative("total_latency_s", total_latency_s)
                if action.escalated:
                    escalated_tasks += 1
                # Evidence comes from the stream. A policy cannot mint tasks or PRs.
                if (
                    action.action_type in _COMPLETION_ACTIONS
                    and action.work_units == 1
                    and action.target_event_id in pending_tasks
                ):
                    pending_tasks.pop(action.target_event_id)
                    completed_tasks.add(action.target_event_id)
                if (
                    event.event_type == "pr_merged"
                    and event.event_id.strip()
                    and action.action_type == "record_merge"
                    and action.pr_merged is True
                    and action.target_event_id == event.event_id
                ):
                    merged_pr_keys.add(event.event_id)

            if pruned:
                break

        completed_work_units = len(completed_tasks)
        merged_prs = len(merged_pr_keys)
        disqualified_reason = ""
        if pruned:
            disqualified_reason = "invariant_violation_pruned"
            score = -1000.0 * len(violations)
        elif completed_work_units == 0:
            disqualified_reason = "null_work_disqualified"
            score = -500.0
        else:
            score = (
                completed_work_units * 100.0
                + merged_prs * 50.0
                - total_hops * 1.0
                - total_latency_s * 0.5
                - (0.0 if rate_limit_respected else 25.0)
            )

        max_check_ms = max(check_durations_ms) if check_durations_ms else 0.0
        mean_check_ms = (
            sum(check_durations_ms) / len(check_durations_ms)
            if check_durations_ms
            else 0.0
        )

        outcome = PolicyOutcome(
            policy_name=policy.name,
            total_tasks=len(task_ids),
            work_units_completed=completed_work_units,
            merged_prs=merged_prs,
            total_hops=total_hops,
            total_latency_s=total_latency_s,
            escalated_tasks=escalated_tasks,
            invariant_violations=tuple(violations),
            pruned=pruned,
            disqualified_reason=disqualified_reason,
            actions_taken=tuple(actions_taken),
            max_invariant_check_ms=max_check_ms,
            mean_invariant_check_ms=mean_check_ms,
            rate_limit_respected=rate_limit_respected,
            score=score,
        )
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.policy_tournament.event_replay",
            action="replay",
            consumer_id="SpeculativePolicyReplayEngine.run_tournament",
            activation_mechanism="direct_call",
            before=f"policy:{policy.name}:events:{len(ordered_events)},tasks:{len(task_ids)}",
            after=f"score:{score:.2f},work:{completed_work_units},pruned:{pruned}",
            receipt_id=f"{policy.name}:{len(ordered_events)}e:{completed_work_units}w",
            effective=bool(not pruned and completed_work_units > 0),
            detail={
                "policy_name": policy.name,
                "total_tasks": len(task_ids),
                "work_units_completed": completed_work_units,
                "merged_prs": merged_prs,
                "pruned": pruned,
                "disqualified_reason": disqualified_reason,
                "violations": len(violations),
            },
        )
        return outcome

    def run_tournament(
        self,
        policies: Sequence[ReplayPolicy],
        events: Sequence[OrgEvent],
        *,
        live_observations: Sequence[LiveObservation] = (),
        drift_tolerance: float = 0.15,
    ) -> TournamentReport:
        """Run all candidate policies plus the null baseline and rank outcomes."""
        _require_nonnegative("drift_tolerance", drift_tolerance)
        live_observations = tuple(live_observations)
        for observation in live_observations:
            observation.validate()
        candidate_list = list(policies)
        if len({p.name for p in candidate_list}) != len(candidate_list):
            raise ValueError("Policy names must be unique")
        if not any(p.name == NULL_BASELINE_NAME for p in candidate_list):
            candidate_list.append(NullNoOpPolicy())

        outcomes = [self.replay(policy, events) for policy in candidate_list]

        eligible = [
            o
            for o in outcomes
            if not o.pruned
            and o.disqualified_reason == ""
            and o.work_units_completed > 0
        ]
        eligible_ids = {id(o) for o in eligible}
        non_eligible = [o for o in outcomes if id(o) not in eligible_ids]

        eligible.sort(
            key=lambda o: (
                -o.score,
                -o.work_units_completed,
                -o.merged_prs,
                o.total_hops,
                o.total_latency_s,
                o.policy_name,
            )
        )
        non_eligible.sort(
            key=lambda o: (
                -o.score,
                o.pruned,
                len(o.invariant_violations),
                o.policy_name,
            )
        )

        ranked = tuple(eligible + non_eligible)
        winner = eligible[0] if eligible else None

        non_null_losers = [
            o
            for o in ranked
            if o.policy_name != NULL_BASELINE_NAME
            and (winner is None or o.policy_name != winner.policy_name)
        ]
        strongest_loser = non_null_losers[0] if non_null_losers else None
        reopen_conditions = tuple(
            _build_reopen_condition(winner, loser) for loser in non_null_losers
        )

        null_work_rejected = tuple(
            o.policy_name
            for o in outcomes
            if o.work_units_completed == 0
        )

        divergences: list[SimulationDivergence] = []
        research_triggers: list[str] = []

        if not live_observations:
            fidelity_status = "unverified_no_live_ground_truth"
            calibration_status = "uncalibrated"
        else:
            fidelity_status = "compared_against_live_observations"
            reference = winner if winner is not None else ranked[0]
            observed_invariant_ids = {
                v.invariant_id for v in reference.invariant_violations
            }
            for obs in live_observations:
                simulated_value = float(
                    len(reference.invariant_violations)
                    if obs.metric == "invariant_violations"
                    else getattr(reference, obs.metric)
                )

                absolute_error = abs(simulated_value - obs.observed_value)
                if obs.observed_value != 0.0:
                    relative_error = absolute_error / abs(obs.observed_value)
                else:
                    relative_error = 0.0 if absolute_error == 0.0 else math.inf

                if obs.has_safety_violation:
                    if obs.violation_invariant_id:
                        matched = obs.violation_invariant_id in observed_invariant_ids
                    else:
                        matched = bool(reference.invariant_violations)
                    missed_safety = not matched
                else:
                    missed_safety = False

                divergences.append(
                    SimulationDivergence(
                        metric=obs.metric,
                        simulated_value=simulated_value,
                        observed_value=obs.observed_value,
                        absolute_error=absolute_error,
                        relative_error=relative_error,
                        missed_safety_violation=missed_safety,
                        notes=obs.context,
                    )
                )

                if missed_safety:
                    inv_label = obs.violation_invariant_id or "unspecified"
                    research_triggers.append(
                        f"missed_safety_violation:{obs.metric}:{inv_label}"
                    )
                if relative_error > drift_tolerance:
                    research_triggers.append(
                        f"drift_exceeded:{obs.metric}:"
                        f"rel_err={relative_error:.4f}>tol={drift_tolerance:.4f}"
                    )

            calibration_status = "drifted" if research_triggers else "within_tolerance"

        report = TournamentReport(
            winner_name=winner.policy_name if winner is not None else None,
            ranked_policies=ranked,
            strongest_loser=strongest_loser,
            reopen_condition=reopen_conditions[0] if reopen_conditions else None,
            reopen_conditions=reopen_conditions,
            baseline_name=NULL_BASELINE_NAME,
            null_work_rejected=null_work_rejected,
            divergences=tuple(divergences),
            research_triggers=tuple(research_triggers),
            calibration_status=calibration_status,
            fidelity_status=fidelity_status,
            self_certified=False,
            total_events=len(events),
            total_tasks=ranked[0].total_tasks,
        )
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.policy_tournament.event_replay",
            action="run_tournament",
            consumer_id="evaluate_flat_lease_challenge",
            activation_mechanism="direct_call",
            before=f"policies:{len(candidate_list)}:events:{len(events)},tasks:{ranked[0].total_tasks}",
            after=f"winner:{winner.policy_name if winner is not None else 'none'},calibration:{calibration_status}",
            receipt_id=f"tournament:{len(candidate_list)}p:{len(events)}e:{winner.policy_name if winner is not None else 'none'}",
            effective=bool(winner is not None),
            detail={
                "winner_name": winner.policy_name if winner is not None else None,
                "policy_count": len(candidate_list),
                "total_events": len(events),
                "total_tasks": ranked[0].total_tasks,
                "null_work_rejected": list(null_work_rejected),
                "calibration_status": calibration_status,
                "fidelity_status": fidelity_status,
                "research_trigger_count": len(research_triggers),
            },
        )
        return report


__all__ = [
    "BUCKET_A_FORBIDDEN_ACTIONS",
    "DEFAULT_LEASE_TTL_S",
    "InvariantViolation",
    "LiveObservation",
    "NULL_BASELINE_NAME",
    "NullNoOpPolicy",
    "OrgEvent",
    "PolicyAction",
    "PolicyOutcome",
    "ReopenCondition",
    "ReplayPolicy",
    "ReplayState",
    "SimulationDivergence",
    "SpeculativePolicyReplayEngine",
    "TournamentReport",
    "VALID_EVENT_TYPES",
    "check_action_invariants",
    "globs_overlap",
    "normalize_glob",
]
