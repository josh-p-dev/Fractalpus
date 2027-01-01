"""Cross-Repo Autonomous Fleet SLA & Error-Budget Burn Aggregator.

Pure Python 3.10+ stdlib module (plus internal ``fractalpus.fs_atomic`` and
``fractalpus.humanizer.mission_control_narrator``) that aggregates per-repo
latency percentiles, CI first-pass rates, degraded organs, and zero-tick stalls
into a Bucket-A redacted fleet SLA report and error-budget burn view.

Honesty Ladder invariants:
- Never averages P99 latencies across repos: ``fleet_p99_ms`` is always the
  true worst-case ``max`` across reported repo P99s so a single degraded repo
  is never masked.
- Empty or missing repo data reports ``fleet_status == "NO_DATA"`` with
  ``error_budget_remaining = None`` rather than faking green health.
- Zero ETA strings anywhere in summaries, dict keys, Markdown, or JSON exports.
- Strict Bucket-A redaction (secrets, local host paths, UUIDs, usernames).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text
from fractalpus.humanizer.mission_control_narrator import redact_mission_text
from fractalpus.telemetry_cells.slo_burn_rate_engine import (
    FleetBurnRateReportV1,
    evaluate_fleet_burn_rates,
)

__all__ = [
    "FleetSlaReportV1",
    "RepoSlaSnapshotV1",
    "aggregate_fleet_sla",
    "export_fleet_sla_report",
]

_REDACTION_KEYS = ("secrets", "paths", "uuids", "usernames")

# Error-budget burn weights (strictly transparent, additive, clamped to [0.0, 1.0]).
_DEGRADED_ORGAN_BURN = 0.15
_ZERO_TICK_STALL_BURN = 0.25
_P99_BREACH_BASE_BURN = 0.20
_P99_BREACH_EXCESS_WEIGHT = 0.25


def _merge_redactions(target: dict[str, int], delta: Mapping[str, int]) -> None:
    for key in _REDACTION_KEYS:
        target[key] = target.get(key, 0) + int(delta.get(key, 0))


def _sanitize_text(
    value: Any,
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> str:
    cleaned, counts = redact_mission_text(value, known_usernames=known_usernames)
    _merge_redactions(redaction_counts, counts)
    return cleaned


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if math.isfinite(num):
            return num
    return None


def _optional_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _percentile(samples: Sequence[float], pct: float) -> float | None:
    """Compute linear-interpolated percentile (0..100) over finite samples."""
    clean = sorted(float(s) for s in samples if math.isfinite(float(s)) and float(s) >= 0.0)
    if not clean:
        return None
    if len(clean) == 1:
        return round(clean[0], 3)
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(clean) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(clean[low], 3)
    frac = rank - low
    return round(clean[low] + (clean[high] - clean[low]) * frac, 3)


@dataclass
class RepoSlaSnapshotV1:
    """Per-repository SLA snapshot input for cross-repo fleet aggregation."""

    repo: str
    p50_ms: float | None = None
    p99_ms: float | None = None
    sample_count: int = 0
    latency_samples_ms: tuple[float, ...] = ()
    ci_first_pass_rate: float | None = None
    ci_first_pass_green: int | None = None
    ci_total_runs: int | None = None
    degraded_organ_count: int = 0
    zero_tick_stall_count: int = 0
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize snapshot into a plain JSON-compatible dictionary."""
        data: dict[str, Any] = {
            "repo": self.repo,
            "p50_ms": self.p50_ms,
            "p99_ms": self.p99_ms,
            "sample_count": self.sample_count,
            "ci_first_pass_rate": self.ci_first_pass_rate,
            "ci_first_pass_green": self.ci_first_pass_green,
            "ci_total_runs": self.ci_total_runs,
            "degraded_organ_count": self.degraded_organ_count,
            "zero_tick_stall_count": self.zero_tick_stall_count,
        }
        if self.notes:
            data["notes"] = self.notes
        return data


