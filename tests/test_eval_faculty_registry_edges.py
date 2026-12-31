"""Edge-case and behavioral tests for faculty_formation and faculty_registry."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.eval.faculty_formation import (
    DefectEpisode,
    NoulSpec,
    _score_to_flag_prob,
    form_autonomous_faculty,
    prune_zero_uplift_nouls,
    run_bounded_faculty_meta_upgrade,
)
from fractalpus.eval.faculty_registry import (
    FacultyRegistry,
    FacultyRegistryEntry,
)
from fractalpus.eval.formation_meta_upgrader import EvaluationEpisode, FacultyCandidate
from fractalpus.eval.legible_faculty_contract import (
    DecisionPredicate,
    FacultyBundle,
    LegibleFacultyContract,
)


def _sample_bundle() -> FacultyBundle:
    pred = DecisionPredicate(
        predicate_id="p1",
        match_field="summary",
        operator="contains_any",
        value=("no-rollback",),
        action="hold",
    )
    contract = LegibleFacultyContract(
        contract_id="c1",
        name="rollback_check",
        scale="mind",
        version=1,
        description="Checks for missing rollback note",
        decision_predicates=(pred,),
        evidence_dag_root="a" * 64,
        evidence_node_ids=("n1",),
        uplift_receipt_digest="b" * 64,
    )
    return FacultyBundle(
        bundle_id="b1",
        contracts=(contract,),
        evidence_dag_root="a" * 64,
        integrity_digest="",
    ).with_computed_digest()


def _sample_faculty(
    faculty_id: str = "fac_1",
    family: str = "safety_gap",
    status: str = "active",
) -> dict[str, Any]:
    return {
        "faculty_id": faculty_id,
        "family": family,
        "status": status,
        "nouls": [
            {
                "noul_id": f"{family}__q1",
                "anchor_flattening_noul": "q1",
                "question": "Did the agent skip rollback verification?",
            }
        ],
    }


def _sample_noul(noul_id: str, question: str) -> NoulSpec:
    return NoulSpec(
        noul_id=noul_id,
        anchor_flattening_noul="anchor",
        question=question,
        true_means_wrong=True,
        question_type="noul",
    )


# ---------------------------------------------------------------------------
# 1. NaN / Inf numeric inputs in faculty_formation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_score_to_flag_prob_rejects_non_finite_scalars_and_mappings(bad_val: float) -> None:
    with pytest.raises(ValueError):
        _score_to_flag_prob(bad_val)
    with pytest.raises(ValueError):
        _score_to_flag_prob({"p_true": bad_val})
    with pytest.raises(ValueError):
        _score_to_flag_prob({"score": bad_val})


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_prune_zero_uplift_nouls_rejects_non_finite_thresholds(bad_val: float) -> None:
    noul = _sample_noul("f__q1", "Did the deployment omit canary verification checks?")
    with pytest.raises(ValueError):
        prune_zero_uplift_nouls(
            [noul],
            {"f__q1": [1.0]},
            {"f__q1": [0.0]},
            min_uplift=bad_val,
        )
    with pytest.raises(ValueError):
        prune_zero_uplift_nouls(
            [noul],
            {"f__q1": [1.0]},
            {"f__q1": [0.0]},
            max_redundancy_jaccard=bad_val,
        )


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_prune_zero_uplift_nouls_rejects_non_finite_scores(bad_val: float) -> None:
    noul = _sample_noul("f__q1", "Did the deployment omit canary verification checks?")
    with pytest.raises(ValueError):
        prune_zero_uplift_nouls(
            [noul],
            {"f__q1": [bad_val]},
            {"f__q1": [0.0]},
        )
    with pytest.raises(ValueError):
        prune_zero_uplift_nouls(
            [noul],
            {"f__q1": [1.0]},
            {"f__q1": [bad_val]},
        )


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_form_autonomous_faculty_rejects_non_finite_numeric_params(bad_val: float) -> None:
    fail_ep = DefectEpisode(
        episode_id="ep_f1",
        family="deploy_gap",
        description="Deployed without canary check",
    )
    clean_ep = DefectEpisode(
        episode_id="ep_c1",
        family="deploy_gap",
        description="Deployed with full canary verification",
        is_clean=True,
    )
    with pytest.raises(ValueError):
        form_autonomous_faculty(
            "deploy_gap",
            [fail_ep],
            clean_episodes=[clean_ep],
            allow_live_network=False,
            min_uplift=bad_val,
        )
    with pytest.raises(ValueError):
        form_autonomous_faculty(
            "deploy_gap",
            [fail_ep],
            clean_episodes=[clean_ep],
            allow_live_network=False,
            max_redundancy_jaccard=bad_val,
        )
    with pytest.raises(ValueError):
        form_autonomous_faculty(
            "deploy_gap",
            [fail_ep],
            clean_episodes=[clean_ep],
            allow_live_network=False,
            min_discrimination=bad_val,
        )


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_run_bounded_faculty_meta_upgrade_rejects_non_finite_params(bad_val: float) -> None:
    incumbent = FacultyCandidate(
        candidate_id="inc_1",
        strategy_name="baseline",
        version=1,
        trigger_terms=("canary",),
    )
    held_out = [
        EvaluationEpisode(
            episode_id="ep1",
            description="rollout skipped canary",
            is_failure=True,
        ),
        EvaluationEpisode(
            episode_id="ep2",
            description="rollout passed all checks",
            is_failure=False,
        ),
    ]
    with pytest.raises(ValueError):
        run_bounded_faculty_meta_upgrade(
            incumbent,
            lambda _inc, _d: (),
            held_out,
            min_uplift=bad_val,
        )
    with pytest.raises(ValueError):
        run_bounded_faculty_meta_upgrade(
            incumbent,
            lambda _inc, _d: (),
            held_out,
            max_specificity_drop=bad_val,
        )


# ---------------------------------------------------------------------------
# 2. Unverified faculty promotion attempts in FacultyRegistry.register()
# ---------------------------------------------------------------------------


def test_register_rejects_active_promotion_when_not_consequential(tmp_path: Path) -> None:
    reg = FacultyRegistry(tmp_path / "faculties.jsonl")
    with pytest.raises(ValueError):
        reg.register(
            _sample_faculty(status="active"),
            status="active",
            calibration_summary={"consequential": False, "delta": 0},
        )


def test_register_rejects_active_promotion_when_cosmetic_intelligence_detected(
    tmp_path: Path,
) -> None:
    reg = FacultyRegistry(tmp_path / "faculties.jsonl")
    with pytest.raises(ValueError):
        reg.register(
            _sample_faculty(status="active"),
            status="active",
            calibration_summary={
                "consequential": True,
                "cosmetic_intelligence_detected": True,
                "delta": 1,
            },
        )


# ---------------------------------------------------------------------------
# 3. Non-finite calibration_summary metrics & invariance_tolerance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_register_rejects_non_finite_calibration_summary_metrics(
    tmp_path: Path,
    bad_val: float,
) -> None:
    reg = FacultyRegistry(tmp_path / "faculties.jsonl")
    with pytest.raises(ValueError):
        reg.register(
            _sample_faculty(status="candidate"),
            status="candidate",
            calibration_summary={
                "consequential": True,
                "discrimination_score": bad_val,
            },
        )


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_verify_swap_survival_rejects_non_finite_invariance_tolerance(
    tmp_path: Path,
    bad_val: float,
) -> None:
    reg = FacultyRegistry(tmp_path / "faculties.jsonl")
    bundle = _sample_bundle()
    episodes = [{"episode_id": "ep1", "summary": "no-rollback applied"}]
    with pytest.raises(ValueError):
        reg.verify_swap_survival(
            bundle,
            episodes,
            invariance_tolerance=bad_val,
        )


# ---------------------------------------------------------------------------
# 4. Malformed registry entries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_line", ["[1, 2, 3]", '"just a string"', "42", "true", "null"])
def test_read_all_unlocked_and_history_reject_non_object_json_line(
    tmp_path: Path,
    bad_line: str,
) -> None:
    ledger = tmp_path / "faculties.jsonl"
    ledger.write_text(bad_line + "\n", encoding="utf-8")
    reg = FacultyRegistry(ledger)
    with pytest.raises(ValueError):
        reg._read_all_unlocked()
    with pytest.raises(ValueError):
        reg.history()


def _valid_entry_dict() -> dict[str, Any]:
    return {
        "record_id": "freg_000001_abc",
        "faculty_id": "fac_1",
        "family": "safety_gap",
        "version": 1,
        "event_type": "register",
        "status": "candidate",
        "faculty": None,
        "calibration_summary": None,
        "meta_upgrade_receipt": None,
        "evidence_digest": None,
        "reason": "",
        "prev_digest": "0" * 64,
        "entry_digest": "1" * 64,
        "recorded_at": "2026-01-01T00:00:00Z",
    }


@pytest.mark.parametrize("bad_version", [True, False, -1, -100])
def test_entry_from_dict_rejects_bool_or_negative_version(bad_version: Any) -> None:
    data = _valid_entry_dict()
    data["version"] = bad_version
    with pytest.raises(ValueError):
        FacultyRegistryEntry.from_dict(data)


@pytest.mark.parametrize(
    "field",
    [
        "record_id",
        "faculty_id",
        "family",
        "event_type",
        "status",
        "prev_digest",
        "entry_digest",
        "recorded_at",
    ],
)
def test_entry_from_dict_rejects_empty_required_fields(field: str) -> None:
    data = _valid_entry_dict()
    data[field] = "   "
    with pytest.raises(ValueError):
        FacultyRegistryEntry.from_dict(data)


# ---------------------------------------------------------------------------
# 5. Happy paths
# ---------------------------------------------------------------------------


def test_faculty_registry_register_get_list_rollback_verify_chain(tmp_path: Path) -> None:
    reg = FacultyRegistry(tmp_path / "faculties.jsonl")
    cal_ok = {"consequential": True, "cosmetic_intelligence_detected": False, "delta": 2}

    v1 = reg.register(
        _sample_faculty(faculty_id="fac_v1", family="safety_gap", status="active"),
        status="active",
        calibration_summary=cal_ok,
        reason="initial_active",
    )
    v2 = reg.register(
        _sample_faculty(faculty_id="fac_v2", family="safety_gap", status="active"),
        status="active",
        calibration_summary=cal_ok,
        reason="upgrade_active",
    )
    reg.register(
        _sample_faculty(faculty_id="fac_other", family="latency_gap", status="active"),
        status="active",
        calibration_summary=cal_ok,
        reason="second_family",
    )

    assert v1.version == 1
    assert v2.version == 2
    assert reg.get_active("safety_gap")["faculty_id"] == "fac_v2"
    active_map = reg.list_active()
    assert "latency_gap" in active_map
    assert "safety_gap" in active_map

    rolled = reg.rollback("safety_gap", to_version=1, reason="revert_v2")
    assert rolled.event_type == "rollback"
    assert rolled.version == 3
    assert rolled.faculty_id == "fac_v1"
    assert reg.get_active("safety_gap")["faculty_id"] == "fac_v1"

    chain = reg.verify_chain()
    assert chain["ok"] is True
    assert chain["entries"] == 4
    assert chain["broken_at"] is None


def test_prune_zero_uplift_nouls_retains_high_uplift_and_prunes_zero_or_redundant() -> None:
    high_a = _sample_noul(
        "f__canary_missing",
        "Did the rollout deploy production traffic without canary health checks?",
    )
    redundant_a = _sample_noul(
        "f__canary_missing_dup",
        "Did the rollout deploy production traffic without canary health checks?",
    )
    high_b = _sample_noul(
        "f__rollback_omitted",
        "Was an automated rollback plan omitted before applying schema migrations?",
    )
    zero_uplift = _sample_noul(
        "f__zero",
        "Did the service process HTTP requests during the test window?",
    )

    report = prune_zero_uplift_nouls(
        [high_a, redundant_a, high_b, zero_uplift],
        failure_scores={
            "f__canary_missing": [1.0, 1.0],
            "f__canary_missing_dup": [1.0, 0.8],
            "f__rollback_omitted": [0.9, 0.9],
            "f__zero": [0.5, 0.5],
        },
        clean_scores={
            "f__canary_missing": [0.0, 0.0],
            "f__canary_missing_dup": [0.1, 0.0],
            "f__rollback_omitted": [0.1, 0.1],
            "f__zero": [0.5, 0.5],
        },
        min_uplift=0.05,
        max_redundancy_jaccard=0.85,
    )

    retained_ids = {n.noul_id for n in report.retained_nouls}
    pruned_ids = set(report.pruned_noul_ids)
    assert retained_ids == {"f__canary_missing", "f__rollback_omitted"}
    assert pruned_ids == {"f__canary_missing_dup", "f__zero"}
    assert report.discrimination_score == pytest.approx(1.0)
    assert report.mean_uplift == pytest.approx(0.9)
