"""Red-team falsification tests for fractalpus.belief_dag.causal_intervention_engine."""

from __future__ import annotations

import json
import math
import sys

import pytest

from fractalpus.belief_dag.causal_intervention_engine import (
    CausalDAGModel,
    CausalEdge,
    CausalNode,
    build_canonical_counterfactual_scm,
    build_simpsons_paradox_dag,
)


# ---------------------------------------------------------------------------
# 1. Simpson's Paradox / Confounder defeat
# ---------------------------------------------------------------------------


def test_simpsons_paradox_do_defeats_observational() -> None:
    dag, truth = build_simpsons_paradox_dag()

    obs_x1 = dag.observational_distribution("Y", evidence={"X": 1})
    obs_x0 = dag.observational_distribution("Y", evidence={"X": 0})
    assert obs_x1[1] == pytest.approx(truth["p_y1_given_x1"], abs=1e-6)
    assert obs_x0[1] == pytest.approx(truth["p_y1_given_x0"], abs=1e-6)

    do_x1 = dag.interventional_distribution("Y", do={"X": 1})
    do_x0 = dag.interventional_distribution("Y", do={"X": 0})
    assert do_x1.inference_method == "exact"
    assert do_x1.distribution[1] == pytest.approx(truth["p_y1_do_x1"], abs=1e-6)
    assert do_x0.distribution[1] == pytest.approx(truth["p_y1_do_x0"], abs=1e-6)
    assert do_x1.expected_value == pytest.approx(truth["p_y1_do_x1"], abs=1e-6)
    assert ("Z", "X") in do_x1.mutilated_edges

    ate_r = dag.average_treatment_effect("X", "Y")
    assert ate_r.ate == pytest.approx(truth["ate"], abs=1e-6)
    assert ate_r.observational_diff == pytest.approx(
        truth["observational_diff"], abs=1e-6
    )
    assert ate_r.confounding_bias == pytest.approx(truth["confounding_bias"], abs=1e-6)
    # Opposite signs: naive observational says harmful, causal do says helpful.
    assert ate_r.ate > 0.0
    assert ate_r.observational_diff is not None and ate_r.observational_diff < 0.0
    assert ate_r.to_dict()["schema_version"] == "CausalATEReceiptV1"
    assert do_x1.to_dict()["schema_version"] == "CausalInterventionReceiptV1"


def test_flat_row_major_cpt_matches_mapping_cpt() -> None:
    dag_map, truth = build_simpsons_paradox_dag()

    dag_flat = CausalDAGModel()
    dag_flat.add_node("Z", cardinality=2, prior=[0.5, 0.5])
    dag_flat.add_node(
        "X",
        cardinality=2,
        parents=("Z",),
        cpt=[0.9, 0.1, 0.1, 0.9],
    )
    dag_flat.add_node(
        "Y",
        cardinality=2,
        parents=("Z", "X"),
        cpt=[0.3, 0.7, 0.1, 0.9, 0.8, 0.2, 0.6, 0.4],
    )

    ate_flat = dag_flat.average_treatment_effect("X", "Y")
    ate_map = dag_map.average_treatment_effect("X", "Y")
    assert ate_flat.ate == pytest.approx(truth["ate"], abs=1e-6)
    assert ate_flat.ate == pytest.approx(ate_map.ate, abs=1e-9)
    assert ate_flat.observational_diff == pytest.approx(
        ate_map.observational_diff, abs=1e-9
    )


# ---------------------------------------------------------------------------
# 2. Exact Pearl Counterfactual Abduction-Action-Prediction
# ---------------------------------------------------------------------------


