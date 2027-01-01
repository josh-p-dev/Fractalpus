"""Behavioral tests for multi-monitor viewport routing and normalizer integration."""

from __future__ import annotations

import math
from typing import Any

import pytest

from fractalpus.world_fabric import multi_monitor_viewport_router as router
from fractalpus.world_fabric import viewport_bounds_normalizer as norm
from fractalpus.world_fabric.multi_monitor_viewport_router import (
    VALID_SPACES,
    MonitorDescriptor,
    monitor_logical_to_physical_box,
    monitor_logical_to_physical_point,
    monitor_physical_to_logical_box,
    monitor_physical_to_logical_point,
    resolve_viewport_dpi_bounds,
    route_and_convert_box,
    route_and_convert_point,
    route_logical_box,
    route_logical_point,
    route_physical_box,
    route_physical_point,
    scale_box_by_dpi,
    scale_point_by_dpi,
    validate_monitor,
    validate_monitors,
)
from fractalpus.world_fabric.native_hwnd_bounds_bridge import DEFAULT_DPI
from fractalpus.world_fabric.viewport_bounds_normalizer import (
    denormalize_viewport_box,
    denormalize_viewport_point,
    logical_to_physical_box,
    logical_to_physical_point,
    normalize_viewport_box,
    normalize_viewport_point,
    physical_to_logical_box,
    physical_to_logical_point,
    route_viewport_box,
    route_viewport_point,
)

DPI_LEVELS = (96, 120, 144, 192, 240)


def _assert_error(res: dict[str, Any], expected_error: str | None = None) -> None:
    assert res["ok"] is False
    assert res["read_only"] is True
    assert isinstance(res.get("error"), str)
    assert res["error"]
    if expected_error is not None:
        assert res["error"] == expected_error


def _mixed_dpi_topology() -> list[MonitorDescriptor]:
    """Return a 5-monitor mixed-DPI layout with negative X and negative Y offsets."""
    return [
        # Left of primary (negative X), 125% (120 DPI)
        MonitorDescriptor(
            monitor_id="mon-left",
            left=-1920,
            top=0,
            right=0,
            bottom=1080,
            dpi=120,
            is_primary=False,
        ),
        # Above primary (negative Y), 150% (144 DPI)
        MonitorDescriptor(
            monitor_id="mon-top",
            left=0,
            top=-1440,
            right=2560,
            bottom=0,
            dpi=144,
            is_primary=False,
        ),
        # Primary at origin, 100% (96 DPI)
        MonitorDescriptor(
            monitor_id="mon-primary",
            left=0,
            top=0,
            right=1920,
            bottom=1080,
            dpi=96,
            is_primary=True,
        ),
        # Right of primary, 200% (192 DPI)
        MonitorDescriptor(
            monitor_id="mon-right",
            left=1920,
            top=0,
            right=5760,
            bottom=2160,
            dpi=192,
            is_primary=False,
        ),
        # Below primary and negative X corner, 250% (240 DPI)
        MonitorDescriptor(
            monitor_id="mon-diag",
            left=-2000,
            top=-1200,
            right=-1000,
            bottom=-200,
            dpi=240,
            is_primary=False,
        ),
    ]


def _grid_4x4_monitors() -> list[MonitorDescriptor]:
    """Build 16 monitors in a 4x4 grid spanning negative and positive offsets."""
    monitors: list[MonitorDescriptor] = []
    cell_w = 1600
    cell_h = 900
    for row in range(-2, 2):
        for col in range(-2, 2):
            idx = (row + 2) * 4 + (col + 2)
            dpi = DPI_LEVELS[idx % len(DPI_LEVELS)]
            left = col * cell_w
            top = row * cell_h
            monitors.append(
                MonitorDescriptor(
                    monitor_id=f"grid-r{row + 2}-c{col + 2}",
                    left=left,
                    top=top,
                    right=left + cell_w,
                    bottom=top + cell_h,
                    dpi=dpi,
                    is_primary=(row == 0 and col == 0),
                )
            )
    return monitors


