"""Deterministic, pure-stdlib cross-seat visual anomaly detector.

Monitors per-``(surface_id, tile_id)`` frame observations across seats to detect
corrupted metrics, blank/uniform frames, frozen/stuck frames, high metric drift,
A-B-A flicker oscillation, and cross-seat desynchronization.

Uses zero invented concurrency or seat caps and persists reports atomically via
``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

Number = int | float

__all__ = [
    "VisualAnomalyDetector",
    "VisualAnomalyFinding",
    "VisualAnomalyReport",
    "VisualFrameObservation",
    "load_report",
    "persist_report",
]

_SEVERITY_RANK: dict[str, int] = {
    "healthy": 0,
    "info": 1,
    "warning": 2,
    "critical": 3,
}


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_valid_hash(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and not any(ch.isspace() for ch in value)


def _is_non_neg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_finite_non_neg_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value >= 0


def _safe_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _safe_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


@dataclass(frozen=True)
class VisualFrameObservation:
    """Immutable visual metric observation emitted by a seat for a tile frame."""

    surface_id: str
    tile_id: str
    seat_id: str
    epoch: int
    gen: int
    content_hash: str
    timestamp_ms: Number = 0.0
    mean_luminance: float | None = None
    luminance_std: float | None = None
    entropy: float | None = None
    variance: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_id": self.surface_id,
            "tile_id": self.tile_id,
            "seat_id": self.seat_id,
            "epoch": self.epoch,
            "gen": self.gen,
            "content_hash": self.content_hash,
            "timestamp_ms": self.timestamp_ms,
            "mean_luminance": self.mean_luminance,
            "luminance_std": self.luminance_std,
            "entropy": self.entropy,
            "variance": self.variance,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class VisualAnomalyFinding:
    """Immutable anomaly finding produced for a tile or seat."""

    anomaly_type: str
    severity: str
    surface_id: str
    tile_id: str
    seat_ids: tuple[str, ...]
    epoch: int | None
    gen: int | None
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "anomaly_type": self.anomaly_type,
            "severity": self.severity,
            "surface_id": self.surface_id,
            "tile_id": self.tile_id,
            "seat_ids": list(self.seat_ids),
            "epoch": self.epoch,
            "gen": self.gen,
            "message": self.message,
            "evidence": dict(self.evidence),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VisualAnomalyFinding:
        raw_seats = data.get("seat_ids", ())
        seat_ids = tuple(str(s) for s in raw_seats) if isinstance(raw_seats, (list, tuple)) else ()
        raw_evidence = data.get("evidence", {})
        evidence = dict(raw_evidence) if isinstance(raw_evidence, dict) else {}
        return cls(
            anomaly_type=_safe_str(data.get("anomaly_type")),
            severity=_safe_str(data.get("severity")) or "warning",
            surface_id=_safe_str(data.get("surface_id")),
            tile_id=_safe_str(data.get("tile_id")),
            seat_ids=seat_ids,
            epoch=_safe_int(data.get("epoch")),
            gen=_safe_int(data.get("gen")),
            message=_safe_str(data.get("message")),
            evidence=evidence,
        )


@dataclass(frozen=True)
class VisualAnomalyReport:
    """Aggregated anomaly analysis report for a ``(surface_id, tile_id)`` pair."""

    surface_id: str
    tile_id: str
    status: str
    seat_count: int
    observation_count: int
    findings: tuple[VisualAnomalyFinding, ...]
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "surface_id": self.surface_id,
            "tile_id": self.tile_id,
            "status": self.status,
            "seat_count": self.seat_count,
            "observation_count": self.observation_count,
            "findings": [f.to_dict() for f in self.findings],
            "summary": dict(self.summary),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VisualAnomalyReport:
        raw_findings = data.get("findings", ())
        findings = tuple(
            VisualAnomalyFinding.from_dict(item)
            for item in raw_findings
            if isinstance(item, dict)
        )
        raw_summary = data.get("summary", {})
        summary = dict(raw_summary) if isinstance(raw_summary, dict) else {}
        return cls(
            surface_id=_safe_str(data.get("surface_id")),
            tile_id=_safe_str(data.get("tile_id")),
            status=_safe_str(data.get("status")) or "healthy",
            seat_count=int(data.get("seat_count", 0)) if _is_non_neg_int(data.get("seat_count")) else 0,
            observation_count=(
                int(data.get("observation_count", 0))
                if _is_non_neg_int(data.get("observation_count"))
                else 0
            ),
            findings=findings,
            summary=summary,
        )


def persist_report(report: VisualAnomalyReport, path: Path | str) -> Path:
    """Atomically persist a ``VisualAnomalyReport`` as JSON."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, report.to_dict(), indent=2, sort_keys=True)
    return target


