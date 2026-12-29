"""Hostile red-team behavioral tests for Wave-4A #4065 Autonomous Faculty Formation."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from fractalpus.eval.episode_clusterer import (
    FailureEpisode,
    cluster_episodes,
    cluster_similarity,
)
from fractalpus.eval.faculty_evidence_dag import (
    CycleError,
    FacultyEvidenceDAG,
)
from fractalpus.eval.faculty_swap_survival_harness import (
    SubstrateProfile,
    run_swap_survival_harness,
)
from fractalpus.eval.formation_meta_upgrader import (
    EvaluationEpisode,
    FacultyCandidate,
    FormationMetaUpgrader,
)
from fractalpus.eval.legible_faculty_contract import (
    DecisionPredicate,
    FacultyBundle,
    LegibleFacultyContract,
    validate_bundle,
    validate_contract,
)


def test_paraphrased_episodes_cluster_despite_zero_overlapping_surface_family_names() -> None:
    ep_lock_a = FailureEpisode(
        episode_id="ep-a",
        description="Worker lock acquisition timed out during merge synchronization phase",
        error_class="LockTimeoutError",
        phase="merge_sync",
        symptom_tags=("lock_contention", "timeout"),
        invariant_category="concurrency_safety",
        family_label="surface_family_one",
    )
    ep_lock_b = FailureEpisode(
        episode_id="ep-b",
        description="Synchronization merge stalled while acquiring worker lock past timeout",
        error_class="LockTimeoutError",
        phase="merge_sync",
        symptom_tags=("timeout", "lock_contention"),
        invariant_category="concurrency_safety",
        family_label="completely_different_label_two",
    )
    ep_unrelated = FailureEpisode(
        episode_id="ep-c",
        description="Malformed UTF-8 byte sequence crashed JSON artifact deserializer",
        error_class="UnicodeDecodeError",
        phase="artifact_ingest",
        symptom_tags=("encoding_corrupt",),
        invariant_category="serialization_integrity",
        family_label="surface_family_one",
    )

    assert cluster_similarity(ep_lock_a, ep_lock_b) > cluster_similarity(ep_lock_a, ep_unrelated)

    result = cluster_episodes([ep_lock_a, ep_lock_b, ep_unrelated], similarity_threshold=0.22)
    assert result.cluster_count == 2
    cluster_sets = [set(c.episode_ids) for c in result.clusters]
    assert {"ep-a", "ep-b"} in cluster_sets
    assert {"ep-c"} in cluster_sets


def test_evidence_dag_rejects_direct_and_indirect_cycles_and_invalidates_transitively() -> None:
    dag = FacultyEvidenceDAG()
    ev1 = dag.add_node("ev-1", "evidence", {"episode_id": "ep-a"})
    cl1 = dag.add_node("cl-1", "cluster", {"cluster_id": "cluster-001"})
    fac1 = dag.add_node("fac-1", "faculty", {"name": "lock-guard"})
    upg1 = dag.add_node("upg-1", "upgrade_receipt", {"uplift": 0.42})
    dag.add_node("ev-other", "evidence", {"episode_id": "ep-z"})

    assert len(ev1.canonical_digest) == 64
    assert len(cl1.canonical_digest) == 64
    assert len(fac1.canonical_digest) == 64
    assert len(upg1.canonical_digest) == 64

    dag.add_edge("ev-1", "cl-1")
    dag.add_edge("cl-1", "fac-1")
    dag.add_edge("fac-1", "upg-1")

    with pytest.raises(CycleError):
        dag.add_edge("ev-1", "ev-1")

    with pytest.raises(CycleError):
        dag.add_edge("upg-1", "ev-1")

    assert dag.validate_acyclic() is True

    invalidated = dag.retract_evidence("ev-1", reason="corrupted_sensor_trace")
    assert set(invalidated) == {"ev-1", "cl-1", "fac-1", "upg-1"}
    assert dag.nodes["fac-1"].status == "invalidated"
    assert dag.nodes["fac-1"].invalidation_reason == "corrupted_sensor_trace"
    assert dag.nodes["fac-1"].causal_lineage == ("ev-1", "cl-1", "fac-1")
    assert dag.nodes["ev-other"].status == "active"

    prov = dag.export_provenance()
    assert {"topological_order", "active_nodes", "invalidated_nodes", "dag_root_digest"} <= set(prov.keys())
    assert "ev-other" in prov["active_nodes"]
    assert "fac-1" in prov["invalidated_nodes"]
    assert len(prov["dag_root_digest"]) == 64


def test_meta_upgrader_prunes_zero_uplift_promotes_positive_respects_depth_and_rolls_back() -> None:
    held_out = [
        EvaluationEpisode(
            episode_id="f1",
            is_failure=True,
            description="Worker lock timeout during merge sync",
            error_class="LockTimeoutError",
            symptom_tags=("timeout",),
        ),
        EvaluationEpisode(
            episode_id="f2",
            is_failure=True,
            description="Merge sync stalled on lock timeout",
            error_class="LockTimeoutError",
            symptom_tags=("lock_contention",),
        ),
        EvaluationEpisode(
            episode_id="c1",
            is_failure=False,
            description="Clean merge completed with green tests",
        ),
        EvaluationEpisode(
            episode_id="c2",
            is_failure=False,
            description="Artifact digest verified cleanly",
        ),
    ]

    incumbent = FacultyCandidate(
        candidate_id="inc-v0",
        strategy_name="baseline",
        version=0,
        trigger_terms=("never_matches_anything",),
        min_match_score=1.0,
        depth=0,
    )
    upgrader = FormationMetaUpgrader(incumbent=incumbent, depth_limit=2, min_uplift=0.05)

    # Zero-uplift candidate must be pruned
    zero_cand = FacultyCandidate(
        candidate_id="cand-zero",
        strategy_name="noop",
        version=1,
        trigger_terms=("still_never_matches",),
        min_match_score=1.0,
        depth=1,
    )
    r_zero = upgrader.try_upgrade(zero_cand, held_out)
    assert r_zero.promoted is False
    assert r_zero.rejection_reason is not None and "insufficient_uplift" in r_zero.rejection_reason
    assert upgrader.incumbent.candidate_id == "inc-v0"

    # Regressive over-broad candidate (flags all clean episodes too) must be pruned
    regressive_cand = FacultyCandidate(
        candidate_id="cand-regressive",
        strategy_name="flag_everything",
        version=1,
        trigger_terms=("e",),
        min_match_score=1.0,
        depth=1,
    )
    r_reg = upgrader.try_upgrade(regressive_cand, held_out)
    assert r_reg.promoted is False
    assert r_reg.rejection_reason is not None and "specificity_regression" in r_reg.rejection_reason

    # Positive-uplift candidate must be promoted
    good_cand = FacultyCandidate(
        candidate_id="cand-good-v1",
        strategy_name="lock_timeout_guard",
        version=1,
        trigger_terms=("lock", "timeout"),
        error_classes=("LockTimeoutError",),
        min_match_score=1.5,
        depth=1,
    )
    r_good = upgrader.try_upgrade(good_cand, held_out)
    assert r_good.promoted is True
    assert r_good.uplift > 0.05
    assert upgrader.incumbent.candidate_id == "cand-good-v1"

    # Depth limit strictly enforced
    over_depth = FacultyCandidate(
        candidate_id="cand-too-deep",
        strategy_name="over_depth",
        version=2,
        trigger_terms=("lock", "timeout"),
        error_classes=("LockTimeoutError",),
        min_match_score=1.5,
        depth=3,
    )
    r_depth = upgrader.try_upgrade(over_depth, held_out)
    assert r_depth.promoted is False
    assert r_depth.rejection_reason is not None and "depth_limit_exceeded" in r_depth.rejection_reason

    # Atomic N-1 rollback restores inc-v0
    rb = upgrader.rollback_n_minus_1(reason="post_promotion_regression")
    assert rb.rolled_back_from_id == "cand-good-v1"
    assert rb.restored_incumbent_id == "inc-v0"
    assert upgrader.incumbent.candidate_id == "inc-v0"


def test_legible_contract_validates_scales_detects_tamper_and_rejects_leakage() -> None:
    mind = LegibleFacultyContract(
        contract_id="c-mind",
        name="Mind Guard",
        scale="mind",
        version=1,
        description="Mind-level lock detector.",
        decision_predicates=(
            DecisionPredicate("p1", "error_class", "equals", "LockTimeoutError", "flag"),
        ),
        evidence_dag_root="a" * 64,
        evidence_node_ids=("ev-1",),
        uplift_receipt_digest="b" * 64,
    )
    smartscript = LegibleFacultyContract(
        contract_id="c-ss",
        name="SmartScript Guard",
        scale="smartscript",
        version=1,
        description="SmartScript-level lock detector.",
        decision_predicates=(
            DecisionPredicate("p2", "symptom_tags", "contains_any", ("timeout",), "flag"),
        ),
        evidence_dag_root="a" * 64,
        evidence_node_ids=("ev-1",),
        uplift_receipt_digest="b" * 64,
        child_contracts=(mind,),
    )
    org = LegibleFacultyContract(
        contract_id="c-org",
        name="Org Policy",
        scale="org",
        version=1,
        description="Org-level lock policy.",
        decision_predicates=(
            DecisionPredicate("p3", "description", "contains_any", ("lock",), "flag"),
        ),
        evidence_dag_root="a" * 64,
        evidence_node_ids=("ev-1",),
        uplift_receipt_digest="b" * 64,
        child_contracts=(smartscript,),
    )

    res = validate_contract(org)
    assert res.valid is True
    assert res.checked_contracts == 3
    assert res.zero_harness_leakage is True

    bundle = FacultyBundle(
        bundle_id="bundle-clean-1",
        contracts=(org,),
        evidence_dag_root="a" * 64,
    ).with_computed_digest()
    raw = bundle.serialize()
    reloaded = FacultyBundle.deserialize(raw, verify_digest=True)
    assert validate_bundle(reloaded).valid is True

    # Tampered JSON must fail digest verification
    tampered = raw.replace("Org Policy", "Tampered Policy")
    with pytest.raises(ValueError, match="integrity digest mismatch"):
        FacultyBundle.deserialize(tampered, verify_digest=True)

    # Harness / host path leakage must be rejected
    leaky = LegibleFacultyContract(
        contract_id="c-leaky",
        name="Leaky Contract",
        scale="mind",
        version=1,
        description="Reads " + "/Users/" + "alice/secret from antigravity harness",
        decision_predicates=(
            DecisionPredicate("p4", "description", "contains_any", ("lock",), "flag"),
        ),
        evidence_dag_root="a" * 64,
        evidence_node_ids=("ev-1",),
        uplift_receipt_digest="b" * 64,
    )
    leaky_res = validate_contract(leaky)
    assert leaky_res.valid is False
    assert leaky_res.zero_harness_leakage is False


def test_swap_out_survival_harness_passes_across_model_and_harness_swaps() -> None:
    contract = LegibleFacultyContract(
        contract_id="c-swap-org",
        name="Portable Lock Guard",
        scale="org",
        version=1,
        description="Portable lock timeout detector.",
        decision_predicates=(
            DecisionPredicate("p-err", "error_class", "equals", "LockTimeoutError", "flag"),
            DecisionPredicate("p-desc", "description", "contains_any", ("timeout",), "flag"),
        ),
        evidence_dag_root="c" * 64,
        evidence_node_ids=("ev-1", "ev-2"),
        uplift_receipt_digest="d" * 64,
    )
    bundle = FacultyBundle(
        bundle_id="bundle-swap-365",
        contracts=(contract,),
        evidence_dag_root="c" * 64,
    ).with_computed_digest()

    episodes = [
        {"episode_id": "e1", "description": "Lock  timeout  in merge", "error_class": "LockTimeoutError"},
        {"episode_id": "e2", "description": "Clean build passed", "error_class": ""},
    ]
    substrates = (
        SubstrateProfile("substrate-alpha", "model-family-a", "harness-alpha", "identity"),
        SubstrateProfile("substrate-beta", "model-family-b", "harness-beta", "collapse_ws"),
        SubstrateProfile("substrate-gamma", "model-family-c", "harness-gamma", "case_upper"),
    )
    report = run_swap_survival_harness(bundle, episodes, substrates=substrates)
    assert report.all_passed is True
    assert report.survival_retention_rate == 1.0
    assert report.contract_validity_rate == 1.0
    assert report.behavioral_invariance_rate == 1.0
    assert report.zero_harness_leakage is True
    assert len(report.receipt_digest) == 64


def test_cli_verify_and_long_inline_input_json_succeed_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", "frontier-faculty", "verify", "--json", "--fail-on-violation"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert {"semantic_clustering", "dag_cycle_rejection", "swap_out_survival"} <= set(payload["checks"].keys())

    # >350 char inline JSON must never trigger ENAMETOOLONG
    long_episodes = [
        {
            "episode_id": f"long-ep-{idx}",
            "description": "Worker lock acquisition timed out during merge synchronization phase " + ("details " * 8),
            "error_class": "LockTimeoutError",
            "phase": "merge_sync",
            "symptom_tags": ["lock_contention", "timeout"],
            "invariant_category": "concurrency_safety",
            "family_label": f"distinct_family_{idx}",
        }
        for idx in range(3)
    ]
    inline_json = json.dumps(long_episodes)
    assert len(inline_json) > 350

    proc_cluster = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-faculty",
            "cluster",
            "--input-json",
            inline_json,
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_cluster.returncode == 0, proc_cluster.stderr
    cluster_payload = json.loads(proc_cluster.stdout)
    assert cluster_payload["ok"] is True
    assert cluster_payload["cluster_count"] == 1
