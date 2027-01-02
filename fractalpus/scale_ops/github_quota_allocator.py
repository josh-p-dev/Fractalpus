"""Live GitHub API Quota Allocator & Secondary-Throttle Pacer (FJ-3).

Allocates REST and GraphQL request budgets proportionally across active lanes
driven strictly by live GitHub response telemetry:

- ``X-RateLimit-Remaining``
- ``X-RateLimit-Limit`` (optional)
- ``X-RateLimit-Reset`` (UTC epoch seconds)
- ``Retry-After`` and secondary HTTP ``403`` / ``429`` throttle signals

Zero invented static caps or floor sleeps are used. When remaining quota is
ample, active lanes receive immediate proportional allocations with ``0.0``
pacing delay. When remaining quota is low or a secondary throttle /
``Retry-After`` signal is active, merge-critical lanes are prioritized while
non-critical lanes are paced from live cooldown and reset deltas.
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

_SECONDARY_403_PHRASES: tuple[str, ...] = (
    "secondary rate limit",
    "abuse detection",
    "rate limit exceeded",
    "too many requests",
    "retry later",
)

_LOW_QUOTA_RATIO = 0.15


def _utc_iso(epoch_seconds: float) -> str:
    if not math.isfinite(epoch_seconds) or epoch_seconds <= 0.0:
        return ""
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat()


def _normalize_resource(resource: str) -> str:
    text = str(resource or "rest").strip().lower()
    if text in {"graphql", "gql"}:
        return "graphql"
    if text in {"rest", "core", "api"}:
        return "rest"
    return text or "rest"


def _parse_int_header(value: Any, *, default: int | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(str(value).strip())
    except ValueError:
        return default
    return parsed


def _parse_float_header(value: Any, *, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(str(value).strip())
    except ValueError:
        return default
    if not math.isfinite(parsed):
        return default
    return max(0.0, parsed)


def _parse_retry_after(value: Any, *, now_epoch: float) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        seconds = float(value)
        return max(0.0, seconds) if math.isfinite(seconds) else 0.0

    text = str(value).strip()
    if not text:
        return 0.0

    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        return max(0.0, seconds) if math.isfinite(seconds) else 0.0

    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return 0.0
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    ref_dt = datetime.fromtimestamp(now_epoch, tz=timezone.utc)
    delta = (dt - ref_dt).total_seconds()
    return max(0.0, delta) if math.isfinite(delta) else 0.0


def _detect_secondary_throttle(
    *,
    status_code: int | None,
    headers: Mapping[str, str],
    body: str,
) -> bool:
    if status_code == 429:
        return True
    if status_code != 403:
        return False
    if headers.get("retry-after"):
        return True
    if headers.get("x-ratelimit-remaining") == "0":
        return True
    lowered_body = body.lower()
    return any(phrase in lowered_body for phrase in _SECONDARY_403_PHRASES)


@dataclass(frozen=True)
class GitHubQuotaSnapshot:
    """Live GitHub API rate-limit snapshot for a single resource surface."""

    resource: str = "rest"
    remaining: int = 0
    limit: int | None = None
    reset_epoch: float = 0.0
    retry_after_seconds: float = 0.0
    secondary_throttled: bool = False
    observed_utc: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "resource", _normalize_resource(self.resource))
        object.__setattr__(self, "remaining", max(0, int(self.remaining)))
        if self.limit is not None:
            object.__setattr__(self, "limit", max(0, int(self.limit)))
        reset_val = float(self.reset_epoch)
        object.__setattr__(
            self,
            "reset_epoch",
            max(0.0, reset_val) if math.isfinite(reset_val) else 0.0,
        )
        retry_val = float(self.retry_after_seconds)
        object.__setattr__(
            self,
            "retry_after_seconds",
            max(0.0, retry_val) if math.isfinite(retry_val) else 0.0,
        )
        object.__setattr__(self, "secondary_throttled", bool(self.secondary_throttled))

    @property
    def reset_utc(self) -> str:
        """Return ISO-8601 UTC timestamp for ``reset_epoch``."""
        return _utc_iso(self.reset_epoch)

    @property
    def is_exhausted(self) -> bool:
        """Return True when live remaining budget is zero."""
        return self.remaining <= 0

    def is_low(self, *, total_demand: int = 0) -> bool:
        """Return True when remaining budget is constrained relative to limit or demand."""
        if self.remaining <= 0:
            return True
        if (
            self.limit is not None
            and self.limit > 0
            and (self.remaining / float(self.limit)) <= _LOW_QUOTA_RATIO
        ):
            return True
        return total_demand > 0 and self.remaining < total_demand

    @classmethod
    def from_headers(
        cls,
        headers: Mapping[str, Any],
        *,
        status_code: int = 200,
        body: str = "",
        resource: str = "rest",
        now_epoch: float | None = None,
    ) -> GitHubQuotaSnapshot:
        """Construct a snapshot from live GitHub HTTP response headers."""
        now = time.time() if now_epoch is None else float(now_epoch)
        lowered = {
            str(key).strip().lower(): str(val).strip()
            for key, val in headers.items()
            if val is not None
        }
        resolved_resource = lowered.get("x-ratelimit-resource") or resource
        remaining = _parse_int_header(lowered.get("x-ratelimit-remaining"), default=0)
        limit = _parse_int_header(lowered.get("x-ratelimit-limit"), default=None)
        reset_epoch = _parse_float_header(lowered.get("x-ratelimit-reset"), default=0.0)
        retry_after_s = _parse_retry_after(lowered.get("retry-after"), now_epoch=now)
        secondary = _detect_secondary_throttle(
            status_code=status_code,
            headers=lowered,
            body=body,
        )
        return cls(
            resource=resolved_resource,
            remaining=0 if remaining is None else remaining,
            limit=limit,
            reset_epoch=reset_epoch,
            retry_after_seconds=retry_after_s,
            secondary_throttled=secondary,
            observed_utc=_utc_iso(now),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the snapshot to a JSON-friendly dictionary."""
        return {
            "resource": self.resource,
            "remaining": self.remaining,
            "limit": self.limit,
            "reset_epoch": round(self.reset_epoch, 6),
            "reset_utc": self.reset_utc,
            "retry_after_seconds": round(self.retry_after_seconds, 6),
            "secondary_throttled": self.secondary_throttled,
            "observed_utc": self.observed_utc,
        }


