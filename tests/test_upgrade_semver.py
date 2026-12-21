"""Focused unit tests for `fractalpus upgrade --latest` SemVer downgrade protection (#1297)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli  # noqa: E402


def _make_upgrade_args(
    tmp_path: Path,
    *,
    allow_downgrade: bool = False,
    json_out: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        plugins_dir=str(tmp_path / "plugins"),
        check=False,
        latest=True,
        from_github=False,
        auto_upgrade=False,
        ref="main",
        mode=None,
        force=False,
        dry_run=False,
        all_repos=False,
        repo=None,
        migrate_legacy=False,
        allow_downgrade=allow_downgrade,
        json=json_out,
    )


def test_upgrade_latest_normal_upgrade_succeeds(tmp_path: Path) -> None:
    args = _make_upgrade_args(tmp_path)
    with (
        patch.object(fractalpus_cli, "find_plugin_root", return_value=tmp_path),
        patch.object(fractalpus_cli, "get_plugin_version", return_value="2.10.1"),
        patch.object(fractalpus_cli, "_fetch_latest_github_release", return_value={"tag_name": "v2.11.0"}),
        patch.object(fractalpus_cli, "_cmd_upgrade_from_github", return_value=0) as mock_upgrade,
    ):
        rc = fractalpus_cli.cmd_upgrade(args)

    assert rc == 0
    assert args.ref == "v2.11.0"
    assert args.from_github is True
    mock_upgrade.assert_called_once()


def test_upgrade_latest_equal_version_is_noop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = _make_upgrade_args(tmp_path)
    with (
        patch.object(fractalpus_cli, "find_plugin_root", return_value=tmp_path),
        patch.object(fractalpus_cli, "get_plugin_version", return_value="2.11.0"),
        patch.object(fractalpus_cli, "_fetch_latest_github_release", return_value={"tag_name": "v2.11.0"}),
        patch.object(fractalpus_cli, "_cmd_upgrade_from_github", return_value=0) as mock_upgrade,
    ):
        rc = fractalpus_cli.cmd_upgrade(args)

    assert rc == 0
    mock_upgrade.assert_not_called()
    captured = capsys.readouterr()
    assert "already up to date" in captured.out


def test_upgrade_latest_refuses_silent_downgrade_by_default(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = _make_upgrade_args(tmp_path, allow_downgrade=False)
    with (
        patch.object(fractalpus_cli, "find_plugin_root", return_value=tmp_path),
        patch.object(fractalpus_cli, "get_plugin_version", return_value="2.11.0"),
        patch.object(fractalpus_cli, "_fetch_latest_github_release", return_value={"tag_name": "v2.10.1"}),
        patch.object(fractalpus_cli, "_cmd_upgrade_from_github", return_value=0) as mock_upgrade,
    ):
        rc = fractalpus_cli.cmd_upgrade(args)

    assert rc == 1
    mock_upgrade.assert_not_called()
    captured = capsys.readouterr()
    assert "refusing to downgrade" in captured.err
    assert "--allow-downgrade" in captured.err


def test_upgrade_latest_refuses_silent_downgrade_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = _make_upgrade_args(tmp_path, allow_downgrade=False, json_out=True)
    with (
        patch.object(fractalpus_cli, "find_plugin_root", return_value=tmp_path),
        patch.object(fractalpus_cli, "get_plugin_version", return_value="2.11.0"),
        patch.object(fractalpus_cli, "_fetch_latest_github_release", return_value={"tag_name": "v2.10.1"}),
        patch.object(fractalpus_cli, "_cmd_upgrade_from_github", return_value=0) as mock_upgrade,
    ):
        rc = fractalpus_cli.cmd_upgrade(args)

    assert rc == 1
    mock_upgrade.assert_not_called()
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["downgrade_refused"] is True
    assert payload["installed_version"] == "2.11.0"
    assert payload["latest_release"] == "v2.10.1"


def test_upgrade_latest_allow_downgrade_succeeds(tmp_path: Path) -> None:
    args = _make_upgrade_args(tmp_path, allow_downgrade=True)
    with (
        patch.object(fractalpus_cli, "find_plugin_root", return_value=tmp_path),
        patch.object(fractalpus_cli, "get_plugin_version", return_value="2.11.0"),
        patch.object(fractalpus_cli, "_fetch_latest_github_release", return_value={"tag_name": "v2.10.1"}),
        patch.object(fractalpus_cli, "_cmd_upgrade_from_github", return_value=0) as mock_upgrade,
    ):
        rc = fractalpus_cli.cmd_upgrade(args)

    assert rc == 0
    assert args.ref == "v2.10.1"
    assert args.from_github is True
    mock_upgrade.assert_called_once()
