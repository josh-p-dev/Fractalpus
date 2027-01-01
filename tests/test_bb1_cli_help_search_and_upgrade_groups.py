"""Behavioral tests for unified ``fractalpus help`` discovery and grouped ``upgrade_cmd`` flags."""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import help_cmd, upgrade_cmd


def _build_help_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    help_cmd.register_parser(subparsers)
    return parser


def _build_upgrade_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    return upgrade_cmd.register_parser(subparsers)


def test_help_no_args_outputs_grouped_commands(capsys) -> None:
    parser = _build_help_parser()
    args = parser.parse_args(["help"])
    rc = args.func(args)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Fractalpus CLI Commands:" in out
    assert "[core]" in out
    assert "upgrade" in out
    assert "fractalpus help <keyword>" in out


def test_help_keyword_and_search_flag_match_commands_and_skills(capsys) -> None:
    parser = _build_help_parser()

    args_pos = parser.parse_args(["help", "upgrade"])
    rc_pos = args_pos.func(args_pos)
    out_pos = capsys.readouterr().out
    assert rc_pos == 0
    assert "upgrade" in out_pos

    args_flag = parser.parse_args(["help", "--search", "model-gearing"])
    rc_flag = args_flag.func(args_flag)
    out_flag = capsys.readouterr().out
    assert rc_flag == 0
    assert "model-gearing" in out_flag
    assert "gear" in out_flag


def test_help_json_contains_commands_skills_and_resolved_commands(capsys) -> None:
    parser = _build_help_parser()
    args = parser.parse_args(["help", "--search", "model-gearing", "--json"])
    rc = args.func(args)
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["query"] == "model-gearing"
    assert isinstance(payload["commands"], list)
    assert isinstance(payload["skills"], list)
    assert isinstance(payload["resolved_commands"], list)
    assert "gear" in payload["resolved_commands"]
    skill_names = [s["name"] for s in payload["skills"]]
    assert "model-gearing" in skill_names


def test_help_dynamic_skill_to_command_resolution() -> None:
    gearing = help_cmd.search_help("model-gearing")
    assert "gear" in gearing["resolved_commands"]

    pp = help_cmd.search_help("pp")
    assert "prompt" in pp["resolved_commands"]

    pcp = help_cmd.search_help("pcp")
    assert "prompt" in pcp["resolved_commands"]


def test_upgrade_parser_has_four_groups_and_preserves_flag_parity() -> None:
    p_upgrade = _build_upgrade_parser()
    group_titles = [g.title for g in p_upgrade._action_groups if g.title not in ("positional arguments", "options")]
    assert group_titles == [
        "Source",
        "Safety & Verification",
        "Components",
        "Non-Interactive",
    ]

    option_strings = {opt for action in p_upgrade._actions for opt in action.option_strings}
    expected_flags = {
        "--repo",
        "--all-repos",
        "--from-github",
        "--auto-upgrade",
        "--ref",
        "--local-main",
        "--repo-root",
        "--latest",
        "--exact-tag",
        "--allow-downgrade",
        "--check",
        "--plugins-dir",
        "--home-dir",
        "--dry-run",
        "--force",
        "--verify-live-release",
        "--heal",
        "--migrate-legacy",
        "--mode",
        "--skip-gh-binaries",
        "--skip-native-binaries",
        "--skip-wheel",
        "--skip-native",
        "--rebuild-native",
        "-y",
        "--yes",
        "--non-interactive",
        "--no-consent",
        "--json",
    }
    assert expected_flags.issubset(option_strings)

    mode_action = next(a for a in p_upgrade._actions if "--mode" in a.option_strings)
    assert mode_action.choices == ("link", "junction", "symlink", "copy")
    assert mode_action.default is None

    ref_action = next(a for a in p_upgrade._actions if "--ref" in a.option_strings)
    assert ref_action.default == "main"

    parsed_heal = p_upgrade.parse_args(["--heal", "-y"])
    assert parsed_heal.heal is True
    assert parsed_heal.no_smartscripts is True
    assert parsed_heal.yes is True
    assert parsed_heal.func is upgrade_cmd.cmd_upgrade
