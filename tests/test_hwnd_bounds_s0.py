"""Behavioral and parity tests for ``hwnd_bounds_s0`` and its pure-stdlib bridge."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.world_fabric.native_hwnd_bounds_bridge import (
    DEFAULT_DPI,
    canonicalize_hwnd_bounds,
    canonicalize_hwnd_bounds_stdlib,
    find_hwnd_bounds_binary,
)


def test_standard_100_pct_dpi_bounds() -> None:
    res = canonicalize_hwnd_bounds_stdlib(
        {
            "left": 100,
            "top": 200,
            "right": 900,
            "bottom": 800,
            "client_offset_x": 8,
            "client_offset_y": 31,
            "client_width": 784,
            "client_height": 561,
            "dpi": 96,
            "monitor_left": 0,
            "monitor_top": 0,
            "monitor_right": 1920,
            "monitor_bottom": 1080,
        }
    )
    assert res["ok"] is True
    assert res["backend"] == "stdlib_fallback"
    assert res["dpi"] == DEFAULT_DPI
    assert res["dpi_scale_pct"] == 100
    assert res["physical_width"] == 800
    assert res["physical_height"] == 600
    assert res["logical_left"] == 100
    assert res["logical_right"] == 900
    assert res["client_left"] == 108
    assert res["client_top"] == 231
    assert res["client_right"] == 892
    assert res["client_bottom"] == 792
    assert res["visible_width"] == 800
    assert res["visible_height"] == 600
    assert res["is_degenerate"] is False
    assert res["is_minimized"] is False
    assert res["is_offscreen"] is False
    assert res["is_inverted"] is False
    assert res["flags"] == ["OK"]


@pytest.mark.parametrize(
    ("dpi", "expected_pct", "expected_log_right"),
    [
        (96, 100, 1200),
        (120, 125, 960),
        (144, 150, 800),
        (192, 200, 600),
    ],
)
def test_dpi_scaling_factors(dpi: int, expected_pct: int, expected_log_right: int) -> None:
    res = canonicalize_hwnd_bounds_stdlib(
        {
            "left": 0,
            "top": 0,
            "right": 1200,
            "bottom": 600,
            "dpi": dpi,
        }
    )
    assert res["ok"] is True
    assert res["dpi"] == dpi
    assert res["dpi_scale_pct"] == expected_pct
    assert res["logical_right"] == expected_log_right


def test_minimized_sentinel_detection() -> None:
    res = canonicalize_hwnd_bounds_stdlib(
        {
            "left": -32000,
            "top": -32000,
            "right": -31840,
            "bottom": -31972,
            "dpi": 96,
            "monitor_left": 0,
            "monitor_top": 0,
            "monitor_right": 1920,
            "monitor_bottom": 1080,
        }
    )
    assert res["ok"] is True
    assert res["is_minimized"] is True
    assert res["is_offscreen"] is True
    assert res["visible_width"] == 0
    assert res["visible_height"] == 0
    assert "MINIMIZED" in res["flags"]
    assert "OFFSCREEN" in res["flags"]


def test_inverted_and_degenerate_rects() -> None:
    res = canonicalize_hwnd_bounds_stdlib(
        {
            "left": 500,
            "top": 400,
            "right": 300,
            "bottom": 200,
            "dpi": 96,
        }
    )
    assert res["ok"] is True
    assert res["is_inverted"] is True
    assert res["is_degenerate"] is True
    assert res["physical_width"] == 0
    assert res["physical_height"] == 0
    assert "INVERTED" in res["flags"]
    assert "DEGENERATE" in res["flags"]


def test_offscreen_and_clamped_monitor_intersection() -> None:
    clamped = canonicalize_hwnd_bounds_stdlib(
        {
            "left": -200,
            "top": 100,
            "right": 600,
            "bottom": 500,
            "dpi": 96,
            "monitor_left": 0,
            "monitor_top": 0,
            "monitor_right": 1920,
            "monitor_bottom": 1080,
        }
    )
    assert clamped["is_offscreen"] is False
    assert clamped["visible_left"] == 0
    assert clamped["visible_right"] == 600
    assert clamped["visible_width"] == 600
    assert "CLAMPED" in clamped["flags"]

    offscreen = canonicalize_hwnd_bounds_stdlib(
        {
            "left": 2000,
            "top": 100,
            "right": 2600,
            "bottom": 500,
            "dpi": 96,
            "monitor_left": 0,
            "monitor_top": 0,
            "monitor_right": 1920,
            "monitor_bottom": 1080,
        }
    )
    assert offscreen["is_offscreen"] is True
    assert offscreen["visible_width"] == 0
    assert "OFFSCREEN" in offscreen["flags"]


def test_malformed_and_empty_inputs_fail_safe() -> None:
    assert canonicalize_hwnd_bounds_stdlib("")["ok"] is False
    assert canonicalize_hwnd_bounds_stdlib("")["error"] == "EMPTY_INPUT"
    assert canonicalize_hwnd_bounds_stdlib("{bad json")["error"] == "MALFORMED_INPUT"
    assert canonicalize_hwnd_bounds_stdlib(json.dumps([1, 2, 3]))["error"] == "MALFORMED_INPUT"


def test_canonicalize_falls_back_when_binary_missing() -> None:
    with patch(
        "fractalpus.world_fabric.native_hwnd_bounds_bridge.find_hwnd_bounds_binary",
        return_value=None,
    ):
        res = canonicalize_hwnd_bounds({"left": 10, "top": 20, "right": 110, "bottom": 120})
    assert res["ok"] is True
    assert res["backend"] == "stdlib_fallback"
    assert res["physical_width"] == 100


def test_find_binary_explicit_missing_returns_none(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.exe"
    assert find_hwnd_bounds_binary(missing) is None
