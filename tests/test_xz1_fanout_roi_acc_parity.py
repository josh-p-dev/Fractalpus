"""Parity tests for read_share_metrics_s0 fanout-roi Blood binary (XZ-1 / #7530)."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

CRATE_DIR = Path(__file__).resolve().parent.parent / "fractalpus-native" / "read_share_metrics_s0"


def _find_binary() -> Path | None:
    """Locate the compiled read_share_metrics_s0 binary in target/."""
    candidates = [
        CRATE_DIR / "read_share_metrics_s0.exe",
        CRATE_DIR / "read_share_metrics_s0",
        CRATE_DIR / "target" / "release" / "read_share_metrics_s0.exe",
        CRATE_DIR / "target" / "release" / "read_share_metrics_s0",
        CRATE_DIR / "target" / "debug" / "read_share_metrics_s0.exe",
        CRATE_DIR / "target" / "debug" / "read_share_metrics_s0",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _ensure_binary() -> Path:
    binary = _find_binary()
    if binary is not None:
        return binary
    blood = shutil.which("blood")
    if blood is None:
        pytest.skip("blood compiler not found on PATH and no prebuilt binary available")
    proc = subprocess.run(
        [blood, "build"],
        cwd=CRATE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"blood build failed:\n{proc.stdout}\n{proc.stderr}"
    binary = _find_binary()
    assert binary is not None, "compiled binary not found after blood build"
    return binary


def _ref_clamp(val: float, low: float, high: float) -> float:
    if math.isnan(val):
        return 0.0
    if val < low:
        return low
    if val > high:
        return high
    return val


def _ref_safe_div(num: float, den: float) -> float:
    return num / den if den > 0.0 else 0.0


def _ref_accumulate_fanout_roi(payload: dict) -> dict:
    seats = payload.get("seats", [])
    if not seats:
        return {
            "ok": True,
            "backend": "native_blood_s0",
            "seats_observed": 0,
            "total_reads": 0,
            "total_shared_hits": 0,
            "total_valid_hits": 0,
            "total_stale_faults": 0,
            "total_cross_seat_reuse_hits": 0,
            "aggregate_hit_rate": 0.0,
            "fanout_speedup_factor": 1.0,
            "cost_saved_usd": 0.0,
            "cost_reduction_pct": 0.0,
            "coherency_ratio": 1.0,
            "coherency_verified": True,
            "bytes_saved": 0,
            "roi_composite_score": 0.0,
            "superlinear_lift": False,
        }

    total_reads = 0
    total_shared_hits = 0
    total_valid_hits = 0
    total_stale_faults = 0
    total_cross_seat_reuse_hits = 0
    total_solo_hits = 0
    total_latency_ms = 0.0
    total_cold_latency_ms = 0.0
    total_cost_usd = 0.0
    total_cold_cost_usd = 0.0
    total_bytes_served = 0
    total_cold_bytes = 0

    for s in seats:
        reads = max(0, int(s["reads"]))
        hits = max(0, int(s["hits"]))
        stale = max(0, int(s["stale_read_faults"]))
        reuse = max(0, int(s["cross_seat_reuse_hits"]))
        solo = max(0, int(s["solo_hits"]))
        valid = max(0, hits - stale)

        total_reads += reads
        total_shared_hits += hits
        total_valid_hits += valid
        total_stale_faults += stale
        total_cross_seat_reuse_hits += reuse
        total_solo_hits += solo
        total_latency_ms += max(0.0, float(s["latency_ms"]))
        total_cold_latency_ms += max(0.0, float(s["cold_latency_ms"]))
        total_cost_usd += max(0.0, float(s["cost_usd"]))
        total_cold_cost_usd += max(0.0, float(s["cold_cost_usd"]))
        total_bytes_served += max(0, int(s["bytes_served"]))
        total_cold_bytes += max(0, int(s["cold_baseline_bytes"]))

    seats_observed = len(seats)
    aggregate_hit_rate = _ref_clamp(_ref_safe_div(total_valid_hits, total_reads), 0.0, 1.0)
    fanout_speedup_factor = (
        total_cold_latency_ms / total_latency_ms
        if total_latency_ms > 0.0 and total_cold_latency_ms > 0.0
        else 1.0
    )
    cost_saved_usd = max(0.0, total_cold_cost_usd - total_cost_usd)
    cost_reduction_pct = (
        ((total_cold_cost_usd - total_cost_usd) / total_cold_cost_usd) * 100.0
        if total_cold_cost_usd > 0.0
        else 0.0
    )
    coherency_ratio = (
        _ref_clamp(_ref_safe_div(total_valid_hits, total_shared_hits), 0.0, 1.0)
        if total_shared_hits > 0
        else 1.0
    )
    coherency_verified = total_stale_faults == 0
    bytes_saved = max(0, total_cold_bytes - total_bytes_served)
    cost_norm = _ref_clamp(cost_reduction_pct / 100.0, 0.0, 1.0)
    roi_composite_score = _ref_clamp(
        aggregate_hit_rate * 0.4 + coherency_ratio * 0.3 + cost_norm * 0.3,
        0.0,
        1.0,
    )
    superlinear_lift = (
        seats_observed > 1 and total_valid_hits > total_solo_hits and fanout_speedup_factor > 1.0
    )

    return {
        "ok": True,
        "backend": "native_blood_s0",
        "seats_observed": seats_observed,
        "total_reads": total_reads,
        "total_shared_hits": total_shared_hits,
        "total_valid_hits": total_valid_hits,
        "total_stale_faults": total_stale_faults,
        "total_cross_seat_reuse_hits": total_cross_seat_reuse_hits,
        "aggregate_hit_rate": aggregate_hit_rate,
        "fanout_speedup_factor": fanout_speedup_factor,
        "cost_saved_usd": cost_saved_usd,
        "cost_reduction_pct": cost_reduction_pct,
        "coherency_ratio": coherency_ratio,
        "coherency_verified": coherency_verified,
        "bytes_saved": bytes_saved,
        "roi_composite_score": roi_composite_score,
        "superlinear_lift": superlinear_lift,
    }


def _assert_summary_parity(actual: dict, expected: dict) -> None:
    for key, exp in expected.items():
        act = actual[key]
        if isinstance(exp, float):
            assert math.isclose(act, exp, rel_tol=1e-9, abs_tol=1e-9), (
                f"mismatch for {key}: actual={act!r}, expected={exp!r}"
            )
        else:
            assert act == exp, f"mismatch for {key}: actual={act!r}, expected={exp!r}"


def test_health_includes_fanout_roi_accumulate() -> None:
    binary = _ensure_binary()
    proc = subprocess.run(
        [str(binary), "health"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert "read_share_metrics_score" in data["capabilities"]
    assert "fanout_roi_accumulate" in data["capabilities"]


@pytest.mark.parametrize(
    "payload",
    [
        {"seats": []},
        {
            "seats": [
                {
                    "reads": 100,
                    "hits": 80,
                    "stale_read_faults": 0,
                    "cross_seat_reuse_hits": 50,
                    "solo_hits": 30,
                    "latency_ms": 25.0,
                    "cold_latency_ms": 100.0,
                    "cost_usd": 0.25,
                    "cold_cost_usd": 1.0,
                    "bytes_served": 400,
                    "cold_baseline_bytes": 1000,
                },
                {
                    "reads": 100,
                    "hits": 90,
                    "stale_read_faults": 0,
                    "cross_seat_reuse_hits": 60,
                    "solo_hits": 20,
                    "latency_ms": 25.0,
                    "cold_latency_ms": 100.0,
                    "cost_usd": 0.25,
                    "cold_cost_usd": 1.0,
                    "bytes_served": 300,
                    "cold_baseline_bytes": 1000,
                },
            ]
        },
        {
            "seats": [
                {
                    "reads": 20,
                    "hits": 10,
                    "stale_read_faults": 4,
                    "cross_seat_reuse_hits": 5,
                    "solo_hits": 6,
                    "latency_ms": 50.0,
                    "cold_latency_ms": 100.0,
                    "cost_usd": 0.5,
                    "cold_cost_usd": 1.0,
                    "bytes_served": 500,
                    "cold_baseline_bytes": 1000,
                },
                {
                    "reads": 20,
                    "hits": 5,
                    "stale_read_faults": 9,
                    "cross_seat_reuse_hits": 2,
                    "solo_hits": 5,
                    "latency_ms": 50.0,
                    "cold_latency_ms": 50.0,
                    "cost_usd": 0.5,
                    "cold_cost_usd": 0.5,
                    "bytes_served": 600,
                    "cold_baseline_bytes": 500,
                },
            ]
        },
    ],
)
def test_fanout_roi_parity(payload: dict) -> None:
    binary = _ensure_binary()
    proc = subprocess.run(
        [str(binary), "fanout-roi"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    actual = json.loads(proc.stdout)
    expected = _ref_accumulate_fanout_roi(payload)
    _assert_summary_parity(actual, expected)


@pytest.mark.parametrize("raw_input,expected_error", [("", "EMPTY_INPUT"), ("   \n", "EMPTY_INPUT"), ("{bad json", "MALFORMED_INPUT")])
def test_fanout_roi_fails_closed(raw_input: str, expected_error: str) -> None:
    binary = _ensure_binary()
    proc = subprocess.run(
        [str(binary), "fanout-roi"],
        input=raw_input,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["error"] == expected_error
