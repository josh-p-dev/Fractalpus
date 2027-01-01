"""Behavioral and adversarial tests for FA-2 cross-workspace effectiveness drift monitor."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.smartscripts.store_gc import run_store_gc
from fractalpus.smartscripts_cells.effectiveness_drift_monitor import (
    ACTION_NONE,
    ACTION_QUARANTINE,
    ACTION_RECOMPILE,
    DRIFT_SAMPLES_FILENAME,
    STATUS_DRIFTED,
    STATUS_INSUFFICIENT_SAMPLES,
    STATUS_INVALID_INPUT,
    STATUS_OK,
    PackExecutionSample,
    evaluate_effectiveness_drift,
    load_drift_samples_from_store,
    normalize_timestamp_utc,
)


def _sample(
    workspace_id: str,
    pack_id: str,
    *,
    success: bool = True,
    latency_ms: float = 100.0,
    token_savings_delta: float = 50.0,
    timestamp_utc: datetime | None = None,
) -> PackExecutionSample:
    return PackExecutionSample(
        workspace_id=workspace_id,
        pack_id=pack_id,
        success=success,
        latency_ms=latency_ms,
        token_savings_delta=token_savings_delta,
        timestamp_utc=timestamp_utc or datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
    )


def test_stable_cross_workspace_samples_report_ok() -> None:
    baseline = [
        _sample("ws-a", "pack-1", success=True, latency_ms=100.0, token_savings_delta=40.0),
        _sample("ws-a", "pack-1", success=True, latency_ms=105.0, token_savings_delta=45.0),
        _sample("ws-b", "pack-2", success=True, latency_ms=200.0, token_savings_delta=60.0),
        _sample("ws-b", "pack-2", success=True, latency_ms=210.0, token_savings_delta=55.0),
    ]
    recent = [
        _sample("ws-a", "pack-1", success=True, latency_ms=102.0, token_savings_delta=42.0),
        _sample("ws-a", "pack-1", success=True, latency_ms=108.0, token_savings_delta=46.0),
        _sample("ws-b", "pack-2", success=True, latency_ms=198.0, token_savings_delta=62.0),
        _sample("ws-b", "pack-2", success=True, latency_ms=215.0, token_savings_delta=58.0),
    ]

    report = evaluate_effectiveness_drift(baseline, recent, min_samples_per_window=3)

    assert report.status == STATUS_OK
    assert report.drifted is False
    assert report.recommended_action == ACTION_NONE
    assert report.affected_pack_ids == ()
    assert report.invalid_sample_count == 0
    assert report.baseline_sample_count == 4
    assert report.recent_sample_count == 4
    assert set(report.workspace_deltas) == {"ws-a", "ws-b"}
    assert all(not delta.drifted for delta in report.workspace_deltas.values())

    encoded = json.dumps(report.to_dict(), allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["status"] == STATUS_OK
    assert decoded["drifted"] is False


def test_moderate_success_rate_drop_single_workspace_recommends_recompile() -> None:
    baseline = [
        _sample("ws-a", "pack-1", success=True) for _ in range(10)
    ] + [
        _sample("ws-b", "pack-2", success=True) for _ in range(4)
    ]
    recent = (
        [_sample("ws-a", "pack-1", success=True) for _ in range(8)]
        + [_sample("ws-a", "pack-1", success=False) for _ in range(2)]
        + [_sample("ws-b", "pack-2", success=True) for _ in range(4)]
    )

    report = evaluate_effectiveness_drift(baseline, recent, min_samples_per_window=3)

    assert report.status == STATUS_DRIFTED
    assert report.drifted is True
    assert report.recommended_action == ACTION_RECOMPILE
    assert report.affected_pack_ids == ("pack-1",)
    ws_a = report.workspace_deltas["ws-a"]
    assert ws_a.drifted is True
    assert ws_a.baseline_success_rate == pytest.approx(1.0)
    assert ws_a.recent_success_rate == pytest.approx(0.8)
    assert ws_a.success_rate_delta == pytest.approx(-0.2)
    assert report.workspace_deltas["ws-b"].drifted is False


def test_moderate_success_rate_drop_across_multiple_workspaces_recommends_quarantine() -> None:
    baseline = [
        *(_sample("ws-a", "pack-shared", success=True) for _ in range(10)),
        *(_sample("ws-b", "pack-shared", success=True) for _ in range(10)),
    ]
    recent = [
        *(_sample("ws-a", "pack-shared", success=True) for _ in range(8)),
        *(_sample("ws-a", "pack-shared", success=False) for _ in range(2)),
        *(_sample("ws-b", "pack-shared", success=True) for _ in range(8)),
        *(_sample("ws-b", "pack-shared", success=False) for _ in range(2)),
    ]

    report = evaluate_effectiveness_drift(baseline, recent, min_samples_per_window=3)

    assert report.status == STATUS_DRIFTED
    assert report.drifted is True
    assert report.recommended_action == ACTION_QUARANTINE
    assert report.affected_pack_ids == ("pack-shared",)


def test_severe_success_rate_drop_recommends_quarantine() -> None:
    baseline = [_sample("ws-a", "pack-1", success=True) for _ in range(5)]
    recent = [
        _sample("ws-a", "pack-1", success=True),
        _sample("ws-a", "pack-1", success=False),
        _sample("ws-a", "pack-1", success=False),
        _sample("ws-a", "pack-1", success=False),
        _sample("ws-a", "pack-1", success=False),
    ]

    report = evaluate_effectiveness_drift(baseline, recent, min_samples_per_window=3)

    assert report.status == STATUS_DRIFTED
    assert report.drifted is True
    assert report.recommended_action == ACTION_QUARANTINE
    assert "pack-1" in report.affected_pack_ids


def test_p95_latency_spike_alone_triggers_recompile() -> None:
    baseline = [
        _sample("ws-a", "pack-lat", latency_ms=100.0),
        _sample("ws-a", "pack-lat", latency_ms=110.0),
        _sample("ws-a", "pack-lat", latency_ms=120.0),
        _sample("ws-a", "pack-lat", latency_ms=130.0),
    ]
    recent = [
        _sample("ws-a", "pack-lat", latency_ms=100.0),
        _sample("ws-a", "pack-lat", latency_ms=110.0),
        _sample("ws-a", "pack-lat", latency_ms=120.0),
        _sample("ws-a", "pack-lat", latency_ms=300.0),
    ]

    report = evaluate_effectiveness_drift(baseline, recent, min_samples_per_window=3)

    assert report.status == STATUS_DRIFTED
    assert report.drifted is True
    assert report.recommended_action == ACTION_RECOMPILE
    assert report.affected_pack_ids == ("pack-lat",)
    assert report.workspace_deltas["ws-a"].p95_latency_ratio > 1.5


def test_zero_baseline_latency_spike_is_json_safe() -> None:
    baseline = [_sample("ws-a", "pack-0", latency_ms=0.0) for _ in range(3)]
    recent = [_sample("ws-a", "pack-0", latency_ms=25.0) for _ in range(3)]

    report = evaluate_effectiveness_drift(baseline, recent, min_samples_per_window=3)

    assert report.status == STATUS_DRIFTED
    assert report.drifted is True
    assert math.isinf(report.workspace_deltas["ws-a"].p95_latency_ratio)
    encoded = json.dumps(report.to_dict(), allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["workspace_deltas"]["ws-a"]["p95_latency_ratio"] is None


def test_token_savings_regression_alone_triggers_recompile() -> None:
    baseline = [
        _sample("ws-a", "pack-tok", token_savings_delta=100.0) for _ in range(4)
    ]
    recent = [
        _sample("ws-a", "pack-tok", token_savings_delta=70.0) for _ in range(4)
    ]

    report = evaluate_effectiveness_drift(baseline, recent, min_samples_per_window=3)

    assert report.status == STATUS_DRIFTED
    assert report.drifted is True
    assert report.recommended_action == ACTION_RECOMPILE
    assert report.affected_pack_ids == ("pack-tok",)
    assert report.workspace_deltas["ws-a"].token_savings_delta == pytest.approx(-120.0)


@pytest.mark.parametrize(
    ("baseline", "recent"),
    [
        ([], []),
        ([_sample("ws-a", "p1"), _sample("ws-a", "p1")], [_sample("ws-a", "p1")] * 3),
        ([_sample("ws-a", "p1")] * 3, [_sample("ws-a", "p1")]),
    ],
)
def test_insufficient_samples_fails_closed(
    baseline: list[PackExecutionSample],
    recent: list[PackExecutionSample],
) -> None:
    report = evaluate_effectiveness_drift(baseline, recent, min_samples_per_window=3)

    assert report.status == STATUS_INSUFFICIENT_SAMPLES
    assert report.status != STATUS_OK
    assert report.drifted is False
    assert report.recommended_action == ACTION_NONE


@pytest.mark.parametrize(
    "bad_sample",
    [
        _sample("ws-a", "p1", latency_ms=float("nan")),
        _sample("ws-a", "p1", latency_ms=float("inf")),
        _sample("ws-a", "p1", latency_ms=-1.0),
        _sample("ws-a", "p1", token_savings_delta=float("inf")),
        _sample("ws-a", "p1", token_savings_delta=float("-inf")),
        _sample("ws-a", "p1", token_savings_delta=float("nan")),
        _sample("", "p1"),
        _sample("   ", "p1"),
        _sample("ws-a", ""),
        PackExecutionSample(
            workspace_id="ws-a",
            pack_id="p1",
            success=1,  # type: ignore[arg-type]
            latency_ms=10.0,
            token_savings_delta=5.0,
            timestamp_utc=datetime(2026, 5, 1, tzinfo=timezone.utc),
        ),
        {
            "workspace_id": "ws-a",
            "pack_id": "p1",
            "success": True,
            "latency_ms": 10.0,
            "token_savings_delta": 5.0,
            "timestamp_utc": "not-a-timestamp",
        },
        {
            "workspace_id": "ws-a",
            "pack_id": "p1",
            "success": True,
            "latency_ms": 10.0,
            "token_savings_delta": 5.0,
            "timestamp_utc": None,
        },
        {"corrupt": True},
        "not-a-sample",
    ],
)
def test_corrupt_samples_fail_closed_invalid_input(bad_sample: object) -> None:
    valid = [_sample("ws-a", "p1") for _ in range(3)]
    report = evaluate_effectiveness_drift(valid, [bad_sample, *valid], min_samples_per_window=3)

    assert report.status == STATUS_INVALID_INPUT
    assert report.drifted is False
    assert report.recommended_action == ACTION_NONE
    assert report.invalid_sample_count == 1
    assert report.reasons


def test_invalid_thresholds_fail_closed() -> None:
    valid = [_sample("ws-a", "p1") for _ in range(3)]
    report = evaluate_effectiveness_drift(valid, valid, min_samples_per_window=0)
    assert report.status == STATUS_INVALID_INPUT
    assert report.drifted is False


def test_timezone_normalization_uses_timezone_utc() -> None:
    naive = datetime(2026, 5, 1, 12, 0, 0)
    offset = datetime(2026, 5, 1, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    iso_z = "2026-05-01T12:00:00Z"

    norm_naive = normalize_timestamp_utc(naive)
    norm_offset = normalize_timestamp_utc(offset)
    norm_iso = normalize_timestamp_utc(iso_z)

    assert norm_naive == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert norm_offset == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert norm_iso == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert norm_naive.tzinfo is timezone.utc
    assert norm_offset.tzinfo is timezone.utc
    assert normalize_timestamp_utc("") is None
    assert normalize_timestamp_utc(123456) is None


def test_disjoint_workspaces_fallback_still_detects_drift() -> None:
    baseline = [_sample("ws-old", "pack-x", success=True) for _ in range(4)]
    recent = [_sample("ws-new", "pack-x", success=False) for _ in range(4)]

    report = evaluate_effectiveness_drift(baseline, recent, min_samples_per_window=3)

    assert report.status == STATUS_DRIFTED
    assert report.drifted is True
    assert report.recommended_action == ACTION_QUARANTINE
    assert "__overall__" in report.workspace_deltas
    assert report.affected_pack_ids == ("pack-x",)


def test_load_drift_samples_from_store_handles_missing_valid_and_corrupt(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()

    # Missing file
    b, r, errs = load_drift_samples_from_store(store)
    assert (b, r, errs) == ([], [], [])

    # Corrupt JSON
    samples_file = store / DRIFT_SAMPLES_FILENAME
    samples_file.write_text("{bad json", encoding="utf-8")
    _, _, errs = load_drift_samples_from_store(store)
    assert errs

    # Valid JSON
    payload = {
        "baseline": [
            {
                "workspace_id": "ws-a",
                "pack_id": "p1",
                "success": True,
                "latency_ms": 50.0,
                "token_savings_delta": 20.0,
                "timestamp_utc": "2026-05-01T00:00:00Z",
            }
        ]
        * 3,
        "recent": [
            {
                "workspace_id": "ws-a",
                "pack_id": "p1",
                "success": True,
                "latency_ms": 52.0,
                "token_savings_delta": 22.0,
                "timestamp_utc": "2026-05-02T00:00:00Z",
            }
        ]
        * 3,
    }
    samples_file.write_text(json.dumps(payload), encoding="utf-8")
    b, r, errs = load_drift_samples_from_store(store)
    assert not errs
    assert len(b) == 3
    assert len(r) == 3


def test_run_store_gc_integrates_effectiveness_drift_healthy_and_drifted(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()

    baseline = [_sample("ws-a", "pack-int", success=True, latency_ms=100.0) for _ in range(4)]
    healthy_recent = [_sample("ws-a", "pack-int", success=True, latency_ms=105.0) for _ in range(4)]
    drifted_recent = [
        _sample("ws-a", "pack-int", success=False, latency_ms=105.0) for _ in range(4)
    ]

    ok_res = run_store_gc(
        store,
        rebuild_index=False,
        drift_baseline_samples=baseline,
        drift_recent_samples=healthy_recent,
    )
    assert ok_res["ok"] is True
    assert ok_res["effectiveness_drift"]["status"] == STATUS_OK
    assert ok_res["effectiveness_drift"]["drifted"] is False

    drift_res = run_store_gc(
        store,
        rebuild_index=False,
        drift_baseline_samples=baseline,
        drift_recent_samples=drifted_recent,
    )
    assert drift_res["ok"] is True
    assert drift_res["effectiveness_drift"]["status"] == STATUS_DRIFTED
    assert drift_res["effectiveness_drift"]["drifted"] is True
    assert drift_res["effectiveness_drift"]["recommended_action"] == ACTION_QUARANTINE
    assert drift_res["effectiveness_drift"]["affected_pack_ids"] == ["pack-int"]

    # Check store-file loading path
    payload = {
        "baseline": [
            {
                "workspace_id": "ws-a",
                "pack_id": "pack-file",
                "success": True,
                "latency_ms": 80.0,
                "token_savings_delta": 30.0,
                "timestamp_utc": "2026-05-01T00:00:00Z",
            }
        ]
        * 3,
        "recent": [
            {
                "workspace_id": "ws-a",
                "pack_id": "pack-file",
                "success": True,
                "latency_ms": 200.0,
                "token_savings_delta": 30.0,
                "timestamp_utc": "2026-05-02T00:00:00Z",
            }
        ]
        * 3,
    }
    (store / DRIFT_SAMPLES_FILENAME).write_text(json.dumps(payload), encoding="utf-8")
    file_res = run_store_gc(store, rebuild_index=False, check_effectiveness_drift=True)
    assert file_res["effectiveness_drift"]["status"] == STATUS_DRIFTED
    assert file_res["effectiveness_drift"]["recommended_action"] == ACTION_RECOMPILE
    assert file_res["effectiveness_drift"]["affected_pack_ids"] == ["pack-file"]
