"""Behavioral tests for Blood World-State Lock-Free Shared-Memory Ring Buffer."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

import pytest

from fractalpus.commands import world_ring_shm_cmd
from fractalpus.ghost_hands.blood_ring_shm_bridge import (
    CANON_LAW_1_ERROR,
    HEADER_SIZE,
    SLOT_STRIDE_BYTES,
    SharedMemoryTileRing,
    benchmark_ring_throughput,
    compute_shm_layout,
    discover_native_binary,
    fnv1a_64_hex,
    get_available_ram_bytes,
    hash_dirty_tile,
    verify_epoch_order,
)


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict]:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    world_ring_shm_cmd.register_parser(subparsers)
    args = parser.parse_args(argv)
    rc = int(args.func(args))
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out)


def test_ring_wrap_around_and_modulo_overwrite() -> None:
    """Lock-free ring wraps around cleanly and overwrites oldest slots modulo capacity."""
    with SharedMemoryTileRing(capacity=4) as ring:
        for i in range(7):
            ring.push(
                seat_id=f"seat-{i}",
                tile_x=i * 10,
                tile_y=i * 20,
                tile_w=64,
                tile_h=64,
                delta_digest=f"dig-{i}",
                payload_bytes=128 + i,
                epoch=i + 1,
            )
        hdr = ring.header()
        assert hdr["head_seq"] == 7
        assert hdr["tail_seq"] == 3
        assert hdr["epoch"] == 7
        slots = ring.read_all()
        assert [s["slot_index"] for s in slots] == [3, 4, 5, 6]
        assert [s["seat_id"] for s in slots] == ["seat-3", "seat-4", "seat-5", "seat-6"]
        # Slot 4 overwrote physical slot 0
        assert ring.read(0)["slot_index"] == 4


def test_monotonic_epoch_ordering_and_wrap_overwrite() -> None:
    """Monotonic epoch verification detects valid, stale/out-of-order, and wrap-overwrite."""
    valid = verify_epoch_order([1, 2, 2, 5, 9], prefer_native=False)
    assert valid["ok"] is True
    assert valid["monotonic"] is True
    assert valid["violations"] == []

    stale = verify_epoch_order([1, 3, 2, 4], prefer_native=False)
    assert stale["ok"] is False
    assert stale["monotonic"] is False
    assert len(stale["violations"]) == 1
    assert stale["violations"][0]["index"] == 2

    wrapped = verify_epoch_order([1, 2, 3, 4, 5, 6], capacity=4, prefer_native=False)
    assert wrapped["ok"] is True
    assert wrapped["wrapped"] is True
    assert wrapped["overwritten_count"] == 2
    assert wrapped["retained_count"] == 4


def test_dirty_tile_fnv1a_hashing_and_native_parity() -> None:
    """Dirty-tile bounding-box FNV-1a hash matches canonical formula and native binary when present."""
    expected = fnv1a_64_hex("seat-7|100|200|64|32|abc123")
    assert len(expected) == 16
    assert expected == expected.lower()

    py_res = hash_dirty_tile("seat-7", 100, 200, 64, 32, "abc123", prefer_native=False)
    assert py_res["ok"] is True
    assert py_res["dirty_hash"] == expected
    assert py_res["backend"] == "python_fallback"
    assert py_res["used_native"] is False

    if discover_native_binary() is not None:
        native_res = hash_dirty_tile("seat-7", 100, 200, 64, 32, "abc123", prefer_native=True)
        assert native_res["ok"] is True
        assert native_res["dirty_hash"] == expected


def test_mmap_ipc_round_trip_across_two_handles(tmp_path: Path) -> None:
    """Two separate SharedMemoryTileRing handles on the same backing file see writes immediately."""
    shm_file = tmp_path / "world_ring.shm"
    with (
        SharedMemoryTileRing(path=shm_file, capacity=8, create=True) as writer,
        SharedMemoryTileRing(path=shm_file, create=False) as reader,
    ):
            pushed = writer.push(
                seat_id="seat-ipc-01",
                tile_x=12,
                tile_y=34,
                tile_w=128,
                tile_h=96,
                delta_digest="deadbeef",
                payload_bytes=2048,
                epoch=42,
            )
            hdr = reader.header()
            assert hdr["head_seq"] == 1
            assert hdr["epoch"] == 42
            slots = reader.read_all()
            assert len(slots) == 1
            assert slots[0]["seat_id"] == "seat-ipc-01"
            assert slots[0]["dirty_hash"] == pushed["dirty_hash"]
            assert slots[0]["perception_only"] is True


def test_throughput_benchmark_200_plus_seats() -> None:
    """Throughput benchmark handles 200+ seats with sub-ms per-slot latency."""
    res = benchmark_ring_throughput(seat_count=256, prefer_native=False)
    assert res["ok"] is True
    assert res["seat_count"] == 256
    assert res["retained_slots"] == 256
    assert res["per_slot_us"] < 1000.0
    assert res["slots_per_sec"] > 1000.0


def test_dynamic_os_headroom_sizing_no_invented_caps() -> None:
    """Ring capacity scales dynamically with available OS RAM headroom."""
    live_ram = get_available_ram_bytes()
    assert live_ram > 0

    small = compute_shm_layout(available_ram_bytes=64 * 1024 * 1024, ram_budget_fraction_bps=50)
    large = compute_shm_layout(available_ram_bytes=8 * 1024 * 1024 * 1024, ram_budget_fraction_bps=50)
    assert large["capacity"] > small["capacity"]
    assert small["total_bytes"] == HEADER_SIZE + small["capacity"] * SLOT_STRIDE_BYTES
    assert large["total_bytes"] == HEADER_SIZE + large["capacity"] * SLOT_STRIDE_BYTES


def test_canon_law_1_rejects_non_perception_writes() -> None:
    """Canon Law 1 rejects perception_only=False and action/input/mutation events."""
    with SharedMemoryTileRing(capacity=8) as ring:
        with pytest.raises(ValueError, match=CANON_LAW_1_ERROR):
            ring.push(
                seat_id="seat-bad",
                tile_x=0,
                tile_y=0,
                tile_w=32,
                tile_h=32,
                perception_only=False,
            )
        with pytest.raises(ValueError, match=CANON_LAW_1_ERROR):
            ring.push(
                seat_id="seat-bad",
                tile_x=0,
                tile_y=0,
                tile_w=32,
                tile_h=32,
                event_kind="mutation",
            )
        assert ring.header()["head_seq"] == 0


def test_cli_live_entrypoint_round_trip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Live cellular CLI ``world-ring-shm`` executes layout, hash-tile, push, read, verify-epoch, bench."""
    rc, layout = _run_cli(["world-ring-shm", "layout", "--json"], capsys)
    assert rc == 0
    assert layout["ok"] is True
    assert layout["header_bytes"] == 64
    assert layout["slot_stride_bytes"] == 128

    rc, hashed = _run_cli(
        [
            "world-ring-shm",
            "hash-tile",
            "--seat-id",
            "seat-cli",
            "--tile-x",
            "5",
            "--tile-y",
            "6",
            "--tile-w",
            "32",
            "--tile-h",
            "32",
            "--delta-digest",
            "ff00",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert hashed["dirty_hash"] == fnv1a_64_hex("seat-cli|5|6|32|32|ff00")

    shm_file = tmp_path / "cli_ring.shm"
    rc, pushed = _run_cli(
        [
            "world-ring-shm",
            "push",
            "--shm-file",
            str(shm_file),
            "--seat-id",
            "seat-cli",
            "--tile-x",
            "5",
            "--tile-y",
            "6",
            "--tile-w",
            "32",
            "--tile-h",
            "32",
            "--delta-digest",
            "ff00",
            "--capacity",
            "16",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert pushed["ok"] is True

    # Canon Law 1 rejection via CLI
    rc, rejected = _run_cli(
        [
            "world-ring-shm",
            "push",
            "--shm-file",
            str(shm_file),
            "--seat-id",
            "seat-cli",
            "--mutation",
            "--json",
        ],
        capsys,
    )
    assert rc == 1
    assert rejected["ok"] is False
    assert rejected["error"] == CANON_LAW_1_ERROR

    rc, read_out = _run_cli(
        ["world-ring-shm", "read", "--shm-file", str(shm_file), "--json"],
        capsys,
    )
    assert rc == 0
    assert len(read_out["slots"]) == 1
    assert read_out["slots"][0]["seat_id"] == "seat-cli"

    rc, verified = _run_cli(
        ["world-ring-shm", "verify-epoch", "--epochs", "1,2,3,4", "--json"],
        capsys,
    )
    assert rc == 0
    assert verified["monotonic"] is True

    rc, bench = _run_cli(
        ["world-ring-shm", "bench", "--seats", "200", "--json"],
        capsys,
    )
    assert rc == 0
    assert bench["seat_count"] == 200


def test_wheel_safe_imports_no_scripts_dependency() -> None:
    """Bridge and CLI command use only wheel-safe fractalpus.* / stdlib imports (zero scripts.*)."""
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "fractalpus" / "ghost_hands" / "blood_ring_shm_bridge.py",
        repo_root / "fractalpus" / "commands" / "world_ring_shm_cmd.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("scripts"), f"Forbidden scripts import in {path}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("scripts"), f"Forbidden scripts import in {path}"
