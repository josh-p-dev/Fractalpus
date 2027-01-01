"""Behavioral tests for DR-1 #8594 operational bloat TTL garbage collector."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from fractalpus.commands.cli_cells import ops_gc_cmd_cell
from fractalpus.scale_ops.ops_bloat_gc import (
    SECONDS_PER_DAY,
    BloatGcConfig,
    run_ops_bloat_gc,
)


def _write_with_age(path: Path, data: bytes, age_seconds: float, now: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    mtime = now - age_seconds
    os.utime(path, (mtime, mtime))
    return path


def test_reclaims_expired_across_all_categories(tmp_path: Path) -> None:
    now = time.time()
    ops = tmp_path / ".ops"

    old_podcast = _write_with_age(ops / "podcasts" / "ep1.mp3", b"a" * 120, 10 * SECONDS_PER_DAY, now)
    old_spool = _write_with_age(ops / "tool_spools" / "s1.log", b"b" * 80, 5 * SECONDS_PER_DAY, now)
    old_stale = _write_with_age(ops / "native" / "tool.stale.123", b"c" * 200, 2 * SECONDS_PER_DAY, now)
    _write_with_age(ops / "cache" / "shared.bin", b"same-content", 1 * SECONDS_PER_DAY, now)
    dup_cache = _write_with_age(ops / ".cache" / "shared.bin", b"same-content", 1 * SECONDS_PER_DAY, now)

    receipt = run_ops_bloat_gc(ops, config=BloatGcConfig(now=now), dry_run=False)

    assert receipt.ok is True
    assert receipt.dry_run is False
    assert receipt.reclaimed_count == 4
    assert receipt.bytes_reclaimed == 120 + 80 + 200 + len(b"same-content")
    assert not old_podcast.exists()
    assert not old_spool.exists()
    assert not old_stale.exists()
    assert not dup_cache.exists()
    assert (ops / "cache" / "shared.bin").exists()


def test_preserves_fresh_files(tmp_path: Path) -> None:
    now = time.time()
    ops = tmp_path / ".ops"

    fresh_podcast = _write_with_age(ops / "podcasts" / "new.mp3", b"audio", 60, now)
    fresh_spool = _write_with_age(ops / "tool_spools" / "new.log", b"log", 60, now)
    fresh_stale = _write_with_age(ops / "native" / "app.stale.1", b"bin", 60, now)
    fresh_cache = _write_with_age(ops / "cache" / "item.bin", b"val", 60, now)

    receipt = run_ops_bloat_gc(ops, config=BloatGcConfig(now=now), dry_run=False)

    assert receipt.ok is True
    assert receipt.reclaimed_count == 0
    assert receipt.bytes_reclaimed == 0
    assert fresh_podcast.exists()
    assert fresh_spool.exists()
    assert fresh_stale.exists()
    assert fresh_cache.exists()


def test_never_deletes_protected_files(tmp_path: Path) -> None:
    now = time.time()
    ancient = 365 * SECONDS_PER_DAY
    ops = tmp_path / ".ops"

    mission = _write_with_age(ops / "podcasts" / "MISSION.json", b"{}", ancient, now)
    current = _write_with_age(ops / "tool_spools" / "CURRENT.md", b"# cur", ancient, now)
    cfg = _write_with_age(ops / "cache" / "fractalpus.json", b"{}", ancient, now)
    lock_file = _write_with_age(ops / "tool_spools" / "active.lock", b"1", ancient, now)
    shift_card = _write_with_age(ops / "shifts" / "shift-1.json", b"{}", ancient, now)

    receipt = run_ops_bloat_gc(ops, config=BloatGcConfig(now=now), dry_run=False)

    assert receipt.ok is True
    assert receipt.reclaimed_count == 0
    for p in (mission, current, cfg, lock_file, shift_card):
        assert p.exists()


def test_dry_run_reports_without_deleting(tmp_path: Path) -> None:
    now = time.time()
    ops = tmp_path / ".ops"
    old_podcast = _write_with_age(ops / "podcasts" / "ep.mp3", b"x" * 50, 10 * SECONDS_PER_DAY, now)

    receipt = run_ops_bloat_gc(ops, config=BloatGcConfig(now=now))

    assert receipt.dry_run is True
    assert receipt.reclaimed_count == 1
    assert receipt.bytes_reclaimed == 50
    assert len(receipt.candidates) == 1
    assert receipt.deleted == []
    assert old_podcast.exists()


def test_atomic_receipt_written(tmp_path: Path) -> None:
    now = time.time()
    ops = tmp_path / ".ops"
    receipt_path = tmp_path / "receipts" / "ops_gc.json"
    _write_with_age(ops / "podcasts" / "old.mp3", b"data", 10 * SECONDS_PER_DAY, now)

    run_ops_bloat_gc(ops, config=BloatGcConfig(now=now), dry_run=True, receipt_path=receipt_path)

    assert receipt_path.is_file()
    payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    for key in (
        "ok",
        "dry_run",
        "ops_dir",
        "timestamp",
        "scanned_count",
        "reclaimed_count",
        "bytes_reclaimed",
        "skipped_count",
        "categories",
        "deleted",
        "candidates",
        "skipped",
        "receipt_path",
    ):
        assert key in payload


def test_graceful_permission_error_handling(tmp_path: Path, monkeypatch) -> None:
    now = time.time()
    ops = tmp_path / ".ops"
    locked = _write_with_age(ops / "native" / "busy.stale.1", b"1234", 5 * SECONDS_PER_DAY, now)
    removable = _write_with_age(ops / "podcasts" / "old.mp3", b"5678", 10 * SECONDS_PER_DAY, now)

    real_unlink = Path.unlink

    def fake_unlink(self: Path, *args, **kwargs) -> None:
        if self == locked:
            raise PermissionError(5, "Access is denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fake_unlink)

    receipt = run_ops_bloat_gc(ops, config=BloatGcConfig(now=now), dry_run=False)

    assert receipt.ok is True
    assert receipt.skipped_count == 1
    assert receipt.reclaimed_count == 1
    assert locked.exists()
    assert not removable.exists()


def test_cli_cell_register_and_passthrough(tmp_path: Path, capsys) -> None:
    now = time.time()
    ops = tmp_path / ".ops"
    old_file = _write_with_age(ops / "podcasts" / "old.mp3", b"abcd", 10 * SECONDS_PER_DAY, now)
    receipt_path = tmp_path / "cli_receipt.json"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    registered = ops_gc_cmd_cell.register_parser(sub)
    assert "ops-gc" in registered

    rc_dry = ops_gc_cmd_cell.passthrough_dispatch(
        ["ops-gc", "--ops-dir", str(ops), "--dry-run", "--json"]
    )
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert dry_out["reclaimed_count"] == 1
    assert old_file.exists()

    rc_apply = ops_gc_cmd_cell.passthrough_dispatch(
        [
            "ops-gc",
            "--ops-dir",
            str(ops),
            "--apply",
            "--receipt-path",
            str(receipt_path),
            "--json",
        ]
    )
    assert rc_apply == 0
    apply_out = json.loads(capsys.readouterr().out)
    assert apply_out["dry_run"] is False
    assert apply_out["reclaimed_count"] == 1
    assert not old_file.exists()
    assert receipt_path.is_file()
