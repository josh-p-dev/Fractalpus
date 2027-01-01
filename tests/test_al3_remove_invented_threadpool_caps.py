"""Behavioral tests verifying removal of invented ThreadPoolExecutor caps (AL3-8004)."""

from __future__ import annotations

import pytest

from fractalpus.bus.restart_recovery import _resolve_worktree_probe_workers
from fractalpus.humanizer.investigative_engine import _resolve_tool_pool_workers
from fractalpus.organ_probes.subpackage_wiring_coverage import (
    _resolve_discovery_workers,
)


@pytest.mark.parametrize("cpu_count", [32, 64])
def test_high_core_large_workload_exceeds_old_caps(
    monkeypatch: pytest.MonkeyPatch,
    cpu_count: int,
) -> None:
    """High-core hosts with large workloads must scale past old 8/16 ceilings."""
    monkeypatch.setattr("os.cpu_count", lambda: cpu_count)

    assert _resolve_worktree_probe_workers(100) > 8
    assert _resolve_tool_pool_workers(100) > 8
    assert _resolve_discovery_workers() > 16
    assert _resolve_discovery_workers(100) > 16


@pytest.mark.parametrize("count", [1, 2, 3])
def test_small_workload_scales_to_item_count(
    monkeypatch: pytest.MonkeyPatch,
    count: int,
) -> None:
    """Small workloads should not over-allocate beyond the number of items."""
    monkeypatch.setattr("os.cpu_count", lambda: 16)

    assert _resolve_worktree_probe_workers(count) == count
    assert _resolve_tool_pool_workers(count) == count
    assert _resolve_discovery_workers(count) == count


def test_zero_workload_returns_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero-item workloads return at least 1 worker."""
    monkeypatch.setattr("os.cpu_count", lambda: 16)

    assert _resolve_worktree_probe_workers(0) == 1
    assert _resolve_tool_pool_workers(0) == 1
    assert _resolve_discovery_workers(0) == 1


def test_cpu_count_none_falls_back_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    """When os.cpu_count() returns None, all resolvers stay valid (>= 1)."""
    monkeypatch.setattr("os.cpu_count", lambda: None)

    assert _resolve_worktree_probe_workers(100) >= 1
    assert _resolve_tool_pool_workers(100) >= 1
    assert _resolve_discovery_workers() >= 1
    assert _resolve_discovery_workers(100) >= 1


def test_no_invented_cap_clamp_at_16_cores(monkeypatch: pytest.MonkeyPatch) -> None:
    """With 16 cores and 100 tasks, budget is 32 (not clamped to 8 or 16)."""
    monkeypatch.setattr("os.cpu_count", lambda: 16)

    assert _resolve_worktree_probe_workers(100) == 32
    assert _resolve_tool_pool_workers(100) == 32
    assert _resolve_discovery_workers() == 32
    assert _resolve_discovery_workers(100) == 32
