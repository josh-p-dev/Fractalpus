"""Behavioral tests for ZQ-1 UIA + Pixel Fusion Matcher (#7852)."""

from __future__ import annotations

import math

import pytest

from fractalpus.world_fabric.uia_pixel_fusion_matcher import (
    ElementBounds,
    FusionMatchPolicy,
    UIAElementObservation,
    compute_bounds_iou,
    compute_hamming_distance,
    compute_hash_agreement,
    match_element_observation,
    match_snapshot_elements,
    normalize_pixel_hash,
)
from fractalpus.world_fabric.uia_readonly_snapshot_cache import (
    UIAReadOnlySnapshotCache,
)


class _FakeClock:
    def __init__(self, start_ms: int = 1000) -> None:
        self._now = start_ms

    def __call__(self) -> int:
        return self._now

    def advance(self, delta_ms: int) -> None:
        self._now += delta_ms


def _make_obs(
    *,
    element_id: str = "btn-save",
    role: str = "button",
    name: str = "Save",
    x: float = 100.0,
    y: float = 200.0,
    width: float = 80.0,
    height: float = 32.0,
    pixel_hash: str | int = "0x00ff00ff00ff00ff",
    age_ms: int = 0,
    frame_epoch: int | None = 1,
    occluded: bool = False,
) -> UIAElementObservation:
    return UIAElementObservation(
        element_id=element_id,
        role=role,
        name=name,
        bounds=ElementBounds(x=x, y=y, width=width, height=height),
        pixel_hash=pixel_hash,
        age_ms=age_ms,
        frame_epoch=frame_epoch,
        occluded=occluded,
    )


def test_normalize_pixel_hash_valid_and_invalid() -> None:
    assert normalize_pixel_hash("0x00ff") == 0x00FF
    assert normalize_pixel_hash("00FF") == 0x00FF
    assert normalize_pixel_hash(255) == 255
    assert normalize_pixel_hash(0) == 0

    for bad in ("", "   ", "0x", "zzzz", -1, True, False):
        with pytest.raises((ValueError, TypeError)):
            normalize_pixel_hash(bad)  # type: ignore[arg-type]


def test_hamming_distance_and_hash_agreement() -> None:
    assert compute_hamming_distance("0x0000", "0x0000") == 0
    assert compute_hamming_distance("0x0000", "0x000f") == 4
    assert compute_hamming_distance(0b1010, "0x000c") == 2

    assert compute_hash_agreement("0x0000", "0x0000", bit_width=64) == 1.0
    assert compute_hash_agreement("0x0000", "0xffff", bit_width=64) == pytest.approx(
        1.0 - 16.0 / 64.0
    )
    assert compute_hash_agreement("0x0000", "0xffffffffffffffff", bit_width=64) == 0.0


def test_compute_bounds_iou_cases() -> None:
    base = ElementBounds(x=10.0, y=20.0, width=100.0, height=50.0)
    assert compute_bounds_iou(base, base) == pytest.approx(1.0)

    shifted = ElementBounds(x=60.0, y=20.0, width=100.0, height=50.0)
    # intersection = 50 * 50 = 2500; union = 5000 + 5000 - 2500 = 7500
    assert compute_bounds_iou(base, shifted) == pytest.approx(2500.0 / 7500.0)

    disjoint = ElementBounds(x=500.0, y=500.0, width=10.0, height=10.0)
    assert compute_bounds_iou(base, disjoint) == 0.0

    zero_area = ElementBounds(x=10.0, y=20.0, width=0.0, height=50.0)
    assert compute_bounds_iou(base, zero_area) == 0.0


def test_aligned_observation_passes_with_receipt() -> None:
    expected = _make_obs(pixel_hash="0x0000000000000000")
    observed = _make_obs(
        x=101.0,
        y=199.0,
        width=80.0,
        height=32.0,
        pixel_hash="0x0000000000000001",
        age_ms=50,
    )
    verdict = match_element_observation(expected, observed)

    assert verdict.ok is True
    assert verdict.read_only is True
    assert verdict.status == "aligned"
    assert verdict.element_id == "btn-save"
    assert verdict.confidence >= 0.75
    assert verdict.position_delta_px == pytest.approx((1.0, -1.0))
    assert verdict.size_delta_px == pytest.approx((0.0, 0.0))
    assert verdict.hamming_distance == 1
    assert verdict.hash_agreement == pytest.approx(63.0 / 64.0)
    assert verdict.age_ms == 50

    receipt = verdict.to_dict()
    assert receipt["ok"] is True
    assert receipt["status"] == "aligned"
    assert receipt["read_only"] is True
    assert receipt["element_id"] == "btn-save"


