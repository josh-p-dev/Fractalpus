"""Behavioral parity, conservation, and latency tests for epoch_stamp_s0 and budget_ledger_s0."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import BudgetLedger, InsufficientBudgetError
from fractalpus.upgrade_cells import native_epoch_stamp_bridge as epoch_bridge

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EPOCH_CRATE = _REPO_ROOT / "fractalpus-native" / "epoch_stamp_s0"
_BUDGET_CRATE = _REPO_ROOT / "fractalpus-native" / "budget_ledger_s0"


def _find_binary(crate_dir: Path, name: str) -> Path | None:
    candidates = (
        crate_dir / "target" / "release" / f"{name}.exe",
        crate_dir / "target" / "release" / name,
        crate_dir / "target" / "debug" / f"{name}.exe",
        crate_dir / "target" / "debug" / name,
        crate_dir / f"{name}.exe",
        crate_dir / name,
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def _run_native(binary: Path, args: list[str], payload: dict[str, Any] | None = None) -> dict[str, Any]:
    proc = subprocess.run(
        [str(binary), *args],
        input="" if payload is None else json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"{binary.name} exited {proc.returncode}: {proc.stderr or proc.stdout}"
    return json.loads(proc.stdout)


def _py_aggregate_events(req: dict[str, Any]) -> dict[str, Any]:
    events: list[dict[str, Any]] = list(req["events"])
    now_ts = float(req["now_ts"])
    window_s = float(req["burn_rate_window_seconds"])
    alert_usd = float(req["burn_rate_alert_usd_per_hour"])
    spike_mult = float(req["burn_rate_spike_multiplier"])
    baseline = float(req["baseline_usd_per_hour"])

    total_events = len(events)
    total_in = total_out = total_cached = 0
    total_cost = total_savings = total_lat = 0.0
    jev_cost = or_cost = s0_cost = 0.0
    win_events = 0
    win_cost = 0.0

    use_window = now_ts > 0.0 and window_s > 0.0
    win_start = now_ts - window_s

    for ev in events:
        cost = max(0.0, float(ev["cost_usd"]))
        savings = max(0.0, float(ev["cache_savings_usd"]))
        lat = max(0.0, float(ev["latency_ms"]))
        total_in += int(ev["input_tokens"])
        total_out += int(ev["output_tokens"])
        total_cached += int(ev["cached_tokens"])
        total_cost += cost
        total_savings += savings
        total_lat += lat
        if ev["provider"] == "hosted_jev" or ev["tier"] == "s1_jev":
            jev_cost += cost
        if ev["provider"] == "openrouter" or ev["tier"] == "s2a_openrouter":
            or_cost += cost
        if ev["tier"] == "s0_blood":
            s0_cost += cost
        if not use_window or float(ev["timestamp"]) >= win_start:
            win_events += 1
            win_cost += cost

    avg_lat = round(total_lat / total_events, 3) if total_events > 0 else 0.0
    window_hours = (window_s / 3600.0) if window_s > 0.0 else 1.0
    burn_rate = win_cost / window_hours
    threshold_exceeded = alert_usd > 0.0 and burn_rate >= alert_usd
    spike_ratio = (burn_rate / baseline) if baseline > 0.0 else 0.0
    spike_exceeded = baseline > 0.0 and spike_mult > 0.0 and spike_ratio >= spike_mult
    if threshold_exceeded and spike_exceeded:
        reason = "threshold_and_spike_exceeded"
    elif threshold_exceeded:
        reason = "threshold_exceeded"
    elif spike_exceeded:
        reason = "spike_exceeded"
    else:
        reason = "none"

    return {
        "ok": True,
        "engine": "blood_s0",
        "total_events": total_events,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_cached_tokens": total_cached,
        "total_cost_usd": round(total_cost, 6),
        "total_cache_savings_usd": round(total_savings, 6),
        "total_latency_ms": round(total_lat, 3),
        "avg_latency_ms": avg_lat,
        "hosted_jev_cost_usd": round(jev_cost, 6),
        "openrouter_cost_usd": round(or_cost, 6),
        "s0_blood_cost_usd": round(s0_cost, 6),
        "window_events": win_events,
        "window_cost_usd": round(win_cost, 6),
        "burn_rate_usd_per_hour": round(burn_rate, 6),
        "spike_ratio": round(spike_ratio, 4),
        "threshold_exceeded": threshold_exceeded,
        "spike_exceeded": spike_exceeded,
        "burn_rate_anomaly": threshold_exceeded or spike_exceeded,
        "anomaly_reason": reason,
    }


def _strip_backend(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != "backend"}


def test_epoch_stamp_python_monotonic_and_stale_rejection() -> None:
    assert epoch_bridge.parse_semver("v1.2.3") == (1, 2, 3)
    assert epoch_bridge.parse_semver("V0.10.2") == (0, 10, 2)
    assert epoch_bridge.parse_semver("1.2") is None
    assert epoch_bridge.parse_semver("1.2.3.4") is None
    assert epoch_bridge.compare_semver((1, 2, 3), (1, 2, 4)) == -1
    assert epoch_bridge.compare_semver((2, 0, 0), (1, 9, 9)) == 1
    assert epoch_bridge.compare_semver((1, 2, 3), (1, 2, 3)) == 0

    up = epoch_bridge.check_downgrade("v2.1.0", "2.0.9")
    assert up["valid"] is True
    assert up["is_downgrade"] is False

    down = epoch_bridge.check_downgrade("1.9.9", "2.0.0")
    assert down["valid"] is False
    assert down["is_downgrade"] is True
    assert down["errors"] == ["downgrade_detected:1.9.9<2.0.0"]

    parity_bad = epoch_bridge.check_epoch_parity(
        expected_epoch=10,
        expected_version="5.21.0",
        targets=[
            {"target": "plugin", "epoch": 10, "version": "5.21.0"},
            {"target": "cli", "epoch": 9, "version": "5.21.0"},
            {"target": "mcp", "epoch": 10, "version": "5.20.0"},
            {"target": "daemon", "epoch": 10, "version": "5.22.0"},
            {"target": "  ", "epoch": 8, "version": "bad"},
        ],
    )
    assert parity_bad["valid"] is False
    assert parity_bad["is_downgrade"] is True
    assert parity_bad["errors"] == [
        "epoch_mismatch:cli",
        "version_downgrade:mcp",
        "version_drift:daemon",
        "epoch_mismatch:unknown",
        "malformed_version:unknown:bad",
    ]


def test_budget_ledger_reserve_commit_rollback_conservation(tmp_path: Path) -> None:
    ledger = BudgetLedger(
        tmp_path / "test_budget.db",
        default_cap_usd=10.0,
        reconcile_legacy_caps=False,
        peer_db_paths=(),
    )
    try:
        scope = "vm2_conservation"
        snap0 = ledger.snapshot(scope)
        assert snap0.cap_usd == pytest.approx(10.0)
        assert snap0.spent_usd == pytest.approx(0.0)
        assert snap0.active_reserved_usd == pytest.approx(0.0)
        assert snap0.available_usd == pytest.approx(10.0)

        h1 = ledger.reserve(agent_id="a1", scope_key=scope, estimated_usd=4.0, lease_ttl_s=60.0)
        snap1 = ledger.snapshot(scope)
        assert snap1.active_reserved_usd == pytest.approx(4.0)
        assert snap1.available_usd == pytest.approx(6.0)
        assert snap1.spent_usd + snap1.active_reserved_usd + snap1.available_usd == pytest.approx(snap1.cap_usd)

        # Commit below estimate -> refund returns to available budget
        c1 = ledger.commit(h1.reservation_id, actual_usd=2.5)
        assert c1.refund_usd == pytest.approx(1.5)
        assert c1.overage_usd == pytest.approx(0.0)
        snap2 = ledger.snapshot(scope)
        assert snap2.spent_usd == pytest.approx(2.5)
        assert snap2.active_reserved_usd == pytest.approx(0.0)
        assert snap2.available_usd == pytest.approx(7.5)

        # Reserve and rollback -> restores full reserved amount
        h2 = ledger.reserve(agent_id="a2", scope_key=scope, estimated_usd=5.0, lease_ttl_s=60.0)
        assert ledger.rollback(h2.reservation_id, reason="cancelled") is True
        snap3 = ledger.snapshot(scope)
        assert snap3.spent_usd == pytest.approx(2.5)
        assert snap3.active_reserved_usd == pytest.approx(0.0)
        assert snap3.available_usd == pytest.approx(7.5)

        # Over-budget reservation must be rejected without mutating balances
        with pytest.raises(InsufficientBudgetError):
            ledger.reserve(agent_id="a3", scope_key=scope, estimated_usd=8.0, lease_ttl_s=60.0)
        snap4 = ledger.snapshot(scope)
        assert snap4.spent_usd == pytest.approx(2.5)
        assert snap4.active_reserved_usd == pytest.approx(0.0)
        assert snap4.available_usd == pytest.approx(7.5)
    finally:
        ledger.close()


def test_epoch_stamp_s0_native_parity_and_latency() -> None:
    binary = _find_binary(_EPOCH_CRATE, "epoch_stamp_s0")
    if binary is None:
        pytest.skip("epoch_stamp_s0 native binary not built in this environment")

    t0 = time.perf_counter()
    native_down = _run_native(
        binary,
        [],
        {"op": "check_downgrade", "candidate_version": "1.9.0", "active_version": "2.0.0"},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    py_down = epoch_bridge.check_downgrade("1.9.0", "2.0.0")
    assert _strip_backend(native_down) == _strip_backend(py_down)
    assert elapsed_ms < 5000.0

    targets = [
        {"target": "plugin", "epoch": 4, "version": "5.21.0"},
        {"target": "cli", "epoch": 3, "version": "5.20.0"},
    ]
    native_parity = _run_native(
        binary,
        [],
        {
            "op": "check_parity",
            "expected_epoch": 4,
            "expected_version": "5.21.0",
            "targets": targets,
        },
    )
    py_parity = epoch_bridge.check_epoch_parity(4, "5.21.0", targets)
    assert _strip_backend(native_parity) == _strip_backend(py_parity)


def test_budget_ledger_s0_native_parity_and_latency() -> None:
    binary = _find_binary(_BUDGET_CRATE, "budget_ledger_s0")
    if binary is None:
        pytest.skip("budget_ledger_s0 native binary not built in this environment")

    req = {
        "events": [
            {
                "provider": "openrouter",
                "model": "m",
                "tier": "s2a_openrouter",
                "scope_key": "s2a",
                "input_tokens": 100,
                "output_tokens": 50,
                "cached_tokens": 0,
                "cost_usd": 1.0,
                "cache_savings_usd": 0.0,
                "latency_ms": 100.0,
                "timestamp": 100.0,
                "cache_hit": False,
            },
            {
                "provider": "hosted_jev",
                "model": "jev-1.16.0",
                "tier": "s1_jev",
                "scope_key": "daily_jev",
                "input_tokens": 200,
                "output_tokens": 100,
                "cached_tokens": 50,
                "cost_usd": 3.0,
                "cache_savings_usd": 0.5,
                "latency_ms": 200.0,
                "timestamp": 3900.0,
                "cache_hit": True,
            },
        ],
        "now_ts": 4000.0,
        "burn_rate_window_seconds": 1800.0,
        "burn_rate_alert_usd_per_hour": 4.0,
        "burn_rate_spike_multiplier": 2.0,
        "baseline_usd_per_hour": 2.0,
    }
    t0 = time.perf_counter()
    native = _run_native(binary, ["aggregate"], req)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert native == _py_aggregate_events(req)
    assert elapsed_ms < 5000.0
