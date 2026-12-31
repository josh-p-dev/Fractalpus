"""Behavioral tests for uia_cache_s0 Blood S0 crate and Python stdlib bridge."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.world_fabric.native_uia_cache_bridge import (
    DEFAULT_TTL_MS,
    evaluate_uia_cache,
    evaluate_uia_cache_stdlib,
    main,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "uia_cache_s0"


def test_crate_files_exist_without_bom() -> None:
    for rel in ("package.blood", "src/main.blood"):
        path = CRATE_DIR / rel
        assert path.is_file(), f"Missing {path}"
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"Unexpected UTF-8 BOM in {path}"


def test_fresh_cache_hit() -> None:
    res = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-42",
            "tree_hash": "abc123",
            "cached_tree_hash": "abc123",
            "age_ms": 250,
            "ttl_ms": 2000,
            "focus_changed": False,
            "geometry_changed": False,
        }
    )
    assert res["ok"] is True
    assert res["verdict"] == "hit"
    assert res["is_fresh"] is True
    assert res["cache_key"] == "hwnd-42|abc123"
    assert res["reason_codes"] == ["FRESH"]


def test_invalid_key_and_cache_miss() -> None:
    invalid = evaluate_uia_cache_stdlib(
        {"window_id": " ", "tree_hash": "abc", "cached_tree_hash": "abc"}
    )
    assert invalid["verdict"] == "miss"
    assert invalid["reason_codes"] == ["INVALID_KEY"]
    assert invalid["is_fresh"] is False

    miss = evaluate_uia_cache_stdlib(
        {"window_id": "hwnd-1", "tree_hash": "abc", "cached_tree_hash": ""}
    )
    assert miss["verdict"] == "miss"
    assert miss["reason_codes"] == ["CACHE_MISS"]
    assert miss["is_fresh"] is False


def test_stale_reasons_and_default_ttl() -> None:
    res = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-9",
            "tree_hash": "new-hash",
            "cached_tree_hash": "old-hash",
            "age_ms": DEFAULT_TTL_MS,
            "ttl_ms": 0,
            "focus_changed": True,
            "geometry_changed": True,
        }
    )
    assert res["ok"] is True
    assert res["verdict"] == "stale"
    assert res["is_fresh"] is False
    assert set(res["reason_codes"]) == {
        "TREE_HASH_MISMATCH",
        "FOCUS_CHANGED",
        "GEOMETRY_CHANGED",
        "TTL_EXPIRED",
    }


def test_negative_age_marks_stale() -> None:
    res = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-9",
            "tree_hash": "same",
            "cached_tree_hash": "same",
            "age_ms": -5,
            "ttl_ms": 1000,
        }
    )
    assert res["verdict"] == "stale"
    assert res["reason_codes"] == ["NEGATIVE_AGE"]


def test_fail_safe_on_empty_or_malformed_input() -> None:
    for bad in ("", "   ", "{not-json", "[]", {"age_ms": "bad"}):
        res = evaluate_uia_cache_stdlib(bad)
        assert res["ok"] is False
        assert res["verdict"] == "miss"
        assert res["is_fresh"] is False


def test_evaluate_fallback_when_binary_missing(tmp_path: Path) -> None:
    res = evaluate_uia_cache(
        {
            "window_id": "hwnd-1",
            "tree_hash": "h1",
            "cached_tree_hash": "h1",
            "age_ms": 10,
            "ttl_ms": 1000,
        },
        binary_path=tmp_path / "does_not_exist.exe",
    )
    assert res["backend"] == "stdlib_fallback"
    assert res["verdict"] == "hit"


def test_cli_version_and_health(capsys) -> None:
    assert main(["--version"]) == 0
    assert "uia_cache_s0_bridge" in capsys.readouterr().out

    assert main(["--health"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert "binary_found" in payload


def test_live_entrypoint_wiring() -> None:
    import fractalpus.mcp_server.tools as mcp_tools
    from fractalpus.world_fabric.freshness_decay import validate_uia_cache_entry

    assert mcp_tools is not None
    res = validate_uia_cache_entry(
        "hwnd-live-1",
        "tree-hash-1",
        "tree-hash-1",
        age_ms=50,
        ttl_ms=5000,
    )
    assert res["ok"] is True
    assert res["verdict"] == "hit"
    assert res["is_fresh"] is True
    assert res["cache_key"] == "hwnd-live-1|tree-hash-1"

