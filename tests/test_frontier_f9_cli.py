"""Cellular discovery and live subprocess CLI tests for ``fractalpus frontier-acd``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

from fractalpus.commands import discover_commands
from fractalpus.commands.frontier_acd_forge_cmd import COMMAND_SPEC, register_parser


def _run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "frontier-acd", *cli_args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_cellular_discovery_and_parser_registration() -> None:
    """``frontier-acd`` is auto-discovered via discover_commands() with all 5 subcommands."""
    commands = discover_commands()
    assert "frontier-acd" in commands
    assert commands["frontier-acd"].name == COMMAND_SPEC.name

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="cmd")
    register_parser(subparsers)

    for subcmd in ("explore", "forge", "evaluate", "verify", "status"):
        ns = parser.parse_args(["frontier-acd", subcmd, "--json"])
        assert ns.facd_cmd == subcmd
        assert ns.json is True


def test_cli_status_explore_forge_evaluate_and_verify(tmp_path: Path) -> None:
    """Live subprocess execution of status, explore, forge, evaluate (pass + leakage fail), and verify."""
    state_dir = str(tmp_path / "cli_state")

    # 1. status --json
    r_status = _run_cli("status", "--state-dir", state_dir, "--json")
    assert r_status.returncode == 0, r_status.stderr
    status_payload = json.loads(r_status.stdout)
    assert status_payload["ok"] is True
    assert status_payload["available"] is True
    assert status_payload["command"] == "status"

    # 2. explore --count 6 --seed 42 --json
    tasks_file = tmp_path / "explored_tasks.json"
    r_explore = _run_cli(
        "explore",
        "--count",
        "6",
        "--seed",
        "42",
        "--state-dir",
        state_dir,
        "--out",
        str(tasks_file),
        "--json",
    )
    assert r_explore.returncode == 0, r_explore.stderr
    explore_payload = json.loads(r_explore.stdout)
    assert explore_payload["ok"] is True
    assert explore_payload["count"] == 6
    assert tasks_file.is_file()

    # 3. forge --seed 42 --json (also exercises >300-byte inline JSON path guard)
    inline_tasks_json = json.dumps(explore_payload["tasks"])
    assert len(inline_tasks_json) > 300
    r_forge = _run_cli(
        "forge",
        "--tasks-json",
        inline_tasks_json,
        "--seed",
        "42",
        "--state-dir",
        state_dir,
        "--json",
    )
    assert r_forge.returncode == 0, r_forge.stderr
    forge_payload = json.loads(r_forge.stdout)
    assert forge_payload["ok"] is True
    assert forge_payload["skill"]["schema_version"] == "SkillArtifactV1"

    # 4. evaluate --seed 42 --json -> exit 0, ADMITTED
    r_eval_ok = _run_cli("evaluate", "--seed", "42", "--state-dir", state_dir, "--json")
    assert r_eval_ok.returncode == 0, r_eval_ok.stderr
    eval_ok_payload = json.loads(r_eval_ok.stdout)
    assert eval_ok_payload["ok"] is True
    assert eval_ok_payload["verdict"] == "ADMITTED"
    assert eval_ok_payload["admitted"] is True

    # 5. evaluate --inject-leakage --seed 42 --json -> exit 1, REJECTED, train_holdout_leakage
    r_eval_leak = _run_cli(
        "evaluate",
        "--inject-leakage",
        "--seed",
        "42",
        "--state-dir",
        str(tmp_path / "leak_state"),
        "--json",
    )
    assert r_eval_leak.returncode == 1
    eval_leak_payload = json.loads(r_eval_leak.stdout)
    assert eval_leak_payload["ok"] is False
    assert eval_leak_payload["verdict"] == "REJECTED"
    assert eval_leak_payload["violation_type"] == "train_holdout_leakage"

    # 6. verify --json --fail-on-violation -> exit 0, ok == True, violations == []
    r_verify = _run_cli(
        "verify",
        "--seed",
        "42",
        "--work-dir",
        str(tmp_path / "verify_work"),
        "--fail-on-violation",
        "--json",
    )
    assert r_verify.returncode == 0, r_verify.stderr
    verify_payload = json.loads(r_verify.stdout)
    assert verify_payload["ok"] is True
    assert verify_payload["violations"] == []
