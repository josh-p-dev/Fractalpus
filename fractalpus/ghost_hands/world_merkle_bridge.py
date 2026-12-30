"""Python bridge and canonical FNV-1a parity layer for Blood World-State Merkle Index.

Dynamically discovers the compiled ``world_state_merkle`` native Blood binary,
invokes it over stdin/stdout JSON, and falls back deterministically to a pure
Python implementation (``backend="python_fallback"``) when the native binary
is not built or unavailable.

No artificial seat/tile/worker caps are imposed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

__all__ = [
    "WORLD_MERKLE_ENV_VAR",
    "WORLD_STATE_DELTA_S0_ENV_VAR",
    "benchmark_100_seats",
    "compute_merkle_root",
    "compute_seat_hash",
    "diff_dirty_tiles",
    "diff_world_state",
    "discover_native_binary",
    "fnv1a_64_hex",
    "query_seat_state",
    "upsert_seat_delta",
    "verify_merkle_proof",
]

WORLD_MERKLE_ENV_VAR: str = "FRACTALPUS_WORLD_MERKLE_BIN"
WORLD_STATE_DELTA_S0_ENV_VAR: str = "FRACTALPUS_WORLD_STATE_DELTA_S0_BIN"

_FNV1A_OFFSET_BASIS: int = 0xCBF29CE484222325
_FNV1A_PRIME: int = 0x100000001B3
_FNV1A_MASK_64: int = 0xFFFFFFFFFFFFFFFF


def fnv1a_64_hex(data: str | bytes | bytearray | memoryview) -> str:
    """Compute canonical 64-bit FNV-1a hash as 16-char lowercase hex."""
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    h = _FNV1A_OFFSET_BASIS
    for byte in raw:
        h ^= byte
        h = (h * _FNV1A_PRIME) & _FNV1A_MASK_64
    return f"{h:016x}"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def discover_native_binary() -> Path | None:
    """Dynamically locate ``world_state_delta_s0`` or ``world_state_merkle`` if available.

    Search order:
    1. ``FRACTALPUS_WORLD_STATE_DELTA_S0_BIN`` environment variable
    2. ``FRACTALPUS_WORLD_MERKLE_BIN`` environment variable
    3. ``fractalpus-native/world_state_delta_s0/{target/release,target/debug,target,build/release,build/debug,build,.}``
    4. ``shutil.which("world_state_delta_s0")``
    5. ``native/world_state_merkle/{.,target/...,build/...}``
    6. ``shutil.which("world_state_merkle")``
    """
    for env_var in (WORLD_STATE_DELTA_S0_ENV_VAR, WORLD_MERKLE_ENV_VAR):
        env_override = os.environ.get(env_var, "").strip()
        if env_override:
            cand = Path(env_override)
            if cand.is_file():
                return cand

    delta_exe_names = (
        ("world_state_delta_s0.exe", "world_state_delta_s0")
        if os.name == "nt"
        else ("world_state_delta_s0",)
    )
    delta_base = _repo_root() / "fractalpus-native" / "world_state_delta_s0"
    delta_subdirs = (
        Path("target") / "release",
        Path("target") / "debug",
        Path("target"),
        Path("build") / "release",
        Path("build") / "debug",
        Path("build"),
        Path("."),
    )
    for subdir in delta_subdirs:
        for exe in delta_exe_names:
            cand = delta_base / subdir / exe
            if cand.is_file():
                return cand

    delta_which = shutil.which("world_state_delta_s0")
    if delta_which:
        cand = Path(delta_which)
        if cand.is_file():
            return cand

    exe_names = ("world_state_merkle.exe", "world_state_merkle") if os.name == "nt" else ("world_state_merkle",)
    base = _repo_root() / "native" / "world_state_merkle"
    subdirs = (
        Path("."),
        Path("target") / "release",
        Path("target") / "debug",
        Path("target"),
        Path("build") / "release",
        Path("build") / "debug",
        Path("build"),
    )
    for subdir in subdirs:
        for exe in exe_names:
            cand = base / subdir / exe
            if cand.is_file():
                return cand

    which_hit = shutil.which("world_state_merkle")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand
    return None


def _normalize_tiles(raw_tiles: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if isinstance(raw_tiles, Mapping):
        for tile_id, tile_hash in raw_tiles.items():
            items.append({"tile_id": str(tile_id), "hash": str(tile_hash)})
    elif isinstance(raw_tiles, Sequence) and not isinstance(raw_tiles, (str, bytes)):
        for tile in raw_tiles:
            if isinstance(tile, Mapping):
                tid = str(tile.get("tile_id", ""))
                thash = str(tile.get("hash", ""))
                items.append({"tile_id": tid, "hash": thash})
    items.sort(key=lambda t: t["tile_id"])
    return items


def _normalize_seat(raw_seat: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "seat_id": str(raw_seat.get("seat_id", "")),
        "uia_hash": str(raw_seat.get("uia_hash", "") or ""),
        "vision_hash": str(raw_seat.get("vision_hash", "") or ""),
        "tiles": _normalize_tiles(raw_seat.get("tiles", ())),
    }


def _normalize_seats(seats: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for raw in seats:
        seat = _normalize_seat(raw)
        by_id[seat["seat_id"]] = seat
    return [by_id[k] for k in sorted(by_id)]


def compute_seat_hash(seat: Mapping[str, Any]) -> str:
    """Compute canonical FNV-1a 64-bit hash for a seat snapshot."""
    norm = _normalize_seat(seat)
    tiles_str = ",".join(f"{t['tile_id']}={t['hash']}" for t in norm["tiles"])
    payload = (
        f"seat:{norm['seat_id']}"
        f"|uia:{norm['uia_hash']}"
        f"|vision:{norm['vision_hash']}"
        f"|tiles:{tiles_str}"
    )
    return fnv1a_64_hex(payload)


def _build_merkle_levels(leaf_hashes: list[str]) -> list[list[str]]:
    if not leaf_hashes:
        return [[fnv1a_64_hex("empty")]]
    levels: list[list[str]] = [list(leaf_hashes)]
    while len(levels[-1]) > 1:
        cur = levels[-1]
        if len(cur) % 2 == 1:
            cur_padded = cur + [cur[-1]]
        else:
            cur_padded = cur
        nxt: list[str] = []
        for idx in range(0, len(cur_padded), 2):
            nxt.append(fnv1a_64_hex(f"node:{cur_padded[idx]}:{cur_padded[idx + 1]}"))
        levels.append(nxt)
    return levels


def _build_merkle_proof(levels: list[list[str]], leaf_index: int) -> list[dict[str, str]]:
    proof: list[dict[str, str]] = []
    idx = leaf_index
    for level in levels[:-1]:
        if len(level) % 2 == 1:
            padded = level + [level[-1]]
        else:
            padded = level
        if idx % 2 == 0:
            proof.append({"side": "right", "hash": padded[idx + 1]})
        else:
            proof.append({"side": "left", "hash": padded[idx - 1]})
        idx //= 2
    return proof


def verify_merkle_proof(
    seat_hash: str,
    proof: Sequence[Mapping[str, Any]],
    expected_root: str,
    *,
    prefer_native: bool = True,
) -> bool:
    """Verify a leaf-to-root Merkle sibling proof (supports native and Python keys)."""
    if prefer_native:
        native = _invoke_native(
            {
                "op": "verify_proof",
                "seat_hash": str(seat_hash),
                "proof": [dict(step) for step in proof],
                "expected_root": str(expected_root),
            },
            require_root_hash=False,
        )
        if native is not None and isinstance(native.get("valid"), bool):
            return bool(native["valid"])

    current = str(seat_hash)
    for step in proof:
        side = str(step.get("side", step.get("position", "right")))
        sib = str(step.get("hash", step.get("sibling", "")))
        if side == "left":
            current = fnv1a_64_hex(f"node:{sib}:{current}")
        else:
            current = fnv1a_64_hex(f"node:{current}:{sib}")
    return current == str(expected_root)


def _invoke_native(
    payload: dict[str, Any],
    *,
    timeout_s: float = 15.0,
    require_root_hash: bool = True,
) -> dict[str, Any] | None:
    binary = discover_native_binary()
    if binary is None:
        return None
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        data = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("ok") is not True:
        return None
    if require_root_hash and not isinstance(data.get("root_hash"), str):
        return None
    data.setdefault("backend", "blood_s0")
    return data


def _elapsed_ms(start_ns: int) -> float:
    return round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 4)


def compute_merkle_root(
    seats: Sequence[Mapping[str, Any]],
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Compute canonical Merkle root over ``seats``."""
    norm_seats = _normalize_seats(seats)
    if prefer_native:
        native = _invoke_native({"op": "root", "seats": norm_seats})
        if native is not None:
            return native

    start_ns = time.perf_counter_ns()
    seat_hashes = {seat["seat_id"]: compute_seat_hash(seat) for seat in norm_seats}
    leaf_hashes = [seat_hashes[seat["seat_id"]] for seat in norm_seats]
    levels = _build_merkle_levels(leaf_hashes)
    root_hash = levels[-1][0]
    return {
        "ok": True,
        "op": "root",
        "backend": "python_fallback",
        "root_hash": root_hash,
        "seat_count": len(norm_seats),
        "seat_hashes": seat_hashes,
        "elapsed_ms": _elapsed_ms(start_ns),
    }


