"""Behavioral red-team tests for the F5.1 Bayesian Belief Factor Graph & Reopen Bridge."""

from __future__ import annotations

import itertools
import json
import math
from pathlib import Path

import pytest

from fractalpus.belief_dag import (
    FactorGraph,
    FactorNode,
    InferenceReceipt,
    VariableNode,
    exact_marginals,
    kl_divergence_bits,
    logsumexp,
    run_loopy_bp,
)
from fractalpus.consolidation.supersession_graph import BeliefSupersessionGraph
from fractalpus.reopen_radar.bayesian_bridge import (
    BayesianReopenBridge,
    BridgeAlert,
    BridgeReceipt,
)
from fractalpus.reopen_radar.registry import ReopenRadarRegistry


def _brute_force_partition_and_map(
    graph: FactorGraph,
) -> tuple[float, dict[str, int]]:
    """Independent brute-force computation of log(Z) and exact MAP assignment."""
    var_ids = list(graph.variables.keys())
    cards = [graph.variables[v].cardinality for v in var_ids]
    idx_map = {v: i for i, v in enumerate(var_ids)}

    log_weights: list[float] = []
    best_lw = -math.inf
    best_assign: dict[str, int] = {}

    for assignment in itertools.product(*(range(c) for c in cards)):
        lw = 0.0
        for v in var_ids:
            node = graph.variables[v]
            if node.prior_log_potentials is not None:
                lw += node.prior_log_potentials[assignment[idx_map[v]]]
        for factor in graph.factors.values():
            f_idx = 0
            for sv in factor.scope:
                f_idx = f_idx * graph.variables[sv].cardinality + assignment[idx_map[sv]]
            lw += factor.log_potentials[f_idx]
        log_weights.append(lw)
        if lw > best_lw:
            best_lw = lw
            best_assign = {v: assignment[idx_map[v]] for v in var_ids}

    return logsumexp(log_weights), best_assign


def _assert_valid_simplex(dist: list[float], *, tol: float = 1e-9) -> None:
    assert dist, "marginal distribution must be non-empty"
    for p in dist:
        assert math.isfinite(p), f"non-finite marginal entry: {p!r}"
        assert p >= -tol, f"negative marginal entry: {p!r}"
    assert math.isclose(sum(dist), 1.0, abs_tol=tol), f"marginal sum {sum(dist)} != 1.0"


# ---------------------------------------------------------------------------
# 1. Exact brute-force vs damped log-domain LBP (sum_product & max_product)
# ---------------------------------------------------------------------------


def test_lbp_matches_exact_marginals_on_chain_tree() -> None:
    g = FactorGraph()
    g.add_variable("a", prior=[0.2, 0.8])
    g.add_variable("b", prior=[0.6, 0.4])
    g.add_variable("c", prior=[0.3, 0.7])
    g.add_variable("d", prior=[0.5, 0.5])

    g.add_table_factor("f_ab", ("a", "b"), (1.2, -0.4, -0.3, 0.9))
    g.add_table_factor("f_bc", ("b", "c"), (0.7, -0.8, -0.2, 1.1))
    g.add_table_factor("f_cd", ("c", "d"), (0.1, 0.5, 1.3, -0.7))

    exact = exact_marginals(g)
    receipt = run_loopy_bp(g, mode="sum_product", damping=0.5, max_iter=100, tol=1e-7)

    assert isinstance(receipt, InferenceReceipt)
    assert receipt.converged is True
    assert receipt.fallback_used == "none"
    for vid in ("a", "b", "c", "d"):
        _assert_valid_simplex(receipt.marginals[vid])
        for p_bp, p_ex in zip(receipt.marginals[vid], exact[vid]):
            assert abs(p_bp - p_ex) < 1e-4, f"{vid}: bp={p_bp} vs exact={p_ex}"