def _left_window_raw_bounds(dpi: int = 144) -> dict[str, int]:
    """Return raw window bounds residing on a negative-X monitor."""
    return {
        "left": -1600,
        "top": 120,
        "right": -400,
        "bottom": 920,
        "client_offset_x": 0,
        "client_offset_y": 0,
        "client_width": 0,
        "client_height": 0,
        "dpi": dpi,
        "monitor_left": -1920,
        "monitor_top": 0,
        "monitor_right": 0,
        "monitor_bottom": 1080,
    }


def test_public_constants_and_exports() -> None:
    assert VALID_SPACES == ("physical", "logical")
    expected_router_exports = (
        "VALID_SPACES",
        "MonitorDescriptor",
        "validate_monitor",
        "validate_monitors",
        "scale_point_by_dpi",
        "scale_box_by_dpi",
        "monitor_physical_to_logical_point",
        "monitor_logical_to_physical_point",
        "monitor_physical_to_logical_box",
        "monitor_logical_to_physical_box",
        "route_physical_point",
        "route_logical_point",
        "route_physical_box",
        "route_logical_box",
        "route_and_convert_point",
        "route_and_convert_box",
        "resolve_viewport_dpi_bounds",
    )
    for name in expected_router_exports:
        assert name in router.__all__
        assert hasattr(router, name)

    for name in ("route_viewport_point", "route_viewport_box"):
        assert name in norm.__all__
        assert hasattr(norm, name)


@pytest.mark.parametrize("dpi", DPI_LEVELS)
def test_mixed_dpi_scale_point_and_box_round_trip_with_negative_offsets(dpi: int) -> None:
    point = (-1325.5, -742.25)
    box = (-1920.0, -1080.0, -320.0, 540.0)

    p_log = scale_point_by_dpi(point, dpi=dpi, target_space="logical")
    assert p_log["ok"] is True
    assert p_log["read_only"] is True
    assert p_log["space"] == "logical"
    assert p_log["dpi"] == pytest.approx(float(dpi), abs=1e-9)
    assert p_log["scale_factor"] == pytest.approx(dpi / DEFAULT_DPI, abs=1e-9)
    assert p_log["point"][0] == pytest.approx(point[0] * DEFAULT_DPI / dpi, abs=1e-9)
    assert p_log["point"][1] == pytest.approx(point[1] * DEFAULT_DPI / dpi, abs=1e-9)

    p_back = scale_point_by_dpi(p_log["point"], dpi=dpi, target_space="physical")
    assert p_back["ok"] is True
    assert p_back["point"][0] == pytest.approx(point[0], abs=1e-9)
    assert p_back["point"][1] == pytest.approx(point[1], abs=1e-9)

    b_log = scale_box_by_dpi(box, dpi=dpi, target_space="logical")
    assert b_log["ok"] is True
    assert b_log["space"] == "logical"
    b_back = scale_box_by_dpi(b_log["box"], dpi=dpi, target_space="physical")
    assert b_back["ok"] is True
    for orig, roundtripped in zip(box, b_back["box"], strict=True):
        assert roundtripped == pytest.approx(orig, abs=1e-9)


def test_monitor_descriptor_properties_and_dict_validation() -> None:
    mon = MonitorDescriptor(
        monitor_id="mon-a",
        left=-1920,
        top=-1080,
        right=0,
        bottom=0,
        dpi=192,
        is_primary=False,
    )
    assert mon.scale_factor == pytest.approx(2.0, abs=1e-9)
    assert mon.physical_bounds == (-1920, -1080, 0, 0)
    assert mon.physical_width == pytest.approx(1920.0, abs=1e-9)
    assert mon.physical_height == pytest.approx(1080.0, abs=1e-9)
    assert mon.logical_bounds == pytest.approx((-1920.0, -1080.0, -960.0, -540.0), abs=1e-9)

    raw_dict = {
        "left": -1280,
        "top": 0,
        "right": 0,
        "bottom": 720,
        "dpi": 144,
        "is_primary": False,
    }
    validated, err = validate_monitor(raw_dict, default_id="custom-default")
    assert err is None
    assert isinstance(validated, MonitorDescriptor)
    assert validated.monitor_id == "custom-default"
    assert validated.scale_factor == pytest.approx(1.5, abs=1e-9)


