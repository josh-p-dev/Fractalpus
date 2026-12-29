"""Tests for the cellular CLI command ``fractalpus frontier-persona-chemistry``."""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CMD_MODULE_PATH = (
    REPO_ROOT / "fractalpus" / "commands" / "frontier_persona_chemistry_cmd.py"
)
ORGAN_ID = "fractalpus.commands.frontier_persona_chemistry_cmd"
CONSUMER_ID = "fractalpus.cli"
ENGINE_MODULE = "fractalpus.map_elites.psychometric_persona_space"
EXPECTED_SUBCOMMANDS = ["list-32", "score-dyad", "race", "verify", "status"]


def _engine_available() -> bool:
    try:
        return importlib.util.find_spec(ENGINE_MODULE) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _build_parser() -> argparse.ArgumentParser:
    from fractalpus.commands.frontier_persona_chemistry_cmd import register_parser

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    register_parser(subparsers)
    return parser


def _invoke_in_process(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any]]:
    from fractalpus.commands.frontier_persona_chemistry_cmd import (
        cmd_frontier_persona_chemistry,
    )

    parser = _build_parser()
    args = parser.parse_args(["frontier-persona-chemistry", *argv])
    rc = cmd_frontier_persona_chemistry(args)
    captured = capsys.readouterr()
    assert captured.out.strip(), f"Expected JSON stdout for argv={argv}, stderr={captured.err!r}"
    payload = json.loads(captured.out)
    assert isinstance(payload, dict)
    return rc, payload


def _assert_telemetry_contract(payload: dict[str, Any]) -> None:
    assert "telemetry_contract" in payload
    tc = payload["telemetry_contract"]
    assert isinstance(tc, dict)

    dc = tc["decision_contract"]
    assert dc["schema_version"] == "DecisionContractV1"
    assert dc["producer_id"] == ORGAN_ID
    assert dc["identified_consumer"] == CONSUMER_ID
    assert dc["default_on"] is True
    assert dc["activation_mechanism"].startswith(
        "cli:fractalpus frontier-persona-chemistry "
    )

    de = tc["decision_effect"]
    assert de["schema_version"] == "DecisionEffectV1"
    assert de["producer_id"] == ORGAN_ID
    assert de["claimed_state"] in {"INVOKED", "EFFECTIVE"}
    assert de["provenance"] == "live_execution"
    assert de["crash_count"] == 0

    delta = de["behavioral_delta"]
    assert isinstance(delta, dict)
    for key in ("changed", "before", "after", "receipt_id"):
        assert key in delta


def test_command_spec_discovery_and_parser_registration() -> None:
    from fractalpus.commands import discover_commands, get_command_spec
    from fractalpus.commands.frontier_persona_chemistry_cmd import (
        cmd_frontier_persona_chemistry,
    )

    discovered = discover_commands()
    assert "frontier-persona-chemistry" in discovered

    spec = get_command_spec("frontier-persona-chemistry")
    assert spec is not None
    assert spec.name == "frontier-persona-chemistry"
    assert spec.group == "frontier"
    assert spec.handler is cmd_frontier_persona_chemistry

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    spec.register_parser(subparsers)

    top_choices = subparsers.choices
    assert "frontier-persona-chemistry" in top_choices
    cmd_parser = top_choices["frontier-persona-chemistry"]

    nested_subparsers = [
        action
        for action in cmd_parser._actions
        if isinstance(action, argparse._SubParsersAction)
    ]
    assert len(nested_subparsers) == 1
    assert set(EXPECTED_SUBCOMMANDS).issubset(set(nested_subparsers[0].choices.keys()))


def test_ast_static_reachability_to_engine_module() -> None:
    source = CMD_MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(CMD_MODULE_PATH))

    found = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported_names = {alias.name for alias in node.names}
            if (
                node.module == "fractalpus.map_elites"
                and "psychometric_persona_space" in imported_names
            ):
                found = True
                break
            if node.module == ENGINE_MODULE:
                found = True
                break
    assert found, (
        "Expected an ast.ImportFrom node referencing "
        "fractalpus.map_elites.psychometric_persona_space"
    )


