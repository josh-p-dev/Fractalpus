"""Multi-Window Fleet SLO Burn-Rate Engine.

Pure Python 3.10+ stdlib telemetry cell that evaluates multi-window (1h and 6h)
error-budget burn rates across Fractalpus fleet SLIs in a single O(N) pass.

Honesty Ladder invariants:
- No samples in either window reports ``severity == "NO_DATA"`` with ``None``
  rates and remaining budget rather than faking green health.
- Threshold comparisons run on unrounded burn rates with strict ``>`` so exact
  boundary values (14.4, 6.0) do not falsely escalate.
- Zero division is guarded safely when ``slo_target >= 1.0``.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.telemetry_cells.fleet_regression_detector import (
    FleetRegressionReportV1,
    TelemetrySampleV1,
    detect_fleet_regressions,
)

__all__ = [
    "DEFAULT_SLO_TARGETS",
    "FAST_BURN_THRESHOLD",
    "FLEET_SLIS",
    "SLOW_BURN_THRESHOLD",
    "FleetBurnRateReportV1",
    "SliBurnAlertV1",
    "WorkspaceSliRecordV1",
    "evaluate_fleet_burn_rates",
]

FLEET_SLIS: tuple[str, ...] = (
    "ci_first_pass",
    "release_health",
    "auto_upgrade_convergence",
    "autopilot_liveness",
)

FAST_BURN_THRESHOLD: float = 14.4
SLOW_BURN_THRESHOLD: float = 6.0

DEFAULT_SLO_TARGETS: dict[str, float] = {
    "ci_first_pass": 0.99,
    "release_health": 0.995,
    "auto_upgrade_convergence": 0.99,
    "autopilot_liveness": 0.999,
}

_SEVERITY_RANK: dict[str, int] = {
    "NO_DATA": 0,
    "HEALTHY": 1,
    "WARNING": 2,
    "CRITICAL": 3,
}

_KNOWN_SLIS: frozenset[str] = frozenset(FLEET_SLIS)


@dataclass(slots=True)
class WorkspaceSliRecordV1:
    """Single workspace SLI observation for a rolling window."""

    workspace: str
    sli: str
    window: str
    total: int = 1
    bad: int = 0
    good: int | None = None

    def __post_init__(self) -> None:
        self.total = max(self.total, 0)
        self.bad = max(self.bad, 0)
        if self.good is not None and self.bad == 0:
            self.bad = max(0, self.total - self.good)
        self.bad = min(self.bad, self.total)


@dataclass
class SliBurnAlertV1:
    """Evaluated multi-window burn-rate result for a single fleet SLI."""

    sli: str
    severity: str
    slo_target: float
    error_budget: float
    burn_rate_1h: float | None
    burn_rate_6h: float | None
    error_rate_1h: float | None
    error_rate_6h: float | None
    sample_count_1h: int
    sample_count_6h: int
    error_budget_remaining_1h: float | None
    error_budget_remaining_6h: float | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize alert into a plain JSON-compatible dictionary."""
        return {
            "sli": self.sli,
            "severity": self.severity,
            "slo_target": self.slo_target,
            "error_budget": self.error_budget,
            "burn_rate_1h": self.burn_rate_1h,
            "burn_rate_6h": self.burn_rate_6h,
            "error_rate_1h": self.error_rate_1h,
            "error_rate_6h": self.error_rate_6h,
            "sample_count_1h": self.sample_count_1h,
            "sample_count_6h": self.sample_count_6h,
            "error_budget_remaining_1h": self.error_budget_remaining_1h,
            "error_budget_remaining_6h": self.error_budget_remaining_6h,
            "reason": self.reason,
        }


