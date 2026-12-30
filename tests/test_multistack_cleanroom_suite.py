"""End-to-end tests for the multi-stack sterile cleanroom crucible suite and CLI cell."""

from __future__ import annotations

import argparse
import json

from fractalpus.commands.multistack_crucible_cmd import (
    COMMAND_SPEC,
    cmd_multistack_crucible,
    register_parser,
)
from fractalpus.onboarding.multistack_cleanroom_suite import (
    MULTISTACK_CRUCIBLE_SCHEMA_VERSION,
    SUPPORTED_STACKS,
    run_multistack_cleanroom_suite,
)

EXPECTED_STACKS = ("python", "node", "rust", "blood")
EXPECTED_STAGES = (
    "init_org",
    "session_start",
    "wal_graduation",
    "pre_invocation",
    "bus_resume",
    "compounding_scorecard",
)


def test_supported_stacks_contains_all_four() -> None:
    """SUPPORTED_STACKS exposes all four sterile target stacks."""
    for stack in EXPECTED_STACKS:
        assert stack in SUPPORTED_STACKS


def test_run_multistack_cleanroom_suite_all_stacks() -> None:
    """run_multistack_cleanroom_suite passes all 6 stages across python, node, rust, and blood."""
    receipt = run_multistack_cleanroom_suite()

    assert receipt["schema_version"] == MULTISTACK_CRUCIBLE_SCHEMA_VERSION
    assert receipt["ok"] is True

    stacks = receipt["stacks"]
    for stack in EXPECTED_STACKS:
        assert stack in stacks, f"missing stack result for {stack}"
        stack_res = stacks[stack]
        assert stack_res["ok"] is True
        assert stack_res["leaked_parent_paths"] == []
        assert len(stack_res["graduated_packs"]) >= 1
        assert isinstance(stack_res["scorecard_summary"], dict)

        stages = stack_res["stages"]
        for stage_name in EXPECTED_STAGES:
            assert stage_name in stages, f"missing stage {stage_name!r} in stack {stack!r}"
            assert stages[stage_name]["passed"] is True


def test_multistack_crucible_cli_command_cell(capsys) -> None:
    """COMMAND_SPEC, register_parser, and cmd_multistack_crucible work end-to-end with --json."""
    assert COMMAND_SPEC.name == "multistack-crucible"

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)

    args = parser.parse_args(["multistack-crucible", "--stacks", "python", "--json"])
    rc = cmd_multistack_crucible(args)
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert "python" in payload["stacks"]


def test_multistack_crucible_live_cli_entrypoint(capsys) -> None:
    """Live fractalpus.commands discovery and fractalpus.cli.main invoke multistack-crucible."""
    from fractalpus.cli import main as cli_main
    from fractalpus.commands import discover_commands

    discovered = discover_commands()
    assert "multistack-crucible" in discovered

    rc = cli_main(["multistack-crucible", "--stacks", "python", "--json"])
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert "python" in payload["stacks"]