def load_report(path: Path | str) -> VisualAnomalyReport:
    """Load a ``VisualAnomalyReport`` from a JSON file."""
    target = Path(path)
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError("Report JSON root must be an object")
    return VisualAnomalyReport.from_dict(data)


def _worst_status(findings: list[VisualAnomalyFinding] | tuple[VisualAnomalyFinding, ...]) -> str:
    if not findings:
        return "healthy"
    worst = "info"
    worst_rank = _SEVERITY_RANK[worst]
    for finding in findings:
        rank = _SEVERITY_RANK.get(finding.severity, 2)
        if rank > worst_rank:
            worst = finding.severity
            worst_rank = rank
    return worst


def _summarize_findings(
    findings: list[VisualAnomalyFinding] | tuple[VisualAnomalyFinding, ...],
) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for finding in findings:
        counts[finding.anomaly_type] = counts.get(finding.anomaly_type, 0) + 1
    return {
        "finding_count": len(findings),
        "by_type": counts,
    }


def _validate_raw_observation(
    raw: VisualFrameObservation | dict[str, Any],
) -> tuple[VisualFrameObservation | None, list[VisualAnomalyFinding]]:
    """Validate and normalize an observation fail-closed."""
    if isinstance(raw, VisualFrameObservation):
        surface_id: Any = raw.surface_id
        tile_id: Any = raw.tile_id
        seat_id: Any = raw.seat_id
        epoch: Any = raw.epoch
        gen: Any = raw.gen
        content_hash: Any = raw.content_hash
        timestamp_ms: Any = raw.timestamp_ms
        mean_luminance: Any = raw.mean_luminance
        luminance_std: Any = raw.luminance_std
        entropy: Any = raw.entropy
        variance: Any = raw.variance
        metadata: Any = raw.metadata
    elif isinstance(raw, dict):
        surface_id = raw.get("surface_id")
        tile_id = raw.get("tile_id")
        seat_id = raw.get("seat_id")
        epoch = raw.get("epoch")
        gen = raw.get("gen")
        content_hash = raw.get("content_hash")
        timestamp_ms = raw.get("timestamp_ms", 0.0)
        mean_luminance = raw.get("mean_luminance")
        luminance_std = raw.get("luminance_std")
        entropy = raw.get("entropy")
        variance = raw.get("variance")
        metadata = raw.get("metadata", {})
    else:
        return None, [
            VisualAnomalyFinding(
                anomaly_type="corrupted",
                severity="critical",
                surface_id="",
                tile_id="",
                seat_ids=(),
                epoch=None,
                gen=None,
                message=f"Malformed observation type: {type(raw).__name__}",
                evidence={"type": type(raw).__name__},
            )
        ]

    errors: list[str] = []
    if not _is_non_empty_str(surface_id):
        errors.append("invalid_surface_id")
    if not _is_non_empty_str(tile_id):
        errors.append("invalid_tile_id")
    if not _is_non_empty_str(seat_id):
        errors.append("invalid_seat_id")
    if not _is_non_neg_int(epoch):
        errors.append("invalid_epoch")
    if not _is_non_neg_int(gen):
        errors.append("invalid_gen")
    if not _is_valid_hash(content_hash):
        errors.append("invalid_content_hash")
    if not _is_finite_non_neg_number(timestamp_ms):
        errors.append("invalid_timestamp_ms")

    if mean_luminance is not None and (
        not _is_finite_non_neg_number(mean_luminance) or float(mean_luminance) > 255.0
    ):
        errors.append("invalid_mean_luminance")
    if luminance_std is not None and not _is_finite_non_neg_number(luminance_std):
        errors.append("invalid_luminance_std")
    if entropy is not None and not _is_finite_non_neg_number(entropy):
        errors.append("invalid_entropy")
    if variance is not None and not _is_finite_non_neg_number(variance):
        errors.append("invalid_variance")
    if metadata is not None and not isinstance(metadata, dict):
        errors.append("invalid_metadata")

    if errors:
        s_id = _safe_str(surface_id)
        t_id = _safe_str(tile_id)
        st_id = _safe_str(seat_id)
        return None, [
            VisualAnomalyFinding(
                anomaly_type="corrupted",
                severity="critical",
                surface_id=s_id,
                tile_id=t_id,
                seat_ids=(st_id,) if st_id else (),
                epoch=_safe_int(epoch),
                gen=_safe_int(gen),
                message=f"Malformed frame metrics: {', '.join(errors)}",
                evidence={"errors": errors},
            )
        ]

    normalized = VisualFrameObservation(
        surface_id=str(surface_id),
        tile_id=str(tile_id),
        seat_id=str(seat_id),
        epoch=int(epoch),
        gen=int(gen),
        content_hash=str(content_hash),
        timestamp_ms=float(timestamp_ms),
        mean_luminance=float(mean_luminance) if mean_luminance is not None else None,
        luminance_std=float(luminance_std) if luminance_std is not None else None,
        entropy=float(entropy) if entropy is not None else None,
        variance=float(variance) if variance is not None else None,
        metadata=dict(metadata) if isinstance(metadata, dict) else {},
    )
    return normalized, []


