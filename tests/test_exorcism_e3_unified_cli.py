"""Behavioral tests for Exorcism E3: Unified ~15-Verb Living CLI (#2225)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_PRIMARY_DOMAINS: tuple[str, ...] = (
    "init",
    "status",
    "doctor",
    "bus",
    "board",
    "ship",
    "hands",
    "memory",
    "evolve",
    "autopilot",
    "config",
    "eval",
    "architect",
    "exorcise",
    "upgrade",
)

FORBIDDEN_DEFAULT_HELP_CLUTTER: tuple[str, ...] = (
    "v3-status",
    "v3-doctor",
    "gh-gauntlet",
    "gh-browser-farm",
    "stigmergic-board",
    "supervisor-daemon",
    "autophagy-bot",
)


def _run_cli(
    *args: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.pop("FRACTALPUS_CLI_DEPRECATION_HINTS", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )


def _extract_listed_primary_verbs(help_text: str) -> list[str]:
    """Extract indented command names from the grouped domain sections of root --help."""
    verbs: list[str] = []
    in_options = False
    for line in help_text.splitlines():
        if line.strip().startswith("options:"):
            in_options = True
            continue
        if in_options:
            continue
        m = re.match(r"^  ([a-z][a-z0-9-]*)\s{2,}\S", line)
        if m:
            verbs.append(m.group(1))
    return verbs


def test_default_help_is_clean_grouped_and_bounded() -> None:
    import fractalpus.cli as fcli
    from fractalpus._paths import load_plugin_script

    scli = load_plugin_script("fractalpus_cli")

    proc = _run_cli("--help")
    assert proc.returncode == 0, proc.stderr

    for help_text in (
        proc.stdout,
        fcli.build_parser().format_help(),
        scli.build_parser().format_help(),
    ):
        verbs = _extract_listed_primary_verbs(help_text)
        assert len(verbs) <= 15
        for domain in EXPECTED_PRIMARY_DOMAINS:
            assert domain in verbs, f"Missing primary domain {domain!r} in default help"
        for clutter in FORBIDDEN_DEFAULT_HELP_CLUTTER:
            assert clutter not in help_text, f"Legacy clutter {clutter!r} leaked into default help"
        assert "--help --all" in help_text
        # Ensure argparse did not dump a giant `{a,b,c,...}` usage wall
        assert "{architect," not in help_text


@pytest.mark.parametrize("flags", [("--help", "--all"), ("--all", "--help"), ("-h", "--all")])
def test_help_all_exposes_primary_and_legacy_catalog(flags: tuple[str, ...]) -> None:
    proc = _run_cli(*flags)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    for domain in EXPECTED_PRIMARY_DOMAINS:
        assert domain in out
    for legacy in ("v3-status", "v3-doctor", "gh-gauntlet", "supervisor-daemon", "stigmergic-board", "models"):
        assert legacy in out
    assert "fractalpus status v3-status" in out
    assert "fractalpus config models" in out
    assert "fractalpus hands gauntlet" in out


def test_config_help_and_no_args_display_subcommands() -> None:
    for argv in (("config", "--help"), ("config",)):
        proc = _run_cli(*argv)
        assert proc.returncode == 0, proc.stderr
        for sub in ("models", "gear", "preset", "route", "topology", "jev"):
            assert sub in proc.stdout


@pytest.mark.parametrize(
    "argv",
    [
        ("config", "models", "--help"),
        ("config", "gear", "--help"),
        ("hands", "gauntlet", "--help"),
        ("hands", "gh-gauntlet", "--help"),
        ("ship", "train", "--help"),
        ("ship", "ci-local", "--help"),
        ("ship", "worktree", "--help"),
        ("memory", "graveyard", "--help"),
        ("memory", "merkle", "--help"),
        ("memory", "scar", "--help"),
        ("evolve", "rsi", "--help"),
        ("evolve", "elegance", "--help"),
        ("autopilot", "mcp", "--help"),
        ("autopilot", "supervisor-daemon", "--help"),
        ("autopilot", "merge-train", "--help"),
        ("doctor", "capabilities", "--help"),
        ("doctor", "vitals", "--help"),
        ("doctor", "--all", "--help"),
        ("bus", "auction", "--help"),
        ("board", "team", "--help"),
        ("eval", "benchmark", "--help"),
        ("init", "onboard", "--help"),
        ("init", "stack-profile", "--help"),
    ],
)
def test_nested_domain_routing_help_exits_zero(argv: tuple[str, ...]) -> None:
    proc = _run_cli(*argv)
    assert proc.returncode == 0, f"{argv} failed (rc={proc.returncode}): {proc.stderr}"
    assert proc.stdout.strip() or proc.stderr.strip()


def test_nested_and_native_json_commands_succeed_cleanly() -> None:
    # Nested status v3-status --json
    proc_v3 = _run_cli("status", "v3-status", "--json")
    assert proc_v3.returncode == 0, proc_v3.stderr
    data_v3 = json.loads(proc_v3.stdout)
    assert isinstance(data_v3, dict)
    assert proc_v3.stderr.strip() == ""

    # Native hands status --json preserved
    proc_hands = _run_cli("hands", "status", "--no-cdp-probe", "--json")
    assert proc_hands.returncode == 0, proc_hands.stderr
    data_hands = json.loads(proc_hands.stdout)
    assert isinstance(data_hands, dict)

    # Native evolve status --json preserved
    proc_evolve = _run_cli("evolve", "status", "--json")
    assert proc_evolve.returncode == 0, proc_evolve.stderr
    data_evolve = json.loads(proc_evolve.stdout)
    assert isinstance(data_evolve, dict)
    assert "active_rules_count" in data_evolve


def test_legacy_hidden_aliases_and_opt_in_deprecation_hints() -> None:
    # Default: zero extra stderr output, valid JSON on stdout
    proc_default = _run_cli("v3-status", "--json")
    assert proc_default.returncode == 0, proc_default.stderr
    data_default = json.loads(proc_default.stdout)
    assert isinstance(data_default, dict)
    assert proc_default.stderr.strip() == ""

    # Opt-in FRACTALPUS_CLI_DEPRECATION_HINTS=1: stderr-only hint, stdout JSON unpolluted
    proc_hint = _run_cli(
        "v3-status",
        "--json",
        extra_env={"FRACTALPUS_CLI_DEPRECATION_HINTS": "1"},
    )
    assert proc_hint.returncode == 0, proc_hint.stderr
    data_hint = json.loads(proc_hint.stdout)
    assert isinstance(data_hint, dict)
    assert "fractalpus status v3-status" in proc_hint.stderr
    assert "deprecated alias" in proc_hint.stderr

    # Canonical nested invocation does NOT emit deprecation hint even when env is set
    proc_nested = _run_cli(
        "status",
        "v3-status",
        "--json",
        extra_env={"FRACTALPUS_CLI_DEPRECATION_HINTS": "1"},
    )
    assert proc_nested.returncode == 0, proc_nested.stderr
    assert json.loads(proc_nested.stdout)
    assert "deprecated alias" not in proc_nested.stderr


@pytest.mark.parametrize(
    "legacy_cmd",
    ["models", "cul", "graveyard", "train", "ci-local", "gh-gauntlet"],
)
def test_legacy_top_level_aliases_execute_identically(legacy_cmd: str) -> None:
    proc = _run_cli(legacy_cmd, "--help")
    assert proc.returncode == 0, f"legacy {legacy_cmd!r} failed: {proc.stderr}"


def test_metadata_api_discovery_and_portals_parser_regression() -> None:
    import fractalpus.cli as fcli
    import fractalpus.commands as cmds
    from fractalpus.commands.domain_router import (
        get_all_cli_commands,
        get_primary_cli_domains,
    )

    # Regression: fractalpus.cli.build_parser() previously raised NameError on portals_parser
    parser = fcli.build_parser()
    assert parser is not None
    assert "evolve" in parser.format_help()

    # Command discovery must have zero errors
    cmds.discover_commands()
    assert cmds.get_discovery_errors() == []

    # Primary domains contract
    domains = get_primary_cli_domains()
    assert 1 <= len(domains) <= 15
    assert domains == cmds.get_primary_cli_domains()
    domain_names = {d["name"] for d in domains}
    assert set(EXPECTED_PRIMARY_DOMAINS).issubset(domain_names)
    for d in domains:
        assert isinstance(d["name"], str) and d["name"]
        assert isinstance(d["group"], str) and d["group"]
        assert isinstance(d["summary"], str) and d["summary"]
        assert isinstance(d["subcommands"], list)
        assert isinstance(d["legacy_aliases"], list)

    # Full catalog contract
    all_cmds = get_all_cli_commands()
    assert all_cmds == cmds.get_all_cli_commands()
    by_name = {c["name"]: c for c in all_cmds}
    for domain in EXPECTED_PRIMARY_DOMAINS:
        entry = by_name[domain]
        assert entry["primary"] is True
        assert entry["hidden"] is False
        assert entry["domain"] == domain
        assert entry["preferred"] == f"fractalpus {domain}"

    for legacy, expected_domain in (
        ("v3-status", "status"),
        ("models", "config"),
        ("gh-gauntlet", "hands"),
        ("graveyard", "memory"),
        ("train", "ship"),
        ("rsi", "evolve"),
        ("supervisor-daemon", "autopilot"),
    ):
        entry = by_name[legacy]
        assert entry["primary"] is False
        assert entry["hidden"] is True
        assert entry["domain"] == expected_domain
        assert entry["preferred"].startswith(f"fractalpus {expected_domain}")
        assert isinstance(entry["aliases"], list)