@dataclass
class FleetSlaReportV1:
    """Aggregated cross-repo fleet SLA and error-budget burn report."""

    title: str
    fleet_status: str
    repo_count: int = 0
    p99_budget_ms: float = 500.0
    ci_target_rate: float = 0.90
    fleet_p50_ms: float | None = None
    fleet_p99_ms: float | None = None
    pooled_p50_ms: float | None = None
    pooled_p99_ms: float | None = None
    ci_first_pass_rate: float | None = None
    degraded_organ_count: int = 0
    zero_tick_stall_count: int = 0
    breaching_repos: list[str] = field(default_factory=list)
    error_budget_remaining: float | None = None
    error_budget_burn_breakdown: dict[str, float] = field(default_factory=dict)
    repos: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    redaction_counts: dict[str, int] = field(default_factory=dict)
    slo_burn_report: dict[str, Any] | None = None
    schema_version: str = "FleetSlaReportV1"
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Serialize the fleet SLA report into a plain JSON-compatible dict."""
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "title": self.title,
            "fleet_status": self.fleet_status,
            "repo_count": self.repo_count,
            "p99_budget_ms": self.p99_budget_ms,
            "ci_target_rate": self.ci_target_rate,
            "fleet_p50_ms": self.fleet_p50_ms,
            "fleet_p99_ms": self.fleet_p99_ms,
            "pooled_p50_ms": self.pooled_p50_ms,
            "pooled_p99_ms": self.pooled_p99_ms,
            "ci_first_pass_rate": self.ci_first_pass_rate,
            "degraded_organ_count": self.degraded_organ_count,
            "zero_tick_stall_count": self.zero_tick_stall_count,
            "breaching_repos": list(self.breaching_repos),
            "error_budget_remaining": self.error_budget_remaining,
            "error_budget_burn_breakdown": dict(self.error_budget_burn_breakdown),
            "repos": [dict(item) for item in self.repos],
            "summary": self.summary,
            "redaction_counts": dict(self.redaction_counts),
            "timestamp_utc": self.timestamp_utc,
        }
        if self.slo_burn_report is not None:
            data["slo_burn_report"] = self.slo_burn_report
        return data

    def render_markdown(self) -> str:
        """Render the fleet SLA report as plain-English Markdown."""
        lines: list[str] = [
            f"# {self.title}",
            "",
            f"- **Fleet Status**: {self.fleet_status}",
            f"- **Repositories Reported**: {self.repo_count}",
        ]
        if self.fleet_p99_ms is not None:
            lines.append(
                f"- **Worst-Case P99 Latency**: {self.fleet_p99_ms:.1f} ms "
                f"(budget: {self.p99_budget_ms:.1f} ms)"
            )
        else:
            lines.append("- **Worst-Case P99 Latency**: not reported")

        if self.fleet_p50_ms is not None:
            lines.append(f"- **Fleet P50 Latency**: {self.fleet_p50_ms:.1f} ms")
        if self.pooled_p99_ms is not None:
            lines.append(f"- **Pooled Sample P99 Latency**: {self.pooled_p99_ms:.1f} ms")

        if self.ci_first_pass_rate is not None:
            lines.append(
                f"- **CI First-Pass Rate**: {self.ci_first_pass_rate * 100.0:.1f}% "
                f"(target: {self.ci_target_rate * 100.0:.1f}%)"
            )
        else:
            lines.append("- **CI First-Pass Rate**: not reported")

        lines.append(f"- **Degraded Organs**: {self.degraded_organ_count}")
        lines.append(f"- **Zero-Tick Stalls**: {self.zero_tick_stall_count}")

        if self.error_budget_remaining is not None:
            lines.append(
                f"- **Error Budget Remaining**: {self.error_budget_remaining * 100.0:.1f}%"
            )
        else:
            lines.append("- **Error Budget Remaining**: not available (no data)")

        if self.breaching_repos:
            lines.append(f"- **P99 Budget Breaches**: {', '.join(self.breaching_repos)}")

        if self.summary:
            lines.extend(["", self.summary])

        if self.repos:
            lines.extend(["", "## Repository Breakdown"])
            for item in self.repos:
                repo_name = str(item.get("repo") or "unnamed-repo")
                p50 = item.get("p50_ms")
                p99 = item.get("p99_ms")
                ci_rate = item.get("ci_first_pass_rate")
                degraded = int(item.get("degraded_organ_count") or 0)
                stalls = int(item.get("zero_tick_stall_count") or 0)
                parts: list[str] = []
                if isinstance(p50, (int, float)):
                    parts.append(f"p50={p50:.1f} ms")
                if isinstance(p99, (int, float)):
                    parts.append(f"p99={p99:.1f} ms")
                if isinstance(ci_rate, (int, float)):
                    parts.append(f"ci_first_pass={ci_rate * 100.0:.1f}%")
                if degraded:
                    parts.append(f"degraded_organs={degraded}")
                if stalls:
                    parts.append(f"zero_tick_stalls={stalls}")
                detail = ", ".join(parts) if parts else "no metrics reported"
                line = f"- **{repo_name}**: {detail}"
                notes = str(item.get("notes") or "")
                if notes:
                    line = f"{line} — {notes}"
                lines.append(line)

        if self.slo_burn_report is not None:
            lines.extend(["", "## Multi-Window SLO Burn Rate"])
            overall = self.slo_burn_report.get("overall_severity", "NO_DATA")
            ws_count = self.slo_burn_report.get("workspace_count", 0)
            lines.append(f"- **Overall Severity**: {overall}")
            lines.append(f"- **Workspaces**: {ws_count}")
            for alert in self.slo_burn_report.get("alerts") or ():
                sli = alert.get("sli", "unknown")
                sev = alert.get("severity", "NO_DATA")
                b1 = alert.get("burn_rate_1h")
                b6 = alert.get("burn_rate_6h")
                b1_str = f"{b1:.2f}x" if isinstance(b1, (int, float)) else "n/a"
                b6_str = f"{b6:.2f}x" if isinstance(b6, (int, float)) else "n/a"
                lines.append(f"- **{sli}**: {sev} (1h={b1_str}, 6h={b6_str})")

        return "\n".join(lines)


def _coerce_snapshot(
    raw: RepoSlaSnapshotV1 | Mapping[str, Any],
    redaction_counts: dict[str, int],
    *,
    known_usernames: Sequence[str] = (),
) -> RepoSlaSnapshotV1 | None:
    if isinstance(raw, RepoSlaSnapshotV1):
        repo_name = _sanitize_text(raw.repo, redaction_counts, known_usernames=known_usernames)
        notes = (
            _sanitize_text(raw.notes, redaction_counts, known_usernames=known_usernames)
            if raw.notes
            else ""
        )
        samples = tuple(
            float(s)
            for s in raw.latency_samples_ms
            if isinstance(s, (int, float))
            and not isinstance(s, bool)
            and math.isfinite(float(s))
            and float(s) >= 0.0
        )
        return RepoSlaSnapshotV1(
            repo=repo_name or "unnamed-repo",
            p50_ms=_optional_float(raw.p50_ms),
            p99_ms=_optional_float(raw.p99_ms),
            sample_count=max(0, int(raw.sample_count or 0)),
            latency_samples_ms=samples,
            ci_first_pass_rate=_optional_float(raw.ci_first_pass_rate),
            ci_first_pass_green=_optional_int(raw.ci_first_pass_green),
            ci_total_runs=_optional_int(raw.ci_total_runs),
            degraded_organ_count=max(0, int(raw.degraded_organ_count or 0)),
            zero_tick_stall_count=max(0, int(raw.zero_tick_stall_count or 0)),
            notes=notes,
        )
    if not isinstance(raw, Mapping):
        return None
    repo_name = _sanitize_text(
        raw.get("repo") or raw.get("name") or "unnamed-repo",
        redaction_counts,
        known_usernames=known_usernames,
    )
    notes_raw = raw.get("notes")
    notes = (
        _sanitize_text(notes_raw, redaction_counts, known_usernames=known_usernames)
        if notes_raw
        else ""
    )
    raw_samples = raw.get("latency_samples_ms") or ()
    samples = tuple(
        float(s)
        for s in raw_samples
        if isinstance(s, (int, float))
        and not isinstance(s, bool)
        and math.isfinite(float(s))
        and float(s) >= 0.0
    )
    sample_count = _optional_int(raw.get("sample_count"))
    return RepoSlaSnapshotV1(
        repo=repo_name or "unnamed-repo",
        p50_ms=_optional_float(raw.get("p50_ms")),
        p99_ms=_optional_float(raw.get("p99_ms")),
        sample_count=max(0, sample_count if sample_count is not None else 0),
        latency_samples_ms=samples,
        ci_first_pass_rate=_optional_float(raw.get("ci_first_pass_rate")),
        ci_first_pass_green=_optional_int(raw.get("ci_first_pass_green")),
        ci_total_runs=_optional_int(raw.get("ci_total_runs")),
        degraded_organ_count=max(0, _optional_int(raw.get("degraded_organ_count")) or 0),
        zero_tick_stall_count=max(0, _optional_int(raw.get("zero_tick_stall_count")) or 0),
        notes=notes,
    )


def aggregate_fleet_sla(
    repos: Sequence[RepoSlaSnapshotV1 | Mapping[str, Any]],
    *,
    p99_budget_ms: float = 500.0,
    ci_target_rate: float = 0.90,
    known_usernames: Sequence[str] = (),
    title: str = "Cross-Repo Fleet SLA",
    slo_records: Sequence[Any] | None = None,
    slo_targets: Mapping[str, float] | None = None,
) -> FleetSlaReportV1:
    """Aggregate per-repo SLA snapshots into a ``FleetSlaReportV1``.

    ``fleet_p99_ms`` is always the true worst-case ``max`` across reported repo
    P99s (never averaged), so a single degraded repository is never masked.
    """
    redaction_counts: dict[str, int] = {key: 0 for key in _REDACTION_KEYS}
    clean_title = _sanitize_text(title, redaction_counts, known_usernames=known_usernames)
    if not clean_title:
        clean_title = "Cross-Repo Fleet SLA"

    budget_ms = max(0.0, float(p99_budget_ms))
    target_ci = max(0.0, min(1.0, float(ci_target_rate)))

    slo_burn_report_dict: dict[str, Any] | None = None
    if slo_records is not None:
        burn_report: FleetBurnRateReportV1 = evaluate_fleet_burn_rates(
            slo_records, slo_targets=slo_targets
        )
        slo_burn_report_dict = burn_report.to_dict()

    snapshots: list[RepoSlaSnapshotV1] = []
    for raw in repos:
        snap = _coerce_snapshot(raw, redaction_counts, known_usernames=known_usernames)
        if snap is not None:
            snapshots.append(snap)

    if not snapshots:
        summary = _sanitize_text(
            "No repository SLA snapshots reported yet; fleet status is NO_DATA.",
            redaction_counts,
            known_usernames=known_usernames,
        )
        return FleetSlaReportV1(
            title=clean_title,
            fleet_status="NO_DATA",
            repo_count=0,
            p99_budget_ms=budget_ms,
            ci_target_rate=target_ci,
            error_budget_remaining=None,
            summary=summary,
            redaction_counts=redaction_counts,
            slo_burn_report=slo_burn_report_dict,
        )

    pooled_samples: list[float] = []
    repo_p99s: list[float] = []
    weighted_p50_num = 0.0
    weighted_p50_den = 0.0
    breaching_repos: list[str] = []

    ci_green_total = 0
    ci_runs_total = 0
    ci_rates: list[float] = []

    degraded_organ_count = 0
    zero_tick_stall_count = 0
    serialized_repos: list[dict[str, Any]] = []

    for snap in snapshots:
        if snap.latency_samples_ms:
            pooled_samples.extend(snap.latency_samples_ms)
            sample_p50 = _percentile(snap.latency_samples_ms, 50.0)
            sample_p99 = _percentile(snap.latency_samples_ms, 99.0)
        else:
            sample_p50 = None
            sample_p99 = None

        eff_p50 = snap.p50_ms if snap.p50_ms is not None else sample_p50
        eff_p99 = snap.p99_ms if snap.p99_ms is not None else sample_p99
        eff_samples = snap.sample_count if snap.sample_count > 0 else len(snap.latency_samples_ms)

        if eff_p99 is not None:
            repo_p99s.append(eff_p99)
            if budget_ms > 0.0 and eff_p99 > budget_ms:
                breaching_repos.append(snap.repo)

        if eff_p50 is not None:
            weight = float(eff_samples) if eff_samples > 0 else 1.0
            weighted_p50_num += eff_p50 * weight
            weighted_p50_den += weight

        eff_ci_rate: float | None = None
        if snap.ci_total_runs is not None and snap.ci_total_runs > 0 and snap.ci_first_pass_green is not None:
            green = max(0, min(snap.ci_first_pass_green, snap.ci_total_runs))
            ci_green_total += green
            ci_runs_total += snap.ci_total_runs
            eff_ci_rate = round(green / snap.ci_total_runs, 4)
        elif snap.ci_first_pass_rate is not None:
            eff_ci_rate = max(0.0, min(1.0, snap.ci_first_pass_rate))
            ci_rates.append(eff_ci_rate)

        degraded_organ_count += snap.degraded_organ_count
        zero_tick_stall_count += snap.zero_tick_stall_count

        entry = snap.to_dict()
        entry["p50_ms"] = eff_p50
        entry["p99_ms"] = eff_p99
        entry["sample_count"] = eff_samples
        entry["ci_first_pass_rate"] = eff_ci_rate
        serialized_repos.append(entry)

    pooled_p50_ms = _percentile(pooled_samples, 50.0) if pooled_samples else None
    pooled_p99_ms = _percentile(pooled_samples, 99.0) if pooled_samples else None

    if repo_p99s:
        fleet_p99_ms = round(max(repo_p99s), 3)
    else:
        fleet_p99_ms = None

    if pooled_p50_ms is not None:
        fleet_p50_ms = pooled_p50_ms
    elif weighted_p50_den > 0.0:
        fleet_p50_ms = round(weighted_p50_num / weighted_p50_den, 3)
    else:
        fleet_p50_ms = None

    if ci_runs_total > 0:
        ci_first_pass_rate: float | None = round(ci_green_total / ci_runs_total, 4)
    elif ci_rates:
        ci_first_pass_rate = round(sum(ci_rates) / len(ci_rates), 4)
    else:
        ci_first_pass_rate = None

    # Transparent error-budget burn calculation.
    p99_burn = 0.0
    if fleet_p99_ms is not None and budget_ms > 0.0 and fleet_p99_ms > budget_ms:
        excess_ratio = (fleet_p99_ms - budget_ms) / budget_ms
        p99_burn = min(1.0, _P99_BREACH_BASE_BURN + excess_ratio * _P99_BREACH_EXCESS_WEIGHT)

    ci_burn = 0.0
    if ci_first_pass_rate is not None and ci_first_pass_rate < target_ci:
        denom = target_ci if target_ci > 0.0 else 1.0
        ci_burn = min(1.0, (target_ci - ci_first_pass_rate) / denom)

    organ_burn = min(1.0, degraded_organ_count * _DEGRADED_ORGAN_BURN)
    stall_burn = min(1.0, zero_tick_stall_count * _ZERO_TICK_STALL_BURN)

    total_burn = p99_burn + ci_burn + organ_burn + stall_burn
    error_budget_remaining = round(max(0.0, min(1.0, 1.0 - total_burn)), 4)

    burn_breakdown = {
        "p99_latency_burn": round(p99_burn, 4),
        "ci_first_pass_burn": round(ci_burn, 4),
        "degraded_organ_burn": round(organ_burn, 4),
        "zero_tick_stall_burn": round(stall_burn, 4),
    }

    if error_budget_remaining <= 0.0:
        fleet_status = "BUDGET_EXHAUSTED"
    elif (
        breaching_repos
        or degraded_organ_count > 0
        or zero_tick_stall_count > 0
        or (ci_first_pass_rate is not None and ci_first_pass_rate < target_ci)
    ):
        fleet_status = "DEGRADED"
    else:
        fleet_status = "HEALTHY"

    summary_parts = [
        f"Fleet status is {fleet_status} across {len(snapshots)} repository(ies).",
    ]
    if fleet_p99_ms is not None:
        summary_parts.append(
            f"Worst-case P99 latency is {fleet_p99_ms:.1f} ms against a {budget_ms:.1f} ms budget."
        )
    if ci_first_pass_rate is not None:
        summary_parts.append(
            f"CI first-pass rate is {ci_first_pass_rate * 100.0:.1f}% "
            f"(target {target_ci * 100.0:.1f}%)."
        )
    if breaching_repos:
        summary_parts.append(f"Breaching repos: {', '.join(breaching_repos)}.")
    summary_parts.append(f"Error budget remaining: {error_budget_remaining * 100.0:.1f}%.")
    summary = _sanitize_text(
        " ".join(summary_parts),
        redaction_counts,
        known_usernames=known_usernames,
    )

    return FleetSlaReportV1(
        title=clean_title,
        fleet_status=fleet_status,
        repo_count=len(snapshots),
        p99_budget_ms=budget_ms,
        ci_target_rate=target_ci,
        fleet_p50_ms=fleet_p50_ms,
        fleet_p99_ms=fleet_p99_ms,
        pooled_p50_ms=pooled_p50_ms,
        pooled_p99_ms=pooled_p99_ms,
        ci_first_pass_rate=ci_first_pass_rate,
        degraded_organ_count=degraded_organ_count,
        zero_tick_stall_count=zero_tick_stall_count,
        breaching_repos=breaching_repos,
        error_budget_remaining=error_budget_remaining,
        error_budget_burn_breakdown=burn_breakdown,
        repos=serialized_repos,
        summary=summary,
        redaction_counts=redaction_counts,
        slo_burn_report=slo_burn_report_dict,
    )


def export_fleet_sla_report(
    report: FleetSlaReportV1,
    *,
    json_path: Path | str | None = None,
    markdown_path: Path | str | None = None,
) -> dict[str, str]:
    """Atomically export a ``FleetSlaReportV1`` to JSON and/or Markdown."""
    written: dict[str, str] = {}
    if json_path is not None:
        target = Path(json_path)
        atomic_write_json(target, report.to_dict())
        written["json"] = str(target)
    if markdown_path is not None:
        target = Path(markdown_path)
        atomic_write_text(target, report.render_markdown() + "\n")
        written["markdown"] = str(target)
    return written
