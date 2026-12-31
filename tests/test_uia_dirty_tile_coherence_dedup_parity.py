"""Parity, fail-closed invalidation, and anti-cap tests for VT-1 perception dedup bridges."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.world_fabric.native_tile_coherence_bridge import (
    evaluate_tile_coherence,
    evaluate_tile_coherence_stdlib,
)
from fractalpus.world_fabric.native_uia_cache_bridge import (
    evaluate_uia_cache,
    evaluate_uia_cache_stdlib,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_uia_cache_hit_miss_and_stale_reasons() -> None:
    hit = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-1",
            "tree_hash": "h1",
            "cached_tree_hash": "h1",
            "age_ms": 100,
            "ttl_ms": 5000,
            "focus_changed": False,
            "geometry_changed": False,
        }
    )
    assert hit["ok"] is True
    assert hit["read_only"] is True
    assert hit["verdict"] == "hit"
    assert hit["is_fresh"] is True
    assert hit["reason_codes"] == ["FRESH"]

    miss = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-1",
            "tree_hash": "h1",
            "cached_tree_hash": "",
        }
    )
    assert miss["ok"] is True
    assert miss["verdict"] == "miss"
    assert miss["reason_codes"] == ["CACHE_MISS"]

    invalid_key = evaluate_uia_cache_stdlib({"window_id": "   ", "tree_hash": "h1"})
    assert invalid_key["verdict"] == "miss"
    assert invalid_key["reason_codes"] == ["INVALID_KEY"]

    stale = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-1",
            "tree_hash": "h2",
            "cached_tree_hash": "h1",
            "age_ms": 5000,
            "ttl_ms": 5000,
            "focus_changed": True,
            "geometry_changed": True,
        }
    )
    assert stale["verdict"] == "stale"
    assert stale["is_fresh"] is False
    assert stale["reason_codes"] == [
        "TREE_HASH_MISMATCH",
        "FOCUS_CHANGED",
        "GEOMETRY_CHANGED",
        "TTL_EXPIRED",
    ]


def test_uia_cache_epoch_and_fail_closed_inputs() -> None:
    stale_epoch = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-1",
            "tree_hash": "h1",
            "cached_tree_hash": "h1",
            "cache_epoch": 2,
            "frame_epoch": 5,
        }
    )
    assert stale_epoch["verdict"] == "stale"
    assert stale_epoch["reason_codes"] == ["STALE_EPOCH"]

    ooo_epoch = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-1",
            "tree_hash": "h1",
            "cached_tree_hash": "h1",
            "cache_epoch": 7,
            "frame_epoch": 5,
        }
    )
    assert ooo_epoch["reason_codes"] == ["OUT_OF_ORDER_EPOCH"]

    mismatch_epoch = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-1",
            "tree_hash": "h1",
            "cached_tree_hash": "h1",
            "cache_epoch": 3,
        }
    )
    assert mismatch_epoch["reason_codes"] == ["EPOCH_MISMATCH"]

    empty = evaluate_uia_cache_stdlib("   ")
    assert empty["ok"] is False
    assert empty["verdict"] == "miss"
    assert empty["reason_codes"] == ["EMPTY_INPUT"]

    malformed = evaluate_uia_cache_stdlib("{not-json")
    assert malformed["ok"] is False
    assert malformed["verdict"] == "miss"
    assert malformed["reason_codes"] == ["MALFORMED_INPUT"]


def test_uia_cache_bridge_fallback_when_binary_missing(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist_uia_cache_s0"
    res = evaluate_uia_cache(
        json.dumps(
            {
                "window_id": "w1",
                "tree_hash": "abc",
                "cached_tree_hash": "abc",
                "age_ms": 10,
                "ttl_ms": 500,
            }
        ),
        binary_path=missing,
    )
    assert res["ok"] is True
    assert res["verdict"] == "hit"
    assert res["fallback_reason"] == "binary_not_found"
    assert res["read_only"] is True


def test_tile_coherence_verdicts_and_fail_closed_inputs() -> None:
    coherent = evaluate_tile_coherence_stdlib(
        {
            "tile_id": "t_0_0",
            "cache_gen": 10,
            "frame_gen": 10,
            "cache_epoch": 2,
            "frame_epoch": 2,
            "cache_hash": "aaa",
            "frame_hash": "aaa",
            "ttl_ms": 500,
            "age_ms": 100,
            "force_invalidate": False,
        }
    )
    assert coherent["ok"] is True
    assert coherent["coherent"] is True
    assert coherent["action"] == "hit"
    assert coherent["reason_codes"] == ["COHERENT"]

    invalid = evaluate_tile_coherence_stdlib(
        {
            "tile_id": "t_0_0",
            "cache_gen": 9,
            "frame_gen": 10,
            "cache_epoch": 3,
            "frame_epoch": 2,
            "cache_hash": "aaa",
            "frame_hash": "bbb",
            "ttl_ms": 500,
            "age_ms": 600,
            "force_invalidate": True,
        }
    )
    assert invalid["ok"] is True
    assert invalid["coherent"] is False
    assert invalid["action"] == "invalidate"
    assert invalid["reason_codes"] == [
        "FORCE_INVALIDATE",
        "OUT_OF_ORDER_EPOCH",
        "STALE_GENERATION",
        "HASH_MISMATCH",
        "TTL_EXPIRED",
    ]

    empty = evaluate_tile_coherence_stdlib("   ")
    assert empty["ok"] is False
    assert empty["coherent"] is False
    assert empty["reason_codes"] == ["EMPTY_INPUT"]

    malformed = evaluate_tile_coherence_stdlib(b"{bad")
    assert malformed["ok"] is False
    assert malformed["coherent"] is False
    assert malformed["reason_codes"] == ["MALFORMED_INPUT"]


def test_tile_coherence_bridge_fallback_when_binary_missing(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist_tile_coherence_s0"
    res = evaluate_tile_coherence(
        {
            "tile_id": "t_1_2",
            "cache_gen": 4,
            "frame_gen": 4,
            "cache_epoch": 1,
            "frame_epoch": 1,
            "cache_hash": "xyz",
            "frame_hash": "xyz",
            "ttl_ms": 1000,
            "age_ms": 50,
            "force_invalidate": False,
        },
        binary_path=missing,
    )
    assert res["ok"] is True
    assert res["coherent"] is True
    assert res["action"] == "hit"
    assert res["fallback_reason"] == "binary_not_found"
    assert res["read_only"] is True


def test_vt1_owned_sources_have_no_invented_caps() -> None:
    cap_re = re.compile(r"\b(HARD_CAP_[A-Z0-9_]+|MAX_WORKERS|MAX_TABS)\b")
    owned = (
        REPO_ROOT / "fractalpus/world_fabric/native_uia_cache_bridge.py",
        REPO_ROOT / "fractalpus/world_fabric/native_tile_coherence_bridge.py",
        REPO_ROOT / "fractalpus-native/uia_cache_s0/src/main.blood",
        REPO_ROOT / "fractalpus-native/dirty_tile_s0/src/differ.blood",
        REPO_ROOT / "fractalpus-native/dirty_tile_s0/src/main.blood",
        REPO_ROOT / "fractalpus-native/tile_coherence_s0/src/main.blood",
    )
    for path in owned:
        text = path.read_text(encoding="utf-8")
        assert not cap_re.search(text), f"INVENTED_CAP found in {path}"
