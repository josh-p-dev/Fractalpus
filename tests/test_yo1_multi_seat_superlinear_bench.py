"""Behavioral tests for YO-1 (#7636) multi-seat superlinear scaling benchmark."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from fractalpus.crucible_gen4 import multi_seat_superlinear_bench as msb
from fractalpus.crucible_gen4 import world_state_bench as wsb


def test_scaling_tiers_produce_dedup_fanout_and_latency() -> None:
    report = msb.run_multi_seat_superlinear_bench(
        seat_tiers=(10, 25, 50, 100),
        frame_count=2,
        tile_count=32,
        dirty_tile_ratio=0.25,
        source_latency_ms=1.0,
        cache_ttl_ms=500.0,
        provenance="synthetic_test",
        is_live_measurement=False,
    )
    assert report.provenance == "synthetic_test"
    assert report.is_live_measurement is False
    assert [t.seat_count for t in report.tiers] == [10, 25, 50, 100]
    assert report.summary["max_seats_tested"] == 100
    assert report.summary["all_tiers_superlinear"] is True
    assert report.summary["all_versions_monotonic"] is True

    for tier in report.tiers:
        assert tier.dirty_tile_dedup_ratio > 0.0
        assert tier.read_share_fanout_roi > 1.0
        assert tier.frame_latency_p50_ms >= 0.0
        assert tier.frame_latency_p95_ms >= tier.frame_latency_p50_ms


def test_fail_closed_provenance_validation() -> None:
    with pytest.raises(ValueError, match="invalid provenance"):
        msb.run_multi_seat_superlinear_bench(seat_tiers=(10,), provenance="bogus")

    with pytest.raises(ValueError, match="is_live_measurement=True"):
        msb.run_multi_seat_superlinear_bench(
            seat_tiers=(10,),
            provenance="live_execution",
            is_live_measurement=False,
        )

    report = msb.run_multi_seat_superlinear_bench(
        seat_tiers=(10,),
        frame_count=1,
        source_latency_ms=0.0,
        provenance="live_execution",
        is_live_measurement=True,
    )
    assert report.provenance == "live_execution"
    assert report.is_live_measurement is True


def test_world_state_bench_wiring_and_cli_delegate(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Existing API remains intact
    existing = wsb.run_benchmark(reader_counts=(10,), source_latency_ms=0.0)
    assert existing.benchmark == wsb.BENCHMARK_NAME

    # New helper delegates cleanly
    delegated = wsb.run_superlinear_seat_bench(
        seat_tiers=(10, 25),
        frame_count=1,
        source_latency_ms=0.0,
        provenance="dry_run",
    )
    assert delegated.benchmark == msb.BENCHMARK_NAME
    assert [t.seat_count for t in delegated.tiers] == [10, 25]

    # CLI --superlinear flag delegates cleanly
    rc = wsb.main(
        ["--superlinear", "--readers", "10,20", "--source-latency-ms", "0.0"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["benchmark"] == msb.BENCHMARK_NAME
    assert payload["summary"]["max_seats_tested"] == 20


def test_json_roundtrip_and_zero_invented_caps() -> None:
    report = msb.run_multi_seat_superlinear_bench(
        seat_tiers=(10, 25),
        frame_count=2,
        source_latency_ms=0.0,
        provenance="synthetic_test",
    )
    roundtripped = json.loads(json.dumps(report.to_dict()))
    assert roundtripped["benchmark"] == msb.BENCHMARK_NAME
    assert roundtripped["schema_version"] == msb.SCHEMA_VERSION
    assert len(roundtripped["tiers"]) == 2

    src = Path(msb.__file__).read_text(encoding="utf-8")
    assert not re.search(r"\b(HARD_CAP_|MAX_WORKERS|MAX_TABS)\b", src)
