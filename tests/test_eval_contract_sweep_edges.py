"""Behavioral edge tests for fail-closed validation in legible_faculty_contract and perturbation_sweep."""

from __future__ import annotations

import math

import pytest

from fractalpus.eval.legible_faculty_contract import (
    DecisionPredicate,
    FacultyBundle,
    LegibleFacultyContract,
    validate_bundle,
    validate_contract,
)
from fractalpus.eval.perturbation_sweep import (
    _extract_noul_probability,
    run_perturbation_branch_race,
    run_repo_perturbation_sweep,
)


def _valid_contract() -> LegibleFacultyContract:
    return LegibleFacultyContract(
        contract_id="c-1",
        name="baseline",
        scale="mind",
        version=1,
        description="valid test contract",
        decision_predicates=(
            DecisionPredicate(
                predicate_id="p-1",
                match_field="score",
                operator="gte",
                value=0.5,
                action="flag",
            ),
        ),
        evidence_dag_root="dag-root-1",
        evidence_node_ids=("node-1",),
        uplift_receipt_digest="sha256:abc123",
    )


def test_valid_contract_and_bundle_roundtrip() -> None:
    contract = _valid_contract()
    res = validate_contract(contract)
    assert res.valid is True
    assert res.zero_harness_leakage is True
    assert contract.evaluate_record({"score": 0.7}) == "flag"
    assert contract.evaluate_record({"score": 0.2}) == "allow"

    bundle = FacultyBundle(
        bundle_id="b-1",
        contracts=(contract,),
        evidence_dag_root="dag-root-1",
    ).with_computed_digest()
    assert validate_bundle(bundle).valid is True
    loaded = FacultyBundle.deserialize(bundle.serialize(), verify_digest=True)
    assert loaded.bundle_id == "b-1"
    assert len(loaded.contracts) == 1


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, True, False])
def test_predicate_gte_rejects_non_finite_and_bool(bad_val: float | bool) -> None:
    pred = DecisionPredicate(
        predicate_id="p-gte",
        match_field="score",
        operator="gte",
        value=0.5,
    )
    assert pred.evaluate({"score": bad_val}) is False

    bad_pred = DecisionPredicate(
        predicate_id="p-gte-bad",
        match_field="score",
        operator="gte",
        value=bad_val,
    )
    assert bad_pred.evaluate({"score": 1.0}) is False


def test_contract_rejects_non_finite_metadata_and_gte_value() -> None:
    bad_meta = LegibleFacultyContract(
        contract_id="c-nan",
        name="nan-meta",
        scale="org",
        version=1,
        description="desc",
        decision_predicates=(
            DecisionPredicate(
                predicate_id="p-1",
                match_field="score",
                operator="gte",
                value=math.nan,
            ),
        ),
        evidence_dag_root="dag-1",
        evidence_node_ids=("n-1",),
        uplift_receipt_digest="d-1",
        metadata={"ratio": math.inf},
    )
    res = validate_contract(bad_meta)
    assert res.valid is False
    assert any("non_finite_gte_value" in v for v in res.violations)
    assert any("non_finite_float" in v for v in res.violations)


def test_from_dict_and_serialize_reject_malformed_and_non_finite() -> None:
    with pytest.raises(TypeError, match="mapping"):
        DecisionPredicate.from_dict(["not", "a", "mapping"])  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Non-finite float"):
        DecisionPredicate.from_dict(
            {"predicate_id": "p", "match_field": "x", "operator": "gte", "value": math.nan}
        )

    with pytest.raises(TypeError, match="version must be an int"):
        LegibleFacultyContract.from_dict({"version": True})

    with pytest.raises(ValueError, match="decision_predicates must be a sequence"):
        LegibleFacultyContract.from_dict({"decision_predicates": {"a": 1}})

    with pytest.raises(ValueError, match="metadata must be a mapping"):
        LegibleFacultyContract.from_dict({"metadata": ["bad"]})

    bad_bundle = FacultyBundle(
        bundle_id="b-nan",
        contracts=(
            LegibleFacultyContract(
                contract_id="c-1",
                name="n",
                scale="mind",
                version=1,
                description="d",
                decision_predicates=(
                    DecisionPredicate("p-1", "score", "gte", 0.5),
                ),
                evidence_dag_root="r",
                evidence_node_ids=("n1",),
                uplift_receipt_digest="u",
                metadata={"x": math.inf},
            ),
        ),
        evidence_dag_root="r",
    )
    with pytest.raises(ValueError):
        bad_bundle.serialize()


