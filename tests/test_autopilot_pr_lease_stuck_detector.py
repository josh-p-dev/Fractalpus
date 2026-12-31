"""Behavioral hardening tests for PRLeaseRegistry and StuckSwarmDetector (MH-2 #6275)."""

from __future__ import annotations

import concurrent.futures
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.pr_lease_registry import PRLease, PRLeaseRegistry
from fractalpus.autopilot.stuck_swarm_detector import StuckSwarmDetector


class _MutableClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now


def test_pr_lease_concurrent_claim_only_one_winner(tmp_path: Path) -> None:
    registry = PRLeaseRegistry(leases_dir=tmp_path / "leases", default_ttl_sec=60.0)

    def _claim(idx: int) -> bool:
        res = registry.claim_pr(6275, f"shard-{idx}", conversation_id=f"cid-{idx}")
        return res.acquired

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_claim, range(8)))

    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 7


def test_pr_lease_expiry_renewal_and_mismatch(tmp_path: Path) -> None:
    clock = _MutableClock(1_700_000_000.0)
    registry = PRLeaseRegistry(leases_dir=tmp_path / "leases", default_ttl_sec=30.0, clock=clock)

    first = registry.claim_pr(101, "shard-a", conversation_id="cid-a")
    assert first.acquired is True
    assert first.reason == "acquired"

    # Competing shard is rejected while active.
    contested = registry.claim_pr(101, "shard-b", conversation_id="cid-b")
    assert contested.acquired is False
    assert contested.reason == "lease_held"

    # Wrong token or owner cannot renew.
    assert registry.renew_lease(101, "shard-a", lease_token="wrong").reason == "token_mismatch"
    assert registry.renew_lease(101, "shard-b", lease_token=first.lease_token).reason == "owner_mismatch"

    # Valid renewal extends TTL and increments renew_count.
    clock.now += 20.0
    renewed = registry.renew_lease(101, "shard-a", lease_token=first.lease_token, ttl_sec=30.0)
    assert renewed.acquired is True
    assert renewed.reason == "renewed"
    assert renewed.lease is not None
    assert renewed.lease.renew_count == 1
    assert renewed.lease.expires_at == pytest.approx(clock.now + 30.0)

    # Same-owner reentry with valid token succeeds.
    reentered = registry.claim_pr(
        101,
        "shard-a",
        allow_same_owner_reenter=True,
        lease_token=first.lease_token,
        ttl_sec=40.0,
    )
    assert reentered.acquired is True
    assert reentered.reason == "reentered"

    # After expiry, renewal fails and another shard can reclaim.
    clock.now += 41.0
    expired_renew = registry.renew_lease(101, "shard-a", lease_token=first.lease_token)
    assert expired_renew.acquired is False
    assert expired_renew.reason == "lease_expired"

    reclaimed = registry.claim_pr(101, "shard-b", conversation_id="cid-b")
    assert reclaimed.acquired is True
    assert reclaimed.reclaimed_stale is True
    assert reclaimed.reason == "reclaimed_stale"


def test_pr_lease_corrupt_claim_fails_closed(tmp_path: Path) -> None:
    leases_dir = tmp_path / "leases"
    leases_dir.mkdir(parents=True)
    corrupt_path = leases_dir / "pr_404.claim"
    corrupt_path.write_text("{not-valid-json", encoding="utf-8")

    registry = PRLeaseRegistry(leases_dir=leases_dir)
    res = registry.claim_pr(404, "shard-a")
    assert res.acquired is False
    assert res.reason == "corrupt_lease"
    # File is preserved untouched for operator inspection / explicit force release.
    assert corrupt_path.read_text(encoding="utf-8") == "{not-valid-json"


@pytest.mark.parametrize(
    "bad_override",
    [
        {"pr_number": True},
        {"pr_number": 0},
        {"shard_id": "   "},
        {"lease_token": ""},
        {"ttl_sec": 0},
        {"ttl_sec": -5.0},
        {"acquired_at": float("nan")},
        {"expires_at": float("inf")},
    ],
)
def test_pr_lease_from_dict_rejects_invalid_fields(bad_override: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "pr_number": 7,
        "shard_id": "shard-a",
        "lease_token": "tok-123",
        "acquired_at": 1_700_000_000.0,
        "expires_at": 1_700_000_300.0,
        "ttl_sec": 300.0,
    }
    base.update(bad_override)
    with pytest.raises(ValueError):
        PRLease.from_dict(base)


