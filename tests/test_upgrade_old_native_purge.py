"""Tests for stale ``.old.*`` native binary purging and install footprint/speed gates."""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest.mock import patch

from fractalpus.native_cutover.installer import (
    mirror_installed_native_binary,
    purge_stale_old_native_files,
)
from fractalpus.native_cutover.manifest import UNIFIED_BINARY_TARGET
from fractalpus.upgrade_cells.shadow_eviction import purge_stale_old_artifacts


def _write_bytes(path: Path, data: bytes) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return len(data)


def test_purge_removes_stale_old_native_files_with_exact_counts(tmp_path: Path) -> None:
    expected_bytes = 0
    f1 = tmp_path / "fractalpus-native.exe.old.1234.abcd1234"
    f2 = tmp_path / "fractalpus-nativew.exe.old.5678.deadbeef"
    f3 = tmp_path / "fractalpus-hooks.exe.old.99.cafe"
    expected_bytes += _write_bytes(f1, b"a" * 1024)
    expected_bytes += _write_bytes(f2, b"b" * 2048)
    expected_bytes += _write_bytes(f3, b"c" * 512)

    active = tmp_path / "fractalpus-native.exe"
    active_w = tmp_path / "fractalpus-nativew.exe"
    manifest = tmp_path / "native-manifest.json"
    checksums = tmp_path / "SHA256SUMS.txt"
    notes = tmp_path / "notes.old.txt"
    other = tmp_path / "other.old.1234.abcd1234"
    for keep in (active, active_w, manifest, checksums, notes, other):
        _write_bytes(keep, b"keep-me")

    res = purge_stale_old_native_files(tmp_path)

    assert res["ok"] is True
    assert res["dry_run"] is False
    assert res["removed_count"] == 3
    assert res["bytes_reclaimed"] == expected_bytes
    assert res["skipped_locked"] == []
    assert res["failed"] == []
    assert res["elapsed_ms"] >= 0.0
    assert len(res["candidates"]) == 3
    assert len(res["removed"]) == 3
    for stale in (f1, f2, f3):
        assert not stale.exists()
    for keep in (active, active_w, manifest, checksums, notes, other):
        assert keep.exists()


def test_purge_respects_max_age_s(tmp_path: Path) -> None:
    old_file = tmp_path / "fractalpus-native.exe.old.100.aaaa"
    fresh_file = tmp_path / "fractalpus-native.exe.old.200.bbbb"
    old_size = _write_bytes(old_file, b"x" * 256)
    _write_bytes(fresh_file, b"y" * 256)

    old_mtime = time.time() - 3600.0
    os.utime(old_file, (old_mtime, old_mtime))

    res = purge_stale_old_native_files(tmp_path, max_age_s=60.0)

    assert res["ok"] is True
    assert res["removed_count"] == 1
    assert res["bytes_reclaimed"] == old_size
    assert not old_file.exists()
    assert fresh_file.exists()


def test_purge_dry_run_does_not_delete(tmp_path: Path) -> None:
    f1 = tmp_path / "fractalpus-native.exe.old.42.abcd1234"
    f2 = tmp_path / "fractalpus-nativew.exe.old.43.beef5678"
    expected_bytes = _write_bytes(f1, b"1" * 128) + _write_bytes(f2, b"2" * 64)

    res = purge_stale_old_native_files(tmp_path, dry_run=True)

    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["removed"] == []
    assert res["removed_count"] == 0
    assert res["bytes_reclaimed"] == expected_bytes
    assert len(res["candidates"]) == 2
    assert f1.exists()
    assert f2.exists()


def test_purge_records_locked_files_without_crashing(tmp_path: Path) -> None:
    locked = tmp_path / "fractalpus-native.exe.old.1111.aaaa1111"
    removable = tmp_path / "fractalpus-nativew.exe.old.2222.bbbb2222"
    _write_bytes(locked, b"locked-binary")
    removable_bytes = _write_bytes(removable, b"removable-binary")

    orig_unlink = Path.unlink

    def _fake_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == locked.name:
            exc = PermissionError(13, "The process cannot access the file")
            exc.winerror = 32  # type: ignore[attr-defined]
            raise exc
        orig_unlink(self, missing_ok=missing_ok)

    with patch.object(Path, "unlink", _fake_unlink):
        res = purge_stale_old_native_files(tmp_path)

    assert res["ok"] is True
    assert str(locked) in res["skipped_locked"]
    assert res["removed_count"] == 1
    assert res["bytes_reclaimed"] == removable_bytes
    assert res["failed"] == []
    assert locked.exists()
    assert not removable.exists()


def test_shadow_eviction_purge_stale_old_artifacts_delegates(tmp_path: Path) -> None:
    stale = tmp_path / "fractalpus-native.exe.old.777.0123abcd"
    expected_bytes = _write_bytes(stale, b"z" * 300)

    res = purge_stale_old_artifacts(tmp_path)

    assert res["ok"] is True
    assert res["removed_count"] == 1
    assert res["bytes_reclaimed"] == expected_bytes
    assert not stale.exists()


def test_mirror_installed_native_binary_purges_slots_and_preserves_receipt(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    src_bin = src_dir / "fractalpus-native.exe"
    _write_bytes(src_bin, b"native-binary-payload")

    slot1 = tmp_path / "slot1"
    slot2 = tmp_path / "slot2"
    stale_bytes = 0
    for idx, slot in enumerate((slot1, slot2), start=1):
        stale_bytes += _write_bytes(
            slot / f"fractalpus-native.exe.old.{idx}00.abcd{idx}000",
            b"s" * 4096,
        )
        stale_bytes += _write_bytes(
            slot / f"fractalpus-nativew.exe.old.{idx}01.beef{idx}000",
            b"w" * 2048,
        )

    t0 = time.perf_counter()
    receipt = mirror_installed_native_binary(
        src_bin,
        target=UNIFIED_BINARY_TARGET,
        platform_name="windows-x86_64",
        slots=[slot1, slot2],
        primary_dir=slot1,
        include_ambient=False,
    )
    elapsed_s = time.perf_counter() - t0

    for key in (
        "ok",
        "primary_ok",
        "mirrored_slots",
        "unwritable_slots",
        "slot_results",
        "sha256",
        "asset_name",
        "installed_name",
        "old_purge_summary",
    ):
        assert key in receipt

    assert receipt["ok"] is True
    assert receipt["primary_ok"] is True
    assert len(receipt["mirrored_slots"]) == 2
    assert receipt["unwritable_slots"] == []
    assert receipt["old_purge_summary"]["removed_count"] == 4
    assert receipt["old_purge_summary"]["bytes_reclaimed"] == stale_bytes
    assert receipt["old_purge_summary"]["skipped_locked_count"] == 0
    assert elapsed_s < 5.0

    for slot in (slot1, slot2):
        leftovers = list(slot.glob("*.old.*"))
        assert leftovers == []
