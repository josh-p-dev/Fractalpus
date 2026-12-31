"""Behavioral compaction, edge-case, latency, and Python/Blood parity tests for world_state_delta_s0."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CRATE_DIR = _REPO_ROOT / "fractalpus-native" / "world_state_delta_s0"

_FNV1A_64_OFFSET_BASIS = 0xCBF29CE484222325
_FNV1A_64_PRIME = 0x100000001B3
_FNV1A_64_MASK = (1 << 64) - 1


def _find_native_binary() -> Path | None:
    """Locate a pre-built world_state_delta_s0 binary if present."""
    candidates = [
        _CRATE_DIR / "target" / "release" / "world_state_delta_s0.exe",
        _CRATE_DIR / "target" / "release" / "world_state_delta_s0",
        _CRATE_DIR / "target" / "debug" / "world_state_delta_s0.exe",
        _CRATE_DIR / "target" / "debug" / "world_state_delta_s0",
        _REPO_ROOT / "fractalpus-native" / "target" / "release" / "world_state_delta_s0.exe",
        _REPO_ROOT / "fractalpus-native" / "target" / "release" / "world_state_delta_s0",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _require_native_binary() -> Path:
    binary = _find_native_binary()
    if binary is None:
        pytest.skip("world_state_delta_s0 native binary not built in this environment")
    return binary


def _run_native(binary: Path, payload: dict[str, Any] | str) -> subprocess.CompletedProcess[str]:
    stdin_text = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(
        [str(binary)],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


def _fnv1a_64_hex(text: str) -> str:
    h = _FNV1A_64_OFFSET_BASIS
    for byte in text.encode("utf-8"):
        h = ((h ^ byte) * _FNV1A_64_PRIME) & _FNV1A_64_MASK
    return f"{h:016x}"


def _py_diff_tiles(
    prev_tiles: list[dict[str, str]],
    curr_tiles: list[dict[str, str]],
) -> dict[str, Any]:
    prev_map = {t["tile_id"]: t["hash"] for t in prev_tiles}
    curr_map = {t["tile_id"]: t["hash"] for t in curr_tiles}
    prev_ids = sorted(prev_map)
    curr_ids = sorted(curr_map)

    dirty_tiles: list[str] = []
    unchanged_count = 0
    for tid in curr_ids:
        if tid in prev_map and prev_map[tid] == curr_map[tid]:
            unchanged_count += 1
        else:
            dirty_tiles.append(tid)

    removed_tiles = [tid for tid in prev_ids if tid not in curr_map]
    total_tiles = len(curr_ids)
    dirty_count = len(dirty_tiles)
    dirty_ratio = 0.0 if total_tiles == 0 else dirty_count / total_tiles
    dirty_part = ",".join(f"{tid}={curr_map[tid]}" for tid in dirty_tiles)
    removed_part = ",".join(removed_tiles)
    delta_hash = _fnv1a_64_hex(f"dirty:{dirty_part}|removed:{removed_part}")
    return {
        "dirty_tiles": dirty_tiles,
        "removed_tiles": removed_tiles,
        "unchanged_count": unchanged_count,
        "dirty_count": dirty_count,
        "total_tiles": total_tiles,
        "dirty_ratio": dirty_ratio,
        "delta_hash": delta_hash,
    }


def _py_frame_delta_lookup(
    entries: list[dict[str, Any]],
    content_key: str,
    dirty_hash: str,
    now_ms: int,
) -> dict[str, Any]:
    by_key = {e["content_key"]: e for e in entries}
    if content_key not in by_key:
        return {"status": "miss", "hit": False, "payload_json": "", "age_ms": 0}
    e = by_key[content_key]
    age_ms = now_ms - e["updated_at_ms"] if now_ms >= e["updated_at_ms"] else 0
    if e["dirty_hash"] != dirty_hash:
        return {"status": "stale_dirty_hash", "hit": False, "payload_json": "", "age_ms": age_ms}
    if e["ttl_ms"] > 0 and age_ms >= e["ttl_ms"]:
        return {"status": "expired", "hit": False, "payload_json": "", "age_ms": age_ms}
    return {"status": "hit", "hit": True, "payload_json": e["payload_json"], "age_ms": age_ms}


def _py_seat_hash(seat: dict[str, Any]) -> str:
    tiles = sorted(seat["tiles"], key=lambda t: t["tile_id"])
    tiles_str = ",".join(f"{t['tile_id']}={t['hash']}" for t in tiles)
    return _fnv1a_64_hex(
        f"seat:{seat['seat_id']}|uia:{seat['uia_hash']}|vision:{seat['vision_hash']}|tiles:{tiles_str}"
    )


def _py_merkle_root(leaf_hashes: list[str]) -> str:
    if not leaf_hashes:
        return _fnv1a_64_hex("empty")
    cur = list(leaf_hashes)
    while len(cur) > 1:
        nxt: list[str] = []
        for idx in range(0, len(cur), 2):
            left = cur[idx]
            right = cur[idx + 1] if idx + 1 < len(cur) else cur[idx]
            nxt.append(_fnv1a_64_hex(f"node:{left}:{right}"))
        cur = nxt
    return cur[0]


def test_python_reference_fnv1a_vectors() -> None:
    assert _fnv1a_64_hex("") == "cbf29ce484222325"
    assert _fnv1a_64_hex("a") == "af63dc4c8601ec8c"
    assert _fnv1a_64_hex("foobar") == "85944171f73967e8"


def test_python_reference_diff_tiles_unchanged_and_empty() -> None:
    empty = _py_diff_tiles([], [])
    assert empty["dirty_count"] == 0
    assert empty["total_tiles"] == 0
    assert empty["dirty_ratio"] == 0.0
    assert empty["delta_hash"] == _fnv1a_64_hex("dirty:|removed:")

    frame = [{"tile_id": "t0", "hash": "h0"}, {"tile_id": "t1", "hash": "h1"}]
    unchanged = _py_diff_tiles(frame, frame)
    assert unchanged["dirty_tiles"] == []
    assert unchanged["removed_tiles"] == []
    assert unchanged["unchanged_count"] == 2
    assert unchanged["dirty_count"] == 0
    assert unchanged["dirty_ratio"] == 0.0
    assert unchanged["delta_hash"] == _fnv1a_64_hex("dirty:|removed:")


@pytest.mark.parametrize(
    ("now_ms", "dirty_hash", "ttl_ms", "expected_status", "expected_age"),
    [
        (900, "d1", 500, "hit", 0),
        (1000, "d1", 500, "hit", 0),
        (1499, "d1", 500, "hit", 499),
        (1500, "d1", 500, "expired", 500),
        (99999, "d1", 0, "hit", 98999),
        (2000, "d_wrong", 500, "stale_dirty_hash", 1000),
    ],
)
def test_python_reference_frame_delta_boundary_epochs(
    now_ms: int,
    dirty_hash: str,
    ttl_ms: int,
    expected_status: str,
    expected_age: int,
) -> None:
    entries = [
        {
            "content_key": "k1",
            "dirty_hash": "d1",
            "payload_json": '{"v":1}',
            "updated_at_ms": 1000,
            "ttl_ms": ttl_ms,
        }
    ]
    res = _py_frame_delta_lookup(entries, "k1", dirty_hash, now_ms)
    assert res["status"] == expected_status
    assert res["age_ms"] == expected_age
    assert res["hit"] is (expected_status == "hit")


def test_native_diff_tiles_parity_and_latency() -> None:
    binary = _require_native_binary()
    prev_tiles = [
        {"tile_id": f"t{i:02d}", "hash": f"h{i}"}
        for i in range(16)
    ]
    curr_tiles = [
        {"tile_id": f"t{i:02d}", "hash": f"h{i}_mod" if i in (2, 9) else f"h{i}"}
        for i in range(15)
    ] + [{"tile_id": "t99", "hash": "h99"}]

    expected = _py_diff_tiles(prev_tiles, curr_tiles)
    t0 = time.perf_counter()
    proc = _run_native(
        binary,
        {"op": "diff_tiles", "prev_tiles": prev_tiles, "curr_tiles": curr_tiles},
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0
    assert elapsed_ms < 5000.0

    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["backend"] == "blood_s0"
    for key, value in expected.items():
        if key == "dirty_ratio":
            assert data[key] == pytest.approx(value)
        else:
            assert data[key] == value


def test_native_frame_delta_lookup_and_root_parity() -> None:
    binary = _require_native_binary()
    entries = [
        {
            "content_key": "k1",
            "dirty_hash": "d1",
            "payload_json": '{"ok":true}',
            "updated_at_ms": 1000,
            "ttl_ms": 500,
        }
    ]
    proc = _run_native(
        binary,
        {
            "op": "frame_delta_lookup",
            "entries": entries,
            "content_key": "k1",
            "dirty_hash": "d1",
            "now_ms": 1500,
        },
    )
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["status"] == "expired"
    assert data["hit"] is False
    assert data["age_ms"] == 500

    seats = [
        {
            "seat_id": "seat-b",
            "uia_hash": "u2",
            "vision_hash": "v2",
            "tiles": [{"tile_id": "t0", "hash": "h2"}],
        },
        {
            "seat_id": "seat-a",
            "uia_hash": "u1",
            "vision_hash": "v1",
            "tiles": [{"tile_id": "t0", "hash": "h1"}],
        },
    ]
    expected_root = _py_merkle_root(
        [_py_seat_hash(s) for s in sorted(seats, key=lambda x: x["seat_id"])]
    )
    root_proc = _run_native(binary, {"op": "root", "seats": seats})
    assert root_proc.returncode == 0
    root_data = json.loads(root_proc.stdout)
    assert root_data["ok"] is True
    assert root_data["root_hash"] == expected_root
