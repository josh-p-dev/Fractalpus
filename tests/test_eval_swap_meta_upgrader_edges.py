"""Behavioral edge-case tests for faculty_swap_survival_harness and formation_meta_upgrader."""

from __future__ import annotations

import pytest

from fractalpus.eval.faculty_swap_survival_harness import (
    SubstrateProfile,
    run_swap_survival_harness,
)
from fractalpus.eval.formation_meta_upgrader import (
    EvaluationEpisode,
    FacultyCandidate,
    FormationMetaUpgrader,
    evaluate_candidate,
)
from fractalpus.eval.legible_faculty_contract import FacultyBundle


def test_substrate_profile_rejects_empty_and_unknown_transform() -> None:
    with pytest.raises(ValueError, match="substrate_id"):
        SubstrateProfile(substrate_id="  ", model_family="m", harness_id="h")
    with pytest.raises(ValueError, match="model_family"):
        SubstrateProfile(substrate_id="s1", model_family="", harness_id="h")
    with pytest.raises(ValueError, match="harness_id"):
        SubstrateProfile(substrate_id="s1", model_family="m", harness_id="")
    with pytest.raises(ValueError, match="text_transform"):
        SubstrateProfile(substrate_id="s1", model_family="m", harness_id="h", text_transform="bogus")


@pytest.mark.parametrize("bad_tol", [float("nan"), float("inf"), float("-inf"), -0.1, 1.1, True])
def test_swap_survival_harness_rejects_invalid_invariance_tolerance(bad_tol: float) -> None:
    empty_bundle = FacultyBundle(bundle_id="b-1", schema_version="1.0", contracts=(), evidence_dag_root="root-0")
    with pytest.raises(ValueError, match="invariance_tolerance"):
        run_swap_survival_harness(empty_bundle, [], invariance_tolerance=bad_tol)


def test_swap_survival_harness_rejects_non_mapping_episode() -> None:
    empty_bundle = FacultyBundle(bundle_id="b-1", schema_version="1.0", contracts=(), evidence_dag_root="root-0")
    with pytest.raises(TypeError, match="mapping"):
        run_swap_survival_harness(empty_bundle, ["not-a-mapping"])  # type: ignore[list-item]


def test_swap_survival_harness_empty_bundle_never_passes_even_at_zero_tolerance() -> None:
    empty_bundle = FacultyBundle(bundle_id="b-1", schema_version="1.0", contracts=(), evidence_dag_root="root-0")
    report = run_swap_survival_harness(empty_bundle, [], invariance_tolerance=0.0)
    assert report.all_passed is False
    assert report.survival_retention_rate == 0.0
    assert report.receipt_digest


def test_evaluation_episode_from_dict_fails_closed() -> None:
    with pytest.raises(TypeError, match="mapping"):
        EvaluationEpisode.from_dict("bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="episode_id"):
        EvaluationEpisode.from_dict({"episode_id": "  ", "is_failure": True})
    with pytest.raises(TypeError, match="is_failure"):
        EvaluationEpisode.from_dict({"episode_id": "ep-1", "is_failure": "false"})
    with pytest.raises(ValueError, match="symptom_tags"):
        EvaluationEpisode.from_dict({"episode_id": "ep-1", "is_failure": False, "symptom_tags": "not-a-list"})

    valid = EvaluationEpisode.from_dict(
        {"episode_id": "ep-1", "is_failure": True, "description": "boom", "symptom_tags": ["a", "  ", "b"]}
    )
    assert valid.symptom_tags == ("a", "b")


@pytest.mark.parametrize("bad_score", [float("nan"), float("inf"), float("-inf"), -1.0, True])
def test_faculty_candidate_rejects_invalid_min_match_score(bad_score: float) -> None:
    with pytest.raises(ValueError, match="min_match_score"):
        FacultyCandidate(candidate_id="c1", strategy_name="s", version=1, min_match_score=bad_score)


def test_evaluate_candidate_rejects_empty_and_invalid_episodes() -> None:
    cand = FacultyCandidate(candidate_id="c1", strategy_name="s", version=1, trigger_terms=("err",))
    with pytest.raises(ValueError, match="non-empty"):
        evaluate_candidate(cand, [])
    with pytest.raises(TypeError, match="EvaluationEpisode"):
        evaluate_candidate(cand, ["not-an-episode"])  # type: ignore[list-item]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"depth_limit": 0},
        {"depth_limit": True},
        {"min_uplift": 0.0},
        {"min_uplift": -0.1},
        {"min_uplift": float("nan")},
        {"min_uplift": float("inf")},
        {"min_uplift": True},
        {"max_specificity_drop": -0.01},
        {"max_specificity_drop": 1.01},
        {"max_specificity_drop": float("nan")},
        {"max_specificity_drop": True},
    ],
)
def test_meta_upgrader_rejects_invalid_bounds(kwargs: dict[str, object]) -> None:
    inc = FacultyCandidate(candidate_id="inc", strategy_name="s", version=1)
    with pytest.raises(ValueError):
        FormationMetaUpgrader(incumbent=inc, **kwargs)  # type: ignore[arg-type]


def test_meta_upgrader_promotes_only_positive_uplift_and_rolls_back() -> None:
    inc = FacultyCandidate(candidate_id="inc", strategy_name="s", version=1, trigger_terms=("never",))
    better = FacultyCandidate(candidate_id="cand-2", strategy_name="s", version=2, trigger_terms=("timeout",))
    episodes = [
        EvaluationEpisode(episode_id="f1", is_failure=True, description="worker timeout during rpc"),
        EvaluationEpisode(episode_id="c1", is_failure=False, description="all checks green"),
    ]
    upgrader = FormationMetaUpgrader(incumbent=inc, depth_limit=2, min_uplift=0.05)

    same_receipt = upgrader.try_upgrade(inc, episodes)
    assert same_receipt.promoted is False
    assert same_receipt.rejection_reason is not None

    promo_receipt = upgrader.try_upgrade(better, episodes)
    assert promo_receipt.promoted is True
    assert promo_receipt.uplift > 0.05
    assert upgrader.incumbent.candidate_id == "cand-2"

    rb = upgrader.rollback_n_minus_1(reason="test_rollback")
    assert rb.rolled_back_from_id == "cand-2"
    assert rb.restored_incumbent_id == "inc"
    assert upgrader.incumbent.candidate_id == "inc"
