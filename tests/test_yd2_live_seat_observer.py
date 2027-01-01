"""Behavioral tests for YD-2 live multi-seat proof observer and RSI HUD snapshots."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.rsi_cockpit.live_proof_observer import observe_live_rsi_proof
from fractalpus.rsi_cockpit.live_seat_observer import (
    STAGE_B_ISSUE,
    STAGE_B_STATUS,
    observe_live_seat_receipts,
    render_seat_hud_summary,
)


def test_honesty_ladder_never_inflates_unit_to_live() -> None:
    receipts = [
        {"seat_id": "seat-a", "honesty_tier": "unit_verified", "live_verified": True},
        {"seat_id": "seat-b", "honesty_tier": "unit_verified"},
        {"seat_id": "seat-c", "honesty_tier": "live_verified"},
        {"seat_id": "seat-d", "status": "failed"},
    ]
    snap = observe_live_seat_receipts(receipts, observed_utc="2026-12-31T00:00:00Z")
    assert snap.seats_total == 4
    assert snap.live_verified_count == 1
    assert snap.unit_verified_count == 2
    assert snap.failed_count == 1
    assert snap.honesty_verdict == "failed"
    assert snap.stage_b_issue == STAGE_B_ISSUE
    assert snap.stage_b_status == STAGE_B_STATUS


def test_tier_b_pause_tracking_pending_and_resolved() -> None:
    receipts = [
        {
            "seat_id": "seat-1",
            "honesty_tier": "live_verified",
            "tier_b_pauses": [
                {"category": "payment", "status": "pending"},
                {"category": "login", "resolved": True},
            ],
        },
        {
            "seat_id": "seat-2",
            "honesty_tier": "live_verified",
            "tier_b_events": [
                {"type": "external_post", "status": "pending"},
                {"type": "destructive_mutation", "status": "approved"},
            ],
        },
    ]
    snap = observe_live_seat_receipts(receipts, observed_utc="2026-12-31T00:00:00Z")
    assert snap.tier_b_pauses.total_events == 4
    assert snap.tier_b_pauses.pending_count == 2
    assert snap.tier_b_pauses.resolved_count == 2
    assert snap.tier_b_pauses.by_category["payments"] == 1
    assert snap.tier_b_pauses.by_category["auth_challenge"] == 1
    assert snap.tier_b_pauses.by_category["external_posts"] == 1
    assert snap.tier_b_pauses.by_category["destructive_mutations"] == 1


def test_parity_health_missing_and_degraded_not_fabricated_green() -> None:
    missing_snap = observe_live_seat_receipts(
        [{"seat_id": "seat-1", "honesty_tier": "live_verified"}],
        observed_utc="2026-12-31T00:00:00Z",
    )
    assert missing_snap.parity_health.status == "missing"
    assert missing_snap.parity_health.seats_missing == 1

    degraded_snap = observe_live_seat_receipts(
        [
            {"seat_id": "seat-1", "honesty_tier": "live_verified", "parity": "matched"},
            {
                "seat_id": "seat-2",
                "honesty_tier": "live_verified",
                "blood_python_parity": {"status": "mismatch"},
            },
        ],
        observed_utc="2026-12-31T00:00:00Z",
    )
    assert degraded_snap.parity_health.status == "degraded"
    assert degraded_snap.parity_health.seats_matched == 1
    assert degraded_snap.parity_health.seats_degraded == 1


def test_zero_bounce_deterministic_ordering_and_arbitrary_seat_counts() -> None:
    receipts_a = [
        {"seat_id": f"seat-{i:03d}", "honesty_tier": "live_verified", "parity": True}
        for i in reversed(range(25))
    ]
    receipts_b = list(reversed(receipts_a))
    snap_a = observe_live_seat_receipts(receipts_a, observed_utc="2026-12-31T00:00:00Z")
    snap_b = observe_live_seat_receipts(receipts_b, observed_utc="2026-12-31T00:00:00Z")
    assert snap_a.to_dict() == snap_b.to_dict()
    assert snap_a.seats_total == 25
    assert snap_a.honesty_verdict == "live_verified"
    assert snap_a.parity_health.status == "healthy"
    assert "25/25 live_verified" in render_seat_hud_summary(snap_a)


def test_malformed_and_empty_directory_resilience(tmp_path: Path) -> None:
    seat_dir = tmp_path / "seats"
    seat_dir.mkdir()
    (seat_dir / "bad.json").write_text("{not-json", encoding="utf-8")
    (seat_dir / "events.jsonl").write_text(
        '{"seat_id":"seat-ok","honesty_tier":"unit_verified"}\n{broken}\n',
        encoding="utf-8",
    )

    snap = observe_live_seat_receipts(seat_proof_dir=seat_dir, observed_utc="2026-12-31T00:00:00Z")
    assert snap.seats_total == 1
    assert snap.unit_verified_count == 1
    assert snap.honesty_verdict == "unit_verified_only"
    assert len(snap.parse_warnings) == 2

    empty_snap = observe_live_seat_receipts(
        seat_proof_dir=tmp_path / "does-not-exist",
        observed_utc="2026-12-31T00:00:00Z",
    )
    assert empty_snap.seats_total == 0
    assert empty_snap.honesty_verdict == "no_data"
    assert "paused" in empty_snap.plain_english_summary


def test_live_proof_observer_integration(tmp_path: Path) -> None:
    seat_dir = tmp_path / "seat_proof"
    seat_dir.mkdir()
    (seat_dir / "snapshot.json").write_text(
        json.dumps(
            {
                "seats": [
                    {
                        "seat_id": "desktop-1",
                        "honesty_tier": "live_verified",
                        "parity": "ok",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    default_payload = observe_live_rsi_proof(tmp_path)
    assert default_payload["live_seat_snapshot"] is None

    wired_payload = observe_live_rsi_proof(tmp_path, seat_proof_dir=seat_dir)
    seat_snap = wired_payload["live_seat_snapshot"]
    assert seat_snap is not None
    assert seat_snap["seats_total"] == 1
    assert seat_snap["live_verified_count"] == 1
    assert seat_snap["stage_b_issue"] == "#5610"
    assert seat_snap["stage_b_status"] == "paused"
