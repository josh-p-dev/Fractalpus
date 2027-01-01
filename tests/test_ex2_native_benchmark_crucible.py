"""Tests for the Cross-OS Native-vs-Python Sub-Millisecond Benchmark & Parity Crucible."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.native_cutover.cross_harness_parity_crucible import (
    run_native_parity_benchmark,
)
from fractalpus.native_cutover.native_benchmark_crucible import (
    _safe_speedup_ratio,
    compute_latency_histogram,
    run_native_benchmark_crucible,
)


def test_matching_runners_report_parity_ok_and_histograms(tmp_path: Path) -> None:
    receipt_path = tmp_path / "bench_receipt.json"

    def py_runner(i: int) -> dict[str, int]:
        time.sleep(0.001)
        return {"index": i, "value": i * 2}

    def nat_runner(i: int) -> dict[str, int]:
        return {"index": i, "value": i * 2}

    receipt = run_native_benchmark_crucible(
        "double_index",
        nat_runner,
        py_runner,
        iterations=5,
        output_path=receipt_path,
    )

    assert receipt.parity_ok is True
    assert receipt.divergence is None
    assert receipt.iterations_requested == 5
    assert receipt.iterations_completed == 5
    assert receipt.native_latency.samples == 5
    assert receipt.python_latency.samples == 5
    assert receipt.python_latency.p50_ms <= receipt.python_latency.p95_ms <= receipt.python_latency.p99_ms
    assert receipt.native_latency.p50_ms <= receipt.native_latency.p95_ms <= receipt.native_latency.p99_ms
    assert receipt.speedup_ratio == receipt.speedup_p99
    assert receipt.speedup_ratio >= 0.0

    parsed_ts = datetime.fromisoformat(receipt.timestamp_utc)
    assert parsed_ts.tzinfo is not None

    raw = receipt_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    payload = json.loads(raw.decode("utf-8"))
    assert payload["parity_ok"] is True
    assert payload["workload_name"] == "double_index"
    assert payload["divergence"] is None
    assert payload["iterations_completed"] == 5


def test_divergent_native_runner_stops_immediately() -> None:
    native_calls = 0
    python_calls = 0

    def py_runner(i: int) -> int:
        nonlocal python_calls
        python_calls += 1
        return i + 10

    def nat_runner(i: int) -> int:
        nonlocal native_calls
        native_calls += 1
        if i == 2:
            return 999
        return i + 10

    receipt = run_native_benchmark_crucible(
        "divergent_workload",
        nat_runner,
        py_runner,
        iterations=10,
    )

    assert receipt.parity_ok is False
    assert receipt.iterations_completed == 3
    assert python_calls == 3
    assert native_calls == 3
    assert receipt.divergence is not None
    assert receipt.divergence.iteration == 2
    assert receipt.divergence.expected == 12
    assert receipt.divergence.actual == 999


def test_empty_and_single_iteration_edge_cases() -> None:
    empty = run_native_benchmark_crucible(
        "empty",
        lambda i: i,
        lambda i: i,
        iterations=0,
    )
    assert empty.parity_ok is True
    assert empty.iterations_completed == 0
    assert empty.native_latency.samples == 0
    assert empty.python_latency.samples == 0
    assert empty.speedup_ratio == 0.0

    single = run_native_benchmark_crucible(
        "single",
        lambda i: f"ok-{i}",
        lambda i: f"ok-{i}",
        iterations=1,
    )
    assert single.parity_ok is True
    assert single.iterations_completed == 1
    assert single.native_latency.samples == 1
    assert single.python_latency.p50_ms == single.python_latency.p95_ms == single.python_latency.p99_ms


def test_zero_latency_division_guard_and_negative_iterations() -> None:
    assert _safe_speedup_ratio(1.5, 0.0) == 0.0
    assert _safe_speedup_ratio(0.0, 1.5) == 0.0
    assert _safe_speedup_ratio(0.0, 0.0) == 0.0
    assert _safe_speedup_ratio(10.0, 2.0) == pytest.approx(5.0)

    hist = compute_latency_histogram([])
    assert hist.samples == 0
    assert hist.mean_ms == 0.0

    with pytest.raises(ValueError, match="iterations must be >= 0"):
        run_native_benchmark_crucible("bad", lambda i: i, lambda i: i, iterations=-1)


def test_cross_harness_parity_crucible_delegates_benchmark(tmp_path: Path) -> None:
    receipt_path = tmp_path / "delegated_receipt.json"
    receipt = run_native_parity_benchmark(
        "parity_delegate",
        lambda i: {"n": i},
        lambda i: {"n": i},
        iterations=3,
        output_path=receipt_path,
    )
    assert receipt.parity_ok is True
    assert receipt.iterations_completed == 3
    assert receipt_path.exists()
    assert not receipt_path.read_bytes().startswith(b"\xef\xbb\xbf")
