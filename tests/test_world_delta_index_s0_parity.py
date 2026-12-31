"""Parity and latency tests for Pure-Blood S0 world_delta_index_s0."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BLOOD_PKG_DIR = REPO_ROOT / "fractalpus-native" / "world_delta_index_s0"

FNV1A_64_OFFSET_BASIS = 0xCBF29CE484222325
FNV1A_64_PRIME = 0x100000001B3
FNV1A_64_MASK = 0xFFFFFFFFFFFFFFFF


def ref_fnv1a_64_hex(s: str) -> str:
    h = FNV1A_64_OFFSET_BASIS
    for b in s.encode("utf-8"):
        h = ((h ^ b) * FNV1A_64_PRIME) & FNV1A_64_MASK
    return f"{h:016x}"


def ref_aabb_intersects(
    ax: int,
    ay: int,
    aw: int,
    ah: int,
    bx: int,
    by: int,
    bw: int,
    bh: int,
) -> bool:
    return (
        aw > 0
        and ah > 0
        and bw > 0
        and bh > 0
        and ax < bx + bw
        and ax + aw > bx
        and ay < by + bh
        and ay + ah > by
    )


def ref_aabb_overlap_area(
    ax: int,
    ay: int,
    aw: int,
    ah: int,
    bx: int,
    by: int,
    bw: int,
    bh: int,
) -> int:
    if not ref_aabb_intersects(ax, ay, aw, ah, bx, by, bw, bh):
        return 0
    x1 = max(ax, bx)
    y1 = max(ay, by)
    x2 = min(ax + aw, bx + bw)
    y2 = min(ay + ah, by + bh)
    return (x2 - x1) * (y2 - y1)


def ref_compute_freshness(age_ms: int, ttl_ms: int) -> float:
    if ttl_ms == 0:
        return 1.0
    if age_ms >= ttl_ms:
        return 0.0
    return 1.0 - (age_ms / ttl_ms)


def ref_spatial_query(
    tiles: list[dict[str, Any]],
    query_bbox: dict[str, int],
    now_ms: int,
    min_freshness: float,
) -> dict[str, Any]:
    by_id: dict[str, dict[str, Any]] = {}
    for t in tiles:
        tid = t["tile_id"]
        if tid not in by_id or t["updated_at_ms"] >= by_id[tid]["updated_at_ms"]:
            by_id[tid] = t
    deduped = [by_id[k] for k in sorted(by_id)]

    qx, qy, qw, qh = query_bbox["x"], query_bbox["y"], query_bbox["w"], query_bbox["h"]
    hits: list[dict[str, Any]] = []
    matched_count = 0
    fresh_hit_count = 0
    expired_count = 0
    stale_count = 0
    freshness_sum = 0.0

    for t in deduped:
        if ref_aabb_intersects(t["x"], t["y"], t["w"], t["h"], qx, qy, qw, qh):
            matched_count += 1
            age_ms = now_ms - t["updated_at_ms"] if now_ms >= t["updated_at_ms"] else 0
            freshness = ref_compute_freshness(age_ms, t["ttl_ms"])
            if t["ttl_ms"] > 0 and age_ms >= t["ttl_ms"]:
                expired_count += 1
            elif freshness < min_freshness:
                stale_count += 1
            else:
                fresh_hit_count += 1
                freshness_sum += freshness
                hits.append(
                    {
                        "tile_id": t["tile_id"],
                        "dirty_hash": t["dirty_hash"],
                        "payload_json": t["payload_json"],
                        "author_agent_id": t["author_agent_id"],
                        "age_ms": age_ms,
                        "freshness": freshness,
                        "overlap_area": ref_aabb_overlap_area(
                            t["x"], t["y"], t["w"], t["h"], qx, qy, qw, qh
                        ),
                    }
                )

    hits.sort(key=lambda h: h["tile_id"])
    joined = ",".join(f"{h['tile_id']}={h['dirty_hash']}" for h in hits)
    return {
        "ok": True,
        "op": "spatial_query",
        "backend": "blood_s0",
        "hits": hits,
        "matched_count": matched_count,
        "fresh_hit_count": fresh_hit_count,
        "expired_count": expired_count,
        "stale_count": stale_count,
        "total_indexed": len(deduped),
        "hit_rate": 0.0 if matched_count == 0 else fresh_hit_count / matched_count,
        "mean_freshness": 0.0 if fresh_hit_count == 0 else freshness_sum / fresh_hit_count,
        "spatial_hash": ref_fnv1a_64_hex(joined),
    }


def _find_blood_bin() -> Path | None:
    locator = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"
    if not locator.is_file():
        return None
    try:
        proc = subprocess.run(
            ["python", "-B", str(locator), "--tool", "blood"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            p = Path(proc.stdout.strip().splitlines()[0])
            if p.is_file():
                return p
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _run_blood_spatial_query(blood_exe: Path, payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [str(blood_exe), "run", "--"],
        cwd=str(BLOOD_PKG_DIR),
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"blood run failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_fnv1a_64_hex_reference_vectors() -> None:
    assert ref_fnv1a_64_hex("") == "cbf29ce484222325"
    assert ref_fnv1a_64_hex("a") == "af63dc4c8601ec8c"
    assert ref_fnv1a_64_hex("foobar") == "85944171f73967e8"


def test_overlapping_dirty_regions_reference() -> None:
    tiles = [
        {
            "tile_id": "dirty_b",
            "x": 10,
            "y": 10,
            "w": 40,
            "h": 40,
            "dirty_hash": "hb1",
            "payload_json": '{"r":"b"}',
            "author_agent_id": "ag-b",
            "updated_at_ms": 900,
            "ttl_ms": 1000,
        },
        {
            "tile_id": "dirty_a",
            "x": 0,
            "y": 0,
            "w": 30,
            "h": 30,
            "dirty_hash": "ha1",
            "payload_json": '{"r":"a"}',
            "author_agent_id": "ag-a",
            "updated_at_ms": 950,
            "ttl_ms": 1000,
        },
        {
            "tile_id": "dirty_c",
            "x": 20,
            "y": 20,
            "w": 50,
            "h": 50,
            "dirty_hash": "hc1",
            "payload_json": '{"r":"c"}',
            "author_agent_id": "ag-c",
            "updated_at_ms": 1000,
            "ttl_ms": 1000,
        },
    ]
    res = ref_spatial_query(tiles, {"x": 15, "y": 15, "w": 30, "h": 30}, 1000, 0.5)
    assert res["ok"] is True
    assert res["total_indexed"] == 3
    assert res["matched_count"] == 3
    assert res["fresh_hit_count"] == 3
    assert [h["tile_id"] for h in res["hits"]] == ["dirty_a", "dirty_b", "dirty_c"]
    assert [h["overlap_area"] for h in res["hits"]] == [225, 900, 625]
    assert res["spatial_hash"] == ref_fnv1a_64_hex("dirty_a=ha1,dirty_b=hb1,dirty_c=hc1")


def test_empty_delta_fast_path_and_latency() -> None:
    t0 = time.perf_counter()
    for _ in range(1000):
        res = ref_spatial_query([], {"x": 0, "y": 0, "w": 100, "h": 100}, 1000, 0.5)
        assert res["ok"] is True
        assert res["total_indexed"] == 0
        assert res["matched_count"] == 0
        assert res["fresh_hit_count"] == 0
        assert res["spatial_hash"] == ref_fnv1a_64_hex("")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 500.0, f"1000 empty-delta queries took {elapsed_ms:.2f}ms"


def test_viewport_bounds_clamping_reference() -> None:
    tiles = [
        {
            "tile_id": "origin",
            "x": -20,
            "y": -20,
            "w": 40,
            "h": 40,
            "dirty_hash": "ho",
            "payload_json": "{}",
            "author_agent_id": "ag-0",
            "updated_at_ms": 1000,
            "ttl_ms": 1000,
        }
    ]
    r_neg = ref_spatial_query(tiles, {"x": -100, "y": -100, "w": 100, "h": 100}, 1000, 0.0)
    assert r_neg["fresh_hit_count"] == 1
    assert r_neg["hits"][0]["overlap_area"] == 400

    r_zero = ref_spatial_query(tiles, {"x": 0, "y": 0, "w": 0, "h": 50}, 1000, 0.0)
    assert r_zero["matched_count"] == 0
    assert r_zero["fresh_hit_count"] == 0
    assert r_zero["spatial_hash"] == ref_fnv1a_64_hex("")

    r_neg_dim = ref_spatial_query(tiles, {"x": -10, "y": -10, "w": -5, "h": 50}, 1000, 0.0)
    assert r_neg_dim["matched_count"] == 0
    assert r_neg_dim["fresh_hit_count"] == 0
    assert r_neg_dim["spatial_hash"] == ref_fnv1a_64_hex("")


def test_blood_s0_binary_parity_if_present() -> None:
    blood_exe = _find_blood_bin()
    if blood_exe is None:
        pytest.skip("blood compiler not found via blood_locator.py")

    payload = {
        "op": "spatial_query",
        "tiles": [
            {
                "tile_id": "t1",
                "x": 0,
                "y": 0,
                "w": 40,
                "h": 40,
                "dirty_hash": "h1",
                "payload_json": "{}",
                "author_agent_id": "a1",
                "updated_at_ms": 950,
                "ttl_ms": 1000,
            }
        ],
        "query_bbox": {"x": 10, "y": 10, "w": 20, "h": 20},
        "now_ms": 1000,
        "min_freshness": 0.5,
    }
    expected = ref_spatial_query(
        payload["tiles"], payload["query_bbox"], payload["now_ms"], payload["min_freshness"]
    )
    actual = _run_blood_spatial_query(blood_exe, payload)
    assert actual["ok"] == expected["ok"]
    assert actual["backend"] == "blood_s0"
    assert actual["matched_count"] == expected["matched_count"]
    assert actual["fresh_hit_count"] == expected["fresh_hit_count"]
    assert actual["spatial_hash"] == expected["spatial_hash"]
    assert actual["hits"][0]["overlap_area"] == expected["hits"][0]["overlap_area"]
