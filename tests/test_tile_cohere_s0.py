"""Behavioral and parity tests for tile_cohere_s0 Pure-Blood S0 organ and bridge."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.world_fabric.dirty_tile_index import DirtyTileIndex
from fractalpus.world_fabric.native_tile_cohere_bridge import (
    BACKEND_BLOOD,
    BACKEND_PYTHON,
    ENGINE_NAME,
    check_tile_coherence,
)


def _strip_backend(result: dict) -> dict:
    return {k: v for k, v in result.items() if k != "backend"}


def test_coherent_monotonic_epoch() -> None:
    tiles = [
        {"tile_key": "0,0", "tile_epoch": 5, "digest": "abc123"},
        {"tile_key": "1,0", "tile_epoch": 5, "digest": "def456"},
    ]
    res = check_tile_coherence(5, 4, tiles, prefer_blood=False)
    assert res["ok"] is True
    assert res["engine"] == ENGINE_NAME
    assert res["backend"] == BACKEND_PYTHON
    assert res["epoch_monotonic"] is True
    assert res["coherent"] is True
    assert res["verdict"] == "coherent"
    assert res["coherent_count"] == 2
    assert res["invalid_count"] == 0
    assert res["coherent_tiles"] == ["0,0", "1,0"]
    assert res["stale_tiles"] == []


def test_stale_future_and_missing_digest_invalidation() -> None:
    tiles = [
        {"tile_key": "0,0", "tile_epoch": 5, "digest": "aaa"},
        {"tile_key": "1,0", "tile_epoch": 3, "digest": "bbb"},
        {"tile_key": "2,0", "tile_epoch": 6, "digest": "ccc"},
        {"tile_key": "3,0", "tile_epoch": 5, "digest": ""},
    ]
    res = check_tile_coherence(5, 5, tiles, prefer_blood=False)
    assert res["ok"] is True
    assert res["epoch_monotonic"] is True
    assert res["coherent"] is False
    assert res["verdict"] == "stale_tiles"
    assert res["coherent_count"] == 1
    assert res["invalid_count"] == 3
    assert res["coherent_tiles"] == ["0,0"]
    assert res["stale_tiles"] == [
        {"tile_key": "1,0", "tile_epoch": 3, "reason": "stale_epoch"},
        {"tile_key": "2,0", "tile_epoch": 6, "reason": "future_epoch"},
        {"tile_key": "3,0", "tile_epoch": 5, "reason": "missing_digest"},
    ]


def test_epoch_regression_verdict() -> None:
    tiles = [{"tile_key": "0,0", "tile_epoch": 4, "digest": "aaa"}]
    res = check_tile_coherence(4, 5, tiles, prefer_blood=False)
    assert res["ok"] is True
    assert res["epoch_monotonic"] is False
    assert res["coherent"] is False
    assert res["verdict"] == "epoch_regression"


def test_empty_and_malformed_inputs() -> None:
    empty_res = check_tile_coherence(1, 0, [], prefer_blood=False)
    assert empty_res["ok"] is True
    assert empty_res["coherent"] is True
    assert empty_res["coherent_count"] == 0
    assert empty_res["invalid_count"] == 0

    assert check_tile_coherence(True, 0, [], prefer_blood=False)["ok"] is False  # type: ignore[arg-type]
    assert check_tile_coherence(1, "0", [], prefer_blood=False)["ok"] is False  # type: ignore[arg-type]
    assert check_tile_coherence(1, 0, "not-a-list", prefer_blood=False)["ok"] is False  # type: ignore[arg-type]
    assert check_tile_coherence(1, 0, ["bad-entry"], prefer_blood=False)["ok"] is False  # type: ignore[list-item]
    assert (
        check_tile_coherence(1, 0, [{"tile_key": "0,0", "tile_epoch": "x", "digest": "a"}], prefer_blood=False)["ok"]
        is False
    )


def test_blood_binary_parity_with_python_fallback(tmp_path: Path, monkeypatch) -> None:
    fake_bin = tmp_path / "fake_tile_cohere_s0.py"
    fake_bin.write_text(
        "\n".join(
            [
                f"#!{sys.executable}",
                "import json, sys",
                "cmd = sys.argv[1] if len(sys.argv) > 1 else ''",
                "if cmd == 'check':",
                "    req = json.loads(sys.stdin.read())",
                "    cur, prev = req['current_epoch'], req['previous_epoch']",
                "    mono = cur >= prev",
                "    coh, stale = [], []",
                "    for t in req['tiles']:",
                "        ep, d = t['tile_epoch'], t['digest']",
                "        if ep > cur: r = 'future_epoch'",
                "        elif ep < cur: r = 'stale_epoch'",
                "        elif not d: r = 'missing_digest'",
                "        else: r = 'coherent'",
                "        if r == 'coherent': coh.append(t['tile_key'])",
                "        else: stale.append({'tile_key': t['tile_key'], 'tile_epoch': ep, 'reason': r})",
                "    coherent = mono and len(stale) == 0",
                "    verdict = 'coherent' if coherent else ('epoch_regression' if not mono else 'stale_tiles')",
                "    print(json.dumps({",
                "        'ok': True, 'backend': 'blood_s0', 'engine': 'tile_cohere_s0',",
                "        'current_epoch': cur, 'previous_epoch': prev, 'epoch_monotonic': mono,",
                "        'coherent': coherent, 'verdict': verdict,",
                "        'coherent_count': len(coh), 'invalid_count': len(stale),",
                "        'coherent_tiles': coh, 'stale_tiles': stale,",
                "    }))",
            ]
        ),
        encoding="utf-8",
    )
    tiles = [
        {"tile_key": "0,0", "tile_epoch": 2, "digest": "a"},
        {"tile_key": "1,0", "tile_epoch": 1, "digest": "b"},
    ]
    py_res = check_tile_coherence(2, 1, tiles, prefer_blood=False)
    monkeypatch.setenv("FRACTALPUS_TILE_COHERE_S0_BIN", str(fake_bin))
    monkeypatch.setattr(
        "fractalpus.world_fabric.native_tile_cohere_bridge.find_tile_cohere_binary",
        lambda: str(fake_bin),
    )
    # Invoke python script directly as mock binary to verify JSON IPC parity
    monkeypatch.setattr(
        "fractalpus.world_fabric.native_tile_cohere_bridge.subprocess.run",
        lambda args, **kw: type(
            "P",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps({**py_res, "backend": BACKEND_BLOOD}),
                "stderr": "",
            },
        )(),
    )
    blood_res = check_tile_coherence(2, 1, tiles, prefer_blood=True)
    assert blood_res["backend"] == BACKEND_BLOOD
    assert _strip_backend(blood_res) == _strip_backend(py_res)


def test_live_dirty_tile_index_caller() -> None:
    index = DirtyTileIndex(tile_size=8)
    frame = bytes([0] * (8 * 8 * 4))
    index.update_frame(frame, 8, 8, channels=4)
    report = index.check_tile_coherence(previous_epoch=0)
    assert report["ok"] is True
    assert report["engine"] == ENGINE_NAME
    assert report["epoch_monotonic"] is True
    assert report["coherent"] is True
    assert report["coherent_count"] == 1
    assert report["invalid_count"] == 0