@dataclass(frozen=True)
class QuotaLane:
    """Descriptor for an active lane requesting GitHub API budget."""

    lane_id: str
    resource: str = "rest"
    priority: int = 1
    merge_critical: bool = False
    demand: int = 1
    tenant_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "lane_id", str(self.lane_id).strip())
        object.__setattr__(self, "resource", _normalize_resource(self.resource))
        object.__setattr__(self, "priority", max(1, int(self.priority)))
        object.__setattr__(self, "merge_critical", bool(self.merge_critical))
        object.__setattr__(self, "demand", max(1, int(self.demand)))
        object.__setattr__(self, "tenant_id", str(self.tenant_id).strip())

    @property
    def effective_tenant_id(self) -> str:
        """Return explicit ``tenant_id`` when set, otherwise fall back to ``lane_id``."""
        return self.tenant_id or self.lane_id


@dataclass(frozen=True)
class QuotaAllocationDecision:
    """Per-lane GitHub API quota allocation and pacing decision."""

    lane_id: str
    resource: str
    priority: int
    merge_critical: bool
    allowed: bool
    allocated_requests: int
    pacing_delay_seconds: float
    reason: str
    reset_utc: str
    retry_after_seconds: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize the allocation decision to a JSON-friendly dictionary."""
        return {
            "lane_id": self.lane_id,
            "resource": self.resource,
            "priority": self.priority,
            "merge_critical": self.merge_critical,
            "allowed": self.allowed,
            "allocated_requests": self.allocated_requests,
            "pacing_delay_seconds": round(self.pacing_delay_seconds, 6),
            "reason": self.reason,
            "reset_utc": self.reset_utc,
            "retry_after_seconds": round(self.retry_after_seconds, 6),
        }


def _coerce_lane(item: QuotaLane | Mapping[str, Any]) -> QuotaLane:
    if isinstance(item, QuotaLane):
        return item
    lane_id = item.get("lane_id") or item.get("id") or ""
    raw_demand = item.get("demand", item.get("weight", 1))
    return QuotaLane(
        lane_id=str(lane_id),
        resource=str(item.get("resource", "rest")),
        priority=int(item.get("priority", 1)),
        merge_critical=bool(item.get("merge_critical", False)),
        demand=int(raw_demand),
        tenant_id=str(item.get("tenant_id", "")),
    )


def _normalize_snapshots(
    snapshot_or_snapshots: (
        GitHubQuotaSnapshot
        | Sequence[GitHubQuotaSnapshot]
        | Mapping[str, GitHubQuotaSnapshot]
    ),
) -> dict[str, GitHubQuotaSnapshot]:
    if isinstance(snapshot_or_snapshots, GitHubQuotaSnapshot):
        return {snapshot_or_snapshots.resource: snapshot_or_snapshots}
    if isinstance(snapshot_or_snapshots, Mapping):
        return {
            _normalize_resource(key): snap
            for key, snap in snapshot_or_snapshots.items()
        }
    return {snap.resource: snap for snap in snapshot_or_snapshots}


def _proportional_split(budget: int, weights: Sequence[float]) -> list[int]:
    """Split ``budget`` across lanes proportionally using largest remainder."""
    count = len(weights)
    if count == 0 or budget <= 0:
        return [0] * count
    total_weight = sum(max(0.0, w) for w in weights)
    if total_weight <= 0.0:
        total_weight = float(count)
        normalized = [1.0] * count
    else:
        normalized = [max(0.0, w) for w in weights]

    exact = [(budget * w) / total_weight for w in normalized]
    floors = [math.floor(val) for val in exact]
    remainder = budget - sum(floors)
    if remainder > 0:
        order = sorted(
            range(count),
            key=lambda idx: (exact[idx] - floors[idx], normalized[idx], -idx),
            reverse=True,
        )
        for idx in order[:remainder]:
            floors[idx] += 1
    return floors


def _weighted_fair_tenant_split(
    budget: int,
    lanes: Sequence[QuotaLane],
    indices: Sequence[int],
) -> dict[int, int]:
    """Allocate ``budget`` across ``indices`` via weighted max-min tenant water-filling.

    Groups lanes by ``effective_tenant_id`` so multi-lane fan-out (Sybil inflation)
    cannot multiply a tenant's share. Tenant weight is the maximum priority across
    the tenant's lanes in the group.
    """
    result = {idx: 0 for idx in indices}
    if not indices or budget <= 0:
        return result

    tenant_groups: dict[str, list[int]] = {}
    for idx in indices:
        tid = lanes[idx].effective_tenant_id
        tenant_groups.setdefault(tid, []).append(idx)

    tenant_order = list(tenant_groups.keys())
    tenant_weight = {
        tid: float(max(lanes[i].priority for i in group))
        for tid, group in tenant_groups.items()
    }
    tenant_demand = {
        tid: sum(lanes[i].demand for i in group)
        for tid, group in tenant_groups.items()
    }
    tenant_allocs = {tid: 0 for tid in tenant_order}

    hungry = [tid for tid in tenant_order if tenant_demand[tid] > 0]
    remaining = int(budget)
    while remaining > 0 and hungry:
        weights_sub = [tenant_weight[tid] for tid in hungry]
        shares = _proportional_split(remaining, weights_sub)
        satisfied_any = False
        still_hungry: list[str] = []
        for tid, share in zip(hungry, shares):
            need = tenant_demand[tid] - tenant_allocs[tid]
            if share >= need:
                tenant_allocs[tid] += need
                remaining -= need
                satisfied_any = True
            else:
                still_hungry.append(tid)
        if not satisfied_any:
            for tid, share in zip(hungry, shares):
                tenant_allocs[tid] += share
            remaining = 0
            break
        hungry = still_hungry

    # Starvation-free guarantee across tenants with positive demand.
    positive_tenants = [tid for tid in tenant_order if tenant_demand[tid] > 0]
    if budget >= len(positive_tenants):
        for tid in positive_tenants:
            if tenant_allocs[tid] > 0:
                continue
            donors = [d for d in positive_tenants if tenant_allocs[d] > 1]
            if not donors:
                break
            donor = max(donors, key=lambda d: (tenant_allocs[d], -tenant_order.index(d)))
            tenant_allocs[donor] -= 1
            tenant_allocs[tid] += 1

    # Split each tenant's grant proportionally across its own lanes.
    for tid, group in tenant_groups.items():
        grant = tenant_allocs[tid]
        if grant <= 0:
            continue
        lane_weights = [float(lanes[i].demand) for i in group]
        lane_allocs = _proportional_split(grant, lane_weights)
        if grant >= len(group):
            for pos in range(len(group)):
                if lane_allocs[pos] > 0:
                    continue
                donor_positions = [p for p in range(len(group)) if lane_allocs[p] > 1]
                if not donor_positions:
                    break
                donor_pos = max(donor_positions, key=lambda p: (lane_allocs[p], -p))
                lane_allocs[donor_pos] -= 1
                lane_allocs[pos] += 1
        for idx, alloc in zip(group, lane_allocs):
            result[idx] = alloc

    return result


def _allocate_group(
    snapshot: GitHubQuotaSnapshot,
    lanes: list[QuotaLane],
    *,
    now_epoch: float,
    retry_after_override_seconds: float,
    secondary_throttled_override: bool,
    tenant_fair: bool = False,
) -> dict[int, QuotaAllocationDecision]:
    reset_delta = max(0.0, snapshot.reset_epoch - now_epoch)
    effective_retry_after = max(
        0.0,
        snapshot.retry_after_seconds,
        float(retry_after_override_seconds),
    )
    throttled = snapshot.secondary_throttled or bool(secondary_throttled_override)
    reset_utc = snapshot.reset_utc
    decisions: dict[int, QuotaAllocationDecision] = {}

    # 1. Exhausted quota: pace strictly against real reset delta / Retry-After.
    if snapshot.remaining <= 0:
        delay = max(effective_retry_after, reset_delta)
        reason = (
            "quota_exhausted_retry_after"
            if effective_retry_after > reset_delta and effective_retry_after > 0.0
            else "quota_exhausted_wait_reset"
        )
        for idx, lane in enumerate(lanes):
            decisions[idx] = QuotaAllocationDecision(
                lane_id=lane.lane_id,
                resource=lane.resource,
                priority=lane.priority,
                merge_critical=lane.merge_critical,
                allowed=False,
                allocated_requests=0,
                pacing_delay_seconds=delay,
                reason=reason,
                reset_utc=reset_utc,
                retry_after_seconds=effective_retry_after,
            )
        return decisions

    critical_indices = [idx for idx, lane in enumerate(lanes) if lane.merge_critical]
    non_critical_indices = [idx for idx, lane in enumerate(lanes) if not lane.merge_critical]
    total_demand = sum(lane.demand for lane in lanes)

    # 2. Active Retry-After or secondary 403/429 throttle:
    #    prioritize merge-critical lanes while pacing non-critical lanes.
    if effective_retry_after > 0.0 or throttled:
        if critical_indices:
            if tenant_fair:
                crit_alloc_map = _weighted_fair_tenant_split(
                    snapshot.remaining,
                    lanes,
                    critical_indices,
                )
                crit_allocs = [crit_alloc_map[idx] for idx in critical_indices]
            else:
                crit_weights = [
                    float(lanes[idx].demand * lanes[idx].priority)
                    for idx in critical_indices
                ]
                crit_allocs = _proportional_split(snapshot.remaining, crit_weights)
            for idx, alloc in zip(critical_indices, crit_allocs):
                lane = lanes[idx]
                decisions[idx] = QuotaAllocationDecision(
                    lane_id=lane.lane_id,
                    resource=lane.resource,
                    priority=lane.priority,
                    merge_critical=True,
                    allowed=alloc > 0,
                    allocated_requests=alloc,
                    pacing_delay_seconds=0.0 if alloc > 0 else effective_retry_after,
                    reason=(
                        "throttle_merge_critical_priority"
                        if alloc > 0
                        else "throttle_exhausted_for_critical"
                    ),
                    reset_utc=reset_utc,
                    retry_after_seconds=effective_retry_after,
                )

        non_crit_delay = (
            effective_retry_after
            if effective_retry_after > 0.0
            else (reset_delta / float(snapshot.remaining) if reset_delta > 0.0 else 1.0)
        )
        non_crit_reason = (
            "secondary_throttle_paced" if throttled else "retry_after_paced"
        )
        for idx in non_critical_indices:
            lane = lanes[idx]
            decisions[idx] = QuotaAllocationDecision(
                lane_id=lane.lane_id,
                resource=lane.resource,
                priority=lane.priority,
                merge_critical=False,
                allowed=False,
                allocated_requests=0,
                pacing_delay_seconds=non_crit_delay,
                reason=non_crit_reason,
                reset_utc=reset_utc,
                retry_after_seconds=effective_retry_after,
            )
        return decisions

    # 3. Low remaining quota: prioritize merge-critical lanes and pace non-critical lanes.
    if snapshot.is_low(total_demand=total_demand):
        remaining_after_critical = snapshot.remaining
        if critical_indices:
            crit_demand = sum(lanes[idx].demand for idx in critical_indices)
            crit_budget = min(snapshot.remaining, max(crit_demand, len(critical_indices)))
            if tenant_fair:
                crit_alloc_map = _weighted_fair_tenant_split(
                    crit_budget,
                    lanes,
                    critical_indices,
                )
                crit_allocs = [crit_alloc_map[idx] for idx in critical_indices]
            else:
                crit_weights = [
                    float(lanes[idx].demand * lanes[idx].priority)
                    for idx in critical_indices
                ]
                crit_allocs = _proportional_split(crit_budget, crit_weights)
            remaining_after_critical = max(0, snapshot.remaining - sum(crit_allocs))
            for idx, alloc in zip(critical_indices, crit_allocs):
                lane = lanes[idx]
                decisions[idx] = QuotaAllocationDecision(
                    lane_id=lane.lane_id,
                    resource=lane.resource,
                    priority=lane.priority,
                    merge_critical=True,
                    allowed=alloc > 0,
                    allocated_requests=alloc,
                    pacing_delay_seconds=(
                        0.0 if alloc > 0 else max(reset_delta, 0.0)
                    ),
                    reason=(
                        "low_quota_merge_critical_priority"
                        if alloc > 0
                        else "low_quota_wait_reset"
                    ),
                    reset_utc=reset_utc,
                    retry_after_seconds=0.0,
                )

        if non_critical_indices:
            pacing_per_req = (
                reset_delta / float(max(1, snapshot.remaining))
                if reset_delta > 0.0
                else 0.0
            )
            if remaining_after_critical <= 0:
                for idx in non_critical_indices:
                    lane = lanes[idx]
                    decisions[idx] = QuotaAllocationDecision(
                        lane_id=lane.lane_id,
                        resource=lane.resource,
                        priority=lane.priority,
                        merge_critical=False,
                        allowed=False,
                        allocated_requests=0,
                        pacing_delay_seconds=(
                            reset_delta if reset_delta > 0.0 else pacing_per_req
                        ),
                        reason="low_quota_paced_for_critical",
                        reset_utc=reset_utc,
                        retry_after_seconds=0.0,
                    )
            else:
                if tenant_fair:
                    non_crit_alloc_map = _weighted_fair_tenant_split(
                        remaining_after_critical,
                        lanes,
                        non_critical_indices,
                    )
                    non_crit_allocs = [
                        non_crit_alloc_map[idx] for idx in non_critical_indices
                    ]
                else:
                    non_crit_weights = [
                        float(lanes[idx].demand * lanes[idx].priority)
                        for idx in non_critical_indices
                    ]
                    non_crit_allocs = _proportional_split(
                        remaining_after_critical,
                        non_crit_weights,
                    )
                for idx, alloc in zip(non_critical_indices, non_crit_allocs):
                    lane = lanes[idx]
                    allowed = alloc > 0
                    decisions[idx] = QuotaAllocationDecision(
                        lane_id=lane.lane_id,
                        resource=lane.resource,
                        priority=lane.priority,
                        merge_critical=False,
                        allowed=allowed,
                        allocated_requests=alloc,
                        pacing_delay_seconds=(
                            pacing_per_req if allowed else reset_delta
                        ),
                        reason=(
                            "low_quota_proportional_paced"
                            if allowed
                            else "low_quota_paced_for_critical"
                        ),
                        reset_utc=reset_utc,
                        retry_after_seconds=0.0,
                    )
        return decisions

    # 4. Ample remaining quota: immediate allocation with 0.0 delay.
    if tenant_fair:
        fair_map = _weighted_fair_tenant_split(
            snapshot.remaining,
            lanes,
            list(range(len(lanes))),
        )
        allocs = [fair_map[idx] for idx in range(len(lanes))]
        ample_reason = "ample_quota_weighted_fair"
    else:
        weights = [float(lane.demand * lane.priority) for lane in lanes]
        allocs = _proportional_split(snapshot.remaining, weights)
        ample_reason = "ample_quota_proportional"
    for idx, (lane, alloc) in enumerate(zip(lanes, allocs)):
        decisions[idx] = QuotaAllocationDecision(
            lane_id=lane.lane_id,
            resource=lane.resource,
            priority=lane.priority,
            merge_critical=lane.merge_critical,
            allowed=alloc > 0,
            allocated_requests=alloc,
            pacing_delay_seconds=0.0,
            reason=ample_reason,
            reset_utc=reset_utc,
            retry_after_seconds=0.0,
        )
    return decisions


def allocate_github_quota(
    snapshot_or_snapshots: (
        GitHubQuotaSnapshot
        | Sequence[GitHubQuotaSnapshot]
        | Mapping[str, GitHubQuotaSnapshot]
    ),
    lanes: Sequence[QuotaLane | Mapping[str, Any]],
    *,
    now_epoch: float | None = None,
    retry_after_override_seconds: float = 0.0,
    secondary_throttled: bool = False,
    tenant_fair: bool = False,
) -> list[QuotaAllocationDecision]:
    """Allocate REST/GraphQL GitHub API budgets proportionally across active lanes."""
    coerced_lanes = [_coerce_lane(item) for item in lanes]
    if not coerced_lanes:
        return []

    snapshots = _normalize_snapshots(snapshot_or_snapshots)
    now = time.time() if now_epoch is None else float(now_epoch)

    grouped_indices: dict[str, list[int]] = {}
    for global_idx, lane in enumerate(coerced_lanes):
        grouped_indices.setdefault(lane.resource, []).append(global_idx)

    results: list[QuotaAllocationDecision | None] = [None] * len(coerced_lanes)
    for resource, indices in grouped_indices.items():
        group_lanes = [coerced_lanes[i] for i in indices]
        snap = snapshots.get(resource)
        if snap is None:
            for global_idx, lane in zip(indices, group_lanes):
                results[global_idx] = QuotaAllocationDecision(
                    lane_id=lane.lane_id,
                    resource=lane.resource,
                    priority=lane.priority,
                    merge_critical=lane.merge_critical,
                    allowed=False,
                    allocated_requests=0,
                    pacing_delay_seconds=max(0.0, float(retry_after_override_seconds)),
                    reason="missing_quota_snapshot",
                    reset_utc="",
                    retry_after_seconds=max(0.0, float(retry_after_override_seconds)),
                )
            continue

        group_decisions = _allocate_group(
            snap,
            group_lanes,
            now_epoch=now,
            retry_after_override_seconds=retry_after_override_seconds,
            secondary_throttled_override=secondary_throttled,
            tenant_fair=tenant_fair,
        )
        for local_idx, decision in group_decisions.items():
            results[indices[local_idx]] = decision

    return [item for item in results if item is not None]


def run_fairness_crucible(
    *,
    tenants: Sequence[Any] | None = None,
    throttle_injections: Sequence[Any] | None = None,
    total_ticks: int = 24,
    tick_duration_s: float = 1.0,
    budget_per_tick: int = 80,
    limit_per_resource: int = 5000,
    start_epoch: float = 1_700_000_000.0,
    min_weighted_jain: float = 0.90,
) -> Any:
    """Delegate to the multi-tenant GitHub quota fairness & 429 crucible."""
    from .github_quota_fairness_crucible import run_github_quota_fairness_crucible

    return run_github_quota_fairness_crucible(
        tenants=tenants,
        throttle_injections=throttle_injections,
        total_ticks=total_ticks,
        tick_duration_s=tick_duration_s,
        budget_per_tick=budget_per_tick,
        limit_per_resource=limit_per_resource,
        start_epoch=start_epoch,
        min_weighted_jain=min_weighted_jain,
    )


__all__ = [
    "GitHubQuotaSnapshot",
    "QuotaAllocationDecision",
    "QuotaLane",
    "allocate_github_quota",
    "run_fairness_crucible",
]
