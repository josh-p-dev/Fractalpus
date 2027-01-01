from __future__ import annotations

import json

import pytest

from fractalpus.world_fabric.shared_grounding_receipts import (
    HOSTED_JEV_MODEL,
    LiveCaptureEvidence,
    ReceiptValidationError,
    SharedGroundingCacheTracker,
    export_receipt_json,
    verify_receipt,
)


def _record_multi_seat_shared_tiles(
    tracker: SharedGroundingCacheTracker,
    *,
    seats: tuple[str, ...] = ("seat-1", "seat-2", "seat-3", "seat-4"),
    tiles: tuple[tuple[str, str], ...] = (
        ("tile-header", "sha256:header-v1"),
        ("tile-nav", "sha256:nav-v1"),
    ),
    vision_cost_usd: float = 0.002,
) -> None:
    for seat_id in seats:
        for tile_id, tile_digest in tiles:
            tracker.record_lookup(
                seat_id=seat_id,
                tile_id=tile_id,
                tile_digest=tile_digest,
                vision_request_id=f"req-{seat_id}-{tile_id}",
                vision_cost_usd=vision_cost_usd,
            )


def test_multi_seat_cache_hit_ratio_and_superlinear_scaling() -> None:
    tracker = SharedGroundingCacheTracker()
    _record_multi_seat_shared_tiles(tracker)

    receipt = tracker.build_receipt(honesty_tier="simulated")

    assert receipt.total_lookups == 8
    assert receipt.unique_seats == 4
    assert receipt.unique_tiles == 2
    assert receipt.cache_misses == 2
    assert receipt.cache_hits == 6
    assert receipt.clean_reuses == 6
    assert receipt.dirty_invalidations == 0
    assert receipt.vision_calls_executed == 2
    assert receipt.vision_calls_saved == 6
    assert receipt.cache_hit_ratio == pytest.approx(0.75)
    assert receipt.dirty_reuse_ratio == pytest.approx(1.0)
    assert receipt.superlinear_reuse_factor == pytest.approx(4.0)
    assert receipt.roi_ratio == pytest.approx(3.0)
    assert receipt.jev_attribution["model"] == HOSTED_JEV_MODEL
    assert receipt.jev_attribution["billed_calls"] == 2
    assert receipt.jev_attribution["attributed_cost_usd"] == pytest.approx(0.004)
    assert verify_receipt(receipt) is True


def test_dirty_tile_invalidation_forces_regrounding_while_clean_tiles_stay_cached() -> None:
    tracker = SharedGroundingCacheTracker()

    # Initial cold lookups for two tiles on seat-1.
    e1 = tracker.record_lookup(
        "seat-1",
        "tile-clean",
        "sha256:clean-v1",
        vision_request_id="req-clean-1",
        vision_cost_usd=0.001,
    )
    e2 = tracker.record_lookup(
        "seat-1",
        "tile-dirty",
        "sha256:dirty-v1",
        vision_request_id="req-dirty-1",
        vision_cost_usd=0.001,
    )
    assert e1.vision_call_executed is True
    assert e1.dirty_invalidated is False
    assert e2.vision_call_executed is True
    assert e2.dirty_invalidated is False

    # Dirty tile digest changes on seat-2 -> invalidated and re-grounded.
    e3 = tracker.record_lookup(
        "seat-2",
        "tile-dirty",
        "sha256:dirty-v2",
        vision_request_id="req-dirty-2",
        vision_cost_usd=0.0015,
    )
    assert e3.cache_hit is False
    assert e3.dirty_invalidated is True
    assert e3.vision_call_executed is True

    # Clean tile stays cached on seat-2 and seat-3; updated dirty tile is reused on seat-3.
    e4 = tracker.record_lookup(
        "seat-2",
        "tile-clean",
        "sha256:clean-v1",
        vision_cost_usd=0.001,
    )
    e5 = tracker.record_lookup(
        "seat-3",
        "tile-clean",
        "sha256:clean-v1",
        vision_cost_usd=0.001,
    )
    e6 = tracker.record_lookup(
        "seat-3",
        "tile-dirty",
        "sha256:dirty-v2",
        vision_cost_usd=0.0015,
    )
    for event in (e4, e5, e6):
        assert event.cache_hit is True
        assert event.dirty_invalidated is False
        assert event.vision_call_executed is False

    receipt = tracker.build_receipt(honesty_tier="simulated")
    assert receipt.total_lookups == 6
    assert receipt.vision_calls_executed == 3
    assert receipt.dirty_invalidations == 1
    assert receipt.clean_reuses == 3
    assert receipt.cache_hits == 3
    assert receipt.vision_calls_saved == 3
    assert receipt.dirty_reuse_ratio == pytest.approx(0.75)
    assert receipt.cache_hit_ratio == pytest.approx(0.5)
    assert receipt.jev_attribution["attributed_cost_usd"] == pytest.approx(0.0035)
    assert verify_receipt(receipt) is True


