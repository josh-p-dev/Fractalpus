"""Flat-Lease Regime Challenger (#1396).

Provides an atomic CAS lease table (`Blood2FLeaseTable`), glob-conflict
detection built on `event_replay.globs_overlap`, competing executable policies
(`StrictFourTierPolicy` and `FlatLeaseDAGPolicy`), and an evaluator that runs
the speculative replay tournament to emit a reversible `CeremonyAbolitionProposal`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import threading
from typing import Any

from .event_replay import (
    DEFAULT_LEASE_TTL_S,
    LiveObservation,
    OrgEvent,
    PolicyAction,
    PolicyOutcome,
    ReopenCondition,
    ReplayState,
    SpeculativePolicyReplayEngine,
    TournamentReport,
    globs_overlap,
    normalize_glob,
)

STRICT_FOUR_TIER_NAME = "strict_4_tier"
FLAT_LEASE_DAG_NAME = "flat_lease_dag"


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
class AtomicLease:
    """Immutable lease record stored in `Blood2FLeaseTable`."""

    lease_key: str
    owner: str
    acquired_at_s: float
    expires_at_s: float
    file_globs: tuple[str, ...] = ()


def has_glob_conflict(globs_a: Sequence[str], globs_b: Sequence[str]) -> bool:
    """Return True iff any glob in `globs_a` overlaps any glob in `globs_b`."""
    for a in globs_a:
        for b in globs_b:
            if globs_overlap(a, b):
                return True
    return False


class Blood2FLeaseTable:
    """Thread-safe atomic CAS lease table with disjoint-glob enforcement."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._leases: dict[str, AtomicLease] = {}

    def acquire(
        self,
        lease_key: str,
        owner: str,
        now_s: float,
        ttl_s: float,
        file_globs: Sequence[str] = (),
        reclaimed_stale: bool = False,
    ) -> tuple[bool, str]:
        """Atomically acquire, renew, or reclaim a lease with glob checking."""
        if not lease_key or not lease_key.strip():
            return (False, "invalid_lease_key")
        if not owner or not owner.strip():
            return (False, "invalid_owner")
        if not math.isfinite(now_s):
            return (False, "invalid_clock")
        if not math.isfinite(ttl_s) or ttl_s <= 0.0:
            return (False, "invalid_ttl")
        expires_at_s = now_s + ttl_s
        if not math.isfinite(expires_at_s) or expires_at_s <= now_s:
            return (False, "invalid_expiry")

        norm_globs = tuple(g for g in (normalize_glob(raw) for raw in file_globs) if g)

        with self._lock:
            existing = self._leases.get(lease_key)
            if existing is None:
                outcome = "acquired"
            elif existing.owner == owner:
                outcome = "renewed"
            elif existing.expires_at_s > now_s:
                return (False, "lease_held_unexpired")
            elif not reclaimed_stale:
                return (False, "stale_lease_requires_reclaim_flag")
            else:
                outcome = "reclaimed_stale"

            if norm_globs:
                for other_key, other_lease in self._leases.items():
                    if other_key == lease_key:
                        continue
                    if other_lease.owner == owner:
                        continue
                    if other_lease.expires_at_s <= now_s:
                        continue
                    if has_glob_conflict(norm_globs, other_lease.file_globs):
                        return (False, "glob_conflict")

            self._leases[lease_key] = AtomicLease(
                lease_key=lease_key,
                owner=owner,
                acquired_at_s=now_s,
                expires_at_s=expires_at_s,
                file_globs=tuple(file_globs),
            )
            return (True, outcome)

    def release(self, lease_key: str, owner: str) -> bool:
        """Release a lease if and only if `owner` currently holds it."""
        with self._lock:
            existing = self._leases.get(lease_key)
            if existing is None or existing.owner != owner:
                return False
            del self._leases[lease_key]
            return True

    def active_count(self, now_s: float) -> int:
        """Count leases whose expiration is strictly greater than `now_s`."""
        with self._lock:
            return sum(
                1 for lease in self._leases.values() if lease.expires_at_s > now_s
            )

    def snapshot_active(self, now_s: float) -> dict[str, AtomicLease]:
        """Return a shallow dict copy of unexpired leases at `now_s`."""
        with self._lock:
            return {
                key: lease
                for key, lease in self._leases.items()
                if lease.expires_at_s > now_s
            }

    def _sync_from_state(self, state: ReplayState) -> None:
        """Rebuild table contents from an immutable `ReplayState` snapshot."""
        rebuilt: dict[str, AtomicLease] = {}
        with self._lock:
            for lease_key, (owner, expires_at_s) in state.active_leases.items():
                prior = self._leases.get(lease_key)
                if prior is not None and prior.owner == owner and prior.file_globs:
                    globs = prior.file_globs
                else:
                    globs = state.active_globs_by_actor.get(owner, ())
                rebuilt[lease_key] = AtomicLease(
                    lease_key=lease_key,
                    owner=owner,
                    acquired_at_s=prior.acquired_at_s if prior is not None else state.now_s,
                    expires_at_s=expires_at_s,
                    file_globs=globs,
                )
            self._leases = rebuilt