def test_occluded_flag_fails_closed() -> None:
    expected = _make_obs()
    observed = _make_obs(occluded=True)
    verdict = match_element_observation(expected, observed)

    assert verdict.ok is False
    assert verdict.read_only is True
    assert verdict.status == "occluded"
    assert verdict.reasons


def test_severe_pixel_hash_divergence_with_aligned_bounds_is_occluded() -> None:
    expected = _make_obs(pixel_hash="0x0000000000000000")
    observed = _make_obs(pixel_hash="0xffffffffffffffff")
    policy = FusionMatchPolicy(max_hamming_distance=8)
    verdict = match_element_observation(expected, observed, policy=policy)

    assert verdict.ok is False
    assert verdict.status == "occluded"
    assert verdict.hamming_distance == 64


def test_drifted_position_beyond_threshold_fails_closed() -> None:
    expected = _make_obs(x=100.0, y=200.0)
    observed = _make_obs(x=110.0, y=200.0)
    policy = FusionMatchPolicy(max_position_drift_px=4.0)
    verdict = match_element_observation(expected, observed, policy=policy)

    assert verdict.ok is False
    assert verdict.status == "drifted"
    assert verdict.position_delta_px == pytest.approx((10.0, 0.0))


def test_drifted_size_beyond_threshold_fails_closed() -> None:
    expected = _make_obs(width=80.0, height=32.0)
    observed = _make_obs(width=92.0, height=32.0)
    policy = FusionMatchPolicy(max_size_drift_px=4.0)
    verdict = match_element_observation(expected, observed, policy=policy)

    assert verdict.ok is False
    assert verdict.status == "drifted"
    assert verdict.size_delta_px == pytest.approx((12.0, 0.0))


def test_drifted_low_iou_fails_closed() -> None:
    expected = _make_obs(x=0.0, y=0.0, width=100.0, height=100.0)
    observed = _make_obs(x=2.0, y=2.0, width=100.0, height=100.0)
    policy = FusionMatchPolicy(
        max_position_drift_px=10.0,
        max_size_drift_px=10.0,
        min_iou=0.99,
    )
    verdict = match_element_observation(expected, observed, policy=policy)

    assert verdict.ok is False
    assert verdict.status == "drifted"
    assert verdict.iou is not None
    assert verdict.iou < 0.99


def test_drifted_role_or_name_mismatch_fails_closed() -> None:
    expected = _make_obs(role="button", name="Save")

    role_mismatch = match_element_observation(expected, _make_obs(role="link", name="Save"))
    assert role_mismatch.ok is False
    assert role_mismatch.status == "drifted"

    name_mismatch = match_element_observation(expected, _make_obs(role="button", name="Cancel"))
    assert name_mismatch.ok is False
    assert name_mismatch.status == "drifted"


def test_stale_age_and_epoch_mismatch_fail_closed() -> None:
    expected = _make_obs(age_ms=0, frame_epoch=1)
    policy = FusionMatchPolicy(max_age_ms=500)

    old_obs = _make_obs(age_ms=750, frame_epoch=1)
    verdict_age = match_element_observation(expected, old_obs, policy=policy)
    assert verdict_age.ok is False
    assert verdict_age.status == "stale"

    epoch_obs = _make_obs(age_ms=10, frame_epoch=2)
    verdict_epoch = match_element_observation(expected, epoch_obs, policy=policy)
    assert verdict_epoch.ok is False
    assert verdict_epoch.status == "stale"


def test_malformed_and_missing_inputs_fail_closed() -> None:
    expected = _make_obs()

    v_none = match_element_observation(expected, None)
    assert v_none.ok is False
    assert v_none.status == "missing"
    assert v_none.confidence == 0.0
    assert v_none.reasons

    v_nan = match_element_observation(
        expected,
        _make_obs(width=math.nan),
    )
    assert v_nan.ok is False
    assert v_nan.status == "missing"
    assert v_nan.confidence == 0.0

    v_inf = match_element_observation(
        expected,
        _make_obs(height=math.inf),
    )
    assert v_inf.ok is False
    assert v_inf.status == "missing"
    assert v_inf.confidence == 0.0

    v_neg = match_element_observation(
        expected,
        _make_obs(width=-10.0),
    )
    assert v_neg.ok is False
    assert v_neg.status == "missing"
    assert v_neg.confidence == 0.0

    v_bad_hash = match_element_observation(
        expected,
        _make_obs(pixel_hash="not-hex"),
    )
    assert v_bad_hash.ok is False
    assert v_bad_hash.status == "missing"
    assert v_bad_hash.confidence == 0.0

    v_empty_id = match_element_observation(
        expected,
        _make_obs(element_id=""),
    )
    assert v_empty_id.ok is False
    assert v_empty_id.status == "missing"
    assert v_empty_id.confidence == 0.0