def test_lbp_matches_exact_on_mixed_cardinality_star_tree() -> None:
    g = FactorGraph()
    g.add_variable("root", cardinality=3, prior=[0.2, 0.5, 0.3])
    g.add_variable("leaf1", cardinality=2, prior=[0.4, 0.6])
    g.add_variable("leaf2", cardinality=3, prior=[0.1, 0.2, 0.7])

    g.add_table_factor("f1", ("root", "leaf1"), (1.0, -0.5, 0.2, 0.8, -0.6, 0.4))
    g.add_table_factor(
        "f2",
        ("root", "leaf2"),
        (0.5, -0.2, 0.3, -0.4, 1.1, 0.0, 0.2, -0.7, 0.9),
    )

    exact = exact_marginals(g)
    receipt = run_loopy_bp(g, mode="sum_product", damping=0.4, max_iter=100, tol=1e-7)

    assert receipt.converged is True
    assert receipt.fallback_used == "none"
    for vid in ("root", "leaf1", "leaf2"):
        _assert_valid_simplex(receipt.marginals[vid])
        for p_bp, p_ex in zip(receipt.marginals[vid], exact[vid]):
            assert abs(p_bp - p_ex) < 1e-4


def test_max_product_map_matches_brute_force() -> None:
    g = FactorGraph()
    g.add_variable("x1", prior=[0.35, 0.65])
    g.add_variable("x2", prior=[0.55, 0.45])
    g.add_variable("x3", prior=[0.4, 0.6])

    g.add_table_factor("f12", ("x1", "x2"), (0.4, 1.5, -0.2, 0.9))
    g.add_table_factor("f23", ("x2", "x3"), (0.8, -0.6, 0.3, 1.4))

    _, expected_map = _brute_force_partition_and_map(g)
    receipt = run_loopy_bp(g, mode="max_product", damping=0.3, max_iter=100, tol=1e-7)

    assert receipt.mode == "max_product"
    assert receipt.converged is True
    assert receipt.map_assignment == expected_map
    for vid, dist in receipt.marginals.items():
        _assert_valid_simplex(dist)
        assert receipt.map_assignment[vid] == dist.index(max(dist))


# ---------------------------------------------------------------------------
# 2. Extreme log potentials & numerical stability
# ---------------------------------------------------------------------------


def test_logsumexp_extreme_values_and_empty() -> None:
    assert logsumexp([]) == -math.inf
    assert logsumexp([-math.inf, -math.inf]) == -math.inf
    val_hi = logsumexp([500.0, 500.0])
    assert math.isfinite(val_hi) and math.isclose(val_hi, 500.0 + math.log(2.0), rel_tol=1e-9)
    val_lo = logsumexp([-1000.0, -1000.0])
    assert math.isfinite(val_lo) and math.isclose(val_lo, -1000.0 + math.log(2.0), rel_tol=1e-9)
    val_mix = logsumexp([-math.inf, -500.0, 500.0])
    assert math.isfinite(val_mix) and math.isclose(val_mix, 500.0, rel_tol=1e-9)


def test_extreme_log_potentials_zero_nans_valid_simplex() -> None:
    g = FactorGraph()
    g.add_variable("a")
    g.add_variable("b")
    g.add_variable("c")

    g.add_table_factor("f_ab", ("a", "b"), (500.0, -500.0, -1000.0, 499.0))
    g.add_table_factor("f_bc", ("b", "c"), (-math.inf, -500.0, 500.0, -math.inf))

    receipt = run_loopy_bp(g, mode="sum_product", damping=0.5, max_iter=50, tol=1e-6)
    assert math.isfinite(receipt.bethe_free_energy)
    for vid in ("a", "b", "c"):
        _assert_valid_simplex(receipt.marginals[vid], tol=1e-9)


# ---------------------------------------------------------------------------
# 3. Frustrated cyclic graph non-convergence & fallback behavior
# ---------------------------------------------------------------------------


def _make_frustrated_triangle() -> FactorGraph:
    g = FactorGraph()
    for vid in ("n1", "n2", "n3"):
        g.add_variable(vid, prior=[0.5, 0.5])
    # Strong antiferromagnetic (anti-correlated) pairwise potentials on a 3-cycle
    anti = (-5.0, 5.0, 5.0, -5.0)
    g.add_table_factor("e12", ("n1", "n2"), anti)
    g.add_table_factor("e23", ("n2", "n3"), anti)
    g.add_table_factor("e31", ("n3", "n1"), anti)
    return g


def test_frustrated_cycle_conservative_prior_fallback() -> None:
    g = _make_frustrated_triangle()
    # Add asymmetric priors so undamped BP oscillates across the frustrated cycle
    g.variables["n1"] = VariableNode("n1", prior_log_potentials=(math.log(0.49), math.log(0.51)))
    receipt = run_loopy_bp(
        g,
        mode="sum_product",
        damping=0.0,
        max_iter=3,
        tol=1e-9,
        exact_fallback_max_states=0,
    )
    assert receipt.converged is False
    assert receipt.fallback_used == "conservative_prior"
    assert math.isfinite(receipt.bethe_free_energy)
    for vid in ("n1", "n2", "n3"):
        _assert_valid_simplex(receipt.marginals[vid], tol=1e-9)


