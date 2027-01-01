"""Tests for FJ-3 Live GitHub API Quota Allocator & Secondary-Throttle Pacer."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

from fractalpus.scale_ops import github_quota_allocator as allocator_mod
from fractalpus.scale_ops.github_quota_allocator import (
    GitHubQuotaSnapshot,
    QuotaLane,
    allocate_github_quota,
)
from fractalpus.scale_ops.global_backpressure_broker import GlobalBackpressureBroker

_NOW_EPOCH = 1_700_000_000.0
_BANNED_CAP_PREFIXES = ("HARD_CAP_", "MAX_REQUESTS_", "MAX_WORKERS", "MAX_TABS")


class _FakeClock:
    def __init__(self, start: float = _NOW_EPOCH) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_ample_rest_and_graphql_quota_proportional_immediate() -> None:
    rest_snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=2000,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 3600.0,
    )
    gql_snap = GitHubQuotaSnapshot(
        resource="graphql",
        remaining=1200,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 3600.0,
    )
    lanes = [
        QuotaLane(lane_id="merge-lane", resource="rest", priority=3, merge_critical=True, demand=10),
        QuotaLane(lane_id="sync-lane", resource="rest", priority=1, merge_critical=False, demand=10),
        QuotaLane(lane_id="gql-a", resource="graphql", priority=2, merge_critical=False, demand=10),
        QuotaLane(lane_id="gql-b", resource="graphql", priority=1, merge_critical=False, demand=10),
    ]

    decisions = allocate_github_quota(
        [rest_snap, gql_snap],
        lanes,
        now_epoch=_NOW_EPOCH,
    )
    by_id = {d.lane_id: d for d in decisions}

    assert [d.lane_id for d in decisions] == ["merge-lane", "sync-lane", "gql-a", "gql-b"]
    for d in decisions:
        assert d.allowed is True
        assert d.pacing_delay_seconds == 0.0
        assert d.reason == "ample_quota_proportional"

    assert by_id["merge-lane"].allocated_requests == 1500
    assert by_id["sync-lane"].allocated_requests == 500
    assert by_id["merge-lane"].allocated_requests + by_id["sync-lane"].allocated_requests == rest_snap.remaining

    assert by_id["gql-a"].allocated_requests == 800
    assert by_id["gql-b"].allocated_requests == 400
    assert by_id["gql-a"].allocated_requests + by_id["gql-b"].allocated_requests == gql_snap.remaining


def test_low_quota_prioritizes_merge_critical_and_paces_non_critical() -> None:
    snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=10,
        limit=100,
        reset_epoch=_NOW_EPOCH + 100.0,
    )
    assert snap.is_low(total_demand=5) is True

    lanes = [
        QuotaLane(lane_id="crit-1", resource="rest", priority=2, merge_critical=True, demand=4),
        QuotaLane(lane_id="crit-2", resource="rest", priority=1, merge_critical=True, demand=4),
        QuotaLane(lane_id="bg-1", resource="rest", priority=1, merge_critical=False, demand=4),
    ]

    decisions = allocate_github_quota(snap, lanes, now_epoch=_NOW_EPOCH)
    by_id = {d.lane_id: d for d in decisions}

    assert by_id["crit-1"].allowed is True
    assert by_id["crit-1"].pacing_delay_seconds == 0.0
    assert by_id["crit-1"].reason == "low_quota_merge_critical_priority"

    assert by_id["crit-2"].allowed is True
    assert by_id["crit-2"].pacing_delay_seconds == 0.0
    assert by_id["crit-2"].reason == "low_quota_merge_critical_priority"

    assert by_id["bg-1"].pacing_delay_seconds > 0.0
    assert by_id["bg-1"].reason in {"low_quota_proportional_paced", "low_quota_paced_for_critical"}
    assert sum(d.allocated_requests for d in decisions) == snap.remaining

    # When critical demand consumes the entire low budget, non-critical is denied and paced.
    tight_snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=4,
        limit=100,
        reset_epoch=_NOW_EPOCH + 40.0,
    )
    tight_decisions = {
        d.lane_id: d for d in allocate_github_quota(tight_snap, lanes, now_epoch=_NOW_EPOCH)
    }
    assert tight_decisions["crit-1"].allowed is True
    assert tight_decisions["crit-1"].pacing_delay_seconds == 0.0
    assert tight_decisions["crit-2"].allowed is True
    assert tight_decisions["crit-2"].pacing_delay_seconds == 0.0
    assert tight_decisions["bg-1"].allowed is False
    assert tight_decisions["bg-1"].allocated_requests == 0
    assert tight_decisions["bg-1"].pacing_delay_seconds == 40.0
    assert tight_decisions["bg-1"].reason == "low_quota_paced_for_critical"


def test_retry_after_and_secondary_throttle_pace_non_critical_only() -> None:
    lanes = [
        QuotaLane(lane_id="merge", resource="rest", priority=2, merge_critical=True, demand=5),
        QuotaLane(lane_id="sweep", resource="rest", priority=1, merge_critical=False, demand=5),
    ]

    snap_retry = GitHubQuotaSnapshot(
        resource="rest",
        remaining=50,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 300.0,
        retry_after_seconds=12.5,
        secondary_throttled=False,
    )
    retry_decisions = {
        d.lane_id: d for d in allocate_github_quota(snap_retry, lanes, now_epoch=_NOW_EPOCH)
    }
    assert retry_decisions["merge"].allowed is True
    assert retry_decisions["merge"].allocated_requests == 50
    assert retry_decisions["merge"].pacing_delay_seconds == 0.0
    assert retry_decisions["merge"].reason == "throttle_merge_critical_priority"

    assert retry_decisions["sweep"].allowed is False
    assert retry_decisions["sweep"].allocated_requests == 0
    assert retry_decisions["sweep"].pacing_delay_seconds == 12.5
    assert retry_decisions["sweep"].reason == "retry_after_paced"

    snap_secondary = GitHubQuotaSnapshot(
        resource="rest",
        remaining=20,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 100.0,
        retry_after_seconds=0.0,
        secondary_throttled=True,
    )
    sec_decisions = {
        d.lane_id: d for d in allocate_github_quota(snap_secondary, lanes, now_epoch=_NOW_EPOCH)
    }
    assert sec_decisions["merge"].allowed is True
    assert sec_decisions["merge"].allocated_requests == 20
    assert sec_decisions["merge"].pacing_delay_seconds == 0.0
    assert sec_decisions["sweep"].allowed is False
    assert sec_decisions["sweep"].allocated_requests == 0
    assert sec_decisions["sweep"].pacing_delay_seconds == 5.0
    assert sec_decisions["sweep"].reason == "secondary_throttle_paced"


def test_exhausted_quota_uses_real_reset_delta_without_static_floor() -> None:
    lanes = [
        QuotaLane(lane_id="merge", resource="rest", priority=2, merge_critical=True, demand=1),
        QuotaLane(lane_id="bg", resource="rest", priority=1, merge_critical=False, demand=1),
    ]

    for delta in (0.25, 17.5, 120.0):
        snap = GitHubQuotaSnapshot(
            resource="rest",
            remaining=0,
            limit=5000,
            reset_epoch=_NOW_EPOCH + delta,
            retry_after_seconds=0.0,
        )
        decisions = allocate_github_quota(snap, lanes, now_epoch=_NOW_EPOCH)
        for d in decisions:
            assert d.allowed is False
            assert d.allocated_requests == 0
            assert d.pacing_delay_seconds == delta
            assert d.reason == "quota_exhausted_wait_reset"

    past_snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=0,
        limit=5000,
        reset_epoch=_NOW_EPOCH - 30.0,
        retry_after_seconds=0.0,
    )
    past_decisions = allocate_github_quota(past_snap, lanes, now_epoch=_NOW_EPOCH)
    for d in past_decisions:
        assert d.allowed is False
        assert d.allocated_requests == 0
        assert d.pacing_delay_seconds == 0.0
        assert d.reason == "quota_exhausted_wait_reset"

    retry_longer = GitHubQuotaSnapshot(
        resource="rest",
        remaining=0,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 5.0,
        retry_after_seconds=18.0,
    )
    longer_decisions = allocate_github_quota(retry_longer, lanes, now_epoch=_NOW_EPOCH)
    for d in longer_decisions:
        assert d.allowed is False
        assert d.allocated_requests == 0
        assert d.pacing_delay_seconds == 18.0
        assert d.reason == "quota_exhausted_retry_after"


def test_from_headers_parses_ratelimit_retry_after_and_secondary_403() -> None:
    snap = GitHubQuotaSnapshot.from_headers(
        {
            "X-RateLimit-Remaining": "42",
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Reset": str(int(_NOW_EPOCH + 600)),
            "X-RateLimit-Resource": "core",
            "Retry-After": "9",
        },
        status_code=429,
        now_epoch=_NOW_EPOCH,
    )
    assert snap.resource == "rest"
    assert snap.remaining == 42
    assert snap.limit == 5000
    assert snap.reset_epoch == _NOW_EPOCH + 600
    assert snap.retry_after_seconds == 9.0
    assert snap.secondary_throttled is True
    assert snap.observed_utc == datetime.fromtimestamp(_NOW_EPOCH, tz=timezone.utc).isoformat()
    assert snap.reset_utc == datetime.fromtimestamp(_NOW_EPOCH + 600, tz=timezone.utc).isoformat()

    future_dt = datetime.fromtimestamp(_NOW_EPOCH + 45.0, tz=timezone.utc)
    http_date_snap = GitHubQuotaSnapshot.from_headers(
        {
            "x-ratelimit-resource": "graphql",
            "x-ratelimit-remaining": "10",
            "Retry-After": format_datetime(future_dt, usegmt=True),
        },
        status_code=200,
        now_epoch=_NOW_EPOCH,
    )
    assert http_date_snap.resource == "graphql"
    assert http_date_snap.retry_after_seconds == 45.0
    assert http_date_snap.secondary_throttled is False

    past_dt = datetime.fromtimestamp(_NOW_EPOCH - 20.0, tz=timezone.utc)
    past_date_snap = GitHubQuotaSnapshot.from_headers(
        {"Retry-After": format_datetime(past_dt, usegmt=True)},
        status_code=200,
        now_epoch=_NOW_EPOCH,
    )
    assert past_date_snap.retry_after_seconds == 0.0

    sec_body = GitHubQuotaSnapshot.from_headers(
        {"X-RateLimit-Remaining": "100"},
        status_code=403,
        body="You have exceeded a secondary rate limit.",
        now_epoch=_NOW_EPOCH,
    )
    assert sec_body.secondary_throttled is True

    sec_retry = GitHubQuotaSnapshot.from_headers(
        {"Retry-After": "4"},
        status_code=403,
        now_epoch=_NOW_EPOCH,
    )
    assert sec_retry.secondary_throttled is True
    assert sec_retry.retry_after_seconds == 4.0

    sec_zero = GitHubQuotaSnapshot.from_headers(
        {"X-RateLimit-Remaining": "0"},
        status_code=403,
        now_epoch=_NOW_EPOCH,
    )
    assert sec_zero.secondary_throttled is True

    non_sec_403 = GitHubQuotaSnapshot.from_headers(
        {"X-RateLimit-Remaining": "100"},
        status_code=403,
        body="Forbidden: missing scope",
        now_epoch=_NOW_EPOCH,
    )
    assert non_sec_403.secondary_throttled is False


def test_broker_allocate_github_quota_composes_live_cooldown(tmp_path: Path) -> None:
    state_path = tmp_path / "backpressure_state.json"
    clock = _FakeClock()
    broker_a = GlobalBackpressureBroker(state_path=state_path, wall_clock=clock)
    broker_b = GlobalBackpressureBroker(state_path=state_path, wall_clock=clock)

    snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=2000,
        limit=5000,
        reset_epoch=clock() + 3600.0,
    )
    lanes = [
        QuotaLane(lane_id="merge", resource="rest", priority=2, merge_critical=True, demand=5),
        QuotaLane(lane_id="sweep", resource="rest", priority=1, merge_critical=False, demand=5),
    ]

    # Healthy state -> immediate proportional allocation.
    initial = {d.lane_id: d for d in broker_b.allocate_github_quota(snap, lanes)}
    assert initial["merge"].allowed is True
    assert initial["merge"].pacing_delay_seconds == 0.0
    assert initial["sweep"].allowed is True
    assert initial["sweep"].pacing_delay_seconds == 0.0

    # Sibling broker records a 429 with Retry-After: 8 on "github".
    broker_a.record_response("github", 429, headers={"Retry-After": "8"})

    throttled = {d.lane_id: d for d in broker_b.allocate_github_quota(snap, lanes)}
    assert throttled["merge"].allowed is True
    assert throttled["merge"].allocated_requests == 2000
    assert throttled["merge"].pacing_delay_seconds == 0.0
    assert throttled["merge"].reason == "throttle_merge_critical_priority"

    assert throttled["sweep"].allowed is False
    assert throttled["sweep"].allocated_requests == 0
    assert throttled["sweep"].pacing_delay_seconds == 8.0
    assert throttled["sweep"].retry_after_seconds == 8.0
    assert throttled["sweep"].reason == "secondary_throttle_paced"

    # Unrelated provider remains unaffected.
    other_provider = {
        d.lane_id: d for d in broker_b.allocate_github_quota(snap, lanes, provider="openrouter")
    }
    assert other_provider["sweep"].allowed is True
    assert other_provider["sweep"].pacing_delay_seconds == 0.0

    # Secondary 403 also drives cooldown into allocator.
    broker_a.record_response(
        "github-secondary",
        403,
        headers={"Retry-After": "6"},
        body="You have exceeded a secondary rate limit.",
    )
    sec_throttled = {
        d.lane_id: d for d in broker_b.allocate_github_quota(snap, lanes, provider="github-secondary")
    }
    assert sec_throttled["merge"].allowed is True
    assert sec_throttled["sweep"].allowed is False
    assert sec_throttled["sweep"].pacing_delay_seconds == 6.0

    # Healthy 200 responses decay cooldown back to 0.0.
    for _ in range(25):
        broker_b.record_response("github", 200, latency_ms=25.0)
    recovered = {d.lane_id: d for d in broker_b.allocate_github_quota(snap, lanes)}
    assert recovered["merge"].allowed is True
    assert recovered["sweep"].allowed is True
    assert recovered["sweep"].pacing_delay_seconds == 0.0


def test_zero_eta_fields_and_zero_invented_caps_and_utc_compat() -> None:
    snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=50,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 120.0,
    )
    decisions = allocate_github_quota(
        snap,
        [QuotaLane(lane_id="lane-1", resource="rest", priority=1, merge_critical=True, demand=2)],
        now_epoch=_NOW_EPOCH,
    )
    snap_dict = snap.to_dict()
    dec_dict = decisions[0].to_dict()

    for payload in (snap_dict, dec_dict):
        for key in payload:
            assert "eta" not in key.lower()
        assert "eta" not in json.dumps(payload).lower()

    source_path = Path(allocator_mod.__file__)
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))

    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            for banned in _BANNED_CAP_PREFIXES:
                assert not node.id.startswith(banned), f"Found banned cap identifier: {node.id}"
        if isinstance(node, ast.Attribute) and node.attr == "UTC":
            raise AssertionError("Use datetime.timezone.utc instead of datetime.UTC")

    assert "timezone.utc" in source
    assert "datetime.UTC" not in source


def test_missing_quota_snapshot_returns_denied_decision() -> None:
    rest_snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=30,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 60.0,
    )
    lanes = [
        QuotaLane(lane_id="rest-lane", resource="rest", priority=1, merge_critical=False, demand=5),
        QuotaLane(lane_id="gql-lane", resource="graphql", priority=1, merge_critical=True, demand=5),
    ]
    decisions = {
        d.lane_id: d for d in allocate_github_quota(rest_snap, lanes, now_epoch=_NOW_EPOCH)
    }

    assert decisions["rest-lane"].allowed is True
    assert decisions["rest-lane"].allocated_requests == 30

    assert decisions["gql-lane"].allowed is False
    assert decisions["gql-lane"].allocated_requests == 0
    assert decisions["gql-lane"].pacing_delay_seconds == 0.0
    assert decisions["gql-lane"].reason == "missing_quota_snapshot"
    assert decisions["gql-lane"].reset_utc == ""


def test_dict_style_lanes_match_dataclass_lanes() -> None:
    snap = GitHubQuotaSnapshot(
        resource="rest",
        remaining=100,
        limit=5000,
        reset_epoch=_NOW_EPOCH + 600.0,
    )
    dc_lanes = [
        QuotaLane(lane_id="a", resource="rest", priority=3, merge_critical=True, demand=4),
        QuotaLane(lane_id="b", resource="rest", priority=1, merge_critical=False, demand=2),
    ]
    dict_lanes = [
        {"lane_id": "a", "resource": "rest", "priority": 3, "merge_critical": True, "demand": 4},
        {"id": "b", "resource": "rest", "priority": 1, "merge_critical": False, "weight": 2},
    ]

    dc_decisions = allocate_github_quota(snap, dc_lanes, now_epoch=_NOW_EPOCH)
    dict_decisions = allocate_github_quota(snap, dict_lanes, now_epoch=_NOW_EPOCH)
    assert dict_decisions == dc_decisions
