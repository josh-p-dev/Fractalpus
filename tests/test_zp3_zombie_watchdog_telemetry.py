"""Behavioral tests for event-driven zombie-task, lease, and heartbeat watchdog telemetry (ZP-3 #7851)."""
from __future__ import annotations

import json
import math
import os
import pathlib
from typing import Any

from fractalpus.supervisor.liveness import (
    check_child_liveness,
    detect_active_background_tasks,
)
from fractalpus.supervisor.zombie_watchdog_telemetry import (
    HEARTBEAT_STATUS_CRASH_RESCUE,
    HEARTBEAT_STATUS_HEALTHY,
    HEARTBEAT_STATUS_INVALID,
    HEARTBEAT_STATUS_MISSING,
    HEARTBEAT_STATUS_STALE,
    LEASE_STATUS_ACTIVE,
    LEASE_STATUS_EXPIRED,
    LEASE_STATUS_INVALID,
    LEASE_STATUS_MISSING,
    TASK_STATUS_ACTIVE,
    TASK_STATUS_FINISHED,
    TASK_STATUS_INVALID,
    TASK_STATUS_ZOMBIE,
    WATCHDOG_SCHEMA_VERSION,
    build_liveness_watchdog_snapshot,
    classify_heartbeat,
    classify_lease_expiry,
    classify_zombie_task,
    emit_watchdog_telemetry,
)


def test_classify_zombie_task_lifecycle_and_edge_cases() -> None:
    now = 1_700_005_000.0

    # Fresh unresolved task is active and not an anomaly.
    fresh = classify_zombie_task("t-fresh", started_at=now - 120.0, now_s=now, max_task_age_s=600.0)
    assert fresh.status == TASK_STATUS_ACTIVE
    assert fresh.is_anomaly is False
    assert fresh.age_s == 120.0

    # Unresolved task older than max_task_age_s is classified as zombie.
    zombie = classify_zombie_task("t-zombie", started_at=now - 900.0, now_s=now, max_task_age_s=600.0)
    assert zombie.status == TASK_STATUS_ZOMBIE
    assert zombie.is_anomaly is True
    assert zombie.age_s == 900.0

    # Finished task is never a zombie even if started long ago.
    done = classify_zombie_task(
        "t-done",
        started_at=now - 10_000.0,
        now_s=now,
        max_task_age_s=600.0,
        finished=True,
    )
    assert done.status == TASK_STATUS_FINISHED
    assert done.is_anomaly is False

    # Future clock skew does not produce a false zombie.
    skewed = classify_zombie_task("t-skew", started_at=now + 60.0, now_s=now, max_task_age_s=600.0)
    assert skewed.status == TASK_STATUS_ACTIVE
    assert skewed.is_anomaly is False
    assert skewed.age_s == 0.0

    # Non-finite and invalid timestamps fail cleanly as invalid.
    assert classify_zombie_task("t-nan", started_at=math.nan, now_s=now).status == TASK_STATUS_INVALID
    assert classify_zombie_task("t-inf", started_at=math.inf, now_s=now).status == TASK_STATUS_INVALID
    assert classify_zombie_task("t-neg", started_at=-5.0, now_s=now).status == TASK_STATUS_INVALID
    assert classify_zombie_task("t-bad-now", started_at=now - 10.0, now_s=math.nan).status == TASK_STATUS_INVALID
    assert (
        classify_zombie_task("t-bad-max", started_at=now - 10.0, now_s=now, max_task_age_s=-1.0).status
        == TASK_STATUS_INVALID
    )


def test_classify_lease_expiry_epoch_iso_missing_and_invalid() -> None:
    now = 1_700_000_000.0

    active = classify_lease_expiry(
        {"lease_id": "lease-a", "lease_expires_at": now + 180.0},
        now_s=now,
    )
    assert active.status == LEASE_STATUS_ACTIVE
    assert active.is_anomaly is False
    assert active.subject_id == "lease-a"
    assert active.detail["remaining_s"] == 180.0

    expired = classify_lease_expiry(
        {"lease_id": "lease-e", "expires_utc": "2023-11-14T22:10:00Z"},
        now_s=now,
    )
    assert expired.status == LEASE_STATUS_EXPIRED
    assert expired.is_anomaly is True
    assert expired.age_s is not None and expired.age_s > 0

    missing = classify_lease_expiry({}, now_s=now)
    assert missing.status == LEASE_STATUS_MISSING
    assert missing.is_anomaly is False

    invalid_nan = classify_lease_expiry(lease_expires_at=math.nan, now_s=now)
    assert invalid_nan.status == LEASE_STATUS_INVALID
    assert invalid_nan.is_anomaly is False

    invalid_str = classify_lease_expiry(lease_expires_at="not-a-timestamp", now_s=now)
    assert invalid_str.status == LEASE_STATUS_INVALID
    assert invalid_str.is_anomaly is False


def test_classify_heartbeat_states_iso_and_clock_skew() -> None:
    now = 1_700_000_000.0

    healthy = classify_heartbeat(now - 30.0, now_s=now, stale_after_s=120.0, crash_rescue_after_s=300.0)
    assert healthy.status == HEARTBEAT_STATUS_HEALTHY
    assert healthy.is_anomaly is False

    stale = classify_heartbeat(now - 150.0, now_s=now, stale_after_s=120.0, crash_rescue_after_s=300.0)
    assert stale.status == HEARTBEAT_STATUS_STALE
    assert stale.is_anomaly is True

    crash = classify_heartbeat("2023-11-14T22:00:00Z", now_s=now, stale_after_s=120.0, crash_rescue_after_s=300.0)
    assert crash.status == HEARTBEAT_STATUS_CRASH_RESCUE
    assert crash.is_anomaly is True

    future = classify_heartbeat(now + 45.0, now_s=now, stale_after_s=120.0, crash_rescue_after_s=300.0)
    assert future.status == HEARTBEAT_STATUS_HEALTHY
    assert future.is_anomaly is False
    assert future.age_s == 0.0

    missing = classify_heartbeat(None, now_s=now)
    assert missing.status == HEARTBEAT_STATUS_MISSING
    assert missing.is_anomaly is False

    assert classify_heartbeat("bad-date", now_s=now).status == HEARTBEAT_STATUS_INVALID
    assert (
        classify_heartbeat(now - 10.0, now_s=now, stale_after_s=300.0, crash_rescue_after_s=100.0).status
        == HEARTBEAT_STATUS_INVALID
    )