def test_frustrated_cycle_exact_enumeration_fallback() -> None:
    g = _make_frustrated_triangle()
    g.variables["n1"] = VariableNode("n1", prior_log_potentials=(math.log(0.49), math.log(0.51)))
    expected = exact_marginals(g)

    receipt = run_loopy_bp(
        g,
        mode="sum_product",
        damping=0.0,
        max_iter=3,
        tol=1e-9,
        exact_fallback_max_states=64,
    )
    assert receipt.converged is False
    assert receipt.fallback_used == "exact_enumeration"
    for vid in ("n1", "n2", "n3"):
        _assert_valid_simplex(receipt.marginals[vid], tol=1e-9)
        for p_bp, p_ex in zip(receipt.marginals[vid], expected[vid]):
            assert math.isclose(p_bp, p_ex, abs_tol=1e-9)


# ---------------------------------------------------------------------------
# 4. Factor builders & JSON round-trip
# ---------------------------------------------------------------------------


def test_noisy_or_single_and_multi_parent_with_leak() -> None:
    # Single parent pinned to False -> P(child=1) == leak
    g1 = FactorGraph()
    g1.add_variable("c")
    g1.add_variable("p1")
    g1.add_noisy_or_factor("or1", "c", ("p1",), parent_weights=(0.85,), leak=0.05)
    g1.add_hard_constraint_factor("pin_p1", "p1", forbidden_states=(1,))
    m1 = exact_marginals(g1)
    assert math.isclose(m1["c"][1], 0.05, abs_tol=1e-6)

    # Multi-parent both True -> P(c=0) = (1 - leak) * (1 - w1) * (1 - w2)
    g2 = FactorGraph()
    g2.add_variable("c")
    g2.add_variable("p1")
    g2.add_variable("p2")
    g2.add_noisy_or_factor("or2", "c", ("p1", "p2"), parent_weights=(0.6, 0.7), leak=0.1)
    g2.add_hard_constraint_factor("pin_p1", "p1", forbidden_states=(0,))
    g2.add_hard_constraint_factor("pin_p2", "p2", forbidden_states=(0,))
    m2 = exact_marginals(g2)
    expected_p0 = (1.0 - 0.1) * (1.0 - 0.6) * (1.0 - 0.7)
    assert math.isclose(m2["c"][0], expected_p0, abs_tol=1e-6)
    assert math.isclose(m2["c"][1], 1.0 - expected_p0, abs_tol=1e-6)


def test_noisy_and_single_and_multi_parent_inhibit_noise() -> None:
    # Multi-parent with both True -> P(c=1) = (1 - noise) * (1 - inh1) * (1 - inh2)
    g1 = FactorGraph()
    g1.add_variable("c")
    g1.add_variable("p1")
    g1.add_variable("p2")
    g1.add_noisy_and_factor("and1", "c", ("p1", "p2"), parent_inhibit=(0.1, 0.2), noise=0.05)
    g1.add_hard_constraint_factor("pin_p1", "p1", forbidden_states=(0,))
    g1.add_hard_constraint_factor("pin_p2", "p2", forbidden_states=(0,))
    m1 = exact_marginals(g1)
    expected_p1 = (1.0 - 0.05) * (1.0 - 0.1) * (1.0 - 0.2)
    assert math.isclose(m1["c"][1], expected_p1, abs_tol=1e-6)

    # One parent False -> P(c=1) == noise
    g2 = FactorGraph()
    g2.add_variable("c")
    g2.add_variable("p1")
    g2.add_variable("p2")
    g2.add_noisy_and_factor("and2", "c", ("p1", "p2"), parent_inhibit=(0.1, 0.2), noise=0.04)
    g2.add_hard_constraint_factor("pin_p1", "p1", forbidden_states=(0,))
    g2.add_hard_constraint_factor("pin_p2", "p2", forbidden_states=(1,))
    m2 = exact_marginals(g2)
    assert math.isclose(m2["c"][1], 0.04, abs_tol=1e-6)

    # Single parent True
    g3 = FactorGraph()
    g3.add_variable("c")
    g3.add_variable("p1")
    g3.add_noisy_and_factor("and3", "c", ("p1",), parent_inhibit=(0.15,), noise=0.02)
    g3.add_hard_constraint_factor("pin_p1", "p1", forbidden_states=(0,))
    m3 = exact_marginals(g3)
    assert math.isclose(m3["c"][1], (1.0 - 0.02) * (1.0 - 0.15), abs_tol=1e-6)


