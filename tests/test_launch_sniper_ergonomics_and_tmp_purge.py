"""Regression tests for launch-sniper ergonomics and stale temp artifact purging."""

from __future__ import annotations

import argparse
import os
import pathlib
import time
import warnings

import pytest

from fractalpus.bus.launch_cells import cli as launch_cli
from fractalpus.bus.launch_cells import single_prepare, worktree_and_gh
from scripts import org_bus
from scripts.upgrade_lock import cleanup_stale_tmp_artifacts


class TestLaunchSniperParserDefaults:
    def test_launch_sniper_defaults_to_l3_and_l3_sniper_tags(self) -> None:
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="cmd")
        launch_cli.register_launch_commands(subparsers, org_bus_mod=org_bus)
        args = parser.parse_args(
            [
                "launch-sniper",
                "--slot",
                "sniper-ergonomics",
                "--title",
                "Fix typo",
                "--brief-file",
                "brief.md",
                "--sniper-file",
                "fractalpus/example.py",
            ]
        )
        assert args.level == "L3"
        assert args.tags == "l3,sniper"
        assert args.level.upper() != "L2"


class TestSniperNewFileValidation:
    def _validate(self, sniper_files: list[str], repo_root: pathlib.Path) -> list[str]:
        helper = getattr(single_prepare, "_validate_sniper_paths_allow_new", None)
        if callable(helper):
            return helper(sniper_files, repo_root)
        return worktree_and_gh.validate_sniper_files_for_root(sniper_files, repo_root)

    def test_accepts_brand_new_repo_relative_sniper_file(self, tmp_path: pathlib.Path) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        rel = "tests/brand_new_regression_test.py"
        assert not (repo_root / rel).exists()

        result = self._validate([rel], repo_root)
        assert result == [rel]

    def test_rejects_absolute_path(self, tmp_path: pathlib.Path) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        abs_path = str((repo_root / "new_file.py").resolve())

        with pytest.raises(ValueError, match="repo-relative"):
            self._validate([abs_path], repo_root)

    def test_rejects_parent_traversal(self, tmp_path: pathlib.Path) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()

        with pytest.raises(ValueError, match=r"\.\."):
            self._validate(["../escape.py"], repo_root)

    def test_rejects_symlink_escaping_repo_root(self, tmp_path: pathlib.Path) -> None:
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        link = repo_root / "link"
        try:
            link.symlink_to(outside_dir, target_is_directory=True)
        except OSError:
            pytest.skip("Symlinks not permitted in this environment")

        with pytest.raises(ValueError, match="resolves outside repo/worktree root"):
            self._validate(["link/new_file.py"], repo_root)


class TestCleanupStaleTmpArtifacts:
    def test_removes_stale_tmp_artifacts_and_leaves_active_files_and_dirs(
        self, tmp_path: pathlib.Path
    ) -> None:
        target_dir = tmp_path / "bin"
        target_dir.mkdir()

        stale_native = target_dir / "fractalpus-native.exe.tmp.1234.abcd"
        stale_other = target_dir / "foo.tmp.999"
        active_exe = target_dir / "fractalpus-native.exe"
        plain_tmp = target_dir / "foo.tmp"
        active_file = target_dir / "keep.bin"
        tmp_dir = target_dir / "dir.tmp.555"

        for f in (stale_native, stale_other, active_exe, plain_tmp, active_file):
            f.write_bytes(b"data")
        tmp_dir.mkdir()

        removed = cleanup_stale_tmp_artifacts([target_dir])
        removed_names = {pathlib.Path(p).name for p in removed}

        assert removed_names == {"fractalpus-native.exe.tmp.1234.abcd", "foo.tmp.999"}
        assert not stale_native.exists()
        assert not stale_other.exists()
        assert active_exe.exists()
        assert plain_tmp.exists()
        assert active_file.exists()
        assert tmp_dir.is_dir()

    def test_respects_min_age_seconds(self, tmp_path: pathlib.Path) -> None:
        target_dir = tmp_path / "bin"
        target_dir.mkdir()

        old_tmp = target_dir / "old.exe.tmp.1"
        fresh_tmp = target_dir / "fresh.exe.tmp.2"
        old_tmp.write_bytes(b"old")
        fresh_tmp.write_bytes(b"fresh")

        now = time.time()
        os.utime(old_tmp, (now - 120.0, now - 120.0))
        os.utime(fresh_tmp, (now - 2.0, now - 2.0))

        removed = cleanup_stale_tmp_artifacts([target_dir], min_age_seconds=60.0)
        assert [pathlib.Path(p).name for p in removed] == ["old.exe.tmp.1"]
        assert not old_tmp.exists()
        assert fresh_tmp.exists()

    def test_skips_locked_file_and_warns_without_raising(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target_dir = tmp_path / "bin"
        target_dir.mkdir()

        locked_tmp = target_dir / "locked.exe.tmp.1"
        unlocked_tmp = target_dir / "unlocked.exe.tmp.2"
        locked_tmp.write_bytes(b"locked")
        unlocked_tmp.write_bytes(b"unlocked")

        real_unlink = pathlib.Path.unlink

        def fake_unlink(self: pathlib.Path, missing_ok: bool = False) -> None:
            if self == locked_tmp:
                raise PermissionError("file in use")
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(pathlib.Path, "unlink", fake_unlink)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            removed = cleanup_stale_tmp_artifacts([target_dir])

        assert [pathlib.Path(p).name for p in removed] == ["unlocked.exe.tmp.2"]
        assert locked_tmp.exists()
        assert not unlocked_tmp.exists()
        assert any(issubclass(w.category, RuntimeWarning) for w in caught)
