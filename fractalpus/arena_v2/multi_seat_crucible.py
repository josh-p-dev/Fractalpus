"""Multi-seat isolation and fairness crucible runner (XL-1, #7438).

Pure-Python 3.10+ stdlib implementation verifying:
- N concurrent seats (unlimited / resource-governed; zero invented caps)
- Zero cross-seat interference across focus, input, and audio dimensions
- Fairness metrics: Jain's fairness index, max/min latency skew (ratio & delta),
  starvation detection, and per-seat throughput share
- Synthetic-to-live provenance honesty (synthetic_test | dry_run | live_execution)
- Stage B (#5610) paused guard (fail-closed honest skip when live is requested
  while stage_b_paused=True)
- Canon Law 1 alignment: hybrid read / hardware write contract metadata only;
  no bypass drivers or simulated OS mutation claims.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class ProvenanceMode(str, Enum):
    """Explicit execution provenance — never conflate synthetic with live."""

    SYNTHETIC_TEST = "synthetic_test"
    DRY_RUN = "dry_run"
    LIVE_EXECUTION = "live_execution"


class IsolationDimension(str, Enum):
    """Dimensions checked for cross-seat interference."""

    FOCUS = "focus"
    INPUT = "input"
    AUDIO = "audio"


@dataclass(frozen=True)
class SeatEvent:
    """An observed event associated with an origin seat and its target seat."""

    dimension: IsolationDimension
    source_seat: str
    observed_seat: str
    latency_ms: float = 0.0
    detail: str = ""

    @property
    def is_bleed(self) -> bool:
        """True when an event emitted by source_seat bled into observed_seat."""
        return self.source_seat != self.observed_seat


@dataclass(frozen=True)
class SeatSample:
    """Aggregated telemetry sample for a single seat in a crucible run."""

    seat_id: str
    completions: int
    latencies_ms: tuple[float, ...] = ()
    events: tuple[SeatEvent, ...] = ()

    @property
    def mean_latency_ms(self) -> float:
        if not self.latencies_ms:
            return 0.0
        return sum(self.latencies_ms) / len(self.latencies_ms)


@dataclass(frozen=True)
class IsolationBleed:
    """A single detected cross-seat interference violation."""

    dimension: str
    source_seat: str
    observed_seat: str
    detail: str


@dataclass(frozen=True)
class IsolationReport:
    """Per-dimension cross-seat isolation verification result."""

    focus_clean: bool
    input_clean: bool
    audio_clean: bool
    bleeds: tuple[IsolationBleed, ...] = ()

    @property
    def all_clean(self) -> bool:
        return self.focus_clean and self.input_clean and self.audio_clean


@dataclass(frozen=True)
class FairnessReport:
    """Fairness metrics across all seats in a crucible run."""

    seat_count: int
    total_completions: int
    jains_index: float
    min_latency_ms: float
    max_latency_ms: float
    latency_skew_delta_ms: float
    latency_skew_ratio: float
    throughput_share: dict[str, float]
    starved_seats: tuple[str, ...]
    expected_share: float


@dataclass(frozen=True)
class CrucibleResult:
    """Full structured receipt returned by the multi-seat crucible."""

    status: str
    provenance: str
    stage_b_paused: bool
    canon_law_1_mode: str
    seat_count: int
    isolation: IsolationReport | None
    fairness: FairnessReport | None
    reason: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        if self.isolation is not None and payload["isolation"] is not None:
            payload["isolation"]["all_clean"] = self.isolation.all_clean
        return payload


def compute_jains_index(values: Sequence[float]) -> float:
    """Compute Jain's fairness index in [0.0, 1.0].

    Returns 1.0 for an empty sequence or when all values are 0.0 (no demand
    imbalance observed; starvation is reported separately).
    """
    n = len(values)
    if n == 0:
        return 1.0
    total = sum(values)
    denom = n * sum(v * v for v in values)
    if denom == 0.0:
        return 1.0
    return (total * total) / denom


def verify_isolation(samples: Sequence[SeatSample]) -> IsolationReport:
    """Verify zero cross-seat interference across focus, input, and audio."""
    bleeds: list[IsolationBleed] = []
    dirty_dims: set[IsolationDimension] = set()

    for sample in samples:
        for ev in sample.events:
            if ev.is_bleed:
                dirty_dims.add(ev.dimension)
                bleeds.append(
                    IsolationBleed(
                        dimension=ev.dimension.value,
                        source_seat=ev.source_seat,
                        observed_seat=ev.observed_seat,
                        detail=ev.detail,
                    )
                )

    return IsolationReport(
        focus_clean=IsolationDimension.FOCUS not in dirty_dims,
        input_clean=IsolationDimension.INPUT not in dirty_dims,
        audio_clean=IsolationDimension.AUDIO not in dirty_dims,
        bleeds=tuple(bleeds),
    )


def compute_fairness(
    samples: Sequence[SeatSample],
    *,
    starvation_threshold_fraction: float = 0.5,
) -> FairnessReport:
    """Compute Jain's index, latency skew, throughput share, and starvation."""
    seat_count = len(samples)
    if seat_count == 0:
        return FairnessReport(
            seat_count=0,
            total_completions=0,
            jains_index=1.0,
            min_latency_ms=0.0,
            max_latency_ms=0.0,
            latency_skew_delta_ms=0.0,
            latency_skew_ratio=1.0,
            throughput_share={},
            starved_seats=(),
            expected_share=0.0,
        )

    completions = [max(0, s.completions) for s in samples]
    total_completions = sum(completions)
    expected_share = 1.0 / seat_count

    if total_completions > 0:
        throughput_share = {
            s.seat_id: max(0, s.completions) / total_completions for s in samples
        }
    else:
        throughput_share = {s.seat_id: 0.0 for s in samples}

    jains_index = compute_jains_index([float(c) for c in completions])

    all_latencies = [lat for s in samples for lat in s.latencies_ms if lat >= 0.0]
    if all_latencies:
        min_lat = min(all_latencies)
        max_lat = max(all_latencies)
        delta_lat = max_lat - min_lat
        ratio_lat = (max_lat / min_lat) if min_lat > 0.0 else (float("inf") if max_lat > 0.0 else 1.0)
    else:
        min_lat = 0.0
        max_lat = 0.0
        delta_lat = 0.0
        ratio_lat = 1.0

    min_acceptable_share = expected_share * starvation_threshold_fraction
    starved = tuple(
        s.seat_id
        for s in samples
        if s.completions <= 0 or throughput_share[s.seat_id] < min_acceptable_share
    )

    return FairnessReport(
        seat_count=seat_count,
        total_completions=total_completions,
        jains_index=jains_index,
        min_latency_ms=min_lat,
        max_latency_ms=max_lat,
        latency_skew_delta_ms=delta_lat,
        latency_skew_ratio=ratio_lat,
        throughput_share=throughput_share,
        starved_seats=starved,
        expected_share=expected_share,
    )