def test_supersession_exclusion_active_and_inactive() -> None:
    # Active exclusion: if b is pinned True, a MUST be False
    g_active = FactorGraph()
    g_active.add_variable("a", prior=[0.2, 0.8])
    g_active.add_variable("b", prior=[0.2, 0.8])
    g_active.add_supersession_exclusion_factor("sup", "a", "b", active=True)
    g_active.add_hard_constraint_factor("pin_b", "b", forbidden_states=(0,))
    m_active = exact_marginals(g_active)
    assert m_active["a"][1] == 0.0
    assert m_active["a"][0] == 1.0

    # Inactive exclusion: a keeps its prior [0.2, 0.8]
    g_inactive = FactorGraph()
    g_inactive.add_variable("a", prior=[0.2, 0.8])
    g_inactive.add_variable("b", prior=[0.2, 0.8])
    g_inactive.add_supersession_exclusion_factor("sup", "a", "b", active=False)
    g_inactive.add_hard_constraint_factor("pin_b", "b", forbidden_states=(0,))
    m_inactive = exact_marginals(g_inactive)
    assert math.isclose(m_inactive["a"][1], 0.8, abs_tol=1e-6)


def test_verification_evidence_and_pheromone_factors() -> None:
    g_hi = FactorGraph()
    g_hi.add_variable("v")
    g_hi.add_verification_evidence_factor("ev", "v", verified_score=0.95, strength=2.5)
    assert exact_marginals(g_hi)["v"][1] > 0.9

    g_lo = FactorGraph()
    g_lo.add_variable("v")
    g_lo.add_verification_evidence_factor("ev", "v", verified_score=0.05, strength=2.5)
    assert exact_marginals(g_lo)["v"][1] < 0.1

    # Pheromone attract vs repel and temperature scaling
    g_att_cold = FactorGraph()
    g_att_cold.add_variable("p")
    g_att_cold.add_pheromone_prior_factor("ph", "p", attract_strength=2.0, repel_strength=0.0, temperature=0.5)
    p_att_cold = exact_marginals(g_att_cold)["p"][1]

    g_att_warm = FactorGraph()
    g_att_warm.add_variable("p")
    g_att_warm.add_pheromone_prior_factor("ph", "p", attract_strength=2.0, repel_strength=0.0, temperature=4.0)
    p_att_warm = exact_marginals(g_att_warm)["p"][1]

    g_repel = FactorGraph()
    g_repel.add_variable("p")
    g_repel.add_pheromone_prior_factor("ph", "p", attract_strength=0.0, repel_strength=2.0, temperature=1.0)
    p_repel = exact_marginals(g_repel)["p"][1]

    assert p_att_cold > p_att_warm > 0.5 > p_repel


def test_hard_constraint_forbids_state_strictly() -> None:
    g = FactorGraph()
    g.add_variable("s", cardinality=3, prior=[0.5, 0.3, 0.2])
    g.add_hard_constraint_factor("hc", "s", forbidden_states=(1,))
    m = exact_marginals(g)
    assert m["s"][1] == 0.0
    assert math.isclose(m["s"][0], 0.5 / 0.7, abs_tol=1e-9)
    assert math.isclose(m["s"][2], 0.2 / 0.7, abs_tol=1e-9)


def test_factor_graph_json_round_trip_preserves_minus_inf() -> None:
    g = FactorGraph()
    g.add_variable("a", prior=[0.0, 1.0], state_names=("off", "on"))
    g.add_variable("b", prior=[0.4, 0.6])
    g.add_supersession_exclusion_factor("sup", "a", "b", active=True)
    g.add_verification_evidence_factor("ev", "b", verified_score=0.9, strength=1.5)

    payload = json.dumps(g.to_dict(), allow_nan=False)
    decoded = json.loads(payload)
    restored = FactorGraph.from_dict(decoded)

    assert restored.variables["a"].prior_log_potentials == (-math.inf, 0.0)
    assert restored.factors["sup"].log_potentials[3] == -math.inf
    assert exact_marginals(restored) == exact_marginals(g)


