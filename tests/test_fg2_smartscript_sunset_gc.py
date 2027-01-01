"""Behavioral and adversarial tests for FG-2 #8927 SmartScript sunset GC."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.smartscripts_cells.effectiveness_drift_monitor import (
    evaluate_effectiveness_drift,
    plan_drift_sunset_gc,
)
from fractalpus.smartscripts_cells.smartscript_sunset_gc import (
    STATE_ACTIVE,
    STATE_DEPRECATED,
    STATE_SUNSET_RECLAIMED,
    STATUS_INVALID_INPUT,
    STATUS_OK,
    SmartScriptLifecycleRecord,
    plan_smartscript_sunset_gc,
    write_sunset_gc_receipt_atomic,
)


def _utc(year: int, month: int, day: int, hour: int = 0) -> datetime:
    return datetime(year, month, day, hour, tzinfo=timezone.utc)


def test_healthy_packs_remain_untouched() -> None:
    now = _utc(2027, 1, 10, 12)
    records = [
        SmartScriptLifecycleRecord(pack_id="pack-alpha", state=STATE_ACTIVE),
        SmartScriptLifecycleRecord(pack_id="pack-beta", state=STATE_ACTIVE, pinned=True),
    ]
    plan = plan_smartscript_sunset_gc(records, now_utc=now)
    assert plan.status == STATUS_OK
    assert plan.deprecated_pack_ids == ()
    assert plan.reclaimed_pack_ids == ()
    assert plan.recovered_pack_ids == ()
    assert plan.receipt is None
    assert all(not d.changed for d in plan.decisions)


def test_pinned_packs_immune_past_grace_window() -> None:
    now = _utc(2027, 1, 20)
    records = [
        SmartScriptLifecycleRecord(
            pack_id="pinned-core",
            state=STATE_DEPRECATED,
            pinned=True,
            deprecated_at_utc=_utc(2027, 1, 1),
            sunset_at_utc=_utc(2027, 1, 8),
        ),
        SmartScriptLifecycleRecord(
            pack_id="pinned-active",
            state=STATE_ACTIVE,
            pinned=True,
        ),
    ]
    plan = plan_smartscript_sunset_gc(
        records,
        drifted_pack_ids=("pinned-core", "pinned-active"),
        zero_usage_pack_ids=("pinned-core",),
        now_utc=now,
    )
    assert plan.status == STATUS_OK
    assert plan.deprecated_pack_ids == ()
    assert plan.reclaimed_pack_ids == ()
    assert plan.protected_pinned_pack_ids == ("pinned-active", "pinned-core")
    assert all(not d.changed for d in plan.decisions)
    assert plan.receipt is not None
    assert plan.receipt.reclaimed_pack_ids == ()


def test_newly_degraded_pack_transitions_to_deprecated_with_sunset_timestamp() -> None:
    now = _utc(2027, 1, 10, 8)
    grace = timedelta(days=5)
    records = [SmartScriptLifecycleRecord(pack_id="flaky-pack", state=STATE_ACTIVE)]
    plan = plan_smartscript_sunset_gc(
        records,
        drifted_pack_ids=("flaky-pack",),
        now_utc=now,
        grace_window=grace,
    )
    assert plan.status == STATUS_OK
    assert plan.deprecated_pack_ids == ("flaky-pack",)
    assert plan.reclaimed_pack_ids == ()
    updated = plan.updated_records[0]
    assert updated.state == STATE_DEPRECATED
    assert updated.deprecated_at_utc == now
    assert updated.sunset_at_utc == now + grace


def test_grace_window_active_prevents_reclamation() -> None:
    now = _utc(2027, 1, 12)
    sunset = _utc(2027, 1, 15)
    records = [
        SmartScriptLifecycleRecord(
            pack_id="waiting-pack",
            state=STATE_DEPRECATED,
            deprecated_at_utc=_utc(2027, 1, 8),
            sunset_at_utc=sunset,
        )
    ]
    plan = plan_smartscript_sunset_gc(
        records,
        zero_usage_pack_ids=("waiting-pack",),
        now_utc=now,
    )
    assert plan.status == STATUS_OK
    assert plan.reclaimed_pack_ids == ()
    assert plan.updated_records[0].state == STATE_DEPRECATED
    assert plan.decisions[0].changed is False


def test_expired_non_pinned_pack_reclaimed_with_receipt() -> None:
    now = _utc(2027, 1, 20)
    sunset = _utc(2027, 1, 15)
    records = [
        SmartScriptLifecycleRecord(
            pack_id="stale-pack",
            state=STATE_DEPRECATED,
            deprecated_at_utc=_utc(2027, 1, 8),
            sunset_at_utc=sunset,
        )
    ]
    plan = plan_smartscript_sunset_gc(
        records,
        drifted_pack_ids=("stale-pack",),
        now_utc=now,
    )
    assert plan.status == STATUS_OK
    assert plan.reclaimed_pack_ids == ("stale-pack",)
    assert plan.updated_records[0].state == STATE_SUNSET_RECLAIMED
    assert plan.receipt is not None
    assert plan.receipt.reclaimed_pack_ids == ("stale-pack",)
    assert "grace_window_expired" in plan.receipt.reasons_by_pack["stale-pack"]


def test_healthy_deprecated_pack_recovers_to_active() -> None:
    now = _utc(2027, 1, 20)
    records = [
        SmartScriptLifecycleRecord(
            pack_id="recovered-pack",
            state=STATE_DEPRECATED,
            deprecated_at_utc=_utc(2027, 1, 1),
            sunset_at_utc=_utc(2027, 1, 8),
        )
    ]
    plan = plan_smartscript_sunset_gc(records, now_utc=now)
    assert plan.status == STATUS_OK
    assert plan.reclaimed_pack_ids == ()
    assert plan.recovered_pack_ids == ("recovered-pack",)
    assert plan.updated_records[0].state == STATE_ACTIVE
    assert plan.updated_records[0].sunset_at_utc is None


def test_atomic_receipt_write_round_trip(tmp_path: Path) -> None:
    now = _utc(2027, 1, 20)
    records = [
        SmartScriptLifecycleRecord(
            pack_id="stale-pack",
            state=STATE_DEPRECATED,
            deprecated_at_utc=_utc(2027, 1, 8),
            sunset_at_utc=_utc(2027, 1, 15),
        )
    ]
    plan = plan_smartscript_sunset_gc(records, zero_usage_pack_ids=("stale-pack",), now_utc=now)
    assert plan.receipt is not None
    dest = tmp_path / "sunset_gc_receipt.json"
    written = write_sunset_gc_receipt_atomic(plan.receipt, dest)
    assert written == dest
    assert dest.is_file()
    leftovers = list(tmp_path.glob("*.tmp"))
    assert leftovers == []
    payload = json.loads(dest.read_text(encoding="utf-8"))
    assert payload["reclaimed_pack_ids"] == ["stale-pack"]
    assert payload["schema_version"] == "1.0"


def test_effectiveness_drift_monitor_wiring() -> None:
    now = _utc(2027, 1, 20)
    baseline = [
        {
            "workspace_id": "ws-a",
            "pack_id": "drifted-pack",
            "success": True,
            "latency_ms": 10.0,
            "token_savings_delta": 50.0,
            "timestamp_utc": "2027-01-01T00:00:00Z",
        }
        for _ in range(4)
    ]
    recent = [
        {
            "workspace_id": "ws-a",
            "pack_id": "drifted-pack",
            "success": False,
            "latency_ms": 100.0,
            "token_savings_delta": 5.0,
            "timestamp_utc": "2027-01-19T00:00:00Z",
        }
        for _ in range(4)
    ]
    report = evaluate_effectiveness_drift(baseline, recent)
    assert report.drifted is True
    plan = plan_drift_sunset_gc(
        report,
        [SmartScriptLifecycleRecord(pack_id="drifted-pack", state=STATE_ACTIVE)],
        now_utc=now,
    )
    assert plan.status == STATUS_OK
    assert plan.deprecated_pack_ids == ("drifted-pack",)


def test_fail_closed_invalid_inputs_and_timezone_normalization() -> None:
    bad_grace = plan_smartscript_sunset_gc([], grace_window=timedelta(seconds=-1))
    assert bad_grace.status == STATUS_INVALID_INPUT

    bad_ts = plan_smartscript_sunset_gc([], now_utc="not-a-timestamp")
    assert bad_ts.status == STATUS_INVALID_INPUT

    bad_state = plan_smartscript_sunset_gc([{"pack_id": "p1", "state": "bogus"}])
    assert bad_state.status == STATUS_INVALID_INPUT

    naive_now = datetime(2027, 1, 10, 12, 0)
    plan_naive = plan_smartscript_sunset_gc(
        [SmartScriptLifecycleRecord(pack_id="p1", state=STATE_ACTIVE)],
        drifted_pack_ids=("p1",),
        now_utc=naive_now,
    )
    assert plan_naive.status == STATUS_OK
    assert plan_naive.evaluated_at_utc == datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)

    plus_two = timezone(timedelta(hours=2))
    aware_non_utc = datetime(2027, 1, 10, 14, 0, tzinfo=plus_two)
    plan_aware = plan_smartscript_sunset_gc(
        [SmartScriptLifecycleRecord(pack_id="p1", state=STATE_ACTIVE)],
        drifted_pack_ids=("p1",),
        now_utc=aware_non_utc,
    )
    assert plan_aware.status == STATUS_OK
    assert plan_aware.evaluated_at_utc == datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
