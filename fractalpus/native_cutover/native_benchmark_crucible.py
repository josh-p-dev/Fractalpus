"""Cross-OS Native-vs-Python Sub-Millisecond Benchmark & Parity Crucible.

Runs paired native and Python workload callables over a configurable number of
iterations, measures P50/P95/P99 latency histograms via ``time.perf_counter_ns()``,
computes safe speedup ratios (``python_p99_ms / native_p99_ms``), enforces strict
100% output parity with immediate divergence capture, and emits BOM-less UTF-8
JSON receipts with UTC ISO-8601 timestamps (Python 3.10+ compatible).
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.cli_parity_suite import (
    CliExecutionResult,
    CliParityCase,
    CliParitySuiteReceipt,
    run_cli_parity_suite,
)


def _utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp compatible with Python 3.10+."""
    return datetime.now(timezone.utc).isoformat()


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Return the nearest-rank percentile from a pre-sorted non-empty list."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = max(0, min(len(sorted_values) - 1, math.ceil((pct / 100.0) * len(sorted_values)) - 1))
    return sorted_values[rank]


def _safe_speedup_ratio(python_ms: float, native_ms: float) -> float:
    """Return ``python_ms / native_ms`` with a zero-latency division guard."""
    if native_ms <= 0.0 or python_ms <= 0.0:
        return 0.0
    return python_ms / native_ms


def _json_safe_value(value: Any) -> Any:
    """Convert arbitrary values into JSON-serializable representations."""
    try:
        json.dumps(value)
    except TypeError:
        return repr(value)
    return value


@dataclass(frozen=True)
class LatencyHistogram:
    """Latency summary statistics in milliseconds."""

    p50_ms: float
    p95_ms: float
    p99_ms: float
    min_ms: float
    max_ms: float
    mean_ms: float
    samples: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "min_ms": self.min_ms,
            "max_ms": self.max_ms,
            "mean_ms": self.mean_ms,
            "samples": self.samples,
        }


def compute_latency_histogram(samples_ms: list[float]) -> LatencyHistogram:
    """Compute P50/P95/P99/min/max/mean from millisecond latency samples."""
    if not samples_ms:
        return LatencyHistogram(
            p50_ms=0.0,
            p95_ms=0.0,
            p99_ms=0.0,
            min_ms=0.0,
            max_ms=0.0,
            mean_ms=0.0,
            samples=0,
        )
    ordered = sorted(samples_ms)
    total = sum(ordered)
    return LatencyHistogram(
        p50_ms=_percentile(ordered, 50.0),
        p95_ms=_percentile(ordered, 95.0),
        p99_ms=_percentile(ordered, 99.0),
        min_ms=ordered[0],
        max_ms=ordered[-1],
        mean_ms=total / len(ordered),
        samples=len(ordered),
    )


@dataclass(frozen=True)
class ParityDivergence:
    """Concrete details captured when native output diverges from Python."""

    iteration: int
    expected: Any
    actual: Any

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": self.iteration,
            "expected": _json_safe_value(self.expected),
            "actual": _json_safe_value(self.actual),
        }


@dataclass(frozen=True)
class NativeBenchmarkReceipt:
    """Receipt produced by a paired native-vs-Python benchmark run."""

    workload_name: str
    iterations_requested: int
    iterations_completed: int
    parity_ok: bool
    divergence: ParityDivergence | None
    native_latency: LatencyHistogram
    python_latency: LatencyHistogram
    speedup_p50: float
    speedup_p95: float
    speedup_p99: float
    speedup_ratio: float
    timestamp_utc: str
    cli_parity_summary: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "workload_name": self.workload_name,
            "iterations_requested": self.iterations_requested,
            "iterations_completed": self.iterations_completed,
            "parity_ok": self.parity_ok,
            "divergence": self.divergence.to_dict() if self.divergence is not None else None,
            "native_latency": self.native_latency.to_dict(),
            "python_latency": self.python_latency.to_dict(),
            "speedup_p50": self.speedup_p50,
            "speedup_p95": self.speedup_p95,
            "speedup_p99": self.speedup_p99,
            "speedup_ratio": self.speedup_ratio,
            "timestamp_utc": self.timestamp_utc,
            "cli_parity_summary": self.cli_parity_summary,
        }

    def to_json(self, *, indent: int = 2) -> str:
        """Serialize the receipt to a UTF-8 JSON string without BOM."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True) + "\n"

    def write_json(self, path: Path, *, indent: int = 2) -> Path:
        """Write a BOM-less UTF-8 JSON receipt to ``path``."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(indent=indent), encoding="utf-8")
        return target


