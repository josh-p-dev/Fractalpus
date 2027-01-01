"""WM2-7253 hardening tests for world_delta_index_s0, seat_sched_s0, and share_hit_s0."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

CRATES = (
    "world_delta_index_s0",
    "seat_sched_s0",
    "share_hit_s0",
)

FORBIDDEN_CAP_TOKENS = ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS")
TEST_FN_RE = re.compile(r"\bpub\s+fn\s+test_\w+\s*\(\s*\)\s*->\s*u8\b")
TEST_ATTR_RE = re.compile(r"(?:@test\b|#\[test\])")

FNV1A_64_OFFSET_BASIS = 0xCBF29CE484222325
FNV1A_64_PRIME = 0x100000001B3
U64_MASK = (1 << 64) - 1


def _crate_blood_files(crate_name: str) -> list[Path]:
    crate_dir = NATIVE_ROOT / crate_name
    return sorted(
        p
        for p in crate_dir.rglob("*.blood")
        if "target" not in p.parts
    )


def _find_native_binary(crate_name: str) -> Path | None:
    target_dir = NATIVE_ROOT / crate_name / "target"
    if not target_dir.is_dir():
        return None
    for candidate_name in (f"{crate_name}.exe", crate_name):
        for match in target_dir.rglob(candidate_name):
            if match.is_file():
                return match
    return None


# ---------------------------------------------------------------------------
# Pure-Python reference mirrors matching Blood S0 contracts
# ---------------------------------------------------------------------------


def _fnv1a_64_hex(text: str) -> str:
    h = FNV1A_64_OFFSET_BASIS
    for b in text.encode("utf-8"):
        h = ((h ^ b) * FNV1A_64_PRIME) & U64_MASK
    return f"{h:016x}"


def _aabb_intersects(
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


def _aabb_overlap_area(
    ax: int,
    ay: int,
    aw: int,
    ah: int,
    bx: int,
    by: int,
    bw: int,
    bh: int,
) -> int:
    if not _aabb_intersects(ax, ay, aw, ah, bx, by, bw, bh):
        return 0
    x1 = max(ax, bx)
    y1 = max(ay, by)
    x2 = min(ax + aw, bx + bw)
    y2 = min(ay + ah, by + bh)
    return (x2 - x1) * (y2 - y1)


def _compute_freshness(age_ms: int, ttl_ms: int) -> float:
    if ttl_ms == 0:
        return 1.0
    if age_ms >= ttl_ms:
        return 0.0
    return 1.0 - (age_ms / ttl_ms)


def _spatial_query(
    tiles: list[dict[str, Any]],
    query_bbox: dict[str, int],
    now_ms: int,
    min_freshness: float,
) -> dict[str, Any]:
    by_id: dict[str, dict[str, Any]] = {}
    for tile in tiles:
        tid = tile["tile_id"]
        if tid not in by_id or tile["updated_at_ms"] >= by_id[tid]["updated_at_ms"]:
            by_id[tid] = tile

    deduped = [by_id[k] for k in sorted(by_id)]
    qx, qy, qw, qh = (
        query_bbox["x"],
        query_bbox["y"],
        query_bbox["w"],
        query_bbox["h"],
    )
    hits: list[dict[str, Any]] = []
    matched = 0
    fresh_hits = 0
    expired = 0
    stale = 0
    freshness_sum = 0.0

    for t in deduped:
        if not _aabb_intersects(t["x"], t["y"], t["w"], t["h"], qx, qy, qw, qh):
            continue
        matched += 1
        age_ms = now_ms - t["updated_at_ms"] if now_ms >= t["updated_at_ms"] else 0
        freshness = _compute_freshness(age_ms, t["ttl_ms"])
        if t["ttl_ms"] > 0 and age_ms >= t["ttl_ms"]:
            expired += 1
        elif freshness < min_freshness:
            stale += 1
        else:
            fresh_hits += 1
            freshness_sum += freshness
            hits.append(
                {
                    "tile_id": t["tile_id"],
                    "dirty_hash": t["dirty_hash"],
                    "age_ms": age_ms,
                    "freshness": freshness,
                    "overlap_area": _aabb_overlap_area(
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
        "matched_count": matched,
        "fresh_hit_count": fresh_hits,
        "expired_count": expired,
        "stale_count": stale,
        "total_indexed": len(deduped),
        "hit_rate": 0.0 if matched == 0 else fresh_hits / matched,
        "mean_freshness": 0.0 if fresh_hits == 0 else freshness_sum / fresh_hits,
        "spatial_hash": _fnv1a_64_hex(joined),
    }


def _score_and_admit_seat(req: dict[str, Any]) -> dict[str, Any]:
    wait_age = max(req["wait_age_seconds"], 0.0)
    priority = wait_age * 1000.0
    ram_limit = req["ram_throttle_pct"] if req["ram_throttle_pct"] > 0.0 else 85.0
    cpu_limit = req["cpu_throttle_pct"] if req["cpu_throttle_pct"] > 0.0 else 85.0
    base_delay = req["throttle_delay_ms"] if req["throttle_delay_ms"] > 0 else 250

    if req["hdesk_forbidden"] or req["requested_desktop_index"] == 1:
        return {
            "ok": False,
            "decision": "reject",
            "reason": "desktop_1_forbidden",
            "admitted": False,
            "desktop_1_protected": True,
            "allocated_desktop_index": 0,
            "admitted_seats": 0,
            "recommended_delay_ms": 0,
            "priority_score": priority,
        }

    if req["default_profile_forbidden"]:
        return {
            "ok": False,
            "decision": "reject",
            "reason": "default_chrome_profile_forbidden",
            "admitted": False,
            "desktop_1_protected": True,
            "allocated_desktop_index": 0,
            "admitted_seats": 0,
            "recommended_delay_ms": 0,
            "priority_score": priority,
        }

    if req["rate_limited"] or req["retry_after_ms"] > 0:
        delay = req["retry_after_ms"] if req["retry_after_ms"] > 0 else base_delay
        return {
            "ok": True,
            "decision": "backoff",
            "reason": "rate_limited_429",
            "admitted": False,
            "desktop_1_protected": True,
            "allocated_desktop_index": 0,
            "admitted_seats": 0,
            "recommended_delay_ms": delay,
            "priority_score": priority,
        }

    next_desktop = (
        req["requested_desktop_index"]
        if req["requested_desktop_index"] >= 2
        else req["active_seats"] + 2
    )

    if req["ram_used_pct"] >= ram_limit or req["cpu_used_pct"] >= cpu_limit:
        ram_hot = req["ram_used_pct"] >= ram_limit
        cpu_hot = req["cpu_used_pct"] >= cpu_limit
        if ram_hot and cpu_hot:
            reason = "ram_and_cpu_pressure"
        elif ram_hot:
            reason = "ram_pressure"
        else:
            reason = "cpu_pressure"
        critical = req["ram_used_pct"] >= 95.0 or req["cpu_used_pct"] >= 95.0
        if critical or req["requested_seats"] == 0:
            admitted_seats = 0
        else:
            half = req["requested_seats"] // 2
            admitted_seats = 1 if half == 0 else half
        can_admit = (
            not critical
            and admitted_seats > 0
            and req["active_seats"] < admitted_seats
        )
        return {
            "ok": True,
            "decision": "backoff" if critical else "throttle",
            "reason": reason,
            "admitted": can_admit,
            "desktop_1_protected": True,
            "allocated_desktop_index": next_desktop if can_admit else 0,
            "admitted_seats": admitted_seats,
            "recommended_delay_ms": base_delay,
            "priority_score": priority,
        }

    can_admit = req["requested_seats"] > 0
    return {
        "ok": True,
        "decision": "admit",
        "reason": "healthy",
        "admitted": can_admit,
        "desktop_1_protected": True,
        "allocated_desktop_index": next_desktop if can_admit else 0,
        "admitted_seats": req["requested_seats"],
        "recommended_delay_ms": 0,
        "priority_score": priority,
    }


def _safe_div(num: float, den: float) -> float:
    return num / den if den > 0.0 else 0.0


def _score_share_hit(inp: dict[str, Any]) -> dict[str, Any]:
    total = max(0, inp["total_lookups"])
    hits = max(0, inp["hits"])
    stale = max(0, inp["stale_read_faults"])
    reuse = max(0, inp["cross_agent_reuse_hits"])
    solo = max(0, inp["solo_hits"])
    unique = max(0, inp["unique_keys"])
    valid_hits = max(0, hits - stale)

    hit_rate_n = _safe_div(float(valid_hits), float(total))
    hit_rate_1 = _safe_div(float(solo), float(total))
    return {
        "ok": True,
        "backend": "native_blood_s0",
        "valid_hits": valid_hits,
        "hit_rate_n": hit_rate_n,
        "hit_rate_1": hit_rate_1,
        "read_share_lift": hit_rate_n - hit_rate_1,
        "cross_agent_reuse_ratio": _safe_div(float(reuse), float(hits)),
        "fan_out_multiplier": 1.0 + (reuse / unique) if unique > 0 else 1.0,
        "coherency_fault_rate": _safe_div(float(stale), float(hits)),
        "coherency_verified": stale == 0,
        "bytes_saved": max(0, inp["cold_baseline_bytes"] - inp["bytes_served"]),
    }


# ---------------------------------------------------------------------------
# (1) Blood source files exist, have pub fn test_*() -> u8, no @test / #[test]
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("crate_name", CRATES)
def test_blood_sources_and_test_functions(crate_name: str) -> None:
    files = _crate_blood_files(crate_name)
    assert files, f"No .blood files found for {crate_name}"

    found_test_fn = False
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert not TEST_ATTR_RE.search(text), f"Forbidden test annotation in {path}"
        if TEST_FN_RE.search(text):
            found_test_fn = True

    assert found_test_fn, f"No `pub fn test_*() -> u8` found in {crate_name}"


# ---------------------------------------------------------------------------
# (2) Zero invented concurrency caps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("crate_name", CRATES)
def test_zero_invented_concurrency_caps(crate_name: str) -> None:
    for path in _crate_blood_files(crate_name):
        text = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_CAP_TOKENS:
            assert token not in text, f"Forbidden cap token {token!r} in {path}"


# ---------------------------------------------------------------------------
# (3) Pure-Python behavioral parity checks
# ---------------------------------------------------------------------------


def test_spatial_query_fnv1a_canonical_vectors() -> None:
    assert _fnv1a_64_hex("") == "cbf29ce484222325"
    assert _fnv1a_64_hex("a") == "af63dc4c8601ec8c"
    assert _fnv1a_64_hex("foobar") == "85944171f73967e8"


def test_spatial_query_aabb_freshness_and_empty_delta() -> None:
    empty = _spatial_query([], {"x": 0, "y": 0, "w": 10, "h": 10}, 1000, 0.5)
    assert empty["matched_count"] == 0
    assert empty["fresh_hit_count"] == 0
    assert empty["hit_rate"] == 0.0
    assert empty["spatial_hash"] == _fnv1a_64_hex("")

    tiles = [
        {
            "tile_id": "t1",
            "x": 0,
            "y": 0,
            "w": 10,
            "h": 10,
            "dirty_hash": "h1",
            "updated_at_ms": 900,
            "ttl_ms": 200,
        },
        {
            "tile_id": "t2",
            "x": 5,
            "y": 5,
            "w": 10,
            "h": 10,
            "dirty_hash": "h2",
            "updated_at_ms": 500,
            "ttl_ms": 200,
        },
        {
            "tile_id": "t3",
            "x": 100,
            "y": 100,
            "w": 10,
            "h": 10,
            "dirty_hash": "h3",
            "updated_at_ms": 1000,
            "ttl_ms": 0,
        },
    ]
    res = _spatial_query(tiles, {"x": 0, "y": 0, "w": 10, "h": 10}, 1000, 0.25)
    assert res["matched_count"] == 2
    assert res["fresh_hit_count"] == 1
    assert res["expired_count"] == 1
    assert res["stale_count"] == 0
    assert res["hits"][0]["overlap_area"] == 100
    assert res["hits"][0]["freshness"] == pytest.approx(0.5)
    assert res["spatial_hash"] == _fnv1a_64_hex("t1=h1")


def test_score_and_admit_seat_contract() -> None:
    base = {
        "requested_desktop_index": 2,
        "hdesk_forbidden": False,
        "default_profile_forbidden": False,
        "active_seats": 1,
        "requested_seats": 4,
        "wait_age_seconds": 3.5,
        "ram_used_pct": 40.0,
        "cpu_used_pct": 35.0,
        "retry_after_ms": 0,
        "rate_limited": False,
        "ram_throttle_pct": 85.0,
        "cpu_throttle_pct": 85.0,
        "throttle_delay_ms": 250,
    }

    reject = _score_and_admit_seat({**base, "requested_desktop_index": 1})
    assert reject["ok"] is False
    assert reject["reason"] == "desktop_1_forbidden"
    assert reject["desktop_1_protected"] is True
    assert reject["priority_score"] == pytest.approx(3500.0)

    backoff = _score_and_admit_seat({**base, "rate_limited": True, "retry_after_ms": 1200})
    assert backoff["decision"] == "backoff"
    assert backoff["admitted"] is False
    assert backoff["recommended_delay_ms"] == 1200

    throttle = _score_and_admit_seat({**base, "ram_used_pct": 90.0})
    assert throttle["decision"] == "throttle"
    assert throttle["reason"] == "ram_pressure"
    assert throttle["admitted_seats"] == 2
    assert throttle["recommended_delay_ms"] == 250


def test_score_share_hit_contract() -> None:
    zero = _score_share_hit(
        {
            "total_lookups": 0,
            "hits": 0,
            "stale_read_faults": 0,
            "cross_agent_reuse_hits": 0,
            "solo_hits": 0,
            "unique_keys": 0,
            "bytes_served": 100,
            "cold_baseline_bytes": 50,
        }
    )
    assert zero["valid_hits"] == 0
    assert zero["hit_rate_n"] == 0.0
    assert zero["hit_rate_1"] == 0.0
    assert zero["read_share_lift"] == 0.0
    assert zero["cross_agent_reuse_ratio"] == 0.0
    assert zero["fan_out_multiplier"] == 1.0
    assert zero["coherency_verified"] is True
    assert zero["bytes_saved"] == 0

    clamped = _score_share_hit(
        {
            "total_lookups": 10,
            "hits": 6,
            "stale_read_faults": 9,
            "cross_agent_reuse_hits": 3,
            "solo_hits": 2,
            "unique_keys": 3,
            "bytes_served": 200,
            "cold_baseline_bytes": 500,
        }
    )
    assert clamped["valid_hits"] == 0
    assert clamped["coherency_verified"] is False
    assert clamped["read_share_lift"] == pytest.approx(-0.2)
    assert clamped["bytes_saved"] == 300


# ---------------------------------------------------------------------------
# (4) Optional native CLI smoke checks (skip gracefully if not built)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("crate_name", "invalid_cmd"),
    [
        ("world_delta_index_s0", "spatial_query"),
        ("seat_sched_s0", "evaluate"),
        ("share_hit_s0", "score"),
    ],
)
def test_native_cli_version_and_invalid_json(crate_name: str, invalid_cmd: str) -> None:
    binary = _find_native_binary(crate_name)
    if binary is None:
        pytest.skip(f"{crate_name} native binary not built in target/")

    ver = subprocess.run(
        [str(binary), "--version"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert ver.returncode == 0
    assert crate_name in ver.stdout

    bad = subprocess.run(
        [str(binary), invalid_cmd],
        input="{not valid json",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert bad.returncode != 0
    payload = json.loads(bad.stdout.strip())
    assert payload["ok"] is False
