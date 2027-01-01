"""Parity and fail-closed tests for Pure-Blood S0 dirty-tile hash batch delta."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.world_fabric.native_dirty_hash_bridge import (
    BACKEND_PYTHON,
    ENGINE_NAME,
    _python_compute_batch_delta,
    compute_dirty_hash_batch_delta,
    find_dirty_hash_binary,
)


def _sample_items() -> list[dict[str, object]]:
    return [
        {
            "item_id": "mixed",
            "prev_epoch": 1,
            "curr_epoch": 2,
            "previous": [
                {"tile_id": "0:0", "x": 0, "y": 0, "digest": "same"},
                {"tile_id": "1:0", "x": 1, "y": 0, "digest": "old"},
                {"tile_id": "2:1", "x": 2, "y": 1, "digest": "gone"},
            ],
            "current": [
                {"tile_id": "0:0", "x": 0, "y": 0, "digest": "same"},
                {"tile_id": "1:0", "x": 1, "y": 0, "digest": "new"},
                {"tile_id": "3:0", "x": 3, "y": 0, "digest": "add"},
            ],
        },
        {
            "item_id": "identical",
            "prev_epoch": 2,
            "curr_epoch": 2,
            "previous": [{"tile_id": "0:0", "x": 0, "y": 0, "digest": "eq"}],
            "current": [{"tile_id": "0:0", "x": 0, "y": 0, "digest": "eq"}],
        },
        {
            "item_id": "invalid_epoch",
            "prev_epoch": -1,
            "curr_epoch": 1,
            "previous": [],
            "current": [],
        },
        {
            "item_id": "stale_epoch",
            "prev_epoch": 5,
            "curr_epoch": 4,
            "previous": [],
            "current": [],
        },
    ]


def test_empty_batch_delta() -> None:
    res = compute_dirty_hash_batch_delta([], binary_path=Path("nonexistent_dirty_hash_s0_bin"))
    assert res["ok"] is True
    assert res["engine"] == ENGINE_NAME
    assert res["backend"] == BACKEND_PYTHON
    assert res["read_only"] is True
    assert res["total_items"] == 0
    assert res["ok_count"] == 0
    assert res["error_count"] == 0
    assert res["total_changed_count"] == 0
    assert res["total_unchanged_count"] == 0
    assert res["dirty_ratio"] == 0.0
    assert res["results"] == []
    assert res["latency_ms"] >= 0.0


def test_mixed_batch_epochs_and_deterministic_ordering() -> None:
    items = _sample_items()
    res = compute_dirty_hash_batch_delta(items, binary_path=Path("nonexistent_dirty_hash_s0_bin"))
    assert res["ok"] is True
    assert res["total_items"] == 4
    assert res["ok_count"] == 2
    assert res["error_count"] == 2
    assert res["total_changed_count"] == 3
    assert res["total_unchanged_count"] == 2
    assert res["dirty_ratio"] == 3 / 5
    assert res["latency_ms"] >= 0.0

    mixed = res["results"][0]
    assert mixed["item_id"] == "mixed"
    assert mixed["ok"] is True
    dirty_order = [(d["y"], d["x"], d["tile_id"], d["change"]) for d in mixed["delta"]["dirty"]]
    assert dirty_order == [
        (0, 1, "1:0", "modified"),
        (0, 3, "3:0", "added"),
        (1, 2, "2:1", "removed"),
    ]

    same = res["results"][1]
    assert same["ok"] is True
    assert same["delta"]["changed_count"] == 0
    assert same["delta"]["unchanged_count"] == 1
    assert same["delta"]["dirty_ratio"] == 0.0

    invalid = res["results"][2]
    assert invalid["ok"] is False
    assert invalid["error"] == "INVALID_EPOCH"

    stale = res["results"][3]
    assert stale["ok"] is False
    assert stale["error"] == "STALE_EPOCH"


def test_fail_closed_on_parity_mismatch(tmp_path: Path) -> None:
    bad_payload = json.dumps(
        {
            "ok": True,
            "backend": "blood_s0",
            "engine": ENGINE_NAME,
            "total_items": 999,
            "ok_count": 999,
            "error_count": 0,
            "total_changed_count": 0,
            "total_unchanged_count": 0,
            "dirty_ratio": 0.0,
            "results": [],
        }
    )
    if sys.platform == "win32":
        script = tmp_path / "fake_dirty_hash.cmd"
        script.write_text(f"@echo off\r\necho {bad_payload}\r\n", encoding="utf-8")
    else:
        script = tmp_path / "fake_dirty_hash.sh"
        script.write_text(f"#!/bin/sh\nprintf '%s\\n' '{bad_payload}'\n", encoding="utf-8")
        script.chmod(0o755)

    items = _sample_items()
    res = compute_dirty_hash_batch_delta(items, binary_path=script, verify_parity=True)
    expected = _python_compute_batch_delta(items)
    assert res["ok"] is True
    assert res["backend"] == BACKEND_PYTHON
    assert res["parity_verified"] is False
    assert res["fallback_reason"] == "parity_mismatch"
    assert res["total_items"] == expected["total_items"]
    assert res["total_changed_count"] == expected["total_changed_count"]
    assert res["latency_ms"] >= 0.0


def test_live_native_binary_parity_when_present() -> None:
    binary = find_dirty_hash_binary()
    if binary is None:
        return
    items = _sample_items()
    res = compute_dirty_hash_batch_delta(items, binary_path=binary, verify_parity=True)
    assert res["ok"] is True
    assert res["parity_verified"] is True
    assert res["fallback_reason"] is None
    assert res["latency_ms"] >= 0.0