@dataclass
class FleetBurnRateReportV1:
    """Aggregated multi-window SLO burn-rate report across fleet SLIs."""

    schema_version: str = "FleetBurnRateReportV1"
    overall_severity: str = "NO_DATA"
    workspace_count: int = 0
    record_count: int = 0
    elapsed_ms: float = 0.0
    alerts: list[SliBurnAlertV1] = field(default_factory=list)
    regression_report: FleetRegressionReportV1 | None = None
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Serialize report into a plain JSON-compatible dictionary."""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "overall_severity": self.overall_severity,
            "workspace_count": self.workspace_count,
            "record_count": self.record_count,
            "elapsed_ms": self.elapsed_ms,
            "alerts": [alert.to_dict() for alert in self.alerts],
            "timestamp_utc": self.timestamp_utc,
        }
        if self.regression_report is not None:
            payload["regression_report"] = self.regression_report.to_dict()
        return payload

    def render_markdown(self) -> str:
        """Render the fleet burn-rate report as concise Markdown."""
        lines: list[str] = [
            "## Fleet SLO Burn Rate",
            "",
            f"- **Overall Severity**: {self.overall_severity}",
            f"- **Workspaces**: {self.workspace_count}",
            f"- **Records Evaluated**: {self.record_count}",
            f"- **Elapsed**: {self.elapsed_ms:.3f} ms",
        ]
        if self.alerts:
            lines.extend(["", "| SLI | Severity | Target | Burn 1h | Burn 6h | Budget Rem 1h | Budget Rem 6h | Samples (1h/6h) |", "| --- | --- | --- | --- | --- | --- | --- | --- |"])
            for alert in self.alerts:
                b1 = f"{alert.burn_rate_1h:.2f}x" if alert.burn_rate_1h is not None else "n/a"
                b6 = f"{alert.burn_rate_6h:.2f}x" if alert.burn_rate_6h is not None else "n/a"
                r1 = (
                    f"{alert.error_budget_remaining_1h * 100.0:.1f}%"
                    if alert.error_budget_remaining_1h is not None
                    else "n/a"
                )
                r6 = (
                    f"{alert.error_budget_remaining_6h * 100.0:.1f}%"
                    if alert.error_budget_remaining_6h is not None
                    else "n/a"
                )
                lines.append(
                    f"| `{alert.sli}` | {alert.severity} | {alert.slo_target * 100.0:.2f}% "
                    f"| {b1} | {b6} | {r1} | {r6} "
                    f"| {alert.sample_count_1h}/{alert.sample_count_6h} |"
                )
        if self.regression_report is not None:
            lines.extend(["", self.regression_report.render_markdown()])
        return "\n".join(lines)


def _classify_alert(
    raw_burn_1h: float | None,
    raw_burn_6h: float | None,
    err_1h: float | None,
    err_6h: float | None,
    error_budget: float,
    fast_threshold: float,
    slow_threshold: float,
) -> tuple[str, str]:
    """Return ``(severity, reason)`` using unrounded rates and strict ``>``."""
    if err_1h is None and err_6h is None:
        return "NO_DATA", "No samples observed in 1h or 6h windows."

    if error_budget <= 0.0:
        has_error = (err_1h is not None and err_1h > 0.0) or (err_6h is not None and err_6h > 0.0)
        if has_error:
            return "CRITICAL", "Zero error budget configured and errors were observed."
        return "HEALTHY", "Zero error budget configured with zero observed errors."

    if raw_burn_1h is not None and raw_burn_6h is not None:
        if raw_burn_1h > fast_threshold and raw_burn_6h > fast_threshold:
            return (
                "CRITICAL",
                f"Both 1h ({raw_burn_1h:.2f}x) and 6h ({raw_burn_6h:.2f}x) burn exceed {fast_threshold}x.",
            )
        if raw_burn_6h > slow_threshold or raw_burn_1h > fast_threshold:
            return (
                "WARNING",
                f"1h ({raw_burn_1h:.2f}x) or 6h ({raw_burn_6h:.2f}x) burn exceeds warning threshold.",
            )
        return "HEALTHY", "1h and 6h burn rates are within SLO thresholds."

    if raw_burn_1h is not None:
        if raw_burn_1h > fast_threshold:
            return "CRITICAL", f"1h burn ({raw_burn_1h:.2f}x) exceeds {fast_threshold}x."
        if raw_burn_1h > slow_threshold:
            return "WARNING", f"1h burn ({raw_burn_1h:.2f}x) exceeds {slow_threshold}x."
        return "HEALTHY", "1h burn rate is within SLO thresholds."

    # Only 6h window is present.
    assert raw_burn_6h is not None
    if raw_burn_6h > fast_threshold:
        return "CRITICAL", f"6h burn ({raw_burn_6h:.2f}x) exceeds {fast_threshold}x."
    if raw_burn_6h > slow_threshold:
        return "WARNING", f"6h burn ({raw_burn_6h:.2f}x) exceeds {slow_threshold}x."
    return "HEALTHY", "6h burn rate is within SLO thresholds."


def evaluate_fleet_burn_rates(
    records: Iterable[WorkspaceSliRecordV1 | Mapping[str, Any]],
    *,
    slo_targets: Mapping[str, float] | None = None,
    fast_burn_threshold: float = FAST_BURN_THRESHOLD,
    slow_burn_threshold: float = SLOW_BURN_THRESHOLD,
    regression_samples: Iterable[TelemetrySampleV1 | Mapping[str, Any]] | None = None,
) -> FleetBurnRateReportV1:
    """Evaluate multi-window SLO burn rates across fleet records in O(N) time."""
    t0 = time.perf_counter()

    tot_1h: dict[str, int] = {s: 0 for s in FLEET_SLIS}
    bad_1h: dict[str, int] = {s: 0 for s in FLEET_SLIS}
    tot_6h: dict[str, int] = {s: 0 for s in FLEET_SLIS}
    bad_6h: dict[str, int] = {s: 0 for s in FLEET_SLIS}
    workspaces: set[str] = set()
    record_count = 0
    known_slis = _KNOWN_SLIS

    for rec in records:
        if type(rec) is dict:
            sli = rec.get("sli")
            if sli not in known_slis:
                continue
            window = rec.get("window")
            if window != "1h" and window != "6h":
                continue
            ws = rec.get("workspace")
            if ws:
                workspaces.add(ws)
            total = max(rec.get("total", 1), 0)
            bad = rec.get("bad", 0)
            if not bad and "good" in rec:
                good = rec["good"]
                if good is not None:
                    bad = total - good
            if bad < 0:
                bad = 0
            elif bad > total:
                bad = total
        elif isinstance(rec, Mapping):
            sli = rec.get("sli")
            if sli not in known_slis:
                continue
            window = rec.get("window")
            if window != "1h" and window != "6h":
                continue
            ws = rec.get("workspace")
            if ws:
                workspaces.add(str(ws))
            total = max(int(rec.get("total", 1)), 0)
            bad = int(rec.get("bad", 0))
            if not bad and "good" in rec:
                good = rec["good"]
                if good is not None:
                    bad = total - int(good)
            if bad < 0:
                bad = 0
            elif bad > total:
                bad = total
        else:
            sli = getattr(rec, "sli", None)
            if sli not in known_slis:
                continue
            window = getattr(rec, "window", None)
            if window != "1h" and window != "6h":
                continue
            ws = getattr(rec, "workspace", None)
            if ws:
                workspaces.add(ws)
            total = max(getattr(rec, "total", 1), 0)
            bad = getattr(rec, "bad", 0)
            if not bad:
                good = getattr(rec, "good", None)
                if good is not None:
                    bad = total - good
            if bad < 0:
                bad = 0
            elif bad > total:
                bad = total

        record_count += 1
        if window == "1h":
            tot_1h[sli] += total
            bad_1h[sli] += bad
        else:
            tot_6h[sli] += total
            bad_6h[sli] += bad

    targets: dict[str, float] = dict(DEFAULT_SLO_TARGETS)
    if slo_targets is not None:
        for key, value in slo_targets.items():
            if key in known_slis:
                targets[key] = float(value)

    alerts: list[SliBurnAlertV1] = []
    overall_severity = "NO_DATA"
    overall_rank = 0

    for sli in FLEET_SLIS:
        target = targets[sli]
        error_budget = 1.0 - target
        n1 = tot_1h[sli]
        n6 = tot_6h[sli]
        b1 = bad_1h[sli]
        b6 = bad_6h[sli]

        err_1h = (b1 / n1) if n1 > 0 else None
        err_6h = (b6 / n6) if n6 > 0 else None

        if error_budget > 0.0:
            raw_burn_1h = (err_1h / error_budget) if err_1h is not None else None
            raw_burn_6h = (err_6h / error_budget) if err_6h is not None else None
            rem_1h = max(0.0, 1.0 - raw_burn_1h) if raw_burn_1h is not None else None
            rem_6h = max(0.0, 1.0 - raw_burn_6h) if raw_burn_6h is not None else None
        else:
            raw_burn_1h = None
            raw_burn_6h = None
            rem_1h = (0.0 if err_1h > 0.0 else 1.0) if err_1h is not None else None
            rem_6h = (0.0 if err_6h > 0.0 else 1.0) if err_6h is not None else None

        severity, reason = _classify_alert(
            raw_burn_1h,
            raw_burn_6h,
            err_1h,
            err_6h,
            error_budget,
            fast_burn_threshold,
            slow_burn_threshold,
        )

        rank = _SEVERITY_RANK[severity]
        if rank > overall_rank:
            overall_rank = rank
            overall_severity = severity

        alerts.append(
            SliBurnAlertV1(
                sli=sli,
                severity=severity,
                slo_target=target,
                error_budget=round(error_budget, 6),
                burn_rate_1h=round(raw_burn_1h, 4) if raw_burn_1h is not None else None,
                burn_rate_6h=round(raw_burn_6h, 4) if raw_burn_6h is not None else None,
                error_rate_1h=round(err_1h, 6) if err_1h is not None else None,
                error_rate_6h=round(err_6h, 6) if err_6h is not None else None,
                sample_count_1h=n1,
                sample_count_6h=n6,
                error_budget_remaining_1h=round(rem_1h, 4) if rem_1h is not None else None,
                error_budget_remaining_6h=round(rem_6h, 4) if rem_6h is not None else None,
                reason=reason,
            )
        )

    regression_report = (
        detect_fleet_regressions(regression_samples)
        if regression_samples is not None
        else None
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return FleetBurnRateReportV1(
        overall_severity=overall_severity,
        workspace_count=len(workspaces),
        record_count=record_count,
        elapsed_ms=elapsed_ms,
        alerts=alerts,
        regression_report=regression_report,
    )
