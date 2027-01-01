"""Adversarial tests for CG-3 (#8364) CLI help ergonomics and board close --sha."""

from __future__ import annotations

import argparse
import io
import json
from contextlib import redirect_stdout

import pytest

from fractalpus.board_cells import cli as board_cli
from fractalpus.commands import bus_cmd, upgrade_cmd


def _build_upgrade_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="fractalpus")
    sub = root.add_subparsers(dest="cmd")
    return upgrade_cmd.register_parser(sub)


def test_upgrade_help_has_logical_argument_groups_and_preserves_flags() -> None:
    parser = _build_upgrade_parser()
    buf = io.StringIO()
    with redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        parser.parse_args(["--help"])
    assert exc.value.code == 0
    help_text = buf.getvalue()

    for heading in (
        "Source & Channel:",
        "Safety & Verification:",
        "Diagnostics & Rollback:",
        "Components:",
        "Non-Interactive:",
    ):
        assert heading in help_text, f"missing argument group heading {heading!r}"

    expected_flags = (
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
        "--plugins-dir",
        "--home-dir",
        "--dry-run",
        "--force",
        "--verify-live-release",
        "--migrate-legacy",
        "--check",
        "--heal",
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
    )
    for flag in expected_flags:
        assert flag in help_text, f"missing flag {flag!r} in upgrade --help"


def test_bus_subcommands_all_have_non_empty_help_text() -> None:
    subcommands = bus_cmd._discover_bus_subcommands_fast()
    assert subcommands, "expected at least one discovered bus subcommand"
    by_name = dict(subcommands)
    for required in ("status", "validate", "watch", "plan"):
        assert required in by_name, f"missing expected bus subcommand {required!r}"
        assert by_name[required].strip(), f"empty help text for {required!r}"

    missing = [name for name, help_text in subcommands if not help_text.strip()]
    assert missing == [], f"bus subcommands missing help text: {missing}"

    formatted = bus_cmd._format_bus_root_help()
    assert formatted is not None
    assert "usage: fractalpus bus" in formatted
    for name, help_text in subcommands:
        assert name in formatted
        assert help_text in formatted


def test_board_close_sha_parses_and_formats_receipt() -> None:
    parser = board_cli._build_parser("fractalpus board")
    args = parser.parse_args(["close", "--issue", "1", "--sha", "abc1234", "--dry-run"])
    assert args.issue == 1
    assert args.sha == "abc1234"
    assert args.dry_run is True

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = board_cli.cmd_close(args)
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["dry_run"] is True
    assert payload["action"] == "close"
    assert payload["issue"] == 1
    assert payload["sha"] == "abc1234"
    assert "abc1234" in payload["comment"]


def test_board_close_sha_rejects_invalid_value() -> None:
    parser = board_cli._build_parser("fractalpus board")
    args = parser.parse_args(["close", "--issue", "1", "--sha", "not-a-sha", "--dry-run"])
    with pytest.raises(ValueError, match="Invalid commit SHA"):
        board_cli.cmd_close(args)
