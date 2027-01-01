"""Behavioral tests for XL-3 (#7440) shared world-state read-share benchmark."""

from __future__ import annotations

import itertools
import json
import math
import time
from pathlib import Path

import pytest

from fractalpus.crucible_gen4.world_state_bench import (
    BENCHMARK_NAME,
    SCHEMA_VERSION,
    VALID_PROVENANCES,
    SharedWorldStateCache,
    SimulatedWorldSource,
    main,
    run_benchmark,
    run_tier,
)


def _assert_non_negative_finite(value: float) -> None:
    assert math.isfinite(value)
    assert value >= 0.0


def test_read_share_deduplication_across_scale_tiers() -> None:
    report = run_benchmark(
        reader_counts=(10, 25, 50, 100),
        source_latency_ms=2.0,
        cache_ttl_ms=500.0,
        provenance="synthetic_test",
    )

    assert len(report.tiers) == 4
    for tier in report.tiers:
        assert tier.baseline.source_fetches == tier.reader_count
        assert tier.shared.source_fetches < tier.baseline.source_fetches
        assert tier.shared.source_fetches == 1
        assert tier.shared.dedup_ratio > 0.8


def test_comparative_metrics_ratios_freshness_and_speed() -> None:
    tier = run_tier(50, source_latency_ms=2.0, cache_ttl_ms=500.0)

    assert tier.cost_reduction_factor > 1.0
    assert tier.shared.dedup_ratio > 0.8
    assert tier.baseline.fetches_per_100_reads == pytest.approx(100.0)
    expected_shared_fetches_per_100 = (
        tier.shared.source_fetches / tier.reader_count
    ) * 100.0
    assert tier.shared.fetches_per_100_reads == pytest.approx(
        expected_shared_fetches_per_100, rel=1e-4, abs=1e-4
    )

    for mode_metrics in (tier.baseline, tier.shared):
        _assert_non_negative_finite(mode_metrics.staleness_p50_ms)
        _assert_non_negative_finite(mode_metrics.staleness_p95_ms)
        _assert_non_negative_finite(mode_metrics.staleness_max_ms)
        _assert_non_negative_finite(mode_metrics.version_skew)
        _assert_non_negative_finite(mode_metrics.wall_ms)
        _assert_non_negative_finite(mode_metrics.latency_p50_ms)
        _assert_non_negative_finite(mode_metrics.latency_p95_ms)
        _assert_non_negative_finite(mode_metrics.throughput_rps)
        assert mode_metrics.staleness_max_ms >= mode_metrics.staleness_p95_ms
        assert mode_metrics.staleness_p95_ms >= mode_metrics.staleness_p50_ms


def test_version_monotonicity_in_modes_and_ttl_expiry_refreshes() -> None:
    tier = run_tier(25, source_latency_ms=1.0, cache_ttl_ms=200.0)
    assert tier.baseline.versions_monotonic is True
    assert tier.shared.versions_monotonic is True

    source = SimulatedWorldSource(source_latency_ms=0.0)
    cache = SharedWorldStateCache(source=source, ttl_ms=5.0)
    versions: list[int] = []
    for _ in range(4):
        snap = cache.read()
        versions.append(snap.version)
        time.sleep(0.01)

    assert len(versions) == 4
    assert all(curr >= prev for prev, curr in itertools.pairwise(versions))
    assert versions[-1] > versions[0]


@pytest.mark.parametrize("provenance", VALID_PROVENANCES)
def test_provenance_accepts_canonical_values(provenance: str) -> None:
    report = run_benchmark(
        reader_counts=(4,),
        source_latency_ms=0.5,
        cache_ttl_ms=200.0,
        provenance=provenance,
    )
    assert report.provenance == provenance


@pytest.mark.parametrize("bad_provenance", ["", "fake_run", "production", "test"])
def test_provenance_rejects_invalid_values(bad_provenance: str) -> None:
    with pytest.raises(ValueError, match="invalid provenance"):
        run_benchmark(
            reader_counts=(4,),
            source_latency_ms=0.5,
            cache_ttl_ms=200.0,
            provenance=bad_provenance,
        )


def test_cli_main_writes_valid_json_matching_stdout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_path = tmp_path / "nested" / "world_state_report.json"
    exit_code = main(
        [
            "--readers",
            "10,20",
            "--source-latency-ms",
            "1.0",
            "--provenance",
            "dry_run",
            "--output",
            str(out_path),
        ]
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    assert out_path.exists()
    file_text = out_path.read_text(encoding="utf-8")
    assert captured.out == file_text

    data = json.loads(file_text)
    for key in ("schema_version", "benchmark", "provenance", "tiers", "summary"):
        assert key in data
    assert data["schema_version"] == SCHEMA_VERSION
    assert data["benchmark"] == BENCHMARK_NAME
    assert data["provenance"] == "dry_run"
    assert len(data["tiers"]) == 2
    assert data["summary"]["all_versions_monotonic"] is True


def test_live_runner_wired_world_state_bench_call_path() -> None:
    from fractalpus.crucible_gen4.live_llm_368_v2_runner import (
        run_world_state_read_share_bench,
    )

    data = run_world_state_read_share_bench(
        reader_counts=(10, 20),
        source_latency_ms=1.0,
        cache_ttl_ms=200.0,
        provenance="synthetic_test",
    )
    assert data["benchmark"] == "xl3_world_state_bench"
    assert data["provenance"] == "synthetic_test"
    assert data["summary"]["all_versions_monotonic"] is True
    assert (
        data["summary"]["total_shared_fetches"]
        < data["summary"]["total_baseline_fetches"]
    )
