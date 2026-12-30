"""Live end-to-end tests for the Pure-Blood S0 World-State Delta & Merkle Engine."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from fractalpus.ghost_hands.shared_world_state import (
    WORLD_STATE_DELTA_S0_ENV_VAR,
    SharedWorldStateFabric,
    compute_dynamic_cache_budget,
    discover_delta_s0_binary,
    lookup_frame_delta,
)
from fractalpus.ghost_hands.shared_world_state import (
    diff_dirty_tiles as fabric_diff_dirty_tiles,
)
from fractalpus.ghost_hands.world_merkle_bridge import (
    WORLD_MERKLE_ENV_VAR,
    compute_merkle_root,
    compute_seat_hash,
    discover_native_binary,
    fnv1a_64_hex,
    query_seat_state,
    upsert_seat_delta,
    verify_merkle_proof,
)
from fractalpus.ghost_hands.world_merkle_bridge import (
    diff_dirty_tiles as merkle_diff_dirty_tiles,
)


def _make_concurrent_seats(seat_count: int = 128, tiles_per_seat: int = 8) -> list[dict[str, object]]:
    seats: list[dict[str, object]] = []
    for idx in range(seat_count):
        tiles = [
            {"tile_id": f"r{t // 4}_c{t % 4}", "hash": fnv1a_64_hex(f"seat-{idx:03d}:tile-{t}")}
            for t in range(tiles_per_seat)
        ]
        seats.append(
            {
                "seat_id": f"agent-seat-{idx:03d}",
                "uia_hash": fnv1a_64_hex(f"uia:{idx}"),
                "vision_hash": fnv1a_64_hex(f"vision:{idx}"),
                "tiles": tiles,
            }
        )
    return seats


def _expected_preferred_backend() -> str:
    return "blood_s0" if discover_delta_s0_binary() is not None else "python_fallback"


def test_binary_discovery_and_live_self_test() -> None:
    """Verify both discovery entrypoints locate the compiled world_state_delta_s0 binary."""
    delta_bin = discover_delta_s0_binary()
    merkle_bin = discover_native_binary()

    if delta_bin is None:
        pytest.skip("world_state_delta_s0 native binary not built in Python-only environment")
    assert delta_bin.is_file()
    assert "world_state_delta_s0" in delta_bin.name
    assert merkle_bin is not None
    assert merkle_bin.resolve() == delta_bin.resolve()

    proc = subprocess.run(
        [str(delta_bin)],
        input=json.dumps({"op": "self_test"}),
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["op"] == "self_test"
    assert payload["backend"] == "blood_s0"


def test_diff_dirty_tiles_native_and_python_parity() -> None:
    """Verify exact native-vs-Python parity for diff_dirty_tiles across both bridge modules."""
    prev_tiles = {
        "tile_0_0": "aaaa1111",
        "tile_0_1": "bbbb2222",
        "tile_1_0": "cccc3333",
        "tile_1_1": "dddd4444",
    }
    curr_tiles = {
        "tile_0_0": "aaaa1111",  # unchanged
        "tile_0_1": "ffff9999",  # changed
        "tile_1_0": "cccc3333",  # unchanged
        "tile_2_0": "eeee5555",  # added
        # tile_1_1 removed
    }

    native_fabric = fabric_diff_dirty_tiles(prev_tiles, curr_tiles, prefer_native=True)
    py_fabric = fabric_diff_dirty_tiles(prev_tiles, curr_tiles, prefer_native=False)
    native_merkle = merkle_diff_dirty_tiles(prev_tiles, curr_tiles, prefer_native=True)
    py_merkle = merkle_diff_dirty_tiles(prev_tiles, curr_tiles, prefer_native=False)

    expected_backend = _expected_preferred_backend()
    assert native_fabric["ok"] is True
    assert native_fabric["backend"] == expected_backend
    assert py_fabric["backend"] == "python_fallback"
    assert native_merkle["backend"] == expected_backend
    assert py_merkle["backend"] == "python_fallback"

    for result in (native_fabric, py_fabric, native_merkle, py_merkle):
        assert result["dirty_tiles"] == ["tile_0_1", "tile_2_0"]
        assert result["removed_tiles"] == ["tile_1_1"]
        assert result["unchanged_count"] == 2
        assert result["dirty_count"] == 2
        assert result["total_tiles"] == 4
        assert result["dirty_ratio"] == pytest.approx(0.5)
        assert len(result["delta_hash"]) == 16

    assert native_fabric["delta_hash"] == py_fabric["delta_hash"]
    assert native_merkle["delta_hash"] == py_merkle["delta_hash"]
    assert native_fabric["delta_hash"] == native_merkle["delta_hash"]


def test_lookup_frame_delta_states_parity_and_sub_ms_latency() -> None:
    """Verify hit, miss, stale_dirty_hash, expired states, native parity, and <1ms lookup."""
    base_ms = 1_700_000_000_000
    entries = [
        {
            "content_key": "tab:checkout:submit",
            "dirty_hash": "a1b2c3d4e5f60708",
            "payload_json": json.dumps({"bbox": [120, 440, 260, 490], "role": "button"}),
            "updated_at_ms": base_ms,
            "ttl_ms": 5_000,
        },
        {
            "content_key": "tab:checkout:total",
            "dirty_hash": "1122334455667788",
            "payload_json": json.dumps({"text": "$42.00"}),
            "updated_at_ms": base_ms - 10_000,
            "ttl_ms": 5_000,
        },
    ]

    cases = [
        ("tab:checkout:submit", "a1b2c3d4e5f60708", base_ms + 1_200, "hit", True, 1_200),
        ("tab:checkout:missing", "a1b2c3d4e5f60708", base_ms + 1_200, "miss", False, 0),
        ("tab:checkout:submit", "deadbeefcafebabe", base_ms + 1_200, "stale_dirty_hash", False, 1_200),
        ("tab:checkout:total", "1122334455667788", base_ms, "expired", False, 10_000),
    ]

    expected_backend = _expected_preferred_backend()
    for key, dirty_hash, now_ms, expected_status, expected_hit, expected_age in cases:
        native = lookup_frame_delta(entries, key, dirty_hash, now_ms=now_ms, prefer_native=True)
        fallback = lookup_frame_delta(entries, key, dirty_hash, now_ms=now_ms, prefer_native=False)

        assert native["ok"] is True
        assert native["backend"] == expected_backend
        assert fallback["backend"] == "python_fallback"

        for res in (native, fallback):
            assert res["status"] == expected_status
            assert res["hit"] is expected_hit
            assert res["age_ms"] == expected_age

        assert native["payload_json"] == fallback["payload_json"]
        if expected_hit:
            assert json.loads(native["payload_json"])["role"] == "button"
        else:
            assert native["payload_json"] == ""

    # Measure in-process <1ms dirty-tile cache lookup latency over 200 lookups
    t0 = time.perf_counter_ns()
    iterations = 200
    for _ in range(iterations):
        res = lookup_frame_delta(
            entries,
            "tab:checkout:submit",
            "a1b2c3d4e5f60708",
            now_ms=base_ms + 500,
            prefer_native=False,
        )
        assert res["hit"] is True
    avg_ms = ((time.perf_counter_ns() - t0) / 1_000_000.0) / iterations
    assert avg_ms < 1.0, f"expected <1ms in-process frame delta lookup, got {avg_ms:.4f}ms"


def test_merkle_root_upsert_and_proof_across_128_concurrent_seats() -> None:
    """Verify native-vs-Python Merkle root, seat hash, upsert, and proof parity for 128 seats."""
    seats = _make_concurrent_seats(seat_count=128, tiles_per_seat=8)

    native_root = compute_merkle_root(seats, prefer_native=True)
    py_root = compute_merkle_root(seats, prefer_native=False)

    expected_backend = _expected_preferred_backend()
    assert native_root["ok"] is True
    assert native_root["backend"] == expected_backend
    assert py_root["backend"] == "python_fallback"
    assert native_root["seat_count"] == 128
    assert native_root["root_hash"] == py_root["root_hash"]
    assert native_root["seat_hashes"] == py_root["seat_hashes"]

    # Spot-check individual seat hash parity
    sample_seat = seats[77]
    assert native_root["seat_hashes"][sample_seat["seat_id"]] == compute_seat_hash(sample_seat)

    # Incremental seat dirty-tile delta upsert
    delta = {
        "seat_id": "agent-seat-042",
        "uia_hash": fnv1a_64_hex("uia:42:updated"),
        "vision_hash": fnv1a_64_hex("vision:42:updated"),
        "tiles": [{"tile_id": "r0_c0", "hash": fnv1a_64_hex("dirty:tile:0")}],
    }
    native_upsert = upsert_seat_delta(seats, delta, prefer_native=True)
    py_upsert = upsert_seat_delta(seats, delta, prefer_native=False)

    assert native_upsert["ok"] is True
    assert native_upsert["backend"] == expected_backend
    assert py_upsert["backend"] == "python_fallback"
    assert native_upsert["root_hash"] == py_upsert["root_hash"]
    assert native_upsert["root_hash"] != native_root["root_hash"]
    assert native_upsert["root_changed"] is True
    assert native_upsert.get("dirty_tile_count", native_upsert.get("dirty_tiles")) == 1
    assert py_upsert["dirty_tiles"] == 1

    # Query proof from updated seats and verify with both native blood_s0 and Python fallback
    updated_seats = py_upsert["seats"]
    query = query_seat_state(updated_seats, "agent-seat-042", prefer_native=False)
    assert query["found"] is True
    assert query["root_hash"] == native_upsert["root_hash"]

    assert verify_merkle_proof(
        query["seat_hash"],
        query["proof"],
        native_upsert["root_hash"],
        prefer_native=True,
    ) is True
    assert verify_merkle_proof(
        query["seat_hash"],
        query["proof"],
        native_upsert["root_hash"],
        prefer_native=False,
    ) is True

    # Tampered root must fail verification in both native and Python
    assert verify_merkle_proof(
        query["seat_hash"],
        query["proof"],
        "0000000000000000",
        prefer_native=True,
    ) is False
    assert verify_merkle_proof(
        query["seat_hash"],
        query["proof"],
        "0000000000000000",
        prefer_native=False,
    ) is False


def test_graceful_python_fallback_when_binary_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify missing binary env var + absent binary cleanly falls back to python_fallback."""
    missing_bin = str(tmp_path / "nonexistent_world_state_delta_s0_bin")
    monkeypatch.setenv(WORLD_STATE_DELTA_S0_ENV_VAR, missing_bin)
    monkeypatch.setenv(WORLD_MERKLE_ENV_VAR, missing_bin)

    # Also redirect _repo_root so repo-local compiled binary is not discovered during fallback test
    monkeypatch.setattr(
        "fractalpus.ghost_hands.shared_world_state._repo_root",
        lambda: tmp_path,
    )
    monkeypatch.setattr(
        "fractalpus.ghost_hands.world_merkle_bridge._repo_root",
        lambda: tmp_path,
    )
    monkeypatch.setattr("shutil.which", lambda _name: None)

    assert discover_delta_s0_binary() is None
    assert discover_native_binary() is None

    diff_res = fabric_diff_dirty_tiles({"t0": "h0"}, {"t0": "h1"}, prefer_native=True)
    assert diff_res["ok"] is True
    assert diff_res["backend"] == "python_fallback"
    assert diff_res["dirty_tiles"] == ["t0"]

    lookup_res = lookup_frame_delta(
        [
            {
                "content_key": "k1",
                "dirty_hash": diff_res["delta_hash"],
                "payload_json": '{"ok":true}',
                "updated_at_ms": 1_000,
                "ttl_ms": 5_000,
            }
        ],
        "k1",
        diff_res["delta_hash"],
        now_ms=1_500,
        prefer_native=True,
    )
    assert lookup_res["ok"] is True
    assert lookup_res["backend"] == "python_fallback"
    assert lookup_res["status"] == "hit"
    assert lookup_res["hit"] is True

    root_res = compute_merkle_root(_make_concurrent_seats(seat_count=4, tiles_per_seat=2), prefer_native=True)
    assert root_res["ok"] is True
    assert root_res["backend"] == "python_fallback"
    assert root_res["seat_count"] == 4