# ---------------------------------------------------------------------------
# 5. Bethe Free Energy & KL-divergence surprise alerts
# ---------------------------------------------------------------------------


def test_bethe_free_energy_matches_negative_log_z_on_tree() -> None:
    g = FactorGraph()
    g.add_variable("a", prior=[0.3, 0.7])
    g.add_variable("b", prior=[0.6, 0.4])
    g.add_variable("c", prior=[0.5, 0.5])
    g.add_table_factor("f_ab", ("a", "b"), (0.9, -0.3, -0.4, 1.2))
    g.add_table_factor("f_bc", ("b", "c"), (-0.2, 0.8, 1.0, -0.5))

    log_z, _ = _brute_force_partition_and_map(g)
    receipt = run_loopy_bp(g, mode="sum_product", damping=0.4, max_iter=100, tol=1e-8)

    assert receipt.converged is True
    assert math.isfinite(receipt.bethe_free_energy)
    assert abs(receipt.bethe_free_energy - (-log_z)) < 1e-3


def test_kl_divergence_and_surprise_alert_behavior() -> None:
    assert math.isclose(kl_divergence_bits([0.5, 0.5], [0.5, 0.5]), 0.0, abs_tol=1e-9)
    assert kl_divergence_bits([0.99, 0.01], [0.1, 0.9]) > 1.5

    # Without evidence: belief stays at prior -> no surprise
    g_calm = FactorGraph()
    g_calm.add_variable("h", prior=[0.5, 0.5])
    r_calm = run_loopy_bp(g_calm, kl_surprise_threshold_bits=0.25)
    assert "h" not in r_calm.kl_surprises

    # With strong contradictory evidence: belief shifts sharply -> surprise recorded
    g_shock = FactorGraph()
    g_shock.add_variable("h", prior=[0.2, 0.8])
    g_shock.add_verification_evidence_factor("contra", "h", verified_score=0.0, strength=4.0)
    r_shock = run_loopy_bp(g_shock, kl_surprise_threshold_bits=0.25)
    assert "h" in r_shock.kl_surprises
    assert r_shock.kl_surprises["h"] >= 0.25


# ---------------------------------------------------------------------------
# 6. Validation / fail-closed tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_card", [1, 5, 0, -2])
def test_invalid_cardinality_rejected(bad_card: int) -> None:
    with pytest.raises(ValueError):
        VariableNode("bad", cardinality=bad_card)


def test_duplicate_variables_in_scope_rejected() -> None:
    with pytest.raises(ValueError):
        FactorNode("dup", ("a", "a"), (0.0, 0.0, 0.0, 0.0))


def test_mismatched_log_potentials_length_rejected() -> None:
    g = FactorGraph()
    g.add_variable("a")
    g.add_variable("b")
    with pytest.raises(ValueError):
        g.add_table_factor("bad_len", ("a", "b"), (0.0, 0.0, 0.0))


@pytest.mark.parametrize("bad_val", [math.nan, math.inf])
def test_nan_and_plus_inf_rejected(bad_val: float) -> None:
    with pytest.raises(ValueError):
        VariableNode("v", prior_log_potentials=(0.0, bad_val))
    with pytest.raises(ValueError):
        FactorNode("f", ("v",), (0.0, bad_val))


@pytest.mark.parametrize("bad_prior", [[0.0, 0.0], [-0.2, 1.2], [0.5, 0.3, 0.2]])
def test_invalid_prior_rejected(bad_prior: list[float]) -> None:
    g = FactorGraph()
    with pytest.raises(ValueError):
        g.add_variable("x", cardinality=2, prior=bad_prior)


def test_invalid_mode_and_bp_params_rejected() -> None:
    g = FactorGraph()
    g.add_variable("x")
    with pytest.raises(ValueError):
        run_loopy_bp(g, mode="gibbs")
    with pytest.raises(ValueError):
        run_loopy_bp(g, damping=1.0)
    with pytest.raises(ValueError):
        run_loopy_bp(g, max_iter=0)
    with pytest.raises(ValueError):
        run_loopy_bp(g, tol=-1e-3)


def test_invalid_hard_constraint_state_rejected() -> None:
    g = FactorGraph()
    g.add_variable("x", cardinality=2)
    with pytest.raises(ValueError):
        g.add_hard_constraint_factor("hc", "x", forbidden_states=(2,))