def run_native_benchmark_crucible(
    workload_name: str,
    native_runner: Callable[[int], Any],
    python_runner: Callable[[int], Any],
    *,
    iterations: int = 100,
    output_path: Path | None = None,
    cli_parity_receipt: CliParitySuiteReceipt | None = None,
    cli_parity_runners: (
        tuple[
            Callable[[CliParityCase], CliExecutionResult],
            Callable[[CliParityCase], CliExecutionResult],
        ]
        | None
    ) = None,
    cli_parity_cases: tuple[CliParityCase, ...] | None = None,
) -> NativeBenchmarkReceipt:
    """Run paired native vs Python workloads and verify strict 100% output parity.

    Stops immediately on the first parity divergence and records the iteration
    index, expected Python output, and actual native output.
    """
    if iterations < 0:
        raise ValueError(f"iterations must be >= 0, got {iterations}")

    native_samples_ms: list[float] = []
    python_samples_ms: list[float] = []
    divergence: ParityDivergence | None = None
    parity_ok = True
    completed = 0

    for idx in range(iterations):
        py_start = time.perf_counter_ns()
        py_result = python_runner(idx)
        py_elapsed_ms = (time.perf_counter_ns() - py_start) / 1_000_000.0

        nat_start = time.perf_counter_ns()
        nat_result = native_runner(idx)
        nat_elapsed_ms = (time.perf_counter_ns() - nat_start) / 1_000_000.0

        python_samples_ms.append(py_elapsed_ms)
        native_samples_ms.append(nat_elapsed_ms)
        completed = idx + 1

        if nat_result != py_result:
            parity_ok = False
            divergence = ParityDivergence(
                iteration=idx,
                expected=py_result,
                actual=nat_result,
            )
            break

    native_hist = compute_latency_histogram(native_samples_ms)
    python_hist = compute_latency_histogram(python_samples_ms)
    speedup_p50 = _safe_speedup_ratio(python_hist.p50_ms, native_hist.p50_ms)
    speedup_p95 = _safe_speedup_ratio(python_hist.p95_ms, native_hist.p95_ms)
    speedup_p99 = _safe_speedup_ratio(python_hist.p99_ms, native_hist.p99_ms)

    effective_cli_parity = cli_parity_receipt
    if effective_cli_parity is None and cli_parity_runners is not None:
        cli_native_runner, cli_python_runner = cli_parity_runners
        effective_cli_parity = run_cli_parity_suite(
            cli_native_runner,
            cli_python_runner,
            cases=cli_parity_cases,
        )

    receipt = NativeBenchmarkReceipt(
        workload_name=workload_name,
        iterations_requested=iterations,
        iterations_completed=completed,
        parity_ok=parity_ok,
        divergence=divergence,
        native_latency=native_hist,
        python_latency=python_hist,
        speedup_p50=speedup_p50,
        speedup_p95=speedup_p95,
        speedup_p99=speedup_p99,
        speedup_ratio=speedup_p99,
        timestamp_utc=_utc_now_iso(),
        cli_parity_summary=(
            effective_cli_parity.summary_dict() if effective_cli_parity is not None else None
        ),
    )

    if output_path is not None:
        receipt.write_json(output_path)

    return receipt
