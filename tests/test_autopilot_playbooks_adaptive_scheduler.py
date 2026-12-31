"""Behavioral tests for multi-repo autopilot playbooks and adaptive scheduler (#6145)."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest

from fractalpus.autopilot.adaptive_scheduler import (
    AdaptiveScheduler,
    AdaptiveSchedulerConfig,
)
from fractalpus.autopilot.multi_repo_playbooks import (
    FleetConcurrencyGovernor,
    converge_repo_upgrade,
    recover_repo_ci,
    run_fleet_playbooks,
    run_repo_playbooks,
    triage_repo_prs,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# FleetConcurrencyGovernor
# ---------------------------------------------------------------------------


def test_governor_scales_without_invented_cap_when_headroom_abundant() -> None:
    gov = FleetConcurrencyGovernor(
        ram_per_worker_mb=64.0,
        min_free_ram_mb=256.0,
        cpu_high_watermark_pct=85.0,
        ram_probe=lambda: 64_000.0,
        cpu_probe=lambda: 12.0,
    )
    snap = gov.snapshot(pending_repos=40)
    assert snap.recommended_concurrency == 40
    assert snap.reason == "unconstrained_headroom"


def test_governor_throttles_on_ram_and_cpu_pressure() -> None:
    gov_ram = FleetConcurrencyGovernor(
        ram_per_worker_mb=256.0,
        min_free_ram_mb=512.0,
        ram_probe=lambda: 1024.0,
        cpu_probe=lambda: 10.0,
    )
    assert gov_ram.snapshot(pending_repos=10).recommended_concurrency == 2
    assert gov_ram.snapshot(pending_repos=10).reason == "ram_headroom"

    gov_floor = FleetConcurrencyGovernor(
        ram_per_worker_mb=256.0,
        min_free_ram_mb=512.0,
        ram_probe=lambda: 400.0,
        cpu_probe=lambda: 10.0,
    )
    assert gov_floor.snapshot(pending_repos=5).recommended_concurrency == 1
    assert gov_floor.snapshot(pending_repos=5).reason == "ram_floor_throttle"

    gov_cpu = FleetConcurrencyGovernor(
        ram_probe=lambda: 16_000.0,
        cpu_probe=lambda: 92.0,
    )
    assert gov_cpu.snapshot(pending_repos=8).recommended_concurrency == 1
    assert "cpu_high_watermark" in gov_cpu.snapshot(pending_repos=8).reason


def test_governor_respects_http_429_retry_after_and_recovers() -> None:
    clock = _FakeClock(100.0)
    gov = FleetConcurrencyGovernor(
        ram_probe=lambda: 16_000.0,
        cpu_probe=lambda: 10.0,
        clock=clock,
    )
    gov.record_rate_limit(15.0)
    during = gov.snapshot(pending_repos=6)
    assert during.recommended_concurrency == 1
    assert during.reason == "rate_limit_backoff"
    assert during.retry_after_remaining_sec == pytest.approx(15.0)

    clock.advance(16.0)
    after = gov.snapshot(pending_repos=6)
    assert after.recommended_concurrency == 6
    assert after.reason == "unconstrained_headroom"
    assert after.retry_after_remaining_sec == 0.0


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_governor_rejects_non_finite_numeric_inputs(bad_value: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        FleetConcurrencyGovernor(ram_per_worker_mb=bad_value)
    with pytest.raises(ValueError, match="finite"):
        FleetConcurrencyGovernor(min_free_ram_mb=bad_value)
    with pytest.raises(ValueError, match="finite"):
        FleetConcurrencyGovernor(cpu_high_watermark_pct=bad_value)

    gov = FleetConcurrencyGovernor()
    with pytest.raises(ValueError, match="finite"):
        gov.record_rate_limit(bad_value)


# ---------------------------------------------------------------------------
# Multi-repo Playbooks Validation & Execution
# ---------------------------------------------------------------------------


def test_triage_ci_and_upgrade_playbooks(tmp_path: Path) -> None:
    pr_res = triage_repo_prs(
        tmp_path,
        pr_records=[
            {"number": 1, "title": "ready", "checks_status": "success", "review_status": "approved"},
            {"number": 2, "title": "broken", "checks_status": "failure"},
            {"number": 3, "title": "wip", "draft": True},
        ],
    )
    assert pr_res["ok"] is True
    assert [p["number"] for p in pr_res["merge_ready"]] == [1]
    assert [p["number"] for p in pr_res["failing"]] == [2]
    assert [p["number"] for p in pr_res["draft"]] == [3]

    ci_res = recover_repo_ci(
        tmp_path,
        ci_runs=[
            {"id": 10, "name": "test", "conclusion": "failure", "message": "HTTP 429 rate limit", "attempts": 1},
            {"id": 11, "name": "lint", "conclusion": "failure", "message": "SyntaxError", "attempts": 1},
        ],
        max_retry_attempts=3,
    )
    assert len(ci_res["remediation_plan"]) == 1
    assert ci_res["remediation_plan"][0]["action"] == "retry"
    assert len(ci_res["escalations"]) == 1
    assert ci_res["escalations"][0]["reason"] == "deterministic_failure"

    wheel = tmp_path / "pkg.whl"
    wheel.write_bytes(b"wheel-bytes")
    digest = hashlib.sha256(b"wheel-bytes").hexdigest()
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "upgrade_state.json").write_text(
        json.dumps({"previous_version": "1.0.0", "current_version": "1.1.0", "target_version": "1.1.0"}),
        encoding="utf-8",
    )
    ok_upgrade = converge_repo_upgrade(tmp_path, expected_sha256=digest, wheel_path=wheel)
    assert ok_upgrade["ok"] is True
    assert ok_upgrade["status"] == "converged"
    bad_upgrade = converge_repo_upgrade(tmp_path, expected_sha256="0" * 64, wheel_path=wheel)
    assert bad_upgrade["ok"] is False
    assert bad_upgrade["status"] == "rollback_required"


def test_run_repo_and_fleet_playbooks_reject_malformed_specs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="non-empty"):
        run_repo_playbooks("   ")
    with pytest.raises(ValueError, match="Duplicate"):
        run_repo_playbooks(tmp_path, playbooks=("pr_triage", "pr_triage"))
    with pytest.raises(ValueError, match="finite"):
        triage_repo_prs(tmp_path, pr_records=[], stale_hours=float("nan"))

    unknown_res = run_repo_playbooks(tmp_path, playbooks=("nonexistent",))
    assert unknown_res["ok"] is False
    assert "nonexistent" in unknown_res["errors"]

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    gov = FleetConcurrencyGovernor(ram_probe=lambda: 16_000.0, cpu_probe=lambda: 5.0)
    fleet = run_fleet_playbooks(
        [repo_a, {"repo_dir": str(repo_b)}],
        playbooks=("pr_triage", "stale_lock_healing"),
        dry_run=True,
        governor=gov,
    )
    assert fleet["ok"] is True
    assert fleet["repo_count"] == 2
    assert fleet["concurrency_used"] == 2

    with pytest.raises(ValueError, match="non-empty"):
        run_fleet_playbooks([{"repo_dir": "  "}], governor=gov)


# ---------------------------------------------------------------------------
# AdaptiveScheduler
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_adaptive_scheduler_config_rejects_non_finite_values(bad_value: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        AdaptiveSchedulerConfig(backoff_schedule=(bad_value,))
    with pytest.raises(ValueError, match="finite"):
        AdaptiveSchedulerConfig(jitter_ratio=bad_value)
    with pytest.raises(ValueError, match="finite"):
        AdaptiveSchedulerConfig(cpu_budget_pct=bad_value)
    with pytest.raises(ValueError, match="finite"):
        AdaptiveSchedulerConfig(rss_soft_limit_mb=bad_value)
    with pytest.raises(ValueError, match="finite"):
        AdaptiveSchedulerConfig(max_throttle_factor=bad_value)
    with pytest.raises(ValueError, match="finite"):
        AdaptiveSchedulerConfig(watch_poll_interval=bad_value)


def test_adaptive_scheduler_backoff_throttle_recovery_and_wake() -> None:
    wall = _FakeClock(0.0)
    cpu = _FakeClock(0.0)
    rss = {"mb": 100.0}

    sched = AdaptiveScheduler(
        backoff_schedule=(2.0, 5.0, 15.0),
        cpu_budget_pct=5.0,
        rss_soft_limit_mb=200.0,
        max_throttle_factor=4.0,
        wall_clock=wall,
        cpu_clock=cpu,
        rss_sampler=lambda: rss["mb"],
    )

    assert sched.current_interval == 2.0
    assert sched.record_idle() == 5.0
    assert sched.record_idle() == 15.0
    assert sched.record_activity() == 2.0

    # Under RSS pressure, effective interval stretches.
    rss["mb"] = 400.0
    wall.advance(10.0)
    cpu.advance(0.1)
    under_pressure = sched.sample_resources()
    assert under_pressure["throttled"] is True
    assert under_pressure["throttle_factor"] == pytest.approx(2.0)
    assert under_pressure["effective_interval"] == pytest.approx(4.0)

    # When RSS pressure clears, scheduler recovers back to 1.0x.
    rss["mb"] = 100.0
    wall.advance(10.0)
    cpu.advance(0.1)
    recovered = sched.sample_resources()
    assert recovered["throttled"] is False
    assert recovered["throttle_factor"] == pytest.approx(1.0)
    assert recovered["effective_interval"] == pytest.approx(2.0)

    # Non-finite explicit timeout is rejected.
    with pytest.raises(ValueError, match="finite"):
        sched.wait(timeout=float("nan"))

    # Immediate event-driven wake via notify().
    timer = threading.Timer(0.02, lambda: sched.notify("ipc_ping"))
    timer.start()
    try:
        event = sched.wait(timeout=5.0)
    finally:
        timer.cancel()
    assert event.woken is True
    assert event.reason == "ipc_ping"
