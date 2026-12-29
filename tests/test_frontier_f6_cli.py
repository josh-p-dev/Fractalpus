"""Behavioral and E2E tests for ``fractalpus frontier-egraph`` CLI (Frontier F6).

Covers:
1. Self-registration via ``COMMAND_SPEC`` and ``fractalpus.commands`` discovery.
2. ``status --json`` direct handler call and live subprocess execution.
3. ``DecisionContractV1`` and ``DecisionEffectV1`` telemetry contract invariants
   across ``status``, ``saturate``, ``optimize``, and ``verify`` payloads.
4. Invalid argument validation returning exit code ``2``.
5. Real end-to-end execution of ``saturate``, ``optimize``, and ``verify``
   against ``fractalpus.frontier.egraph_dag_optimizer``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_command_spec, register_all_commands
from fractalpus.commands import frontier_egraph_cmd

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_ORGAN_ID = "fractalpus.commands.frontier_egraph_cmd"
EXPECTED_ENGINE_ORGAN_ID = "fractalpus.frontier.egraph_dag_optimizer"
EXPECTED_CONSUMER_ID = "fractalpus.cli"
EXPECTED_SUBCOMMANDS = ["saturate", "optimize", "verify", "status"]

_ENGINE_AVAILABLE = importlib.util.find_spec(EXPECTED_ENGINE_ORGAN_ID) is not None
_REQUIRES_ENGINE = pytest.mark.skipif(
    not _ENGINE_AVAILABLE,
    reason="egraph engine unavailable",
)


def _build_command_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    frontier_egraph_cmd.register_parser(subparsers)
    return parser


def _invoke_handler(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, str, str]:
    parser = _build_command_parser()
    args = parser.parse_args(["frontier-egraph", *argv])
    rc = frontier_egraph_cmd.cmd_frontier_egraph(args)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _run_cli_subprocess(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "frontier-egraph", *argv],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_telemetry_contract(payload: dict[str, Any], *, expected_phase: str | None = None) -> None:
    assert "telemetry_contract" in payload, f"Missing telemetry_contract in keys={sorted(payload)}"
    tc = payload["telemetry_contract"]
    assert isinstance(tc, dict)

    dc = tc["decision_contract"]
    assert dc["schema_version"] == "DecisionContractV1"
    assert dc["producer_id"] == EXPECTED_ORGAN_ID
    assert dc["identified_consumer"] == EXPECTED_CONSUMER_ID
    assert dc["default_on"] is True
    assert isinstance(dc["activation_mechanism"], str)
    assert dc["activation_mechanism"].startswith("cli:fractalpus frontier-egraph ")
    if expected_phase is not None:
        assert dc["activation_mechanism"] == f"cli:fractalpus frontier-egraph {expected_phase}"

    de = tc["decision_effect"]
    assert de["schema_version"] == "DecisionEffectV1"
    assert de["producer_id"] == EXPECTED_ORGAN_ID
    assert de["provenance"] == "live_execution"
    assert de["claimed_state"] in ("INVOKED", "EFFECTIVE")
    assert de["crash_count"] == 0

    delta = de["behavioral_delta"]
    assert isinstance(delta, dict)
    for key in ("changed", "before", "after", "receipt_id"):
        assert key in delta, f"Missing behavioral_delta.{key}"
    assert isinstance(delta["changed"], bool)


def _build_serialized_dag() -> str:
    from fractalpus.frontier.egraph_dag_optimizer import build_benchmark_dag, dag_to_dict

    return json.dumps(dag_to_dict(build_benchmark_dag("redundant_workflow")), sort_keys=True)


# ---------------------------------------------------------------------------
# 1. Self-registration & parser discovery
# ---------------------------------------------------------------------------


class TestRegistrationAndDiscovery:
    def test_command_spec_metadata_and_callables(self) -> None:
        spec = frontier_egraph_cmd.COMMAND_SPEC
        assert spec.name == "frontier-egraph"
        assert spec.group == "frontier"
        assert callable(spec.register_parser)
        assert callable(spec.handler)

    def test_discovered_by_command_registry_and_register_all(self) -> None:
        registry = discover_commands()
        assert "frontier-egraph" in registry
        spec = get_command_spec("frontier-egraph")
        assert spec is not None
        assert spec.name == "frontier-egraph"
        assert spec.group == "frontier"

        parser = argparse.ArgumentParser(prog="fractalpus")
        subparsers = parser.add_subparsers(dest="command")
        registered = register_all_commands(subparsers)
        assert "frontier-egraph" in registered


# ---------------------------------------------------------------------------
# 2. Status subcommand (direct handler + live subprocess)
# ---------------------------------------------------------------------------


class TestStatusCommand:
    def test_status_direct_handler_returns_contract_payload(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc, out, err = _invoke_handler(capsys, ["status", "--json"])
        assert rc == 0, f"stderr={err}\nstdout={out}"
        data = json.loads(out)
        assert data["ok"] is True
        assert data["command"] == "status"
        assert isinstance(data["available"], bool)
        assert data["supported_subcommands"] == EXPECTED_SUBCOMMANDS
        assert data["organ_id"] == EXPECTED_ORGAN_ID
        assert data["engine_organ_id"] == EXPECTED_ENGINE_ORGAN_ID
        _assert_telemetry_contract(data, expected_phase="status")

    def test_status_subprocess_returns_valid_json_and_telemetry(self) -> None:
        proc = _run_cli_subprocess("status", "--json")
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        data = json.loads(proc.stdout)
        assert data["ok"] is True
        assert data["command"] == "status"
        assert data["supported_subcommands"] == EXPECTED_SUBCOMMANDS
        assert data["organ_id"] == EXPECTED_ORGAN_ID
        assert data["engine_organ_id"] == EXPECTED_ENGINE_ORGAN_ID
        _assert_telemetry_contract(data, expected_phase="status")


# ---------------------------------------------------------------------------
# 3. Invalid argument validation (exit code 2)
# ---------------------------------------------------------------------------


class TestArgumentValidation:
    @pytest.mark.parametrize("subcmd", ["saturate", "optimize"])
    def test_dag_json_and_dag_file_mutually_exclusive(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        subcmd: str,
    ) -> None:
        dag_file = tmp_path / "dag.json"
        dag_file.write_text("{}", encoding="utf-8")
        rc, _out, _err = _invoke_handler(
            capsys,
            [subcmd, "--dag-json", "{}", "--dag-file", str(dag_file), "--json"],
        )
        assert rc == 2

    @pytest.mark.parametrize("subcmd", ["saturate", "optimize"])
    def test_invalid_dag_json_exits_2(
        self,
        capsys: pytest.CaptureFixture[str],
        subcmd: str,
    ) -> None:
        rc, _out, _err = _invoke_handler(
            capsys,
            [subcmd, "--dag-json", "{not-valid-json", "--json"],
        )
        assert rc == 2

    @pytest.mark.parametrize("subcmd", ["saturate", "optimize"])
    def test_missing_dag_file_exits_2(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        subcmd: str,
    ) -> None:
        missing = tmp_path / "does_not_exist.json"
        rc, _out, _err = _invoke_handler(
            capsys,
            [subcmd, "--dag-file", str(missing), "--json"],
        )
        assert rc == 2

    @pytest.mark.parametrize(
        "argv",
        [
            ["saturate", "--max-iterations", "0", "--json"],
            ["saturate", "--max-nodes", "0", "--json"],
            ["optimize", "--max-iterations", "0", "--json"],
            ["optimize", "--max-nodes", "0", "--json"],
            ["optimize", "--vectors", "0", "--json"],
            ["verify", "--vectors", "0", "--json"],
            ["optimize", "--seed", "-1", "--json"],
            ["verify", "--seed", "-1", "--json"],
            ["optimize", "--cost-weight", "-1", "--json"],
            ["optimize", "--latency-weight", "-1", "--json"],
        ],
    )
    def test_numeric_bounds_reject_invalid_values_with_exit_2(
        self,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
    ) -> None:
        rc, _out, _err = _invoke_handler(capsys, argv)
        assert rc == 2


# ---------------------------------------------------------------------------
# 4. Core-dependent real E2E tests
# ---------------------------------------------------------------------------


@_REQUIRES_ENGINE
class TestFrontierEgraphE2E:
    def test_saturate_scenario_redundant_workflow(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc, out, err = _invoke_handler(
            capsys,
            ["saturate", "--scenario", "redundant_workflow", "--json"],
        )
        assert rc == 0, f"stderr={err}\nstdout={out}"
        data = json.loads(out)
        assert "input_hash" in data and isinstance(data["input_hash"], str)
        assert "receipt_hash" in data and isinstance(data["receipt_hash"], str)
        assert "saturated" in data
        assert "rewrites_applied" in data
        _assert_telemetry_contract(data, expected_phase="saturate")

    def test_saturate_dag_json_and_dag_file(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        serialized = _build_serialized_dag()

        rc_json, out_json, err_json = _invoke_handler(
            capsys,
            ["saturate", "--dag-json", serialized, "--json"],
        )
        assert rc_json == 0, f"stderr={err_json}\nstdout={out_json}"
        data_json = json.loads(out_json)
        assert "input_hash" in data_json
        assert "receipt_hash" in data_json
        _assert_telemetry_contract(data_json, expected_phase="saturate")

        dag_file = tmp_path / "redundant_workflow.json"
        dag_file.write_text(serialized, encoding="utf-8")
        rc_file, out_file, err_file = _invoke_handler(
            capsys,
            ["saturate", "--dag-file", str(dag_file), "--json"],
        )
        assert rc_file == 0, f"stderr={err_file}\nstdout={out_file}"
        data_file = json.loads(out_file)
        assert data_file["input_hash"] == data_json["input_hash"]
        assert data_file["receipt_hash"] == data_json["receipt_hash"]
        _assert_telemetry_contract(data_file, expected_phase="saturate")

    def test_optimize_redundant_workflow_is_effective(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc, out, err = _invoke_handler(
            capsys,
            [
                "optimize",
                "--scenario",
                "redundant_workflow",
                "--vectors",
                "32",
                "--seed",
                "7",
                "--json",
            ],
        )
        assert rc == 0, f"stderr={err}\nstdout={out}"
        data = json.loads(out)
        assert data["improved"] is True
        assert data["differential"]["equivalent"] is True
        _assert_telemetry_contract(data, expected_phase="optimize")
        assert data["telemetry_contract"]["decision_effect"]["claimed_state"] == "EFFECTIVE"

    def test_optimize_effect_barrier_preserves_effect_signature(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc, out, err = _invoke_handler(
            capsys,
            [
                "optimize",
                "--scenario",
                "effect_barrier",
                "--vectors",
                "32",
                "--seed",
                "7",
                "--json",
            ],
        )
        assert rc == 0, f"stderr={err}\nstdout={out}"
        data = json.loads(out)
        assert data["extraction"]["effect_signature_after"] == ["charge_card", "send_receipt"]
        assert data["extraction"]["effect_barrier_preserved"] is True
        _assert_telemetry_contract(data, expected_phase="optimize")

    def test_verify_direct_and_subprocess(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        rc, out, err = _invoke_handler(
            capsys,
            ["verify", "--seed", "42", "--vectors", "32", "--fail-on-violation", "--json"],
        )
        assert rc == 0, f"stderr={err}\nstdout={out}"
        data = json.loads(out)
        assert data["ok"] is True
        _assert_telemetry_contract(data, expected_phase="verify")

        proc = _run_cli_subprocess(
            "verify",
            "--seed",
            "42",
            "--vectors",
            "32",
            "--fail-on-violation",
            "--json",
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        sub_data = json.loads(proc.stdout)
        assert sub_data["ok"] is True
        _assert_telemetry_contract(sub_data, expected_phase="verify")
