"""Behavioral tests for `fractalpus rsi-cockpit` and `fractalpus gh-cerebellum ledger` CLI commands."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import discover_commands


def test_rsi_cockpit_command_registered_and_status_runs(tmp_path: Path, capsys) -> None:
    specs = discover_commands()
    assert "rsi-cockpit" in specs

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command", required=True)
    specs["rsi-cockpit"].register_parser(sub)

    args = parser.parse_args(
        ["rsi-cockpit", "status", "--repo-root", str(tmp_path), "--no-network", "--json"]
    )
    rc = args.func(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["repo_root"] == str(tmp_path.resolve())
    assert payload["history_count"] == 0
    assert isinstance(payload["alarm_count"], int)


def test_gh_cerebellum_ledger_subcommand_verifies_empty_ledger(tmp_path: Path, capsys) -> None:
    specs = discover_commands()
    assert "gh-cerebellum" in specs

    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command", required=True)
    specs["gh-cerebellum"].register_parser(sub)

    state_dir = tmp_path / "cerebellum"
    args = parser.parse_args(
        ["gh-cerebellum", "ledger", "--state-dir", str(state_dir), "--json"]
    )
    rc = args.func(args)
    assert rc == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["chain_valid"] is True
    assert payload["errors"] == []
    assert payload["summary"]["total_entries"] == 0
