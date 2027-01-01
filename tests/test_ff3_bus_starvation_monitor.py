"""Behavioral and invariant tests for FF-3 #8928 bus starvation monitor."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.telemetry_cells.bus_starvation_monitor import (
    BusChannelSample,
    evaluate_bus_starvation,
    starvation_report_to_otlp_metrics,
)
from fractalpus.telemetry_cells.otlp_fleet_exporter import (
    build_otlp_resource_metrics,
    bus_starvation_to_otlp_metrics,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_MONITOR_PATH = _REPO_ROOT / "fractalpus" / "telemetry_cells" / "bus_starvation_monitor.py"
_ETA_TOKEN_RE = re.compile(r"\beta\b", re.IGNORECASE)


def _assert_no_eta_tokens(obj: object) -> None:
    serialized = json.dumps(obj, sort_keys=True)
    assert not _ETA_TOKEN_RE.search(serialized), f"Unexpected forbidden token in: {serialized}"


def test_healthy_multi_channel_fleet() -> None:
    fixed_now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    samples = [
        BusChannelSample(
            channel="alpha",
            dispatch_latencies_ms=(10.0, 20.0, 30.0, 40.0, 50.0),
            oldest_unacked_age_s=2.0,
            unacked_count=1,
            consumer_id="worker-a",
        ),
        BusChannelSample(
            channel="beta",
            dispatch_latencies_ms=(5.0, 15.0, 25.0),
            oldest_unacked_age_s=0.0,
            unacked_count=0,
        ),
    ]
    report = evaluate_bus_starvation(
        samples,
        age_threshold_s=30.0,
        latency_p99_threshold_ms=100.0,
        now=fixed_now,
    )
    assert report.starved is False
    assert report.starved_channels == ()
    assert report.evaluated_at == "2027-01-01T12:00:00+00:00"
    assert len(report.channels) == 2

    alpha = report.channels[0]
    assert alpha.channel == "alpha"
    assert alpha.sample_count == 5
    assert alpha.p50_ms == pytest.approx(30.0)
    assert alpha.p95_ms == pytest.approx(48.0)
    assert alpha.p99_ms == pytest.approx(49.6)
    assert alpha.starved is False
    assert alpha.reasons == ()
    assert alpha.consumer_id == "worker-a"

    _assert_no_eta_tokens(report.to_dict())


def test_single_channel_starvation_isolation() -> None:
    samples = [
        BusChannelSample(
            channel=f"fast-{i}",
            dispatch_latencies_ms=(1.0, 2.0, 3.0),
            oldest_unacked_age_s=0.5,
            unacked_count=1,
        )
        for i in range(5)
    ]
    samples.append(
        BusChannelSample(
            channel="stuck-ch",
            dispatch_latencies_ms=(12.0, 18.0, 25.0),
            oldest_unacked_age_s=45.0,
            unacked_count=7,
            consumer_id="consumer-stuck",
        )
    )

    report = evaluate_bus_starvation(samples, age_threshold_s=30.0)
    assert report.starved is True
    assert report.starved_channels == ("stuck-ch",)

    by_name = {ch.channel: ch for ch in report.channels}
    for i in range(5):
        assert by_name[f"fast-{i}"].starved is False
        assert by_name[f"fast-{i}"].reasons == ()

    stuck = by_name["stuck-ch"]
    assert stuck.starved is True
    assert stuck.reasons == ("unacked_age_exceeded",)
    assert stuck.oldest_unacked_age_s == 45.0
    assert stuck.unacked_count == 7
    assert stuck.consumer_id == "consumer-stuck"


def test_p99_latency_threshold_breach() -> None:
    samples = [
        BusChannelSample(
            channel="steady",
            dispatch_latencies_ms=(5.0, 10.0, 15.0, 20.0),
            oldest_unacked_age_s=1.0,
            unacked_count=1,
        ),
        BusChannelSample(
            channel="spiky",
            dispatch_latencies_ms=(5.0, 10.0, 15.0, 500.0),
            oldest_unacked_age_s=1.0,
            unacked_count=1,
        ),
    ]
    report = evaluate_bus_starvation(
        samples,
        age_threshold_s=30.0,
        latency_p99_threshold_ms=250.0,
    )
    assert report.starved is True
    assert report.starved_channels == ("spiky",)

    by_name = {ch.channel: ch for ch in report.channels}
    assert by_name["steady"].starved is False
    assert by_name["spiky"].starved is True
    assert by_name["spiky"].reasons == ("p99_latency_exceeded",)


def test_edge_cases_and_validation() -> None:
    empty_report = evaluate_bus_starvation([])
    assert empty_report.starved is False
    assert empty_report.channels == ()
    assert empty_report.starved_channels == ()

    single_sample = BusChannelSample(
        channel="solo",
        dispatch_latencies_ms=(42.5,),
        oldest_unacked_age_s=99.0,
        unacked_count=0,
    )
    naive_now = datetime(2027, 1, 1, 10, 0, 0)
    single_report = evaluate_bus_starvation([single_sample], now=naive_now)
    assert single_report.evaluated_at == "2027-01-01T10:00:00+00:00"
    solo = single_report.channels[0]
    assert solo.p50_ms == pytest.approx(42.5)
    assert solo.p95_ms == pytest.approx(42.5)
    assert solo.p99_ms == pytest.approx(42.5)
    assert solo.starved is False

    offset_now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    offset_report = evaluate_bus_starvation([], now=offset_now)
    assert offset_report.evaluated_at == "2027-01-01T10:00:00+00:00"

    with pytest.raises(ValueError, match="age_threshold_s"):
        evaluate_bus_starvation([], age_threshold_s=-1.0)
    with pytest.raises(ValueError, match="latency_p99_threshold_ms"):
        evaluate_bus_starvation([], latency_p99_threshold_ms=-0.5)
    with pytest.raises(ValueError, match="oldest_unacked_age_s"):
        BusChannelSample(channel="bad-age", oldest_unacked_age_s=-2.0)
    with pytest.raises(ValueError, match="dispatch_latencies_ms"):
        BusChannelSample(channel="bad-lat", dispatch_latencies_ms=(-1.0,))
    with pytest.raises(ValueError, match="unacked_count"):
        BusChannelSample(channel="bad-count", unacked_count=-1)


def test_otlp_wiring_end_to_end_and_zero_eta() -> None:
    report = evaluate_bus_starvation(
        [
            BusChannelSample(
                channel="ok-ch",
                dispatch_latencies_ms=(2.0, 4.0, 6.0),
                oldest_unacked_age_s=1.0,
                unacked_count=1,
            ),
            BusChannelSample(
                channel="starved-ch",
                dispatch_latencies_ms=(10.0, 20.0, 30.0),
                oldest_unacked_age_s=60.0,
                unacked_count=3,
                consumer_id="worker-9",
            ),
        ],
        age_threshold_s=30.0,
    )
    raw_metrics = starvation_report_to_otlp_metrics(report)
    assert raw_metrics == report.to_otlp_metrics()

    points = bus_starvation_to_otlp_metrics(report)
    payload = build_otlp_resource_metrics(points, timestamp_ns=1_700_000_000_000_000_000)

    metric_entries = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    names = [m["name"] for m in metric_entries]
    assert "fractalpus.bus.latency.p50_ms" in names
    assert "fractalpus.bus.latency.p95_ms" in names
    assert "fractalpus.bus.latency.p99_ms" in names
    assert "fractalpus.bus.queue.oldest_unacked_age_s" in names
    assert "fractalpus.bus.queue.unacked_count" in names
    assert "fractalpus.bus.channel.starved" in names
    assert "fractalpus.bus.starved_channels.count" in names

    summary_metric = next(
        m for m in metric_entries if m["name"] == "fractalpus.bus.starved_channels.count"
    )
    assert summary_metric["gauge"]["dataPoints"][0]["asInt"] == "1"

    _assert_no_eta_tokens(report.to_dict())
    _assert_no_eta_tokens(raw_metrics)
    _assert_no_eta_tokens(payload)


def test_python_310_datetime_utc_compat() -> None:
    source = _MONITOR_PATH.read_text(encoding="utf-8")
    assert "from datetime import UTC" not in source
    assert "datetime.UTC" not in source
