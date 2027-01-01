"""Behavioral tests for the Parallel Bus Dispatch Storm & Lock-Contention Resilience Crucible."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.crucibles.bus_scale_directory_crucible import (
    run_scale_and_storm_crucible,
)
from fractalpus.crucibles.bus_storm_resilience_crucible import (
    StormResilienceReport,
    main,
    run_bus_storm_resilience_crucible,
    validate_shift_card_readback,
)

EXPECTED_REPORT_KEYS = frozenset(
    {
        "ok",
        "verification_tier",
        "mode",
        "workers",
        "ops_per_worker",
        "total_operations",
        "p50_ms",
        "p95_ms",
        "p99_ms",
        "max_ms",
        "ops_per_sec",
        "elapsed_ms",
        "lock_retry_count",
        "error_count",
        "corruption_count",
        "errors",
    }
)


def test_storm_resilience_threaded_zero_corruption_and_valid_percentiles() -> None:
    report = run_bus_storm_resilience_crucible(workers=4, ops_per_worker=6)

    assert isinstance(report, StormResilienceReport)
    assert report.ok is True
    assert report.verification_tier == "unit_verified"
    assert report.mode == "threaded"
    assert report.workers == 4
    assert report.ops_per_worker == 6
    assert report.total_operations == 24
    assert report.corruption_count == 0
    assert report.error_count == 0
    assert report.errors == []
    assert report.lock_retry_count >= 0

    assert report.p50_ms >= 0.0
    assert report.p95_ms >= report.p50_ms
    assert report.p99_ms >= report.p95_ms
    assert report.max_ms >= report.p99_ms
    assert report.ops_per_sec > 0.0
    assert report.elapsed_ms > 0.0


def test_scale_and_storm_crucible_integration(tmp_path: Path) -> None:
    result = run_scale_and_storm_crucible(
        writer_processes=2,
        reader_processes=2,
        mutations_per_worker=2,
        reads_per_worker=3,
        storm_workers=3,
        storm_ops_per_worker=4,
        work_dir=tmp_path / "shared_bus",
    )

    assert result["ok"] is True
    assert result["scale"]["passed"] is True
    assert result["scale"]["corruption_count"] == 0
    assert result["storm"]["ok"] is True
    assert result["storm"]["corruption_count"] == 0
    assert result["storm"]["total_operations"] == 12


def test_corrupted_readback_detection_flags_failure() -> None:
    def _corrupt_validator(observed: Any, worker_id: int, seq: int) -> str | None:
        if seq == 2:
            corrupted = dict(observed) if isinstance(observed, dict) else {}
            corrupted["seq"] = seq - 1
            return validate_shift_card_readback(
                corrupted,
                expected_worker_id=worker_id,
                expected_seq=seq,
            )
        return validate_shift_card_readback(
            observed,
            expected_worker_id=worker_id,
            expected_seq=seq,
        )

    report = run_bus_storm_resilience_crucible(
        workers=2,
        ops_per_worker=3,
        readback_validator=_corrupt_validator,
    )

    assert report.ok is False
    assert report.corruption_count == 2
    assert report.error_count == 2
    assert len(report.errors) == 2


def test_cli_json_serialization_round_trip(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["--workers", "2", "--ops-per-worker", "3"])
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert EXPECTED_REPORT_KEYS.issubset(payload.keys())
    assert payload["ok"] is True
    assert payload["verification_tier"] == "unit_verified"
    assert payload["mode"] == "threaded"
    assert payload["total_operations"] == 6
    assert payload["corruption_count"] == 0
    assert payload["error_count"] == 0
