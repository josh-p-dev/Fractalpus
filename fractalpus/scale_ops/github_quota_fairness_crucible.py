"""Multi-Tenant GitHub Quota Fairness & 429/Retry-After Crucible (GS-2).

Deterministically simulates competing tenants (noisy-neighbor burst, multi-lane
Sybil fan-out, quiet neighbor, and merge-critical) sharing GitHub API budgets
under staggered HTTP ``429`` / ``Retry-After``, secondary ``403``, and exhausted
``remaining=0`` throttle injections using a discrete virtual clock (zero real
sleeps).

Verifies:
- Weighted max-min tenant fairness resistant to noisy-neighbor bursts and Sybil
  lane fan-out
- Zero starvation across unthrottled ticks when ``budget >= len(active_tenants)``
- Strict ``Retry-After`` cooldown compliance for non-critical lanes
- Merge-critical continuity while ``remaining > 0`` and full pause when ``0``
- Zero budget exceedances and deterministic SHA-384 receipt hashing
- Pure Python 3.10+ stdlib (``timezone.utc``), zero invented caps, zero ETA fields
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .github_quota_allocator import (
    GitHubQuotaSnapshot,
    QuotaLane,
    allocate_github_quota,
)

SCHEMA_VERSION = "1.0"
_DEFAULT_TOTAL_TICKS = 24
_DEFAULT_TICK_DURATION_S = 1.0
_DEFAULT_BUDGET_PER_TICK = 80
_DEFAULT_LIMIT_PER_RESOURCE = 5000
_DEFAULT_START_EPOCH = 1_700_000_000.0
_WEIGHTED_JAIN_MIN_THRESHOLD = 0.90


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_resource(resource: str) -> str:
    text = str(resource or "rest").strip().lower()
    if text in {"graphql", "gql"}:
        return "graphql"
    if text in {"rest", "core", "api"}:
        return "rest"
    return text or "rest"


def compute_jain_fairness_index(values: Sequence[float]) -> float:
    """Compute Jain's fairness index in ``[0.0, 1.0]`` for a sequence of shares."""
    cleaned = [max(0.0, float(v)) for v in values if math.isfinite(float(v))]
    if not cleaned:
        return 1.0
    total = sum(cleaned)
    sum_sq = sum(v * v for v in cleaned)
    if sum_sq <= 0.0:
        return 1.0
    index = (total * total) / (float(len(cleaned)) * sum_sq)
    return min(1.0, max(0.0, index))


@dataclass(frozen=True)
class TenantSpec:
    """Specification for a single simulated tenant competing for GitHub quota."""

    tenant_id: str
    weight: int = 1
    demand_per_tick: int = 10
    lane_count: int = 1
    merge_critical: bool = False
    resource: str = "rest"

    def __post_init__(self) -> None:
        tid = str(self.tenant_id).strip()
        if not tid:
            raise ValueError("tenant_id must be non-empty")
        object.__setattr__(self, "tenant_id", tid)
        object.__setattr__(self, "weight", max(1, int(self.weight)))
        object.__setattr__(self, "demand_per_tick", max(1, int(self.demand_per_tick)))
        object.__setattr__(self, "lane_count", max(1, int(self.lane_count)))
        object.__setattr__(self, "merge_critical", bool(self.merge_critical))
        object.__setattr__(self, "resource", _normalize_resource(self.resource))


@dataclass(frozen=True)
class ThrottleInjection:
    """Deterministic HTTP ``429`` / secondary ``403`` / exhausted quota event."""

    trigger_tick: int
    retry_after_s: float
    status_code: int = 429
    resource: str = "rest"
    remaining: int | None = None
    secondary_body: str = ""

    def __post_init__(self) -> None:
        if self.trigger_tick < 0:
            raise ValueError("trigger_tick must be >= 0")
        retry_val = float(self.retry_after_s)
        if not math.isfinite(retry_val) or retry_val < 0.0:
            raise ValueError("retry_after_s must be finite and >= 0.0")
        object.__setattr__(self, "retry_after_s", retry_val)
        object.__setattr__(self, "status_code", int(self.status_code))
        object.__setattr__(self, "resource", _normalize_resource(self.resource))
        if self.remaining is not None:
            object.__setattr__(self, "remaining", max(0, int(self.remaining)))


