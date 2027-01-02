"""Targeted tests for CRUC-F3: robocopy /MT:16 and __pycache__/.ops exclusion in plugin_recovery."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.plugin_recovery import _robocopy_mirror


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
    assert ".ops" in excluded
    assert "__pycache__" in excluded
    assert len(excluded) == len(set(excluded))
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
    assert excluded == ["custom_cache", ".ops", "__pycache__"]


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
    assert ".ops" in excluded
    assert "__pycache__" in excluded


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
