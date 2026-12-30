"""Append-only compounding telemetry ledger for Ghost Hands world-state scaling."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from itertools import pairwise
from pathlib import Path
from typing import Any

SCHEMA_VERSION: str = "1.0"
VALID_VERIFICATION_TIERS: tuple[str, ...] = ("unit_verified", "live_verified")
PERCEPTION_MODE: str = "read_only_perception"


def _utc_now_iso() -> str:
    """Return the current UTC timestamp formatted as ISO-8601."""
    return datetime.now(timezone.utc).isoformat()


def _order_records(
    records: Sequence[CompoundingWindowRecord],
) -> list[CompoundingWindowRecord]:
    """Order window records deterministically for slope and regression analysis."""
    return sorted(
        records,
        key=lambda r: (r.concurrent_seats, r.timestamp_utc, r.window_id),
    )


def default_ledger_path() -> Path:
    """Return the default relative path for the compounding ledger JSONL file."""
    return Path(".ops/world_state_compounding_ledger.jsonl")


def compute_ols_slope(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Compute the ordinary least squares (OLS) slope of ``ys`` with respect to ``xs``.

    Returns ``0.0`` when fewer than two points are provided or when ``xs`` has zero variance.
    """
    if len(xs) != len(ys):
        raise ValueError("xs and ys must have the same length")
    n = len(xs)
    if n < 2:
        return 0.0

    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    numerator = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if denominator == 0.0:
        return 0.0
    return numerator / denominator


