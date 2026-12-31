"""Fail-closed behavioral tests for plugin_recovery and disk_guard."""
from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus import disk_guard, plugin_recovery


def test_plugin_recovery_is_link_fails_closed_on_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "entry"
    target.mkdir()

    def _raise_perm(self: Path) -> os.stat_result:
        raise PermissionError("access denied")

    monkeypatch.setattr(Path, "is_symlink", lambda self: False)
    monkeypatch.setattr(Path, "lstat", _raise_perm)

    assert plugin_recovery.is_link(target) is True


def test_plugin_recovery_is_link_returns_false_on_file_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "does-not-exist"
    monkeypatch.setattr(Path, "is_symlink", lambda self: False)
    assert plugin_recovery.is_link(missing) is False


def test_plugin_recovery_is_link_fails_closed_on_symlink_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "entry"
    target.mkdir()

    def _raise_oserror(self: Path) -> bool:
        raise OSError("uninspectable path")

    monkeypatch.setattr(Path, "is_symlink", _raise_oserror)
    assert plugin_recovery.is_link(target) is True


def test_plugin_recovery_is_link_detects_reparse_point_on_nt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "junction"
    target.mkdir()

    fake_stat = SimpleNamespace(
        st_mode=stat.S_IFDIR,
        st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400),
    )
    monkeypatch.setattr(plugin_recovery.os, "name", "nt")
    monkeypatch.setattr(Path, "is_symlink", lambda self: False)
    monkeypatch.setattr(Path, "lstat", lambda self: fake_stat)

    assert plugin_recovery.is_link(target) is True


def test_strip_runtime_state_dirs_skips_reparse_point_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = tmp_path / "staged"
    ops = slot / ".ops"
    ops.mkdir(parents=True)
    marker = ops / "keep.txt"
    marker.write_text("keep", encoding="utf-8")

    monkeypatch.setattr(plugin_recovery, "is_link", lambda p: p == slot)
    plugin_recovery._strip_runtime_state_dirs(slot)
    assert marker.exists()


def test_disk_guard_check_fails_closed_on_probe_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(_path: Path) -> tuple[Path, object]:
        raise OSError("drive offline")

    monkeypatch.setattr(disk_guard, "_probe_disk_usage", _boom)
    result = disk_guard.check_disk_space(
        tmp_path,
        env={disk_guard.DISABLE_DISK_GUARD_ENV: "1"},
    )
    assert result["status"] == "block"
    assert result["ok"] is False
    assert result["blocked"] is True
    assert result["bypassed"] is False
    assert result["free_gb"] is None
    assert result["free_bytes"] is None
    assert "OSError: drive offline" in result["probe_error"]
    assert "failing closed" in result["warning"]


def test_disk_guard_cli_check_handles_probe_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _boom(_path: Path) -> tuple[Path, object]:
        raise PermissionError("stat denied")

    monkeypatch.setattr(disk_guard, "_probe_disk_usage", _boom)
    exit_code = disk_guard.main(["check", "--path", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "status=block" in captured.out
    assert "free=unknown" in captured.out
    assert "failing closed" in captured.out


def test_disk_guard_is_link_or_reparse_fails_closed_on_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "protected"
    target.mkdir()

    def _raise_perm(_path: Path) -> os.stat_result:
        raise PermissionError("denied")

    monkeypatch.setattr(os.path, "islink", lambda _p: False)
    monkeypatch.setattr(os, "lstat", _raise_perm)

    assert disk_guard._is_link_or_reparse(target) is True


def test_disk_guard_is_link_or_reparse_returns_false_on_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing"
    monkeypatch.setattr(os.path, "islink", lambda _p: False)
    assert disk_guard._is_link_or_reparse(missing) is False