def test_canonical_counterfactual_scm_exact() -> None:
    scm, truth = build_canonical_counterfactual_scm()

    receipt = scm.counterfactual_query(
        outcome="Y",
        do={"X": 0},
        evidence={"X": 1, "Y": 1},
    )
    assert receipt.method == "exact_joint_abduction"
    assert receipt.distribution[1] == pytest.approx(
        truth["p_cf_y1_do_x0_given_x1_y1"], abs=1e-6
    )
    assert receipt.distribution[0] == pytest.approx(
        truth["p_cf_y0_do_x0_given_x1_y1"], abs=1e-6
    )
    assert receipt.expected_value == pytest.approx(
        truth["p_cf_y1_do_x0_given_x1_y1"], abs=1e-6
    )
    assert receipt.abduced_exogenous_posteriors["U_X"] == pytest.approx(
        [0.0, 1.0], abs=1e-6
    )
    assert receipt.abduced_exogenous_posteriors["U_Y"] == pytest.approx(
        [
            truth["p_u_y_0_abduced"],
            truth["p_u_y_1_abduced"],
            truth["p_u_y_2_abduced"],
        ],
        abs=1e-6,
    )
    assert receipt.to_dict()["schema_version"] == "CausalCounterfactualReceiptV1"


def test_noisy_scm_shared_confounder_counterfactual() -> None:
    # C -> X, C -> Y, X -> Y with stochastic CPTs (tests canonical inverse-CDF)
    scm = CausalDAGModel()
    scm.add_node("C", cardinality=2, prior=[0.6, 0.4])
    scm.add_structural_node(
        "X",
        cardinality=2,
        parents=("C",),
        exogenous_prior=[0.8, 0.2],
        # Usually follows C, flips with prob 0.2
        structural_fn=lambda pa, u: pa[0] if u == 0 else 1 - pa[0],
        exogenous_var="U_X",
    )
    scm.add_structural_node(
        "Y",
        cardinality=2,
        parents=("C", "X"),
        exogenous_prior=[0.7, 0.3],
        # Y = (C AND X) XOR U_Y
        structural_fn=lambda pa, u: (pa[0] & pa[1]) ^ u,
        exogenous_var="U_Y",
    )

    # Analytical calculation for P(Y_{do(X=0)}=1 | X=1, Y=1):
    # Enumerate (U_C, U_X, U_Y) where U_C in {0,1} (p=0.6,0.4):
    ev_prob = 0.0
    cf_y1_prob = 0.0
    for uc, pc in ((0, 0.6), (1, 0.4)):
        for ux, px in ((0, 0.8), (1, 0.2)):
            x_f = uc if ux == 0 else 1 - uc
            if x_f != 1:
                continue
            for uy, py in ((0, 0.7), (1, 0.3)):
                y_f = (uc & x_f) ^ uy
                if y_f != 1:
                    continue
                w = pc * px * py
                ev_prob += w
                y_cf = (uc & 0) ^ uy  # under do(X=0)
                if y_cf == 1:
                    cf_y1_prob += w
    expected_p = cf_y1_prob / ev_prob

    r = scm.counterfactual_query("Y", do={"X": 0}, evidence={"X": 1, "Y": 1})
    assert r.method == "exact_joint_abduction"
    assert r.distribution[1] == pytest.approx(expected_p, abs=1e-6)
    assert r.distribution[0] == pytest.approx(1.0 - expected_p, abs=1e-6)


def test_counterfactual_impossible_evidence_raises() -> None:
    scm, _ = build_canonical_counterfactual_scm()
    # Deterministic violation: make X always 0, then ask for evidence X=1
    mutilated = scm.do({"X": 0})
    with pytest.raises(ValueError, match="zero probability"):
        mutilated.counterfactual_query("Y", do={"X": 1}, evidence={"X": 1})


def test_counterfactual_exogenous_cardinality_gt_4() -> None:
    # Exogenous variable U_Y has 6 states (> FactorGraph max cardinality 4)
    scm = CausalDAGModel()
    scm.add_structural_node(
        "X",
        cardinality=2,
        exogenous_prior=[0.5, 0.5],
        structural_fn=lambda pa, u: u,
    )
    scm.add_structural_node(
        "Y",
        cardinality=2,
        parents=("X",),
        exogenous_prior=[0.1, 0.1, 0.1, 0.2, 0.2, 0.3],
        structural_fn=lambda pa, u: 1 if (u == 0 or (pa[0] == 1 and u in (1, 2, 3))) else 0,
    )
    # Given X=1, Y=1 => U_Y in {0, 1, 2, 3} with total mass 0.5.
    # Under do(X=0), Y=1 iff U_Y == 0 => prob 0.1 / 0.5 = 0.2.
    r = scm.counterfactual_query("Y", do={"X": 0}, evidence={"X": 1, "Y": 1})
    assert r.distribution[1] == pytest.approx(0.2, abs=1e-6)
    assert len(r.abduced_exogenous_posteriors["U_Y"]) == 6


