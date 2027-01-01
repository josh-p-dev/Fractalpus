"""Tests for GA-2 #9070 Live Zero-Dead-Switch CLI Command Reachability Auditor."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.vitals.cli_reachability_auditor import (
    CLICommandSpec,
    audit_cli_command_reachability,
    write_reachability_report,
)
from fractalpus.vitals.zero_shelfware_sweeper import (
    audit_discovered_cli_reachability,
)


def _noop() -> None:
    return None


def test_clean_registry_is_reachable() -> None:
    specs = [
        CLICommandSpec(
            name="status",
            handler=_noop,
            aliases=("st",),
            help_text="Show current status.",
        ),
        CLICommandSpec(
            name="board",
            handler=_noop,
            help_text="Board operations.",
        ),
    ]
    report = audit_cli_command_reachability(
        specs,
        help_entries=["status", "st", "board"],
        require_documentation=True,
    )
    assert report.reachable is True
    assert report.dead_switches == []
    assert report.shadowed_aliases == []
    assert report.orphan_switches == []
    assert report.undocumented_switches == []
    assert report.checked_count == 2


def test_dead_handlers_fail_closed() -> None:
    commands = {
        "ok": _noop,
        "missing": None,
        "bad-str": "not_callable",  # type: ignore[dict-item]
        "bad-int": 42,  # type: ignore[dict-item]
    }
    report = audit_cli_command_reachability(commands)
    assert report.reachable is False
    assert report.dead_switches == ["bad-int", "bad-str", "missing"]
    assert report.checked_count == 4


def test_shadowed_aliases_and_duplicate_names_fail_closed() -> None:
    specs = [
        CLICommandSpec(name="alpha", handler=_noop, aliases=("a", "beta")),
        CLICommandSpec(name="beta", handler=_noop, aliases=("a",)),
        CLICommandSpec(name="alpha", handler=_noop),
    ]
    report = audit_cli_command_reachability(specs)
    assert report.reachable is False
    assert report.shadowed_aliases == ["a", "alpha", "beta"]


def test_orphan_help_entries_and_undocumented_switches() -> None:
    specs = [
        CLICommandSpec(name="run", handler=_noop, help_text="Run command."),
        CLICommandSpec(name="hidden", handler=_noop, help_text=""),
    ]
    report = audit_cli_command_reachability(
        specs,
        help_entries=["run", "ghost-switch"],
        require_documentation=True,
    )
    assert report.reachable is False
    assert report.orphan_switches == ["ghost-switch"]
    assert report.undocumented_switches == ["hidden"]


def test_nested_subcommands_reachability_and_parity() -> None:
    specs = [
        CLICommandSpec(
            name="board",
            handler=_noop,
            help_text="Board group.",
            subcommands=(
                CLICommandSpec(
                    name="list",
                    handler=_noop,
                    aliases=("ls",),
                    help_text="List items.",
                ),
                CLICommandSpec(
                    name="transition",
                    handler=None,
                    help_text="Transition item.",
                ),
            ),
        ),
    ]
    report = audit_cli_command_reachability(
        specs,
        help_entries=["board", "board list", "board ls", "board transition", "board ghost"],
    )
    assert report.reachable is False
    assert report.dead_switches == ["board transition"]
    assert report.orphan_switches == ["board ghost"]
    assert report.checked_count == 3


def test_zero_shelfware_sweeper_wiring() -> None:
    report = audit_discovered_cli_reachability(
        commands=[CLICommandSpec(name="ping", handler=_noop, help_text="Ping.")],
        help_entries=["ping"],
        require_documentation=True,
    )
    assert report.reachable is True
    assert report.checked_count == 1


def test_to_dict_and_write_reachability_report_utf8_no_bom(tmp_path: Path) -> None:
    report = audit_cli_command_reachability(
        [CLICommandSpec(name="check", handler=_noop, help_text="Check.")],
    )
    as_dict = report.to_dict()
    expected_keys = {
        "reachable",
        "dead_switches",
        "shadowed_aliases",
        "orphan_switches",
        "undocumented_switches",
        "checked_count",
        "timestamp_utc",
    }
    assert expected_keys <= set(as_dict)

    out = tmp_path / "reports" / "reachability.json"
    written = write_reachability_report(report, out)
    assert written == out
    raw = out.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    loaded = json.loads(raw.decode("utf-8"))
    assert loaded["reachable"] is True
    assert loaded["checked_count"] == 1
