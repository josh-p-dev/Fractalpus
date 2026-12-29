"""Comprehensive CLI & verification tests for Frontier F7:
Pearl do-calculus causal intervention engine, counterfactual Shapley credit,
THEMIS auditing, and belief_dag re-exports.
"""

from __future__ import annotations

import itertools
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

import fractalpus.belief_dag as belief_dag
import fractalpus.belief_dag.causal_intervention_engine as causal_mod
import fractalpus.cli as cli_mod
from fractalpus.commands import discover_commands
import fractalpus.commands.frontier_causal_credit_cmd as cmd_mod
from fractalpus.consolidation.counterfactual_shapley_credit import (
    SHAPLEY_RECEIPT_SCHEMA,
    build_canonical_skip_workflow,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

EXPECTED_F5_EXPORTS = (
    "FactorGraph",
    "FactorNode",
    "InferenceReceipt",
    "VariableNode",
    "exact_marginals",
    "kl_divergence_bits",
    "logsumexp",
    "run_loopy_bp",
)

EXPECTED_F7_EXPORTS = (
    "ATEReceipt",
    "CausalDAGModel",
    "CausalEdge",
    "CausalNode",
    "CounterfactualReceipt",
    "EVOIReceipt",
    "InterventionReceipt",
    "build_canonical_counterfactual_scm",
    "build_simpsons_paradox_dag",
)


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    """Invoke fractalpus.cli.main in-process and capture exit code + streams."""
    rc = 0
    try:
        ret = cli_mod.main(argv)
        if isinstance(ret, int):
            rc = ret
    except SystemExit as exc:
        if exc.code is None:
            rc = 0
        elif isinstance(exc.code, int):
            rc = exc.code
        else:
            rc = 1
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _run_cli_json(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any]]:
    rc, out, err = _run_cli(argv, capsys)
    assert out.strip(), f"Expected JSON stdout (rc={rc}, stderr={err!r})"
    payload = json.loads(out)
    assert isinstance(payload, dict)
    return rc, payload


def _canonical_shapley_payload() -> tuple[list[dict[str, Any]], dict[str, float], list[dict[str, Any]]]:
    dag, oracle, observations = build_canonical_skip_workflow()
    steps = [dag.get_step(sid).to_dict() for sid in dag.step_ids]
    step_ids = list(dag.step_ids)
    oracle_table: dict[str, float] = {}
    for r in range(len(step_ids) + 1):
        for combo in itertools.combinations(step_ids, r):
            key = ",".join(sorted(combo))
            oracle_table[key] = float(oracle(frozenset(combo)))
    return steps, oracle_table, observations


# ---------------------------------------------------------------------------
# 1. Exports & command discovery
# ---------------------------------------------------------------------------


def test_belief_dag_exports_preserve_f5_and_add_f7() -> None:
    exported = set(belief_dag.__all__)
    for sym in EXPECTED_F5_EXPORTS:
        assert sym in exported, f"Missing F5 export in belief_dag.__all__: {sym}"
        assert hasattr(belief_dag, sym), f"Missing F5 attribute on belief_dag: {sym}"
    for sym in EXPECTED_F7_EXPORTS:
        assert sym in exported, f"Missing F7 export in belief_dag.__all__: {sym}"
        assert hasattr(belief_dag, sym), f"Missing F7 attribute on belief_dag: {sym}"


def test_command_spec_and_cli_discovery() -> None:
    spec = cmd_mod.COMMAND_SPEC
    assert spec.name == "frontier-causal-credit"
    assert spec.group == "frontier"

    discovered = discover_commands()
    if isinstance(discovered, dict):
        names = set(discovered.keys())
    else:
        names = {s.name for s in discovered}
    assert "frontier-causal-credit" in names


# ---------------------------------------------------------------------------
# 2. status & --json placement
# ---------------------------------------------------------------------------


