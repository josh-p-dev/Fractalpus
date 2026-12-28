"""RSI Compounding Cockpit package exports."""

from __future__ import annotations

from typing import Any

from .compounding_index import (
    DEFAULT_THRESHOLDS,
    RegressionAlarmV1,
    WaveDeltaReceiptV1,
    append_wave_delta_jsonl,
    compute_wave_delta,
    detect_regressions,
    load_wave_deltas_jsonl,
    sign_receipt,
    verify_receipt,
)
from .delta_auditor import (
    MetricReading,
    WaveTelemetrySnapshot,
    collect_live_snapshot,
    collect_wave_history,
)

_LAZY_RENDERER_EXPORTS: frozenset[str] = frozenset(
    {
        "render_cockpit_html",
        "render_cockpit_markdown",
        "write_cockpit_reports",
        "run_live_cockpit",
    }
)

__all__ = [
    "DEFAULT_THRESHOLDS",
    "MetricReading",
    "RegressionAlarmV1",
    "WaveDeltaReceiptV1",
    "WaveTelemetrySnapshot",
    "append_wave_delta_jsonl",
    "collect_live_snapshot",
    "collect_wave_history",
    "compute_wave_delta",
    "detect_regressions",
    "load_wave_deltas_jsonl",
    "render_cockpit_html",
    "render_cockpit_markdown",
    "run_live_cockpit",
    "sign_receipt",
    "verify_receipt",
    "write_cockpit_reports",
]


def __getattr__(name: str) -> Any:
    if name in _LAZY_RENDERER_EXPORTS:
        from . import report_renderer

        return getattr(report_renderer, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
