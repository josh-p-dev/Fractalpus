"""Behavioral tests for ``fractalpus frontier-quorum`` CLI (Frontier F10).

Covers:
- CLI auto-discovery (``--help`` and ``status --json``)
- ``fuse --demo --json`` and ``fuse --input-json`` (both inline JSON and file path)
  with graceful exit-code-1 structured error handling when the sibling organ is absent
- ``plan-horizon --demo --json`` and ``--compare-horizons`` monotonicity (H1 <= H2 <= H3)
  with graceful exit-code-1 structured error handling when the sibling organ is absent
- ``verify --json --fail-on-violation`` pass, simulated violation, and missing-organ fail-closed
- Organ activation emission via ``record_organ_activation`` with ``DecisionContractV1``
  and ``DecisionEffectV1`` containing ``behavioral_delta``
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import math
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CMD_MODULE = "fractalpus.commands.frontier_quorum_fusion_cmd"
MOD_FUSION = "fractalpus.epistemic_calibration.conformal_quorum_fusion"
MOD_VOI = "fractalpus.voi_planner.budgeted_multi_horizon_voi"
ORGAN_ID = "fractalpus.commands.frontier_quorum_fusion_cmd"
EXPECTED_SUBCOMMANDS = {"fuse", "plan-horizon", "verify", "status"}
VALID_DECISIONS = {"act", "escalate", "hold"}


def _module_present(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _parse_json_stdout(stdout: str) -> dict[str, Any]:
    text = stdout.strip()
    assert text, "Expected JSON output on stdout, got empty string."
    data = json.loads(text)
    assert isinstance(data, dict), f"Expected JSON object on stdout, got {type(data).__name__}"
    return data


def _extract_receipt(payload: dict[str, Any], schema_version: str) -> dict[str, Any]:
    if payload.get("schema_version") == schema_version:
        return payload
    for key in ("receipt", "result", "data"):
        nested = payload.get(key)
        if isinstance(nested, dict) and nested.get("schema_version") == schema_version:
            return nested
    return payload


def _extract_horizon_value(entry: Any) -> float:
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return float(entry)
    if isinstance(entry, dict):
        for key in (
            "expected_value",
            "expected_net_value",
            "root_value",
            "optimal_value",
            "value",
            "net_value",
            "voi_value",
        ):
            val = entry.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    raise AssertionError(f"Could not extract numeric horizon value from: {entry!r}")


def _extract_horizons_map(payload: dict[str, Any]) -> dict[int, float]:
    candidates: list[Any] = [payload]
    for key in ("horizons", "comparison", "by_horizon", "results", "receipts"):
        val = payload.get(key)
        if isinstance(val, (dict, list)):
            candidates.append(val)

    for cand in candidates:
        extracted: dict[int, float] = {}
        if isinstance(cand, dict):
            for k, v in cand.items():
                ks = str(k).strip().lower()
                if ks in {"1", "h1", "horizon_1"}:
                    extracted[1] = _extract_horizon_value(v)
                elif ks in {"2", "h2", "horizon_2"}:
                    extracted[2] = _extract_horizon_value(v)
                elif ks in {"3", "h3", "horizon_3"}:
                    extracted[3] = _extract_horizon_value(v)
        elif isinstance(cand, list):
            for item in cand:
                if isinstance(item, dict) and "horizon" in item:
                    h = int(item["horizon"])
                    if h in (1, 2, 3):
                        extracted[h] = _extract_horizon_value(item)
        if {1, 2, 3}.issubset(extracted.keys()):
            return extracted

    raise AssertionError(f"Could not locate H1/H2/H3 values in payload keys: {sorted(payload.keys())}")


def _install_activation_spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _spy_record(producer_id: str, **kwargs: Any) -> None:
        calls.append({"producer_id": producer_id, **kwargs})

    emitter_mod = types.ModuleType("fractalpus.octopus_ledger.emitter")
    emitter_mod.record_organ_activation = _spy_record  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.octopus_ledger.emitter", emitter_mod)
    return calls


def _block_module_import(monkeypatch: pytest.MonkeyPatch, module_name: str) -> None:
    real_import = importlib.import_module

    def _patched_import(name: str, package: str | None = None) -> Any:
        if name == module_name:
            raise ModuleNotFoundError(f"Simulated missing module: {module_name}")
        return real_import(name, package=package)

    monkeypatch.setitem(sys.modules, module_name, None)  # type: ignore[arg-type]
    monkeypatch.setattr(importlib, "import_module", _patched_import)


def _assert_unavailable_json(payload: dict[str, Any], raw_stdout: str) -> None:
    assert "Traceback" not in raw_stdout
    assert payload.get("ok") is False or payload.get("available") is False or "error" in payload
    assert payload.get("error") or payload.get("error_type") or payload.get("available") is False


def _assert_valid_activation_call(call: dict[str, Any], *, expected_phase: str) -> None:
    assert call["producer_id"] == ORGAN_ID
    assert call.get("phase") == expected_phase
    assert call.get("invoked") is True

    contract = call.get("decision_contract")
    assert isinstance(contract, dict)
    assert contract.get("schema_version") == "DecisionContractV1"
    assert contract.get("producer_id") == ORGAN_ID
    assert contract.get("identified_consumer") == "fractalpus.cli"
    assert contract.get("default_on") is True

    effect = call.get("decision_effect")
    assert isinstance(effect, dict)
    assert effect.get("schema_version") == "DecisionEffectV1"
    assert effect.get("producer_id") == ORGAN_ID
    assert effect.get("provenance") == "live_execution"
    delta = effect.get("behavioral_delta")
    assert isinstance(delta, dict)
    assert "changed" in delta
    assert "before" in delta
    assert "after" in delta
    assert "receipt_id" in delta


def _assert_fusion_receipt_valid(receipt: dict[str, Any]) -> None:
    assert receipt.get("schema_version") == "QuorumFusionReceiptV1"
    assert receipt.get("decision") in VALID_DECISIONS

    ess = receipt.get("effective_sample_size")
    assert isinstance(ess, (int, float)) and not isinstance(ess, bool)
    assert math.isfinite(ess) and ess > 0.0

    raw_weights = receipt.get("raw_weights")
    assert isinstance(raw_weights, dict) and len(raw_weights) > 0
    total_weight = sum(float(v) for v in raw_weights.values())
    assert math.isclose(total_weight, 1.0, rel_tol=1e-5, abs_tol=1e-5), (
        f"raw_weights must sum to 1.0, got {total_weight} from {raw_weights}"
    )


def _assert_multi_horizon_receipt_valid(receipt: dict[str, Any], *, budget_ceiling: float | None = None) -> None:
    assert receipt.get("schema_version") == "MultiHorizonVOIPlanReceiptV1"

    gain = receipt.get("lookahead_gain_over_myopic")
    assert isinstance(gain, (int, float)) and not isinstance(gain, bool)
    assert math.isfinite(gain) and gain > 0.0

    max_cost = receipt.get("max_plan_cost")
    assert isinstance(max_cost, (int, float)) and not isinstance(max_cost, bool)
    budget = budget_ceiling if budget_ceiling is not None else receipt.get("budget")
    if isinstance(budget, (int, float)) and not isinstance(budget, bool):
        assert max_cost <= float(budget) + 1e-9, f"max_plan_cost {max_cost} exceeds budget {budget}"


# ---------------------------------------------------------------------------
# 1. CLI Auto-Discovery
# ---------------------------------------------------------------------------


def test_cli_help_discovers_frontier_quorum_subcommands() -> None:
    proc = _run_cli("frontier-quorum", "--help")
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    for sub in EXPECTED_SUBCOMMANDS:
        assert sub in proc.stdout, f"Missing subcommand {sub!r} in --help output:\n{proc.stdout}"


def test_cli_status_json_reports_contract_and_organs() -> None:
    proc = _run_cli("frontier-quorum", "status", "--json")
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    payload = _parse_json_stdout(proc.stdout)

    assert payload.get("command") == "frontier-quorum"
    assert payload.get("organ_id") == ORGAN_ID
    assert set(payload.get("subcommands", [])) == EXPECTED_SUBCOMMANDS

    organs = payload.get("organs")
    assert isinstance(organs, dict)
    assert "conformal_quorum_fusion" in organs
    assert "budgeted_multi_horizon_voi" in organs
    for organ_name in ("conformal_quorum_fusion", "budgeted_multi_horizon_voi"):
        entry = organs[organ_name]
        assert isinstance(entry, dict)
        assert isinstance(entry.get("available"), bool)


# ---------------------------------------------------------------------------
# 2. fuse --demo --json and fuse --input-json
# ---------------------------------------------------------------------------


def test_fuse_demo_json_contract_or_graceful_unavailable() -> None:
    proc = _run_cli("frontier-quorum", "fuse", "--demo", "--json")
    payload = _parse_json_stdout(proc.stdout)

    if _module_present(MOD_FUSION):
        assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
        receipt = _extract_receipt(payload, "QuorumFusionReceiptV1")
        _assert_fusion_receipt_valid(receipt)
        # Canonical demo includes correlated clones; verify clone collapse signal
        raw_weights = receipt["raw_weights"]
        assert receipt["effective_sample_size"] < len(raw_weights) or any(
            float(w) < (1.0 / len(raw_weights)) for w in raw_weights.values()
        )
    else:
        assert proc.returncode == 1, f"Expected exit 1 when organ missing, got {proc.returncode}"
        _assert_unavailable_json(payload, proc.stdout)


def test_fuse_input_json_inline_and_file(tmp_path: Path) -> None:
    sample_payload = {
        "calibration_samples": [
            {"verifier_probs": {"v1": 0.90, "v2": 0.89, "v3": 0.12}, "outcome": 1, "stratum": "default"},
            {"verifier_probs": {"v1": 0.80, "v2": 0.79, "v3": 0.20}, "outcome": 1, "stratum": "default"},
            {"verifier_probs": {"v1": 0.20, "v2": 0.21, "v3": 0.85}, "outcome": 0, "stratum": "default"},
            {"verifier_probs": {"v1": 0.10, "v2": 0.11, "v3": 0.90}, "outcome": 0, "stratum": "default"},
            {"verifier_probs": {"v1": 0.75, "v2": 0.74, "v3": 0.30}, "outcome": 1, "stratum": "default"},
            {"verifier_probs": {"v1": 0.15, "v2": 0.16, "v3": 0.80}, "outcome": 0, "stratum": "default"},
        ],
        "observations": [
            {"verifier_id": "v1", "probability": 0.88, "stratum": "default"},
            {"verifier_id": "v2", "probability": 0.87, "stratum": "default"},
            {"verifier_id": "v3", "probability": 0.15, "stratum": "default"},
        ],
    }
    inline = json.dumps(sample_payload)
    input_file = tmp_path / "quorum_input.json"
    input_file.write_text(inline, encoding="utf-8")

    for source in (inline, str(input_file)):
        proc = _run_cli("frontier-quorum", "fuse", "--input-json", source, "--alpha", "0.1", "--json")
        payload = _parse_json_stdout(proc.stdout)
        if _module_present(MOD_FUSION):
            assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
            receipt = _extract_receipt(payload, "QuorumFusionReceiptV1")
            _assert_fusion_receipt_valid(receipt)
        else:
            assert proc.returncode == 1
            _assert_unavailable_json(payload, proc.stdout)


def test_fuse_unavailable_returns_exit_code_1_and_structured_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cmd = importlib.import_module(CMD_MODULE)
    _install_activation_spy(monkeypatch)
    _block_module_import(monkeypatch, MOD_FUSION)

    rc = cmd.cmd_frontier_quorum(
        _make_args(fq_cmd="fuse", demo=True, input_json=None, alpha=0.1, stratum="default", json=True)
    )
    out = capsys.readouterr().out
    assert rc == 1
    payload = _parse_json_stdout(out)
    _assert_unavailable_json(payload, out)


# ---------------------------------------------------------------------------
# 3. plan-horizon --demo --json and --compare-horizons
# ---------------------------------------------------------------------------


def test_plan_horizon_demo_json_contract_or_graceful_unavailable() -> None:
    proc = _run_cli("frontier-quorum", "plan-horizon", "--demo", "--horizon", "2", "--json")
    payload = _parse_json_stdout(proc.stdout)

    if _module_present(MOD_VOI):
        assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
        receipt = _extract_receipt(payload, "MultiHorizonVOIPlanReceiptV1")
        _assert_multi_horizon_receipt_valid(receipt)
    else:
        assert proc.returncode == 1, f"Expected exit 1 when organ missing, got {proc.returncode}"
        _assert_unavailable_json(payload, proc.stdout)


def test_plan_horizon_compare_horizons_monotonicity() -> None:
    proc = _run_cli(
        "frontier-quorum",
        "plan-horizon",
        "--demo",
        "--compare-horizons",
        "--json",
    )
    payload = _parse_json_stdout(proc.stdout)

    if _module_present(MOD_VOI):
        assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
        horizons = _extract_horizons_map(payload)
        assert horizons[1] <= horizons[2] + 1e-9, f"Expected H1 <= H2, got {horizons}"
        assert horizons[2] <= horizons[3] + 1e-9, f"Expected H2 <= H3, got {horizons}"
    else:
        assert proc.returncode == 1
        _assert_unavailable_json(payload, proc.stdout)


def test_plan_horizon_unavailable_returns_exit_code_1_and_structured_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cmd = importlib.import_module(CMD_MODULE)
    _install_activation_spy(monkeypatch)
    _block_module_import(monkeypatch, MOD_VOI)

    rc = cmd.cmd_frontier_quorum(
        _make_args(
            fq_cmd="plan-horizon",
            demo=True,
            input_json=None,
            horizon=2,
            budget=None,
            risk_aversion=0.0,
            compare_horizons=False,
            json=True,
        )
    )
    out = capsys.readouterr().out
    assert rc == 1
    payload = _parse_json_stdout(out)
    _assert_unavailable_json(payload, out)


# ---------------------------------------------------------------------------
# 4. verify --json --fail-on-violation
# ---------------------------------------------------------------------------


def test_verify_cli_passes_when_present_or_fails_closed_when_absent() -> None:
    proc = _run_cli("frontier-quorum", "verify", "--json", "--fail-on-violation")
    payload = _parse_json_stdout(proc.stdout)

    assert payload.get("schema_version") == "FrontierQuorumVerifyReceiptV1"
    assert isinstance(payload.get("checks"), list)
    assert isinstance(payload.get("violations"), list)
    assert isinstance(payload.get("organs"), dict)

    both_present = _module_present(MOD_FUSION) and _module_present(MOD_VOI)
    if both_present:
        assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
        assert payload.get("passed") is True
        assert payload.get("violations") == []
    else:
        assert proc.returncode == 1, f"Expected fail-closed exit 1, got {proc.returncode}"
        assert payload.get("passed") is False
        assert len(payload.get("violations", [])) > 0


def test_verify_fail_closed_when_fusion_organ_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cmd = importlib.import_module(CMD_MODULE)
    _install_activation_spy(monkeypatch)
    _block_module_import(monkeypatch, MOD_FUSION)

    rc = cmd.cmd_frontier_quorum(_make_args(fq_cmd="verify", fail_on_violation=True, json=True))
    out = capsys.readouterr().out
    payload = _parse_json_stdout(out)

    assert rc == 1
    assert payload.get("schema_version") == "FrontierQuorumVerifyReceiptV1"
    assert payload.get("passed") is False
    assert len(payload.get("violations", [])) > 0


def test_verify_fail_closed_when_voi_organ_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cmd = importlib.import_module(CMD_MODULE)
    _install_activation_spy(monkeypatch)
    _block_module_import(monkeypatch, MOD_VOI)

    rc = cmd.cmd_frontier_quorum(_make_args(fq_cmd="verify", fail_on_violation=True, json=True))
    out = capsys.readouterr().out
    payload = _parse_json_stdout(out)

    assert rc == 1
    assert payload.get("schema_version") == "FrontierQuorumVerifyReceiptV1"
    assert payload.get("passed") is False
    assert len(payload.get("violations", [])) > 0


def test_verify_returns_exit_code_1_on_simulated_check_violation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cmd = importlib.import_module(CMD_MODULE)
    _install_activation_spy(monkeypatch)

    fake_fusion = types.ModuleType(MOD_FUSION)
    fake_fusion.run_canonical_clone_invariance_check = lambda: {  # type: ignore[attr-defined]
        "name": "clone_invariance",
        "passed": False,
        "detail": "simulated clone invariance failure",
    }

    fake_voi = types.ModuleType(MOD_VOI)
    fake_voi.run_canonical_multi_horizon_check = lambda: {  # type: ignore[attr-defined]
        "name": "multi_horizon_lookahead",
        "passed": True,
        "detail": "ok",
    }
    fake_voi.canonical_two_stage_diagnostic_scenario = lambda: ({}, [], [], 1.0)  # type: ignore[attr-defined]

    class _FakePlanner:
        def __init__(self, risk_aversion: float = 0.0) -> None:
            self.risk_aversion = risk_aversion

        def plan(self, *, horizon: int, **_kwargs: Any) -> dict[str, Any]:
            return {
                "schema_version": "MultiHorizonVOIPlanReceiptV1",
                "expected_value": float(horizon),
                "total_cost": 0.5,
            }

    fake_voi.BudgetedMultiHorizonVOI = _FakePlanner  # type: ignore[attr-defined]

    real_import = importlib.import_module

    def _patched_import(name: str, package: str | None = None) -> Any:
        if name == MOD_FUSION:
            return fake_fusion
        if name == MOD_VOI:
            return fake_voi
        return real_import(name, package=package)

    monkeypatch.setattr(importlib, "import_module", _patched_import)
    monkeypatch.setitem(sys.modules, MOD_FUSION, fake_fusion)
    monkeypatch.setitem(sys.modules, MOD_VOI, fake_voi)

    rc = cmd.cmd_frontier_quorum(_make_args(fq_cmd="verify", fail_on_violation=True, json=True))
    out = capsys.readouterr().out
    payload = _parse_json_stdout(out)

    assert rc == 1
    assert payload.get("schema_version") == "FrontierQuorumVerifyReceiptV1"
    assert payload.get("passed") is False
    violation_checks = [v.get("check") for v in payload.get("violations", [])]
    assert violation_checks == ["canonical_clone_invariance"]


# ---------------------------------------------------------------------------
# 5. Organ Activation Emission
# ---------------------------------------------------------------------------


def test_activation_emitted_with_decision_contract_and_effect_on_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cmd = importlib.import_module(CMD_MODULE)
    calls = _install_activation_spy(monkeypatch)

    rc = cmd.cmd_frontier_quorum(_make_args(fq_cmd="status", json=True))
    _ = capsys.readouterr()
    assert rc == 0
    assert len(calls) >= 1
    _assert_valid_activation_call(calls[-1], expected_phase="status")


def test_activation_emitted_on_verify_with_behavioral_delta(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cmd = importlib.import_module(CMD_MODULE)
    calls = _install_activation_spy(monkeypatch)

    _ = cmd.cmd_frontier_quorum(_make_args(fq_cmd="verify", fail_on_violation=False, json=True))
    _ = capsys.readouterr()
    assert len(calls) >= 1
    _assert_valid_activation_call(calls[-1], expected_phase="verify")


def _make_args(**kwargs: Any) -> Any:
    import argparse

    return argparse.Namespace(**kwargs)