def test_counterfactual_twin_network_bp_fallback() -> None:
    scm, truth = build_canonical_counterfactual_scm()
    # Force twin-network BP path via exact_max_exogenous_states=1
    r = scm.counterfactual_query(
        "Y",
        do={"X": 0},
        evidence={"X": 1, "Y": 1},
        exact_max_exogenous_states=1,
    )
    assert r.method == "twin_network_bp"
    assert r.distribution[1] == pytest.approx(
        truth["p_cf_y1_do_x0_given_x1_y1"], abs=1e-3
    )


# ---------------------------------------------------------------------------
# 3. Cycle detection fail-closed
# ---------------------------------------------------------------------------


def test_cycle_detection_self_loop_2_cycle_3_cycle() -> None:
    # Self-loop
    with pytest.raises(ValueError, match="cycle"):
        CausalEdge("A", "A")
    with pytest.raises(ValueError, match="cycle"):
        CausalNode("A", parents=("A",))

    dag = CausalDAGModel()
    dag.add_node("A", prior=[0.5, 0.5])
    with pytest.raises(ValueError, match="cycle"):
        dag.add_edge("A", "A")

    # 2-cycle: A -> B -> A
    dag.add_node("B", parents=("A",), cpt={(0,): [0.5, 0.5], (1,): [0.5, 0.5]})
    with pytest.raises(ValueError, match="cycle"):
        dag.add_edge("B", "A")
    assert ("B", "A") not in dag.edges
    dag.validate_acyclic()

    # 3-cycle: A -> B -> C -> A
    dag.add_node("C", parents=("B",), cpt={(0,): [0.5, 0.5], (1,): [0.5, 0.5]})
    with pytest.raises(ValueError, match="cycle"):
        dag.add_edge("C", "A")
    assert ("C", "A") not in dag.edges
    assert dag.topological_order() == ["A", "B", "C"]


# ---------------------------------------------------------------------------
# 4. Graph surgery purity
# ---------------------------------------------------------------------------


def test_do_graph_surgery_is_pure_and_severs_only_incoming() -> None:
    dag, _ = build_simpsons_paradox_dag()
    orig_edges = frozenset(dag.edges)
    orig_x_parents = dag.nodes["X"].parents
    orig_x_cpt = dict(dag.nodes["X"].cpt)

    mutilated = dag.do({"X": 1})

    # Original DAG is completely untouched
    assert frozenset(dag.edges) == orig_edges
    assert dag.nodes["X"].parents == orig_x_parents
    assert dag.nodes["X"].cpt == orig_x_cpt
    assert dag.mutilated_edges == ()

    # Mutilated DAG severs incoming (Z -> X) but preserves outgoing (X -> Y) and (Z -> Y)
    assert ("Z", "X") not in mutilated.edges
    assert ("X", "Y") in mutilated.edges
    assert ("Z", "Y") in mutilated.edges
    assert mutilated.nodes["X"].parents == ()
    assert mutilated.nodes["X"].cpt == {(): (0.0, 1.0)}
    assert mutilated.mutilated_edges == (("Z", "X"),)


# ---------------------------------------------------------------------------
# 5. EVOI selection on confounded decision problem
# ---------------------------------------------------------------------------


def test_evoi_picks_causally_optimal_action_under_confounding() -> None:
    dag, truth = build_simpsons_paradox_dag()

    # Observational correlation falsely favors X=0 (0.65 > 0.45),
    # whereas true causal intervention favors X=1 (0.65 > 0.45).
    evoi = dag.expected_value_of_intervention(
        decision_var="X",
        utility_fn=[0.0, 1.0],
        target_var="Y",
    )
    assert evoi.best_state == 1
    assert evoi.state_utilities[1] == pytest.approx(truth["p_y1_do_x1"], abs=1e-6)
    assert evoi.state_utilities[0] == pytest.approx(truth["p_y1_do_x0"], abs=1e-6)
    # Baseline observational P(Y=1) = 0.5*0.45 + 0.5*0.65 = 0.55
    assert evoi.baseline_expected_utility == pytest.approx(0.55, abs=1e-6)
    assert evoi.value_of_intervention == pytest.approx(0.10, abs=1e-6)
    assert evoi.to_dict()["schema_version"] == "CausalEVOIReceiptV1"

    # Callable utility_fn form produces identical decision.
    evoi_fn = dag.expected_value_of_intervention(
        decision_var="X",
        utility_fn=lambda marginals: marginals["Y"][1],
    )
    assert evoi_fn.best_state == 1
    assert evoi_fn.best_expected_utility == pytest.approx(
        evoi.best_expected_utility, abs=1e-9
    )


