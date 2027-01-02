"""Targeted tests for CRUC-F3 / CRUC-F3-R2: fast swap, robocopy /MT:16, and full non-runtime exclusions."""

from __future__ import annotations

import errno
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.plugin_recovery import (
    MIRROR_EXCLUDE_DIRS,
    _robocopy_mirror,
    activate_staged_plugin,
    backup_path,
    mirror_tree_in_place,
)

EXPECTED_DEFAULT_EXCLUDES = (
    ".ops",
    "__pycache__",
    ".git",
    ".worktrees",
    "worktrees",
    "build",
    "dist",
    ".ruff_cache",
    "target",
    ".venv",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
)


def _fake_completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["robocopy"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def test_robocopy_mirror_includes_mt16_junction_safety_and_default_excludes(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(list(cmd))
        assert kwargs.get("shell") is False
        assert kwargs.get("check") is False
        return _fake_completed(1)

    with patch("fractalpus.plugin_recovery.subprocess.run", side_effect=_fake_run):
        rc = _robocopy_mirror(src, dst)

    assert rc == 1
    assert len(captured) == 1
    cmd = captured[0]
    assert cmd[0] == "robocopy"
    assert cmd[1] == str(src)
    assert cmd[2] == str(dst)
    for flag in ("/MIR", "/XJ", "/MT:16", "/R:1", "/W:0", "/XD"):
        assert flag in cmd
    xd_idx = cmd.index("/XD")
    excluded = cmd[xd_idx + 1 :]
    for dirname in EXPECTED_DEFAULT_EXCLUDES:
        assert dirname in excluded
    assert len(excluded) == len(set(excluded))
    assert set(EXPECTED_DEFAULT_EXCLUDES).issubset(set(MIRROR_EXCLUDE_DIRS))
    assert dst.is_dir()


def test_robocopy_mirror_merges_and_deduplicates_caller_exclude_dirs(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    captured: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.extend(cmd)
        return _fake_completed(0)

    with patch("fractalpus.plugin_recovery.subprocess.run", side_effect=_fake_run):
        rc = _robocopy_mirror(src, dst, exclude_dirs=("custom_cache", ".ops", "__pycache__", "custom_cache"))

    assert rc == 0
    xd_idx = captured.index("/XD")
    excluded = captured[xd_idx + 1 :]
    assert excluded == ["custom_cache", *EXPECTED_DEFAULT_EXCLUDES]


def test_robocopy_mirror_empty_exclude_dirs_still_excludes_ops_and_pycache(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    captured: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.extend(cmd)
        return _fake_completed(0)

    with patch("fractalpus.plugin_recovery.subprocess.run", side_effect=_fake_run):
        rc = _robocopy_mirror(src, dst, exclude_dirs=())

    assert rc == 0
    xd_idx = captured.index("/XD")
    excluded = captured[xd_idx + 1 :]
    for dirname in EXPECTED_DEFAULT_EXCLUDES:
        assert dirname in excluded


@pytest.mark.parametrize("rc", [0, 1, 2, 3, 7])
def test_robocopy_mirror_allows_success_returncodes(tmp_path: Path, rc: int) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with patch("fractalpus.plugin_recovery.subprocess.run", return_value=_fake_completed(rc)):
        assert _robocopy_mirror(src, dst) == rc


@pytest.mark.parametrize("rc", [8, 9, 16])
def test_robocopy_mirror_fails_closed_on_error_returncodes(tmp_path: Path, rc: int) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()

    with (
        patch(
            "fractalpus.plugin_recovery.subprocess.run",
            return_value=_fake_completed(rc, stderr=f"simulated robocopy failure {rc}"),
        ),
        pytest.raises(OSError, match=f"rc={rc}"),
    ):
        _robocopy_mirror(src, dst)


def _populate_plugin_tree(root: Path, version: str, *, include_bloat: bool = True) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(f'{{"name":"fractalpus","version":"{version}"}}\n', encoding="utf-8")
    (root / "hooks.json").write_text('{"hooks":{}}\n', encoding="utf-8")
    pkg = root / "fractalpus"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "runtime.py").write_text(f'VERSION = "{version}"\n', encoding="utf-8")
    if include_bloat:
        for dirname in (
            ".git",
            ".worktrees",
            "worktrees",
            "build",
            "dist",
            "__pycache__",
            ".ruff_cache",
            "target",
            ".venv",
            "node_modules",
            ".pytest_cache",
            ".mypy_cache",
        ):
            bloat_dir = root / dirname / "sub"
            bloat_dir.mkdir(parents=True, exist_ok=True)
            for idx in range(15):
                (bloat_dir / f"blob_{idx}.bin").write_bytes(b"x" * 1024)
        nested_cache = pkg / "__pycache__"
        nested_cache.mkdir(parents=True, exist_ok=True)
        (nested_cache / "runtime.cpython-312.pyc").write_bytes(b"\x00" * 64)


def test_activate_staged_plugin_cross_volume_exdev_falls_back_with_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    staged = plugins_dir.parent / ".fractalpus-plugin-state" / "staging-exdev"
    _populate_plugin_tree(live, "1.0.0", include_bloat=True)
    _populate_plugin_tree(staged, "2.0.0", include_bloat=True)
    (live / ".ops").mkdir(parents=True, exist_ok=True)
    (live / ".ops" / "state.db").write_text("keep-live-ops", encoding="utf-8")

    real_replace = os.replace

    def exdev_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src) == staged and Path(dst) == live:
            raise OSError(errno.EXDEV, "Cross-device link")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", exdev_replace)

    t0 = time.perf_counter()
    strategy = activate_staged_plugin(
        staged,
        live,
        lambda p: '"2.0.0"' in (p / "plugin.json").read_text(encoding="utf-8"),
        verify_live_before_swap=False,
    )
    elapsed_s = time.perf_counter() - t0

    assert strategy in ("robocopy_mirror", "incremental_sync")
    assert elapsed_s < 2.0
    assert '"2.0.0"' in (live / "plugin.json").read_text(encoding="utf-8")
    assert (live / ".ops" / "state.db").read_text(encoding="utf-8") == "keep-live-ops"
    assert not staged.exists()


def test_live_unmocked_atomic_rename_and_filtered_swap_under_2s(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live = plugins_dir / "fractalpus"
    staged = plugins_dir.parent / ".fractalpus-plugin-state" / "staging-live-fast"
    _populate_plugin_tree(live, "1.0.0", include_bloat=True)
    _populate_plugin_tree(staged, "2.0.0", include_bloat=True)
    (live / "stale_runtime.py").write_text("OLD = True\n", encoding="utf-8")
    (live / ".ops").mkdir(parents=True, exist_ok=True)
    (live / ".ops" / "live.marker").write_text("live-state", encoding="utf-8")

    t0 = time.perf_counter()
    strategy = activate_staged_plugin(
        staged,
        live,
        lambda p: '"2.0.0"' in (p / "plugin.json").read_text(encoding="utf-8"),
        verify_live_before_swap=False,
    )
    elapsed_rename_s = time.perf_counter() - t0

    assert strategy == "atomic_rename"
    assert elapsed_rename_s < 2.0
    assert '"2.0.0"' in (live / "plugin.json").read_text(encoding="utf-8")
    assert not (live / "stale_runtime.py").exists()
    assert backup_path(live).is_dir()
    assert '"1.0.0"' in (backup_path(live) / "plugin.json").read_text(encoding="utf-8")

    # Live unmocked mirror_tree_in_place (real robocopy /MT:16 on Windows) skips all bloat dirs.
    dst_mirror = tmp_path / "mirror_dst"
    _populate_plugin_tree(dst_mirror, "1.0.0", include_bloat=False)
    (dst_mirror / "stale_only.txt").write_text("remove-me\n", encoding="utf-8")
    (dst_mirror / ".ops").mkdir(parents=True, exist_ok=True)
    (dst_mirror / ".ops" / "preserve.txt").write_text("keep-me\n", encoding="utf-8")
    (live / ".ops").mkdir(parents=True, exist_ok=True)
    (live / ".ops" / "should_not_copy.txt").write_text("skip-me\n", encoding="utf-8")

    t1 = time.perf_counter()
    mirror_strategy = mirror_tree_in_place(live, dst_mirror, exclude_dirs=(".ops",))
    elapsed_mirror_s = time.perf_counter() - t1

    assert mirror_strategy == ("robocopy_mirror" if os.name == "nt" else "incremental_sync")
    assert elapsed_mirror_s < 2.0
    assert '"2.0.0"' in (dst_mirror / "plugin.json").read_text(encoding="utf-8")
    assert (dst_mirror / "fractalpus" / "runtime.py").read_text(encoding="utf-8") == 'VERSION = "2.0.0"\n'
    assert not (dst_mirror / "stale_only.txt").exists()
    assert (dst_mirror / ".ops" / "preserve.txt").read_text(encoding="utf-8") == "keep-me\n"
    assert not (dst_mirror / ".ops" / "should_not_copy.txt").exists()
    for excluded in (
        ".git",
        ".worktrees",
        "worktrees",
        "build",
        "dist",
        "__pycache__",
        ".ruff_cache",
        "target",
        ".venv",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
    ):
        assert not (dst_mirror / excluded).exists(), f"{excluded} must be excluded from mirror"
    assert not (dst_mirror / "fractalpus" / "__pycache__").exists()
