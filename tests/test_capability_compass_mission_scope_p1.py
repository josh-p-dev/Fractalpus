"""Regression tests for P1 SessionStart fixes (#6829):

1. Capability Compass discovers real CLI commands even when plugin_root omits ``fractalpus/commands``.
2. ``hooks.session_start.validate_mission_authority`` accepts matching ``owner/repo`` ``scope_repo`` slugs
   while still failing closed on genuine cross-repo mismatches.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from fractalpus.capability_discovery import (
    _discover_cli_commands,
    render_capability_compass,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_session_start():
    path = _REPO_ROOT / "hooks" / "session_start.py"
    spec = importlib.util.spec_from_file_location("hooks_session_start_um3", str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_discover_cli_commands_falls_back_to_package_dir(tmp_path: Path) -> None:
    empty_plugin_root = tmp_path / "installed_plugin"
    empty_plugin_root.mkdir()

    commands = _discover_cli_commands(empty_plugin_root)

    assert len(commands) > 0
    assert "bus" in commands


def test_discover_cli_commands_prefers_plugin_root_when_present(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    cmd_dir = plugin_root / "fractalpus" / "commands"
    cmd_dir.mkdir(parents=True)
    (cmd_dir / "alpha_cmd.py").write_text("# alpha\n", encoding="utf-8")
    (cmd_dir / "beta_tool_cmd.py").write_text("# beta\n", encoding="utf-8")

    assert _discover_cli_commands(plugin_root) == ["alpha", "beta-tool"]


def test_render_capability_compass_reports_nonzero_cli_commands(tmp_path: Path) -> None:
    empty_plugin_root = tmp_path / "installed_plugin"
    empty_plugin_root.mkdir()
    compass = render_capability_compass(tmp_path, plugin_root=empty_plugin_root)

    assert "0 CLI commands" not in compass
    assert "CLI commands." in compass


def test_validate_mission_authority_accepts_matching_github_repo_config(tmp_path: Path) -> None:
    mod = _load_session_start()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"github": {"repo": "acme/Widget"}}),
        encoding="utf-8",
    )
    mission = {"status": "active", "superseded_by": None, "scope_repo": "acme/widget"}

    ok, reason = mod.validate_mission_authority(mission, tmp_path)

    assert (ok, reason) == (True, "ok")


def test_validate_mission_authority_accepts_matching_git_origin_url(tmp_path: Path) -> None:
    mod = _load_session_start()
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/acme/Widget.git\n',
        encoding="utf-8",
    )
    mission = {"status": "active", "superseded_by": None, "scope_repo": "acme/Widget"}

    ok, reason = mod.validate_mission_authority(mission, tmp_path)

    assert (ok, reason) == (True, "ok")


def test_validate_mission_authority_rejects_mismatched_repo_slug(tmp_path: Path) -> None:
    mod = _load_session_start()
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"github": {"repo": "acme/Widget"}}),
        encoding="utf-8",
    )
    mission = {"status": "active", "superseded_by": None, "scope_repo": "other-org/OtherRepo"}

    ok, reason = mod.validate_mission_authority(mission, tmp_path)

    assert ok is False
    assert reason == "scope_mismatch:other-org/OtherRepo"