def test_honesty_ladder_simulated_works_without_live_evidence() -> None:
    tracker = SharedGroundingCacheTracker()
    tracker.record_lookup(
        "seat-1",
        "tile-1",
        "sha256:t1",
        vision_request_id="req-1",
        vision_cost_usd=0.001,
    )

    receipt = tracker.build_receipt(honesty_tier="simulated")
    assert receipt.honesty_tier == "simulated"
    assert receipt.live_evidence is None
    assert verify_receipt(receipt) is True


def test_honesty_ladder_live_verified_requires_complete_evidence() -> None:
    tracker = SharedGroundingCacheTracker()
    tracker.record_lookup(
        "seat-1",
        "tile-1",
        "sha256:t1",
        vision_request_id="req-live-1",
        vision_cost_usd=0.002,
    )

    with pytest.raises(ReceiptValidationError):
        tracker.build_receipt(honesty_tier="live_verified", live_evidence=None)

    for bad_evidence in (
        LiveCaptureEvidence(
            capture_receipt_id="   ",
            captured_at_utc="2027-01-01T00:00:00Z",
            frame_digest="sha256:frame-1",
        ),
        LiveCaptureEvidence(
            capture_receipt_id="cap-1",
            captured_at_utc="",
            frame_digest="sha256:frame-1",
        ),
        LiveCaptureEvidence(
            capture_receipt_id="cap-1",
            captured_at_utc="2027-01-01T00:00:00Z",
            frame_digest="",
        ),
    ):
        with pytest.raises(ReceiptValidationError):
            tracker.build_receipt(honesty_tier="live_verified", live_evidence=bad_evidence)

    valid_evidence = LiveCaptureEvidence(
        capture_receipt_id="cap-2027-001",
        captured_at_utc="2027-01-01T00:00:00Z",
        frame_digest="sha256:frame-abc123",
        hosted_request_ids=("req-live-1",),
    )
    receipt = tracker.build_receipt(honesty_tier="live_verified", live_evidence=valid_evidence)
    assert receipt.honesty_tier == "live_verified"
    assert receipt.live_evidence is not None
    assert receipt.live_evidence["capture_receipt_id"] == "cap-2027-001"
    assert verify_receipt(receipt) is True


def test_hosted_jev_attribution_enforcement() -> None:
    tracker = SharedGroundingCacheTracker()
    tracker.record_lookup(
        "seat-1",
        "tile-1",
        "sha256:t1",
        vision_request_id="req-1",
        vision_cost_usd=0.002,
    )

    with pytest.raises(ReceiptValidationError):
        tracker.build_receipt(is_local_only=True)

    with pytest.raises(ReceiptValidationError):
        tracker.build_receipt(execution_mode="local")

    with pytest.raises(ReceiptValidationError):
        tracker.build_receipt(jev_model="other-vision-model")

    with pytest.raises(ReceiptValidationError):
        tracker.build_receipt(attributed_cost_usd=0.0)


def test_deterministic_json_export_and_tamper_detection() -> None:
    tracker = SharedGroundingCacheTracker()
    _record_multi_seat_shared_tiles(tracker)
    receipt = tracker.build_receipt(honesty_tier="simulated")

    exported_a = export_receipt_json(receipt)
    exported_b = export_receipt_json(receipt.to_dict())
    assert exported_a == exported_b

    assert verify_receipt(receipt) is True
    assert verify_receipt(receipt.to_dict()) is True
    assert verify_receipt(exported_a) is True

    tampered_hits = dict(receipt.to_dict())
    tampered_hits["cache_hits"] = tampered_hits["cache_hits"] + 1
    with pytest.raises(ReceiptValidationError):
        verify_receipt(tampered_hits)

    tampered_saved = json.loads(exported_a)
    tampered_saved["vision_calls_saved"] = tampered_saved["vision_calls_saved"] + 1
    with pytest.raises(ReceiptValidationError):
        verify_receipt(json.dumps(tampered_saved))


def test_live_shared_grounding_cache_receipt_wiring() -> None:
    """Exercise the live SharedGroundingCache wiring into shared_grounding_receipts."""
    from fractalpus.world_fabric.shared_grounding_cache import (
        create_shared_grounding_receipt_tracker,
        verify_shared_grounding_receipt,
    )

    tracker = create_shared_grounding_receipt_tracker()
    tracker.record_lookup(
        "seat-1",
        "tile-a",
        "digest-1",
        vision_request_id="req-wire-1",
        vision_cost_usd=0.002,
    )
    tracker.record_lookup("seat-2", "tile-a", "digest-1")
    receipt = tracker.build_receipt(honesty_tier="simulated")
    assert receipt.cache_hits == 1
    assert receipt.vision_calls_executed == 1
    assert verify_shared_grounding_receipt(export_receipt_json(receipt)) is True