def build_synthetic_samples(seat_count: int, *, completions_per_seat: int = 4) -> list[SeatSample]:
    """Build deterministic clean synthetic seat samples for dry_run/synthetic_test."""
    samples: list[SeatSample] = []
    for idx in range(seat_count):
        seat_id = f"seat-{idx + 1}"
        events = tuple(
            SeatEvent(
                dimension=dim,
                source_seat=seat_id,
                observed_seat=seat_id,
                latency_ms=10.0 + float(idx % 3),
                detail="isolated",
            )
            for dim in (
                IsolationDimension.FOCUS,
                IsolationDimension.INPUT,
                IsolationDimension.AUDIO,
            )
        )
        latencies = tuple(10.0 + float((idx + k) % 3) for k in range(completions_per_seat))
        samples.append(
            SeatSample(
                seat_id=seat_id,
                completions=completions_per_seat,
                latencies_ms=latencies,
                events=events,
            )
        )
    return samples


def run_crucible(
    samples: Sequence[SeatSample] | None = None,
    *,
    seat_count: int = 2,
    mode: ProvenanceMode | str = ProvenanceMode.SYNTHETIC_TEST,
    stage_b_paused: bool = True,
    starvation_threshold_fraction: float = 0.5,
) -> CrucibleResult:
    """Run the multi-seat isolation and fairness crucible.

    Fails closed with status='skipped_stage_b_paused' if live_execution is
    requested while stage_b_paused is True (Stage B #5610 guard).
    """
    provenance = mode if isinstance(mode, ProvenanceMode) else ProvenanceMode(mode)

    if provenance is ProvenanceMode.LIVE_EXECUTION and stage_b_paused:
        return CrucibleResult(
            status="skipped_stage_b_paused",
            provenance=provenance.value,
            stage_b_paused=True,
            canon_law_1_mode="hybrid_read_hardware_write",
            seat_count=len(samples) if samples is not None else seat_count,
            isolation=None,
            fairness=None,
            reason="Stage B (#5610) is paused; live_execution is fail-closed.",
        )

    if samples is None:
        if seat_count < 1:
            raise ValueError(f"seat_count must be >= 1, got {seat_count}")
        active_samples: Sequence[SeatSample] = build_synthetic_samples(seat_count)
    else:
        active_samples = samples

    isolation = verify_isolation(active_samples)
    fairness = compute_fairness(
        active_samples,
        starvation_threshold_fraction=starvation_threshold_fraction,
    )

    warnings: list[str] = []
    if provenance is ProvenanceMode.SYNTHETIC_TEST:
        warnings.append("Synthetic telemetry only; not live hardware execution.")
    elif provenance is ProvenanceMode.DRY_RUN:
        warnings.append("Dry-run evaluation only; no OS hardware actions executed.")

    if not isolation.all_clean or fairness.starved_seats:
        status = "fail"
    else:
        status = "pass"

    return CrucibleResult(
        status=status,
        provenance=provenance.value,
        stage_b_paused=stage_b_paused,
        canon_law_1_mode="hybrid_read_hardware_write",
        seat_count=len(active_samples),
        isolation=isolation,
        fairness=fairness,
        warnings=tuple(warnings),
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="multi-seat-crucible",
        description="Multi-seat isolation & fairness crucible runner (XL-1, #7438).",
    )
    parser.add_argument(
        "--seats",
        type=int,
        default=4,
        help="Number of concurrent seats to evaluate (no arbitrary ceiling).",
    )
    parser.add_argument(
        "--mode",
        choices=[m.value for m in ProvenanceMode],
        default=ProvenanceMode.SYNTHETIC_TEST.value,
        help="Execution provenance mode.",
    )
    stage_b_group = parser.add_mutually_exclusive_group()
    stage_b_group.add_argument(
        "--stage-b-paused",
        dest="stage_b_paused",
        action="store_true",
        default=True,
        help="Keep Stage B (#5610) paused guard active (default).",
    )
    stage_b_group.add_argument(
        "--no-stage-b-paused",
        dest="stage_b_paused",
        action="store_false",
        help="Explicitly disable the Stage B (#5610) paused guard.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON receipt.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the multi-seat isolation & fairness crucible."""
    args = _parse_args(argv)
    result = run_crucible(
        seat_count=args.seats,
        mode=ProvenanceMode(args.mode),
        stage_b_paused=args.stage_b_paused,
    )

    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"status={result.status} provenance={result.provenance} "
            f"seats={result.seat_count} stage_b_paused={result.stage_b_paused}"
        )
        if result.reason:
            print(f"reason={result.reason}")

    if result.status == "fail":
        return 1
    if result.status == "skipped_stage_b_paused":
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