def test_pr_lease_nan_expires_at_treated_as_expired() -> None:
    lease = PRLease(
        schema_version="pr_lease.v1",
        pr_number=9,
        shard_id="shard-a",
        conversation_id="cid-a",
        lease_token="tok",
        acquired_at=1_700_000_000.0,
        acquired_utc="2023-11-14T22:13:20Z",
        expires_at=float("nan"),
        expires_utc="",
        ttl_sec=60.0,
    )
    assert lease.is_expired(1_700_000_001.0) is True


def test_main_merge_lock_recovers_from_non_finite_metadata(tmp_path: Path) -> None:
    leases_dir = tmp_path / "leases"
    leases_dir.mkdir(parents=True)
    meta_path = leases_dir / ".main_merge.lock.meta"
    meta_path.write_text(json.dumps({"expires_at": "not-a-number"}), encoding="utf-8")

    registry = PRLeaseRegistry(leases_dir=leases_dir)
    with registry.main_merge_lock("shard-a", pr_number=12, timeout_sec=1.0, lease_ttl_sec=10.0) as receipt:
        assert receipt.acquired is True
        assert receipt.reclaimed_stale is True
    assert not meta_path.exists()


def test_stuck_swarm_future_timestamp_clock_skew_no_false_nudge(tmp_path: Path) -> None:
    clock = _MutableClock(1_700_000_500.0)
    sent: list[tuple[str, str]] = []
    detector = StuckSwarmDetector(
        repo_root=tmp_path,
        shifts_dir=tmp_path / "shifts",
        state_path=tmp_path / "state.json",
        clock=clock,
        bus_sender=lambda cid, kind, payload: sent.append((cid, kind)),
        nudge_threshold_sec=120.0,
        escalate_threshold_sec=240.0,
    )
    cards = {
        "cid-worker": {
            "cid": "cid-worker",
            "level": "L3",
            "role": "builder",
            "run_state": "RUN_STATE_IDLE",
            "last_activity_epoch": clock.now + 300.0,  # clock jumped backward relative to card
        }
    }
    events = detector.sweep(cards, check_prs=False)
    assert events == []
    assert sent == []


def test_stuck_swarm_backward_clock_skew_does_not_freeze_cooldown(tmp_path: Path) -> None:
    clock = _MutableClock(1_700_001_000.0)
    sent: list[tuple[str, str]] = []
    detector = StuckSwarmDetector(
        repo_root=tmp_path,
        shifts_dir=tmp_path / "shifts",
        state_path=tmp_path / "state.json",
        clock=clock,
        bus_sender=lambda cid, kind, payload: sent.append((cid, kind)),
        nudge_threshold_sec=120.0,
        escalate_threshold_sec=240.0,
        nudge_cooldown_sec=120.0,
    )
    card = {
        "cid": "cid-worker",
        "level": "L3",
        "role": "builder",
        "run_state": "RUN_STATE_IDLE",
        "idle_age_sec": 150.0,
    }

    # First sweep emits nudge.
    first = detector.sweep({"cid-worker": card}, check_prs=False)
    assert len(first) == 1
    assert first[0]["action"] == "stuck_swarm_nudge"

    # Immediate repeat inside cooldown is suppressed.
    second = detector.sweep({"cid-worker": card}, check_prs=False)
    assert second == []

    # If the wall clock jumps backward, cooldown does not freeze indefinitely.
    clock.now -= 500.0
    third = detector.sweep({"cid-worker": card}, check_prs=False)
    assert len(third) == 1
    assert third[0]["action"] == "stuck_swarm_nudge"


def test_stuck_swarm_cos_monotonic_progress_prevents_false_failover(tmp_path: Path) -> None:
    clock = _MutableClock(1_700_001_000.0)
    sent: list[tuple[str, str]] = []
    detector = StuckSwarmDetector(
        repo_root=tmp_path,
        shifts_dir=tmp_path / "shifts",
        state_path=tmp_path / "state.json",
        clock=clock,
        bus_sender=lambda cid, kind, payload: sent.append((cid, kind)),
        nudge_threshold_sec=120.0,
        escalate_threshold_sec=240.0,
        cos_wedge_threshold_sec=180.0,
    )
    l0_card = {"cid": "cid-l0", "level": "L0", "role": "orchestrator", "run_state": "RUN_STATE_RUNNING"}
    cos_card = {
        "cid": "cid-cos",
        "level": "L1",
        "role": "chief_of_staff",
        "run_state": "RUN_STATE_IDLE",
        "idle_age_sec": 250.0,
        "step_count": 10,
    }

    # Monotonic progress resets the wedge timer -> no [COS_FAILOVER_ALERT].
    events = detector.sweep({"cid-l0": l0_card, "cid-cos": cos_card}, check_prs=False)
    assert not any(e["action"] == "cos_failover_alert" for e in events)
