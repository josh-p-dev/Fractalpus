"""Behavioral tests for the Blood world-state Merkle bridge and CLI command."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.ghost_hands.world_merkle_bridge import (
    benchmark_100_seats,
    compute_merkle_root,
    compute_seat_hash,
    diff_world_state,
    discover_native_binary,
    fnv1a_64_hex,
    query_seat_state,
    upsert_seat_delta,
    verify_merkle_proof,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_sample_seats() -> list[dict]:
    return [
        {
            "seat_id": "seat-b",
            "uia_hash": "uia-b",
            "vision_hash": "vis-b",
            "tiles": [
                {"tile_id": "tile-2", "hash": "bb22"},
                {"tile_id": "tile-1", "hash": "bb11"},
            ],
        },
        {
            "seat_id": "seat-a",
            "uia_hash": "uia-a",
            "vision_hash": "vis-a",
            "tiles": [
                {"tile_id": "tile-2", "hash": "aa22"},
                {"tile_id": "tile-1", "hash": "aa11"},
            ],
        },
        {
            "seat_id": "seat-c",
            "uia_hash": "uia-c",
            "vision_hash": "vis-c",
            "tiles": [{"tile_id": "tile-1", "hash": "cc11"}],
        },
    ]


def test_fnv1a_canonical_empty_and_known_vector() -> None:
    assert fnv1a_64_hex("") == "cbf29ce484222325"
    empty_res = compute_merkle_root([], prefer_native=False)
    assert empty_res["ok"] is True
    assert empty_res["root_hash"] == fnv1a_64_hex("empty")
    assert empty_res["seat_count"] == 0
    assert empty_res["backend"] == "python_fallback"


def test_merkle_root_deterministic_across_reordering() -> None:
    seats_a = _make_sample_seats()
    seats_b = [
        {
            **seat,
            "tiles": list(reversed(seat["tiles"])),
        }
        for seat in reversed(seats_a)
    ]

    res_a = compute_merkle_root(seats_a, prefer_native=False)
    res_b = compute_merkle_root(seats_b, prefer_native=False)

    assert res_a["root_hash"] == res_b["root_hash"]
    assert res_a["seat_hashes"] == res_b["seat_hashes"]
    assert len(res_a["root_hash"]) == 16
    assert res_a["root_hash"] == res_a["root_hash"].lower()


def test_incremental_dirty_tile_upsert_and_diff() -> None:
    before = _make_sample_seats()
    delta = {
        "seat_id": "seat-a",
        "tiles": [{"tile_id": "tile-2", "hash": "aa99"}],
    }
    up = upsert_seat_delta(before, delta, prefer_native=False)

    assert up["ok"] is True
    assert up["root_changed"] is True
    assert up["dirty_tiles"] == 1
    assert up["root_hash"] != up["previous_root_hash"]

    diff = diff_world_state(before, up["seats"], prefer_native=False)
    assert diff["ok"] is True
    assert diff["equal"] is False
    assert diff["added_seats"] == []
    assert diff["removed_seats"] == []
    assert diff["changed_seats"] == ["seat-a"]
    assert diff["dirty_tile_count"] == 1
    assert diff["before_root_hash"] == up["previous_root_hash"]
    assert diff["after_root_hash"] == up["root_hash"]

    # Re-applying the exact same dirty tile is a no-op.
    noop = upsert_seat_delta(up["seats"], delta, prefer_native=False)
    assert noop["root_changed"] is False
    assert noop["dirty_tiles"] == 0
    assert noop["root_hash"] == up["root_hash"]


def test_diff_detects_added_and_removed_seats() -> None:
    before = _make_sample_seats()
    after = [s for s in before if s["seat_id"] != "seat-c"] + [
        {
            "seat_id": "seat-d",
            "uia_hash": "uia-d",
            "vision_hash": "vis-d",
            "tiles": [
                {"tile_id": "tile-1", "hash": "dd11"},
                {"tile_id": "tile-2", "hash": "dd22"},
            ],
        }
    ]
    diff = diff_world_state(before, after, prefer_native=False)
    assert diff["added_seats"] == ["seat-d"]
    assert diff["removed_seats"] == ["seat-c"]
    assert diff["changed_seats"] == []
    assert diff["dirty_tile_count"] == 3


def test_query_seat_state_merkle_proof_verification() -> None:
    seats = _make_sample_seats()
    for seat in seats:
        res = query_seat_state(seats, seat["seat_id"], prefer_native=False)
        assert res["ok"] is True
        assert res["found"] is True
        assert res["seat_hash"] == compute_seat_hash(seat)
        assert verify_merkle_proof(res["seat_hash"], res["proof"], res["root_hash"]) is True
        # Tampering with leaf hash must fail verification.
        assert verify_merkle_proof("0" * 16, res["proof"], res["root_hash"]) is False

    missing = query_seat_state(seats, "seat-missing", prefer_native=False)
    assert missing["ok"] is True
    assert missing["found"] is False
    assert missing["seat_hash"] is None
    assert missing["proof"] == []


def test_benchmark_150_seats_no_artificial_cap() -> None:
    bench = benchmark_100_seats(seat_count=156, tiles_per_seat=16, queries=100, prefer_native=False)
    assert bench["ok"] is True
    assert bench["seat_count"] == 156
    assert bench["tiles_per_seat"] == 16
    assert bench["queries"] == 100
    assert len(bench["root_hash"]) == 16
    assert bench["avg_query_ms"] >= 0.0
    assert bench["elapsed_ms"] >= 0.0


def test_native_binary_discovery_is_dynamic_and_cap_free() -> None:
    found = discover_native_binary()
    if found is not None:
        assert found.is_file()
    bridge_src = (REPO_ROOT / "fractalpus" / "ghost_hands" / "world_merkle_bridge.py").read_text(
        encoding="utf-8"
    )
    for banned in ("MAX_SEATS", "MAX_WORKERS", "MAX_TABS", "HARD_CAP_"):
        assert banned not in bridge_src


def test_cli_world_merkle_root_and_benchmark_json() -> None:
    import fractalpus.commands as commands_pkg

    commands_pkg.discover_commands()
    seats_json = json.dumps(_make_sample_seats())
    root_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "world-merkle",
            "root",
            "--seats-json",
            seats_json,
            "--no-native",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert root_proc.returncode == 0, root_proc.stderr
    root_payload = json.loads(root_proc.stdout)
    assert root_payload["ok"] is True
    assert root_payload["root_hash"] == compute_merkle_root(_make_sample_seats(), prefer_native=False)["root_hash"]

    bench_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "world-merkle",
            "benchmark",
            "--seats",
            "128",
            "--tiles",
            "8",
            "--queries",
            "50",
            "--no-native",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bench_proc.returncode == 0, bench_proc.stderr
    bench_payload = json.loads(bench_proc.stdout)
    assert bench_payload["ok"] is True
    assert bench_payload["seat_count"] == 128
    assert bench_payload["queries"] == 50
    assert bench_payload["backend"] in {"blood_s0", "python_fallback"}


def test_native_blood_s0_and_python_fallback_parity() -> None:
    binary = discover_native_binary()
    if binary is None:
        import pytest

        pytest.skip("native world_state_merkle binary not built in this environment")
    assert binary.is_file()

    before = _make_sample_seats()
    delta = {"seat_id": "seat-a", "tiles": [{"tile_id": "tile-2", "hash": "aa99"}]}

    # root parity
    r_nat = compute_merkle_root(before, prefer_native=True)
    r_py = compute_merkle_root(before, prefer_native=False)
    assert r_nat["backend"] == "blood_s0"
    assert r_py["backend"] == "python_fallback"
    assert r_nat["root_hash"] == r_py["root_hash"]

    # upsert parity
    u_nat = upsert_seat_delta(before, delta, prefer_native=True)
    u_py = upsert_seat_delta(before, delta, prefer_native=False)
    assert u_nat["backend"] == "blood_s0"
    assert u_nat["root_hash"] == u_py["root_hash"]

    # diff parity
    d_nat = diff_world_state(before, u_py["seats"], prefer_native=True)
    d_py = diff_world_state(before, u_py["seats"], prefer_native=False)
    assert d_nat["backend"] == "blood_s0"
    assert d_nat["root_hash"] == d_py["root_hash"]
    assert d_nat["changed_seats"] == d_py["changed_seats"]
    assert d_nat["dirty_tile_count"] == d_py["dirty_tile_count"]

    # query + proof parity
    q_nat = query_seat_state(before, "seat-b", prefer_native=True)
    q_py = query_seat_state(before, "seat-b", prefer_native=False)
    assert q_nat["backend"] == "blood_s0"
    assert q_nat["root_hash"] == q_py["root_hash"]
    assert q_nat["seat_hash"] == q_py["seat_hash"]
    assert verify_merkle_proof(q_nat["seat_hash"], q_nat["proof"], q_nat["root_hash"]) is True

    # benchmark parity
    b_nat = benchmark_100_seats(seat_count=128, tiles_per_seat=8, queries=50, prefer_native=True)
    b_py = benchmark_100_seats(seat_count=128, tiles_per_seat=8, queries=50, prefer_native=False)
    assert b_nat["backend"] == "blood_s0"
    assert b_nat["root_hash"] == b_py["root_hash"]
    assert b_nat["queries"] == 50
    assert b_nat["query_iterations"] == 50

