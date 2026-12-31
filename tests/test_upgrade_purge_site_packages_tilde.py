"""Regression tests for safe recursive `~*` pip debris cleanup."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from scripts.upgrade_lock import cleanup_pip_debris


def test_cleanup_pip_debris_purges_nested_and_top_level_tilde_dirs(tmp_path: Path) -> None:
    site_packages = tmp_path / "site-packages"
    top_tilde = site_packages / "~stale_pkg"
    top_dist_info = site_packages / "~ractalpus-0.1.0.dist-info"
    nested_tilde = site_packages / "fractalpus" / "~old_mod"
    deep_tilde = site_packages / "fractalpus" / "sub" / "~tmp_dir"

    for directory in (top_tilde, top_dist_info, nested_tilde, deep_tilde):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "artifact.py").write_text("# stale\n", encoding="utf-8")

    removed = cleanup_pip_debris([site_packages])

    assert not top_tilde.exists()
    assert not top_dist_info.exists()
    assert not nested_tilde.exists()
    assert not deep_tilde.exists()
    removed_paths = {Path(p) for p in removed}
    assert {top_tilde, top_dist_info, nested_tilde, deep_tilde} <= removed_paths


def test_cleanup_pip_debris_preserves_normal_files_and_dirs(tmp_path: Path) -> None:
    site_packages = tmp_path / "site-packages"
    pkg_init = site_packages / "fractalpus" / "__init__.py"
    sub_mod = site_packages / "fractalpus" / "sub" / "mod.py"
    keep_suffix = site_packages / "fractalpus" / "keep~suffix.py"

    for file_path in (pkg_init, sub_mod, keep_suffix):
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("# keep\n", encoding="utf-8")

    removed = cleanup_pip_debris([site_packages])

    assert removed == []
    assert pkg_init.exists()
    assert sub_mod.exists()
    assert keep_suffix.exists()


def test_cleanup_pip_debris_warns_on_locked_dir_and_cleans_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_packages = tmp_path / "site-packages"
    pkg_dir = site_packages / "fractalpus"
    locked_dir = pkg_dir / "~locked"
    sibling_dir = pkg_dir / "~sibling"

    for directory in (locked_dir, sibling_dir):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "file.py").write_text("# stale\n", encoding="utf-8")

    real_rmtree = shutil.rmtree

    def fake_rmtree(path: str | Path, *args: object, **kwargs: object) -> None:
        if Path(path) == locked_dir:
            raise PermissionError("access denied")
        real_rmtree(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(shutil, "rmtree", fake_rmtree)

    with pytest.warns(RuntimeWarning, match=r"Skipped locked pip debris"):
        removed = cleanup_pip_debris([site_packages])

    assert locked_dir.exists()
    assert not sibling_dir.exists()
    assert str(locked_dir) not in removed
    assert str(sibling_dir) in removed
