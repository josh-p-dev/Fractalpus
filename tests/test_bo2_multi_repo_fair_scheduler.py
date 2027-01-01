"""Tests for MultiRepoFairScheduler and its integration with MultiRepoAutopilotHub (BO-2 #8198)."""

from __future__ import annotations

from pathlib import Path

from fractalpus.autopilot.multi_repo_fair_scheduler import (
    FairShareDecision,
    MultiRepoFairScheduler,
)
from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    enroll_repo,
)


def _repo_entry(repo_key: str, *, weight: float = 1.0) -> dict[str, object]:
    return {"repo_dir": repo_key, "weight": weight}


def test_fair_share_prevents_starvation_across_waves() -> None:
    scheduler = MultiRepoFairScheduler(base_quantum=1.0, wait_age_boost=0.5)
    repos = [_repo_entry("repo-a"), _repo_entry("repo-b"), _repo_entry("repo-c")]

    # Wave 1: deterministic order A, B, C
    order1 = [str(r["repo_dir"]) for r in scheduler.order_repos(repos, now=10.0)]
    assert order1 == ["repo-a", "repo-b", "repo-c"]

    # Serve only A; B and C must jump ahead in wave 2
    scheduler.record_served("repo-a", now=10.5)
    order2 = [str(r["repo_dir"]) for r in scheduler.order_repos(repos, now=11.0)]
    assert order2[0] in {"repo-b", "repo-c"}
    assert order2[-1] == "repo-a"

    # Serve B; C must be first in wave 3
    scheduler.record_served("repo-b", now=11.5)
    order3 = [str(r["repo_dir"]) for r in scheduler.order_repos(repos, now=12.0)]
    assert order3[0] == "repo-c"


def test_backpressure_demotes_repo_without_caps() -> None:
    scheduler = MultiRepoFairScheduler(base_quantum=1.0, wait_age_boost=0.1)
    repos = [_repo_entry("repo-hot"), _repo_entry("repo-healthy")]

    scheduler.order_repos(repos, now=1.0)
    scheduler.record_served(
        "repo-hot",
        now=1.1,
        retry_after_s=5.0,
        rate_limit_429_count=2,
        ram_backpressure=True,
        pacing_multiplier=3.0,
    )
    scheduler.record_served("repo-healthy", now=1.1)

    ordered = [str(r["repo_dir"]) for r in scheduler.order_repos(repos, now=2.0)]
    assert ordered == ["repo-healthy", "repo-hot"]

    hot_decision = scheduler.get_decision("repo-hot")
    assert isinstance(hot_decision, FairShareDecision)
    assert hot_decision.backpressure_penalty > 0.0
    assert hot_decision.retry_after_s == 5.0
    assert hot_decision.rate_limit_429_count == 2
    assert hot_decision.ram_backpressure is True
    assert hot_decision.pacing_multiplier == 3.0


def test_prune_unenrolled_removes_stale_state() -> None:
    scheduler = MultiRepoFairScheduler()
    scheduler.order_repos([_repo_entry("repo-keep"), _repo_entry("repo-drop")], now=1.0)
    scheduler.record_served("repo-drop", now=1.5)

    pruned = scheduler.prune_unenrolled(["repo-keep"])
    assert pruned == ["repo-drop"]
    assert scheduler.get_state("repo-drop") is None
    assert scheduler.get_state("repo-keep") is not None


def test_atomic_state_persistence_round_trip(tmp_path: Path) -> None:
    state_file = tmp_path / "fair_scheduler_state.json"
    s1 = MultiRepoFairScheduler(base_quantum=1.5, wait_age_boost=0.4, state_path=state_file)
    s1.order_repos([_repo_entry("repo-x", weight=2.0)], now=5.0)
    s1.record_served("repo-x", now=5.5, retry_after_s=1.25, rate_limit_429_count=1)
    assert state_file.is_file()

    s2 = MultiRepoFairScheduler(state_path=state_file)
    st = s2.get_state("repo-x")
    assert st is not None
    assert st.served_count == 1
    assert st.weight == 2.0
    assert st.retry_after_s == 1.25
    assert st.rate_limit_429_count == 1


def test_hub_run_once_emits_fair_share_fields(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    enroll_repo(repo_a, interval=0.05, hub_dir=hub_dir)
    enroll_repo(repo_b, interval=0.05, hub_dir=hub_dir)

    seen: list[str] = []

    def _tick(repo_dir: Path, entry: dict[str, object]) -> dict[str, object]:
        seen.append(repo_dir.name)
        if repo_dir.name == "repo_a":
            return {"status": "running", "retry_after_seconds": 0.5, "rate_limit_429_count": 1}
        return {"status": "running"}

    hub = MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        tick_fn=_tick,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
    )
    receipts = hub.run_once()
    assert len(receipts) == 2
    assert set(seen) == {"repo_a", "repo_b"}
    for receipt in receipts:
        assert "fair_share_rank" in receipt
        assert "fair_share_score" in receipt
        assert "fair_share_deficit" in receipt
        assert "fair_share_wait_age_s" in receipt
        assert "fair_share_backpressure_penalty" in receipt
