"""Tests for SING-43C (#10053): disable pytest-xdist on Windows targeted pre-pr-verify runs."""

from __future__ import annotations

import importlib.util
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.smartscripts.fleet_cells import manifest_ops


def _has_n_zero(cmd: list[str]) -> bool:
    return any(cmd[i] == "-n" and cmd[i + 1] == "0" for i in range(len(cmd) - 1))


def _make_external_pytest_repo(tmp_path: Path) -> Path:
    """Create a real consumer repo fixture with a venv pytest binary and pythonpath config."""
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = .\n", encoding="utf-8")
    scripts_dir = tmp_path / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    fake_win_bin = scripts_dir / "pytest.cmd"
    fake_win_bin.write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_posix_bin = bin_dir / "pytest"
    fake_posix_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_posix_bin.chmod(fake_posix_bin.stat().st_mode | stat.S_IXUSR)
    return tmp_path


def _hide_installed_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    real_find_spec = importlib.util.find_spec

    def _fake_find_spec(name: str, package: str | None = None) -> Any:
        if name == "pytest":
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", _fake_find_spec)


def test_windows_single_target_with_xdist_injects_n_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manifest_ops, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(manifest_ops, "sys", SimpleNamespace(platform="win32", executable=sys.executable))

    cmd = manifest_ops._build_pytest_command(
        tmp_path,
        ["tests/test_sample.py"],
        has_xdist_fn=lambda: True,
    )
    assert cmd is not None
    assert _has_n_zero(cmd)
    assert "auto" not in cmd
    assert "--dist" not in cmd


def test_windows_multi_target_with_xdist_injects_n_zero_instead_of_auto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manifest_ops, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(manifest_ops, "sys", SimpleNamespace(platform="win32", executable=sys.executable))

    cmd = manifest_ops._build_pytest_command(
        tmp_path,
        ["tests/test_a.py", "tests/test_b.py"],
        has_xdist_fn=lambda: True,
    )
    assert cmd is not None
    assert _has_n_zero(cmd)
    assert "auto" not in cmd
    assert "--dist" not in cmd


@pytest.mark.parametrize(
    "caller_args",
    [
        ["-n", "2", "tests/test_sample.py"],
        ["-n=2", "tests/test_sample.py"],
        ["--numprocesses", "4", "tests/test_sample.py"],
        ["--numprocesses=auto", "tests/test_sample.py"],
        ["-n", "0", "tests/test_sample.py"],
    ],
)
def test_windows_respects_explicit_xdist_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller_args: list[str],
) -> None:
    monkeypatch.setattr(manifest_ops, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(manifest_ops, "sys", SimpleNamespace(platform="win32", executable=sys.executable))

    cmd = manifest_ops._build_pytest_command(
        tmp_path,
        caller_args,
        has_xdist_fn=lambda: True,
    )
    assert cmd is not None
    # No injected `-n 0` before the caller's trailing arguments.
    prefix = cmd[: len(cmd) - len(caller_args)]
    assert "-n" not in prefix
    assert "--numprocesses" not in prefix
    assert cmd[-len(caller_args) :] == caller_args


def test_windows_without_xdist_omits_n_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manifest_ops, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(manifest_ops, "sys", SimpleNamespace(platform="win32", executable=sys.executable))

    cmd = manifest_ops._build_pytest_command(
        tmp_path,
        ["tests/test_a.py", "tests/test_b.py"],
        has_xdist_fn=lambda: False,
    )
    assert cmd is not None
    assert "-n" not in cmd
    assert "--numprocesses" not in cmd


def test_windows_external_pytest_bin_with_xdist_injects_n_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_external_pytest_repo(tmp_path)
    monkeypatch.setattr(manifest_ops, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(manifest_ops, "sys", SimpleNamespace(platform="win32", executable=sys.executable))
    _hide_installed_pytest(monkeypatch)

    cmd = manifest_ops._build_pytest_command(
        repo,
        ["tests/test_sample.py"],
        has_xdist_fn=lambda: True,
    )
    assert cmd is not None
    assert _has_n_zero(cmd)


def test_windows_external_pytest_bin_without_xdist_omits_n_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_external_pytest_repo(tmp_path)
    monkeypatch.setattr(manifest_ops, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(manifest_ops, "sys", SimpleNamespace(platform="win32", executable=sys.executable))
    _hide_installed_pytest(monkeypatch)

    cmd = manifest_ops._build_pytest_command(
        repo,
        ["tests/test_sample.py"],
        has_xdist_fn=lambda: False,
    )
    assert cmd is not None
    assert "-n" not in cmd


def test_posix_multi_target_keeps_auto_worksteal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manifest_ops, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(manifest_ops, "sys", SimpleNamespace(platform="linux", executable=sys.executable))

    cmd = manifest_ops._build_pytest_command(
        tmp_path,
        ["tests/test_a.py", "tests/test_b.py"],
        has_xdist_fn=lambda: True,
    )
    assert cmd is not None
    assert not _has_n_zero(cmd)
    n_idx = cmd.index("-n")
    assert cmd[n_idx + 1] == "auto"
    assert "--dist" in cmd
    assert cmd[cmd.index("--dist") + 1] == "worksteal"


def test_posix_single_target_does_not_inject_n_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manifest_ops, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(manifest_ops, "sys", SimpleNamespace(platform="linux", executable=sys.executable))

    cmd = manifest_ops._build_pytest_command(
        tmp_path,
        ["tests/test_sample.py"],
        has_xdist_fn=lambda: True,
    )
    assert cmd is not None
    assert "-n" not in cmd
    assert "--dist" not in cmd