@dataclass(frozen=True)
class CompoundingWindowRecord:
    """Single telemetry window record for unbounded concurrent-seat compounding."""

    window_id: str
    concurrent_seats: int
    cache_hit_rate: float
    dirty_tile_freshness_ms: float
    visual_grounding_accuracy: float
    cost_per_action_usd: float
    throughput_actions_per_sec: float
    timestamp_utc: str = ""
    verification_tier: str = "unit_verified"
    mode: str = PERCEPTION_MODE
    schema_version: str = SCHEMA_VERSION
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.window_id, str) or not self.window_id.strip():
            raise ValueError("window_id must be a non-empty string")
        if (
            isinstance(self.concurrent_seats, bool)
            or not isinstance(self.concurrent_seats, int)
            or self.concurrent_seats < 1
        ):
            raise ValueError("concurrent_seats must be an integer >= 1")
        if not (0.0 <= self.cache_hit_rate <= 1.0):
            raise ValueError("cache_hit_rate must be in [0.0, 1.0]")
        if self.dirty_tile_freshness_ms < 0.0:
            raise ValueError("dirty_tile_freshness_ms must be >= 0.0")
        if not (0.0 <= self.visual_grounding_accuracy <= 1.0):
            raise ValueError("visual_grounding_accuracy must be in [0.0, 1.0]")
        if self.cost_per_action_usd < 0.0:
            raise ValueError("cost_per_action_usd must be >= 0.0")
        if self.throughput_actions_per_sec < 0.0:
            raise ValueError("throughput_actions_per_sec must be >= 0.0")
        if self.verification_tier not in VALID_VERIFICATION_TIERS:
            raise ValueError(
                f"verification_tier must be one of {VALID_VERIFICATION_TIERS}, "
                f"got {self.verification_tier!r}"
            )
        if self.mode != PERCEPTION_MODE:
            raise ValueError(
                f"mode must be {PERCEPTION_MODE!r}, got {self.mode!r}"
            )
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata must be a dict")
        if not self.timestamp_utc:
            object.__setattr__(self, "timestamp_utc", _utc_now_iso())

    def to_dict(self) -> dict[str, Any]:
        """Serialize the record to a JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CompoundingWindowRecord:
        """Deserialize and validate a record from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("record payload must be a JSON object")
        return cls(
            window_id=data["window_id"],
            concurrent_seats=int(data["concurrent_seats"]),
            cache_hit_rate=float(data["cache_hit_rate"]),
            dirty_tile_freshness_ms=float(data["dirty_tile_freshness_ms"]),
            visual_grounding_accuracy=float(data["visual_grounding_accuracy"]),
            cost_per_action_usd=float(data["cost_per_action_usd"]),
            throughput_actions_per_sec=float(data["throughput_actions_per_sec"]),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            verification_tier=str(data.get("verification_tier", "unit_verified")),
            mode=str(data.get("mode", PERCEPTION_MODE)),
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(frozen=True)
class SlopeMetrics:
    """OLS slope metrics computed across ordered concurrent-seat windows."""

    throughput_slope_per_seat: float
    cache_hit_rate_slope_per_seat: float
    cost_per_action_slope_per_seat: float
    freshness_ms_slope_per_seat: float
    visual_grounding_accuracy_slope_per_seat: float
    is_monotonically_compounding: bool
    window_count: int
    min_seats: int
    max_seats: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize slope metrics to a dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class RegressionTolerances:
    """Thresholds governing consecutive-window regression alerts."""

    throughput_drop_ratio: float = 0.05
    freshness_increase_ms: float = 5.0
    accuracy_drop: float = 0.02
    cache_hit_rate_drop: float = 0.02
    cost_increase_ratio: float = 0.05

    def to_dict(self) -> dict[str, Any]:
        """Serialize regression tolerances to a dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class RegressionAlert:
    """Alert emitted when a metric regresses beyond tolerance between consecutive windows."""

    metric: str
    previous_window_id: str
    current_window_id: str
    previous_seats: int
    current_seats: int
    previous_value: float
    current_value: float
    delta: float
    threshold: float
    severity: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the regression alert to a dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class RecoveryStats:
    """Counters summarizing crash/corruption recovery during JSONL reads."""

    valid_records: int = 0
    corrupted_lines_skipped: int = 0
    nul_corrupted_lines: int = 0
    truncated_lines: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize recovery statistics to a dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class CompoundingReport:
    """Aggregated compounding telemetry report for a ledger."""

    ledger_path: str
    record_count: int
    verification_tiers: dict[str, int]
    mode: str
    slopes: SlopeMetrics
    regressions: list[RegressionAlert]
    has_regressions: bool
    recovery: RecoveryStats

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full report to a JSON-compatible dictionary."""
        return {
            "ledger_path": self.ledger_path,
            "record_count": self.record_count,
            "verification_tiers": dict(self.verification_tiers),
            "mode": self.mode,
            "slopes": self.slopes.to_dict(),
            "regressions": [r.to_dict() for r in self.regressions],
            "has_regressions": self.has_regressions,
            "recovery": self.recovery.to_dict(),
        }


class WorldStateCompoundingLedger:
    """Crash-safe append-only JSONL ledger for world-state compounding telemetry."""

    def __init__(self, ledger_path: str | Path | None = None) -> None:
        self.ledger_path = Path(ledger_path) if ledger_path is not None else default_ledger_path()

    def append(self, record: CompoundingWindowRecord) -> CompoundingWindowRecord:
        """Append a single validated record with flush + fsync durability."""
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":"))
        with self.ledger_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{payload}\n")
            handle.flush()
            os.fsync(handle.fileno())
        return record

    def read_records(self) -> tuple[list[CompoundingWindowRecord], RecoveryStats]:
        """Read all valid records in binary mode, skipping NUL-corrupted or truncated lines."""
        if not self.ledger_path.exists():
            return [], RecoveryStats()

        records: list[CompoundingWindowRecord] = []
        corrupted_lines_skipped = 0
        nul_corrupted_lines = 0
        truncated_lines = 0

        with self.ledger_path.open("rb") as handle:
            for raw_line in handle:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                if b"\x00" in raw_line:
                    nul_corrupted_lines += 1
                    corrupted_lines_skipped += 1
                    continue
                try:
                    decoded = stripped.decode("utf-8")
                    payload = json.loads(decoded)
                    record = CompoundingWindowRecord.from_dict(payload)
                except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                    truncated_lines += 1
                    corrupted_lines_skipped += 1
                    continue
                records.append(record)

        stats = RecoveryStats(
            valid_records=len(records),
            corrupted_lines_skipped=corrupted_lines_skipped,
            nul_corrupted_lines=nul_corrupted_lines,
            truncated_lines=truncated_lines,
        )
        return records, stats

    def compute_slopes(
        self,
        records: Sequence[CompoundingWindowRecord] | None = None,
    ) -> SlopeMetrics:
        """Compute OLS slopes across concurrent_seats for the given or stored records."""
        if records is None:
            loaded, _ = self.read_records()
            ordered = _order_records(loaded)
        else:
            ordered = _order_records(records)

        if not ordered:
            return SlopeMetrics(
                throughput_slope_per_seat=0.0,
                cache_hit_rate_slope_per_seat=0.0,
                cost_per_action_slope_per_seat=0.0,
                freshness_ms_slope_per_seat=0.0,
                visual_grounding_accuracy_slope_per_seat=0.0,
                is_monotonically_compounding=False,
                window_count=0,
                min_seats=0,
                max_seats=0,
            )

        xs = [float(r.concurrent_seats) for r in ordered]
        throughput_slope = compute_ols_slope(xs, [r.throughput_actions_per_sec for r in ordered])
        cache_hit_slope = compute_ols_slope(xs, [r.cache_hit_rate for r in ordered])
        cost_slope = compute_ols_slope(xs, [r.cost_per_action_usd for r in ordered])
        freshness_slope = compute_ols_slope(xs, [r.dirty_tile_freshness_ms for r in ordered])
        accuracy_slope = compute_ols_slope(xs, [r.visual_grounding_accuracy for r in ordered])

        is_monotonically_compounding = (
            len(ordered) >= 2
            and throughput_slope > 0.0
            and cache_hit_slope >= 0.0
            and cost_slope <= 0.0
            and freshness_slope <= 0.0
            and accuracy_slope >= 0.0
        )

        return SlopeMetrics(
            throughput_slope_per_seat=throughput_slope,
            cache_hit_rate_slope_per_seat=cache_hit_slope,
            cost_per_action_slope_per_seat=cost_slope,
            freshness_ms_slope_per_seat=freshness_slope,
            visual_grounding_accuracy_slope_per_seat=accuracy_slope,
            is_monotonically_compounding=is_monotonically_compounding,
            window_count=len(ordered),
            min_seats=ordered[0].concurrent_seats,
            max_seats=ordered[-1].concurrent_seats,
        )

    def detect_regressions(
        self,
        records: Sequence[CompoundingWindowRecord] | None = None,
        tolerances: RegressionTolerances | None = None,
    ) -> list[RegressionAlert]:
        """Compare consecutive ordered windows and return alerts for regressions beyond tolerance."""
        if records is None:
            loaded, _ = self.read_records()
            ordered = _order_records(loaded)
        else:
            ordered = _order_records(records)

        tol = tolerances if tolerances is not None else RegressionTolerances()
        alerts: list[RegressionAlert] = []

        for prev, curr in pairwise(ordered):
            # Throughput drop check (ratio)
            if prev.throughput_actions_per_sec > 0.0:
                drop_ratio = (
                    prev.throughput_actions_per_sec - curr.throughput_actions_per_sec
                ) / prev.throughput_actions_per_sec
                if drop_ratio > tol.throughput_drop_ratio:
                    alerts.append(
                        RegressionAlert(
                            metric="throughput_actions_per_sec",
                            previous_window_id=prev.window_id,
                            current_window_id=curr.window_id,
                            previous_seats=prev.concurrent_seats,
                            current_seats=curr.concurrent_seats,
                            previous_value=prev.throughput_actions_per_sec,
                            current_value=curr.throughput_actions_per_sec,
                            delta=curr.throughput_actions_per_sec - prev.throughput_actions_per_sec,
                            threshold=tol.throughput_drop_ratio,
                            severity="warning",
                            message=(
                                f"throughput_actions_per_sec dropped by {drop_ratio:.4f} "
                                f"(> {tol.throughput_drop_ratio:.4f}) from "
                                f"{prev.window_id} ({prev.concurrent_seats} seats) to "
                                f"{curr.window_id} ({curr.concurrent_seats} seats)"
                            ),
                        )
                    )

            # Dirty tile freshness increase check (ms)
            freshness_delta = curr.dirty_tile_freshness_ms - prev.dirty_tile_freshness_ms
            if freshness_delta > tol.freshness_increase_ms:
                alerts.append(
                    RegressionAlert(
                        metric="dirty_tile_freshness_ms",
                        previous_window_id=prev.window_id,
                        current_window_id=curr.window_id,
                        previous_seats=prev.concurrent_seats,
                        current_seats=curr.concurrent_seats,
                        previous_value=prev.dirty_tile_freshness_ms,
                        current_value=curr.dirty_tile_freshness_ms,
                        delta=freshness_delta,
                        threshold=tol.freshness_increase_ms,
                        severity="warning",
                        message=(
                            f"dirty_tile_freshness_ms increased by {freshness_delta:.4f} ms "
                            f"(> {tol.freshness_increase_ms:.4f} ms) from "
                            f"{prev.window_id} ({prev.concurrent_seats} seats) to "
                            f"{curr.window_id} ({curr.concurrent_seats} seats)"
                        ),
                    )
                )

            # Visual grounding accuracy drop check (absolute)
            accuracy_drop = prev.visual_grounding_accuracy - curr.visual_grounding_accuracy
            if accuracy_drop > tol.accuracy_drop:
                alerts.append(
                    RegressionAlert(
                        metric="visual_grounding_accuracy",
                        previous_window_id=prev.window_id,
                        current_window_id=curr.window_id,
                        previous_seats=prev.concurrent_seats,
                        current_seats=curr.concurrent_seats,
                        previous_value=prev.visual_grounding_accuracy,
                        current_value=curr.visual_grounding_accuracy,
                        delta=curr.visual_grounding_accuracy - prev.visual_grounding_accuracy,
                        threshold=tol.accuracy_drop,
                        severity="warning",
                        message=(
                            f"visual_grounding_accuracy dropped by {accuracy_drop:.4f} "
                            f"(> {tol.accuracy_drop:.4f}) from "
                            f"{prev.window_id} ({prev.concurrent_seats} seats) to "
                            f"{curr.window_id} ({curr.concurrent_seats} seats)"
                        ),
                    )
                )

            # Cache hit rate drop check (absolute)
            cache_drop = prev.cache_hit_rate - curr.cache_hit_rate
            if cache_drop > tol.cache_hit_rate_drop:
                alerts.append(
                    RegressionAlert(
                        metric="cache_hit_rate",
                        previous_window_id=prev.window_id,
                        current_window_id=curr.window_id,
                        previous_seats=prev.concurrent_seats,
                        current_seats=curr.concurrent_seats,
                        previous_value=prev.cache_hit_rate,
                        current_value=curr.cache_hit_rate,
                        delta=curr.cache_hit_rate - prev.cache_hit_rate,
                        threshold=tol.cache_hit_rate_drop,
                        severity="warning",
                        message=(
                            f"cache_hit_rate dropped by {cache_drop:.4f} "
                            f"(> {tol.cache_hit_rate_drop:.4f}) from "
                            f"{prev.window_id} ({prev.concurrent_seats} seats) to "
                            f"{curr.window_id} ({curr.concurrent_seats} seats)"
                        ),
                    )
                )

            # Cost per action spike check (ratio)
            if prev.cost_per_action_usd > 0.0:
                cost_increase_ratio = (
                    curr.cost_per_action_usd - prev.cost_per_action_usd
                ) / prev.cost_per_action_usd
                if cost_increase_ratio > tol.cost_increase_ratio:
                    alerts.append(
                        RegressionAlert(
                            metric="cost_per_action_usd",
                            previous_window_id=prev.window_id,
                            current_window_id=curr.window_id,
                            previous_seats=prev.concurrent_seats,
                            current_seats=curr.concurrent_seats,
                            previous_value=prev.cost_per_action_usd,
                            current_value=curr.cost_per_action_usd,
                            delta=curr.cost_per_action_usd - prev.cost_per_action_usd,
                            threshold=tol.cost_increase_ratio,
                            severity="warning",
                            message=(
                                f"cost_per_action_usd increased by {cost_increase_ratio:.4f} "
                                f"(> {tol.cost_increase_ratio:.4f}) from "
                                f"{prev.window_id} ({prev.concurrent_seats} seats) to "
                                f"{curr.window_id} ({curr.concurrent_seats} seats)"
                            ),
                        )
                    )

        return alerts

    def build_report(
        self,
        tolerances: RegressionTolerances | None = None,
    ) -> CompoundingReport:
        """Build a full compounding telemetry report from the ledger file."""
        records, recovery = self.read_records()
        tier_counts: dict[str, int] = {}
        for record in records:
            tier_counts[record.verification_tier] = (
                tier_counts.get(record.verification_tier, 0) + 1
            )

        slopes = self.compute_slopes(records)
        regressions = self.detect_regressions(records, tolerances=tolerances)
        return CompoundingReport(
            ledger_path=str(self.ledger_path),
            record_count=len(records),
            verification_tiers=tier_counts,
            mode=PERCEPTION_MODE,
            slopes=slopes,
            regressions=regressions,
            has_regressions=bool(regressions),
            recovery=recovery,
        )


__all__ = [
    "PERCEPTION_MODE",
    "SCHEMA_VERSION",
    "VALID_VERIFICATION_TIERS",
    "CompoundingReport",
    "CompoundingWindowRecord",
    "RecoveryStats",
    "RegressionAlert",
    "RegressionTolerances",
    "SlopeMetrics",
    "WorldStateCompoundingLedger",
    "compute_ols_slope",
    "default_ledger_path",
]