def upsert_seat_delta(
    seats: Sequence[Mapping[str, Any]],
    delta: Mapping[str, Any],
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Apply an incremental seat/dirty-tile delta update and recompute Merkle root."""
    norm_seats = _normalize_seats(seats)
    delta_norm = {
        "seat_id": str(delta.get("seat_id", "")),
        "uia_hash": None if delta.get("uia_hash") is None else str(delta.get("uia_hash")),
        "vision_hash": None if delta.get("vision_hash") is None else str(delta.get("vision_hash")),
        "tiles": _normalize_tiles(delta.get("tiles", ())) if "tiles" in delta else None,
    }
    if prefer_native:
        native_payload: dict[str, Any] = {
            "op": "upsert",
            "seats": norm_seats,
            "seat_id": delta_norm["seat_id"],
            "uia_hash": delta_norm["uia_hash"] or "",
            "vision_hash": delta_norm["vision_hash"] or "",
            "tiles": delta_norm["tiles"] or [],
            "replace_tiles": False,
        }
        native = _invoke_native(native_payload)
        if native is not None:
            dirty_count = int(native.get("dirty_tile_count", native.get("dirty_tiles", 0)))
            native.setdefault("dirty_tiles", dirty_count)
            native.setdefault("dirty_tile_count", dirty_count)
            native.setdefault("root_changed", bool(native.get("changed", False)))
            return native

    start_ns = time.perf_counter_ns()
    before_hashes = {seat["seat_id"]: compute_seat_hash(seat) for seat in norm_seats}
    before_levels = _build_merkle_levels([before_hashes[seat["seat_id"]] for seat in norm_seats])
    prev_root = before_levels[-1][0]

    by_id = {seat["seat_id"]: {**seat, "tiles": list(seat["tiles"])} for seat in norm_seats}
    seat_id = delta_norm["seat_id"]
    dirty_tile_count = 0
    if seat_id in by_id:
        existing = by_id[seat_id]
        if delta_norm["uia_hash"] is not None:
            existing["uia_hash"] = delta_norm["uia_hash"]
        if delta_norm["vision_hash"] is not None:
            existing["vision_hash"] = delta_norm["vision_hash"]
        if delta_norm["tiles"] is not None:
            tile_map = {t["tile_id"]: t["hash"] for t in existing["tiles"]}
            for dt in delta_norm["tiles"]:
                if tile_map.get(dt["tile_id"]) != dt["hash"]:
                    dirty_tile_count += 1
                tile_map[dt["tile_id"]] = dt["hash"]
            existing["tiles"] = [{"tile_id": k, "hash": tile_map[k]} for k in sorted(tile_map)]
    else:
        new_tiles = delta_norm["tiles"] or []
        dirty_tile_count = len(new_tiles)
        by_id[seat_id] = {
            "seat_id": seat_id,
            "uia_hash": delta_norm["uia_hash"] or "",
            "vision_hash": delta_norm["vision_hash"] or "",
            "tiles": new_tiles,
        }

    updated_seats = [by_id[k] for k in sorted(by_id)]
    after_hashes = {seat["seat_id"]: compute_seat_hash(seat) for seat in updated_seats}
    after_levels = _build_merkle_levels([after_hashes[seat["seat_id"]] for seat in updated_seats])
    root_hash = after_levels[-1][0]
    return {
        "ok": True,
        "op": "upsert",
        "backend": "python_fallback",
        "seat_id": seat_id,
        "seat_hash": after_hashes[seat_id],
        "previous_root_hash": prev_root,
        "root_hash": root_hash,
        "root_changed": root_hash != prev_root,
        "dirty_tiles": dirty_tile_count,
        "seat_count": len(updated_seats),
        "seats": updated_seats,
        "elapsed_ms": _elapsed_ms(start_ns),
    }


def _count_tile_diff(before_tiles: list[dict[str, str]], after_tiles: list[dict[str, str]]) -> int:
    b_map = {t["tile_id"]: t["hash"] for t in before_tiles}
    a_map = {t["tile_id"]: t["hash"] for t in after_tiles}
    keys = set(b_map) | set(a_map)
    return sum(1 for k in keys if b_map.get(k) != a_map.get(k))


def diff_dirty_tiles(
    prev_tiles: Any,
    curr_tiles: Any,
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Diff two tile maps/sequences via ``world_state_delta_s0`` with Python fallback."""
    norm_prev = _normalize_tiles(prev_tiles)
    norm_curr = _normalize_tiles(curr_tiles)
    if prefer_native:
        native = _invoke_native(
            {"op": "diff_tiles", "prev_tiles": norm_prev, "curr_tiles": norm_curr},
            require_root_hash=False,
        )
        if native is not None:
            return native

    start_ns = time.perf_counter_ns()
    prev_map = {t["tile_id"]: t["hash"] for t in norm_prev}
    curr_map = {t["tile_id"]: t["hash"] for t in norm_curr}

    dirty_tiles: list[str] = []
    unchanged_count = 0
    for tid in sorted(curr_map):
        if tid in prev_map and prev_map[tid] == curr_map[tid]:
            unchanged_count += 1
        else:
            dirty_tiles.append(tid)

    removed_tiles = [tid for tid in sorted(prev_map) if tid not in curr_map]
    total_tiles = len(curr_map)
    dirty_count = len(dirty_tiles)
    dirty_ratio = 0.0 if total_tiles == 0 else dirty_count / total_tiles

    dirty_part = ",".join(f"{tid}={curr_map[tid]}" for tid in dirty_tiles)
    removed_part = ",".join(removed_tiles)
    delta_hash = fnv1a_64_hex(f"dirty:{dirty_part}|removed:{removed_part}")

    return {
        "ok": True,
        "op": "diff_tiles",
        "backend": "python_fallback",
        "dirty_tiles": dirty_tiles,
        "removed_tiles": removed_tiles,
        "unchanged_count": unchanged_count,
        "dirty_count": dirty_count,
        "total_tiles": total_tiles,
        "dirty_ratio": dirty_ratio,
        "delta_hash": delta_hash,
        "elapsed_ms": _elapsed_ms(start_ns),
    }


def diff_world_state(
    before_seats: Sequence[Mapping[str, Any]],
    after_seats: Sequence[Mapping[str, Any]],
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Diff two world-state snapshots by seat hash and dirty tile count."""
    norm_before = _normalize_seats(before_seats)
    norm_after = _normalize_seats(after_seats)
    if prefer_native:
        native = _invoke_native(
            {"op": "diff", "before_seats": norm_before, "after_seats": norm_after}
        )
        if native is not None:
            return native

    start_ns = time.perf_counter_ns()
    before_map = {s["seat_id"]: s for s in norm_before}
    after_map = {s["seat_id"]: s for s in norm_after}
    before_hashes = {sid: compute_seat_hash(s) for sid, s in before_map.items()}
    after_hashes = {sid: compute_seat_hash(s) for sid, s in after_map.items()}

    before_root = _build_merkle_levels([before_hashes[k] for k in sorted(before_hashes)])[-1][0]
    after_root = _build_merkle_levels([after_hashes[k] for k in sorted(after_hashes)])[-1][0]

    added = sorted(set(after_map) - set(before_map))
    removed = sorted(set(before_map) - set(after_map))
    changed = sorted(
        sid
        for sid in set(before_map) & set(after_map)
        if before_hashes[sid] != after_hashes[sid]
    )

    dirty_tile_count = (
        sum(len(after_map[sid]["tiles"]) for sid in added)
        + sum(len(before_map[sid]["tiles"]) for sid in removed)
        + sum(_count_tile_diff(before_map[sid]["tiles"], after_map[sid]["tiles"]) for sid in changed)
    )

    return {
        "ok": True,
        "op": "diff",
        "backend": "python_fallback",
        "before_root_hash": before_root,
        "after_root_hash": after_root,
        "root_hash": after_root,
        "equal": before_root == after_root,
        "added_seats": added,
        "removed_seats": removed,
        "changed_seats": changed,
        "dirty_tile_count": dirty_tile_count,
        "elapsed_ms": _elapsed_ms(start_ns),
    }


def query_seat_state(
    seats: Sequence[Mapping[str, Any]],
    seat_id: str,
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Query a single seat hash and its Merkle proof against the current root."""
    norm_seats = _normalize_seats(seats)
    target_id = str(seat_id)
    if prefer_native:
        native = _invoke_native({"op": "query", "seats": norm_seats, "seat_id": target_id})
        if native is not None:
            return native

    start_ns = time.perf_counter_ns()
    leaf_hashes = [compute_seat_hash(seat) for seat in norm_seats]
    levels = _build_merkle_levels(leaf_hashes)
    root_hash = levels[-1][0]

    found_idx: int | None = None
    for idx, seat in enumerate(norm_seats):
        if seat["seat_id"] == target_id:
            found_idx = idx
            break

    if found_idx is None:
        return {
            "ok": True,
            "op": "query",
            "backend": "python_fallback",
            "found": False,
            "seat_id": target_id,
            "seat_hash": None,
            "seat": None,
            "proof": [],
            "root_hash": root_hash,
            "elapsed_ms": _elapsed_ms(start_ns),
        }

    proof = _build_merkle_proof(levels, found_idx)
    return {
        "ok": True,
        "op": "query",
        "backend": "python_fallback",
        "found": True,
        "seat_id": target_id,
        "seat_hash": leaf_hashes[found_idx],
        "seat": norm_seats[found_idx],
        "proof": proof,
        "root_hash": root_hash,
        "elapsed_ms": _elapsed_ms(start_ns),
    }


def _generate_synthetic_seats(seat_count: int, tiles_per_seat: int) -> list[dict[str, Any]]:
    seats: list[dict[str, Any]] = []
    for i in range(seat_count):
        sid = f"seat-{i}"
        tiles = [
            {"tile_id": f"t{t}", "hash": fnv1a_64_hex(f"seat:{i}:tile:{t}")}
            for t in range(tiles_per_seat)
        ]
        seats.append(
            {
                "seat_id": sid,
                "uia_hash": fnv1a_64_hex(f"uia:{i}"),
                "vision_hash": fnv1a_64_hex(f"vision:{i}"),
                "tiles": tiles,
            }
        )
    return seats


def benchmark_100_seats(
    seat_count: int = 128,
    tiles_per_seat: int = 16,
    queries: int = 100,
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Benchmark Merkle root build, dirty-tile upsert, and proof queries at scale."""
    if seat_count < 0 or tiles_per_seat < 0 or queries < 0:
        raise ValueError("seat_count, tiles_per_seat, and queries must be non-negative")

    if prefer_native:
        native = _invoke_native(
            {
                "op": "benchmark",
                "seat_count": seat_count,
                "tiles_per_seat": tiles_per_seat,
                "query_iterations": queries,
                "queries": queries,
            }
        )
        if native is not None:
            q_iters = int(native.get("query_iterations", queries))
            native.setdefault("queries", q_iters)
            native.setdefault("avg_query_ms", float(native.get("avg_read_ms", 0.0)))
            return native

    total_start = time.perf_counter_ns()
    seats = _normalize_seats(_generate_synthetic_seats(seat_count, tiles_per_seat))

    build_start = time.perf_counter_ns()
    leaf_hashes = [compute_seat_hash(seat) for seat in seats]
    levels = _build_merkle_levels(leaf_hashes)
    root_hash = levels[-1][0]
    build_ms = _elapsed_ms(build_start)

    query_start = time.perf_counter_ns()
    if seats and queries > 0:
        for q in range(queries):
            idx = q % len(seats)
            _build_merkle_proof(levels, idx)
    query_total_ms = (time.perf_counter_ns() - query_start) / 1_000_000.0
    avg_read_ms = round(query_total_ms / queries, 6) if queries > 0 else 0.0

    return {
        "ok": True,
        "op": "benchmark",
        "backend": "python_fallback",
        "seat_count": seat_count,
        "tiles_per_seat": tiles_per_seat,
        "queries": queries,
        "query_iterations": queries,
        "root_hash": root_hash,
        "build_ms": build_ms,
        "avg_read_ms": avg_read_ms,
        "avg_query_ms": avg_read_ms,
        "under_0_1ms": avg_read_ms < 0.1,
        "elapsed_ms": _elapsed_ms(total_start),
    }
