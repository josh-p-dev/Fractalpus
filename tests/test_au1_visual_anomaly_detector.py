"""Behavioral tests for AU-1 #8080 cross-seat visual anomaly detector."""

from __future__ import annotations

import math
from pathlib import Path

from fractalpus.world_fabric.tile_coherence_validator import (
    TileCoherenceValidator,
    TileFrameStamp,
)
from fractalpus.world_fabric.visual_anomaly_detector import (
    VisualAnomalyDetector,
    VisualFrameObservation,
    load_report,
    persist_report,
)


def _obs(
    *,
    surface_id: str = "surf-1",
    tile_id: str = "tile-0-0",
    seat_id: str = "seat-a",
    epoch: int = 1,
    gen: int = 1,
    content_hash: str = "h1",
    timestamp_ms: float = 100.0,
    mean_luminance: float | None = 128.0,
    entropy: float | None = 4.2,
    variance: float | None = 120.0,
) -> VisualFrameObservation:
    return VisualFrameObservation(
        surface_id=surface_id,
        tile_id=tile_id,
        seat_id=seat_id,
        epoch=epoch,
        gen=gen,
        content_hash=content_hash,
        timestamp_ms=timestamp_ms,
        mean_luminance=mean_luminance,
        entropy=entropy,
        variance=variance,
    )


def test_healthy_coherent_multi_seat_report() -> None:
    detector = VisualAnomalyDetector()
    detector.observe(_obs(seat_id="seat-a", content_hash="abc123", timestamp_ms=100.0))
    report = detector.observe(_obs(seat_id="seat-b", content_hash="abc123", timestamp_ms=110.0))

    assert report.status == "healthy"
    assert report.seat_count == 2
    assert report.observation_count == 2
    assert report.findings == ()


def test_blank_frame_detected_against_healthy_peer() -> None:
    detector = VisualAnomalyDetector()
    detector.observe(_obs(seat_id="seat-a", mean_luminance=120.0, entropy=4.5, variance=90.0))
    report = detector.observe(_obs(seat_id="seat-b", mean_luminance=0.0, entropy=0.0, variance=0.0))

    blank_findings = [f for f in report.findings if f.anomaly_type == "blank"]
    assert len(blank_findings) == 1
    assert blank_findings[0].seat_ids == ("seat-b",)


def test_frozen_frame_detected_across_advancing_generations() -> None:
    detector = VisualAnomalyDetector(frozen_gen_threshold=3)
    detector.observe(_obs(gen=1, content_hash="stuck"))
    detector.observe(_obs(gen=2, content_hash="stuck"))
    report = detector.observe(_obs(gen=3, content_hash="stuck"))

    frozen = [f for f in report.findings if f.anomaly_type == "frozen"]
    assert len(frozen) == 1
    assert frozen[0].evidence["consecutive_count"] == 3


def test_flicker_aba_oscillation_detected() -> None:
    detector = VisualAnomalyDetector()
    detector.observe(_obs(gen=1, content_hash="frameA"))
    detector.observe(_obs(gen=2, content_hash="frameB"))
    report = detector.observe(_obs(gen=3, content_hash="frameA"))

    flicker = [f for f in report.findings if f.anomaly_type == "flicker"]
    assert len(flicker) == 1
    assert flicker[0].evidence["pattern"] == ["frameA", "frameB", "frameA"]


def test_high_drift_detected_between_peers() -> None:
    detector = VisualAnomalyDetector(drift_luminance_threshold=30.0)
    detector.observe(_obs(seat_id="seat-a", content_hash="same", mean_luminance=100.0))
    report = detector.observe(_obs(seat_id="seat-b", content_hash="same", mean_luminance=180.0))

    drift = [f for f in report.findings if f.anomaly_type == "high_drift"]
    assert len(drift) == 1
    assert drift[0].evidence["luminance_spread"] == 80.0


def test_cross_seat_desync_digest_and_timestamp_skew() -> None:
    detector = VisualAnomalyDetector(timestamp_skew_threshold_ms=100.0)
    detector.observe(_obs(seat_id="seat-a", content_hash="h1", timestamp_ms=100.0))
    report = detector.observe(_obs(seat_id="seat-b", content_hash="h2", timestamp_ms=500.0))

    desync = [f for f in report.findings if f.anomaly_type == "cross_seat_desync"]
    assert len(desync) == 2
    assert report.status == "critical"


def test_corrupted_observation_fails_closed() -> None:
    detector = VisualAnomalyDetector()
    report_nan = detector.observe(
        {
            "surface_id": "s1",
            "tile_id": "t1",
            "seat_id": "seat-a",
            "epoch": 1,
            "gen": 1,
            "content_hash": "ok",
            "mean_luminance": math.nan,
        }
    )
    assert report_nan.status == "critical"
    assert report_nan.findings[0].anomaly_type == "corrupted"

    report_bad_type = detector.observe("not-an-observation")  # type: ignore[arg-type]
    assert report_bad_type.status == "critical"
    assert report_bad_type.findings[0].anomaly_type == "corrupted"
    assert detector.snapshot()["corrupted_count"] == 2


def test_persist_and_load_report_roundtrip(tmp_path: Path) -> None:
    detector = VisualAnomalyDetector()
    detector.observe(_obs(seat_id="seat-a", content_hash="h1"))
    report = detector.observe(_obs(seat_id="seat-b", content_hash="h2"))

    out_path = tmp_path / "reports" / "anomaly_report.json"
    saved = persist_report(report, out_path)
    assert saved.exists()

    loaded = load_report(saved)
    assert loaded.to_dict() == report.to_dict()


def test_edge_cases_empty_reset_and_unbounded_seats() -> None:
    detector = VisualAnomalyDetector()
    assert detector.snapshot()["tile_count"] == 0
    assert detector.analyze_tile("missing", "tile").status == "healthy"

    # Unbounded seat count (no invented cap)
    for idx in range(25):
        detector.observe(_obs(seat_id=f"seat-{idx}", content_hash="same", timestamp_ms=100.0))

    report = detector.analyze_tile("surf-1", "tile-0-0")
    assert report.seat_count == 25
    assert report.status == "healthy"

    detector.reset(surface_id="surf-1", tile_id="tile-0-0")
    assert detector.snapshot()["tile_count"] == 0


def test_tile_coherence_validator_wiring_integration() -> None:
    validator = TileCoherenceValidator()
    r1 = validator.validate(
        TileFrameStamp(
            surface_id="surf-int",
            tile_id="tile-1",
            epoch=1,
            gen=1,
            content_hash="digest-a",
            seat_id="seat-a",
            updated_ms=100,
        ),
        visual_metrics={"mean_luminance": 120.0, "entropy": 4.0, "variance": 100.0},
    )
    assert r1.ok is True
    assert r1.coherent is True
    assert r1.anomaly_status == "healthy"

    r2 = validator.validate(
        {
            "surface_id": "surf-int",
            "tile_id": "tile-1",
            "epoch": 1,
            "gen": 1,
            "content_hash": "digest-b",
            "seat_id": "seat-b",
            "updated_ms": 120,
            "mean_luminance": 0.0,
            "entropy": 0.0,
            "variance": 0.0,
        }
    )
    assert r2.ok is True
    assert r2.coherent is False
    assert "CROSS_SEAT_DIGEST_CONFLICT" in r2.reason_codes
    assert r2.anomaly_status == "critical"
    assert len(r2.anomaly_findings) >= 1

    snap = validator.snapshot()
    assert "anomaly_summary" in snap
    assert snap["anomaly_summary"]["total_findings"] >= 1
