"""Tests for ``--force-while-active`` CLI flag wiring in ``fractalpus upgrade`` (COMP-5 / #9924)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus import upgrade_cells
from fractalpus.commands import upgrade_cmd


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(subparsers)
    return parser


def test_upgrade_subparser_parses_force_while_active_flag_and_default() -> None:
    parser = _build_parser()

    parsed_default = parser.parse_args(["upgrade", "--local-main"])
    assert parsed_default.local_main is True
    assert parsed_default.force_while_active is False

    parsed_local = parser.parse_args(["upgrade", "--local-main", "--force-while-active"])
    assert parsed_local.local_main is True
    assert parsed_local.force_while_active is True

    parsed_standard = parser.parse_args(["upgrade", "--force-while-active"])
    assert parsed_standard.force_while_active is True


def test_upgrade_help_includes_force_while_active_parser_and_subprocess() -> None:
    parser = _build_parser()
    upgrade_subparser = parser._subparsers._group_actions[0].choices["upgrade"]
    help_text = upgrade_subparser.format_help()
    assert "--force-while-active" in help_text

    repo_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root)
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "upgrade", "--help"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--force-while-active" in proc.stdout


def test_cmd_upgrade_local_main_forwards_force_while_active(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    captured: list[bool] = []

    def _capture_sync(
        sync_args: argparse.Namespace,
        *,
        upgrade_runner: Any = None,
        repo_root: Path | None = None,
        plugins_dir: Path | None = None,
        home_dir: Path | None = None,
    ) -> dict[str, Any]:
        del upgrade_runner, repo_root, plugins_dir, home_dir
        captured.append(sync_args.force_while_active)
        return {
            "ok": True,
            "rc": 0,
            "status": "ok",
            "changed": False,
            "stage_timings": {},
        }

    monkeypatch.setattr(upgrade_cells, "run_local_main_with_full_sync", _capture_sync)

    parser = _build_parser()
    for flag_args, expected in (
        (["upgrade", "--local-main", "--repo", str(tmp_path), "--force-while-active", "--dry-run", "--json"], True),
        (["upgrade", "--local-main", "--repo", str(tmp_path), "--dry-run", "--json"], False),
    ):
        args = parser.parse_args(flag_args)
        args.plugins_dir = str(tmp_path / "plugins")
        rc = upgrade_cmd.cmd_upgrade(args)
        assert rc == 0
        assert captured[-1] is expected


def test_cmd_upgrade_standard_flow_forwards_force_while_active(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    seen: list[bool] = []

    def _capture_cli_upgrade(cli_args: argparse.Namespace) -> int:
        seen.append(cli_args.force_while_active)
        return 0

    monkeypatch.setattr(upgrade_cmd, "get_cli_module", lambda: SimpleNamespace(cmd_upgrade=_capture_cli_upgrade))

    parser = _build_parser()
    args_forced = parser.parse_args(
        ["upgrade", "--repo", str(tmp_path), "--force-while-active", "--dry-run", "--json"]
    )
    args_forced.plugins_dir = str(tmp_path / "plugins")
    assert upgrade_cmd.cmd_upgrade(args_forced) == 0

    args_default = parser.parse_args(
        ["upgrade", "--repo", str(tmp_path), "--dry-run", "--json"]
    )
    args_default.plugins_dir = str(tmp_path / "plugins")
    assert upgrade_cmd.cmd_upgrade(args_default) == 0

    assert seen == [True, False]
