"""Regression tests for P30-1 RSI fixes: upgrade polish, sniper guard, and doctor ledger_files."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from fractalpus.commands.upgrade_cmd import _sync_native_sha256sums_targets
from fractalpus.smartscripts import __main__ as smartscripts_cli
from fractalpus.upgrade_cells.local_main_sync import (
    replace_binary_with_rename_aside,
    sync_windows_native_sha256sums,
)
from fractalpus.upgrade_cells.shadow_eviction import plugin_backups_dir


def test_replace_binary_with_rename_aside_on_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "fractalpus-native.exe"
    target.write_bytes(b"old-binary")
    src = tmp_path / "new-fractalpus-native.exe"
    src.write_bytes(b"new-binary")

    stale = tmp_path / "fractalpus-native.exe.old.999999"
    stale.write_bytes(b"stale-binary")

    real_replace = os.replace
    calls: list[tuple[str, str]] = []
    raised_once = False

    def fake_replace(s: str | os.PathLike[str], d: str | os.PathLike[str]) -> None:
        nonlocal raised_once
        s_str, d_str = str(s), str(d)
        calls.append((s_str, d_str))
        # Fail only the first direct overwrite of the destination file.
        if d_str == str(target) and not raised_once:
            raised_once = True
            raise PermissionError(5, "Access is denied")
        real_replace(s, d)

    monkeypatch.setattr(os, "replace", fake_replace)

    replace_binary_with_rename_aside(src, target, make_executable=False)

    assert target.read_bytes() == b"new-binary"
    assert not stale.exists()
    assert any(d.endswith(f".old.{os.getpid()}") for _, d in calls)


def test_plugin_backups_dir_is_outside_plugins_dir(tmp_path: Path) -> None:
    plugins_dir = tmp_path / ".gemini" / "config" / "plugins"
    backups_dir = plugin_backups_dir(plugins_dir)

    assert backups_dir.name == "backups"
    assert ".fractalpus-plugin-state" in backups_dir.parts
    assert plugins_dir not in backups_dir.parents
    assert backups_dir != plugins_dir


def test_sync_windows_native_sha256sums_updates_both_aliases(tmp_path: Path) -> None:
    sums_path = tmp_path / "SHA256SUMS.txt"
    digest = hashlib.sha256(b"payload").hexdigest()
    sums_path.write_text("deadbeef  other-artifact.tar.gz\n", encoding="utf-8")

    sync_windows_native_sha256sums(sums_path, digest)
    content = sums_path.read_text(encoding="utf-8")

    assert f"{digest}  fractalpus-native.exe" in content
    assert f"{digest}  fractalpus-native-windows-x86_64.exe" in content
    assert "deadbeef  other-artifact.tar.gz" in content


def test_sync_native_sha256sums_targets_refreshes_local_bin(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    binary_path = bin_dir / "fractalpus-native.exe"
    binary_path.write_bytes(b"windows-native-binary")
    digest = hashlib.sha256(b"windows-native-binary").hexdigest()

    home_dir = tmp_path / "home"
    local_bin = home_dir / ".local" / "bin"
    local_bin.mkdir(parents=True)
    sums_path = local_bin / "SHA256SUMS.txt"
    sums_path.write_text("", encoding="utf-8")

    _sync_native_sha256sums_targets(binary_path, repo_root=tmp_path, home_dir=home_dir)

    content = sums_path.read_text(encoding="utf-8")
    assert f"{digest}  fractalpus-native.exe" in content
    assert f"{digest}  fractalpus-native-windows-x86_64.exe" in content


def test_sniper_guard_recognizes_sniper_tag() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    guards_path = repo_root / "fractalpus-native" / "hooks" / "guards_extended.blood"
    tests_path = repo_root / "fractalpus-native" / "hooks" / "guards_extended_tests.blood"

    assert guards_path.is_file()
    assert tests_path.is_file()

    guards_src = guards_path.read_text(encoding="utf-8")
    assert "fn ge_sniper_flag" in guards_src
    assert '"tags"' in guards_src
    assert '"sniper"' in guards_src

    tests_src = tests_path.read_text(encoding="utf-8")
    assert r'\"tags\":[\"l2\",\"sniper\"]' in tests_src

    blood_bin = shutil.which("blood")
    if blood_bin is not None:
        proc = subprocess.run(
            [blood_bin, "test", str(tests_path)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr


def test_smartscripts_doctor_reports_live_ledger_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    for name in (
        "exec_receipts.jsonl",
        "receipts.jsonl",
        "trajectories.wal.jsonl",
        "custom_ledger.jsonl",
        "unrelated.txt",
    ):
        (store_dir / name).write_text("{}\n", encoding="utf-8")

    rc = smartscripts_cli.main(["doctor", "--store-dir", str(store_dir), "--json"])
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    ledger_files = payload["ledger_files"]

    assert ledger_files == sorted(set(ledger_files))
    for expected in (
        "custom_ledger.jsonl",
        "exec_receipts.jsonl",
        "receipts.jsonl",
        "trajectories.wal.jsonl",
    ):
        assert expected in ledger_files
    assert "unrelated.txt" not in ledger_files
