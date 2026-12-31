"""Behavioral and parity tests for Pure-Blood S0 dirty_hash_s0 and its Python bridge."""

from __future__ import annotations

from pathlib import Path

from fractalpus.world_fabric.dirty_tile_index import DirtyTileIndex
from fractalpus.world_fabric.native_dirty_hash_bridge import (
    BACKEND_PYTHON,
    ENGINE_NAME,
    compute_dirty_hash_delta,
    find_dirty_hash_binary,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_dirty_hash_crate_registered_in_workspace_and_cli() -> None:
    workspace = (REPO_ROOT / "fractalpus-native" / "workspace.blood").read_text(encoding="utf-8")
    cli_pkg = (REPO_ROOT / "fractalpus-native" / "cli" / "package.blood").read_text(encoding="utf-8")
    crate_main = REPO_ROOT / "fractalpus-native" / "dirty_hash_s0" / "src" / "main.blood"
    crate_pkg = REPO_ROOT / "fractalpus-native" / "dirty_hash_s0" / "package.blood"

    assert crate_pkg.is_file()
    assert crate_main.is_file()
    assert '"dirty_hash_s0"' in workspace
    assert 'name: "dirty_hash_s0"' in cli_pkg
    assert "test_cli_live_entrypoint" in crate_main.read_text(encoding="utf-8")


def test_compute_delta_empty_frames() -> None:
    resp = compute_dirty_hash_delta([], [], binary_path=Path("/nonexistent/dirty_hash_s0"))
    assert resp["ok"] is True
    assert resp["engine"] == ENGINE_NAME
    assert resp["backend"] == BACKEND_PYTHON
    assert resp["total_prev"] == 0
    assert resp["total_curr"] == 0
    assert resp["changed_count"] == 0
    assert resp["unchanged_count"] == 0
    assert resp["dirty_ratio"] == 0.0
    assert resp["dirty"] == []


def test_compute_delta_identical_tiles() -> None:
    tiles = [
        {"tile_id": "0:0", "x": 0, "y": 0, "digest": "aaa"},
        {"tile_id": "1:0", "x": 1, "y": 0, "digest": "bbb"},
    ]
    resp = compute_dirty_hash_delta(tiles, tiles, binary_path=Path("/nonexistent/dirty_hash_s0"))
    assert resp["ok"] is True
    assert resp["unchanged_count"] == 2
    assert resp["changed_count"] == 0
    assert resp["dirty_ratio"] == 0.0
    assert resp["dirty"] == []


def test_compute_delta_added_modified_removed() -> None:
    prev = [
        {"tile_id": "0:0", "x": 0, "y": 0, "digest": "aaa"},
        {"tile_id": "1:0", "x": 1, "y": 0, "digest": "bbb"},
        {"tile_id": "2:0", "x": 2, "y": 0, "digest": "ccc"},
    ]
    curr = [
        {"tile_id": "0:0", "x": 0, "y": 0, "digest": "aaa"},
        {"tile_id": "1:0", "x": 1, "y": 0, "digest": "ddd"},
        {"tile_id": "3:0", "x": 3, "y": 0, "digest": "eee"},
    ]
    resp = compute_dirty_hash_delta(prev, curr, binary_path=Path("/nonexistent/dirty_hash_s0"))
    assert resp["ok"] is True
    assert resp["total_prev"] == 3
    assert resp["total_curr"] == 3
    assert resp["unchanged_count"] == 1
    assert resp["changed_count"] == 3
    assert abs(resp["dirty_ratio"] - 0.75) < 1e-9

    by_id = {entry["tile_id"]: entry for entry in resp["dirty"]}
    assert by_id["1:0"]["change"] == "modified"
    assert by_id["1:0"]["prev_digest"] == "bbb"
    assert by_id["1:0"]["curr_digest"] == "ddd"
    assert by_id["3:0"]["change"] == "added"
    assert by_id["3:0"]["prev_digest"] == ""
    assert by_id["2:0"]["change"] == "removed"
    assert by_id["2:0"]["curr_digest"] == ""


def test_find_dirty_hash_binary_env_override(tmp_path: Path, monkeypatch) -> None:
    fake_bin = tmp_path / "dirty_hash_s0.exe"
    fake_bin.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_DIRTY_HASH_S0_BIN", str(fake_bin))
    assert find_dirty_hash_binary() == fake_bin


def test_dirty_tile_index_diff_tile_digests_live_caller() -> None:
    index = DirtyTileIndex()
    prev = [{"tile_id": "0:0", "x": 0, "y": 0, "digest": "aaa"}]
    curr = [
        {"tile_id": "0:0", "x": 0, "y": 0, "digest": "bbb"},
        {"tile_id": "1:0", "x": 1, "y": 0, "digest": "ccc"},
    ]
    resp = index.diff_tile_digests(prev, curr)
    assert resp["ok"] is True
    assert resp["engine"] == ENGINE_NAME
    assert resp["changed_count"] == 2
    assert resp["unchanged_count"] == 0