def test_exact_marginals_respects_max_states_guard() -> None:
    g = FactorGraph()
    for i in range(4):
        g.add_variable(f"v{i}", cardinality=2)
    g.add_table_factor("f01", ("v0", "v1"), (0.0, 0.1, 0.1, 0.0))
    g.add_table_factor("f12", ("v1", "v2"), (0.0, 0.1, 0.1, 0.0))
    g.add_table_factor("f23", ("v2", "v3"), (0.0, 0.1, 0.1, 0.0))
    with pytest.raises(ValueError):
        exact_marginals(g, max_states=8)


# ---------------------------------------------------------------------------
# 7. Live BayesianReopenBridge integration tests
# ---------------------------------------------------------------------------


def test_bridge_contradicting_superseder_reopens_dormant_hypothesis(tmp_path: Path) -> None:
    dag_path = tmp_path / "belief_supersession_dag.jsonl"
    radar_path = tmp_path / "reopen_radar.jsonl"

    sup_graph = BeliefSupersessionGraph(dag_path)
    sup_graph.add_edge(
        "hyp_dormant",
        "belief_superseder",
        reason="Superseded by newer empirical run",
        expiry_utc="2030-01-01T00:00:00Z",
        recorded_at_utc="2026-01-01T00:00:00Z",
    )

    radar = ReopenRadarRegistry(radar_path, repo_root=tmp_path)
    radar.register(
        hypothesis_id="hyp_dormant",
        title="Dormant hypothesis under test",
        reason_deferred="superseded",
        status="dormant",
        now_utc="2026-01-01T00:00:00Z",
    )

    bridge = BayesianReopenBridge(sup_graph, radar_registry=radar)
    receipt = bridge.evaluate_and_bridge(
        contradicted_beliefs=("belief_superseder",),
        posterior_reopen_threshold=0.70,
        now_utc="2026-06-01T00:00:00Z",
        record_to_radar=True,
    )

    assert isinstance(receipt, BridgeReceipt)
    assert receipt.active_edges_count == 1
    assert receipt.expired_edges_pruned == 0
    assert receipt.inference_receipt.marginals["belief_superseder"][1] < 0.1
    assert "hyp_dormant" in receipt.reopened_ids

    alerts_by_id = {a.hypothesis_id: a for a in receipt.alerts}
    assert "hyp_dormant" in alerts_by_id
    alert = alerts_by_id["hyp_dormant"]
    assert isinstance(alert, BridgeAlert)
    assert alert.triggered_reopen is True
    assert alert.posterior_true >= 0.70

    entry = radar.get("hyp_dormant")
    assert entry is not None
    assert entry.status == "reopened_for_trial"

    # Receipt serializes cleanly without NaN/Infinity
    serialized = json.dumps(receipt.to_dict(), allow_nan=False)
    assert "hyp_dormant" in serialized


def test_bridge_prunes_expired_supersession_via_resolve_active_belief(tmp_path: Path) -> None:
    dag_path = tmp_path / "belief_supersession_dag.jsonl"
    radar_path = tmp_path / "reopen_radar.jsonl"

    sup_graph = BeliefSupersessionGraph(dag_path)
    sup_graph.add_edge(
        "hyp_expired",
        "belief_temp_winner",
        reason="Temporary override until benchmark refresh",
        expiry_utc="2026-05-01T00:00:00Z",
        recorded_at_utc="2026-01-01T00:00:00Z",
    )

    # Confirm direct resolve_active_belief returns the original belief past expiry
    assert (
        sup_graph.resolve_active_belief("hyp_expired", now_utc="2026-06-01T00:00:00Z")
        == "hyp_expired"
    )

    radar = ReopenRadarRegistry(radar_path, repo_root=tmp_path)
    radar.register(
        hypothesis_id="hyp_expired",
        title="Expired supersession hypothesis",
        reason_deferred="superseded",
        status="dormant",
        now_utc="2026-01-01T00:00:00Z",
    )

    bridge = BayesianReopenBridge(sup_graph, radar_registry=radar)
    receipt = bridge.evaluate_and_bridge(
        posterior_reopen_threshold=0.70,
        now_utc="2026-06-01T00:00:00Z",
        record_to_radar=True,
    )

    assert receipt.expired_edges_pruned >= 1
    assert receipt.active_edges_count == 0
    assert "hyp_expired" in receipt.reopened_ids
    entry = radar.get("hyp_expired")
    assert entry is not None
    assert entry.status == "reopened_for_trial"
