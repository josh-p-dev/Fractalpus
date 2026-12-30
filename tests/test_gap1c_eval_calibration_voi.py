"""Behavioral integration tests for GAP-1C cognition organs wired inside fractalpus/eval/.

Exercises all 13 newly wired organs through their live callers with real return
values and state changes, zero network calls, and tmp_path isolation for ledgers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.eval.blind_witness_grader import (
    audit_contested_failure,
    fuse_witness_observations,
)
from fractalpus.eval.consequential_perturbation import plan_perturbation_probes
from fractalpus.eval.faculty_formation import (
    DefectEpisode,
    NoulSpec,
    build_evidence_graph,
    cluster_defect_episodes_semantic,
    run_bounded_faculty_meta_upgrade,
)
from fractalpus.eval.faculty_registry import FacultyRegistry
from fractalpus.eval.formation_meta_upgrader import (
    EvaluationEpisode,
    FacultyCandidate,
)
from fractalpus.eval.intervention_telemetry import (
    compute_intervention_metrics,
    record_intervention,
    record_plan_delta_intervention,
)
from fractalpus.eval.legible_faculty_contract import (
    DecisionPredicate,
    FacultyBundle,
    LegibleFacultyContract,
)
from fractalpus.eval.perturbation_sweep import run_perturbation_branch_race
from fractalpus.eval.prior_art_gate import (
    collect_prior_art_self_perception,
    suggest_prior_art_synergies,
    verify_prior_art_artifacts,
)
from fractalpus.eval.self_perception import (
    OrganPerceptionNode,
    SelfPerceptionSnapshot,
)

# ---------------------------------------------------------------------------
# 1. blind_witness_grader -> conformal_quorum_fusion
# ---------------------------------------------------------------------------


def test_fuse_witness_observations_conformal_quorum() -> None:
    receipt_agree = fuse_witness_observations(
        [
            ("s1:jev", 0.90),
            ("s2:openrouter", 0.88),
        ],
        stratum="blind_witness_test",
        alpha=0.1,
    )
    assert 0.0 <= receipt_agree.fused_probability <= 1.0
    assert receipt_agree.fused_probability > 0.75
    assert receipt_agree.effective_sample_size > 0.0
    receipt_dict = receipt_agree.to_dict()
    assert receipt_dict["stratum"] == "blind_witness_test"
    assert "fused_probability" in receipt_dict

    # Disagreement shifts fused probability downward relative to strong agreement
    receipt_split = fuse_witness_observations(
        [
            ("s1:jev", 0.90),
            ("s2:openrouter", 0.15),
        ],
        stratum="blind_witness_test",
        alpha=0.1,
    )
    assert receipt_split.fused_probability < receipt_agree.fused_probability


def test_audit_contested_failure_fuses_s1_and_s2_quorum(tmp_path: Path) -> None:
    ledger = tmp_path / "grader_quarantine.jsonl"
    spec = {
        "spec_id": "spec-quorum-1",
        "requirements": ["Return HTTP 200 with valid JSON body."],
        "acceptance_criteria": ["Response status == 200"],
    }
    evidence = {
        "test_targets": ["tests/test_api.py"],
        "test_outputs": ["AssertionError: expected custom private attr _internal_cache"],
        "exit_codes": {"pytest": 1},
    }

    def s1_client(_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "classification": "defective_grader",
            "confidence": 0.85,
            "reason": "test asserts private attr not in spec",
            "model": "jev-s1-test",
        }

    def s2_client(_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "classification": "defective_grader",
            "confidence": 0.92,
            "reason": "spec only requires HTTP 200 JSON",
            "model": "s2-floor-test",
        }

    res = audit_contested_failure(
        original_spec=spec,
        raw_observed_evidence=evidence,
        failing_builder_cid="builder-alpha",
        ledger_path=ledger,
        s1_client=s1_client,
        s2_client=s2_client,
        force_s2=True,
        allow_live_clients=False,
    )
    assert res.classification == "defective_grader"
    assert res.decision == "escalate"
    assert res.quarantined is True
    assert ledger.is_file()
    assert res.quorum_receipt is not None
    assert res.quorum_receipt["stratum"] == "blind_witness_fault_attribution"
    assert res.confidence == round(res.quorum_receipt["fused_probability"], 6)
    assert res.triage_path == "injected_s1+injected_s2"


# ---------------------------------------------------------------------------
# 2. intervention_telemetry -> dual_axis_calibration + memory_credit
# ---------------------------------------------------------------------------


def test_compute_intervention_metrics_wires_dual_axis_and_memory_credit(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "interventions.jsonl"

    # Prevented disaster: high risk warning + plan changed + succeeded
    record_intervention(
        warning_id="w1",
        warning_source="scar_guard",
        warning_issued=True,
        plan_delta_detected=True,
        outcome="success",
        lane_cid="lane-1",
        predicted_risk=0.90,
        ledger_path=ledger,
    )
    # True positive unheeded: high risk warning + ignored + failed
    record_intervention(
        warning_id="w2",
        warning_source="scar_guard",
        warning_issued=True,
        plan_delta_detected=False,
        outcome="failure",
        lane_cid="lane-2",
        predicted_risk=0.85,
        ledger_path=ledger,
    )
    # True negative clean run: no warning + no plan change + succeeded
    record_intervention(
        warning_id="w3",
        warning_source="router_guard",
        warning_issued=False,
        plan_delta_detected=False,
        outcome="success",
        lane_cid="lane-3",
        predicted_risk=0.10,
        ledger_path=ledger,
    )

    metrics = compute_intervention_metrics(ledger_path=ledger)
    assert metrics.total_records == 3
    assert metrics.prevented_disasters == 1
    assert metrics.true_positives_unheeded == 1
    assert metrics.true_negatives == 1
    assert metrics.predictive_accuracy == pytest.approx(1.0)
    assert metrics.intervention_effectiveness == pytest.approx(1.0)

    # dual_axis_calibration populated from calibration.intervention_metrics
    assert metrics.dual_axis_calibration is not None
    as_dict = metrics.to_dict()
    assert "dual_axis_calibration" in as_dict
    assert as_dict["dual_axis_calibration"]["total_episodes"] == 3
    assert as_dict["dual_axis_calibration"]["predictive_calibration"]["sample_count"] == 2
    assert as_dict["dual_axis_calibration"]["intervention_effectiveness"]["prevented_disaster_count"] == 1

    # memory_credit populated from eval.memory_intervention_credit
    assert metrics.memory_credit is not None
    assert "scar_guard" in metrics.memory_credit
    assert "router_guard" in metrics.memory_credit
    assert as_dict["memory_credit"]["scar_guard"]["prevented_disasters"] == 1
    assert as_dict["memory_credit"]["scar_guard"]["validated_hazards"] == 1
    assert as_dict["memory_credit"]["scar_guard"]["trust_weight"] > as_dict["memory_credit"]["scar_guard"]["naive_trust_weight"]
    assert as_dict["memory_credit"]["router_guard"]["baseline_runs"] == 1


# ---------------------------------------------------------------------------
# 3. intervention_telemetry.record_plan_delta_intervention -> plan_delta_detector
# ---------------------------------------------------------------------------


def test_record_plan_delta_intervention_changes_credit_class(tmp_path: Path) -> None:
    ledger = tmp_path / "plan_delta.jsonl"
    base_plan = {"steps": ["edit_file", "commit"], "tools": ["write_file"]}
    changed_plan = {
        "steps": ["read_tests", "edit_file", "run_pytest", "commit"],
        "tools": ["read_file", "write_file", "run_command"],
    }

    rec_changed = record_plan_delta_intervention(
        warning_id="w-delta-1",
        warning_source="scar_guard",
        pre_plan=base_plan,
        post_plan=changed_plan,
        outcome="success",
        lane_cid="lane-delta-1",
        predicted_risk=0.88,
        ledger_path=ledger,
    )
    rec_unchanged = record_plan_delta_intervention(
        warning_id="w-delta-2",
        warning_source="scar_guard",
        pre_plan=base_plan,
        post_plan=base_plan,
        outcome="success",
        lane_cid="lane-delta-2",
        predicted_risk=0.88,
        ledger_path=ledger,
    )

    assert rec_changed.plan_delta_detected is True
    assert rec_changed.credit_class == "prevented_failure_positive_intervention"
    assert rec_changed.should_penalize_predictor is False
    assert rec_changed.context["plan_delta_score"] > 0.0
    assert rec_changed.context["changed_fields"]

    assert rec_unchanged.plan_delta_detected is False
    assert rec_unchanged.credit_class == "false_positive_no_intervention"
    assert rec_unchanged.should_penalize_predictor is True
    assert rec_unchanged.context["plan_delta_score"] == 0.0


# ---------------------------------------------------------------------------
# 4. faculty_formation.cluster_defect_episodes_semantic -> episode_clusterer
# ---------------------------------------------------------------------------


def test_cluster_defect_episodes_semantic_groups_similar_faults() -> None:
    episodes = [
        DefectEpisode(
            episode_id="ep1",
            family="timeout_family",
            description="HTTP client socket timeout waiting for database connection pool",
            signal_tags=("timeout", "database", "pool"),
        ),
        DefectEpisode(
            episode_id="ep2",
            family="timeout_family",
            description="Database connection pool exhausted causing socket timeout error",
            signal_tags=("timeout", "database", "pool"),
        ),
        DefectEpisode(
            episode_id="ep3",
            family="schema_family",
            description="JSON schema validation rejected missing required token field",
            signal_tags=("schema", "json", "validation"),
        ),
    ]

    clusters = cluster_defect_episodes_semantic(episodes, similarity_threshold=0.22)
    assert len(clusters) >= 2
    all_grouped_ids = {ep.episode_id for members in clusters.values() for ep in members}
    assert all_grouped_ids == {"ep1", "ep2", "ep3"}

    # The two database timeout episodes should land in the same cluster
    ep1_cluster = next(cid for cid, mem in clusters.items() if any(e.episode_id == "ep1" for e in mem))
    ep2_cluster = next(cid for cid, mem in clusters.items() if any(e.episode_id == "ep2" for e in mem))
    ep3_cluster = next(cid for cid, mem in clusters.items() if any(e.episode_id == "ep3" for e in mem))
    assert ep1_cluster == ep2_cluster
    assert ep3_cluster != ep1_cluster


# ---------------------------------------------------------------------------
# 5. faculty_formation.build_evidence_graph -> faculty_evidence_dag
# ---------------------------------------------------------------------------


def test_build_evidence_graph_validates_dag_and_digest_changes_with_edges() -> None:
    fail_eps = [
        DefectEpisode("f1", "auth_bug", "Token expired before refresh", ("auth",)),
        DefectEpisode("f2", "auth_bug", "Refresh cookie dropped on redirect", ("auth",)),
    ]
    clean_eps = [
        DefectEpisode("c1", "auth_bug", "Token refreshed cleanly", ("auth",), is_clean=True),
    ]
    noul_one_edge = [
        NoulSpec(
            noul_id="auth_bug__check_refresh",
            anchor_flattening_noul="drops_working_property",
            question="Does the flow drop refresh cookies?",
            evidence_ids=("f1",),
        )
    ]
    noul_two_edges = [
        NoulSpec(
            noul_id="auth_bug__check_refresh",
            anchor_flattening_noul="drops_working_property",
            question="Does the flow drop refresh cookies?",
            evidence_ids=("f1", "f2"),
        )
    ]

    graph_a = build_evidence_graph("auth_bug", fail_eps, clean_eps, noul_one_edge)
    graph_b = build_evidence_graph("auth_bug", fail_eps, clean_eps, noul_two_edges)

    assert len(graph_a.edges) == 1
    assert len(graph_b.edges) == 2
    assert graph_a.graph_digest != graph_b.graph_digest


# ---------------------------------------------------------------------------
# 6. faculty_formation.run_bounded_faculty_meta_upgrade -> formation_meta_upgrader
# ---------------------------------------------------------------------------


def test_run_bounded_faculty_meta_upgrade_promotes_better_candidate() -> None:
    incumbent = FacultyCandidate(
        candidate_id="cand-v0",
        strategy_name="baseline",
        version=1,
        trigger_terms=("nonexistent_term",),
    )
    held_out = [
        EvaluationEpisode("e1", is_failure=True, description="socket timeout in worker"),
        EvaluationEpisode("e2", is_failure=True, description="socket timeout on retry"),
        EvaluationEpisode("e3", is_failure=False, description="all checks green and clean"),
        EvaluationEpisode("e4", is_failure=False, description="unit test suite passed"),
    ]

    def candidate_gen(cur: FacultyCandidate, depth: int) -> list[FacultyCandidate]:
        return [
            FacultyCandidate(
                candidate_id=f"cand-d{depth}-better",
                strategy_name="upgraded",
                version=cur.version + 1,
                trigger_terms=("timeout",),
                parent_id=cur.candidate_id,
                depth=depth,
            )
        ]

    result = run_bounded_faculty_meta_upgrade(
        incumbent,
        candidate_gen,
        held_out,
        depth_limit=2,
        min_uplift=0.05,
        rollback_on_regression=True,
    )
    assert result["promoted_count"] >= 1
    assert result["history_depth"] >= 1
    assert result["final_metrics"]["composite_score"] > result["initial_metrics"]["composite_score"]
    assert result["incumbent"]["candidate_id"] == "cand-d1-better"
    assert len(result["receipts"]) >= 1
    assert result["receipts"][0]["promoted"] is True


# ---------------------------------------------------------------------------
# 7 & 8. faculty_registry -> legible_faculty_contract + faculty_swap_survival_harness
# ---------------------------------------------------------------------------


def _make_sample_contract(*, contract_id: str = "contract-1", description: str = "Portable guard") -> LegibleFacultyContract:
    return LegibleFacultyContract(
        contract_id=contract_id,
        name="timeout-guard",
        scale="smartscript",
        version=1,
        description=description,
        decision_predicates=(
            DecisionPredicate(
                predicate_id="pred-timeout",
                match_field="summary",
                operator="contains_any",
                value=("timeout", "hung"),
                action="hold",
            ),
        ),
        evidence_dag_root="a" * 64,
        evidence_node_ids=("ep_fail:f1",),
        uplift_receipt_digest="b" * 64,
    )


def test_faculty_registry_register_bundle_and_contract_validation(tmp_path: Path) -> None:
    registry = FacultyRegistry(tmp_path / "faculties.jsonl")
    contract = _make_sample_contract()
    bundle = FacultyBundle(
        bundle_id="bundle-portable-1",
        contracts=(contract,),
        evidence_dag_root="a" * 64,
    ).with_computed_digest()

    # Valid contract and bundle register cleanly
    contract_entry = registry.register(contract, status="active", reason="valid_contract")
    assert contract_entry.event_type == "register"
    assert contract_entry.status == "active"

    bundle_entry = registry.register_bundle(bundle, family="timeout_family", status="active")
    assert bundle_entry.event_type == "register_bundle"
    assert bundle_entry.faculty is not None
    assert bundle_entry.faculty["integrity_digest"] == bundle.integrity_digest
    assert registry.verify_chain()["ok"] is True

    # Invalid contract with harness leakage fails closed
    leaky_contract = _make_sample_contract(
        contract_id="contract-leaky",
        description="Uses antigravity internal key",
    )
    with pytest.raises(ValueError, match="invalid_faculty_contract"):
        registry.register(leaky_contract)


def test_faculty_registry_verify_swap_survival(tmp_path: Path) -> None:
    registry = FacultyRegistry(tmp_path / "faculties.jsonl")
    contract = _make_sample_contract()
    bundle = FacultyBundle(
        bundle_id="bundle-swap-1",
        contracts=(contract,),
        evidence_dag_root="a" * 64,
    ).with_computed_digest()

    episodes = [
        {"episode_id": "s1", "summary": "worker experienced a timeout waiting on IO"},
        {"episode_id": "s2", "summary": "clean execution with all assertions green"},
    ]
    report = registry.verify_swap_survival(bundle, episodes)
    assert report.all_passed is True
    assert report.zero_harness_leakage is True
    assert report.survival_retention_rate == pytest.approx(1.0)
    assert report.behavioral_invariance_rate == pytest.approx(1.0)
    assert len(report.outcomes) == 1
    assert report.outcomes[0].survived is True
    assert report.receipt_digest


# ---------------------------------------------------------------------------
# 9 & 10. prior_art_gate -> self_perception + synergy_wave_injector
# ---------------------------------------------------------------------------


def test_prior_art_gate_overlap_and_self_perception(tmp_path: Path) -> None:
    research_doc = tmp_path / "research.md"
    research_doc.write_text(
        "## Prior Art\n"
        "- Paper arXiv:2401.12345 uses eq. 3 with alpha = 0.5 and commit deadbeef.\n",
        encoding="utf-8",
    )
    report = verify_prior_art_artifacts([research_doc])
    assert report.passed is True
    assert "prior_art_overlap" in report.summary
    overlap = report.summary["prior_art_overlap"]
    assert report.summary["total"] >= 1
    assert overlap["bridge_available"] is True
    assert overlap["checked_documents"] == 1
    assert overlap["passed"] is True

    # Build a tiny synthetic package root for fast deterministic self-perception snapshot
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "reopen_radar.py").write_text("def scan_reopens():\n    return []\n", encoding="utf-8")
    (pkg / "belief_dag.py").write_text(
        "from pkg.reopen_radar import scan_reopens\n"
        "def propagate():\n    return scan_reopens()\n",
        encoding="utf-8",
    )

    perception = collect_prior_art_self_perception(
        tmp_path,
        prior_art_docs=[research_doc.read_text(encoding="utf-8")],
    )
    assert perception["total_organs"] >= 2
    assert perception["prior_art_receipt"]["bridge_available"] is True
    assert perception["prior_art_receipt"]["checked_documents"] == 1
    assert perception["prior_art_receipt"]["passed"] is True


def test_suggest_prior_art_synergies_synthesizes_triad() -> None:
    snapshot = SelfPerceptionSnapshot(
        root="<synthetic>",
        total_organs=3,
        active_organs=1,
        underutilized_organs=1,
        unrealized_potential_organs=1,
        utilization_ratio=0.3333,
        organs=[
            OrganPerceptionNode(
                organ_name="reopen_radar",
                file_path="fractalpus/reopen_radar.py",
                domain="eval",
                caller_count=2,
                hollow_stub_count=0,
                status="ACTIVE",
                capabilities=("perception",),
            ),
            OrganPerceptionNode(
                organ_name="belief_dag",
                file_path="fractalpus/belief_dag.py",
                domain="eval",
                caller_count=1,
                hollow_stub_count=0,
                status="UNDERUTILIZED",
                capabilities=("reasoning",),
            ),
            OrganPerceptionNode(
                organ_name="voi_planner",
                file_path="fractalpus/voi_planner.py",
                domain="eval",
                caller_count=0,
                hollow_stub_count=0,
                status="UNREALIZED_POTENTIAL",
                capabilities=("reasoning", "actuation"),
            ),
        ],
    )

    proposals = suggest_prior_art_synergies(snapshot, min_leverage=0.70)
    assert len(proposals) >= 1
    archetypes = {p["archetype"] for p in proposals}
    assert "epistemic_reopen_triage_triad" in archetypes
    top = proposals[0]
    assert top["behavioral_leverage"] >= 0.70
    assert top["arity"] == 3


# ---------------------------------------------------------------------------
# 11. perturbation_sweep.run_perturbation_branch_race -> economics.swe_search
# ---------------------------------------------------------------------------


def test_run_perturbation_branch_race_selects_higher_scoring_strategy() -> None:
    strategies = [
        {"strategy_name": "weak_probe", "prior_quality": 0.25, "estimated_usd_per_step": 0.01},
        {"strategy_name": "strong_probe", "prior_quality": 0.85, "estimated_usd_per_step": 0.01},
    ]

    def step_eval(branch: Any, _step: int) -> dict[str, Any]:
        if branch.strategy_name == "strong_probe":
            return {"score": 0.95, "cost_usd": 0.005, "tokens": 200, "latency_ms": 50.0, "passed": True}
        return {"score": 0.15, "cost_usd": 0.005, "tokens": 200, "latency_ms": 50.0, "passed": False}

    result = run_perturbation_branch_race(
        strategies,
        task_id="gap1c-pert-race",
        step_evaluator=step_eval,
        max_depth=3,
        min_steps_before_prune=1,
        high_uncertainty_threshold=0.0,
    )
    assert result["task_id"] == "gap1c-pert-race"
    assert result["winner_branch_id"] == "pert_branch_1_strong_probe"
    assert len(result["branch_scores"]) == 2


# ---------------------------------------------------------------------------
# 12. consequential_perturbation.plan_perturbation_probes -> budgeted_multi_horizon_voi
# ---------------------------------------------------------------------------


def test_plan_perturbation_probes_respects_budget_and_horizon() -> None:
    low_budget_receipt = plan_perturbation_probes(budget=0.0, horizon=2)
    assert low_budget_receipt.max_plan_cost == 0.0
    assert low_budget_receipt.expected_plan_cost == 0.0
    assert low_budget_receipt.root_action_type == "terminal"

    rich_budget_receipt = plan_perturbation_probes(budget=30.0, horizon=2)
    assert rich_budget_receipt.schema_version == "MultiHorizonVOIPlanReceiptV1"
    assert rich_budget_receipt.root_action_type == "probe"
    assert rich_budget_receipt.expected_net_value >= low_budget_receipt.expected_net_value
    assert rich_budget_receipt.max_plan_cost <= 30.0
    assert rich_budget_receipt.receipt_id