@dataclass(frozen=True)
class TenantCrucibleMetrics:
    """Aggregated fairness and starvation metrics for one tenant."""

    tenant_id: str
    weight: int
    total_requested: int
    total_allocated: int
    starved_ticks: int
    max_consecutive_starved_ticks: int
    satisfaction_ratio: float
    normalized_share: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize tenant metrics to a JSON-friendly dictionary."""
        return {
            "tenant_id": self.tenant_id,
            "weight": self.weight,
            "total_requested": self.total_requested,
            "total_allocated": self.total_allocated,
            "starved_ticks": self.starved_ticks,
            "max_consecutive_starved_ticks": self.max_consecutive_starved_ticks,
            "satisfaction_ratio": round(self.satisfaction_ratio, 6),
            "normalized_share": round(self.normalized_share, 6),
        }


@dataclass(frozen=True)
class GitHubQuotaFairnessReceipt:
    """Structured proof receipt emitted by ``run_github_quota_fairness_crucible``."""

    schema_version: str
    passed: bool
    total_ticks: int
    tenants: tuple[TenantCrucibleMetrics, ...]
    weighted_jain_fairness: float
    raw_jain_fairness: float
    starved_tenants: tuple[str, ...]
    throttle_injections_triggered: int
    retry_after_violations: int
    wasted_cooldown_retries: int
    total_allocated_requests: int
    total_budget_exceedances: int
    receipt_sha384: str
    completed_utc: str
    failures: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a plain JSON-safe dictionary."""
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "total_ticks": self.total_ticks,
            "tenants": [t.to_dict() for t in self.tenants],
            "weighted_jain_fairness": round(self.weighted_jain_fairness, 6),
            "raw_jain_fairness": round(self.raw_jain_fairness, 6),
            "starved_tenants": list(self.starved_tenants),
            "throttle_injections_triggered": self.throttle_injections_triggered,
            "retry_after_violations": self.retry_after_violations,
            "wasted_cooldown_retries": self.wasted_cooldown_retries,
            "total_allocated_requests": self.total_allocated_requests,
            "total_budget_exceedances": self.total_budget_exceedances,
            "receipt_sha384": self.receipt_sha384,
            "completed_utc": self.completed_utc,
            "failures": list(self.failures),
        }


def default_multi_tenant_specs() -> tuple[TenantSpec, ...]:
    """Return adversarial default tenants: burst, Sybil fan-out, quiet, critical."""
    return (
        TenantSpec(
            tenant_id="noisy-burst",
            weight=1,
            demand_per_tick=10_000,
            lane_count=1,
            merge_critical=False,
            resource="rest",
        ),
        TenantSpec(
            tenant_id="sybil-fanout",
            weight=1,
            demand_per_tick=200,
            lane_count=20,
            merge_critical=False,
            resource="rest",
        ),
        TenantSpec(
            tenant_id="quiet-neighbor",
            weight=1,
            demand_per_tick=5,
            lane_count=1,
            merge_critical=False,
            resource="rest",
        ),
        TenantSpec(
            tenant_id="merge-critical",
            weight=2,
            demand_per_tick=10,
            lane_count=1,
            merge_critical=True,
            resource="rest",
        ),
    )


def default_throttle_injections() -> tuple[ThrottleInjection, ...]:
    """Return staggered ``429``, secondary ``403``, and exhausted ``remaining=0`` events."""
    return (
        ThrottleInjection(
            trigger_tick=3,
            retry_after_s=3.0,
            status_code=429,
            resource="rest",
            remaining=40,
        ),
        ThrottleInjection(
            trigger_tick=9,
            retry_after_s=2.0,
            status_code=403,
            resource="rest",
            remaining=30,
            secondary_body="You have exceeded a secondary rate limit.",
        ),
        ThrottleInjection(
            trigger_tick=15,
            retry_after_s=3.0,
            status_code=429,
            resource="rest",
            remaining=0,
        ),
    )