def test_validate_contract_rejects_bool_version_and_missing_predicate_id() -> None:
    c = LegibleFacultyContract(
        contract_id="c-bool",
        name="n",
        scale="smartscript",
        version=True,  # type: ignore[arg-type]
        description="d",
        decision_predicates=(
            DecisionPredicate("", "score", "gte", 0.5),
        ),
        evidence_dag_root="r",
        evidence_node_ids=("n1",),
        uplift_receipt_digest="u",
    )
    res = validate_contract(c)
    assert res.valid is False
    assert any("invalid_version" in v for v in res.violations)
    assert any("missing_predicate_id" in v for v in res.violations)


@pytest.mark.parametrize("bad_prob", [math.nan, math.inf, -math.inf, -0.1, 1.01, True, False, "0.5"])
def test_extract_noul_probability_rejects_invalid_values(bad_prob: object) -> None:
    assert _extract_noul_probability({"answers": {"q": bad_prob}}, "q") is None
    assert _extract_noul_probability({"answers": {"q": {"probability": bad_prob}}}, "q") is None


def test_extract_noul_probability_accepts_unit_interval() -> None:
    assert _extract_noul_probability({"answers": {"q": 0.0}}, "q") == 0.0
    assert _extract_noul_probability({"answers": {"q": 0.75}}, "q") == 0.75
    assert _extract_noul_probability({"answers": {"q": {"noul": 1.0}}}, "q") == 1.0


def test_run_perturbation_branch_race_rejects_poisoned_specs() -> None:
    with pytest.raises(ValueError, match="task_id"):
        run_perturbation_branch_race([{"strategy_name": "s1"}], task_id="   ")

    with pytest.raises(ValueError, match="max_depth"):
        run_perturbation_branch_race([{"strategy_name": "s1"}], max_depth=0)

    with pytest.raises(ValueError, match="target_budget_per_step"):
        run_perturbation_branch_race([{"strategy_name": "s1"}], target_budget_per_step=math.nan)

    with pytest.raises(ValueError, match="high_uncertainty_threshold"):
        run_perturbation_branch_race([{"strategy_name": "s1"}], high_uncertainty_threshold=1.5)

    with pytest.raises(ValueError, match="estimated_usd_per_step"):
        run_perturbation_branch_race([{"strategy_name": "s1", "estimated_usd_per_step": math.inf}])

    with pytest.raises(ValueError, match="prior_quality"):
        run_perturbation_branch_race([{"strategy_name": "s1", "prior_quality": -0.2}])

    with pytest.raises(ValueError, match="metadata must be a mapping"):
        run_perturbation_branch_race([{"strategy_name": "s1", "metadata": "bad"}])


def test_run_repo_perturbation_sweep_rejects_invalid_max_live_gates_and_bad_receipts(tmp_path) -> None:
    with pytest.raises(ValueError, match="max_live_gates"):
        run_repo_perturbation_sweep(tmp_path, max_live_gates=-1)

    with pytest.raises(ValueError, match="max_live_gates"):
        run_repo_perturbation_sweep(tmp_path, max_live_gates=True)  # type: ignore[arg-type]

    res = run_repo_perturbation_sweep(
        tmp_path,
        live_jev=True,
        live_jev_fn=lambda: "not-a-mapping",  # type: ignore[arg-type,return-value]
    )
    assert res["passed"] is False
    assert "invalid_live_jev_receipt" in res["violations"]
