"""Behavioral regression tests for clean_room_acceptance _isolated_venv_path (v5.8.2)."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import clean_room_acceptance as cra


def _make_exec(path: Path, content: str = "#!/bin/sh\necho ok\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    try:
        path.chmod(0o755)
    except OSError:
        pass
    return path


def _exe_names() -> tuple[str, str, str]:
    if os.name == "nt":
        return ("fractalpus.exe", "python.exe", "git.exe")
    return ("fractalpus", "python3", "git")


def test_isolated_venv_path_strips_host_python_and_preserves_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POSIX /usr/bin co-locates python3 and git: strip host python3 dir yet keep git reachable."""
    fp_name, py_name, git_name = _exe_names()
    venv_dir = tmp_path / "venv"
    venv_bin = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    _make_exec(venv_bin / fp_name)
    _make_exec(venv_bin / py_name)

    sys_usr_bin = tmp_path / "usr_bin"
    _make_exec(sys_usr_bin / py_name)
    _make_exec(sys_usr_bin / git_name)

    host_shim_dir = tmp_path / "host_shims"
    _make_exec(host_shim_dir / fp_name)
    _make_exec(host_shim_dir / py_name)

    monkeypatch.setenv("PATH", os.pathsep.join([str(host_shim_dir), str(sys_usr_bin)]))

    isolated = cra._isolated_venv_path(venv_dir, temp_root=tmp_path)
    entries = [Path(e).resolve() for e in isolated.split(os.pathsep) if e]

    assert entries[0] == venv_bin.resolve()
    assert sys_usr_bin.resolve() not in entries
    assert host_shim_dir.resolve() not in entries
    found_git = shutil.which("git", path=isolated)
    assert found_git is not None
    # Neither host python nor host fractalpus may leak into clean_tools_bin.
    assert [p / py_name for p in entries if (p / py_name).is_file()] == [venv_bin.resolve() / py_name]
    assert [p / fp_name for p in entries if (p / fp_name).is_file()] == [venv_bin.resolve() / fp_name]


def test_isolated_venv_path_preserves_git_when_colocated_with_host_fractalpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a host fractalpus shim lives alongside git, strip the shim dir yet preserve git."""
    fp_name, py_name, git_name = _exe_names()
    venv_dir = tmp_path / "venv"
    venv_bin = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    _make_exec(venv_bin / fp_name)
    _make_exec(venv_bin / py_name)

    mixed_dir = tmp_path / "mixed_usr_local_bin"
    _make_exec(mixed_dir / fp_name)
    _make_exec(mixed_dir / py_name)
    _make_exec(mixed_dir / git_name)

    monkeypatch.setenv("PATH", str(mixed_dir))

    isolated = cra._isolated_venv_path(venv_dir, temp_root=tmp_path)
    entries = [Path(e).resolve() for e in isolated.split(os.pathsep) if e]

    assert entries[0] == venv_bin.resolve()
    assert mixed_dir.resolve() not in entries
    found_git = shutil.which("git", path=isolated)
    assert found_git is not None
    assert not (Path(found_git).parent / fp_name).exists()
    assert not (Path(found_git).parent / py_name).exists()
    assert [p / fp_name for p in entries if (p / fp_name).is_file()] == [venv_bin.resolve() / fp_name]


def test_isolated_venv_path_strips_host_python_and_keeps_separate_git_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host Python/shim directories without git are removed without creating clean_tools_bin."""
    fp_name, py_name, git_name = _exe_names()
    venv_dir = tmp_path / "venv"
    venv_bin = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    _make_exec(venv_bin / fp_name)

    git_cmd_dir = tmp_path / "git_cmd"
    _make_exec(git_cmd_dir / git_name)

    host_py_dir = tmp_path / "host_py"
    _make_exec(host_py_dir / py_name)

    host_shim_dir = tmp_path / "host_shims"
    _make_exec(host_shim_dir / fp_name)

    monkeypatch.setenv("PATH", os.pathsep.join([str(host_shim_dir), str(host_py_dir), str(git_cmd_dir)]))

    isolated = cra._isolated_venv_path(venv_dir, temp_root=tmp_path)
    entries = [Path(e).resolve() for e in isolated.split(os.pathsep) if e]

    assert entries == [venv_bin.resolve(), git_cmd_dir.resolve()]
    assert not (tmp_path / "clean_tools_bin").exists()