def test_match_snapshot_elements_mapping_and_sequence() -> None:
    e1 = _make_obs(element_id="btn-1", pixel_hash="0x1111")
    e2 = _make_obs(element_id="btn-2", pixel_hash="0x2222")
    o1 = _make_obs(element_id="btn-1", pixel_hash="0x1111")
    o2 = _make_obs(element_id="btn-2", pixel_hash="0xffff")

    by_map = match_snapshot_elements(
        {"btn-1": e1, "btn-2": e2},
        {"btn-1": o1, "btn-2": o2},
    )
    assert "btn-1" in by_map and "btn-2" in by_map
    assert by_map["btn-1"].status == "aligned"
    assert by_map["btn-2"].status == "occluded"

    by_seq = match_snapshot_elements([e1, e2], [o1, o2])
    assert "btn-1" in by_seq and "btn-2" in by_seq
    assert by_seq["btn-1"].ok is True
    assert by_seq["btn-2"].ok is False


def test_snapshot_cache_validate_element_fusion_end_to_end() -> None:
    clock = _FakeClock()
    cache = UIAReadOnlySnapshotCache(default_ttl_ms=5000, clock_ms=clock)
    elem = {
        "element_id": "btn-save",
        "role": "button",
        "name": "Save",
        "bounds": {"x": 10.0, "y": 20.0, "width": 80.0, "height": 30.0},
        "pixel_hash": "0x00ff00ff00ff00ff",
        "age_ms": 0,
        "frame_epoch": 1,
    }
    cache.put_snapshot(
        window_id="win-1",
        tree_hash="tree-a",
        snapshot={"elements": [elem]},
        seat_id="seat-1",
    )

    aligned_obs = _make_obs(
        element_id="btn-save",
        x=10.0,
        y=20.0,
        width=80.0,
        height=30.0,
        pixel_hash="0x00ff00ff00ff00ff",
        age_ms=10,
        frame_epoch=1,
    )
    hit = cache.validate_element_fusion(
        window_id="win-1",
        tree_hash="tree-a",
        element_id="btn-save",
        observed=aligned_obs,
        seat_id="seat-2",
    )
    assert hit["ok"] is True
    assert hit["status"] == "aligned"
    assert hit["read_only"] is True
    assert hit["cache_verdict"] == "hit"
    assert isinstance(hit.get("receipt"), dict)

    missing_snap = cache.validate_element_fusion(
        window_id="win-missing",
        tree_hash="tree-a",
        element_id="btn-save",
        observed=aligned_obs,
    )
    assert missing_snap["ok"] is False
    assert missing_snap["status"] == "missing"

    missing_elem = cache.validate_element_fusion(
        window_id="win-1",
        tree_hash="tree-a",
        element_id="btn-nonexistent",
        observed=aligned_obs,
    )
    assert missing_elem["ok"] is False
    assert missing_elem["status"] == "missing"

    drifted_obs = _make_obs(
        element_id="btn-save",
        x=50.0,
        y=20.0,
        width=80.0,
        height=30.0,
        pixel_hash="0x00ff00ff00ff00ff",
        age_ms=10,
        frame_epoch=1,
    )
    drifted = cache.validate_element_fusion(
        window_id="win-1",
        tree_hash="tree-a",
        element_id="btn-save",
        observed=drifted_obs,
    )
    assert drifted["ok"] is False
    assert drifted["status"] == "drifted"

    occluded_obs = _make_obs(
        element_id="btn-save",
        x=10.0,
        y=20.0,
        width=80.0,
        height=30.0,
        pixel_hash="0xffffffff00000000",
        age_ms=10,
        frame_epoch=1,
    )
    occluded = cache.validate_element_fusion(
        window_id="win-1",
        tree_hash="tree-a",
        element_id="btn-save",
        observed=occluded_obs,
    )
    assert occluded["ok"] is False
    assert occluded["status"] == "occluded"