def test_round_trip_and_origin_stability_across_mixed_dpi_topology() -> None:
    topology = _mixed_dpi_topology()
    for mon in topology:
        # Origin stability: top-left corner maps to itself with zero drift.
        origin = (mon.left, mon.top)
        o_log = monitor_physical_to_logical_point(mon, origin)
        assert o_log["ok"] is True
        assert o_log["read_only"] is True
        assert o_log["monitor_id"] == mon.monitor_id
        assert o_log["space"] == "logical"
        assert o_log["point"][0] == pytest.approx(mon.left, abs=1e-9)
        assert o_log["point"][1] == pytest.approx(mon.top, abs=1e-9)

        o_phys = monitor_logical_to_physical_point(mon, origin)
        assert o_phys["ok"] is True
        assert o_phys["space"] == "physical"
        assert o_phys["point"][0] == pytest.approx(mon.left, abs=1e-9)
        assert o_phys["point"][1] == pytest.approx(mon.top, abs=1e-9)

        # Interior point round-trip.
        pt = (mon.left + mon.physical_width * 0.37, mon.top + mon.physical_height * 0.63)
        pt_log = monitor_physical_to_logical_point(mon, pt)
        assert pt_log["ok"] is True
        pt_back = monitor_logical_to_physical_point(mon, pt_log["point"])
        assert pt_back["ok"] is True
        assert pt_back["point"][0] == pytest.approx(pt[0], abs=1e-9)
        assert pt_back["point"][1] == pytest.approx(pt[1], abs=1e-9)

        # Interior box round-trip.
        bx = (
            mon.left + mon.physical_width * 0.15,
            mon.top + mon.physical_height * 0.2,
            mon.left + mon.physical_width * 0.85,
            mon.top + mon.physical_height * 0.75,
        )
        bx_log = monitor_physical_to_logical_box(mon, bx)
        assert bx_log["ok"] is True
        assert bx_log["space"] == "logical"
        bx_back = monitor_logical_to_physical_box(mon, bx_log["box"])
        assert bx_back["ok"] is True
        assert bx_back["space"] == "physical"
        for orig, roundtripped in zip(bx, bx_back["box"], strict=True):
            assert roundtripped == pytest.approx(orig, abs=1e-9)


def test_logical_bounds_override_round_trip() -> None:
    override = (-1000.0, 50.0, 200.0, 850.0)
    mon = MonitorDescriptor(
        monitor_id="mon-override",
        left=-2400,
        top=0,
        right=0,
        bottom=1600,
        dpi=192,
        is_primary=False,
        logical_bounds_override=override,
    )
    assert mon.logical_bounds == override

    # Corners map exactly between physical bounds and override bounds.
    tl_log = monitor_physical_to_logical_point(mon, (mon.left, mon.top))
    assert tl_log["ok"] is True
    assert tl_log["point"] == pytest.approx((override[0], override[1]), abs=1e-9)

    br_log = monitor_physical_to_logical_point(mon, (mon.right, mon.bottom))
    assert br_log["ok"] is True
    assert br_log["point"] == pytest.approx((override[2], override[3]), abs=1e-9)

    # Interior point and box round-trip within 1e-9.
    pt = (-1800.0, 400.0)
    pt_log = monitor_physical_to_logical_point(mon, pt)
    assert pt_log["ok"] is True
    pt_back = monitor_logical_to_physical_point(mon, pt_log["point"])
    assert pt_back["ok"] is True
    assert pt_back["point"][0] == pytest.approx(pt[0], abs=1e-9)
    assert pt_back["point"][1] == pytest.approx(pt[1], abs=1e-9)

    bx = (-2100.0, 200.0, -600.0, 1400.0)
    bx_log = monitor_physical_to_logical_box(mon, bx)
    assert bx_log["ok"] is True
    bx_back = monitor_logical_to_physical_box(mon, bx_log["box"])
    assert bx_back["ok"] is True
    for orig, roundtripped in zip(bx, bx_back["box"], strict=True):
        assert roundtripped == pytest.approx(orig, abs=1e-9)