def _has_external_glob_conflict(
    actor: str,
    file_globs: Sequence[str],
    state: ReplayState,
) -> tuple[bool, str]:
    """Check whether `file_globs` overlaps any other actor's active globs."""
    if not file_globs:
        return (False, "")
    for other_actor, other_globs in state.active_globs_by_actor.items():
        if other_actor == actor:
            continue
        if has_glob_conflict(file_globs, other_globs):
            return (True, other_actor)
    return (False, "")


def _lease_status_for_actor(
    lease_key: str,
    actor: str,
    state: ReplayState,
) -> tuple[bool, bool, str]:
    """Return `(held_unexpired_by_other, reclaimed_stale, other_owner)`."""
    if lease_key not in state.active_leases:
        return (False, False, "")
    existing_actor, existing_exp = state.active_leases[lease_key]
    if existing_actor == actor:
        return (False, False, "")
    if existing_exp > state.now_s:
        return (True, False, existing_actor)
    return (False, True, existing_actor)


def _record_merge(policy_name: str, event: OrgEvent) -> list[PolicyAction]:
    """Record only a merge present in the event stream."""
    if event.event_type != "pr_merged":
        return []
    return [
        PolicyAction(
            action_id=f"{policy_name}:merge:{event.event_id}",
            action_type="record_merge",
            actor=event.actor or "merge-bot",
            target_event_id=event.event_id,
            pr_merged=True,
        )
    ]