def test_status_exits_zero_and_reports_organs_and_exports(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, data = _run_cli_json(["frontier-causal-credit", "status", "--json"], capsys)
    assert rc == 0
    assert data["ok"] is True
    assert data["command"] == "status"
    assert data["belief_dag_exports_present"] is True
    assert data["missing_exports"] == []
    assert data["available_count"] == 2
    assert data["total_organs"] == 2
    organs = data["organs"]
    assert len(organs) == 2
    for info in organs.values():
        assert info["available"] is True


def test_json_flag_before_and_after_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    rc_before, data_before = _run_cli_json(
        ["frontier-causal-credit", "--json", "status"], capsys
    )
    rc_after, data_after = _run_cli_json(
        ["frontier-causal-credit", "status", "--json"], capsys
    )
    assert rc_before == 0
    assert rc_after == 0
    assert data_before["command"] == "status"
    assert data_after["command"] == "status"
    assert data_before["belief_dag_exports_present"] is True
    assert data_after["belief_dag_exports_present"] is True


# ---------------------------------------------------------------------------
# 3. do-intervene
# ---------------------------------------------------------------------------


def test_do_intervene_demo_simpsons(capsys: pytest.CaptureFixture[str]) -> None:
    rc, data = _run_cli_json(
        [
            "frontier-causal-credit",
            "do-intervene",
            "--demo",
            "simpsons",
            "--target",
            "Y",
            "--do-json",
            '{"X": 1}',
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert data["ok"] is True
    assert data["command"] == "do-intervene"
    probs = data["result"]["distribution"]
    assert math.isclose(probs[1], 0.65, abs_tol=1e-6)
    assert math.isclose(probs[0], 0.35, abs_tol=1e-6)


def test_do_intervene_model_json_and_evidence(capsys: pytest.CaptureFixture[str]) -> None:
    dag, _ = causal_mod.build_simpsons_paradox_dag()
    model_str = json.dumps(dag.to_dict())

    rc, data = _run_cli_json(
        [
            "frontier-causal-credit",
            "do-intervene",
            "--model-json",
            model_str,
            "--target",
            "Y",
            "--do-json",
            '{"X": 1}',
            "--evidence-json",
            '{"Z": 0}',
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert data["ok"] is True
    probs = data["result"]["distribution"]
    # For Z=0 (mild), P(Y=1 | do(X=1), Z=0) = 0.9
    assert math.isclose(probs[1], 0.9, abs_tol=1e-6)


def test_do_intervene_model_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    dag, _ = causal_mod.build_simpsons_paradox_dag()
    model_path = tmp_path / "simpsons.json"
    model_path.write_text(json.dumps(dag.to_dict()), encoding="utf-8")

    rc, data = _run_cli_json(
        [
            "frontier-causal-credit",
            "do-intervene",
            "--model-file",
            str(model_path),
            "--target",
            "Y",
            "--do-json",
            '{"X": 0}',
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert data["ok"] is True
    probs = data["result"]["distribution"]
    assert math.isclose(probs[1], 0.45, abs_tol=1e-6)


@pytest.mark.parametrize(
    "bad_args",
    [
        # Fail-closed when no model and no --demo
        ["--target", "Y", "--do-json", '{"X": 1}'],
        # Conflict: --demo combined with --model-json
        ["--demo", "simpsons", "--model-json", "{}", "--target", "Y", "--do-json", '{"X": 1}'],
        # Malformed JSON in --do-json
        ["--demo", "simpsons", "--target", "Y", "--do-json", "{bad"],
        # Wrong top-level JSON type (list instead of object)
        ["--demo", "simpsons", "--target", "Y", "--do-json", "[1, 2]"],
        # Bool-as-int in --do-json
        ["--demo", "simpsons", "--target", "Y", "--do-json", '{"X": true}'],
        # Missing model file
        ["--model-file", "does_not_exist_12345.json", "--target", "Y", "--do-json", '{"X": 1}'],
        # Conflicting --model-json and --model-file
        [
            "--model-json",
            "{}",
            "--model-file",
            "some.json",
            "--target",
            "Y",
            "--do-json",
            '{"X": 1}',
        ],
    ],
)
def test_do_intervene_invalid_inputs_exit_2(
    bad_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _, _ = _run_cli(["frontier-causal-credit", "do-intervene", *bad_args, "--json"], capsys)
    assert rc == 2


# ---------------------------------------------------------------------------
# 4. ate
# ---------------------------------------------------------------------------


def test_ate_demo_simpsons(capsys: pytest.CaptureFixture[str]) -> None:
    rc, data = _run_cli_json(
        [
            "frontier-causal-credit",
            "ate",
            "--demo",
            "simpsons",
            "--treatment",
            "X",
            "--outcome",
            "Y",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert data["ok"] is True
    assert data["command"] == "ate"
    res = data["result"]
    assert math.isclose(res["ate"], 0.20, abs_tol=1e-6)
    assert math.isclose(res["observational_diff"], -0.20, abs_tol=1e-6)
    assert math.isclose(res["confounding_bias"], -0.40, abs_tol=1e-6)


# ---------------------------------------------------------------------------
# 5. counterfactual
# ---------------------------------------------------------------------------


def test_counterfactual_demo_canonical(capsys: pytest.CaptureFixture[str]) -> None:
    rc, data = _run_cli_json(
        [
            "frontier-causal-credit",
            "counterfactual",
            "--demo",
            "counterfactual",
            "--outcome",
            "Y",
            "--do-json",
            '{"X": 0}',
            "--evidence-json",
            '{"X": 1, "Y": 1}',
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert data["ok"] is True
    assert data["command"] == "counterfactual"
    probs = data["result"]["distribution"]
    assert math.isclose(probs[1], 2.0 / 7.0, abs_tol=1e-6)
    assert math.isclose(probs[0], 5.0 / 7.0, abs_tol=1e-6)


# ---------------------------------------------------------------------------
# 6. shapley-credit
# ---------------------------------------------------------------------------


def test_shapley_credit_inline_json(capsys: pytest.CaptureFixture[str]) -> None:
    steps, oracle_table, _ = _canonical_shapley_payload()
    rc, data = _run_cli_json(
        [
            "frontier-causal-credit",
            "shapley-credit",
            "--steps-json",
            json.dumps(steps),
            "--oracle-json",
            json.dumps(oracle_table),
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert data["ok"] is True
    assert data["command"] == "shapley-credit"
    res = data["result"]
    assert res["schema_version"] == SHAPLEY_RECEIPT_SCHEMA
    assert res["efficiency_gap"] <= 1e-9


def test_shapley_credit_file_inputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    steps, oracle_table, _ = _canonical_shapley_payload()
    steps_path = tmp_path / "steps.json"
    oracle_path = tmp_path / "oracle.json"
    steps_path.write_text(json.dumps({"steps": steps}), encoding="utf-8")
    oracle_path.write_text(json.dumps(oracle_table), encoding="utf-8")

    rc, data = _run_cli_json(
        [
            "frontier-causal-credit",
            "shapley-credit",
            "--steps-file",
            str(steps_path),
            "--oracle-file",
            str(oracle_path),
            "--seed",
            "7",
            "--num-pairs",
            "128",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert data["ok"] is True
    res = data["result"]
    assert res["schema_version"] == SHAPLEY_RECEIPT_SCHEMA
    assert res["efficiency_gap"] <= 1e-9


@pytest.mark.parametrize(
    "bad_flag_args",
    [
        ["--seed", "-1"],
        ["--num-pairs", "0"],
        ["--cost-weight-ms", "-0.5"],
        ["--cost-weight-usd", "nan"],
        ["--cost-weight-usd", "inf"],
    ],
)
def test_shapley_credit_invalid_bounds_exit_2(
    bad_flag_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    steps, oracle_table, _ = _canonical_shapley_payload()
    rc, _, _ = _run_cli(
        [
            "frontier-causal-credit",
            "shapley-credit",
            "--steps-json",
            json.dumps(steps),
            "--oracle-json",
            json.dumps(oracle_table),
            *bad_flag_args,
            "--json",
        ],
        capsys,
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# 7. skip-candidates
# ---------------------------------------------------------------------------


def test_skip_candidates_without_and_with_observations(
    capsys: pytest.CaptureFixture[str],
) -> None:
    steps, oracle_table, observations = _canonical_shapley_payload()

    rc_no_obs, data_no_obs = _run_cli_json(
        [
            "frontier-causal-credit",
            "skip-candidates",
            "--steps-json",
            json.dumps(steps),
            "--oracle-json",
            json.dumps(oracle_table),
            "--json",
        ],
        capsys,
    )
    assert rc_no_obs == 0
    assert data_no_obs["ok"] is True
    assert data_no_obs["themis_audit"] is None
    skip_report = data_no_obs["skip_report"]
    skip_ids = {c["step_id"] for c in skip_report["skip_candidates"]}
    assert "redundant_bystander" in skip_ids
    assert "harmful_step" in skip_ids
    assert "causal_bottleneck" in set(skip_report["protected_bottlenecks"])

    rc_obs, data_obs = _run_cli_json(
        [
            "frontier-causal-credit",
            "skip-candidates",
            "--steps-json",
            json.dumps(steps),
            "--oracle-json",
            json.dumps(oracle_table),
            "--observations-json",
            json.dumps(observations),
            "--json",
        ],
        capsys,
    )
    assert rc_obs == 0
    assert data_obs["ok"] is True
    themis = data_obs["themis_audit"]
    assert themis is not None
    assert "redundant_bystander" in themis["flagged_bystanders"]


# ---------------------------------------------------------------------------
# 8. verify & falsification
# ---------------------------------------------------------------------------


def test_verify_all_five_invariants_pass(capsys: pytest.CaptureFixture[str]) -> None:
    rc, data = _run_cli_json(
        ["frontier-causal-credit", "verify", "--json", "--fail-on-violation"],
        capsys,
    )
    assert rc == 0
    assert data["ok"] is True
    assert data["command"] == "verify"
    assert data["all_passed"] is True
    assert data["violated_count"] == 0
    invariants = data["invariants"]
    assert len(invariants) == 5
    names = {inv["name"] for inv in invariants}
    assert names == {
        "simpsons_paradox_confounder_defeat",
        "exact_pearl_counterfactual_abduction",
        "evoi_causal_decision_selection",
        "shapley_axioms_mc_and_themis",
        "learning_what_to_skip_safety",
    }
    for inv in invariants:
        assert inv["available"] is True
        assert inv["passed"] is True
        assert inv["status"] == "passed"
        assert isinstance(inv["evidence_hash"], str) and inv["evidence_hash"]


def test_verify_falsification_respects_fail_on_violation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    orig_builder = causal_mod.build_simpsons_paradox_dag

    def _poisoned_simpsons() -> tuple[Any, dict[str, float]]:
        dag, truth = orig_builder()
        poisoned = dict(truth)
        poisoned["p_y1_do_x1"] = 0.01  # Force invariant mismatch
        return dag, poisoned

    monkeypatch.setattr(causal_mod, "build_simpsons_paradox_dag", _poisoned_simpsons)

    rc_fail, data_fail = _run_cli_json(
        ["frontier-causal-credit", "verify", "--json", "--fail-on-violation"],
        capsys,
    )
    assert rc_fail == 1
    assert data_fail["ok"] is False
    assert data_fail["all_passed"] is False
    assert data_fail["violated_count"] >= 1

    rc_soft, data_soft = _run_cli_json(
        ["frontier-causal-credit", "verify", "--json"],
        capsys,
    )
    assert rc_soft == 0
    assert data_soft["ok"] is False
    assert data_soft["all_passed"] is False
    assert data_soft["violated_count"] >= 1


def test_verify_bad_seed_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    rc, _, _ = _run_cli(
        ["frontier-causal-credit", "verify", "--seed", "-1", "--json"],
        capsys,
    )
    assert rc == 2


# ---------------------------------------------------------------------------
# 9. Real subprocess CLI invocation
# ---------------------------------------------------------------------------


def test_subprocess_cli_verify_passes() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cli",
            "frontier-causal-credit",
            "verify",
            "--json",
            "--fail-on-violation",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    payload = json.loads(proc.stdout)
    assert payload["all_passed"] is True
    assert payload["violated_count"] == 0
    assert len(payload["invariants"]) == 5