def test_cross_monitor_point_routing_and_boundary_determinism() -> None:
    topology = _mixed_dpi_topology()

    # Interior point routing in both physical and logical spaces.
    for idx, mon in enumerate(topology):
        phys_center = (
            (mon.left + mon.right) / 2.0,
            (mon.top + mon.bottom) / 2.0,
        )
        r_phys = route_physical_point(topology, phys_center)
        assert r_phys["ok"] is True
        assert r_phys["read_only"] is True
        assert r_phys["space"] == "physical"
        assert r_phys["monitor_id"] == mon.monitor_id
        assert r_phys["monitor_index"] == idx
        assert r_phys["on_boundary"] is False
        assert r_phys["candidate_count"] == 1

        ll, lt, lr, lb = mon.logical_bounds
        log_center = ((ll + lr) / 2.0, (lt + lb) / 2.0)
        r_log = route_logical_point(topology, log_center)
        assert r_log["ok"] is True
        assert r_log["space"] == "logical"
        assert r_log["monitor_id"] == mon.monitor_id
        assert r_log["on_boundary"] is False

    # Shared boundary: primary wins over non-primary regardless of list ordering.
    non_primary = MonitorDescriptor("aaa-left", -1920, 0, 0, 1080, dpi=120, is_primary=False)
    primary = MonitorDescriptor("zzz-primary", 0, 0, 1920, 1080, dpi=96, is_primary=True)
    for order in ([non_primary, primary], [primary, non_primary]):
        res = route_physical_point(order, (0.0, 500.0))
        assert res["ok"] is True
        assert res["monitor_id"] == "zzz-primary"
        assert res["is_primary"] is True
        assert res["on_boundary"] is True
        assert res["candidate_count"] == 2

    # Shared boundary between two non-primary monitors: lexicographic monitor_id tie-break.
    mon_a = MonitorDescriptor("alpha", -1920, 0, 0, 1080, dpi=96, is_primary=False)
    mon_b = MonitorDescriptor("beta", 0, 0, 1920, 1080, dpi=96, is_primary=False)
    for order in ([mon_b, mon_a], [mon_a, mon_b]):
        res = route_physical_point(order, (0.0, 500.0))
        assert res["ok"] is True
        assert res["monitor_id"] == "alpha"
        assert res["on_boundary"] is True
        assert res["candidate_count"] == 2


def test_cross_monitor_box_routing_spanning_and_contained() -> None:
    topology = _mixed_dpi_topology()

    # Fully contained box inside primary monitor.
    contained = (200.0, 200.0, 800.0, 600.0)
    r_contained = route_physical_box(topology, contained)
    assert r_contained["ok"] is True
    assert r_contained["monitor_id"] == "mon-primary"
    assert r_contained["fully_contained"] is True
    assert r_contained["spans_monitors"] is False
    assert r_contained["overlap_ratio"] == pytest.approx(1.0, abs=1e-9)
    assert r_contained["overlapping_monitor_ids"] == ("mon-primary",)

    # Spanning box: 200px wide on mon-left, 600px wide on mon-primary (height 400px).
    spanning = (-200.0, 100.0, 600.0, 500.0)
    r_span = route_physical_box(topology, spanning)
    assert r_span["ok"] is True
    assert r_span["monitor_id"] == "mon-primary"
    assert r_span["spans_monitors"] is True
    assert r_span["fully_contained"] is False
    assert set(r_span["overlapping_monitor_ids"]) == {"mon-left", "mon-primary"}
    assert r_span["overlap_area"] == pytest.approx(600.0 * 400.0, abs=1e-9)
    assert r_span["overlap_ratio"] == pytest.approx(0.75, abs=1e-9)

    # Logical box spanning across mon-left (logical x in [-1920, -384]) and a gap/adjacent check.
    left = MonitorDescriptor("left", -1000, 0, 0, 1000, dpi=96, is_primary=False)
    right = MonitorDescriptor("right", 0, 0, 1000, 1000, dpi=96, is_primary=False)
    r_log_span = route_logical_box([left, right], (-600.0, 100.0, 200.0, 500.0))
    assert r_log_span["ok"] is True
    assert r_log_span["space"] == "logical"
    assert r_log_span["monitor_id"] == "left"
    assert r_log_span["spans_monitors"] is True
    assert r_log_span["fully_contained"] is False
    assert r_log_span["overlap_ratio"] == pytest.approx(0.75, abs=1e-9)


