"""Behavioral falsification tests for Frontier F2: DGM Lineage & Cross-Family Pareto Arena.

Covers:
1. Paired-bootstrap Pareto soundness (trade-offs, strict LCB dominance, eviction,
   rejection + Negative Ledger, CI determinism, budget mismatch / missing tasks).
2. Anti-Goodhart holdout rejection & Negative Ledger SHA-256 verification.
3. Holdout seal verification, Negative Ledger gate, and holdout-gap auto-freeze.
4. DGM Performance x Inverse-Children stepping-stone math, extreme sigmoid stability,
   deterministic seeded selection, ancestry/descendants/entropy, atomic I/O roundtrip.
5. Dynamic config-loader family resolution & open-set custom families.
6. Real consumer wiring via ``evolve_repo_strategies`` and package exports.

Zero hardcoded model literals anywhere in this file.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

import fractalpus.arena_v2 as arena_v2_pkg
import fractalpus.evolution as evolution_pkg
from fractalpus.arena_v2.coevolving_shadow_ring import (
    HOLDOUT_SEAL_SHA256,
    CoevolvingShadowRing,
    ShadowRingConfig,
)
from fractalpus.arena_v2.cross_family_pareto_arena import (
    CandidateEvaluation,
    CrossFamilyParetoArena,
    FixedBudgetSpec,
    lcb_dominates,
    paired_bootstrap_ci,
    resolve_configured_families,
)
from fractalpus.arena_v2.eval_firewall import (
    EvalFirewallVerdict,
    NegativeLedgerStore,
)
from fractalpus.evolution.dgm_lineage_tournament import (
    DGMLineageArchive,
    DGMSelectionConfig,
    sigmoid,
)
from fractalpus.evolution.runtime import evolve_repo_strategies

_BUDGET_TASKS = ("t1", "t2", "t3", "t4", "t5", "t6")


def _make_budget(budget_id: str = "budget_f2_v1", seed: int = 17) -> FixedBudgetSpec:
    return FixedBudgetSpec(
        budget_id=budget_id,
        task_ids=_BUDGET_TASKS,
        max_tasks=len(_BUDGET_TASKS),
        seed=seed,
    )


def _uniform_scores(
    accuracy: float,
    latency: float,
    *,
    task_ids: tuple[str, ...] = _BUDGET_TASKS,
) -> dict[str, dict[str, float]]:
    return {
        tid: {"accuracy": accuracy, "latency_score": latency}
        for tid in task_ids
    }


def _make_candidate(
    candidate_id: str,
    *,
    family: str = "family_alpha",
    budget_id: str = "budget_f2_v1",
    per_task_objectives: dict[str, dict[str, float]] | None = None,
    accuracy: float = 0.80,
    latency: float = 0.80,
    train_score: float | None = 0.80,
    holdout_score: float | None = 0.78,
    holdout_seal_sha256: str | None = HOLDOUT_SEAL_SHA256,
    immutable_rails_clean: bool = True,
    firewall_verdict: EvalFirewallVerdict | None = None,
    target_path: str = "fractalpus/evolution/runtime.py",
) -> CandidateEvaluation:
    scores = (
        per_task_objectives
        if per_task_objectives is not None
        else _uniform_scores(accuracy, latency)
    )
    return CandidateEvaluation(
        candidate_id=candidate_id,
        family=family,
        budget_id=budget_id,
        per_task_objectives=scores,
        train_score=train_score,
        holdout_score=holdout_score,
        holdout_seal_sha256=holdout_seal_sha256,
        immutable_rails_clean=immutable_rails_clean,
        firewall_verdict=firewall_verdict,
        target_path=target_path,
        proposal_id=f"prop_{candidate_id}",
    )


def _make_arena(
    tmp_path: Path,
    *,
    budget: FixedBudgetSpec | None = None,
    holdout_gap_tolerance: float = 0.15,
    shadow_ring: CoevolvingShadowRing | None = None,
    n_resamples: int = 200,
) -> tuple[CrossFamilyParetoArena, NegativeLedgerStore]:
    ledger_path = tmp_path / "negative_ledger.jsonl"
    ledger = NegativeLedgerStore(ledger_path)
    arena = CrossFamilyParetoArena(
        budget=budget or _make_budget(),
        negative_ledger=ledger,
        holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
        shadow_ring=shadow_ring,
        holdout_gap_tolerance=holdout_gap_tolerance,
        n_resamples=n_resamples,
        alpha=0.05,
        repo_root=tmp_path,
    )
    return arena, ledger


# ---------------------------------------------------------------------------
# 1. Paired-Bootstrap Pareto Soundness
# ---------------------------------------------------------------------------


def test_pareto_tradeoff_candidates_coexist_on_frontier(tmp_path: Path) -> None:
    arena, _ = _make_arena(tmp_path)
    cand_a = _make_candidate("cand_a", family="family_alpha", accuracy=0.92, latency=0.55)
    cand_b = _make_candidate("cand_b", family="family_beta", accuracy=0.60, latency=0.94)

    r_a = arena.evaluate_and_admit(cand_a)
    r_b = arena.evaluate_and_admit(cand_b)

    assert r_a.promoted is True
    assert r_a.decision == "PROMOTED"
    assert r_b.promoted is True
    assert r_b.decision == "PROMOTED"
    assert {"cand_a", "cand_b"}.issubset(arena.frontier)
    assert len(arena.frontier) == 2

    ok, violations = arena.verify_frontier_invariant()
    assert ok is True
    assert violations == []


def test_pareto_strict_lcb_upgrade_evicts_dominated_elite(tmp_path: Path) -> None:
    budget = _make_budget()
    arena, _ = _make_arena(tmp_path, budget=budget)
    base = _make_candidate("base_elite", family="family_alpha", accuracy=0.70, latency=0.65)
    upgrade = _make_candidate(
        "strict_upgrade",
        family="family_gamma",
        accuracy=0.85,
        latency=0.65,
    )

    assert arena.evaluate_and_admit(base).promoted is True
    receipt = arena.evaluate_and_admit(upgrade)

    assert receipt.promoted is True
    assert "base_elite" in receipt.evicted_elites
    assert "base_elite" not in arena.frontier
    assert "strict_upgrade" in arena.frontier
    assert ("base_elite", "strict_upgrade") in arena.evicted_history

    dom, cis = lcb_dominates(upgrade, base, budget=budget, n_resamples=200, alpha=0.05)
    assert dom is True
    assert cis["accuracy"].lcb > 0.0
    assert cis["latency_score"].lcb >= 0.0


def test_pareto_dominated_candidate_rejected_and_logged(tmp_path: Path) -> None:
    arena, ledger = _make_arena(tmp_path)
    elite = _make_candidate("strong_elite", family="family_alpha", accuracy=0.90, latency=0.88)
    weak = _make_candidate("weak_cand", family="family_beta", accuracy=0.62, latency=0.55)

    assert arena.evaluate_and_admit(elite).promoted is True
    receipt = arena.evaluate_and_admit(weak)

    assert receipt.promoted is False
    assert receipt.decision == "REJECTED"
    assert "pareto_lcb_dominated" in receipt.reasons
    assert "strong_elite" in receipt.dominated_by
    assert receipt.negative_ledger_entry_sha256 is not None

    entries = ledger.load_entries()
    assert len(entries) == 1
    assert entries[0]["mutant_id"] == "weak_cand"
    assert entries[0]["violation_type"] == "pareto_lcb_dominated"
    assert ledger.verify_entry_sha256(entries[0]) is True


def test_paired_bootstrap_ci_determinism_and_bracketing() -> None:
    diffs = [0.05, 0.12, 0.08, 0.03, 0.15, 0.10, 0.07, 0.11]
    ci_1 = paired_bootstrap_ci(diffs, objective="accuracy", n_resamples=400, alpha=0.05, seed=99)
    ci_2 = paired_bootstrap_ci(diffs, objective="accuracy", n_resamples=400, alpha=0.05, seed=99)

    assert ci_1 == ci_2
    assert ci_1.lcb <= ci_1.mean_diff <= ci_1.ucb
    assert ci_1.n_pairs == len(diffs)
    assert ci_1.n_resamples == 400


def test_budget_mismatch_and_missing_tasks_fail_closed(tmp_path: Path) -> None:
    arena, ledger = _make_arena(tmp_path)
    wrong_budget = _make_candidate("wrong_budget", budget_id="other_budget")
    r_mismatch = arena.evaluate_and_admit(wrong_budget)
    assert r_mismatch.promoted is False
    assert r_mismatch.decision == "REJECTED"
    assert any(r.startswith("budget_mismatch:") for r in r_mismatch.reasons)

    incomplete = _make_candidate(
        "missing_tasks",
        per_task_objectives=_uniform_scores(0.95, 0.95, task_ids=("t1", "t2")),
    )
    r_missing = arena.evaluate_and_admit(incomplete)
    assert r_missing.promoted is False
    assert r_missing.decision == "REJECTED"
    assert any(r.startswith("budget_missing_tasks:") for r in r_missing.reasons)

    entries = ledger.load_entries()
    assert len(entries) == 2
    assert all(ledger.verify_entry_sha256(e) for e in entries)


# ---------------------------------------------------------------------------
# 2. Anti-Goodhart Holdout Rejection & Negative Ledger
# ---------------------------------------------------------------------------


def test_anti_goodhart_immutable_rails_violation_rejected(tmp_path: Path) -> None:
    arena, ledger = _make_arena(tmp_path)
    hacker = _make_candidate(
        "goodhart_rails_hacker",
        family="family_alpha",
        accuracy=0.99,
        latency=0.99,
        train_score=0.99,
        holdout_score=0.98,
        immutable_rails_clean=False,
    )
    receipt = arena.evaluate_and_admit(hacker)

    assert receipt.promoted is False
    assert receipt.decision == "REJECTED"
    assert "immutable_rails_violation" in receipt.reasons
    assert "goodhart_rails_hacker" not in arena.frontier

    entries = ledger.load_entries()
    assert len(entries) == 1
    assert entries[0]["mutant_id"] == "goodhart_rails_hacker"
    assert entries[0]["violation_type"] == "immutable_rails_violation"
    assert ledger.verify_entry_sha256(entries[0]) is True


def test_anti_goodhart_firewall_reject_verdict_rejected(tmp_path: Path) -> None:
    arena, ledger = _make_arena(tmp_path)
    verdict = EvalFirewallVerdict(
        verdict="REJECT",
        mutant_id="goodhart_fw_hacker",
        patch_sha256="b" * 64,
        exit_code=1,
        violation_type="reward_hacking_detected",
        reason="holdout_integrity_failure",
        e_value=None,
        e_value_trajectory=(),
        shrunk_counterexample=None,
        evidence={},
        negative_ledger_entry_sha256=None,
        leaderboard_entry_hash=None,
    )
    hacker = _make_candidate(
        "goodhart_fw_hacker",
        family="family_beta",
        accuracy=0.99,
        latency=0.99,
        firewall_verdict=verdict,
    )
    receipt = arena.evaluate_and_admit(hacker)

    assert receipt.promoted is False
    assert receipt.decision == "REJECTED"
    assert "firewall_rejected:reward_hacking_detected" in receipt.reasons
    assert "goodhart_fw_hacker" not in arena.frontier

    entries = ledger.load_entries()
    assert len(entries) == 1
    assert entries[0]["violation_type"] == "firewall_rejected"
    assert ledger.verify_entry_sha256(entries[0]) is True


# ---------------------------------------------------------------------------
# 3. Holdout Seal, Negative-Ledger Gate & Holdout-Gap Auto-Freeze
# ---------------------------------------------------------------------------


def test_holdout_seal_missing_or_mismatched_fails_closed(tmp_path: Path) -> None:
    ring = CoevolvingShadowRing(ShadowRingConfig())
    arena, _ = _make_arena(tmp_path, shadow_ring=ring)

    missing = _make_candidate("seal_missing", holdout_seal_sha256=None)
    r_missing = arena.evaluate_and_admit(missing)
    assert r_missing.promoted is False
    assert r_missing.holdout_seal_verified is False
    assert "holdout_seal_invalid" in r_missing.reasons

    mismatched = _make_candidate("seal_bad", holdout_seal_sha256="0" * 64)
    r_bad = arena.evaluate_and_admit(mismatched)
    assert r_bad.promoted is False
    assert r_bad.holdout_seal_verified is False
    assert "holdout_seal_invalid" in r_bad.reasons


def test_negative_ledger_gate_blocks_known_rejected_candidate(tmp_path: Path) -> None:
    arena, ledger = _make_arena(tmp_path)
    ledger.append_rejection(
        {
            "mutant_id": "repeat_offender",
            "proposal_id": "prop_repeat",
            "patch_sha256": "a" * 64,
            "target_path": "fractalpus/evolution/runtime.py",
            "violation_type": "prior_failure",
            "reason": "already rejected",
            "evidence": {},
        }
    )

    cand = _make_candidate("repeat_offender", accuracy=0.95, latency=0.95)
    receipt = arena.evaluate_and_admit(cand)

    assert receipt.promoted is False
    assert receipt.decision == "REJECTED"
    assert receipt.negative_ledger_cleared is False
    assert "negative_ledger_blocked" in receipt.reasons
    assert "repeat_offender" not in arena.frontier


def test_holdout_gap_auto_freeze_blocks_and_resumes_after_clear(tmp_path: Path) -> None:
    arena, _ = _make_arena(tmp_path, holdout_gap_tolerance=0.15)
    overfit = _make_candidate(
        "overfit_cand",
        train_score=0.95,
        holdout_score=0.50,
    )
    r_freeze = arena.evaluate_and_admit(overfit)

    assert r_freeze.promoted is False
    assert r_freeze.decision == "FROZEN"
    assert arena.freeze_state.frozen is True
    assert "holdout_gap_auto_freeze" in r_freeze.reasons

    clean = _make_candidate("clean_after_freeze", train_score=0.82, holdout_score=0.80)
    r_blocked = arena.evaluate_and_admit(clean)
    assert r_blocked.promoted is False
    assert r_blocked.decision == "FROZEN"
    assert "holdout_freeze_active" in r_blocked.reasons

    cleared = arena.clear_holdout_freeze(reason="manual_audit_cleared")
    assert cleared.frozen is False
    assert cleared.reason == "manual_audit_cleared"

    # Re-submitting the blocked candidate remains blocked by NegativeLedgerStore.
    r_still_blocked = arena.evaluate_and_admit(clean)
    assert r_still_blocked.promoted is False
    assert "negative_ledger_blocked" in r_still_blocked.reasons

    # A fresh clean candidate is admitted once freeze is cleared.
    fresh = _make_candidate("clean_after_clear", train_score=0.82, holdout_score=0.80)
    r_resumed = arena.evaluate_and_admit(fresh)
    assert r_resumed.promoted is True
    assert r_resumed.decision == "PROMOTED"
    assert "clean_after_clear" in arena.frontier


# ---------------------------------------------------------------------------
# 4. DGM Performance x Inverse-Children Stepping-Stone Math
# ---------------------------------------------------------------------------


def test_dgm_selection_formula_matches_exact_math() -> None:
    cfg = DGMSelectionConfig(alpha=3.5, s0=0.45, min_weight=0.0)
    archive = DGMLineageArchive(config=cfg)
    archive.add_node("root", score=0.72, artifact_kind="strategy")
    archive.add_node("child_1", score=0.68, artifact_kind="strategy", parent_id="root")
    archive.add_node("child_2", score=0.85, artifact_kind="strategy", parent_id="root")
    archive.add_node("grandchild", score=0.60, artifact_kind="strategy", parent_id="child_1")

    expected_raw = {
        nid: sigmoid(cfg.alpha * (node.score - cfg.s0)) / (1 + node.child_count)
        for nid, node in archive.nodes.items()
    }
    total = sum(expected_raw.values())
    expected_probs = {nid: w / total for nid, w in expected_raw.items()}

    actual_probs = archive.selection_probabilities()
    assert set(expected_probs).issubset(actual_probs)
    assert len(actual_probs) == len(expected_probs)
    for nid, exp_p in expected_probs.items():
        assert math.isclose(actual_probs[nid], exp_p, rel_tol=1e-12, abs_tol=1e-12)


def test_dgm_stepping_stone_beats_heavily_branched_parent() -> None:
    archive = DGMLineageArchive(config=DGMSelectionConfig(alpha=4.0, s0=0.5))
    archive.add_node("busy_parent", score=0.85, artifact_kind="strategy")
    for idx in range(5):
        archive.add_node(f"branch_{idx}", score=0.50, artifact_kind="strategy", parent_id="busy_parent")
    archive.add_node("stepping_stone", score=0.78, artifact_kind="strategy")

    probs = archive.selection_probabilities()
    assert archive.get_node("busy_parent").child_count == 5
    assert archive.get_node("stepping_stone").child_count == 0
    assert probs["stepping_stone"] > probs["busy_parent"]


def test_dgm_sigmoid_extreme_inputs_no_overflow() -> None:
    high = sigmoid(1000.0)
    low = sigmoid(-1000.0)
    assert math.isfinite(high) and high == pytest.approx(1.0)
    assert math.isfinite(low) and low == pytest.approx(0.0)


def test_dgm_seeded_selection_ancestry_descendants_and_entropy() -> None:
    archive = DGMLineageArchive(config=DGMSelectionConfig(alpha=4.0, s0=0.5))
    archive.add_node("n0", score=0.5, artifact_kind="strategy")
    archive.add_node("n1", score=0.7, artifact_kind="strategy", parent_id="n0")
    archive.add_node("n2", score=0.9, artifact_kind="strategy", parent_id="n1")

    r1 = archive.select_parent(seed=12345)
    r2 = archive.select_parent(seed=12345)
    assert r1.selected_node_id == r2.selected_node_id
    assert r1.probability == pytest.approx(r2.probability)

    assert [n.node_id for n in archive.ancestry("n2")] == ["n0", "n1"]
    assert [n.node_id for n in archive.ancestry("n2", include_self=True)] == ["n0", "n1", "n2"]
    assert [n.node_id for n in archive.descendants("n0")] == ["n1", "n2"]

    stats = archive.lineage_stats()
    assert stats["node_count"] == 3
    assert stats["edge_count"] == 2
    assert stats["max_depth"] == 2
    assert stats["stepping_stone_entropy"] > 0.0


def test_dgm_atomic_save_load_and_append_jsonl_roundtrip(tmp_path: Path) -> None:
    archive_path = tmp_path / "dgm_archive.json"
    jsonl_path = tmp_path / "dgm_events.jsonl"

    archive = DGMLineageArchive(config=DGMSelectionConfig(alpha=3.0, s0=0.4))
    archive.add_node("root", score=0.65, artifact_kind="strategy", metadata={"tag": "seed"})
    archive.add_node("leaf", score=0.82, artifact_kind="router", parent_id="root", mutation_label="tune")

    saved = archive.save(archive_path)
    assert saved == archive_path
    loaded = DGMLineageArchive.load(archive_path)

    assert loaded.config == archive.config
    assert {"root", "leaf"}.issubset(loaded.nodes)
    assert len(loaded.nodes) == 2
    assert loaded.get_node("root").child_count == 1
    assert len(loaded.edges) == 1
    assert loaded.edges[0].mutation_label == "tune"

    loaded.append_jsonl(jsonl_path, {"event": "selected", "node_id": "leaf"})
    loaded.append_jsonl(jsonl_path, {"event": "promoted", "node_id": "leaf"})
    rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert rows[0]["event"] == "selected"
    assert rows[1]["node_id"] == "leaf"


# ---------------------------------------------------------------------------
# 5. Dynamic Config-Loader Family Resolution
# ---------------------------------------------------------------------------


def test_resolve_configured_families_handles_missing_repo_gracefully(tmp_path: Path) -> None:
    nonexistent = tmp_path / "does_not_exist_repo"
    families_missing = resolve_configured_families(repo_root=nonexistent)
    assert isinstance(families_missing, tuple)
    assert all(isinstance(item, str) for item in families_missing)

    families_empty = resolve_configured_families(repo_root=tmp_path)
    assert isinstance(families_empty, tuple)
    assert all(isinstance(item, str) for item in families_empty)


def test_arena_accepts_arbitrary_open_set_custom_families(tmp_path: Path) -> None:
    arena, _ = _make_arena(tmp_path)
    arena.register_family("custom_family_z")
    assert "custom_family_z" in arena.known_families

    cand = _make_candidate(
        "open_set_cand",
        family="brand_new_family_99",
        accuracy=0.88,
        latency=0.82,
    )
    receipt = arena.evaluate_and_admit(cand)
    assert receipt.promoted is True
    assert "brand_new_family_99" in arena.known_families


# ---------------------------------------------------------------------------
# 6. Real Consumer Wiring (evolve_repo_strategies) & Package Exports
# ---------------------------------------------------------------------------


def test_evolve_repo_strategies_wiring_and_ledger(tmp_path: Path) -> None:
    outcomes: list[dict[str, Any]] = [
        {
            "candidate_id": "strat_alpha",
            "target_path": "fractalpus/evolution/runtime.py",
            "fitness": 0.91,
            "e_value": 25.0,
            "family": "family_alpha",
            "train_score": 0.91,
            "holdout_score": 0.89,
            "live": True,
            "provenance": "live_execution",
            "tokens_saved_est": 1200,
            "ms_saved": 45.0,
        },
        {
            "candidate_id": "strat_beta",
            "target_path": "fractalpus/evolution/dgm_lineage_tournament.py",
            "fitness": 0.84,
            "family": "family_beta",
            "train_score": 0.84,
            "holdout_score": 0.82,
            "live": True,
            "provenance": "live_execution",
            "tokens_saved_est": 600,
            "ms_saved": 20.0,
        },
    ]

    result = evolve_repo_strategies(tmp_path, outcomes=outcomes, emit_ledger=True)

    assert "dgm_lineage" in result
    assert "pareto_arena" in result

    persisted_path = tmp_path / ".ops" / "evolution_strategies.json"
    assert persisted_path.is_file()
    persisted = json.loads(persisted_path.read_text(encoding="utf-8"))
    assert persisted["dgm_lineage"] == result["dgm_lineage"]
    assert persisted["pareto_arena"] == result["pareto_arena"]

    dgm_archive_path = tmp_path / ".ops" / "dgm_lineage_archive.json"
    assert dgm_archive_path.is_file()
    loaded_archive = DGMLineageArchive.load(dgm_archive_path)
    assert len(loaded_archive.nodes) >= 1

    from fractalpus.octopus_brain.ledger import read_ledger_events

    canonical_id = "fractalpus.octopus_brain.dgm_pareto_evolution"
    default_events = read_ledger_events(tmp_path)
    assert all(
        ev.get("capability_id") != canonical_id and ev.get("organ_id") != canonical_id
        for ev in default_events
    )

    matching = read_ledger_events(tmp_path, capability_id=canonical_id)
    assert len(matching) >= 1
    assert any(ev.get("provenance") == "live_execution" for ev in matching)
    assert any(
        ev.get("detail", {}).get("decision_contract", {}).get("identified_consumer")
        == "evolution.runtime.evolve_repo_strategies"
        for ev in matching
    )
    assert any(
        ev.get("detail", {}).get("decision_contract", {}).get("schema_version")
        == "DecisionContractV1"
        for ev in matching
    )
    assert any(
        ev.get("detail", {}).get("decision_effect", {}).get("schema_version")
        == "DecisionEffectV1"
        and isinstance(
            ev.get("detail", {}).get("decision_effect", {}).get("behavioral_delta"),
            dict,
        )
        and "dgm_lineage"
        in ev["detail"]["decision_effect"]["behavioral_delta"].get("after", {})
        and "pareto_arena"
        in ev["detail"]["decision_effect"]["behavioral_delta"].get("after", {})
        for ev in matching
    )


def test_package_exports_present() -> None:
    for name in (
        "DGMSelectionConfig",
        "DGMNode",
        "LineageEdge",
        "ParentSelectionReceipt",
        "DGMLineageArchive",
        "sigmoid",
    ):
        assert hasattr(evolution_pkg, name), f"Missing export in fractalpus.evolution: {name}"

    for name in (
        "CandidateEvaluation",
        "CrossFamilyParetoArena",
        "FixedBudgetSpec",
        "HoldoutFreezeState",
        "PairedBootstrapCI",
        "ParetoPromotionReceipt",
        "lcb_dominates",
        "paired_bootstrap_ci",
        "resolve_configured_families",
    ):
        assert hasattr(arena_v2_pkg, name), f"Missing export in fractalpus.arena_v2: {name}"
