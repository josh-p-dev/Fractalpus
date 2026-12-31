"""Behavioral parity tests for --auto-role-layer across bus launch CLI subcommands."""
from __future__ import annotations

import argparse

from fractalpus.bus.launch_cells.cli import register_launch_commands


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus bus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_launch_commands(subparsers)
    return parser


def test_launch_accepts_auto_role_layer() -> None:
    parser = _build_parser()
    args = parser.parse_args(
        ["launch", "--manifest", "manifest.json", "--auto-role-layer"]
    )
    assert args.command == "launch"
    assert args.auto_role_layer is True

    args_default = parser.parse_args(["launch", "--manifest", "manifest.json"])
    assert args_default.auto_role_layer is False


def test_launch_one_accepts_auto_role_layer() -> None:
    parser = _build_parser()
    args = parser.parse_args(
        [
            "launch-one",
            "--slot",
            "lane_1",
            "--title",
            "Parity Check",
            "--brief-file",
            "brief.md",
            "--auto-role-layer",
        ]
    )
    assert args.command == "launch-one"
    assert args.auto_role_layer is True

    args_default = parser.parse_args(
        [
            "launch-one",
            "--slot",
            "lane_1",
            "--title",
            "Parity Check",
            "--brief-file",
            "brief.md",
        ]
    )
    assert args_default.auto_role_layer is False


def test_launch_sniper_accepts_auto_role_layer() -> None:
    parser = _build_parser()
    args = parser.parse_args(
        [
            "launch-sniper",
            "--slot",
            "sniper_1",
            "--title",
            "Sniper Parity Check",
            "--brief-file",
            "brief.md",
            "--sniper-file",
            "fractalpus/bus/launch_cells/cli.py",
            "--auto-role-layer",
        ]
    )
    assert args.command == "launch-sniper"
    assert args.auto_role_layer is True

    args_default = parser.parse_args(
        [
            "launch-sniper",
            "--slot",
            "sniper_1",
            "--title",
            "Sniper Parity Check",
            "--brief-file",
            "brief.md",
            "--sniper-file",
            "fractalpus/bus/launch_cells/cli.py",
        ]
    )
    assert args_default.auto_role_layer is False
