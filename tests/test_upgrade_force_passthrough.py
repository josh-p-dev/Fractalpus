"""Tests for ``--force`` CLI flag passthrough in ``run_local_self_upgrade_cli``."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from fractalpus import local_self_upgrade
from fractalpus.commands import upgrade_cmd


def test_run_local_self_upgrade_cli_passes_force_true(monkeypatch: Any, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def _fake_run(repo_root: Path, **kwargs: Any) -> dict[str, Any]:
        captured["repo_root"] = repo_root
        captured.update(kwargs)
        return {
            "ok": True,
            "version": "5.13.0",
            "merge_commit_sha": "deadbeef1234",
            "elapsed_s": 0.01,
            "canary_5of5_ok": True,
            "native_deny_parity_ok": True,
            "rolled_back": False,
        }

    monkeypatch.setattr(local_self_upgrade, "run_local_self_upgrade", _fake_run)

    args = argparse.Namespace(
        repo_root=str(tmp_path),
        plugins_dir=str(tmp_path / "plugins"),
        skip_native=False,
        rebuild_native=False,
        dry_run=False,
        force=True,
        json=True,
    )
    rc = local_self_upgrade.run_local_self_upgrade_cli(args)

    assert rc == 0
    assert captured["force"] is True


def test_run_local_self_upgrade_cli_defaults_force_false(monkeypatch: Any, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def _fake_run(repo_root: Path, **kwargs: Any) -> dict[str, Any]:
        captured["repo_root"] = repo_root
        captured.update(kwargs)
        return {
            "ok": True,
            "version": "5.13.0",
            "merge_commit_sha": "deadbeef1234",
            "elapsed_s": 0.01,
            "canary_5of5_ok": True,
            "native_deny_parity_ok": True,
            "rolled_back": False,
        }

    monkeypatch.setattr(local_self_upgrade, "run_local_self_upgrade", _fake_run)

    args = argparse.Namespace(
        repo_root=str(tmp_path),
        json=True,
    )
    rc = local_self_upgrade.run_local_self_upgrade_cli(args)

    assert rc == 0
    assert captured["force"] is False


def test_upgrade_subparser_registers_force_with_local_main() -> None:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    upgrade_cmd.register_parser(subparsers)

    parsed_force = parser.parse_args(["upgrade", "--local-main", "--force"])
    assert parsed_force.local_main is True
    assert parsed_force.force is True

    parsed_default = parser.parse_args(["upgrade", "--local-main"])
    assert parsed_default.local_main is True
    assert parsed_default.force is False
