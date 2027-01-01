"""RAM/CPU-governed parallel DAG fanout executor (zero INVENTED_CAP).

Governs concurrent wave width strictly from live or injected RAM/CPU headroom
and HTTP ``429`` / ``Retry-After`` backpressure signals. Never introduces
hardcoded concurrency caps (``HARD_CAP_*``, ``MAX_WORKERS``, ``MAX_TABS``).
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "FanoutExecutionReceipt",
    "HeadroomSample",
    "assess_fanout_backpressure",
    "compute_dynamic_fanout_width",
    "execute_parallel_fanout_wave",
    "sample_host_headroom",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class HeadroomSample:
    """Snapshot of live or injected RAM/CPU headroom and backpressure signals."""

    available_ram_mb: float | None = None
    total_ram_mb: float | None = None
    ram_free_ratio: float | None = None
    cpu_count: int = 1
    cpu_utilization: float | None = None
    retry_after_seconds: float | None = None
    rate_limited_429: bool = False
    ram_mb_per_worker: float = 256.0
    sampled_at_utc: str = field(default_factory=_utc_now_iso)


@dataclass
class FanoutExecutionReceipt:
    """Deterministic receipt for a parallel DAG fanout wave execution."""

    wave_id: str
    requested_width: int
    dynamic_width: int
    node_ids: list[str]
    statuses: list[str]
    results: list[Any]
    errors: list[str | None]
    backpressure_signals: dict[str, Any]
    duration_ms: float
    started_at_utc: str
    finished_at_utc: str
    schema_version: str = "smartscript.fanout_receipt.v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "wave_id": self.wave_id,
            "requested_width": int(self.requested_width),
            "dynamic_width": int(self.dynamic_width),
            "node_ids": list(self.node_ids),
            "statuses": list(self.statuses),
            "results": list(self.results),
            "errors": list(self.errors),
            "backpressure_signals": dict(self.backpressure_signals),
            "duration_ms": round(float(self.duration_ms), 4),
            "started_at_utc": self.started_at_utc,
            "finished_at_utc": self.finished_at_utc,
        }


def sample_host_headroom(
    *,
    retry_after_seconds: float | None = None,
    rate_limited_429: bool = False,
    ram_mb_per_worker: float = 256.0,
) -> HeadroomSample:
    """Collect a best-effort host RAM/CPU headroom sample using stdlib (optional psutil)."""
    cpu_count = max(1, int(os.cpu_count() or 1))
    available_ram_mb: float | None = None
    total_ram_mb: float | None = None
    ram_free_ratio: float | None = None
    cpu_utilization: float | None = None

    try:
        import psutil  # type: ignore[import-not-found]

        vm = psutil.virtual_memory()
        available_ram_mb = round(float(vm.available) / (1024.0 * 1024.0), 2)
        total_ram_mb = round(float(vm.total) / (1024.0 * 1024.0), 2)
        if vm.total > 0:
            ram_free_ratio = round(float(vm.available) / float(vm.total), 4)
        cpu_utilization = round(max(0.0, min(1.0, float(psutil.cpu_percent(interval=None)) / 100.0)), 4)
    except (ImportError, OSError, RuntimeError, AttributeError):
        pass

    return HeadroomSample(
        available_ram_mb=available_ram_mb,
        total_ram_mb=total_ram_mb,
        ram_free_ratio=ram_free_ratio,
        cpu_count=cpu_count,
        cpu_utilization=cpu_utilization,
        retry_after_seconds=retry_after_seconds,
        rate_limited_429=bool(rate_limited_429),
        ram_mb_per_worker=float(ram_mb_per_worker),
    )


def assess_fanout_backpressure(
    sample: HeadroomSample,
    requested_width: int,
) -> tuple[int, dict[str, Any]]:
    """Compute backpressure-governed dynamic fanout width and diagnostic signals.

    Strictly governed by RAM/CPU headroom and ``429`` / ``Retry-After`` signals
    with zero hardcoded upper caps.
    """
    requested = max(1, int(requested_width))
    reasons: list[str] = []
    width = requested

    retry_after = sample.retry_after_seconds
    retry_after_active = (
        retry_after is not None
        and math.isfinite(float(retry_after))
        and float(retry_after) > 0.0
    )

    if sample.rate_limited_429 or retry_after_active:
        width = 1
        if sample.rate_limited_429:
            reasons.append("rate_limited_429")
        if retry_after_active:
            reasons.append("retry_after_active")
    else:
        if sample.available_ram_mb is not None and sample.ram_mb_per_worker > 0.0:
            ram_budget = max(1, int(max(0.0, float(sample.available_ram_mb)) // float(sample.ram_mb_per_worker)))
            if ram_budget < width:
                width = ram_budget
                reasons.append("ram_headroom")
        elif sample.ram_free_ratio is not None:
            ratio = max(0.0, min(1.0, float(sample.ram_free_ratio)))
            if ratio < 0.10:
                ram_budget = 1
            elif ratio < 0.25:
                ram_budget = max(1, requested // 2)
            else:
                ram_budget = requested
            if ram_budget < width:
                width = ram_budget
                reasons.append("ram_free_ratio")

        if sample.cpu_utilization is not None:
            cpu_util = max(0.0, min(1.0, float(sample.cpu_utilization)))
            cpu_free_ratio = 1.0 - cpu_util
            if cpu_free_ratio <= 0.10:
                cpu_budget = 1
            else:
                cpu_budget = max(1, math.ceil(requested * cpu_free_ratio))
            if cpu_budget < width:
                width = cpu_budget
                reasons.append("cpu_utilization")

    width = max(1, width)
    signals: dict[str, Any] = {
        "requested_width": requested,
        "dynamic_width": width,
        "rate_limited_429": bool(sample.rate_limited_429),
        "retry_after_seconds": retry_after,
        "available_ram_mb": sample.available_ram_mb,
        "ram_free_ratio": sample.ram_free_ratio,
        "cpu_count": int(sample.cpu_count),
        "cpu_utilization": sample.cpu_utilization,
        "reasons": reasons,
    }
    return width, signals


def compute_dynamic_fanout_width(
    sample: HeadroomSample,
    requested_width: int,
) -> int:
    """Return the RAM/CPU and 429/Retry-After governed fanout width."""
    width, _signals = assess_fanout_backpressure(sample, requested_width)
    return width


def execute_parallel_fanout_wave(
    tasks: Sequence[Callable[[], Any]],
    *,
    wave_id: str = "wave-0",
    node_ids: Sequence[str] | None = None,
    sample: HeadroomSample | None = None,
    requested_width: int | None = None,
    receipt_path: str | Path | None = None,
) -> FanoutExecutionReceipt:
    """Execute a wave of callables concurrently with dynamic backpressure width.

    Provides sibling exception isolation, deterministic output ordering matching
    input order, and optional atomic JSON receipt persistence via
    ``fractalpus.fs_atomic.atomic_write_json``.
    """
    started_at_utc = _utc_now_iso()
    t0 = time.perf_counter()

    count = len(tasks)
    resolved_node_ids = (
        [str(nid) for nid in node_ids]
        if node_ids is not None
        else [f"{wave_id}:{idx}" for idx in range(count)]
    )
    if len(resolved_node_ids) != count:
        raise ValueError(
            f"node_ids length ({len(resolved_node_ids)}) must match tasks length ({count})"
        )

    eff_requested = max(1, int(requested_width if requested_width is not None else max(1, count)))
    eff_sample = sample if sample is not None else sample_host_headroom()
    dynamic_width, signals = assess_fanout_backpressure(eff_sample, eff_requested)

    results: list[Any] = [None] * count
    errors: list[str | None] = [None] * count
    statuses: list[str] = ["ok"] * count

    if count > 0:
        def _run_one(idx: int, fn: Callable[[], Any]) -> tuple[int, bool, Any, str | None]:
            try:
                return idx, True, fn(), None
            except Exception as exc:  # noqa: BLE001 — sibling isolation requires catching node errors
                return idx, False, None, f"{type(exc).__name__}: {exc}"

        with ThreadPoolExecutor(max_workers=dynamic_width) as executor:
            futures = [executor.submit(_run_one, idx, fn) for idx, fn in enumerate(tasks)]
            for fut in futures:
                idx, ok, value, err = fut.result()
                if ok:
                    statuses[idx] = "ok"
                    results[idx] = value
                else:
                    statuses[idx] = "error"
                    errors[idx] = err

    duration_ms = (time.perf_counter() - t0) * 1000.0
    finished_at_utc = _utc_now_iso()

    receipt = FanoutExecutionReceipt(
        wave_id=wave_id,
        requested_width=eff_requested,
        dynamic_width=dynamic_width,
        node_ids=resolved_node_ids,
        statuses=statuses,
        results=results,
        errors=errors,
        backpressure_signals=signals,
        duration_ms=duration_ms,
        started_at_utc=started_at_utc,
        finished_at_utc=finished_at_utc,
    )

    if receipt_path is not None:
        atomic_write_json(receipt_path, receipt.to_dict())

    return receipt
