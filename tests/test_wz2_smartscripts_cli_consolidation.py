"""Tests for WZ-2 C6 SmartScript CLI consolidation drop-in alias cell."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.cli_cells import discover_cli_cells
from fractalpus.commands.cli_cells import smartscripts_aliases_cell as aliases_cell


def test_dropin_cell_is_discovered() -> None:
    cells = discover_cli_cells(reload=True)
    names = [m.__name__ for m in cells]
    assert "fractalpus.commands.cli_cells.smartscripts_aliases_cell" in names


def test_alias_mapping_covers_overlapping_verbs() -> None:
    expected = {
        "script",
        "hunt-smartscripts",
        "script-hunt",
        "nozzle",
        "depot",
        "smartscript-compile",
        "smartscript-bench",
        "smartscript-compound",
        "smartscript-heal",
        "smartscript-native",
    }
    assert expected.issubset(set(aliases_cell.SMARTSCRIPT_CLI_ALIASES.keys()))
    for alias, prefix in aliases_cell.SMARTSCRIPT_CLI_ALIASES.items():
        assert isinstance(alias, str) and alias
        assert isinstance(prefix, tuple)
        assert all(isinstance(tok, str) and tok for tok in prefix)


@pytest.mark.parametrize(
    ("alias", "args", "expected_forwarded", "exit_code"),
    [
        ("script", ["list"], ["list"], 0),
        ("hunt-smartscripts", ["scan", "--repo", "."], ["hunt", "scan", "--repo", "."], 0),
        ("script-hunt", ["scan"], ["hunt", "scan"], 2),
        ("nozzle", ["list"], ["nozzle", "list"], 0),
        ("depot", ["status"], ["depot", "status"], 7),
        ("smartscript-compile", ["verify"], ["compile", "verify"], 0),
        ("smartscript-bench", ["run"], ["bench", "run"], 0),
        ("smartscript-compound", ["status"], ["compound", "status"], 0),
        ("smartscript-heal", ["run"], ["heal", "run"], 0),
        ("smartscript-native", ["status"], ["native", "status"], 0),
    ],
)
def test_passthrough_dispatch_routes_and_preserves_exit_code(
    alias: str,
    args: list[str],
    expected_forwarded: list[str],
    exit_code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: list[list[str]] = []

    def _fake_dispatch(forwarded: list[str]) -> int:
        captured.append(list(forwarded))
        return exit_code

    monkeypatch.setattr(aliases_cell, "_get_smartscripts_dispatcher", lambda: _fake_dispatch)

    code = aliases_cell.passthrough_dispatch([alias, *args])

    assert code == exit_code
    assert captured == [expected_forwarded]
    io = capsys.readouterr()
    assert io.out == ""
    assert f"fractalpus {alias}" in io.err
    assert "fractalpus smartscripts" in io.err


@pytest.mark.parametrize("quiet_flag", ["--json", "-h", "--help"])
def test_quiet_flags_suppress_deprecation_hint(
    quiet_flag: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: list[list[str]] = []

    def _fake_dispatch(forwarded: list[str]) -> int:
        captured.append(list(forwarded))
        return 0

    monkeypatch.setattr(aliases_cell, "_get_smartscripts_dispatcher", lambda: _fake_dispatch)

    code = aliases_cell.passthrough_dispatch(["nozzle", "list", quiet_flag])

    assert code == 0
    assert captured == [["nozzle", "list", quiet_flag]]
    io = capsys.readouterr()
    assert io.out == ""
    assert io.err == ""


def test_passthrough_dispatch_ignores_non_aliases() -> None:
    assert aliases_cell.passthrough_dispatch([]) is None
    assert aliases_cell.passthrough_dispatch(["doctor", "--json"]) is None


def test_register_parser_skips_existing_and_skip_cmds() -> None:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("script", help="existing")

    aliases_cell.register_parser(sub, skip_cmds={"nozzle"})
    choices: dict[str, Any] = sub.choices

    assert "script" in choices
    assert "nozzle" not in choices
    assert "depot" in choices
    assert "hunt-smartscripts" in choices


def test_smartscripts_cmd_py_unmodified_vs_origin_main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        ["git", "diff", "--name-only", "origin/main", "--", "fractalpus/commands/smartscripts_cmd.py"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == ""
