"""Behavioral contract tests for the 4 World-Fabric native S0 bridges.

Verifies fallback/parity telemetry, stale-epoch rejection, deterministic
dirty-hash ordering, fail-closed tile-coherence semantics, and Canon Law 1
read-only perception invariants across:
- ``native_uia_cache_bridge``
- ``native_hwnd_bounds_bridge``
- ``native_dirty_hash_bridge``
- ``native_tile_coherence_bridge``
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus.world_fabric import (
    native_dirty_hash_bridge,
    native_hwnd_bounds_bridge,
    native_tile_coherence_bridge,
    native_uia_cache_bridge,
)


def _base_uia_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "window_id": "hwnd:1001",
        "tree_hash": "abc123",
        "cached_tree_hash": "abc123",
        "age_ms": 100,
        "ttl_ms": 5000,
        "focus_changed": False,
        "geometry_changed": False,
    }
    payload.update(overrides)
    return payload


def _base_hwnd_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "left": 100,
        "top": 100,
        "right": 900,
        "bottom": 700,
        "dpi": 96,
        "monitor_left": 0,
        "monitor_top": 0,
        "monitor_right": 1920,
        "monitor_bottom": 1080,
    }
    payload.update(overrides)
    return payload


def _base_tile_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "tile_id": "t-0-0",
        "cache_gen": 4,
        "frame_gen": 4,
        "cache_epoch": 2,
        "frame_epoch": 2,
        "cache_hash": "h1",
        "frame_hash": "h1",
        "ttl_ms": 1000,
        "age_ms": 50,
        "force_invalidate": False,
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# UIA cache bridge
# ---------------------------------------------------------------------------


def test_uia_cache_fresh_hit_and_fallback_telemetry() -> None:
    res = native_uia_cache_bridge.evaluate_uia_cache(
        _base_uia_payload(cache_epoch=7, frame_epoch=7),
        binary_path="__nonexistent_uia_bin__",
    )
    assert res["ok"] is True
    assert res["verdict"] == "hit"
    assert res["is_fresh"] is True
    assert res["read_only"] is True
    assert res["fallback_reason"] == "binary_not_found"


def test_uia_cache_rejects_stale_and_invalid_epochs() -> None:
    stale = native_uia_cache_bridge.evaluate_uia_cache_stdlib(
        _base_uia_payload(cache_epoch=3, frame_epoch=4)
    )
    assert stale["verdict"] == "stale"
    assert stale["is_fresh"] is False
    assert "STALE_EPOCH" in stale["reason_codes"]

    ooo = native_uia_cache_bridge.evaluate_uia_cache_stdlib(
        _base_uia_payload(cache_epoch=5, frame_epoch=4)
    )
    assert ooo["verdict"] == "stale"
    assert "OUT_OF_ORDER_EPOCH" in ooo["reason_codes"]

    neg = native_uia_cache_bridge.evaluate_uia_cache_stdlib(
        _base_uia_payload(cache_epoch=-1, frame_epoch=4)
    )
    assert neg["verdict"] == "stale"
    assert "INVALID_EPOCH" in neg["reason_codes"]

    partial = native_uia_cache_bridge.evaluate_uia_cache_stdlib(
        _base_uia_payload(cache_epoch=4)
    )
    assert partial["verdict"] == "stale"
    assert "EPOCH_MISMATCH" in partial["reason_codes"]


def test_uia_cache_native_bad_output_reports_fallback_reason(tmp_path: Path) -> None:
    fake_bin = tmp_path / "uia_cache_s0"
    fake_bin.write_text("stub", encoding="utf-8")

    with patch.object(
        native_uia_cache_bridge.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 0, stdout="not-json", stderr=""),
    ):
        res = native_uia_cache_bridge.evaluate_uia_cache(_base_uia_payload(), binary_path=fake_bin)
    assert res["ok"] is True
    assert res["fallback_reason"] == "invalid_json"
    assert res["read_only"] is True

    with patch.object(
        native_uia_cache_bridge.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps({"ok": True}), stderr=""),
    ):
        res2 = native_uia_cache_bridge.evaluate_uia_cache(_base_uia_payload(), binary_path=fake_bin)
    assert res2["fallback_reason"] == "invalid_schema"


# ---------------------------------------------------------------------------
# HWND bounds bridge
# ---------------------------------------------------------------------------


def test_hwnd_bounds_fallback_telemetry_and_read_only() -> None:
    res = native_hwnd_bounds_bridge.canonicalize_hwnd_bounds(
        _base_hwnd_payload(cache_epoch=2, frame_epoch=2),
        binary_path="__nonexistent_hwnd_bin__",
    )
    assert res["ok"] is True
    assert res["read_only"] is True
    assert res["fallback_reason"] == "binary_not_found"
    assert res["is_stale_epoch"] is False
    assert res["physical_width"] == 800
    assert res["physical_height"] == 600


def test_hwnd_bounds_flags_stale_and_invalid_epochs() -> None:
    stale = native_hwnd_bounds_bridge.canonicalize_hwnd_bounds_stdlib(
        _base_hwnd_payload(cache_epoch=1, frame_epoch=2)
    )
    assert stale["ok"] is True
    assert stale["is_stale_epoch"] is True
    assert "STALE_EPOCH" in stale["flags"]

    ooo = native_hwnd_bounds_bridge.canonicalize_hwnd_bounds_stdlib(
        _base_hwnd_payload(cache_epoch=3, frame_epoch=2)
    )
    assert ooo["is_stale_epoch"] is True
    assert "OUT_OF_ORDER_EPOCH" in ooo["flags"]

    neg = native_hwnd_bounds_bridge.canonicalize_hwnd_bounds_stdlib(
        _base_hwnd_payload(cache_epoch=-1, frame_epoch=2)
    )
    assert neg["is_stale_epoch"] is True
    assert "INVALID_EPOCH" in neg["flags"]

    malformed = native_hwnd_bounds_bridge.canonicalize_hwnd_bounds_stdlib(
        _base_hwnd_payload(cache_epoch="bad", frame_epoch=2)
    )
    assert malformed["ok"] is False
    assert malformed["error"] == "MALFORMED_INPUT"


# ---------------------------------------------------------------------------
# Dirty hash bridge
# ---------------------------------------------------------------------------


def test_dirty_hash_deterministic_order_and_ratio_bounds() -> None:
    prev_a = [
        {"tile_id": "t2", "x": 10, "y": 20, "digest": "d2"},
        {"tile_id": "t1", "x": 0, "y": 0, "digest": "d1"},
        {"tile_id": "t3", "x": 5, "y": 5, "digest": "d3"},
    ]
    curr_a = [
        {"tile_id": "t4", "x": 0, "y": 5, "digest": "d4"},
        {"tile_id": "t1", "x": 0, "y": 0, "digest": "d1-new"},
        {"tile_id": "t3", "x": 5, "y": 5, "digest": "d3"},
    ]

    res_a = native_dirty_hash_bridge.compute_dirty_hash_delta(
        prev_a, curr_a, binary_path="__nonexistent_dirty_bin__"
    )
    res_b = native_dirty_hash_bridge.compute_dirty_hash_delta(
        list(reversed(prev_a)),
        list(reversed(curr_a)),
        binary_path="__nonexistent_dirty_bin__",
    )

    assert res_a["ok"] is True
    assert res_a["read_only"] is True
    assert res_a["fallback_reason"] == "binary_not_found"
    assert res_a["dirty"] == res_b["dirty"]
    assert 0.0 <= res_a["dirty_ratio"] <= 1.0
    assert res_a["unchanged_count"] == 1
    assert [d["tile_id"] for d in res_a["dirty"]] == ["t1", "t4", "t2"]


def test_dirty_hash_rejects_stale_and_invalid_epochs() -> None:
    stale = native_dirty_hash_bridge.compute_dirty_hash_delta(
        [], [], prev_epoch=5, curr_epoch=4, binary_path="__nonexistent_dirty_bin__"
    )
    assert stale["ok"] is False
    assert stale["error"] == "STALE_EPOCH"
    assert stale["read_only"] is True

    invalid = native_dirty_hash_bridge.compute_dirty_hash_delta(
        [], [], prev_epoch=-1, curr_epoch=0, binary_path="__nonexistent_dirty_bin__"
    )
    assert invalid["ok"] is False
    assert invalid["error"] == "INVALID_EPOCH"


# ---------------------------------------------------------------------------
# Tile coherence bridge
# ---------------------------------------------------------------------------


def test_tile_coherence_hit_stale_and_malformed_input() -> None:
    hit = native_tile_coherence_bridge.evaluate_tile_coherence(
        _base_tile_payload(), binary_path="__nonexistent_tile_bin__"
    )
    assert hit["ok"] is True
    assert hit["coherent"] is True
    assert hit["action"] == "hit"
    assert hit["read_only"] is True
    assert hit["fallback_reason"] == "binary_not_found"

    stale = native_tile_coherence_bridge.evaluate_tile_coherence_stdlib(
        _base_tile_payload(cache_epoch=1, frame_epoch=2, cache_gen=3, frame_gen=4)
    )
    assert stale["coherent"] is False
    assert stale["action"] == "invalidate"
    assert "EPOCH_MISMATCH" in stale["reason_codes"]
    assert "STALE_GENERATION" in stale["reason_codes"]

    malformed = native_tile_coherence_bridge.evaluate_tile_coherence_stdlib(
        _base_tile_payload(cache_gen="not-an-int")
    )
    assert malformed["ok"] is False
    assert malformed["coherent"] is False
    assert malformed["action"] == "invalidate"
    assert malformed["reason_codes"] == ["MALFORMED_INPUT"]


# ---------------------------------------------------------------------------
# Canon Law 1 & Zero Invented Caps static contract
# ---------------------------------------------------------------------------


def test_world_fabric_native_bridges_canon_law_1_and_no_invented_caps() -> None:
    bridge_files = (
        Path(native_uia_cache_bridge.__file__),
        Path(native_hwnd_bounds_bridge.__file__),
        Path(native_dirty_hash_bridge.__file__),
        Path(native_tile_coherence_bridge.__file__),
    )
    forbidden_tokens = (
        "HARD_CAP_",
        "MAX_WORKERS",
        "MAX_TABS",
        "pyautogui",
        "SendInput",
        "WM_SETTEXT",
    )
    for path in bridge_files:
        text = path.read_text(encoding="utf-8")
        for token in forbidden_tokens:
            assert token not in text, f"Forbidden token {token!r} found in {path.name}"
