"""Parity and latency sanity tests for surface_id_s0 and tile_cohere_s0."""

from __future__ import annotations

import time

from fractalpus.world_fabric import native_surface_id_bridge as surface_bridge
from fractalpus.world_fabric.dirty_tile_index import DirtyTileIndex
from fractalpus.world_fabric.native_tile_cohere_bridge import (
    BACKEND_PYTHON,
    ENGINE_NAME,
    check_tile_coherence,
    find_tile_cohere_binary,
)


def _strip_backend(result: dict) -> dict:
    return {k: v for k, v in result.items() if k != "backend"}


def test_surface_id_grounding_hash_determinism_and_distinctness() -> None:
    bounds = {"x1": 0, "y1": 0, "x2": 1920, "y2": 1080}
    dirty = [{"x1": 10, "y1": 20, "x2": 100, "y2": 200}]

    normalized_variants = [
        "  Window:Editor_01  ",
        "window:editor_01",
        "WINDOW:EDITOR_01",
    ]
    receipts = [
        surface_bridge.canonicalize(
            {"surface_id": name, "bounds": bounds, "dirty_regions": dirty}
        )
        for name in normalized_variants
    ]

    for receipt in receipts:
        assert receipt["ok"] is True
        assert receipt["surface_id"] == "window:editor_01"
        assert len(receipt["fingerprint"]) == 16
        assert receipt["fingerprint"] == receipt["fingerprint"].lower()

    assert len({r["fingerprint"] for r in receipts}) == 1

    distinct_ids = ["window:editor_01", "window:editor_02", "window:terminal_01"]
    distinct_fingerprints = {
        surface_bridge.canonicalize(
            {"surface_id": sid, "bounds": bounds, "dirty_regions": dirty}
        )["fingerprint"]
        for sid in distinct_ids
    }
    assert len(distinct_fingerprints) == len(distinct_ids)


def test_surface_id_boundary_inputs() -> None:
    # Minimal 1x1 surface with empty dirty regions.
    minimal = surface_bridge.canonicalize(
        {
            "surface_id": "pixel:origin",
            "bounds": {"x1": 0, "y1": 0, "x2": 1, "y2": 1},
            "dirty_regions": [],
        }
    )
    assert minimal["ok"] is True
    assert minimal["dirty_regions"] == []
    assert len(minimal["fingerprint"]) == 16

    # Clamped dirty region overlapping boundary produces deterministic output.
    clamped = surface_bridge.canonicalize(
        {
            "surface_id": "pixel:origin",
            "bounds": {"x1": 0, "y1": 0, "x2": 1, "y2": 1},
            "dirty_regions": [{"x1": 0, "y1": 0, "x2": 50, "y2": 50}],
        }
    )
    assert clamped["ok"] is True
    assert clamped["dirty_regions"] == [{"x1": 0.0, "y1": 0.0, "x2": 1.0, "y2": 1.0}]
    assert clamped["fingerprint"] != minimal["fingerprint"]

    # Outside-only dirty region clamps away and matches empty dirty regions.
    outside = surface_bridge.canonicalize(
        {
            "surface_id": "pixel:origin",
            "bounds": {"x1": 0, "y1": 0, "x2": 1, "y2": 1},
            "dirty_regions": [{"x1": 10, "y1": 10, "x2": 20, "y2": 20}],
        }
    )
    assert outside["ok"] is True
    assert outside["dirty_regions"] == []
    assert outside["fingerprint"] == minimal["fingerprint"]


def test_surface_id_health_engine_contract() -> None:
    health = surface_bridge.health()
    assert health["ok"] is True
    assert health["package"] == "surface_id_s0"
    assert health["unsafe_used"] is False
    assert health["crypto_std_used"] is False
    assert health["engine"] in {"python_stdlib_fallback", "blood_s0"}


def test_tile_cohere_parity_and_invalidation_cases() -> None:
    cases = [
        (5, 4, [{"tile_key": "0,0", "tile_epoch": 5, "digest": "d0"}]),
        (
            5,
            5,
            [
                {"tile_key": "0,0", "tile_epoch": 5, "digest": "ok"},
                {"tile_key": "1,0", "tile_epoch": 4, "digest": "stale"},
                {"tile_key": "2,0", "tile_epoch": 6, "digest": "future"},
                {"tile_key": "3,0", "tile_epoch": 5, "digest": ""},
            ],
        ),
        (3, 4, [{"tile_key": "0,0", "tile_epoch": 3, "digest": "reg"}]),
        (0, 0, []),
    ]

    blood_bin = find_tile_cohere_binary()
    for cur_epoch, prev_epoch, tiles in cases:
        py_res = check_tile_coherence(cur_epoch, prev_epoch, tiles, prefer_blood=False)
        assert py_res["ok"] is True
        assert py_res["engine"] == ENGINE_NAME
        assert py_res["backend"] == BACKEND_PYTHON

        if blood_bin is not None:
            blood_res = check_tile_coherence(cur_epoch, prev_epoch, tiles, prefer_blood=True)
            assert _strip_backend(blood_res) == _strip_backend(py_res)


def test_tile_cohere_resize_invalidation_and_distinct_digests() -> None:
    index = DirtyTileIndex(tile_size=8)

    frame_small = bytes([16] * (8 * 8 * 4))
    index.update_frame(frame_small, 8, 8, channels=4)
    before_resize = index.check_tile_coherence(previous_epoch=0)
    assert before_resize["ok"] is True
    assert before_resize["coherent"] is True
    assert before_resize["coherent_count"] == 1

    # Resize to 16x8 yields two tiles with distinct coordinates and valid coherence.
    frame_resized = bytes([32] * (16 * 8 * 4))
    index.update_frame(frame_resized, 16, 8, channels=4)
    after_resize = index.check_tile_coherence(previous_epoch=0)
    assert after_resize["ok"] is True
    assert after_resize["coherent"] is True
    assert after_resize["coherent_count"] == 2
    assert after_resize["invalid_count"] == 0

    # Distinct surface fingerprints for the two frame sizes.
    fp_small = surface_bridge.canonicalize(
        {
            "surface_id": "resize:test",
            "bounds": {"x1": 0, "y1": 0, "x2": 8, "y2": 8},
            "dirty_regions": [],
        }
    )["fingerprint"]
    fp_resized = surface_bridge.canonicalize(
        {
            "surface_id": "resize:test",
            "bounds": {"x1": 0, "y1": 0, "x2": 16, "y2": 8},
            "dirty_regions": [],
        }
    )["fingerprint"]
    assert fp_small != fp_resized


def test_parity_latency_sanity() -> None:
    start = time.monotonic()
    for i in range(50):
        s_res = surface_bridge.canonicalize(
            {
                "surface_id": f"win:latency_{i}",
                "bounds": {"x1": 0, "y1": 0, "x2": 1280, "y2": 720},
                "dirty_regions": [{"x1": 0, "y1": 0, "x2": 64, "y2": 64}],
            }
        )
        assert s_res["ok"] is True

        t_res = check_tile_coherence(
            i + 1,
            i,
            [{"tile_key": "0,0", "tile_epoch": i + 1, "digest": f"h{i}"}],
            prefer_blood=False,
        )
        assert t_res["ok"] is True
        assert t_res["coherent"] is True

    elapsed = time.monotonic() - start
    assert elapsed < 10.0
