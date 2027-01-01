"""Behavioral tests for multi-monitor DPI-aware viewport bounds normalization."""

from __future__ import annotations

import math

import pytest

from fractalpus.world_fabric import native_hwnd_bounds_bridge as bridge
from fractalpus.world_fabric import viewport_bounds_normalizer as norm
from fractalpus.world_fabric.viewport_bounds_normalizer import (
    VALID_FRAMES,
    VALID_SPACES,
    denormalize_viewport_box,
    denormalize_viewport_point,
    logical_to_physical_box,
    logical_to_physical_point,
    normalize_viewport_box,
    normalize_viewport_point,
    physical_to_logical_box,
    physical_to_logical_point,
)

DPI_LEVELS = (96, 120, 144, 192, 240)


def _left_monitor_bounds(dpi: int = 96) -> dict[str, int]:
    """Return a window residing on a secondary monitor with negative X offsets."""
    return {
        "left": -1600,
        "top": 100,
        "right": -400,
        "bottom": 900,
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


def _client_frame_bounds(dpi: int = 96) -> dict[str, int]:
    """Return a window with non-zero titlebar/border client offsets."""
    return {
        "left": 100,
        "top": 100,
        "right": 1100,
        "bottom": 900,
        "client_offset_x": 8,
        "client_offset_y": 32,
        "client_width": 984,
        "client_height": 760,
        "dpi": dpi,
        "monitor_left": 0,
        "monitor_top": 0,
        "monitor_right": 1920,
        "monitor_bottom": 1080,
    }


def _assert_error(res: dict[str, object], expected_error: str | None = None) -> None:
    assert res["ok"] is False
    assert res["read_only"] is True
    assert isinstance(res.get("error"), str)
    assert res["error"]
    if expected_error is not None:
        assert res["error"] == expected_error


def test_public_constants_and_exports() -> None:
    assert VALID_FRAMES == ("window", "client")
    assert VALID_SPACES == ("physical", "logical")
    assert hasattr(norm, "__all__")
    for name in (
        "VALID_FRAMES",
        "VALID_SPACES",
        "physical_to_logical_point",
        "logical_to_physical_point",
        "physical_to_logical_box",
        "logical_to_physical_box",
        "normalize_viewport_point",
        "denormalize_viewport_point",
        "normalize_viewport_box",
        "denormalize_viewport_box",
    ):
        assert name in norm.__all__


@pytest.mark.parametrize("space", ("physical", "logical"))
@pytest.mark.parametrize("dpi", (96, 144, 192))
def test_negative_multimonitor_point_and_box_round_trip(space: str, dpi: int) -> None:
    bounds = _left_monitor_bounds(dpi=dpi)
    scale = bridge.DEFAULT_DPI / dpi if space == "logical" else 1.0

    # Window spans x in [-1600, -400] (w=1200), y in [100, 900] (h=800).
    phys_point = (-1300.0, 300.0)
    phys_box = (-1450.0, 200.0, -700.0, 700.0)
    point = (phys_point[0] * scale, phys_point[1] * scale)
    box = tuple(v * scale for v in phys_box)

    norm_pt = normalize_viewport_point(bounds, point, frame="window", space=space)
    assert norm_pt["ok"] is True
    assert norm_pt["read_only"] is True
    assert norm_pt["frame"] == "window"
    assert norm_pt["space"] == "normalized"
    assert norm_pt["source_space"] == space
    assert norm_pt["dpi"] == pytest.approx(float(dpi), abs=1e-9)
    assert norm_pt["point"][0] == pytest.approx(0.25, abs=1e-9)
    assert norm_pt["point"][1] == pytest.approx(0.25, abs=1e-9)

    denorm_pt = denormalize_viewport_point(
        bounds, norm_pt["point"], frame="window", space=space
    )
    assert denorm_pt["ok"] is True
    assert denorm_pt["read_only"] is True
    assert denorm_pt["space"] == space
    assert denorm_pt["point"] == pytest.approx(point, abs=1e-9)

    norm_bx = normalize_viewport_box(bounds, box, frame="window", space=space)
    assert norm_bx["ok"] is True
    assert norm_bx["read_only"] is True
    assert norm_bx["frame"] == "window"
    assert norm_bx["space"] == "normalized"
    assert norm_bx["source_space"] == space
    assert norm_bx["box"] == pytest.approx((0.125, 0.125, 0.75, 0.75), abs=1e-9)

    denorm_bx = denormalize_viewport_box(
        bounds, norm_bx["box"], frame="window", space=space
    )
    assert denorm_bx["ok"] is True
    assert denorm_bx["read_only"] is True
    assert denorm_bx["space"] == space
    assert denorm_bx["box"] == pytest.approx(box, abs=1e-9)

    # Corner exactness: (0.0, 0.0) and (1.0, 1.0) map to window min/max corners.
    corner_min = denormalize_viewport_point(
        bounds, (0.0, 0.0), frame="window", space=space
    )
    corner_max = denormalize_viewport_point(
        bounds, (1.0, 1.0), frame="window", space=space
    )
    assert corner_min["point"] == pytest.approx((-1600.0 * scale, 100.0 * scale), abs=1e-9)
    assert corner_max["point"] == pytest.approx((-400.0 * scale, 900.0 * scale), abs=1e-9)


@pytest.mark.parametrize("dpi", DPI_LEVELS)
def test_high_dpi_point_and_box_conversions_round_trip(dpi: int) -> None:
    pt = (-1234.5, 678.25)
    bx = (-1500.25, 120.5, -250.75, 840.0)
    scale = bridge.DEFAULT_DPI / dpi

    log_pt = physical_to_logical_point(pt, dpi=dpi)
    assert log_pt["ok"] is True
    assert log_pt["read_only"] is True
    assert log_pt["space"] == "logical"
    assert log_pt["dpi"] == pytest.approx(float(dpi), abs=1e-9)
    assert log_pt["point"] == pytest.approx((pt[0] * scale, pt[1] * scale), abs=1e-9)

    back_pt = logical_to_physical_point(log_pt["point"], dpi=dpi)
    assert back_pt["ok"] is True
    assert back_pt["read_only"] is True
    assert back_pt["space"] == "physical"
    assert back_pt["point"] == pytest.approx(pt, abs=1e-9)

    log_bx = physical_to_logical_box(bx, dpi=dpi)
    assert log_bx["ok"] is True
    assert log_bx["read_only"] is True
    assert log_bx["space"] == "logical"
    assert log_bx["dpi"] == pytest.approx(float(dpi), abs=1e-9)
    assert log_bx["box"] == pytest.approx(tuple(v * scale for v in bx), abs=1e-9)

    back_bx = logical_to_physical_box(log_bx["box"], dpi=dpi)
    assert back_bx["ok"] is True
    assert back_bx["read_only"] is True
    assert back_bx["space"] == "physical"
    assert back_bx["box"] == pytest.approx(bx, abs=1e-9)


@pytest.mark.parametrize("dpi", DPI_LEVELS)
@pytest.mark.parametrize("space", ("physical", "logical"))
def test_high_dpi_viewport_normalize_denormalize_round_trip(dpi: int, space: str) -> None:
    bounds = _left_monitor_bounds(dpi=dpi)
    scale = bridge.DEFAULT_DPI / dpi if space == "logical" else 1.0

    pt = (-1000.0 * scale, 500.0 * scale)
    bx = (-1400.0 * scale, 220.0 * scale, -600.0 * scale, 820.0 * scale)

    npt = normalize_viewport_point(bounds, pt, frame="window", space=space)
    assert npt["ok"] is True
    assert npt["read_only"] is True
    dpt = denormalize_viewport_point(bounds, npt["point"], frame="window", space=space)
    assert dpt["ok"] is True
    assert dpt["read_only"] is True
    assert dpt["point"] == pytest.approx(pt, abs=1e-9)

    nbx = normalize_viewport_box(bounds, bx, frame="window", space=space)
    assert nbx["ok"] is True
    assert nbx["read_only"] is True
    dbx = denormalize_viewport_box(bounds, nbx["box"], frame="window", space=space)
    assert dbx["ok"] is True
    assert dbx["read_only"] is True
    assert dbx["box"] == pytest.approx(bx, abs=1e-9)


def test_client_rect_offset_titlebar_behavior() -> None:
    bounds = _client_frame_bounds(dpi=96)
    # Window: [100, 100, 1100, 900]; Client: [108, 132, 1092, 892].
    titlebar_pt = (500.0, 115.0)

    win_res = normalize_viewport_point(bounds, titlebar_pt, frame="window", space="physical")
    assert win_res["ok"] is True
    assert win_res["read_only"] is True
    assert win_res["frame"] == "window"
    assert win_res["point"][0] == pytest.approx(0.4, abs=1e-9)
    assert win_res["point"][1] == pytest.approx(15.0 / 800.0, abs=1e-9)

    cli_res = normalize_viewport_point(bounds, titlebar_pt, frame="client", space="physical")
    _assert_error(cli_res, "OUT_OF_BOUNDS_POINT")

    # Interior client point has distinct normalized coordinates across frames.
    interior = (600.0, 512.0)
    win_int = normalize_viewport_point(bounds, interior, frame="window", space="physical")
    cli_int = normalize_viewport_point(bounds, interior, frame="client", space="physical")
    assert win_int["ok"] is True
    assert cli_int["ok"] is True
    assert win_int["point"][0] == pytest.approx(0.5, abs=1e-9)
    assert win_int["point"][1] == pytest.approx(412.0 / 800.0, abs=1e-9)
    assert cli_int["point"][0] == pytest.approx((600.0 - 108.0) / 984.0, abs=1e-9)
    assert cli_int["point"][1] == pytest.approx((512.0 - 132.0) / 760.0, abs=1e-9)
    assert denormalize_viewport_point(
        bounds, cli_int["point"], frame="client", space="physical"
    )["point"] == pytest.approx(interior, abs=1e-9)


@pytest.mark.parametrize("bad_val", (math.nan, math.inf, -math.inf))
def test_reject_non_finite_values(bad_val: float) -> None:
    bounds = _left_monitor_bounds()
    _assert_error(physical_to_logical_point((bad_val, 10.0)), "NON_FINITE_COORDINATE")
    _assert_error(logical_to_physical_point((10.0, bad_val)), "NON_FINITE_COORDINATE")
    _assert_error(
        physical_to_logical_box((bad_val, 10.0, 20.0, 30.0)),
        "NON_FINITE_COORDINATE",
    )
    _assert_error(
        logical_to_physical_box((0.0, 10.0, bad_val, 30.0)),
        "NON_FINITE_COORDINATE",
    )
    _assert_error(normalize_viewport_point(bounds, (bad_val, 200.0)), "NON_FINITE_COORDINATE")
    _assert_error(denormalize_viewport_point(bounds, (0.5, bad_val)), "NON_FINITE_COORDINATE")
    _assert_error(
        normalize_viewport_box(bounds, (-1500.0, 200.0, bad_val, 500.0)),
        "NON_FINITE_COORDINATE",
    )
    _assert_error(
        denormalize_viewport_box(bounds, (0.1, bad_val, 0.5, 0.8)),
        "NON_FINITE_COORDINATE",
    )
    _assert_error(physical_to_logical_point((10.0, 20.0), dpi=bad_val), "INVALID_DPI")
    _assert_error(logical_to_physical_box((0.0, 0.0, 10.0, 10.0), dpi=bad_val), "INVALID_DPI")


def test_reject_bool_and_invalid_dpi() -> None:
    bounds = _left_monitor_bounds()
    _assert_error(physical_to_logical_point((True, 10.0)), "INVALID_POINT")
    _assert_error(logical_to_physical_point((10.0, False)), "INVALID_POINT")
    _assert_error(physical_to_logical_box((False, 10.0, 20.0, 30.0)), "INVALID_BOX")
    _assert_error(logical_to_physical_box((0.0, 10.0, True, 30.0)), "INVALID_BOX")
    _assert_error(normalize_viewport_point(bounds, (True, 200.0)), "INVALID_POINT")
    _assert_error(denormalize_viewport_point(bounds, (False, 0.5)), "INVALID_POINT")
    _assert_error(physical_to_logical_point((10.0, 20.0), dpi=True), "INVALID_DPI")
    _assert_error(physical_to_logical_point((10.0, 20.0), dpi=0), "INVALID_DPI")
    _assert_error(logical_to_physical_point((10.0, 20.0), dpi=-96), "INVALID_DPI")


@pytest.mark.parametrize(
    "bad_box",
    (
        (-500.0, 200.0, -700.0, 600.0),
        (-1200.0, 700.0, -600.0, 300.0),
    ),
)
def test_reject_inverted_boxes(bad_box: tuple[float, float, float, float]) -> None:
    bounds = _left_monitor_bounds()
    _assert_error(physical_to_logical_box(bad_box), "INVERTED_BOX")
    _assert_error(logical_to_physical_box(bad_box), "INVERTED_BOX")
    _assert_error(normalize_viewport_box(bounds, bad_box), "INVERTED_BOX")
    _assert_error(denormalize_viewport_box(bounds, (0.8, 0.2, 0.3, 0.7)), "INVERTED_BOX")


@pytest.mark.parametrize(
    "bad_box",
    (
        (-1000.0, 200.0, -1000.0, 600.0),
        (-1200.0, 400.0, -600.0, 400.0),
    ),
)
def test_reject_degenerate_boxes(bad_box: tuple[float, float, float, float]) -> None:
    bounds = _left_monitor_bounds()
    _assert_error(physical_to_logical_box(bad_box), "DEGENERATE_BOX")
    _assert_error(logical_to_physical_box(bad_box), "DEGENERATE_BOX")
    _assert_error(normalize_viewport_box(bounds, bad_box), "DEGENERATE_BOX")
    _assert_error(denormalize_viewport_box(bounds, (0.5, 0.2, 0.5, 0.8)), "DEGENERATE_BOX")


@pytest.mark.parametrize("bad_pt", ((-0.01, 0.5), (1.01, 0.5), (0.5, -0.01), (0.5, 1.01)))
def test_reject_oob_normalized_point(bad_pt: tuple[float, float]) -> None:
    _assert_error(
        denormalize_viewport_point(_left_monitor_bounds(), bad_pt),
        "OUT_OF_BOUNDS_NORMALIZED",
    )


@pytest.mark.parametrize(
    "bad_box",
    (
        (-0.1, 0.2, 0.5, 0.8),
        (0.2, -0.1, 0.5, 0.8),
        (0.2, 0.2, 1.1, 0.8),
        (0.2, 0.2, 0.8, 1.1),
    ),
)
def test_reject_oob_normalized_box(bad_box: tuple[float, float, float, float]) -> None:
    _assert_error(
        denormalize_viewport_box(_left_monitor_bounds(), bad_box),
        "OUT_OF_BOUNDS_NORMALIZED",
    )


def test_reject_oob_viewport_point_and_box_without_clamping() -> None:
    bounds = _left_monitor_bounds()
    _assert_error(
        normalize_viewport_point(bounds, (-1601.0, 200.0)),
        "OUT_OF_BOUNDS_POINT",
    )
    _assert_error(
        normalize_viewport_point(bounds, (-399.0, 200.0)),
        "OUT_OF_BOUNDS_POINT",
    )
    _assert_error(
        normalize_viewport_box(bounds, (-1650.0, 200.0, -500.0, 800.0)),
        "OUT_OF_BOUNDS_BOX",
    )
    _assert_error(
        normalize_viewport_box(bounds, (-1500.0, 200.0, -350.0, 800.0)),
        "OUT_OF_BOUNDS_BOX",
    )


def test_reject_invalid_frame_and_space() -> None:
    bounds = _left_monitor_bounds()
    _assert_error(normalize_viewport_point(bounds, (-1000.0, 500.0), frame="screen"), "INVALID_FRAME")
    _assert_error(denormalize_viewport_point(bounds, (0.5, 0.5), frame="screen"), "INVALID_FRAME")
    _assert_error(normalize_viewport_point(bounds, (-1000.0, 500.0), space="css"), "INVALID_SPACE")
    _assert_error(denormalize_viewport_box(bounds, (0.1, 0.1, 0.9, 0.9), space="css"), "INVALID_SPACE")


def test_reject_invalid_viewport_states_and_malformed_raw() -> None:
    minimized = {
        **_left_monitor_bounds(),
        "left": -32000,
        "top": -32000,
        "right": -31000,
        "bottom": -31200,
    }
    _assert_error(normalize_viewport_point(minimized, (-31500.0, -31500.0)), "VIEWPORT_MINIMIZED")

    inverted = {**_left_monitor_bounds(), "left": -400, "right": -1600}
    _assert_error(normalize_viewport_point(inverted, (-1000.0, 500.0)), "VIEWPORT_INVERTED")

    degenerate = {**_left_monitor_bounds(), "left": -1000, "right": -1000}
    _assert_error(normalize_viewport_point(degenerate, (-1000.0, 500.0)), "VIEWPORT_DEGENERATE")

    offscreen = {
        **_left_monitor_bounds(),
        "left": 500,
        "right": 1200,
        "monitor_left": -1920,
        "monitor_right": 0,
    }
    _assert_error(normalize_viewport_point(offscreen, (800.0, 500.0)), "VIEWPORT_OFFSCREEN")

    stale = {**_left_monitor_bounds(), "cache_epoch": 1, "frame_epoch": 2}
    _assert_error(normalize_viewport_point(stale, (-1000.0, 500.0)), "VIEWPORT_STALE_EPOCH")

    _assert_error(normalize_viewport_point("{bad json", (0.0, 0.0)))


def test_bridge_exports_and_parity() -> None:
    assert isinstance(bridge.DEFAULT_DPI, int)
    assert isinstance(bridge.MINIMIZED_SENTINEL, int)
    for fn_name in (
        "canonicalize_hwnd_bounds",
        "canonicalize_hwnd_bounds_stdlib",
        "find_hwnd_bounds_binary",
        "normalize_viewport_box",
        "denormalize_viewport_point",
    ):
        assert hasattr(bridge, fn_name)
        assert callable(getattr(bridge, fn_name))
        assert fn_name in bridge.__all__

    bounds = _left_monitor_bounds(dpi=144)
    box = (-1400.0, 200.0, -600.0, 800.0)
    assert bridge.normalize_viewport_box(
        bounds, box, frame="window", space="physical"
    ) == normalize_viewport_box(bounds, box, frame="window", space="physical")

    npt = (0.25, 0.75)
    assert bridge.denormalize_viewport_point(
        bounds, npt, frame="window", space="logical"
    ) == denormalize_viewport_point(bounds, npt, frame="window", space="logical")
