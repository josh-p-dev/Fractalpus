"""Tests for GS-2 (#9200) Multi-Tenant GitHub Quota Fairness & 429 Crucible."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

from fractalpus.scale_ops import github_quota_allocator as allocator_mod
from fractalpus.scale_ops import github_quota_fairness_crucible as crucible_mod
from fractalpus.scale_ops.github_quota_allocator import (
    GitHubQuotaSnapshot,
    QuotaLane,
    allocate_github_quota,
)
from fractalpus.scale_ops.github_quota_fairness_crucible import (
    TenantSpec,
    ThrottleInjection,
    compute_jain_fairness_index,
    run_github_quota_fairness_crucible,
)

_NOW_EPOCH = 1_700_000_000.0
_BANNED_CAP_PREFIXES = ("HARD_CAP_", "MAX_REQUESTS_", "MAX_WORKERS", "MAX_TABS")


def test_default_crucible_passes_all_invariants() -> None:
    receipt = run_github_quota_fairness_crucible()

    assert receipt.passed is True
    assert receipt.failures == ()
    assert receipt.starved_tenants == ()
    assert receipt.retry_after_violations == 0
    assert receipt.wasted_cooldown_retries == 0
    assert receipt.total_budget_exceedances == 0
    assert receipt.throttle_injections_triggered == 3
    assert receipt.weighted_jain_fairness >= 0.90
    assert len(receipt.receipt_sha384) == 96
    assert receipt.total_allocated_requests > 0

    by_id = {m.tenant_id: m for m in receipt.tenants}
    assert set(by_id) == {"noisy-burst", "sybil-fanout", "quiet-neighbor", "merge-critical"}
    for m in receipt.tenants:
        assert m.starved_ticks == 0
        assert m.max_consecutive_starved_ticks == 0
        assert m.total_allocated > 0


def test_noisy_burst_and_sybil_fanout_cannot_starve_quiet_tenant() -> None:
    snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=80,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 60.0,
    )
    lanes = [
        QuotaLane(
            lane_id="noisy",
            tenant_id="noisy-burst",
            resource="rest",
            priority=1,
            demand=10_000,
        ),
        QuotaLane(
            lane_id="quiet",
            tenant_id="quiet-neighbor",
            resource="rest",
            priority=1,
            demand=5,
        ),
    ]
    for idx in range(20):
        lanes.append(
            QuotaLane(
                lane_id=f"sybil-{idx}",
                tenant_id="sybil-fanout",
                resource="rest",
                priority=1,
                demand=10,
            )
        )

    decisions = allocate_github_quota(snap, lanes, now_epoch=_NOW_EPOCH, tenant_fair=True)
    by_tenant: dict[str, int] = {}
    for dec in decisions:
        tid = "sybil-fanout" if dec.lane_id.startswith("sybil-") else (
            "noisy-burst" if dec.lane_id == "noisy" else "quiet-neighbor"
        )
        by_tenant[tid] = by_tenant.get(tid, 0) + dec.allocated_requests

    assert by_tenant["quiet-neighbor"] == 5
    assert by_tenant["noisy-burst"] > 0
    assert by_tenant["sybil-fanout"] > 0
    assert abs(by_tenant["noisy-burst"] - by_tenant["sybil-fanout"]) <= 1
    assert sum(by_tenant.values()) == 80


def test_weighted_fairness_under_skewed_weights() -> None:
    specs = (
        TenantSpec(tenant_id="t4", weight=4, demand_per_tick=1000, resource="rest"),
        TenantSpec(tenant_id="t2", weight=2, demand_per_tick=1000, resource="rest"),
        TenantSpec(tenant_id="t1a", weight=1, demand_per_tick=1000, resource="rest"),
        TenantSpec(tenant_id="t1b", weight=1, demand_per_tick=1000, resource="rest"),
    )
    receipt = run_github_quota_fairness_crucible(
        tenants=specs,
        throttle_injections=(),
        total_ticks=10,
        budget_per_tick=80,
    )
    assert receipt.passed is True
    assert receipt.weighted_jain_fairness >= 0.999
    assert receipt.starved_tenants == ()

    by_id = {m.tenant_id: m for m in receipt.tenants}
    assert by_id["t4"].total_allocated == 400
    assert by_id["t2"].total_allocated == 200
    assert by_id["t1a"].total_allocated == 100
    assert by_id["t1b"].total_allocated == 100


def test_water_filling_surplus_redistribution() -> None:
    snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=100,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 60.0,
    )
    lanes = [
        QuotaLane(lane_id="quiet", tenant_id="quiet", priority=1, demand=10),
        QuotaLane(lane_id="hungry-a", tenant_id="hungry-a", priority=2, demand=100),
        QuotaLane(lane_id="hungry-b", tenant_id="hungry-b", priority=1, demand=100),
    ]
    decisions = {
        d.lane_id: d
        for d in allocate_github_quota(snap, lanes, now_epoch=_NOW_EPOCH, tenant_fair=True)
    }

    assert decisions["quiet"].allocated_requests == 10
    assert decisions["hungry-a"].allocated_requests == 60
    assert decisions["hungry-b"].allocated_requests == 30
    assert sum(d.allocated_requests for d in decisions.values()) == 100

    # Ample quota marks reason as ample_quota_weighted_fair.
    ample_snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=5000,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 60.0,
    )
    ample_decisions = allocate_github_quota(
        ample_snap,
        lanes,
        now_epoch=_NOW_EPOCH,
        tenant_fair=True,
    )
    for dec in ample_decisions:
        assert dec.allowed is True
        assert dec.pacing_delay_seconds == 0.0
        assert dec.reason == "ample_quota_weighted_fair"


def test_retry_after_secondary_403_and_exhausted_compliance() -> None:
    lanes = [
        QuotaLane(lane_id="crit", tenant_id="crit", priority=2, merge_critical=True, demand=5),
        QuotaLane(lane_id="bg", tenant_id="bg", priority=1, merge_critical=False, demand=5),
    ]

    # 429 with remaining > 0 allows merge-critical and paces non-critical.
    snap_429 = GitHubQuotaSnapshot.from_headers(
        {"X-RateLimit-Remaining": "20", "X-RateLimit-Limit": "5000", "Retry-After": "4"},
        status_code=429,
        now_epoch=_NOW_EPOCH,
    )
    dec_429 = {
        d.lane_id: d
        for d in allocate_github_quota(snap_429, lanes, now_epoch=_NOW_EPOCH, tenant_fair=True)
    }
    assert dec_429["crit"].allowed is True
    assert dec_429["bg"].allowed is False
    assert dec_429["bg"].allocated_requests == 0
    assert dec_429["bg"].pacing_delay_seconds >= 4.0

    # Secondary 403 with remaining > 0 allows merge-critical and paces non-critical.
    snap_403 = GitHubQuotaSnapshot.from_headers(
        {"X-RateLimit-Remaining": "25", "X-RateLimit-Limit": "5000", "Retry-After": "3"},
        status_code=403,
        body="You have exceeded a secondary rate limit.",
        now_epoch=_NOW_EPOCH,
    )
    dec_403 = {
        d.lane_id: d
        for d in allocate_github_quota(snap_403, lanes, now_epoch=_NOW_EPOCH, tenant_fair=True)
    }
    assert dec_403["crit"].allowed is True
    assert dec_403["bg"].allowed is False
    assert dec_403["bg"].pacing_delay_seconds >= 3.0

    # Exhausted remaining=0 pauses ALL lanes including merge-critical.
    snap_zero = GitHubQuotaSnapshot.from_headers(
        {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Reset": str(int(_NOW_EPOCH + 10)),
            "Retry-After": "12",
        },
        status_code=429,
        now_epoch=_NOW_EPOCH,
    )
    dec_zero = {
        d.lane_id: d
        for d in allocate_github_quota(snap_zero, lanes, now_epoch=_NOW_EPOCH, tenant_fair=True)
    }
    assert dec_zero["crit"].allowed is False
    assert dec_zero["crit"].allocated_requests == 0
    assert dec_zero["crit"].pacing_delay_seconds >= 12.0
    assert dec_zero["bg"].allowed is False
    assert dec_zero["bg"].allocated_requests == 0
    assert dec_zero["bg"].pacing_delay_seconds >= 12.0

    # Full crucible recovery check after cooldown expires.
    specs = (
        TenantSpec(tenant_id="crit", weight=2, demand_per_tick=5, merge_critical=True),
        TenantSpec(tenant_id="bg", weight=1, demand_per_tick=5, merge_critical=False),
    )
    injections = (
        ThrottleInjection(trigger_tick=2, retry_after_s=2.0, status_code=429, remaining=10),
        ThrottleInjection(trigger_tick=6, retry_after_s=2.0, status_code=429, remaining=0),
    )
    receipt = run_github_quota_fairness_crucible(
        tenants=specs,
        throttle_injections=injections,
        total_ticks=12,
        budget_per_tick=20,
    )
    assert receipt.passed is True
    assert receipt.retry_after_violations == 0
    assert receipt.wasted_cooldown_retries == 0
    assert receipt.starved_tenants == ()


def test_deterministic_receipt_sha384() -> None:
    r1 = run_github_quota_fairness_crucible()
    r2 = run_github_quota_fairness_crucible()

    assert len(r1.receipt_sha384) == 96
    assert r1.receipt_sha384 == r2.receipt_sha384


def test_zero_invented_caps_ast_scan() -> None:
    for mod in (allocator_mod, crucible_mod):
        source_path = Path(mod.__file__)
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                for banned in _BANNED_CAP_PREFIXES:
                    assert not node.id.startswith(banned), (
                        f"Found banned cap identifier {node.id} in {source_path.name}"
                    )


def test_zero_eta_fields_in_serialized_receipt() -> None:
    receipt = run_github_quota_fairness_crucible()
    payload = receipt.to_dict()
    serialized = json.dumps(payload).lower()
    assert "eta" not in serialized


def test_utc_compat_no_datetime_utc_attribute() -> None:
    for mod in (allocator_mod, crucible_mod):
        source_path = Path(mod.__file__)
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "UTC":
                raise AssertionError(
                    f"Use datetime.timezone.utc instead of datetime.UTC in {source_path.name}"
                )
        assert "timezone.utc" in source
        assert "datetime.UTC" not in source


def test_pure_stdlib_imports_in_crucible_module() -> None:
    source_path = Path(crucible_mod.__file__)
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))
    stdlib_names = set(sys.stdlib_module_names) | {"__future__"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in stdlib_names, f"Non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                continue
            if node.module:
                root = node.module.split(".")[0]
                assert root in stdlib_names, f"Non-stdlib from-import: {node.module}"


def test_compute_jain_fairness_index_edge_cases() -> None:
    assert compute_jain_fairness_index([]) == 1.0
    assert compute_jain_fairness_index([0.0, 0.0, 0.0]) == 1.0
    assert compute_jain_fairness_index([10.0, 10.0, 10.0]) == 1.0
    assert abs(compute_jain_fairness_index([10.0, 0.0]) - 0.5) < 1e-9