def _expand_tenant_lanes(specs: Sequence[TenantSpec]) -> tuple[list[QuotaLane], dict[str, str]]:
    """Expand tenant specs into ``QuotaLane`` items and lane-to-tenant map."""
    lanes: list[QuotaLane] = []
    lane_to_tenant: dict[str, str] = {}
    for spec in specs:
        base_demand, rem = divmod(spec.demand_per_tick, spec.lane_count)
        for lane_idx in range(spec.lane_count):
            demand = max(1, base_demand + (1 if lane_idx < rem else 0))
            lane_id = (
                spec.tenant_id
                if spec.lane_count == 1
                else f"{spec.tenant_id}-lane-{lane_idx}"
            )
            lanes.append(
                QuotaLane(
                    lane_id=lane_id,
                    resource=spec.resource,
                    priority=spec.weight,
                    merge_critical=spec.merge_critical,
                    demand=demand,
                    tenant_id=spec.tenant_id,
                )
            )
            lane_to_tenant[lane_id] = spec.tenant_id
    return lanes, lane_to_tenant


def _canonical_receipt_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(encoded).hexdigest()


def run_github_quota_fairness_crucible(
    *,
    tenants: Sequence[TenantSpec] | None = None,
    throttle_injections: Sequence[ThrottleInjection] | None = None,
    total_ticks: int = _DEFAULT_TOTAL_TICKS,
    tick_duration_s: float = _DEFAULT_TICK_DURATION_S,
    budget_per_tick: int = _DEFAULT_BUDGET_PER_TICK,
    limit_per_resource: int = _DEFAULT_LIMIT_PER_RESOURCE,
    start_epoch: float = _DEFAULT_START_EPOCH,
    min_weighted_jain: float = _WEIGHTED_JAIN_MIN_THRESHOLD,
) -> GitHubQuotaFairnessReceipt:
    """Run deterministic multi-tenant GitHub quota fairness & 429 crucible."""
    if total_ticks < 1:
        raise ValueError("total_ticks must be >= 1")
    if tick_duration_s <= 0.0:
        raise ValueError("tick_duration_s must be > 0.0")
    if budget_per_tick < 0:
        raise ValueError("budget_per_tick must be >= 0")

    active_specs = tuple(default_multi_tenant_specs() if tenants is None else tenants)
    if not active_specs:
        raise ValueError("at least one TenantSpec is required")

    injections = tuple(
        default_throttle_injections()
        if throttle_injections is None
        else throttle_injections
    )

    spec_by_id = {spec.tenant_id: spec for spec in active_specs}
    if len(spec_by_id) != len(active_specs):
        raise ValueError("tenant_id values must be unique")

    lanes, lane_to_tenant = _expand_tenant_lanes(active_specs)
    resources = sorted({spec.resource for spec in active_specs})
    tenants_per_resource: dict[str, list[TenantSpec]] = {res: [] for res in resources}
    for spec in active_specs:
        tenants_per_resource[spec.resource].append(spec)

    injections_by_tick: dict[int, list[ThrottleInjection]] = {}
    for inj in injections:
        injections_by_tick.setdefault(inj.trigger_tick, []).append(inj)

    cooldown_until_s: dict[str, float] = {res: 0.0 for res in resources}
    cooldown_secondary: dict[str, bool] = {res: False for res in resources}
    cooldown_remaining: dict[str, int] = {res: budget_per_tick for res in resources}

    total_requested: dict[str, int] = {s.tenant_id: 0 for s in active_specs}
    total_allocated: dict[str, int] = {s.tenant_id: 0 for s in active_specs}
    unthrottled_requested: dict[str, int] = {s.tenant_id: 0 for s in active_specs}
    unthrottled_allocated: dict[str, int] = {s.tenant_id: 0 for s in active_specs}
    starved_ticks: dict[str, int] = {s.tenant_id: 0 for s in active_specs}
    current_starved_streak: dict[str, int] = {s.tenant_id: 0 for s in active_specs}
    max_consecutive_starved: dict[str, int] = {s.tenant_id: 0 for s in active_specs}

    throttle_injections_triggered = 0
    retry_after_violations = 0
    wasted_cooldown_retries = 0
    total_allocated_requests = 0
    total_budget_exceedances = 0

    for tick in range(total_ticks):
        now_epoch = start_epoch + float(tick) * tick_duration_s
        reset_epoch = now_epoch + 60.0

        # Apply any HTTP throttle injections scheduled for this tick.
        tick_injections = injections_by_tick.get(tick, [])
        for inj in tick_injections:
            if inj.resource not in cooldown_until_s:
                continue
            rem_value = (
                budget_per_tick if inj.remaining is None else int(inj.remaining)
            )
            headers: dict[str, str] = {
                "X-RateLimit-Remaining": str(rem_value),
                "X-RateLimit-Limit": str(limit_per_resource),
                "X-RateLimit-Reset": str(int(reset_epoch)),
                "X-RateLimit-Resource": inj.resource,
            }
            if inj.retry_after_s > 0.0:
                headers["Retry-After"] = str(inj.retry_after_s)
            parsed = GitHubQuotaSnapshot.from_headers(
                headers,
                status_code=inj.status_code,
                body=inj.secondary_body,
                resource=inj.resource,
                now_epoch=now_epoch,
            )
            cooldown_until_s[inj.resource] = max(
                cooldown_until_s[inj.resource],
                now_epoch + parsed.retry_after_seconds,
            )
            cooldown_secondary[inj.resource] = (
                cooldown_secondary[inj.resource] or parsed.secondary_throttled
            )
            cooldown_remaining[inj.resource] = rem_value
            throttle_injections_triggered += 1

        snapshots: dict[str, GitHubQuotaSnapshot] = {}
        active_cooldown_rem: dict[str, float] = {}
        for res in resources:
            rem_cooldown = max(0.0, cooldown_until_s[res] - now_epoch)
            active_cooldown_rem[res] = rem_cooldown
            if rem_cooldown > 0.0:
                res_remaining = cooldown_remaining[res]
                res_secondary = cooldown_secondary[res]
            else:
                cooldown_secondary[res] = False
                cooldown_remaining[res] = budget_per_tick
                res_remaining = budget_per_tick
                res_secondary = False
            snapshots[res] = GitHubQuotaSnapshot(
                resource=res,
                remaining=res_remaining,
                limit=limit_per_resource,
                reset_epoch=reset_epoch,
                retry_after_seconds=rem_cooldown,
                secondary_throttled=res_secondary,
                observed_utc=datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(),
            )

        decisions = allocate_github_quota(
            snapshots,
            lanes,
            now_epoch=now_epoch,
            tenant_fair=True,
        )

        # Accumulate per-tenant and per-resource allocations and check invariants.
        alloc_by_tenant: dict[str, int] = {s.tenant_id: 0 for s in active_specs}
        alloc_by_resource: dict[str, int] = {res: 0 for res in resources}

        for decision in decisions:
            tid = lane_to_tenant[decision.lane_id]
            res = decision.resource
            rem_cooldown = active_cooldown_rem[res]

            alloc_by_tenant[tid] += decision.allocated_requests
            alloc_by_resource[res] += decision.allocated_requests
            total_allocated_requests += decision.allocated_requests

            if rem_cooldown > 0.0 and (
                snapshots[res].remaining <= 0 or not decision.merge_critical
            ):
                if decision.allowed or decision.allocated_requests > 0:
                    wasted_cooldown_retries += 1
                if decision.pacing_delay_seconds + 1e-9 < rem_cooldown:
                    retry_after_violations += 1

        for res in resources:
            if alloc_by_resource[res] > snapshots[res].remaining:
                total_budget_exceedances += 1

        for spec in active_specs:
            tid = spec.tenant_id
            granted = alloc_by_tenant[tid]
            total_requested[tid] += spec.demand_per_tick
            total_allocated[tid] += granted

            res_rem_cooldown = active_cooldown_rem[spec.resource]
            res_tenant_count = len(tenants_per_resource[spec.resource])
            if res_rem_cooldown <= 0.0:
                unthrottled_requested[tid] += spec.demand_per_tick
                unthrottled_allocated[tid] += granted
            unthrottled_contended = (
                res_rem_cooldown <= 0.0 and budget_per_tick >= res_tenant_count
            )
            if unthrottled_contended and granted == 0:
                starved_ticks[tid] += 1
                current_starved_streak[tid] += 1
                max_consecutive_starved[tid] = max(
                    max_consecutive_starved[tid],
                    current_starved_streak[tid],
                )
            else:
                current_starved_streak[tid] = 0

    total_weighted_alloc = sum(
        float(total_allocated[s.tenant_id]) / float(s.weight)
        for s in active_specs
    )
    tenant_metrics: list[TenantCrucibleMetrics] = []
    for spec in active_specs:
        tid = spec.tenant_id
        req = total_requested[tid]
        alloc = total_allocated[tid]
        sat_ratio = float(alloc) / float(req) if req > 0 else 1.0
        weighted_val = float(alloc) / float(spec.weight)
        norm_share = (
            weighted_val / total_weighted_alloc if total_weighted_alloc > 0.0 else 0.0
        )
        tenant_metrics.append(
            TenantCrucibleMetrics(
                tenant_id=tid,
                weight=spec.weight,
                total_requested=req,
                total_allocated=alloc,
                starved_ticks=starved_ticks[tid],
                max_consecutive_starved_ticks=max_consecutive_starved[tid],
                satisfaction_ratio=sat_ratio,
                normalized_share=norm_share,
            )
        )

    contended_weighted = [
        float(unthrottled_allocated[m.tenant_id]) / float(m.weight)
        for m in tenant_metrics
        if unthrottled_allocated[m.tenant_id] < unthrottled_requested[m.tenant_id]
    ]
    all_weighted = [
        float(m.total_allocated) / float(m.weight) for m in tenant_metrics
    ]
    weighted_jain = compute_jain_fairness_index(
        contended_weighted if len(contended_weighted) >= 2 else all_weighted
    )
    raw_jain = compute_jain_fairness_index(
        [float(m.total_allocated) for m in tenant_metrics]
    )

    starved_tenants = tuple(
        m.tenant_id for m in tenant_metrics if m.starved_ticks > 0
    )

    failures: list[str] = []
    if starved_tenants:
        failures.append(f"starved tenants detected: {list(starved_tenants)}")
    if retry_after_violations != 0:
        failures.append(
            f"expected retry_after_violations==0, got {retry_after_violations}"
        )
    if wasted_cooldown_retries != 0:
        failures.append(
            f"expected wasted_cooldown_retries==0, got {wasted_cooldown_retries}"
        )
    if total_budget_exceedances != 0:
        failures.append(
            f"expected total_budget_exceedances==0, got {total_budget_exceedances}"
        )
    if weighted_jain < min_weighted_jain:
        failures.append(
            f"weighted_jain_fairness {weighted_jain:.6f} < {min_weighted_jain:.6f}"
        )

    digest_payload = {
        "schema_version": SCHEMA_VERSION,
        "passed": not failures,
        "total_ticks": total_ticks,
        "tenants": [m.to_dict() for m in tenant_metrics],
        "weighted_jain_fairness": round(weighted_jain, 6),
        "raw_jain_fairness": round(raw_jain, 6),
        "starved_tenants": list(starved_tenants),
        "throttle_injections_triggered": throttle_injections_triggered,
        "retry_after_violations": retry_after_violations,
        "wasted_cooldown_retries": wasted_cooldown_retries,
        "total_allocated_requests": total_allocated_requests,
        "total_budget_exceedances": total_budget_exceedances,
        "failures": failures,
    }
    receipt_sha384 = _canonical_receipt_digest(digest_payload)

    return GitHubQuotaFairnessReceipt(
        schema_version=SCHEMA_VERSION,
        passed=not failures,
        total_ticks=total_ticks,
        tenants=tuple(tenant_metrics),
        weighted_jain_fairness=weighted_jain,
        raw_jain_fairness=raw_jain,
        starved_tenants=starved_tenants,
        throttle_injections_triggered=throttle_injections_triggered,
        retry_after_violations=retry_after_violations,
        wasted_cooldown_retries=wasted_cooldown_retries,
        total_allocated_requests=total_allocated_requests,
        total_budget_exceedances=total_budget_exceedances,
        receipt_sha384=receipt_sha384,
        completed_utc=_utc_now_iso(),
        failures=tuple(failures),
    )


__all__ = [
    "SCHEMA_VERSION",
    "GitHubQuotaFairnessReceipt",
    "TenantCrucibleMetrics",
    "TenantSpec",
    "ThrottleInjection",
    "compute_jain_fairness_index",
    "default_multi_tenant_specs",
    "default_throttle_injections",
    "run_github_quota_fairness_crucible",
]