def test_offscreen_and_gap_rejection() -> None:
    disjoint = [
        MonitorDescriptor("left", -1920, 0, -200, 1080, dpi=96),
        MonitorDescriptor("right", 200, 0, 2120, 1080, dpi=96),
    ]
    _assert_error(route_physical_point(disjoint, (0.0, 500.0)), "POINT_OFF_ALL_MONITORS")
    _assert_error(route_logical_point(disjoint, (0.0, 500.0)), "POINT_OFF_ALL_MONITORS")
    _assert_error(route_physical_point(disjoint, (5000.0, 5000.0)), "POINT_OFF_ALL_MONITORS")
    _assert_error(route_physical_box(disjoint, (-150.0, 100.0, 150.0, 400.0)), "BOX_OFF_ALL_MONITORS")
    _assert_error(route_logical_box(disjoint, (-150.0, 100.0, 150.0, 400.0)), "BOX_OFF_ALL_MONITORS")


def test_route_and_convert_point_and_box_all_space_pairs() -> None:
    topology = _mixed_dpi_topology()
    phys_pt = (-960.0, 540.0)  # center of mon-left (dpi=120)

    p2l = route_and_convert_point(topology, phys_pt, source_space="physical", target_space="logical")
    assert p2l["ok"] is True
    assert p2l["read_only"] is True
    assert p2l["monitor_id"] == "mon-left"
    assert p2l["source_space"] == "physical"
    assert p2l["space"] == "logical"
    assert p2l["source_point"] == phys_pt
    assert p2l["dpi"] == pytest.approx(120.0, abs=1e-9)

    l2p = route_and_convert_point(
        topology, p2l["point"], source_space="logical", target_space="physical"
    )
    assert l2p["ok"] is True
    assert l2p["monitor_id"] == "mon-left"
    assert l2p["source_space"] == "logical"
    assert l2p["space"] == "physical"
    assert l2p["point"][0] == pytest.approx(phys_pt[0], abs=1e-9)
    assert l2p["point"][1] == pytest.approx(phys_pt[1], abs=1e-9)

    # Identity conversions preserve exact values.
    p2p = route_and_convert_point(topology, phys_pt, source_space="physical", target_space="physical")
    assert p2p["ok"] is True
    assert p2p["point"] == phys_pt

    l2l = route_and_convert_point(
        topology, p2l["point"], source_space="logical", target_space="logical"
    )
    assert l2l["ok"] is True
    assert l2l["point"] == p2l["point"]

    # Boxes across all 4 space pairs.
    phys_box = (-1500.0, 200.0, -500.0, 800.0)
    b_p2l = route_and_convert_box(topology, phys_box, source_space="physical", target_space="logical")
    assert b_p2l["ok"] is True
    assert b_p2l["monitor_id"] == "mon-left"
    assert b_p2l["source_space"] == "physical"
    assert b_p2l["space"] == "logical"
    assert b_p2l["source_box"] == phys_box
    assert b_p2l["fully_contained"] is True
    assert b_p2l["spans_monitors"] is False

    b_l2p = route_and_convert_box(
        topology, b_p2l["box"], source_space="logical", target_space="physical"
    )
    assert b_l2p["ok"] is True
    assert b_l2p["monitor_id"] == "mon-left"
    for orig, roundtripped in zip(phys_box, b_l2p["box"], strict=True):
        assert roundtripped == pytest.approx(orig, abs=1e-9)

    b_p2p = route_and_convert_box(topology, phys_box, source_space="physical", target_space="physical")
    assert b_p2p["ok"] is True
    assert b_p2p["box"] == phys_box

    b_l2l = route_and_convert_box(
        topology, b_p2l["box"], source_space="logical", target_space="logical"
    )
    assert b_l2l["ok"] is True
    assert b_l2l["box"] == b_p2l["box"]


@pytest.mark.parametrize("bad_list", [[], ()])
def test_fail_closed_empty_monitor_list(bad_list: Any) -> None:
    validated, err = validate_monitors(bad_list)
    assert validated is None
    assert err == "EMPTY_MONITOR_LIST"
    _assert_error(route_physical_point(bad_list, (0.0, 0.0)), "EMPTY_MONITOR_LIST")