class VisualAnomalyDetector:
    """Stateful cross-seat visual anomaly detector for world-fabric tiles."""

    def __init__(
        self,
        *,
        frozen_gen_threshold: int = 3,
        blank_entropy_threshold: float = 0.05,
        blank_variance_threshold: float = 1.0,
        blank_dark_luminance: float = 2.0,
        blank_bright_luminance: float = 253.0,
        drift_luminance_threshold: float = 35.0,
        drift_entropy_threshold: float = 1.5,
        timestamp_skew_threshold_ms: float = 250.0,
    ) -> None:
        self.frozen_gen_threshold = max(2, int(frozen_gen_threshold))
        self.blank_entropy_threshold = float(blank_entropy_threshold)
        self.blank_variance_threshold = float(blank_variance_threshold)
        self.blank_dark_luminance = float(blank_dark_luminance)
        self.blank_bright_luminance = float(blank_bright_luminance)
        self.drift_luminance_threshold = float(drift_luminance_threshold)
        self.drift_entropy_threshold = float(drift_entropy_threshold)
        self.timestamp_skew_threshold_ms = float(timestamp_skew_threshold_ms)

        # Unbounded per-tile -> per-seat observation history
        self._history: dict[tuple[str, str], dict[str, list[VisualFrameObservation]]] = {}
        self._corrupted_count: int = 0

    def observe(
        self,
        observation: VisualFrameObservation | dict[str, Any],
    ) -> VisualAnomalyReport:
        """Record an observation and return the updated anomaly report for its tile."""
        normalized, corrupt_findings = _validate_raw_observation(observation)
        if normalized is None:
            self._corrupted_count += len(corrupt_findings)
            sample = corrupt_findings[0]
            return VisualAnomalyReport(
                surface_id=sample.surface_id,
                tile_id=sample.tile_id,
                status=_worst_status(corrupt_findings),
                seat_count=len(sample.seat_ids),
                observation_count=0,
                findings=tuple(corrupt_findings),
                summary=_summarize_findings(corrupt_findings),
            )

        key = (normalized.surface_id, normalized.tile_id)
        seats = self._history.setdefault(key, {})
        seats.setdefault(normalized.seat_id, []).append(normalized)
        return self.analyze_tile(normalized.surface_id, normalized.tile_id)

    def _is_blank_observation(self, obs: VisualFrameObservation) -> bool:
        if obs.entropy is not None and obs.entropy <= self.blank_entropy_threshold:
            return True
        if obs.variance is not None and obs.variance <= self.blank_variance_threshold:
            return True
        return bool(
            obs.mean_luminance is not None
            and (
                obs.mean_luminance <= self.blank_dark_luminance
                or obs.mean_luminance >= self.blank_bright_luminance
            )
        )

    def analyze_tile(self, surface_id: str, tile_id: str) -> VisualAnomalyReport:
        """Analyze all recorded observations for ``(surface_id, tile_id)``."""
        key = (surface_id, tile_id)
        seats = self._history.get(key)
        if not seats:
            return VisualAnomalyReport(
                surface_id=surface_id,
                tile_id=tile_id,
                status="healthy",
                seat_count=0,
                observation_count=0,
                findings=(),
                summary=_summarize_findings(()),
            )

        findings: list[VisualAnomalyFinding] = []
        total_obs = sum(len(obs_list) for obs_list in seats.values())

        # Per-seat checks: blank, frozen, flicker
        latest_by_seat: dict[str, VisualFrameObservation] = {}
        by_epoch_gen: dict[tuple[int, int], list[VisualFrameObservation]] = {}

        for seat_id, obs_list in sorted(seats.items()):
            latest = obs_list[-1]
            latest_by_seat[seat_id] = latest
            for obs in obs_list:
                by_epoch_gen.setdefault((obs.epoch, obs.gen), []).append(obs)

            if self._is_blank_observation(latest):
                findings.append(
                    VisualAnomalyFinding(
                        anomaly_type="blank",
                        severity="warning",
                        surface_id=surface_id,
                        tile_id=tile_id,
                        seat_ids=(seat_id,),
                        epoch=latest.epoch,
                        gen=latest.gen,
                        message=f"Seat '{seat_id}' reported a blank or uniform frame",
                        evidence={
                            "mean_luminance": latest.mean_luminance,
                            "entropy": latest.entropy,
                            "variance": latest.variance,
                        },
                    )
                )

            # Frozen check across consecutive advancing (epoch, gen)
            if len(obs_list) >= self.frozen_gen_threshold:
                tail = obs_list[-self.frozen_gen_threshold :]
                keys = [(item.epoch, item.gen) for item in tail]
                strictly_advancing = all(keys[i] > keys[i - 1] for i in range(1, len(keys)))
                same_hash = len({item.content_hash for item in tail}) == 1
                if strictly_advancing and same_hash:
                    findings.append(
                        VisualAnomalyFinding(
                            anomaly_type="frozen",
                            severity="warning",
                            surface_id=surface_id,
                            tile_id=tile_id,
                            seat_ids=(seat_id,),
                            epoch=latest.epoch,
                            gen=latest.gen,
                            message=(
                                f"Seat '{seat_id}' frame hash unchanged across "
                                f"{len(tail)} advancing generations"
                            ),
                            evidence={
                                "content_hash": latest.content_hash,
                                "consecutive_count": len(tail),
                                "generations": [list(k) for k in keys],
                            },
                        )
                    )

            # Flicker check (A -> B -> A oscillation across consecutive observations)
            if len(obs_list) >= 3:
                a, b, c = obs_list[-3], obs_list[-2], obs_list[-1]
                if (
                    (a.epoch, a.gen) < (b.epoch, b.gen) < (c.epoch, c.gen)
                    and a.content_hash == c.content_hash
                    and a.content_hash != b.content_hash
                ):
                    findings.append(
                        VisualAnomalyFinding(
                            anomaly_type="flicker",
                            severity="warning",
                            surface_id=surface_id,
                            tile_id=tile_id,
                            seat_ids=(seat_id,),
                            epoch=c.epoch,
                            gen=c.gen,
                            message=f"Seat '{seat_id}' exhibited A-B-A flicker oscillation",
                            evidence={
                                "pattern": [a.content_hash, b.content_hash, c.content_hash],
                                "generations": [
                                    [a.epoch, a.gen],
                                    [b.epoch, b.gen],
                                    [c.epoch, c.gen],
                                ],
                            },
                        )
                    )

        # Cross-seat checks at matching (epoch, gen): desync & drift
        if by_epoch_gen:
            latest_key = max(by_epoch_gen.keys())
            cohort = by_epoch_gen[latest_key]
            # Keep latest observation per seat for the cohort
            cohort_by_seat: dict[str, VisualFrameObservation] = {}
            for obs in cohort:
                cohort_by_seat[obs.seat_id] = obs

            if len(cohort_by_seat) >= 2:
                seat_ids = tuple(sorted(cohort_by_seat.keys()))
                hashes = {obs.content_hash for obs in cohort_by_seat.values()}
                if len(hashes) > 1:
                    findings.append(
                        VisualAnomalyFinding(
                            anomaly_type="cross_seat_desync",
                            severity="critical",
                            surface_id=surface_id,
                            tile_id=tile_id,
                            seat_ids=seat_ids,
                            epoch=latest_key[0],
                            gen=latest_key[1],
                            message="Seats disagree on content_hash at matching (epoch, gen)",
                            evidence={
                                "hashes": {s: o.content_hash for s, o in cohort_by_seat.items()},
                            },
                        )
                    )

                timestamps = [obs.timestamp_ms for obs in cohort_by_seat.values()]
                skew = max(timestamps) - min(timestamps)
                if skew > self.timestamp_skew_threshold_ms:
                    findings.append(
                        VisualAnomalyFinding(
                            anomaly_type="cross_seat_desync",
                            severity="warning",
                            surface_id=surface_id,
                            tile_id=tile_id,
                            seat_ids=seat_ids,
                            epoch=latest_key[0],
                            gen=latest_key[1],
                            message=f"Cross-seat timestamp skew ({skew:.1f}ms) exceeds threshold",
                            evidence={
                                "skew_ms": skew,
                                "threshold_ms": self.timestamp_skew_threshold_ms,
                                "timestamps_ms": {
                                    s: o.timestamp_ms for s, o in cohort_by_seat.items()
                                },
                            },
                        )
                    )

                lums = [
                    obs.mean_luminance
                    for obs in cohort_by_seat.values()
                    if obs.mean_luminance is not None
                ]
                ents = [
                    obs.entropy for obs in cohort_by_seat.values() if obs.entropy is not None
                ]
                lum_spread = (max(lums) - min(lums)) if len(lums) >= 2 else 0.0
                ent_spread = (max(ents) - min(ents)) if len(ents) >= 2 else 0.0
                if (
                    lum_spread > self.drift_luminance_threshold
                    or ent_spread > self.drift_entropy_threshold
                ):
                    findings.append(
                        VisualAnomalyFinding(
                            anomaly_type="high_drift",
                            severity="warning",
                            surface_id=surface_id,
                            tile_id=tile_id,
                            seat_ids=seat_ids,
                            epoch=latest_key[0],
                            gen=latest_key[1],
                            message="Cross-seat visual metric drift exceeds threshold",
                            evidence={
                                "luminance_spread": lum_spread,
                                "entropy_spread": ent_spread,
                                "luminance_threshold": self.drift_luminance_threshold,
                                "entropy_threshold": self.drift_entropy_threshold,
                            },
                        )
                    )

        return VisualAnomalyReport(
            surface_id=surface_id,
            tile_id=tile_id,
            status=_worst_status(findings),
            seat_count=len(seats),
            observation_count=total_obs,
            findings=tuple(findings),
            summary=_summarize_findings(findings),
        )

    def snapshot(self) -> dict[str, Any]:
        """Return a defensive snapshot of all tracked tiles and anomaly counts."""
        tile_reports: dict[str, dict[str, Any]] = {}
        total_findings = 0
        for (surface_id, tile_id) in sorted(self._history.keys()):
            report = self.analyze_tile(surface_id, tile_id)
            total_findings += len(report.findings)
            tile_reports[f"{surface_id}:{tile_id}"] = report.to_dict()
        return {
            "tile_count": len(self._history),
            "corrupted_count": self._corrupted_count,
            "total_findings": total_findings,
            "tiles": tile_reports,
        }

    def reset(self, surface_id: str | None = None, tile_id: str | None = None) -> None:
        """Reset tracked state globally or for a specific ``(surface_id, tile_id)``."""
        if surface_id is None and tile_id is None:
            self._history.clear()
            self._corrupted_count = 0
            return
        if surface_id is not None and tile_id is not None:
            self._history.pop((surface_id, tile_id), None)
            return
        if surface_id is not None:
            for key in [k for k in self._history if k[0] == surface_id]:
                self._history.pop(key, None)
