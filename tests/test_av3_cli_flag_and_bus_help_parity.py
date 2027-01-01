"""Behavioral parity tests for `--repo-root` alias and `bus --help` summaries."""

from __future__ import annotations

from pathlib import Path

from fractalpus.commands import bus_cmd
from scripts import check_public_hygiene


def test_check_public_hygiene_repo_root_alias_matches_repo(tmp_path: Path) -> None:
    parser = check_public_hygiene._build_parser()
    args_repo = parser.parse_args(["--repo", str(tmp_path)])
    args_repo_root = parser.parse_args(["--repo-root", str(tmp_path)])
    assert args_repo.repo == tmp_path
    assert args_repo_root.repo == tmp_path
    assert args_repo_root.repo == args_repo.repo


def test_bus_subcommands_all_expose_non_empty_help_summaries() -> None:
    subcmds = bus_cmd._discover_bus_subcommands_fast()
    assert len(subcmds) > 0
    missing = [name for name, help_txt in subcmds if not help_txt.strip()]
    assert missing == [], f"Bus subcommands missing help summaries: {missing}"


def test_format_bus_root_help_includes_descriptions_for_every_command() -> None:
    rendered = bus_cmd._format_bus_root_help()
    assert rendered is not None
    in_commands = False
    command_lines: list[str] = []
    for line in rendered.splitlines():
        if line.strip() == "commands:":
            in_commands = True
            continue
        if in_commands:
            if not line.strip():
                break
            command_lines.append(line)
    assert len(command_lines) > 0
    bare_commands = [line.strip() for line in command_lines if len(line.strip().split(None, 1)) < 2]
    assert bare_commands == [], f"Bus help lines missing descriptions: {bare_commands}"
