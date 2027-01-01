"""Regression tests ensuring CLI cell registration never raises subparser conflicts."""

from __future__ import annotations

import argparse
import subprocess
import sys

from fractalpus.cli import build_parser
from fractalpus.commands.cli_cells import ops_rsi_cell, smartscripts_aliases_cell


def test_build_parser_registers_all_cells_without_conflict() -> None:
    parser = build_parser()
    assert isinstance(parser, argparse.ArgumentParser)
    parsed = parser.parse_args(["script", "list"])
    assert callable(getattr(parsed, "func", None))


def test_ops_rsi_cell_skips_already_registered_script_subparser() -> None:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    smartscripts_aliases_cell.register_parser(subparsers)
    assert "script" in subparsers.choices
    # Must not raise argparse.ArgumentError: conflicting subparser: script
    ops_rsi_cell.register_parser(subparsers)
    parsed = parser.parse_args(["script", "list"])
    assert callable(getattr(parsed, "func", None))


def test_cli_help_exits_zero() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}"
    assert "usage: fractalpus" in proc.stdout