# ---------------------------------------------------------------------------
# 6. JSON serialization round-trip
# ---------------------------------------------------------------------------


def test_json_roundtrip_preserves_interventional_and_counterfactual() -> None:
    dag, truth_s = build_simpsons_paradox_dag()
    dag_rt = CausalDAGModel.from_dict(json.loads(json.dumps(dag.to_dict())))
    assert dag_rt.average_treatment_effect("X", "Y").ate == pytest.approx(
        truth_s["ate"], abs=1e-9
    )

    scm, truth_cf = build_canonical_counterfactual_scm()
    scm_rt = CausalDAGModel.from_dict(json.loads(json.dumps(scm.to_dict())))
    r_orig = scm.counterfactual_query("Y", do={"X": 0}, evidence={"X": 1, "Y": 1})
    r_rt = scm_rt.counterfactual_query("Y", do={"X": 0}, evidence={"X": 1, "Y": 1})
    assert r_rt.distribution == pytest.approx(r_orig.distribution, abs=1e-9)
    assert r_rt.distribution[1] == pytest.approx(
        truth_cf["p_cf_y1_do_x0_given_x1_y1"], abs=1e-6
    )
    assert frozenset(r_rt.abduced_exogenous_posteriors) == frozenset(
        r_orig.abduced_exogenous_posteriors
    )
    for u_key, expected_vals in r_orig.abduced_exogenous_posteriors.items():
        assert r_rt.abduced_exogenous_posteriors[u_key] == pytest.approx(
            expected_vals, abs=1e-9
        )


# ---------------------------------------------------------------------------
# 7. Pure stdlib / hygiene / validation checks
# ---------------------------------------------------------------------------


def test_validation_fail_closed_and_pure_stdlib() -> None:
    dag = CausalDAGModel()

    # Invalid probabilities (don't sum to 1, negative, NaN, inf)
    with pytest.raises(ValueError):
        dag.add_node("BAD1", prior=[0.3, 0.3])
    with pytest.raises(ValueError):
        dag.add_node("BAD2", prior=[-0.1, 1.1])
    with pytest.raises(ValueError):
        dag.add_node("BAD3", prior=[math.nan, 0.5])
    with pytest.raises(ValueError):
        dag.add_node("BAD4", prior=[math.inf, 0.0])

    # Invalid cardinality
    with pytest.raises(ValueError):
        dag.add_node("BAD_CARD_LO", cardinality=1, prior=[1.0])
    with pytest.raises(ValueError):
        dag.add_node("BAD_CARD_HI", cardinality=5, prior=[0.2] * 5)

    # Arity > 4 (more than 3 parents)
    for name in ("P1", "P2", "P3", "P4"):
        dag.add_node(name, prior=[0.5, 0.5])
    with pytest.raises(ValueError, match="maximum supported is 3"):
        dag.add_node("OVER", parents=("P1", "P2", "P3", "P4"), cpt=[0.5] * 32)

    # Invalid intervention state / unknown variable
    with pytest.raises(ValueError):
        dag.do({"P1": 2})
    with pytest.raises(ValueError):
        dag.do({"NONEXISTENT": 0})

    # Verify causal engine module has zero third-party imports loaded from itself
    mod = sys.modules["fractalpus.belief_dag.causal_intervention_engine"]
    src = open(mod.__file__, encoding="utf-8").read()
    for banned in ("numpy", "scipy", "torch", "pandas", "networkx", "pgmpy"):
        assert f"import {banned}" not in src
        assert f"from {banned}" not in src
