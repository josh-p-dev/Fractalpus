"""Behavioral tests for the GS-3 100K-Message Distributed Bus Storm & SHA-384 Soak Crucible."""

from __future__ import annotations

import json

import pytest

from fractalpus.crucibles.bus_100k_storm_soak_crucible import (
    CRUCIBLE_SCHEMA_VERSION,
    Storm100KSoakReport,
    main,
    run_bus_100k_storm_soak_crucible,
)
from fractalpus.crucibles.bus_storm_resilience_crucible import (
    run_100k_storm_soak,
)


def test_clean_100k_message_convergence() -> None:
    report = run_bus_100k_storm_soak_crucible(message_count=100_000, lanes=8)

    assert isinstance(report, Storm100KSoakReport)
    assert report.ok is True
    assert report.schema_version == CRUCIBLE_SCHEMA_VERSION
    assert report.verification_tier == "unit_verified"
    assert report.message_count == 100_000
    assert report.processed_count == 100_000
    assert report.lanes == 8
    assert report.drop_count == 0
    assert report.causal_inversion_count == 0
    assert report.tamper_count == 0
    assert report.sha384_match is True
    assert len(report.observed_stream_sha384) == 96
    assert report.observed_stream_sha384 == report.expected_stream_sha384
    assert report.errors == []
    assert report.p50_ms >= 0.0
    assert report.p95_ms >= report.p50_ms
    assert report.p99_ms >= report.p95_ms
    assert report.max_ms >= 0.0
    assert report.elapsed_ms > 0.0
    assert report.messages_per_sec > 0.0


def test_bounded_o1_memory_between_10k_and_100k() -> None:
    small = run_bus_100k_storm_soak_crucible(
        message_count=10_000,
        lanes=8,
        measure_memory=True,
    )
    large = run_bus_100k_storm_soak_crucible(
        message_count=100_000,
        lanes=8,
        measure_memory=True,
    )

    assert small.ok is True
    assert large.ok is True
    assert small.peak_traced_bytes > 0
    assert large.peak_traced_bytes > 0
    assert large.peak_traced_bytes < small.peak_traced_bytes * 3


def test_injected_drop_detection() -> None:
    drops = (17, 1_024, 9_999)
    report = run_bus_100k_storm_soak_crucible(
        message_count=10_000,
        lanes=8,
        inject_drop_indices=drops,
    )

    assert report.ok is False
    assert report.drop_count == len(drops)
    assert report.processed_count == 10_000 - len(drops)
    assert report.sha384_match is False
    assert report.errors


def test_injected_causal_inversion_detection() -> None:
    inversions = (25, 250, 2_500)
    report = run_bus_100k_storm_soak_crucible(
        message_count=5_000,
        lanes=8,
        inject_causal_inversion_indices=inversions,
    )

    assert report.ok is False
    assert report.causal_inversion_count == len(inversions)
    assert report.drop_count == 0
    assert report.tamper_count == 0
    assert report.errors


def test_injected_tamper_detection() -> None:
    tampers = (11, 333, 4_444)
    report = run_bus_100k_storm_soak_crucible(
        message_count=5_000,
        lanes=8,
        inject_tamper_indices=tampers,
    )

    assert report.ok is False
    assert report.tamper_count == len(tampers)
    assert report.drop_count == 0
    assert report.causal_inversion_count == 0
    assert report.sha384_match is False
    assert report.errors


def test_cli_json_round_trip(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["--messages", "1000", "--lanes", "4"])
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["schema_version"] == CRUCIBLE_SCHEMA_VERSION
    assert payload["verification_tier"] == "unit_verified"
    assert payload["message_count"] == 1000
    assert payload["processed_count"] == 1000
    assert payload["lanes"] == 4
    assert payload["drop_count"] == 0
    assert payload["causal_inversion_count"] == 0
    assert payload["tamper_count"] == 0
    assert payload["sha384_match"] is True
    assert len(payload["observed_stream_sha384"]) == 96


def test_delegated_run_100k_storm_soak_entrypoint() -> None:
    report = run_100k_storm_soak(message_count=2_000, lanes=4)

    assert isinstance(report, Storm100KSoakReport)
    assert report.ok is True
    assert report.schema_version == CRUCIBLE_SCHEMA_VERSION
    assert report.message_count == 2_000
    assert report.processed_count == 2_000
    assert report.lanes == 4
    assert report.drop_count == 0
    assert report.causal_inversion_count == 0
    assert report.tamper_count == 0
    assert report.sha384_match is True
    assert len(report.observed_stream_sha384) == 96
    assert report.observed_stream_sha384 == report.expected_stream_sha384
    assert report.errors == []

    tampered = run_100k_storm_soak(
        message_count=500,
        lanes=4,
        inject_tamper_indices=(42,),
    )
    assert tampered.ok is False
    assert tampered.tamper_count == 1
    assert tampered.sha384_match is False
    assert tampered.errors
