"""Tests for deterministic Blood compiler locator resolution in linked worktrees (YP-3 #7641)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from fractalpus import native_blood_runner

_EXE = "blood.exe" if os.name == "nt" else "blood"


def _make_fake_blood(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho 'blood 0.9.9'\n", encoding="utf-8")
    return path


def _ok_measure(argv: list[str], cwd: Path, *, timeout: float | None = None) -> dict[str, Any]:
    return {
        "argv": argv,
        "returncode": 0,
        "latency_ms": 1.0,
        "stdout": "blood 0.9.9",
        "stderr": "",
    }


def _bad_measure(argv: list[str], cwd: Path, *, timeout: float | None = None) -> dict[str, Any]:
    return {
        "argv": argv,
        "returncode": 1,
        "latency_ms": 1.0,
        "stdout": "",
        "stderr": "probe failed",
    }


def _clear_blood_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir(parents=True, exist_ok=True)
    for var in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN", "LOCALAPPDATA", "PATH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("USERPROFILE", str(empty_home))
    monkeypatch.setattr(
        "fractalpus.native_cutover.blood_path._locate_blood_detailed",
        lambda repo_root=None: (None, None, []),
    )


def _setup_repo_pin(repo_root: Path, pin: str = "0.9.9") -> Path:
    tc = repo_root / "fractalpus-native" / "toolchain"
    tc.mkdir(parents=True, exist_ok=True)
    (tc / "BLOOD_VERSION").write_text(pin + "\n", encoding="utf-8")
    return repo_root


def test_env_precedence_blood_bin_over_all(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _setup_repo_pin(tmp_path / "repo")
    _clear_blood_env(monkeypatch, tmp_path)

    b_env = _make_fake_blood(tmp_path / "env_blood" / _EXE)
    b_fp = _make_fake_blood(tmp_path / "env_fp" / _EXE)
    b_lad = _make_fake_blood(tmp_path / "lad" / "Programs" / "Blood" / "bin" / _EXE)
    b_home = _make_fake_blood(tmp_path / "home" / ".blood" / "bin" / _EXE)
    b_path = _make_fake_blood(tmp_path / "path_dir" / _EXE)

    monkeypatch.setenv("BLOOD_BIN", str(b_env))
    monkeypatch.setenv("FRACTALPUS_BLOOD_BIN", str(b_fp))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(b_path.parent))
    monkeypatch.setattr(native_blood_runner, "_measure", _ok_measure)

    assert native_blood_runner.resolve_blood_binary(repo) == b_env.resolve()
    assert b_lad.is_file() and b_home.is_file()


def test_env_precedence_fractalpus_blood_bin_over_localappdata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _setup_repo_pin(tmp_path / "repo")
    _clear_blood_env(monkeypatch, tmp_path)

    b_fp = _make_fake_blood(tmp_path / "env_fp" / _EXE)
    _make_fake_blood(tmp_path / "lad" / "Programs" / "Blood" / "bin" / _EXE)
    _make_fake_blood(tmp_path / "home" / ".blood" / "bin" / _EXE)
    b_path = _make_fake_blood(tmp_path / "path_dir" / _EXE)

    monkeypatch.setenv("FRACTALPUS_BLOOD_BIN", str(b_fp))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(b_path.parent))
    monkeypatch.setattr(native_blood_runner, "_measure", _ok_measure)

    assert native_blood_runner.resolve_blood_binary(repo) == b_fp.resolve()


def test_localappdata_resolution_precedes_home_and_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _setup_repo_pin(tmp_path / "repo")
    _clear_blood_env(monkeypatch, tmp_path)

    b_lad = _make_fake_blood(tmp_path / "lad" / "Programs" / "Blood" / "bin" / _EXE)
    _make_fake_blood(tmp_path / "home" / ".blood" / "bin" / _EXE)
    b_path = _make_fake_blood(tmp_path / "path_dir" / _EXE)

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(b_path.parent))
    monkeypatch.setattr(native_blood_runner, "_measure", _ok_measure)

    assert native_blood_runner.resolve_blood_binary(repo) == b_lad.resolve()


def test_home_dot_blood_bin_resolution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _setup_repo_pin(tmp_path / "repo")
    _clear_blood_env(monkeypatch, tmp_path)

    b_home = _make_fake_blood(tmp_path / "home" / ".blood" / "bin" / _EXE)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(native_blood_runner, "_measure", _ok_measure)

    assert native_blood_runner.resolve_blood_binary(repo) == b_home.resolve()


def test_path_resolution_via_which(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _setup_repo_pin(tmp_path / "repo")
    _clear_blood_env(monkeypatch, tmp_path)

    b_path = _make_fake_blood(tmp_path / "path_dir" / _EXE)
    monkeypatch.setattr(
        native_blood_runner.shutil,
        "which",
        lambda name: str(b_path) if name in {_EXE, "blood"} else None,
    )
    monkeypatch.setattr(native_blood_runner, "_measure", _ok_measure)

    assert native_blood_runner.resolve_blood_binary(repo) == b_path.resolve()


def test_linked_worktree_resolution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    worktree = _setup_repo_pin(tmp_path / "linked_worktree")
    # Simulate a linked git worktree (.git is a file pointing to main repo's worktrees dir).
    (worktree / ".git").write_text("gitdir: ../main/.git/worktrees/linked\n", encoding="utf-8")
    _clear_blood_env(monkeypatch, tmp_path)

    b_home = _make_fake_blood(tmp_path / "home" / ".blood" / "bin" / _EXE)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(native_blood_runner, "_measure", _ok_measure)

    assert native_blood_runner.resolve_blood_binary(worktree) == b_home.resolve()


def test_missing_or_unusable_binary_diagnostics_list_checked_candidates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _setup_repo_pin(tmp_path / "repo")
    _clear_blood_env(monkeypatch, tmp_path)

    bad_env = _make_fake_blood(tmp_path / "bad_env" / _EXE)
    bad_home = _make_fake_blood(tmp_path / "home" / ".blood" / "bin" / _EXE)
    monkeypatch.setenv("BLOOD_BIN", str(bad_env))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(native_blood_runner, "_measure", _bad_measure)

    with pytest.raises(ValueError) as exc_info:
        native_blood_runner.resolve_blood_binary(repo)

    msg = str(exc_info.value)
    assert "checked:" in msg
    assert str(bad_env) in msg
    assert str(bad_home) in msg
    assert "BLOOD_BIN" in msg
    assert "FRACTALPUS_BLOOD_BIN" in msg


def test_no_candidates_returns_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _setup_repo_pin(tmp_path / "repo")
    _clear_blood_env(monkeypatch, tmp_path)
    monkeypatch.setattr(native_blood_runner.shutil, "which", lambda _name: None)

    assert native_blood_runner.resolve_blood_binary(repo) is None
