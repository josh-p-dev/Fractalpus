"""Stress and parity tests for uia_cache_s0 Blood S0 crate and Python stdlib bridge."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.world_fabric.native_uia_cache_bridge import (
    DEFAULT_TTL_MS,
    evaluate_uia_cache,
    evaluate_uia_cache_stdlib,
)


def _expected_verdict_and_reasons(payload: dict[str, object]) -> tuple[str, list[str], bool]:
    """Compute exact expected contract from main.blood semantics."""
    win_id = str(payload["window_id"]).strip()
    tree_h = str(payload["tree_hash"]).strip()
    cached_h = str(payload["cached_tree_hash"]).strip()
    age_ms = int(payload["age_ms"])  # type: ignore[arg-type]
    ttl_ms = int(payload["ttl_ms"])  # type: ignore[arg-type]
    focus_changed = bool(payload["focus_changed"])
    geometry_changed = bool(payload["geometry_changed"])

    threshold = ttl_ms if ttl_ms > 0 else DEFAULT_TTL_MS
    reasons: list[str] = []
    verdict = "hit"

    if not win_id or not tree_h:
        verdict = "miss"
        reasons.append("INVALID_KEY")
    elif not cached_h:
        verdict = "miss"
        reasons.append("CACHE_MISS")
    else:
        if cached_h != tree_h:
            verdict = "stale"
            reasons.append("TREE_HASH_MISMATCH")
        if focus_changed:
            verdict = "stale"
            reasons.append("FOCUS_CHANGED")
        if geometry_changed:
            verdict = "stale"
            reasons.append("GEOMETRY_CHANGED")
        if age_ms < 0:
            verdict = "stale"
            reasons.append("NEGATIVE_AGE")
        elif age_ms >= threshold:
            verdict = "stale"
            reasons.append("TTL_EXPIRED")
        if not reasons:
            reasons.append("FRESH")

    return verdict, reasons, verdict == "hit"


def test_high_fanout_concurrent_evaluation() -> None:
    """Evaluate many distinct windows concurrently and verify exact invariants."""
    payloads: list[dict[str, object]] = []
    for idx in range(128):
        mode = idx % 8
        win = f"hwnd-{idx:04d}"
        tree_h = f"hash-{idx:04d}"
        cached_h = tree_h
        age_ms = idx * 10
        ttl_ms = 5000
        focus_changed = False
        geometry_changed = False

        if mode == 1:
            cached_h = ""
        elif mode == 2:
            cached_h = f"stale-{idx:04d}"
        elif mode == 3:
            focus_changed = True
        elif mode == 4:
            geometry_changed = True
        elif mode == 5:
            age_ms = ttl_ms
        elif mode == 6:
            age_ms = -idx - 1
        elif mode == 7:
            cached_h = f"diff-{idx:04d}"
            focus_changed = True
            geometry_changed = True
            age_ms = ttl_ms + idx

        payloads.append(
            {
                "window_id": win,
                "tree_hash": tree_h,
                "cached_tree_hash": cached_h,
                "age_ms": age_ms,
                "ttl_ms": ttl_ms,
                "focus_changed": focus_changed,
                "geometry_changed": geometry_changed,
            }
        )

    def _run_one(item: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
        return item, evaluate_uia_cache_stdlib(item)

    with ThreadPoolExecutor() as pool:
        results = list(pool.map(_run_one, payloads))

    assert len(results) == len(payloads)
    seen_keys: set[str] = set()
    for inp, res in results:
        exp_verdict, exp_reasons, exp_fresh = _expected_verdict_and_reasons(inp)
        exp_key = f"{str(inp['window_id']).strip()}|{str(inp['tree_hash']).strip()}"
        assert res["ok"] is True
        assert res["verdict"] == exp_verdict
        assert res["is_fresh"] is exp_fresh
        assert res["cache_key"] == exp_key
        assert res["reason_codes"] == exp_reasons
        assert res["age_ms"] == inp["age_ms"]
        seen_keys.add(str(res["cache_key"]))

    assert len(seen_keys) == len(payloads)


@pytest.mark.parametrize("ttl_ms", [-100, 0, 1, 250, 5000, 60000])
def test_ttl_and_age_boundary_sweep(ttl_ms: int) -> None:
    """Verify exact boundary behavior around threshold, default TTL, and negative age."""
    effective = ttl_ms if ttl_ms > 0 else DEFAULT_TTL_MS
    cases = [
        (effective - 1, "hit", ["FRESH"], True),
        (effective, "stale", ["TTL_EXPIRED"], False),
        (effective + 1, "stale", ["TTL_EXPIRED"], False),
        (-1, "stale", ["NEGATIVE_AGE"], False),
    ]
    for age_ms, exp_verdict, exp_reasons, exp_fresh in cases:
        res = evaluate_uia_cache_stdlib(
            {
                "window_id": "hwnd-boundary",
                "tree_hash": "tree-b1",
                "cached_tree_hash": "tree-b1",
                "age_ms": age_ms,
                "ttl_ms": ttl_ms,
                "focus_changed": False,
                "geometry_changed": False,
            }
        )
        assert res["ok"] is True
        assert res["verdict"] == exp_verdict
        assert res["reason_codes"] == exp_reasons
        assert res["is_fresh"] is exp_fresh
        assert res["cache_key"] == "hwnd-boundary|tree-b1"


def test_key_collision_and_trimming_stress() -> None:
    """Distinct pairs yield distinct keys; trimming and empty-key precedence hold."""
    keys: set[str] = set()
    for w in range(16):
        for h in range(8):
            win_raw = f"  win-{w}  "
            hash_raw = f"\thash-{h}\n"
            res = evaluate_uia_cache_stdlib(
                {
                    "window_id": win_raw,
                    "tree_hash": hash_raw,
                    "cached_tree_hash": hash_raw,
                    "age_ms": 0,
                    "ttl_ms": 1000,
                    "focus_changed": False,
                    "geometry_changed": False,
                }
            )
            assert res["ok"] is True
            assert res["verdict"] == "hit"
            assert res["is_fresh"] is True
            assert res["cache_key"] == f"win-{w}|hash-{h}"
            assert res["reason_codes"] == ["FRESH"]
            keys.add(str(res["cache_key"]))

    assert len(keys) == 128

    for bad_win, bad_hash in [("", "abc"), ("   ", "abc"), ("hwnd-1", ""), ("hwnd-1", " \t\n ")]:
        res = evaluate_uia_cache_stdlib(
            {
                "window_id": bad_win,
                "tree_hash": bad_hash,
                "cached_tree_hash": "",
                "age_ms": 0,
                "ttl_ms": 1000,
            }
        )
        assert res["ok"] is True
        assert res["verdict"] == "miss"
        assert res["is_fresh"] is False
        assert res["reason_codes"] == ["INVALID_KEY"]

    miss = evaluate_uia_cache_stdlib(
        {
            "window_id": "  hwnd-2  ",
            "tree_hash": "  tree-2  ",
            "cached_tree_hash": "   ",
            "age_ms": 0,
            "ttl_ms": 1000,
        }
    )
    assert miss["ok"] is True
    assert miss["verdict"] == "miss"
    assert miss["is_fresh"] is False
    assert miss["cache_key"] == "hwnd-2|tree-2"
    assert miss["reason_codes"] == ["CACHE_MISS"]


def test_native_bridge_parity_or_clean_fallback() -> None:
    """Compare native_blood_s0 and stdlib_fallback verdicts when the binary is present."""
    cases = [
        {
            "window_id": "hwnd-p1",
            "tree_hash": "h1",
            "cached_tree_hash": "h1",
            "age_ms": 10,
            "ttl_ms": 1000,
            "focus_changed": False,
            "geometry_changed": False,
        },
        {
            "window_id": "hwnd-p2",
            "tree_hash": "h2",
            "cached_tree_hash": "",
            "age_ms": 10,
            "ttl_ms": 1000,
            "focus_changed": False,
            "geometry_changed": False,
        },
        {
            "window_id": "hwnd-p3",
            "tree_hash": "new",
            "cached_tree_hash": "old",
            "age_ms": 5000,
            "ttl_ms": 0,
            "focus_changed": True,
            "geometry_changed": True,
        },
        {
            "window_id": " ",
            "tree_hash": "h4",
            "cached_tree_hash": "h4",
            "age_ms": -1,
            "ttl_ms": 1000,
            "focus_changed": False,
            "geometry_changed": False,
        },
    ]

    for payload in cases:
        stdlib_res = evaluate_uia_cache_stdlib(payload)
        bridge_res = evaluate_uia_cache(payload)

        assert bridge_res["backend"] in {"native_blood_s0", "stdlib_fallback"}
        assert bridge_res["ok"] == stdlib_res["ok"]
        assert bridge_res["verdict"] == stdlib_res["verdict"]
        assert bridge_res["is_fresh"] == stdlib_res["is_fresh"]
        assert bridge_res["cache_key"] == stdlib_res["cache_key"]
        assert bridge_res["reason_codes"] == stdlib_res["reason_codes"]
        assert bridge_res["age_ms"] == stdlib_res["age_ms"]