@pytest.mark.parametrize("bad_list", ["mon", {"left": 0}, None, 123])
def test_fail_closed_non_list_monitor_input(bad_list: Any) -> None:
    validated, err = validate_monitors(bad_list)
    assert validated is None
    assert err == "INVALID_MONITOR_LIST"
    _assert_error(route_physical_box(bad_list, (0, 0, 10, 10)), "INVALID_MONITOR_LIST")


@pytest.mark.parametrize("bad_dpi", [0, -96, math.nan, math.inf, -math.inf, True, False, "96", None])
def test_fail_closed_invalid_dpi(bad_dpi: Any) -> None:
    _assert_error(scale_point_by_dpi((10, 20), dpi=bad_dpi), "INVALID_DPI")
    _assert_error(scale_box_by_dpi((0, 0, 10, 20), dpi=bad_dpi), "INVALID_DPI")
    mon, err = validate_monitor({"left": 0, "top": 0, "right": 100, "bottom": 100, "dpi": bad_dpi})
    assert mon is None
    assert err == "INVALID_DPI"
    _assert_error(resolve_viewport_dpi_bounds((0, 0, 100, 100), bad_dpi), "INVALID_DPI")


def test_fail_closed_inverted_and_degenerate_monitors_and_boxes() -> None:
    mon, err = validate_monitor({"left": 100, "top": 0, "right": 0, "bottom": 100, "dpi": 96})
    assert mon is None
    assert err == "INVERTED_MONITOR_BOUNDS"

    mon, err = validate_monitor({"left": 100, "top": 0, "right": 100, "bottom": 100, "dpi": 96})
    assert mon is None
    assert err == "DEGENERATE_MONITOR_BOUNDS"

    mon, err = validate_monitor(
        {"left": 0, "top": 0, "right": 100, "bottom": 100, "dpi": 96, "is_primary": "yes"}
    )
    assert mon is None
    assert err == "INVALID_MONITOR"

    _assert_error(scale_box_by_dpi((100, 0, 50, 100), dpi=96), "INVERTED_BOX")
    _assert_error(scale_box_by_dpi((50, 0, 50, 100), dpi=96), "DEGENERATE_BOX")


@pytest.mark.parametrize("bad_coord", [math.nan, math.inf, -math.inf])
def test_fail_closed_non_finite_coordinates(bad_coord: float) -> None:
    topology = _mixed_dpi_topology()
    _assert_error(scale_point_by_dpi((bad_coord, 0), dpi=96), "NON_FINITE_COORDINATE")
    _assert_error(scale_box_by_dpi((0, 0, bad_coord, 10), dpi=96), "NON_FINITE_COORDINATE")
    _assert_error(route_physical_point(topology, (bad_coord, 0)), "NON_FINITE_COORDINATE")
    _assert_error(route_physical_box(topology, (0, 0, bad_coord, 10)), "NON_FINITE_COORDINATE")


def test_fail_closed_bool_coordinates_and_invalid_space() -> None:
    topology = _mixed_dpi_topology()
    _assert_error(scale_point_by_dpi((True, 10), dpi=96), "INVALID_POINT")
    _assert_error(scale_box_by_dpi((0, False, 10, 20), dpi=96), "INVALID_BOX")
    _assert_error(route_physical_point(topology, (False, 10)), "INVALID_POINT")
    _assert_error(scale_point_by_dpi((10, 20), dpi=96, target_space="normalized"), "INVALID_SPACE")
    _assert_error(
        route_and_convert_point(topology, (10, 10), source_space="bad", target_space="logical"),
        "INVALID_SPACE",
    )
    _assert_error(
        route_and_convert_box(topology, (0, 0, 10, 10), source_space="physical", target_space="bad"),
        "INVALID_SPACE",
    )


