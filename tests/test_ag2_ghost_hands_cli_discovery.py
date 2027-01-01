"""Tests for AG-2 (#7963): cross-OS ghost-hands-cli discovery & upgrade staging."""

from __future__ import annotations

import argparse
from pathlib import Path

from fractalpus.commands.hands_cmd import _gh_binary_names, _gh_resolve_binary
from fractalpus.commands.upgrade_cmd import (
    _refresh_gh_binaries,
    _stage_ghost_hands_cli_binary,
)


def _make_fake_binary(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake-ghost-hands-cli")
    return path


def _isolate_env(monkeypatch, home: Path) -> None:
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", raising=False)
    monkeypatch.delenv("FRACTALPUS_GHOST_HANDS_BIN", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr("fractalpus.commands.hands_cmd.shutil.which", lambda _name: None)


def test_gh_resolve_binary_returns_none_when_absent(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    _isolate_env(monkeypatch, home)

    assert _gh_resolve_binary(repo) is None


def test_gh_resolve_binary_priority_order(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    _isolate_env(monkeypatch, home)
    bin_name = _gh_binary_names()[0]

    path_bin = _make_fake_binary(tmp_path / "path_dir" / bin_name)
    monkeypatch.setattr(
        "fractalpus.commands.hands_cmd.shutil.which",
        lambda name: str(path_bin) if name == bin_name else None,
    )
    assert _gh_resolve_binary(repo) == path_bin

    cfg_bin = _make_fake_binary(home / ".config" / "fractalpus" / "bin" / bin_name)
    assert _gh_resolve_binary(repo) == cfg_bin

    local_bin = _make_fake_binary(home / ".local" / "bin" / bin_name)
    assert _gh_resolve_binary(repo) == local_bin

    debug_bin = _make_fake_binary(
        repo / "crates" / "fractalpus-ghost-hands" / "target" / "debug" / bin_name
    )
    assert _gh_resolve_binary(repo) == debug_bin

    release_bin = _make_fake_binary(
        repo / "crates" / "fractalpus-ghost-hands" / "target" / "release" / bin_name
    )
    assert _gh_resolve_binary(repo) == release_bin

    env_bin_2 = _make_fake_binary(tmp_path / "env2" / bin_name)
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_BIN", str(env_bin_2))
    assert _gh_resolve_binary(repo) == env_bin_2

    env_bin_1 = _make_fake_binary(tmp_path / "env1" / bin_name)
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(env_bin_1))
    assert _gh_resolve_binary(repo) == env_bin_1


def test_gh_resolve_binary_ignores_missing_env_override(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "repo"
    _isolate_env(monkeypatch, home)
    bin_name = _gh_binary_names()[0]

    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(tmp_path / "does_not_exist"))
    local_bin = _make_fake_binary(home / ".local" / "bin" / bin_name)

    assert _gh_resolve_binary(repo) == local_bin


def test_stage_ghost_hands_cli_binary_stages_release(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    bin_name = _gh_binary_names()[0]
    src = _make_fake_binary(
        repo / "crates" / "fractalpus-ghost-hands" / "target" / "release" / bin_name
    )

    result = _stage_ghost_hands_cli_binary(repo_root=repo, home_dir=home)

    dest = home / ".local" / "bin" / bin_name
    assert result["gh_cli_staged"] is True
    assert result["status"] == "staged"
    assert Path(result["target"]) == dest
    assert dest.is_file()
    assert dest.read_bytes() == src.read_bytes()


def test_stage_ghost_hands_cli_binary_skips_when_absent(tmp_path: Path) -> None:
    result = _stage_ghost_hands_cli_binary(
        repo_root=tmp_path / "repo",
        home_dir=tmp_path / "home",
    )
    assert result["gh_cli_staged"] is False
    assert result["status"] == "skipped_not_built"


def test_stage_ghost_hands_cli_binary_respects_skip_native(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    bin_name = _gh_binary_names()[0]
    _make_fake_binary(
        repo / "crates" / "fractalpus-ghost-hands" / "target" / "release" / bin_name
    )
    args = argparse.Namespace(
        skip_native=True,
        skip_gh_binaries=False,
        repo_root=str(repo),
        home_dir=str(home),
    )

    staged = _stage_ghost_hands_cli_binary(repo_root=repo, home_dir=home, args=args)
    assert staged["gh_cli_staged"] is False
    assert staged["status"] == "skipped_flag"
    assert not (home / ".local" / "bin" / bin_name).exists()

    refreshed = _refresh_gh_binaries(args=args, payload=None, cli=None)
    assert refreshed["gh_binaries_refresh"] == "skipped_flag"