def test_build_snapshot_and_fail_open_emitter() -> None:
    now = 1_700_000_000.0
    snapshot = build_liveness_watchdog_snapshot(
        "cid-snap-1",
        tasks=[
            {"task_id": "t-ok", "started_at": now - 60.0, "finished": False},
            {"task_id": "t-z", "started_at": now - 7200.0, "finished": False},
            {"task_id": "t-fin", "started_at": now - 9000.0, "finished": True},
        ],
        lease={"lease_expires_at": now - 10.0},
        heartbeat_at=now - 2000.0,
        now_s=now,
        max_task_age_s=3600.0,
        stale_after_s=300.0,
        crash_rescue_after_s=900.0,
    )
    assert snapshot["schema_version"] == WATCHDOG_SCHEMA_VERSION
    assert snapshot["conversation_id"] == "cid-snap-1"
    assert snapshot["zombie_task_ids"] == ["t-z"]
    assert snapshot["active_task_ids"] == ["t-ok"]
    assert snapshot["finished_task_ids"] == ["t-fin"]
    assert snapshot["lease"]["status"] == LEASE_STATUS_EXPIRED
    assert snapshot["heartbeat"]["status"] == HEARTBEAT_STATUS_CRASH_RESCUE
    assert snapshot["has_anomalies"] is True
    assert snapshot["anomaly_count"] == 3
    assert snapshot["summary_status"] == "crash_rescue"

    captured: list[dict[str, Any]] = []

    def _recording_emitter(**kwargs: Any) -> None:
        captured.append(kwargs)

    ok_receipt = emit_watchdog_telemetry(snapshot, emitter=_recording_emitter, action="unit_check")
    assert ok_receipt["emitted"] is True
    assert ok_receipt["error"] is None
    assert len(captured) == 1
    assert captured[0]["module_name"] == "zombie_watchdog_telemetry"
    assert captured[0]["action"] == "unit_check"
    assert captured[0]["effective"] is True

    def _exploding_emitter(**_kwargs: Any) -> None:
        raise RuntimeError("telemetry backend down")

    fail_receipt = emit_watchdog_telemetry(snapshot, emitter=_exploding_emitter, action="unit_fail")
    assert fail_receipt["emitted"] is False
    assert "RuntimeError:telemetry backend down" in str(fail_receipt["error"])


def test_liveness_detect_active_background_tasks_reports_zombie_telemetry(tmp_path: pathlib.Path) -> None:
    cid = "cid-zombie-bg"
    now = 1_700_010_000.0
    logs_dir = tmp_path / "brain" / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    tx = logs_dir / "transcript.jsonl"

    # Task started 2 hours ago and never finished -> exceeds max_task_age_s=300s.
    old_iso = "2023-11-14T23:00:00Z"  # epoch 1700002800
    tx.write_text(
        json.dumps(
            {
                "type": "ASSISTANT",
                "created_at": old_iso,
                "content": 'Started background task with task id: "bg-stale-1".',
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(tx, (now - 7200.0, now - 7200.0))

    busy, info = detect_active_background_tasks(
        cid,
        brain_roots=[tmp_path],
        active_window_s=120.0,
        max_task_age_s=300.0,
        now_s=now,
    )
    assert busy is False
    wt = info["watchdog_telemetry"]
    assert wt["schema_version"] == WATCHDOG_SCHEMA_VERSION
    assert wt["zombie_task_ids"] == ["bg-stale-1"]
    assert wt["has_anomalies"] is True
    assert wt["summary_status"] == "degraded"


def test_check_child_liveness_merges_shift_card_lease_and_heartbeat(tmp_path: pathlib.Path) -> None:
    cid = "cid-card-watchdog"
    now = 1_700_010_000.0
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)
    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text(
        json.dumps(
            {
                "conversation_id": cid,
                "slot": "l3-test",
                "status": "running",
                "lease_expires_at": now - 45.0,
                "last_heartbeat_at": now - 500.0,
            }
        ),
        encoding="utf-8",
    )

    result = check_child_liveness(
        cid,
        shifts_dir=shifts_dir,
        grace_seconds=180.0,
        max_task_age_s=600.0,
        brain_roots=[tmp_path],
        has_recent_activity_fn=lambda *_a, **_kw: False,
        active_children_fn=lambda *_a, **_kw: [],
        now_s=now,
    )
    # Backward-compatible keys remain intact.
    assert result["busy"] is False
    assert result["reason"] == "idle"
    assert result["active_descendants"] == []

    wt = result["watchdog_telemetry"]
    assert wt["schema_version"] == WATCHDOG_SCHEMA_VERSION
    assert wt["lease"]["status"] == LEASE_STATUS_EXPIRED
    assert wt["heartbeat"]["status"] == HEARTBEAT_STATUS_CRASH_RESCUE
    assert wt["has_anomalies"] is True
    assert wt["summary_status"] == "crash_rescue"
