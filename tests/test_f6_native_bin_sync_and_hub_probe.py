"""Behavioral tests for F6-1 (#7143): user-config native bin sync and hub probe timeout."""

from __future__ import annotations

import inspect
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.autopilot import native_hub_bridge
from fractalpus.commands.cli_cells import _upgrade_github_helpers, upgrade_github_cell


def _exe_name() -> str:
    return "fractalpus-nativew.exe" if os.name == "nt" else "fractalpus-native"


def test_normalize_release_version() -> None:
    assert _upgrade_github_helpers.normalize_release_version("v5.21.34") == "5.21.34"
    assert _upgrade_github_helpers.normalize_release_version("5.21.34") == "5.21.34"
    assert _upgrade_github_helpers.normalize_release_version("main") == ""
    assert _upgrade_github_helpers.normalize_release_version("") == ""


def test_resolve_native_install_slots_includes_user_config_bin(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    slots = upgrade_github_cell._resolve_native_install_slots(home_dir=fake_home)
    expected = fake_home / ".config" / "fractalpus" / "bin"
    assert any(os.path.normcase(str(s)) == os.path.normcase(str(expected)) for s in slots)


def test_write_native_cutover_active_pointer(tmp_path: Path) -> None:
    bin_root = tmp_path / "bin"
    ok, pointer_str = upgrade_github_cell._write_native_cutover_active_pointer(
        bin_root,
        "v5.21.34",
        installed_paths=[str(bin_root / "5.21.34" / _exe_name())],
    )
    assert ok is True
    pointer_path = Path(pointer_str)
    assert pointer_path.is_file()
    data = json.loads(pointer_path.read_text(encoding="utf-8"))
    assert data["active_version"] == "5.21.34"
    assert data["bin_dir"] == str(bin_root / "5.21.34")


def test_resolve_native_daemon_bin_prefers_newest_semver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_root = tmp_path / "config_bin"
    old_dir = bin_root / "5.21.24"
    new_dir = bin_root / "5.21.34"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    old_bin = old_dir / _exe_name()
    new_bin = new_dir / _exe_name()
    old_bin.write_bytes(b"old")
    new_bin.write_bytes(b"new")

    monkeypatch.delenv(native_hub_bridge.ENV_NATIVE_DAEMON_BIN, raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(bin_root))
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()

    resolved = native_hub_bridge.resolve_native_daemon_bin(repo_root=empty_repo)
    assert resolved == new_bin


def test_resolve_native_daemon_bin_falls_back_to_unversioned_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_root = tmp_path / "config_bin"
    bin_root.mkdir(parents=True)
    root_bin = bin_root / _exe_name()
    root_bin.write_bytes(b"root")

    monkeypatch.delenv(native_hub_bridge.ENV_NATIVE_DAEMON_BIN, raising=False)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN_DIR", str(bin_root))
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()

    resolved = native_hub_bridge.resolve_native_daemon_bin(repo_root=empty_repo)
    assert resolved == root_bin


def test_probe_native_hub_run_support_default_timeout_raised() -> None:
    probe_sig = inspect.signature(native_hub_bridge.probe_native_hub_run_support)
    select_sig = inspect.signature(native_hub_bridge.select_hub_daemon_engine)
    assert probe_sig.parameters["timeout_sec"].default >= 5.0
    assert select_sig.parameters["timeout_sec"].default >= 5.0


def test_select_hub_daemon_engine_handles_probe_timeout(tmp_path: Path) -> None:
    fake_bin = tmp_path / _exe_name()
    fake_bin.write_bytes(b"bin")
    with mock.patch(
        "fractalpus.autopilot.native_hub_bridge.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=[str(fake_bin)], timeout=5.0),
    ):
        res = native_hub_bridge.select_hub_daemon_engine(native_bin=fake_bin)
    assert res["engine"] == native_hub_bridge.PYTHON_FALLBACK_ENGINE
    assert res["used_native"] is False
    assert res["fallback_reason"] == "probe_timeout"
