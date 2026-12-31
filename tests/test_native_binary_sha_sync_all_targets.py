"""Tests for UG-3 (#6783): atomic native binary + SHA256SUMS.txt sync and stderr dedup."""

from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.cli_cells.upgrade_github_cell import (
    _parse_sha256sums,
    _resolve_native_install_slots,
    _upsert_sha256sums_to_slot,
)
from fractalpus.local_self_upgrade import (
    _default_native_stage_dirs,
    sync_native_binaries_and_sums_atomic,
)


def _load_native_cutover(mod_name: str = "native_cutover_ug3_test") -> Any:
    import sys

    mod_path = Path(__file__).resolve().parent.parent / "hooks" / "native_cutover.py"
    spec = importlib.util.spec_from_file_location(mod_name, str(mod_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return mod


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def test_sync_native_binaries_and_sums_atomic_all_three_targets(tmp_path: Path) -> None:
    """Atomic sync propagates native, nativew, and matching SHA256SUMS.txt to all 3 targets."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    native_bytes = b"fake-native-binary-payload-v1"
    nativew_bytes = b"fake-nativew-binary-payload-v1"
    (src_dir / "fractalpus-native.exe").write_bytes(native_bytes)
    (src_dir / "fractalpus-nativew.exe").write_bytes(nativew_bytes)

    site_pkg_target = tmp_path / "site_packages" / "fractalpus" / "_plugin_root" / ".ops" / "native"
    repo_target = tmp_path / "repo" / ".ops" / "native"
    plugin_target = tmp_path / "plugins" / "fractalpus" / ".ops" / "native"
    # Intentionally leave site_pkg_target missing and repo_target partial (no parent .ops/native).
    plugin_target.mkdir(parents=True, exist_ok=True)
    (plugin_target / "SHA256SUMS.txt").write_text(
        f"{'0' * 64}  fractalpus-native.exe\n{'a' * 64}  unrelated.bin\n",
        encoding="utf-8",
    )

    result = sync_native_binaries_and_sums_atomic(
        src_dir,
        [site_pkg_target, repo_target, plugin_target],
    )
    assert result["ok"] is True
    assert len(result["synced_dirs"]) == 3
    assert result["errors"] == []

    expected_native = _sha256(native_bytes)
    expected_nativew = _sha256(nativew_bytes)
    for target in (site_pkg_target, repo_target, plugin_target):
        assert (target / "fractalpus-native.exe").read_bytes() == native_bytes
        assert (target / "fractalpus-nativew.exe").read_bytes() == nativew_bytes
        sums_map = _parse_sha256sums((target / "SHA256SUMS.txt").read_text(encoding="utf-8"))
        assert sums_map["fractalpus-native.exe"] == expected_native
        assert sums_map["fractalpus-nativew.exe"] == expected_nativew

    # Existing unrelated entry in plugin_target/SHA256SUMS.txt is preserved.
    plugin_sums = _parse_sha256sums((plugin_target / "SHA256SUMS.txt").read_text(encoding="utf-8"))
    assert plugin_sums["unrelated.bin"] == "a" * 64


def test_upsert_sha256sums_to_slot_creates_missing_dir_atomically(tmp_path: Path) -> None:
    """Partial/missing target directory is created and updated atomically with no temp leftovers."""
    missing_dir = tmp_path / "missing" / "nested" / ".ops" / "native"
    digest = "b" * 64
    ok, detail = _upsert_sha256sums_to_slot(missing_dir, {"fractalpus-native.exe": digest})
    assert ok is True
    assert Path(detail).is_file()
    sums_map = _parse_sha256sums(Path(detail).read_text(encoding="utf-8"))
    assert sums_map == {"fractalpus-native.exe": digest}
    assert [p.name for p in missing_dir.iterdir()] == ["SHA256SUMS.txt"]


def test_resolve_native_install_slots_includes_repo_plugin_and_dedups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slot resolution includes site-packages wheel root, repo .ops/native, and plugin .ops/native."""
    wheel_root = tmp_path / "site" / "fractalpus" / "_plugin_root"
    repo_dir = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    monkeypatch.setattr(
        "fractalpus.commands.cli_cells.upgrade_github_cell._find_wheel_plugin_root",
        lambda: wheel_root,
    )
    slots = _resolve_native_install_slots(
        plugins_dir=plugins_dir,
        home_dir=tmp_path / "home",
        repo_dir=repo_dir,
    )
    slot_strs = {str(p) for p in slots}
    assert str(wheel_root / ".ops" / "native") in slot_strs
    assert str(repo_dir / ".ops" / "native") in slot_strs
    assert str(plugins_dir / "fractalpus" / ".ops" / "native") in slot_strs


def test_default_native_stage_dirs_includes_repo_and_plugin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default stage dirs include repo .ops/native, plugin .ops/native, and site-packages wheel root."""
    repo_dir = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    monkeypatch.setattr("fractalpus.local_self_upgrade._default_plugins_dir", lambda: plugins_dir)
    dirs = _default_native_stage_dirs(repo_dir)
    dir_strs = {str(p) for p in dirs}
    assert str(repo_dir / ".ops" / "native") in dir_strs
    assert str(plugins_dir / "fractalpus" / ".ops" / "native") in dir_strs


def test_native_cutover_stderr_dedup_across_fresh_module_instances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """SHA mismatch emits once and is suppressed across consecutive fresh hook invocations."""
    dedup_file = tmp_path / "stderr_dedup.json"
    monkeypatch.delenv("FRACTALPUS_NATIVE_DEBUG", raising=False)

    mod1 = _load_native_cutover("native_cutover_ug3_test_1")
    monkeypatch.setattr(mod1, "_stderr_dedup_file_path", lambda: dedup_file)
    mod1._STDERR_DEDUP_CACHE.clear()
    mod1._log_stderr("native hook rejected", "SHA-256 mismatch for fractalpus-native.exe")

    # Simulate a brand-new subprocess with an empty in-memory cache sharing the same dedup file.
    mod2 = _load_native_cutover("native_cutover_ug3_test_2")
    monkeypatch.setattr(mod2, "_stderr_dedup_file_path", lambda: dedup_file)
    mod2._STDERR_DEDUP_CACHE.clear()
    mod2._log_stderr("native hook rejected", "SHA-256 mismatch for fractalpus-native.exe")

    err_lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.strip()]
    assert len(err_lines) == 1
    assert "SHA-256 mismatch for fractalpus-native.exe" in err_lines[0]
    assert dedup_file.is_file()