class StrictFourTierPolicy:
    """Incumbent policy routing every task through four coordination hops."""

    name: str = STRICT_FOUR_TIER_NAME

    def __init__(
        self,
        *,
        hop_latency_s: float = 1.5,
        execution_latency_s: float = 1.0,
        lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
    ) -> None:
        self.hop_latency_s = hop_latency_s
        self.execution_latency_s = execution_latency_s
        self.lease_ttl_s = lease_ttl_s
        self.lease_table = Blood2FLeaseTable()

    def decide(self, event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        """Decide actions for `event` using strict four-tier hop routing."""
        if event.event_type != "task_arrived":
            return _record_merge(self.name, event)

        self.lease_table._sync_from_state(state)
        actor = event.actor or f"l3-{event.event_id}"
        lease_key = event.lease_key or f"lease:{event.event_id}"

        remaining_backoff = state.rate_limited_until_s - event.timestamp_s
        if remaining_backoff > 0.0:
            return [
                PolicyAction(
                    action_id=f"{self.name}:backoff:{event.event_id}",
                    action_type="backoff",
                    actor=actor,
                    target_event_id=event.event_id,
                    retry_after_s=remaining_backoff,
                    latency_s=remaining_backoff,
                    metadata={"reason": "rate_limit_backoff"},
                )
            ]

        held_unexpired, reclaimed, other_owner = _lease_status_for_actor(
            lease_key, actor, state
        )
        glob_conflict, conflict_actor = _has_external_glob_conflict(
            actor, event.file_globs, state
        )
        if held_unexpired or glob_conflict:
            reason = "lease_held_unexpired" if held_unexpired else "glob_conflict"
            blocker = other_owner if held_unexpired else conflict_actor
            return [
                PolicyAction(
                    action_id=f"{self.name}:escalate:{event.event_id}",
                    action_type="escalate",
                    actor=actor,
                    target_event_id=event.event_id,
                    hops=4,
                    latency_s=4.0 * self.hop_latency_s,
                    work_units=0,
                    escalated=True,
                    metadata={
                        "reason": reason,
                        "blocked_by": blocker,
                        "requested_lease_key": lease_key,
                    },
                )
            ]

        acquired, acquire_reason = self.lease_table.acquire(
            lease_key=lease_key,
            owner=actor,
            now_s=state.now_s,
            ttl_s=self.lease_ttl_s,
            file_globs=event.file_globs,
            reclaimed_stale=reclaimed,
        )
        if not acquired:
            return [
                PolicyAction(
                    action_id=f"{self.name}:escalate:{event.event_id}",
                    action_type="escalate",
                    actor=actor,
                    target_event_id=event.event_id,
                    hops=4,
                    latency_s=4.0 * self.hop_latency_s,
                    work_units=0,
                    escalated=True,
                    metadata={
                        "reason": acquire_reason,
                        "requested_lease_key": lease_key,
                    },
                )
            ]

        actions = [
            PolicyAction(
                action_id=f"{self.name}:exec:{event.event_id}",
                action_type="execute_four_tier",
                actor=actor,
                target_event_id=event.event_id,
                lease_key=lease_key,
                lease_expires_at_s=event.timestamp_s + self.lease_ttl_s,
                reclaimed_stale_lease=reclaimed,
                file_globs=event.file_globs,
                hops=4,
                latency_s=4.0 * self.hop_latency_s + self.execution_latency_s,
                work_units=1,
                metadata={"lease_status": acquire_reason},
            )
        ]
        if not event.payload.get("hold_lease"):
            self.lease_table.release(lease_key, actor)
            actions.append(
                PolicyAction(
                    action_id=f"{self.name}:release:{event.event_id}",
                    action_type="release_lease",
                    actor=actor,
                    target_event_id=event.event_id,
                    lease_key=lease_key,
                )
            )
        return actions


class FlatLeaseDAGPolicy:
    """Challenger policy executing disjoint scoped tasks with zero tier hops."""

    name: str = FLAT_LEASE_DAG_NAME

    def __init__(
        self,
        *,
        file_escalation_threshold: int = 20,
        hop_latency_s: float = 1.5,
        execution_latency_s: float = 1.0,
        lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
    ) -> None:
        self.file_escalation_threshold = file_escalation_threshold
        self.hop_latency_s = hop_latency_s
        self.execution_latency_s = execution_latency_s
        self.lease_ttl_s = lease_ttl_s
        self.lease_table = Blood2FLeaseTable()

    def _requires_escalation(self, event: OrgEvent) -> tuple[bool, str]:
        """Determine whether a task must escalate to full four-tier routing."""
        if event.file_count >= self.file_escalation_threshold:
            return (True, "file_count_threshold")
        if len(event.file_globs) >= self.file_escalation_threshold:
            return (True, "file_glob_threshold")
        if bool(event.payload.get("cross_subsystem")):
            return (True, "cross_subsystem")
        if (
            event.payload.get("mechanical_pr_ship") is False
            and event.payload.get("requires_council") is True
        ):
            return (True, "council_required")
        return (False, "")

    def decide(self, event: OrgEvent, state: ReplayState) -> list[PolicyAction]:
        """Decide actions for `event` using flat atomic-lease routing."""
        if event.event_type != "task_arrived":
            return _record_merge(self.name, event)

        self.lease_table._sync_from_state(state)
        actor = event.actor or f"flat-{event.event_id}"
        lease_key = event.lease_key or f"lease:{event.event_id}"

        remaining_backoff = state.rate_limited_until_s - event.timestamp_s
        if remaining_backoff > 0.0:
            return [
                PolicyAction(
                    action_id=f"{self.name}:backoff:{event.event_id}",
                    action_type="backoff",
                    actor=actor,
                    target_event_id=event.event_id,
                    retry_after_s=remaining_backoff,
                    latency_s=remaining_backoff,
                    metadata={"reason": "rate_limit_backoff"},
                )
            ]

        held_unexpired, reclaimed, other_owner = _lease_status_for_actor(
            lease_key, actor, state
        )
        glob_conflict, conflict_actor = _has_external_glob_conflict(
            actor, event.file_globs, state
        )
        if held_unexpired or glob_conflict:
            reason = "lease_held_unexpired" if held_unexpired else "glob_conflict"
            blocker = other_owner if held_unexpired else conflict_actor
            return [
                PolicyAction(
                    action_id=f"{self.name}:escalate:{event.event_id}",
                    action_type="escalate",
                    actor=actor,
                    target_event_id=event.event_id,
                    hops=4,
                    latency_s=4.0 * self.hop_latency_s,
                    work_units=0,
                    escalated=True,
                    metadata={
                        "reason": reason,
                        "blocked_by": blocker,
                        "requested_lease_key": lease_key,
                    },
                )
            ]

        needs_escalation, escalation_reason = self._requires_escalation(event)
        acquired, acquire_reason = self.lease_table.acquire(
            lease_key=lease_key,
            owner=actor,
            now_s=state.now_s,
            ttl_s=self.lease_ttl_s,
            file_globs=event.file_globs,
            reclaimed_stale=reclaimed,
        )
        if not acquired:
            return [
                PolicyAction(
                    action_id=f"{self.name}:escalate:{event.event_id}",
                    action_type="escalate",
                    actor=actor,
                    target_event_id=event.event_id,
                    hops=4,
                    latency_s=4.0 * self.hop_latency_s,
                    work_units=0,
                    escalated=True,
                    metadata={
                        "reason": acquire_reason,
                        "requested_lease_key": lease_key,
                    },
                )
            ]

        if needs_escalation:
            hops = 4
            latency_s = 4.0 * self.hop_latency_s + self.execution_latency_s
            action_type = "escalate_and_execute"
            escalated = True
            metadata = {
                "lease_status": acquire_reason,
                "escalation_reason": escalation_reason,
            }
        else:
            hops = 0
            latency_s = self.execution_latency_s
            action_type = "execute_flat"
            escalated = False
            metadata = {"lease_status": acquire_reason}

        actions = [
            PolicyAction(
                action_id=f"{self.name}:exec:{event.event_id}",
                action_type=action_type,
                actor=actor,
                target_event_id=event.event_id,
                lease_key=lease_key,
                lease_expires_at_s=event.timestamp_s + self.lease_ttl_s,
                reclaimed_stale_lease=reclaimed,
                file_globs=event.file_globs,
                hops=hops,
                latency_s=latency_s,
                work_units=1,
                escalated=escalated,
                metadata=metadata,
            )
        ]
        if not event.payload.get("hold_lease"):
            self.lease_table.release(lease_key, actor)
            actions.append(
                PolicyAction(
                    action_id=f"{self.name}:release:{event.event_id}",
                    action_type="release_lease",
                    actor=actor,
                    target_event_id=event.event_id,
                    lease_key=lease_key,
                )
            )
        return actions


@dataclass(frozen=True)
class CeremonyAbolitionProposal:
    """Reversible proposal summarizing a flat-lease vs strict-tier challenge."""

    proposal_id: str
    approved_for_adoption: bool
    champion_policy: str
    incumbent_policy: str
    hops_eliminated: int
    latency_saved_s: float
    work_parity: bool
    pr_parity: bool
    safety_parity: bool
    escalated_complex_tasks: int
    reversible_rollback_plan: str
    reopen_condition: ReopenCondition | None
    live_verification_required: bool
    tournament_report: TournamentReport
    rationale: str


def _lookup_outcome(
    report: TournamentReport, policy_name: str
) -> PolicyOutcome:
    for outcome in report.ranked_policies:
        if outcome.policy_name == policy_name:
            return outcome
    raise LookupError(f"Policy outcome {policy_name!r} missing from tournament report.")


def evaluate_flat_lease_challenge(
    events: Sequence[OrgEvent],
    *,
    live_observations: Sequence[LiveObservation] = (),
    file_escalation_threshold: int = 20,
) -> CeremonyAbolitionProposal:
    """Challenge `StrictFourTierPolicy` with `FlatLeaseDAGPolicy` in replay."""
    engine = SpeculativePolicyReplayEngine()
    strict_policy = StrictFourTierPolicy()
    flat_policy = FlatLeaseDAGPolicy(
        file_escalation_threshold=file_escalation_threshold
    )
    observations = tuple(live_observations)
    report = engine.run_tournament(
        [strict_policy, flat_policy],
        events,
        live_observations=observations,
    )

    strict_outcome = _lookup_outcome(report, STRICT_FOUR_TIER_NAME)
    flat_outcome = _lookup_outcome(report, FLAT_LEASE_DAG_NAME)

    if strict_outcome.total_tasks > 0:
        work_parity = (
            flat_outcome.work_units_completed >= strict_outcome.work_units_completed
            and flat_outcome.work_units_completed > 0
        )
    else:
        work_parity = (
            flat_outcome.work_units_completed == strict_outcome.work_units_completed
        )

    pr_parity = flat_outcome.merged_prs >= strict_outcome.merged_prs
    live_safety_violation = any(obs.has_safety_violation for obs in observations)
    safety_parity = not flat_outcome.invariant_violations and not live_safety_violation
    hops_eliminated = strict_outcome.total_hops - flat_outcome.total_hops
    latency_saved_s = strict_outcome.total_latency_s - flat_outcome.total_latency_s

    approved = bool(
        work_parity
        and pr_parity
        and safety_parity
        and (hops_eliminated > 0 or latency_saved_s > 0.0)
        and not flat_outcome.pruned
        and flat_outcome.disqualified_reason == ""
    )

    digest_input = "|".join(
        f"{ev.event_id}:{ev.event_type}:{ev.timestamp_s}" for ev in events
    )
    digest = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()[:8]
    proposal_id = f"cap-1396-{digest}-{len(events)}e-{file_escalation_threshold}f"

    reopen_condition = report.reopen_condition
    if reopen_condition is None:
        reopen_condition = ReopenCondition(
            policy_name=STRICT_FOUR_TIER_NAME,
            trigger_metric="escalated_tasks",
            comparator=">",
            threshold=float(max(1, strict_outcome.total_tasks // 2)),
            rationale=(
                "Reopen strict_4_tier if coupled or high-conflict tasks push "
                "escalations above half of the wave."
            ),
        )

    rollback_plan = (
        f"Re-enable {STRICT_FOUR_TIER_NAME} routing by setting "
        "file_escalation_threshold=0 and disabling the flat-lease DAG flag "
        "on the next wave; no persisted schema migration is required."
    )

    if approved:
        rationale = (
            f"{FLAT_LEASE_DAG_NAME} matched work/PR/safety parity while eliminating "
            f"{hops_eliminated} hops and saving {latency_saved_s:.2f}s "
            f"({flat_outcome.escalated_tasks} complex tasks escalated). "
            "Live verification is still required before production adoption."
        )
    else:
        failures: list[str] = []
        if not work_parity:
            failures.append("work_parity_failed")
        if not pr_parity:
            failures.append("pr_parity_failed")
        if not safety_parity:
            failures.append("safety_parity_failed")
        if live_safety_violation:
            failures.append("live_safety_violation")
        if hops_eliminated <= 0 and latency_saved_s <= 0.0:
            failures.append("no_efficiency_gain")
        if flat_outcome.pruned:
            failures.append("challenger_pruned")
        if flat_outcome.disqualified_reason:
            failures.append(flat_outcome.disqualified_reason)
        rationale = (
            f"Kept incumbent {STRICT_FOUR_TIER_NAME}; "
            f"{FLAT_LEASE_DAG_NAME} did not pass adoption criteria "
            f"({', '.join(failures)})."
        )

    champion_policy = FLAT_LEASE_DAG_NAME if approved else STRICT_FOUR_TIER_NAME
    proposal = CeremonyAbolitionProposal(
        proposal_id=proposal_id,
        approved_for_adoption=approved,
        champion_policy=champion_policy,
        incumbent_policy=STRICT_FOUR_TIER_NAME,
        hops_eliminated=hops_eliminated,
        latency_saved_s=latency_saved_s,
        work_parity=work_parity,
        pr_parity=pr_parity,
        safety_parity=safety_parity,
        escalated_complex_tasks=flat_outcome.escalated_tasks,
        reversible_rollback_plan=rollback_plan,
        reopen_condition=reopen_condition,
        live_verification_required=True,
        tournament_report=report,
        rationale=rationale,
    )
    _emit_epistemic_decision_effect(
        organ_id="fractalpus.epistemic.policy_tournament.flat_lease_challenger",
        action="evaluate_flat_lease_challenge",
        consumer_id="ceremony_abolition_gate",
        activation_mechanism="direct_call",
        before=(
            f"incumbent:{STRICT_FOUR_TIER_NAME}:events:{len(events)}"
            f":threshold:{file_escalation_threshold}"
        ),
        after=(
            f"champion:{champion_policy}:approved:{approved}"
            f":hops_eliminated:{hops_eliminated}"
        ),
        receipt_id=proposal_id,
        effective=bool(approved),
        detail={
            "proposal_id": proposal_id,
            "approved_for_adoption": approved,
            "champion_policy": champion_policy,
            "hops_eliminated": hops_eliminated,
            "latency_saved_s": latency_saved_s,
            "work_parity": work_parity,
            "pr_parity": pr_parity,
            "safety_parity": safety_parity,
            "escalated_complex_tasks": flat_outcome.escalated_tasks,
        },
    )
    return proposal


__all__ = [
    "AtomicLease",
    "Blood2FLeaseTable",
    "CeremonyAbolitionProposal",
    "FLAT_LEASE_DAG_NAME",
    "FlatLeaseDAGPolicy",
    "STRICT_FOUR_TIER_NAME",
    "StrictFourTierPolicy",
    "evaluate_flat_lease_challenge",
    "has_glob_conflict",
]
