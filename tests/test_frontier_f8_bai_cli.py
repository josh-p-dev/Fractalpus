"""Behavioral CLI test suite for ``fractalpus frontier-bai`` (Frontier F8).

Tests cover command auto-discovery, lazy import hygiene, input validation,
multi-step state persistence, non-stationary shift-reopen observations,
benchmark/verify execution, and ``DecisionContractV1`` / ``DecisionEffectV1``
organ activation telemetry against the real ``evalue_bai_router`` engine.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.commands import frontier_bai_router_cmd as cli_mod
from fractalpus.octopus_ledger import emitter as ledger_emitter

_DEFAULT_ARMS = [
    {"arm_id": "arm-alpha", "kind": "worker", "unit_cost": 1.0, "expected_latency_ms": 80.0},
    {"arm_id": "arm-beta", "kind": "worker", "unit_cost": 1.2, "expected_latency_ms": 110.0},
]


def _invoke_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    """Run ``frontier-bai`` through its registered parser and handler."""
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    cli_mod.register_parser(subparsers)
    args = parser.parse_args(["frontier-bai", *argv])
    rc = int(cli_mod.cmd_frontier_bai(args))
    captured = capsys.readouterr()
    raw = captured.out.strip() or captured.err.strip()
    payload = json.loads(raw) if raw else {}
    assert isinstance(payload, dict), f"Expected JSON object payload, got: {raw!r}"
    return rc, payload


def _assert_contract_and_effect(payload: dict[str, Any]) -> None:
    """Assert DecisionContractV1 and DecisionEffectV1 envelopes are well-formed."""
    contract = payload.get("decision_contract")
    effect = payload.get("decision_effect")
    assert isinstance(contract, dict)
    assert contract.get("schema_version") == "DecisionContractV1"
    assert contract.get("producer_id") == cli_mod.ORGAN_ID
    assert contract.get("identified_consumer") == cli_mod.CONSUMER_ID
    assert contract.get("default_on") is True

    assert isinstance(effect, dict)
    assert effect.get("schema_version") == "DecisionEffectV1"
    assert effect.get("producer_id") == cli_mod.ORGAN_ID
    assert effect.get("claimed_state") in {"INVOKED", "EFFECTIVE"}
    assert isinstance(effect.get("behavioral_delta"), dict)
    delta = effect["behavioral_delta"]
    assert isinstance(delta.get("changed"), bool)
    assert "before" in delta and "after" in delta and "receipt_id" in delta


def test_command_auto_discovery_and_constants() -> None:
    discovered = discover_commands()
    assert "frontier-bai" in discovered

    spec = get_command_spec("frontier-bai")
    assert spec is not None
    assert spec.group == "frontier"
    assert cli_mod.ORGAN_ID == "fractalpus.commands.frontier_bai_router_cmd"
    assert cli_mod.CONSUMER_ID == "fractalpus.cli"


def test_lazy_import_hygiene_subprocess() -> None:
    code = (
        "import sys; "
        "import fractalpus.commands.frontier_bai_router_cmd; "
        "assert 'fractalpus.arena_v2.evalue_bai_router' not in sys.modules, "
        "'evalue_bai_router was eagerly imported!'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"


def test_status_json_missing_state_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state_file = tmp_path / "missing_bai_state.json"
    rc, payload = _invoke_cli(["status", "--state-file", str(state_file), "--json"], capsys)
    assert rc == 0
    assert payload.get("organ_id") == cli_mod.ORGAN_ID
    assert payload.get("engine_available") is True
    assert payload.get("state_file_exists") is False
    assert "router_status" in payload
    _assert_contract_and_effect(payload)


def test_select_validation_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state_file = tmp_path / "bai_state.json"

    # Missing arms / no state file
    rc, payload = _invoke_cli(["select", "--state-file", str(state_file), "--json"], capsys)
    assert rc == 2
    assert payload.get("ok") is False

    # Invalid --arms-json
    rc, payload = _invoke_cli(
        ["select", "--state-file", str(state_file), "--arms-json", "{not-json", "--json"],
        capsys,
    )
    assert rc == 2
    assert payload.get("ok") is False

    # Invalid --delta values
    for bad_delta in ("0.0", "1.5"):
        rc, payload = _invoke_cli(
            [
                "select",
                "--state-file",
                str(state_file),
                "--arms-json",
                json.dumps(_DEFAULT_ARMS),
                "--delta",
                bad_delta,
                "--json",
            ],
            capsys,
        )
        assert rc == 2
        assert payload.get("ok") is False


def test_select_valid_persists_state_and_returns_decision(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_file = tmp_path / "bai_state.json"
    rc, payload = _invoke_cli(
        [
            "select",
            "--state-file",
            str(state_file),
            "--arms-json",
            json.dumps(_DEFAULT_ARMS),
            "--delta",
            "0.05",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert state_file.is_file()
    _assert_contract_and_effect(payload)

    # Status should now reflect the persisted state file.
    rc_status, status_payload = _invoke_cli(
        ["status", "--state-file", str(state_file), "--json"],
        capsys,
    )
    assert rc_status == 0
    assert status_payload.get("state_file_exists") is True
    assert status_payload.get("router_status") is not None
    _assert_contract_and_effect(status_payload)


def test_observe_validation_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state_file = tmp_path / "bai_state.json"
    arms_json = json.dumps(_DEFAULT_ARMS)

    for bad_reward in ("-0.1", "1.5"):
        rc, payload = _invoke_cli(
            [
                "observe",
                "--state-file",
                str(state_file),
                "--arms-json",
                arms_json,
                "--arm",
                "arm-alpha",
                "--reward",
                bad_reward,
                "--json",
            ],
            capsys,
        )
        assert rc == 2
        assert payload.get("ok") is False

    rc, payload = _invoke_cli(
        [
            "observe",
            "--state-file",
            str(state_file),
            "--arms-json",
            arms_json,
            "--arm",
            "arm-does-not-exist",
            "--reward",
            "0.7",
            "--json",
        ],
        capsys,
    )
    assert rc == 2
    assert payload.get("ok") is False


def test_observe_multistep_persistence_and_shift_reopen(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_file = tmp_path / "bai_persist.json"
    arms_json = json.dumps(_DEFAULT_ARMS)

    # Initialize state via select.
    rc, _ = _invoke_cli(
        ["select", "--state-file", str(state_file), "--arms-json", arms_json, "--json"],
        capsys,
    )
    assert rc == 0
    assert state_file.is_file()

    saw_effective = False
    for _ in range(30):
        rc_a, obs_a = _invoke_cli(
            ["observe", "--state-file", str(state_file), "--arm", "arm-alpha", "--reward", "0.98", "--json"],
            capsys,
        )
        assert rc_a == 0
        _assert_contract_and_effect(obs_a)
        if obs_a["decision_effect"]["claimed_state"] == "EFFECTIVE":
            saw_effective = True

        rc_b, obs_b = _invoke_cli(
            ["observe", "--state-file", str(state_file), "--arm", "arm-beta", "--reward", "0.02", "--json"],
            capsys,
        )
        assert rc_b == 0
        _assert_contract_and_effect(obs_b)
        if obs_b["decision_effect"]["claimed_state"] == "EFFECTIVE":
            saw_effective = True

    assert saw_effective, "Expected at least one observe step to transition claimed_state to EFFECTIVE"

    # Non-stationary shifting means: flip rewards repeatedly without crashing.
    last_receipt: dict[str, Any] = {}
    for _ in range(20):
        rc_flip, obs_flip = _invoke_cli(
            ["observe", "--state-file", str(state_file), "--arm", "arm-alpha", "--reward", "0.01", "--json"],
            capsys,
        )
        assert rc_flip == 0
        _assert_contract_and_effect(obs_flip)
        last_receipt = obs_flip

    assert last_receipt, "Expected structured observation receipt after reward shift"


def test_benchmark_and_verify_json(capsys: pytest.CaptureFixture[str]) -> None:
    rc_bench, bench = _invoke_cli(["benchmark", "--runs", "20", "--seed", "42", "--json"], capsys)
    assert rc_bench == 0
    assert bench.get("ok") is True
    assert isinstance(bench.get("result"), dict)
    _assert_contract_and_effect(bench)

    rc_ver, ver = _invoke_cli(
        ["verify", "--fail-on-violation", "--runs", "20", "--seed", "42", "--json"],
        capsys,
    )
    assert rc_ver == 0
    assert ver.get("ok") is True
    assert isinstance(ver.get("digest_sha256"), str) and len(ver["digest_sha256"]) > 0
    assert isinstance(ver.get("verification"), dict)
    _assert_contract_and_effect(ver)


def test_organ_activation_telemetry_emitted_on_all_subcommands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []

    def _capture(organ_id: str, **kwargs: Any) -> None:
        calls.append({"organ_id": organ_id, **kwargs})

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _capture)

    state_file = tmp_path / "bai_telemetry.json"
    arms_json = json.dumps(_DEFAULT_ARMS)

    _invoke_cli(["status", "--state-file", str(state_file), "--json"], capsys)
    _invoke_cli(["select", "--state-file", str(state_file), "--arms-json", arms_json, "--json"], capsys)
    _invoke_cli(
        ["observe", "--state-file", str(state_file), "--arm", "arm-alpha", "--reward", "0.85", "--json"],
        capsys,
    )
    _invoke_cli(["benchmark", "--runs", "20", "--seed", "42", "--json"], capsys)
    _invoke_cli(["verify", "--runs", "20", "--seed", "42", "--json"], capsys)

    phases = {str(c.get("phase", "")) for c in calls}
    assert {"status", "select", "observe", "benchmark", "verify"}.issubset(phases)
    for call in calls:
        assert call["organ_id"] == cli_mod.ORGAN_ID
        assert call.get("invoked") is True
        dc = call.get("decision_contract")
        de = call.get("decision_effect")
        assert isinstance(dc, dict) and dc.get("schema_version") == "DecisionContractV1"
        assert isinstance(de, dict) and de.get("schema_version") == "DecisionEffectV1"
        assert isinstance(de.get("behavioral_delta"), dict)
