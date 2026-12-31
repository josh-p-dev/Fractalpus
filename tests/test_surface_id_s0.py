"""Tests for fractalpus.world_fabric.native_surface_id_bridge (surface_id_s0)."""

from __future__ import annotations

import json
import math
import subprocess
import sys

from fractalpus.world_fabric import native_surface_id_bridge as bridge


def test_health_receipt() -> None:
    receipt = bridge.health()
    assert receipt["ok"] is True
    assert receipt["package"] == "surface_id_s0"
    assert receipt["unsafe_used"] is False
    assert receipt["crypto_std_used"] is False
    assert receipt["engine"] in {"python_stdlib_fallback", "blood_s0"}


def test_surface_id_determinism() -> None:
    bounds = {"x1": 0, "y1": 0, "x2": 1920, "y2": 1080}
    dirty_regions = [{"x1": 10, "y1": 20, "x2": 100, "y2": 200}]

    variants = [
        "  Window:Main_01  ",
        "window:main_01",
        "WINDOW:Main_01",
    ]
    receipts = [
        bridge.canonicalize(
            {
                "surface_id": variant,
                "bounds": bounds,
                "dirty_regions": dirty_regions,
            }
        )
        for variant in variants
    ]

    for receipt in receipts:
        assert receipt["ok"] is True
        assert receipt["surface_id"] == "window:main_01"
        assert len(receipt["fingerprint"]) == 16
        assert receipt["fingerprint"] == receipt["fingerprint"].lower()

    assert len({r["surface_id"] for r in receipts}) == 1
    assert len({r["fingerprint"] for r in receipts}) == 1

    ws_a = bridge.canonicalize(
        {"surface_id": "  Window   Main_01  ", "bounds": bounds, "dirty_regions": dirty_regions}
    )
    ws_b = bridge.canonicalize(
        {"surface_id": "WINDOW:\tMain_01", "bounds": bounds, "dirty_regions": dirty_regions}
    )
    assert ws_a["ok"] is True
    assert ws_a["surface_id"] == "window main_01"
    assert ws_b["ok"] is True
    assert ws_b["surface_id"] == "window: main_01"


def test_dirty_region_sort_merge_and_clamp() -> None:
    payload = {
        "surface_id": "panel:alpha",
        "bounds": {"x1": 0, "y1": 0, "x2": 100, "y2": 100},
        "dirty_regions": [
            # Out of order, overlaps with next after clamp
            {"x1": 50, "y1": 50, "x2": 150, "y2": 120},
            # Completely outside bounds (degenerate after clamp -> dropped)
            {"x1": 120, "y1": 120, "x2": 200, "y2": 200},
            # Overlapping & touching group at top-left
            {"x1": 10, "y1": 10, "x2": 30, "y2": 30},
            {"x1": 30, "y1": 10, "x2": 40, "y2": 25},
            # Touching the bottom-right region at (50, 50)
            {"x1": 45, "y1": 45, "x2": 50, "y2": 50},
        ],
    }

    receipt = bridge.canonicalize(payload)
    assert receipt["ok"] is True
    assert receipt["dirty_regions"] == [
        {"x1": 10.0, "y1": 10.0, "x2": 40.0, "y2": 30.0},
        {"x1": 45.0, "y1": 45.0, "x2": 100.0, "y2": 100.0},
    ]


def test_invalid_bounds_and_negative_coords_rejected() -> None:
    invalid_bounds_cases = [
        {"x1": 10, "y1": 0, "x2": 10, "y2": 100},  # degenerate x
        {"x1": 20, "y1": 0, "x2": 10, "y2": 100},  # inverted x
        {"x1": 0, "y1": 50, "x2": 100, "y2": 50},  # degenerate y
        {"x1": 0, "y1": 60, "x2": 100, "y2": 50},  # inverted y
    ]
    for bad_bounds in invalid_bounds_cases:
        receipt = bridge.canonicalize(
            {
                "surface_id": "win:bounds",
                "bounds": bad_bounds,
                "dirty_regions": [],
            }
        )
        assert receipt["ok"] is False
        assert receipt["error"] == "invalid_bounds"

    negative_cases = [
        {"bounds": {"x1": -1, "y1": 0, "x2": 100, "y2": 100}, "dirty_regions": []},
        {
            "bounds": {"x1": 0, "y1": 0, "x2": 100, "y2": 100},
            "dirty_regions": [{"x1": 0, "y1": -5, "x2": 10, "y2": 10}],
        },
    ]
    for bad_payload in negative_cases:
        receipt = bridge.canonicalize({"surface_id": "win:neg", **bad_payload})
        assert receipt["ok"] is False
        assert receipt["error"] == "negative_coord"


def test_empty_id_and_non_finite_rejected() -> None:
    for empty_id in ("", "   ", "\t\n"):
        receipt = bridge.canonicalize(
            {
                "surface_id": empty_id,
                "bounds": {"x1": 0, "y1": 0, "x2": 100, "y2": 100},
                "dirty_regions": [],
            }
        )
        assert receipt["ok"] is False
        assert receipt["error"] == "empty_surface_id"

    for bad_val in (math.nan, math.inf, -math.inf):
        receipt = bridge.canonicalize(
            {
                "surface_id": "win:nonfinite",
                "bounds": {"x1": 0, "y1": 0, "x2": bad_val, "y2": 100},
                "dirty_regions": [],
            }
        )
        assert receipt["ok"] is False
        assert receipt["error"] == "non_finite_numeric_field"


def test_malformed_json_error_receipt() -> None:
    receipt = bridge.canonicalize_json("{not valid json")
    assert receipt["ok"] is False
    assert receipt["error"] == "malformed_json"


def test_cli_live_entrypoint() -> None:
    health_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.world_fabric.native_surface_id_bridge", "--health"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert health_proc.returncode == 0
    health_data = json.loads(health_proc.stdout)
    assert health_data["ok"] is True
    assert health_data["package"] == "surface_id_s0"
    assert health_data["unsafe_used"] is False
    assert health_data["crypto_std_used"] is False

    payload = json.dumps(
        {
            "surface_id": "  CLI:Surface  ",
            "bounds": {"x1": 0, "y1": 0, "x2": 800, "y2": 600},
            "dirty_regions": [{"x1": 0, "y1": 0, "x2": 50, "y2": 50}],
        }
    )
    canon_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.world_fabric.native_surface_id_bridge",
            "canonicalize",
            payload,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert canon_proc.returncode == 0
    canon_data = json.loads(canon_proc.stdout)
    assert canon_data["ok"] is True
    assert canon_data["surface_id"] == "cli:surface"
    assert len(canon_data["fingerprint"]) == 16