def test_status_json_in_process(capsys: pytest.CaptureFixture[str]) -> None:
    rc, payload = _invoke_in_process(["status", "--json"], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["command"] == "status"
    assert payload["organ_id"] == ORGAN_ID
    assert payload["engine_module"] == ENGINE_MODULE
    assert isinstance(payload["available"], bool)
    assert payload["subcommands"] == EXPECTED_SUBCOMMANDS
    assert payload["schema_version"] == "1.0"
    _assert_telemetry_contract(payload)


def test_status_json_root_flag_order(capsys: pytest.CaptureFixture[str]) -> None:
    rc, payload = _invoke_in_process(["--json", "status"], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["command"] == "status"
    assert payload["organ_id"] == ORGAN_ID
    assert payload["engine_module"] == ENGINE_MODULE
    assert isinstance(payload["available"], bool)
    assert payload["subcommands"] == EXPECTED_SUBCOMMANDS
    assert payload["schema_version"] == "1.0"
    _assert_telemetry_contract(payload)


def test_status_json_subprocess() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "frontier-persona-chemistry",
            "status",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "status"
    assert payload["organ_id"] == ORGAN_ID
    assert payload["engine_module"] == ENGINE_MODULE
    assert isinstance(payload["available"], bool)
    assert payload["subcommands"] == EXPECTED_SUBCOMMANDS
    assert payload["schema_version"] == "1.0"
    _assert_telemetry_contract(payload)


@pytest.mark.parametrize(
    ("argv", "expected_command"),
    [
        (["race", "--seed", "-1", "--json"], "race"),
        (["race", "--max-rounds", "0", "--json"], "race"),
        (["race", "--delta", "0.0", "--json"], "race"),
        (["race", "--delta", "1.0", "--json"], "race"),
        (["race", "--max-false-accept-rate", "0.0", "--json"], "race"),
        (["race", "--max-false-accept-rate", "1.5", "--json"], "race"),
        (["race", "--dyad", "O+C+E-A-N-", "--json"], "race"),
        (["race", "--dyad=->O+C+E+A-N-", "--json"], "race"),
        (["race", "--dyad", "O+C+E-A-N-->", "--json"], "race"),
        (["race", "--dyad", "A->B->C", "--json"], "race"),
        (["race", "--task-family", "   ", "--json"], "race"),
        (["score-dyad", "--builder", "  ", "--json"], "score-dyad"),
        (["score-dyad", "--verifier", "", "--json"], "score-dyad"),
        (["score-dyad", "--task-family", "   ", "--json"], "score-dyad"),
        (["verify", "--seed", "-5", "--json"], "verify"),
        (["verify", "--max-rounds", "0", "--json"], "verify"),
    ],
)
def test_argument_validation_errors(
    argv: list[str],
    expected_command: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, payload = _invoke_in_process(argv, capsys)
    assert rc == 2
    assert payload["ok"] is False
    assert payload["command"] == expected_command
    assert payload["error_type"] == "ValueError"
    _assert_telemetry_contract(payload)


@pytest.mark.skipif(
    _engine_available(),
    reason="Only runs when core engine is absent",
)
def test_list_32_when_engine_absent(capsys: pytest.CaptureFixture[str]) -> None:
    rc, payload = _invoke_in_process(["list-32", "--json"], capsys)
    assert rc == 2
    assert payload["ok"] is False
    assert payload["available"] is False
    assert payload["error_type"] == "ModuleUnavailable"
    _assert_telemetry_contract(payload)


@pytest.mark.skipif(
    not _engine_available(),
    reason=(
        "Core engine psychometric_persona_space not present on isolated CLI branch"
    ),
)
def test_live_list_32_and_filter_builder_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, payload = _invoke_in_process(["list-32", "--json"], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["command"] == "list-32"
    assert payload["count"] == 32
    assert len(payload["personas"]) == 32
    _assert_telemetry_contract(payload)

    rc_filt, payload_filt = _invoke_in_process(
        ["list-32", "--filter-builder-only", "--json"], capsys
    )
    assert rc_filt == 0
    assert payload_filt["ok"] is True
    assert payload_filt["count"] == len(payload_filt["personas"])
    assert payload_filt["count"] > 0
    assert all(p["builder_eligible"] is True for p in payload_filt["personas"])
    _assert_telemetry_contract(payload_filt)


@pytest.mark.skipif(
    not _engine_available(),
    reason=(
        "Core engine psychometric_persona_space not present on isolated CLI branch"
    ),
)
def test_live_score_dyad_custom_domain(capsys: pytest.CaptureFixture[str]) -> None:
    rc, payload = _invoke_in_process(
        [
            "score-dyad",
            "--builder",
            "O+C+E-A-N-",
            "--verifier",
            "O+C+E+A-N-",
            "--task-family",
            "custom_domain",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert payload["ok"] is True
    assert payload["command"] == "score-dyad"
    assert isinstance(payload["score"], dict)
    _assert_telemetry_contract(payload)


@pytest.mark.skipif(
    not _engine_available(),
    reason=(
        "Core engine psychometric_persona_space not present on isolated CLI branch"
    ),
)
def test_live_race_receipt(capsys: pytest.CaptureFixture[str]) -> None:
    rc, payload = _invoke_in_process(
        ["race", "--max-rounds", "40", "--seed", "42", "--json"], capsys
    )
    assert rc == 0
    assert payload["ok"] is True
    assert payload["command"] == "race"
    assert isinstance(payload["receipt"], dict)
    assert payload["receipt"].get("receipt_hash")
    _assert_telemetry_contract(payload)


@pytest.mark.skipif(
    not _engine_available(),
    reason=(
        "Core engine psychometric_persona_space not present on isolated CLI branch"
    ),
)
def test_live_verify_fail_on_violation(capsys: pytest.CaptureFixture[str]) -> None:
    rc, payload = _invoke_in_process(
        ["verify", "--json", "--fail-on-violation"], capsys
    )
    assert rc == 0
    assert payload["ok"] is True
    assert payload["command"] == "verify"
    assert isinstance(payload["report"], dict)
    assert payload["report"].get("ok") is True
    _assert_telemetry_contract(payload)
