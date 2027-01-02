"""Focused tests for RSI-3B (#9669): temp-dir GC reclaim, spill selection, and disk-floor retry."""

from __future__ import annotations

import json
import os
import time
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from fractalpus.bus.launch_cells.disk_floor_gate import (
    enforce_disk_floor_gate,
    resolve_high_headroom_temp_dir,
)
from fractalpus.bus.worktree_pool import resolve_temp_spill_dir
from fractalpus.scale_ops.worktree_disk_floor_gc import reclaim_stale_temp_dirs

_Usage = namedtuple("_Usage", ["total", "used", "free"])
_GIB = 1024**3


def _make_dir_with_file(parent: Path, name: str, payload: bytes, age_hours: float, now_ts: float) -> Path:
    d = parent / name
    d.mkdir(parents=True, exist_ok=True)
    f = d / "scratch.bin"
    f.write_bytes(payload)
    mtime = now_ts - age_hours * 3600.0
    os.utime(f, (mtime, mtime))
    os.utime(d, (mtime, mtime))
    return d


def test_reclaim_stale_temp_dirs_removes_stale_and_preserves_fresh_and_unrelated(tmp_path: Path) -> None:
    now_ts = time.time()
    stale_fp = _make_dir_with_file(tmp_path, "fractalpus-old-1", b"a" * 1024, 3.0, now_ts)
    stale_pt = _make_dir_with_file(tmp_path, "pytest-of-user-old", b"b" * 2048, 2.5, now_ts)
    fresh_fp = _make_dir_with_file(tmp_path, "fractalpus-fresh", b"c" * 512, 0.5, now_ts)
    unrelated = _make_dir_with_file(tmp_path, "my-personal-notes", b"d" * 512, 10.0, now_ts)

    result = reclaim_stale_temp_dirs(tmp_path, min_age_hours=2.0, now_ts=now_ts)

    assert result["reclaimed_count"] == 2
    assert result["reclaimed_bytes"] == 3072
    assert not stale_fp.exists()
    assert not stale_pt.exists()
    assert fresh_fp.exists()
    assert unrelated.exists()


def test_resolve_high_headroom_temp_dir_env_and_config_and_pool(tmp_path: Path) -> None:
    env_spill = tmp_path / "env-spill"
    info_env = resolve_high_headroom_temp_dir(
        tmp_path,
        env={"FRACTALPUS_TEMP_DIR": str(env_spill)},
        disk_usage_fn=lambda _p: _Usage(100 * _GIB, 20 * _GIB, 80 * _GIB),
    )
    assert info_env["spill_used"] is True
    assert info_env["spill_target"] == str(env_spill)
    assert info_env["source"] == "env:FRACTALPUS_TEMP_DIR"

    cfg_dir = tmp_path / ".ops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_spill = tmp_path / "cfg-spill"
    (cfg_dir / "fractalpus.json").write_text(
        json.dumps({"temp_spill_dir": str(cfg_spill)}),
        encoding="utf-8",
    )
    info_cfg = resolve_high_headroom_temp_dir(
        tmp_path,
        env={},
        disk_usage_fn=lambda _p: _Usage(100 * _GIB, 20 * _GIB, 80 * _GIB),
    )
    assert info_cfg["spill_used"] is True
    assert info_cfg["spill_target"] == str(cfg_spill)
    assert info_cfg["source"].startswith("config:")

    pool_spill = resolve_temp_spill_dir(
        tmp_path,
        env={},
        pool_plan={"selected_writable_base": str(tmp_path / "high-vol")},
    )
    assert pool_spill == (tmp_path / "high-vol" / "tmp").resolve()


def test_disk_floor_gate_retries_after_gc_and_passes_when_restored(tmp_path: Path) -> None:
    now_ts = time.time()
    stale = _make_dir_with_file(tmp_path, "fractalpus-stale-gate", b"x" * 4096, 4.0, now_ts)
    calls = {"n": 0}

    def fake_usage(_path: str | Path) -> _Usage:
        calls["n"] += 1
        # First sample (before GC) is below the 15 GB floor; after GC it recovers.
        if stale.exists():
            return _Usage(100 * _GIB, 90 * _GIB, 10 * _GIB)
        return _Usage(100 * _GIB, 70 * _GIB, 30 * _GIB)

    with patch.dict(os.environ, {"FRACTALPUS_TEMP_DIR": str(tmp_path)}, clear=False):
        ok, report = enforce_disk_floor_gate(
            repo_root=tmp_path,
            temp_dir=tmp_path,
            floor_gb=15.0,
            disk_usage_fn=fake_usage,
        )

    assert ok is True
    assert report["status"] == "ok"
    assert report["gc_retried"] is True
    assert report["reclaimed_count"] == 1
    assert report["reclaimed_bytes"] == 4096
    assert not stale.exists()


def test_disk_floor_gate_blocks_with_reclaim_stats_when_still_low(tmp_path: Path) -> None:
    now_ts = time.time()
    _make_dir_with_file(tmp_path, "pytest-stale-low", b"y" * 1024, 5.0, now_ts)

    ok, report = enforce_disk_floor_gate(
        repo_root=tmp_path,
        temp_dir=tmp_path,
        floor_gb=15.0,
        disk_usage_fn=lambda _p: _Usage(100 * _GIB, 95 * _GIB, 5 * _GIB),
    )

    assert ok is False
    assert report["status"] == "block"
    assert report["gc_retried"] is True
    assert report["reclaimed_count"] == 1
    assert report["reclaimed_bytes"] == 1024
