"""Behavioral tests for ``SurfaceIdentityTracker`` and bridge integration."""

from __future__ import annotations

import json
import math
import re
from typing import Any

import pytest

from fractalpus.world_fabric import native_surface_id_bridge as bridge
from fractalpus.world_fabric.surface_identity_tracker import (
    DEFAULT_BOUNDS_JITTER_PX,
    SurfaceIdentityTracker,
)

HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
LSURF_RE = re.compile(r"^lsurf_[0-9a-f]{16}$")


def _obs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "surface_id": "  Panel  Canvas  ",
        "seat_id": "seat_alpha",
        "bounds": {"x1": 10, "y1": 20, "x2": 410, "y2": 320},
        "dirty_regions": [{"x1": 10, "y1": 20, "x2": 100, "y2": 120}],
        "native_handle": 0x1042,
        "ancestry": ["Root", "Workspace", "Container"],
        "class_name": "SurfaceFrame",
        "role": "region",
        "monitor_id": "mon-0",
        "dpi": 96.0,
        "z_order": 5,
        "focused": True,
        "frame_id": 1,
        "timestamp": 100.0,
    }
    base.update(overrides)
    return base


def _assert_json_serializable(obj: Any) -> None:
    encoded = json.dumps(obj, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded == obj


def test_first_observation_and_determinism() -> None:
    tracker_a = SurfaceIdentityTracker()
    tracker_b = SurfaceIdentityTracker()

    receipt_a = tracker_a.observe(_obs())
    receipt_b = tracker_b.observe(_obs())

    assert receipt_a["ok"] is True
    assert receipt_a["read_only"] is True
    assert receipt_a["unsafe_used"] is False
    assert receipt_a["crypto_std_used"] is False
    assert receipt_a["continuity_state"] == "new"
    assert receipt_a["epoch"] == 1
    assert receipt_a["previous_logical_surface_id"] is None
    assert LSURF_RE.fullmatch(receipt_a["logical_surface_id"])
    assert HEX16_RE.fullmatch(receipt_a["fingerprint"])
    assert HEX16_RE.fullmatch(receipt_a["structural_fingerprint"])
    assert receipt_a["surface_id"] == "panel canvas"
    assert receipt_a["active_seats"] == ["seat_alpha"]
    assert receipt_a["cross_seat_match"] is False
    assert receipt_a["changes"] == []

    assert receipt_a == receipt_b
    _assert_json_serializable(receipt_a)


def test_track_alias_matches_observe() -> None:
    tracker = SurfaceIdentityTracker()
    receipt = tracker.track(_obs(surface_id="alias-surface"))
    assert receipt["ok"] is True
    assert receipt["continuity_state"] == "new"
    _assert_json_serializable(receipt)


def test_cross_seat_tracking_and_list_surfaces() -> None:
    tracker = SurfaceIdentityTracker()
    r1 = tracker.observe(_obs(seat_id="seat_b", timestamp=10.0))
    r2 = tracker.observe(_obs(seat_id="seat_a", timestamp=11.0))

    assert r1["ok"] is True
    assert r2["ok"] is True
    assert r2["logical_surface_id"] == r1["logical_surface_id"]
    assert r2["active_seats"] == ["seat_a", "seat_b"]
    assert r2["cross_seat_match"] is True
    assert r2["continuity_state"] == "stable"

    # Second unrelated surface observed only by seat_a
    r3 = tracker.observe(
        _obs(
            surface_id="inspector pane",
            seat_id="seat_a",
            native_handle=0x2088,
            timestamp=12.0,
        )
    )
    assert r3["logical_surface_id"] != r1["logical_surface_id"]

    all_surfaces = tracker.list_surfaces()
    assert len(all_surfaces) == 2

    seat_a_surfaces = tracker.list_surfaces(seat_id="seat_a")
    assert {s["logical_surface_id"] for s in seat_a_surfaces} == {
        r1["logical_surface_id"],
        r3["logical_surface_id"],
    }

    seat_b_surfaces = tracker.list_surfaces(seat_id="seat_b")
    assert [s["logical_surface_id"] for s in seat_b_surfaces] == [
        r1["logical_surface_id"]
    ]
    _assert_json_serializable(r2)


def test_benign_z_order_and_focus_shift_remain_stable() -> None:
    tracker = SurfaceIdentityTracker()
    r1 = tracker.observe(_obs(z_order=5, focused=True, frame_id=1))
    r2 = tracker.observe(_obs(z_order=12, focused=False, frame_id=2))

    assert r2["ok"] is True
    assert r2["logical_surface_id"] == r1["logical_surface_id"]
    assert r2["continuity_state"] == "stable"
    assert "z_order" in r2["changes"]
    assert "focus" in r2["changes"]
    _assert_json_serializable(r2)


def test_dpi_change_preserves_logical_id() -> None:
    tracker = SurfaceIdentityTracker()
    r1 = tracker.observe(_obs(dpi=96.0))
    r2 = tracker.observe(_obs(dpi=144.0))

    assert r2["ok"] is True
    assert r2["logical_surface_id"] == r1["logical_surface_id"]
    assert r2["continuity_state"] == "dpi_changed"
    assert "dpi" in r2["changes"]
    _assert_json_serializable(r2)


def test_bounds_jitter_vs_move_and_monitor_change() -> None:
    tracker = SurfaceIdentityTracker(jitter_px=DEFAULT_BOUNDS_JITTER_PX)
    r1 = tracker.observe(_obs(bounds={"x1": 100, "y1": 100, "x2": 500, "y2": 400}))

    # Minor jitter within tolerance -> stable
    r_jitter = tracker.observe(
        _obs(bounds={"x1": 101.5, "y1": 99.0, "x2": 501.0, "y2": 402.0})
    )
    assert r_jitter["ok"] is True
    assert r_jitter["logical_surface_id"] == r1["logical_surface_id"]
    assert r_jitter["continuity_state"] == "stable"
    assert "bounds_jitter" in r_jitter["changes"]

    # Move beyond jitter tolerance -> moved
    r_moved = tracker.observe(
        _obs(bounds={"x1": 150, "y1": 100, "x2": 550, "y2": 400})
    )
    assert r_moved["ok"] is True
    assert r_moved["logical_surface_id"] == r1["logical_surface_id"]
    assert r_moved["continuity_state"] == "moved"
    assert "bounds" in r_moved["changes"]

    # Monitor change with same bounds -> moved
    r_mon = tracker.observe(
        _obs(
            bounds={"x1": 150, "y1": 100, "x2": 550, "y2": 400},
            monitor_id="mon-1",
        )
    )
    assert r_mon["ok"] is True
    assert r_mon["logical_surface_id"] == r1["logical_surface_id"]
    assert r_mon["continuity_state"] == "moved"
    assert "monitor_id" in r_mon["changes"]
    _assert_json_serializable(r_moved)
    _assert_json_serializable(r_mon)


def test_handle_rebind_preserves_logical_id() -> None:
    tracker = SurfaceIdentityTracker()
    r1 = tracker.observe(_obs(native_handle=0x1001))
    r2 = tracker.observe(_obs(native_handle=0x9009))

    assert r2["ok"] is True
    assert r2["logical_surface_id"] == r1["logical_surface_id"]
    assert r2["continuity_state"] == "rebound"
    assert "native_handle" in r2["changes"]
    _assert_json_serializable(r2)


@pytest.mark.parametrize(
    "mutation",
    [
        {"surface_id": "different surface"},
        {"ancestry": ["Root", "OtherWorkspace", "Container"]},
        {"class_name": "DifferentClass"},
        {"role": "dialog"},
    ],
)
def test_handle_recycling_issues_new_logical_id_and_increments_epoch(
    mutation: dict[str, Any],
) -> None:
    tracker = SurfaceIdentityTracker()
    r1 = tracker.observe(_obs(native_handle=0x55AA))
    r2 = tracker.observe(_obs(native_handle=0x55AA, **mutation))

    assert r2["ok"] is True
    assert r2["continuity_state"] == "recycled"
    assert r2["logical_surface_id"] != r1["logical_surface_id"]
    assert LSURF_RE.fullmatch(r2["logical_surface_id"])
    assert r2["epoch"] == 2
    assert r2["previous_logical_surface_id"] == r1["logical_surface_id"]
    assert "native_handle_recycled" in r2["changes"]
    assert r2["cross_seat_match"] is False
    _assert_json_serializable(r2)


def test_fingerprint_matches_bridge_canonicalize() -> None:
    obs = _obs(
        dirty_regions=[
            {"x1": 0, "y1": 0, "x2": 120, "y2": 100},
            {"x1": 100, "y1": 50, "x2": 200, "y2": 150},
        ]
    )
    canon = bridge.canonicalize(
        {
            "surface_id": obs["surface_id"],
            "bounds": obs["bounds"],
            "dirty_regions": obs["dirty_regions"],
        }
    )
    assert canon["ok"] is True

    tracker = SurfaceIdentityTracker()
    tracked = tracker.observe(obs)
    assert tracked["ok"] is True
    assert tracked["surface_id"] == canon["surface_id"]
    assert tracked["bounds"] == canon["bounds"]
    assert tracked["dirty_regions"] == canon["dirty_regions"]
    assert tracked["fingerprint"] == canon["fingerprint"]


def test_bridge_track_surface_observation_stateful_and_ephemeral() -> None:
    tracker = SurfaceIdentityTracker()
    r1 = bridge.track_surface_observation(_obs(seat_id="seat_1"), tracker=tracker)
    r2 = bridge.track_surface_observation(_obs(seat_id="seat_2"), tracker=tracker)

    assert r1["ok"] is True
    assert r1["continuity_state"] == "new"
    assert r2["ok"] is True
    assert r2["logical_surface_id"] == r1["logical_surface_id"]
    assert r2["cross_seat_match"] is True

    # Default ephemeral tracker: each call starts fresh
    e1 = bridge.track_surface_observation(_obs(seat_id="seat_1"))
    e2 = bridge.track_surface_observation(_obs(seat_id="seat_2"))
    assert e1["ok"] is True
    assert e2["ok"] is True
    assert e1["continuity_state"] == "new"
    assert e2["continuity_state"] == "new"
    assert e1["logical_surface_id"] == e2["logical_surface_id"]
    assert e2["cross_seat_match"] is False
    _assert_json_serializable(e1)


@pytest.mark.parametrize(
    "bad_input",
    [
        "not-a-dict",
        None,
        42,
        [],
        _obs(surface_id=""),
        _obs(surface_id="   "),
        _obs(bounds={"x1": -1, "y1": 0, "x2": 10, "y2": 10}),
        _obs(bounds={"x1": 20, "y1": 0, "x2": 10, "y2": 10}),
        _obs(bounds={"x1": math.nan, "y1": 0, "x2": 10, "y2": 10}),
        _obs(bounds={"x1": 0, "y1": 0, "x2": math.inf, "y2": 10}),
        _obs(dpi=0),
        _obs(dpi=-96.0),
        _obs(dpi=math.nan),
        _obs(dpi=math.inf),
        _obs(dirty_regions="not-a-list"),
        _obs(dirty_regions=[{"x1": -5, "y1": 0, "x2": 10, "y2": 10}]),
        _obs(timestamp=math.nan),
        _obs(timestamp="2027-01-01"),
    ],
)
def test_fail_closed_invalid_inputs(bad_input: Any) -> None:
    tracker = SurfaceIdentityTracker()
    receipt = tracker.observe(bad_input)

    assert receipt["ok"] is False
    assert receipt["read_only"] is True
    assert receipt["unsafe_used"] is False
    assert receipt["crypto_std_used"] is False
    assert isinstance(receipt.get("error"), str)
    assert len(receipt["error"]) > 0
    _assert_json_serializable(receipt)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"jitter_px": -1.0},
        {"jitter_px": math.nan},
        {"jitter_px": True},
        {"ttl_seconds": 0.0},
        {"ttl_seconds": -5.0},
        {"ttl_seconds": math.inf},
        {"ttl_seconds": False},
    ],
)
def test_constructor_rejects_invalid_params(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        SurfaceIdentityTracker(**kwargs)


def test_ttl_eviction_get_and_snapshot() -> None:
    tracker = SurfaceIdentityTracker(ttl_seconds=10.0)
    stale = tracker.observe(_obs(surface_id="stale surface", native_handle=1, timestamp=100.0))
    fresh = tracker.observe(_obs(surface_id="fresh surface", native_handle=2, timestamp=108.0))

    assert tracker.get(stale["logical_surface_id"]) is not None
    assert tracker.get(fresh["logical_surface_id"]) is not None

    evicted = tracker.evict_stale(now=115.0)
    assert evicted == 1
    assert tracker.get(stale["logical_surface_id"]) is None
    assert tracker.get(fresh["logical_surface_id"]) is not None

    snap = tracker.snapshot()
    assert isinstance(snap, dict)
    _assert_json_serializable(snap)
