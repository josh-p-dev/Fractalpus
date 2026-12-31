"""Parity and latency tests for memory_cone_s0 and uia_cache_s0 Python S0 bridges."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from fractalpus.hooks_s0_cutover import frame_hook_event_s0
from fractalpus.memory_cone_injector import CONE_HEADER, assemble_cone_block_s0
from fractalpus.world_fabric.native_uia_cache_bridge import (
    DEFAULT_TTL_MS,
    evaluate_uia_cache,
    evaluate_uia_cache_stdlib,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_memory_cone_glob_dedup_traversal_and_drive_colon_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drive_path = "C" + ":/secret/file.py"
    globs = [
        "fractalpus/a.py",
        "fractalpus/a.py",
        "./fractalpus/a.py",
        "fractalpus/b.py",
        "../escape.py",
        "fractalpus/../../escape.py",
        drive_path,
        "",
        "   ",
    ]
    items = ["scar: keep s1", "pheromone: fast hook", "   "]

    res_live = assemble_cone_block_s0(
        CONE_HEADER,
        globs,
        items,
        max_chars=512,
        repo_root=REPO_ROOT,
    )
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    res_fb = assemble_cone_block_s0(
        CONE_HEADER,
        globs,
        items,
        max_chars=512,
        repo_root=REPO_ROOT,
    )

    assert res_live["ok"] is True
    assert res_fb["ok"] is True
    assert res_fb["engine"] == "python_fallback"
    assert res_fb["native_used"] is False
    assert res_live["globs"] == res_fb["globs"]
    assert res_live["block"] == res_fb["block"]
    assert res_live["char_count"] == res_fb["char_count"]
    assert res_live["truncated"] == res_fb["truncated"]
    assert res_fb["globs"] == ["fractalpus/a.py", "fractalpus/b.py"]
    assert "../escape.py" not in res_fb["globs"]
    assert drive_path not in res_fb["globs"]


@pytest.mark.parametrize("max_chars", [0, 12, 48, 256])
def test_memory_cone_truncation_parity(
    monkeypatch: pytest.MonkeyPatch,
    max_chars: int,
) -> None:
    globs = ["fractalpus/memory_cone_injector.py", "fractalpus/hooks_s0_cutover.py"]
    items = [
        "scar: preserve jev-1.16.0 reranking across hooks",
        "pheromone: maintain single-digit ms PreInvocation budget",
    ]

    res_live = assemble_cone_block_s0(
        CONE_HEADER,
        globs,
        items,
        max_chars=max_chars,
        repo_root=REPO_ROOT,
    )
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    res_fb = assemble_cone_block_s0(
        CONE_HEADER,
        globs,
        items,
        max_chars=max_chars,
        repo_root=REPO_ROOT,
    )

    assert res_live["ok"] is True
    assert res_fb["ok"] is True
    assert res_live["char_count"] <= max_chars
    assert res_fb["char_count"] <= max_chars
    assert res_live["char_count"] == len(res_live["block"])
    assert res_fb["char_count"] == len(res_fb["block"])
    assert res_live["truncated"] == res_fb["truncated"]
    assert res_live["block"] == res_fb["block"]


@pytest.mark.parametrize(
    ("raw_event", "expected_event", "expected_phase"),
    [
        ("PreInvocation", "PreInvocation", "pre-invocation"),
        ("pre_invocation", "PreInvocation", "pre-invocation"),
        ("pre-invocation", "PreInvocation", "pre-invocation"),
        ("PostInvocation", "PostInvocation", "post-invocation"),
        ("post_invocation", "PostInvocation", "post-invocation"),
        ("post-invocation", "PostInvocation", "post-invocation"),
        ("PreToolUse", "PreToolUse", "pre-tool-use"),
        ("pre_tool_use", "PreToolUse", "pre-tool-use"),
        ("pre-tool-use", "PreToolUse", "pre-tool-use"),
        ("PostToolUse", "PostToolUse", "post-tool-use"),
        ("post_tool_use", "PostToolUse", "post-tool-use"),
        ("post-tool-use", "PostToolUse", "post-tool-use"),
    ],
)
def test_frame_hook_event_s0_all_events_and_aliases(
    monkeypatch: pytest.MonkeyPatch,
    raw_event: str,
    expected_event: str,
    expected_phase: str,
) -> None:
    res_live = frame_hook_event_s0(raw_event, repo_root=REPO_ROOT)
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    res_fb = frame_hook_event_s0(raw_event, repo_root=REPO_ROOT)

    for res in (res_live, res_fb):
        assert res["ok"] is True
        assert res["event_type"] == expected_event
        assert res["phase"] == expected_phase
        assert res["preserve_s1_s2_smartscripts"] is True
    assert res_fb["engine"] == "python_fallback"


@pytest.mark.parametrize("bad_event", ["", "   ", "UnknownEvent", "pre_unknown"])
def test_frame_hook_event_s0_invalid_and_empty(bad_event: str) -> None:
    with pytest.raises(ValueError, match="Unsupported hook event"):
        frame_hook_event_s0(bad_event, repo_root=REPO_ROOT)


def test_uia_cache_ttl_exact_boundary_and_default_ttl() -> None:
    assert DEFAULT_TTL_MS == 5000
    base = {
        "window_id": "hwnd-100",
        "tree_hash": "hash-a",
        "cached_tree_hash": "hash-a",
        "focus_changed": False,
        "geometry_changed": False,
    }

    just_fresh = evaluate_uia_cache_stdlib({**base, "age_ms": DEFAULT_TTL_MS - 1})
    assert just_fresh["ok"] is True
    assert just_fresh["verdict"] == "hit"
    assert just_fresh["is_fresh"] is True
    assert just_fresh["reason_codes"] == ["FRESH"]

    at_boundary = evaluate_uia_cache_stdlib({**base, "age_ms": DEFAULT_TTL_MS})
    assert at_boundary["ok"] is True
    assert at_boundary["verdict"] == "stale"
    assert at_boundary["is_fresh"] is False
    assert at_boundary["reason_codes"] == ["TTL_EXPIRED"]

    zero_ttl = evaluate_uia_cache_stdlib({**base, "ttl_ms": 0, "age_ms": DEFAULT_TTL_MS})
    assert zero_ttl["verdict"] == "stale"
    assert zero_ttl["reason_codes"] == ["TTL_EXPIRED"]


def test_uia_cache_negative_age_and_mismatches() -> None:
    neg = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-1",
            "tree_hash": "h1",
            "cached_tree_hash": "h1",
            "age_ms": -1,
            "ttl_ms": 1000,
        }
    )
    assert neg["verdict"] == "stale"
    assert neg["is_fresh"] is False
    assert neg["reason_codes"] == ["NEGATIVE_AGE"]

    mismatch = evaluate_uia_cache_stdlib(
        {
            "window_id": "hwnd-2",
            "tree_hash": "h-new",
            "cached_tree_hash": "h-old",
            "age_ms": 10,
            "ttl_ms": 1000,
            "focus_changed": True,
            "geometry_changed": True,
        }
    )
    assert mismatch["verdict"] == "stale"
    assert mismatch["is_fresh"] is False
    assert set(mismatch["reason_codes"]) == {
        "TREE_HASH_MISMATCH",
        "FOCUS_CHANGED",
        "GEOMETRY_CHANGED",
    }


def test_uia_cache_invalid_key_miss_and_malformed_fail_safe() -> None:
    invalid_key = evaluate_uia_cache_stdlib(
        {"window_id": "   ", "tree_hash": "h1", "cached_tree_hash": "h1"}
    )
    assert invalid_key["ok"] is True
    assert invalid_key["verdict"] == "miss"
    assert invalid_key["reason_codes"] == ["INVALID_KEY"]

    cache_miss = evaluate_uia_cache_stdlib(
        {"window_id": "hwnd-1", "tree_hash": "h1", "cached_tree_hash": ""}
    )
    assert cache_miss["ok"] is True
    assert cache_miss["verdict"] == "miss"
    assert cache_miss["reason_codes"] == ["CACHE_MISS"]

    for bad in ("", "   ", "{bad-json", "[]", {"age_ms": "bad"}, 123):
        res = evaluate_uia_cache_stdlib(bad)  # type: ignore[arg-type]
        assert res["ok"] is False
        assert res["verdict"] == "miss"
        assert res["is_fresh"] is False
        assert res["read_only"] is True


def test_uia_cache_bridge_parity_with_stdlib(tmp_path: Path) -> None:
    payloads = [
        {
            "window_id": "hwnd-7",
            "tree_hash": "t7",
            "cached_tree_hash": "t7",
            "age_ms": 120,
            "ttl_ms": 2000,
        },
        {
            "window_id": "hwnd-7",
            "tree_hash": "t8",
            "cached_tree_hash": "t7",
            "age_ms": 120,
            "ttl_ms": 2000,
            "focus_changed": True,
        },
        {
            "window_id": "",
            "tree_hash": "t7",
            "cached_tree_hash": "t7",
        },
    ]
    missing_bin = tmp_path / "missing_uia_cache_s0.exe"
    for payload in payloads:
        std = evaluate_uia_cache_stdlib(payload)
        br = evaluate_uia_cache(payload, binary_path=missing_bin)
        for field in ("ok", "verdict", "reason_codes", "is_fresh", "cache_key", "age_ms"):
            assert br[field] == std[field]


def test_python_s0_bridges_under_10ms_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
    iterations = 100

    t0 = time.perf_counter()
    for _ in range(iterations):
        res = assemble_cone_block_s0(
            CONE_HEADER,
            ["fractalpus/memory_cone_injector.py", "fractalpus/hooks_s0_cutover.py"],
            ["scar: keep hot path fast", "pheromone: stay under 10ms"],
            max_chars=512,
            repo_root=REPO_ROOT,
        )
        assert res["ok"] is True
    cone_avg_ms = ((time.perf_counter() - t0) * 1000.0) / iterations
    assert cone_avg_ms < 10.0, f"assemble_cone_block_s0 avg {cone_avg_ms:.3f}ms >= 10ms"

    payload = {
        "window_id": "hwnd-lat",
        "tree_hash": "lat-hash",
        "cached_tree_hash": "lat-hash",
        "age_ms": 50,
        "ttl_ms": DEFAULT_TTL_MS,
    }
    t1 = time.perf_counter()
    for _ in range(iterations):
        res = evaluate_uia_cache_stdlib(payload)
        assert res["verdict"] == "hit"
    uia_avg_ms = ((time.perf_counter() - t1) * 1000.0) / iterations
    assert uia_avg_ms < 10.0, f"evaluate_uia_cache_stdlib avg {uia_avg_ms:.3f}ms >= 10ms"