def test_compute_dynamic_cache_budget_live_os_telemetry() -> None:
    """Verify compute_dynamic_cache_budget uses live OS RAM/CPU headroom without static caps."""
    budget = compute_dynamic_cache_budget(memory_fraction=0.15, avg_entry_bytes=4096)

    assert budget["cpu_count"] == (os.cpu_count() or 1)
    assert budget["cpu_count"] >= 1
    assert budget["total_ram_bytes"] > 0
    assert budget["available_ram_bytes"] > 0
    assert budget["budget_bytes"] > 0
    assert budget["recommended_entries"] > 0
    assert budget["telemetry_source"] in {"windows_global_memory_status_ex", "posix_sysconf"}

    # Doubling memory_fraction must scale budget_bytes proportionally (no hidden static clamp)
    larger = compute_dynamic_cache_budget(memory_fraction=0.30, avg_entry_bytes=4096)
    assert larger["budget_bytes"] > budget["budget_bytes"]
    assert larger["recommended_entries"] > budget["recommended_entries"]


def test_shared_world_state_fabric_live_integration(tmp_path: Path) -> None:
    """Verify live SharedWorldStateFabric grounding cache + atlas + dirty-tile delta lookup."""
    db_path = tmp_path / "world_state_p41.db"
    fabric = SharedWorldStateFabric(db_path=db_path)

    expected_backend = _expected_preferred_backend()
    prev_tiles = {"t0": "aaa", "t1": "bbb", "t2": "ccc"}
    curr_tiles = {"t0": "aaa", "t1": "ddd", "t2": "ccc"}
    delta = fabric_diff_dirty_tiles(prev_tiles, curr_tiles, prefer_native=True)
    assert delta["backend"] == expected_backend
    assert delta["dirty_tiles"] == ["t1"]

    now_ms = 1_700_000_050_000
    payload = json.dumps({"selector": "#pay-now", "dirty_tiles": delta["dirty_tiles"]})

    # Store in atlas and grounding cache keyed by the live delta_hash
    atlas_entry = fabric.put_atlas(
        key="page:checkout",
        kind="dom_anchor",
        payload_json=payload,
        dirty_hash=delta["delta_hash"],
        author_agent_id="worker-01",
        ttl_ms=30_000,
        now_ms=now_ms,
    )
    assert atlas_entry.dirty_hash == delta["delta_hash"]

    atlas_hit = fabric.get_atlas("page:checkout", expected_dirty_hash=delta["delta_hash"], now_ms=now_ms + 250)
    assert atlas_hit.ok is True
    assert atlas_hit.entry is not None
    assert json.loads(atlas_hit.entry.payload_json)["selector"] == "#pay-now"

    grounding_entry = fabric.put_grounding(
        content_key="frame:checkout:01",
        dirty_hash=delta["delta_hash"],
        payload_json=payload,
        author_agent_id="worker-01",
        ttl_ms=30_000,
        now_ms=now_ms,
    )
    grounding_hit = fabric.get_grounding(
        "frame:checkout:01",
        expected_dirty_hash=delta["delta_hash"],
        now_ms=now_ms + 250,
    )
    assert grounding_hit.ok is True
    assert grounding_hit.entry is not None
    assert grounding_hit.lookup_latency_ms < 50.0

    # Cross-check with live native blood_s0 frame_delta_lookup using the grounding entry
    native_lookup = lookup_frame_delta(
        [grounding_entry],
        "frame:checkout:01",
        delta["delta_hash"],
        now_ms=now_ms + 250,
        prefer_native=True,
    )
    assert native_lookup["backend"] == expected_backend
    assert native_lookup["status"] == "hit"
    assert native_lookup["hit"] is True
    assert native_lookup["payload_json"] == payload
