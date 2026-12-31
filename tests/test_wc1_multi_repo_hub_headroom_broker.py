"""Behavioral tests for multi-repo autopilot hub & cross-repo headroom broker.

Covers:
1. Multi-tenant weighted fair-share RAM/CPU/VRAM arbitration across ample,
   elevated, pressured, and critical load states.
2. Stale tenant lease eviction and recovery when advancing the clock past
   ``stale_ttl_seconds``.
3. HTTP 429 / ``Retry-After`` API backpressure propagation in both
   ``CrossRepoHeadroomBroker.arbitrate`` and ``recommend_wave_concurrency``.
4. ``MultiRepoAutopilotHub.run_once()`` propagation of API backpressure,
   broker RAM backpressure, and deterministic longest-waiting fairness across
   three enrolled sibling repos.
5. Static AST/text verification that neither module defines invented
   concurrency cap constants or clamp helpers.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.multi_repo_hub import MultiRepoAutopilotHub, enroll_repo
from fractalpus.hardware.cross_repo_headroom_broker import (
    PRESSURE_AMPLE,
    PRESSURE_CRITICAL,
    PRESSURE_ELEVATED,
    PRESSURE_PRESSURED,
    CrossRepoHeadroomBroker,
    HardwareHeadroomSnapshot,
    compute_pressure_state,
    recommend_wave_concurrency,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_snapshot(
    *,
    ram_total_mb: float = 16384.0,
    ram_available_mb: float = 12288.0,
    cpu_count: int = 8,
    cpu_utilization_pct: float = 20.0,
    vram_total_mb: float = 8192.0,
    vram_free_mb: float = 6144.0,
    gpu_utilization_pct: float = 15.0,
) -> HardwareHeadroomSnapshot:
    ram_used_pct = round(((ram_total_mb - ram_available_mb) / ram_total_mb) * 100.0, 2)
    vram_used_pct = round(((vram_total_mb - vram_free_mb) / vram_total_mb) * 100.0, 2)
    pressure_level, pressure_score = compute_pressure_state(
        ram_used_pct,
        cpu_utilization_pct,
        vram_used_pct,
        gpu_utilization_pct,
    )
    return HardwareHeadroomSnapshot(
        measured_utc="2026-01-01T00:00:00+00:00",
        ram_total_mb=ram_total_mb,
        ram_available_mb=ram_available_mb,
        ram_used_pct=ram_used_pct,
        cpu_count=cpu_count,
        cpu_utilization_pct=cpu_utilization_pct,
        vram_total_mb=vram_total_mb,
        vram_free_mb=vram_free_mb,
        vram_used_pct=vram_used_pct,
        gpu_utilization_pct=gpu_utilization_pct,
        gpu_backend="cuda",
        gpu_available=True,
        gpu_names=("test-gpu",),
        pressure_level=pressure_level,
        pressure_score=pressure_score,
        source="injected_test",
    )


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


@pytest.mark.parametrize(
    ("ram_available_mb", "cpu_pct", "vram_free_mb", "gpu_pct", "expected_level", "expected_bp"),
    [
        (12288.0, 25.0, 6144.0, 20.0, PRESSURE_AMPLE, False),
        (5242.88, 40.0, 4096.0, 30.0, PRESSURE_ELEVATED, False),
        (2949.12, 50.0, 2048.0, 40.0, PRESSURE_PRESSURED, True),
        (819.2, 60.0, 1024.0, 50.0, PRESSURE_CRITICAL, True),
    ],
)
def test_multi_tenant_weighted_fair_share_arbitration_across_pressure_levels(
    tmp_path: Path,
    ram_available_mb: float,
    cpu_pct: float,
    vram_free_mb: float,
    gpu_pct: float,
    expected_level: str,
    expected_bp: bool,
) -> None:
    clock = _FakeClock()
    snapshot = _make_snapshot(
        ram_total_mb=16384.0,
        ram_available_mb=ram_available_mb,
        vram_total_mb=8192.0,
        vram_free_mb=vram_free_mb,
        cpu_utilization_pct=cpu_pct,
        gpu_utilization_pct=gpu_pct,
    )
    broker = CrossRepoHeadroomBroker(
        tmp_path / "broker",
        stale_ttl_seconds=30.0,
        telemetry_sampler=lambda: snapshot,
        clock=clock,
    )

    broker.heartbeat("repo-alpha", repo_path=str(tmp_path / "alpha"), active_demand_weight=3.0)
    arb_beta = broker.arbitrate(
        "repo-beta",
        repo_path=str(tmp_path / "beta"),
        active_demand_weight=1.0,
    )

    assert arb_beta.pressure_level == expected_level
    assert arb_beta.should_backpressure is expected_bp
    assert arb_beta.active_tenants == 2
    assert arb_beta.evicted_stale_tenants == ()
    assert arb_beta.fair_ram_share_mb == pytest.approx(ram_available_mb * 0.25, rel=1e-3)
    assert arb_beta.fair_vram_share_mb == pytest.approx(vram_free_mb * 0.25, rel=1e-3)
    assert arb_beta.fair_cpu_share_pct == pytest.approx(25.0, abs=0.01)

    if expected_level == PRESSURE_AMPLE:
        assert arb_beta.pacing_multiplier == 1.0
    else:
        assert arb_beta.pacing_multiplier > 1.0


def test_stale_tenant_lease_eviction_and_recovery(tmp_path: Path) -> None:
    clock = _FakeClock(500.0)
    snapshot = _make_snapshot()
    broker = CrossRepoHeadroomBroker(
        tmp_path / "broker",
        stale_ttl_seconds=30.0,
        telemetry_sampler=lambda: snapshot,
        clock=clock,
    )

    broker.heartbeat("repo-stale", repo_path=str(tmp_path / "stale"), active_demand_weight=2.0)
    clock.advance(20.0)
    broker.heartbeat("repo-live", repo_path=str(tmp_path / "live"), active_demand_weight=1.0)

    # At t=531.0, repo-stale is 31s old (>30s TTL), while repo-live is 11s old.
    clock.advance(11.0)
    arb_live = broker.arbitrate("repo-live", active_demand_weight=1.0)
    assert arb_live.evicted_stale_tenants == ("repo-stale",)
    assert arb_live.active_tenants == 1
    assert arb_live.fair_cpu_share_pct == pytest.approx(100.0, abs=0.01)

    # Recovered tenant can renew its lease and immediately reclaim its fair share.
    arb_recovered = broker.arbitrate("repo-stale", active_demand_weight=3.0)
    assert arb_recovered.evicted_stale_tenants == ()
    assert arb_recovered.active_tenants == 2
    assert arb_recovered.fair_cpu_share_pct == pytest.approx(75.0, abs=0.01)
    assert [t.repo_id for t in broker.list_active_tenants()] == ["repo-live", "repo-stale"]


def test_429_retry_after_backpressure_in_arbitrate_and_recommend_wave_concurrency(
    tmp_path: Path,
) -> None:
    clock = _FakeClock()
    snapshot = _make_snapshot(
        ram_total_mb=32768.0,
        ram_available_mb=24576.0,
        vram_total_mb=16384.0,
        vram_free_mb=12288.0,
        cpu_utilization_pct=15.0,
        gpu_utilization_pct=10.0,
    )
    broker = CrossRepoHeadroomBroker(
        tmp_path / "broker",
        telemetry_sampler=lambda: snapshot,
        clock=clock,
    )

    baseline = broker.arbitrate("repo-a")
    assert baseline.should_backpressure is False
    assert baseline.pacing_multiplier == 1.0
    assert baseline.retry_after_seconds == 0.0
    assert baseline.rate_limit_429_count == 0

    pressured = broker.arbitrate(
        "repo-a",
        retry_after_seconds=10.0,
        rate_limit_429_count=2,
    )
    # rate_penalty = 1.0 + (10.0 / 5.0) + (2 * 0.5) = 4.0
    assert pressured.should_backpressure is True
    assert pressured.pacing_multiplier == pytest.approx(4.0, abs=1e-4)
    assert pressured.retry_after_seconds == pytest.approx(10.0, abs=1e-4)
    assert pressured.rate_limit_429_count == 2
    payload = pressured.to_dict()
    assert payload["retry_after_seconds"] == pytest.approx(10.0, abs=1e-4)
    assert payload["rate_limit_429_count"] == 2

    rec = recommend_wave_concurrency(
        40,
        snapshot=snapshot,
        fair_ram_share_mb=24576.0,
        retry_after_seconds=10.0,
        rate_limit_429_count=2,
    )
    assert rec.should_backpressure is True
    assert rec.limiting_factor == "rate_limit"
    assert rec.recommended_concurrency == 10
    assert rec.pacing_multiplier == pytest.approx(4.0, abs=1e-4)


def test_hub_run_once_propagates_retry_after_and_429_backpressure(tmp_path: Path) -> None:
    repo = tmp_path / "repo-api"
    repo.mkdir()
    hub_dir = tmp_path / "hub"
    enroll_repo(repo, interval=2.0, hub_dir=hub_dir)

    broker = CrossRepoHeadroomBroker(
        tmp_path / "broker",
        telemetry_sampler=lambda: _make_snapshot(),
        clock=_FakeClock(),
    )

    hub = MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        tick_fn=lambda _r, _e: {
            "status": "running",
            "retry_after_seconds": 12.5,
            "rate_limit_429": True,
        },
        use_adaptive_scheduler=False,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
        headroom_broker=broker,
    )

    receipts = hub.run_once()
    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt["backpressure_active"] is True
    assert receipt["retry_after_seconds"] == pytest.approx(12.5, abs=1e-3)
    assert receipt["rate_limit_429_count"] == 1
    assert receipt["next_delay_s"] >= 12.5
    assert receipt["pacing_multiplier"] > 1.0
    assert receipt["headroom_pressure_level"] == PRESSURE_AMPLE


def test_hub_run_once_propagates_broker_ram_backpressure(tmp_path: Path) -> None:
    repo = tmp_path / "repo-ram"
    repo.mkdir()
    hub_dir = tmp_path / "hub"
    enroll_repo(repo, interval=2.0, hub_dir=hub_dir)

    pressured_snapshot = _make_snapshot(
        ram_total_mb=16384.0,
        ram_available_mb=2457.6,  # 85% used -> pressured
        cpu_utilization_pct=40.0,
        gpu_utilization_pct=20.0,
    )
    broker = CrossRepoHeadroomBroker(
        tmp_path / "broker",
        telemetry_sampler=lambda: pressured_snapshot,
        clock=_FakeClock(),
    )

    hub = MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        tick_fn=lambda _r, _e: {"status": "running"},
        use_adaptive_scheduler=False,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
        headroom_broker=broker,
    )

    receipts = hub.run_once()
    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt["backpressure_active"] is True
    assert receipt["headroom_pressure_level"] == PRESSURE_PRESSURED
    assert receipt["pacing_multiplier"] > 1.0
    assert receipt["next_delay_s"] == pytest.approx(
        2.0 * receipt["pacing_multiplier"], abs=1e-2
    )


def test_hub_run_once_fair_anti_starvation_ordering_across_three_repos(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub"
    repo_names = ("alpha", "beta", "gamma")
    repos: list[Path] = []
    for name in repo_names:
        repo = tmp_path / name
        repo.mkdir()
        enroll_repo(repo, interval=0.05, hub_dir=hub_dir)
        repos.append(repo)

    served_order: list[str] = []

    def _tick(repo_dir: Path, _entry: dict[str, Any]) -> dict[str, Any]:
        served_order.append(repo_dir.name)
        return {"status": "running"}

    hub = MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        tick_fn=_tick,
        use_adaptive_scheduler=False,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
    )

    # First pass: all three have never been served, so sorted deterministically by key.
    hub.run_once()
    assert served_order == ["alpha", "beta", "gamma"]

    # Simulate gamma being most recently served and alpha waiting longest.
    served_order.clear()
    hub._next_due.clear()
    key_alpha = str(repos[0].resolve())
    key_beta = str(repos[1].resolve())
    key_gamma = str(repos[2].resolve())
    # Match normalized keys used internally on Windows/POSIX.
    for k in list(hub._last_served.keys()):
        if k.lower().endswith("alpha"):
            key_alpha = k
        elif k.lower().endswith("beta"):
            key_beta = k
        elif k.lower().endswith("gamma"):
            key_gamma = k
    hub._last_served[key_gamma] = 300.0
    hub._last_served[key_alpha] = 100.0
    hub._last_served[key_beta] = 200.0

    hub.run_once()
    assert served_order == ["alpha", "beta", "gamma"]

    # Flip waiting order so gamma is longest-waiting and alpha is newest.
    served_order.clear()
    hub._next_due.clear()
    hub._last_served[key_gamma] = 10.0
    hub._last_served[key_beta] = 20.0
    hub._last_served[key_alpha] = 30.0

    hub.run_once()
    assert served_order == ["gamma", "beta", "alpha"]


@pytest.mark.parametrize(
    "relative_path",
    [
        "fractalpus/hardware/cross_repo_headroom_broker.py",
        "fractalpus/autopilot/multi_repo_hub.py",
    ],
)
def test_no_invented_concurrency_caps_in_broker_or_hub(relative_path: str) -> None:
    target = REPO_ROOT / relative_path
    source = target.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=relative_path)

    forbidden_name_pattern = re.compile(
        r"^(HARD_CAP_.*|MAX_WORKERS|MAX_TABS|clamp_.*_concurrency)$"
    )
    offenders: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if forbidden_name_pattern.match(node.name):
                offenders.append(f"def {node.name}")
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and forbidden_name_pattern.match(tgt.id):
                    offenders.append(f"assign {tgt.id}")
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and forbidden_name_pattern.match(node.target.id)
        ):
            offenders.append(f"annassign {node.target.id}")

    assert offenders == [], f"Forbidden invented cap symbol(s) in {relative_path}: {offenders}"