def test_large_4x4_grid_16_monitors_no_invented_caps() -> None:
    grid = _grid_4x4_monitors()
    expected_count = 4 * 4
    assert len(grid) == expected_count

    validated, err = validate_monitors(grid)
    assert err is None
    assert validated is not None
    assert len(validated) == len(grid)

    for mon in validated:
        center = (mon.left + mon.physical_width / 2.0, mon.top + mon.physical_height / 2.0)
        routed_phys = route_physical_point(validated, center)
        assert routed_phys["ok"] is True
        assert routed_phys["monitor_id"] == mon.monitor_id

        to_log = route_and_convert_point(
            validated, center, source_space="physical", target_space="logical"
        )
        assert to_log["ok"] is True
        assert to_log["monitor_id"] == mon.monitor_id

        back_phys = route_and_convert_point(
            validated, to_log["point"], source_space="logical", target_space="physical"
        )
        assert back_phys["ok"] is True
        assert back_phys["monitor_id"] == mon.monitor_id
        assert back_phys["point"][0] == pytest.approx(center[0], abs=1e-9)
        assert back_phys["point"][1] == pytest.approx(center[1], abs=1e-9)


def test_viewport_bounds_normalizer_integration() -> None:
    topology = _mixed_dpi_topology()

    # route_viewport_point & route_viewport_box delegate cleanly through router.
    phys_pt = (-1000.0, 400.0)
    routed_pt = route_viewport_point(
        topology, phys_pt, source_space="physical", target_space="logical"
    )
    assert routed_pt["ok"] is True
    assert routed_pt["read_only"] is True
    assert routed_pt["monitor_id"] == "mon-left"
    assert routed_pt["dpi"] == pytest.approx(120.0, abs=1e-9)

    pt_roundtrip = route_viewport_point(
        topology, routed_pt["point"], source_space="logical", target_space="physical"
    )
    assert pt_roundtrip["ok"] is True
    assert pt_roundtrip["point"][0] == pytest.approx(phys_pt[0], abs=1e-9)
    assert pt_roundtrip["point"][1] == pytest.approx(phys_pt[1], abs=1e-9)

    phys_box = (-1500.0, 100.0, -300.0, 900.0)
    routed_box = route_viewport_box(
        topology, phys_box, source_space="physical", target_space="logical"
    )
    assert routed_box["ok"] is True
    assert routed_box["monitor_id"] == "mon-left"
    assert routed_box["fully_contained"] is True

    _assert_error(
        route_viewport_point(topology, (99999.0, 99999.0)),
        "POINT_OFF_ALL_MONITORS",
    )

    # normalize/denormalize on negative-offset mixed-DPI window.
    raw = _left_window_raw_bounds(dpi=144)
    n_pt = normalize_viewport_point(raw, (-1300.0, 320.0), frame="window", space="physical")
    assert n_pt["ok"] is True
    assert n_pt["point"] == pytest.approx((0.25, 0.25), abs=1e-9)
    d_pt = denormalize_viewport_point(raw, n_pt["point"], frame="window", space="physical")
    assert d_pt["ok"] is True
    assert d_pt["point"][0] == pytest.approx(-1300.0, abs=1e-9)
    assert d_pt["point"][1] == pytest.approx(320.0, abs=1e-9)

    n_box = normalize_viewport_box(
        raw, (-1300.0, 320.0, -700.0, 720.0), frame="window", space="physical"
    )
    assert n_box["ok"] is True
    d_box = denormalize_viewport_box(raw, n_box["box"], frame="window", space="physical")
    assert d_box["ok"] is True
    for orig, back in zip((-1300.0, 320.0, -700.0, 720.0), d_box["box"], strict=True):
        assert back == pytest.approx(orig, abs=1e-9)

    # Delegated DPI scaling helpers preserve expected shape.
    p_log = physical_to_logical_point((-960.0, 480.0), dpi=192)
    assert p_log["ok"] is True
    assert p_log["space"] == "logical"
    p_back = logical_to_physical_point(p_log["point"], dpi=192)
    assert p_back["ok"] is True
    assert p_back["point"] == pytest.approx((-960.0, 480.0), abs=1e-9)

    b_log = physical_to_logical_box((-960.0, 0.0, 0.0, 480.0), dpi=192)
    assert b_log["ok"] is True
    assert b_log["space"] == "logical"
    b_back = logical_to_physical_box(b_log["box"], dpi=192)
    assert b_back["ok"] is True
    assert b_back["box"] == pytest.approx((-960.0, 0.0, 0.0, 480.0), abs=1e-9)
