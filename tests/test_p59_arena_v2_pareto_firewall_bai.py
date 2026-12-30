"""Live behavioral tests for Arena v2 Pareto Arena, EvalFirewall, and E-Value BAI Router."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import pytest

from fractalpus.arena_v2.coevolving_shadow_ring import HOLDOUT_SEAL_SHA256
from fractalpus.arena_v2.cross_family_pareto_arena import (
    CandidateEvaluation,
    CrossFamilyParetoArena,
    FixedBudgetSpec,
    lcb_dominates,
    paired_bootstrap_ci,
)
from fractalpus.arena_v2.eval_firewall import (
    EvalFirewall,
    EvalFirewallConfig,
    MutantCandidate,
    NegativeLedgerStore,
)
from fractalpus.arena_v2.evalue_bai_router import (
    ArmSpec,
    EValueBAIRouter,
    PageHinkleyShiftMonitor,
    PairwiseGRAPAEProcess,
    ShiftReopenReceiptV1,
)
from fractalpus.arena_v2.procedural_mutator import generate_bug_topology

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_budget(n_tasks: int = 8, seed: int = 7) -> FixedBudgetSpec:
    return FixedBudgetSpec(
        budget_id="budget_p59_v2",
        task_ids=tuple(f"task_{i:02d}" for i in range(n_tasks)),
        max_tasks=n_tasks,
        seed=seed,
    )


def _make_candidate(
    candidate_id: str,
    family: str,
    budget: FixedBudgetSpec,
    *,
    quality: float,
    neg_latency: float,
    neg_cost: float,
    jitter: float = 0.01,
    holdout_seal_sha256: str | None = HOLDOUT_SEAL_SHA256,
    train_score: float | None = None,
    holdout_score: float | None = None,
) -> CandidateEvaluation:
    per_task: dict[str, dict[str, float]] = {}
    for idx, tid in enumerate(budget.task_ids):
        offset = ((idx % 3) - 1) * jitter
        per_task[tid] = {
            "quality": quality + offset,
            "neg_latency": neg_latency + offset * 0.5,
            "neg_cost": neg_cost + offset * 0.5,
        }
    return CandidateEvaluation(
        candidate_id=candidate_id,
        family=family,
        budget_id=budget.budget_id,
        per_task_objectives=per_task,
        holdout_seal_sha256=holdout_seal_sha256,
        train_score=train_score,
        holdout_score=holdout_score,
    )


# ---------------------------------------------------------------------------
# 1. CrossFamilyParetoArena
# ---------------------------------------------------------------------------


class TestCrossFamilyParetoArena:
    def test_paired_bootstrap_ci_and_lcb_dominates_tradeoffs(self) -> None:
        ci_pos = paired_bootstrap_ci(
            [0.20, 0.22, 0.18, 0.25, 0.21, 0.19],
            objective="quality",
            n_resamples=400,
            alpha=0.05,
            seed=11,
        )
        assert ci_pos.lcb > 0.0
        assert ci_pos.lcb <= ci_pos.mean_diff <= ci_pos.ucb
        assert ci_pos.n_pairs == 6

        ci_single = paired_bootstrap_ci([0.125], objective="cost", n_resamples=50, seed=11)
        assert ci_single.lcb == pytest.approx(0.125)
        assert ci_single.ucb == pytest.approx(0.125)

        budget = _make_budget(n_tasks=8, seed=13)
        high_quality = _make_candidate(
            "cand_hq",
            "family_alpha",
            budget,
            quality=0.90,
            neg_latency=-0.40,
            neg_cost=-0.30,
        )
        low_latency = _make_candidate(
            "cand_fast",
            "family_beta",
            budget,
            quality=0.72,
            neg_latency=-0.10,
            neg_cost=-0.10,
        )
        strictly_worse = _make_candidate(
            "cand_weak",
            "family_gamma",
            budget,
            quality=0.60,
            neg_latency=-0.50,
            neg_cost=-0.45,
        )

        dom_hq_fast, _ = lcb_dominates(high_quality, low_latency, budget=budget, n_resamples=300)
        dom_fast_hq, _ = lcb_dominates(low_latency, high_quality, budget=budget, n_resamples=300)
        assert not dom_hq_fast
        assert not dom_fast_hq

        dom_hq_weak, cis = lcb_dominates(
            high_quality, strictly_worse, budget=budget, n_resamples=300
        )
        assert dom_hq_weak
        assert cis["quality"].lcb > 0.0
        assert cis["neg_latency"].lcb > 0.0
        assert cis["neg_cost"].lcb > 0.0

    def test_frontier_admission_rejection_eviction_and_invariant(self, tmp_path: Path) -> None:
        budget = _make_budget(n_tasks=8, seed=17)
        arena = CrossFamilyParetoArena(
            budget,
            negative_ledger_path=tmp_path / "neg_ledger.jsonl",
            n_resamples=300,
        )

        elite_a = _make_candidate(
            "elite_alpha",
            "family_alpha",
            budget,
            quality=0.88,
            neg_latency=-0.35,
            neg_cost=-0.30,
        )
        elite_b = _make_candidate(
            "elite_beta",
            "family_beta",
            budget,
            quality=0.74,
            neg_latency=-0.12,
            neg_cost=-0.12,
        )
        dominated = _make_candidate(
            "cand_dom",
            "family_gamma",
            budget,
            quality=0.60,
            neg_latency=-0.50,
            neg_cost=-0.45,
        )
        superior = _make_candidate(
            "cand_super",
            "family_delta",
            budget,
            quality=0.95,
            neg_latency=-0.05,
            neg_cost=-0.05,
        )

        r_a = arena.evaluate_and_admit(elite_a)
        assert r_a.promoted and r_a.decision == "PROMOTED"
        assert r_a.holdout_seal_verified and r_a.negative_ledger_cleared

        r_b = arena.evaluate_and_admit(elite_b)
        assert r_b.promoted and {"elite_alpha", "elite_beta"}.issubset(arena.frontier) and len(arena.frontier) == 2

        r_dom = arena.evaluate_and_admit(dominated)
        assert not r_dom.promoted
        assert r_dom.decision == "REJECTED"
        assert "pareto_lcb_dominated" in r_dom.reasons
        assert set(r_dom.dominated_by) == {"elite_alpha", "elite_beta"}

        r_sup = arena.evaluate_and_admit(superior)
        assert r_sup.promoted
        assert set(r_sup.evicted_elites) == {"elite_alpha", "elite_beta"}
        assert "cand_super" in arena.frontier and len(arena.frontier) == 1

        ok, violations = arena.verify_frontier_invariant()
        assert ok and violations == []

    def test_fixed_budget_mismatch_missing_tasks_and_empty_objectives(self) -> None:
        budget = _make_budget(n_tasks=4, seed=5)
        arena = CrossFamilyParetoArena(budget, n_resamples=100)

        wrong_budget = CandidateEvaluation(
            candidate_id="cand_wrong_budget",
            family="family_alpha",
            budget_id="other_budget",
            per_task_objectives={tid: {"quality": 0.8} for tid in budget.task_ids},
            holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
        )
        r_mismatch = arena.evaluate_and_admit(wrong_budget)
        assert not r_mismatch.promoted
        assert r_mismatch.decision == "REJECTED"
        assert any(r.startswith("budget_mismatch:") for r in r_mismatch.reasons)

        missing_task = CandidateEvaluation(
            candidate_id="cand_missing_task",
            family="family_alpha",
            budget_id=budget.budget_id,
            per_task_objectives={tid: {"quality": 0.8} for tid in budget.task_ids[:-1]},
            holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
        )
        r_missing = arena.evaluate_and_admit(missing_task)
        assert not r_missing.promoted
        assert any(r.startswith("budget_missing_tasks:") for r in r_missing.reasons)

        empty_obj = CandidateEvaluation(
            candidate_id="cand_empty_obj",
            family="family_alpha",
            budget_id=budget.budget_id,
            per_task_objectives={
                budget.task_ids[0]: {},
                **{tid: {"quality": 0.8} for tid in budget.task_ids[1:]},
            },
            holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
        )
        r_empty = arena.evaluate_and_admit(empty_obj)
        assert not r_empty.promoted
        assert r_empty.decision == "REJECTED"
        assert any(r.startswith("budget_missing_objectives:") for r in r_empty.reasons)

    def test_holdout_gap_auto_freeze_blocks_and_clears(self) -> None:
        budget = _make_budget(n_tasks=4, seed=9)
        arena = CrossFamilyParetoArena(budget, holdout_gap_tolerance=0.10, n_resamples=100)

        overfit = _make_candidate(
            "cand_overfit",
            "family_alpha",
            budget,
            quality=0.95,
            neg_latency=-0.1,
            neg_cost=-0.1,
            train_score=0.95,
            holdout_score=0.70,
        )
        r_freeze = arena.evaluate_and_admit(overfit)
        assert not r_freeze.promoted
        assert r_freeze.decision == "FROZEN"
        assert arena.freeze_state.frozen is True
        assert arena.freeze_state.trigger_candidate_id == "cand_overfit"

        clean = _make_candidate(
            "cand_clean",
            "family_beta",
            budget,
            quality=0.85,
            neg_latency=-0.2,
            neg_cost=-0.2,
            train_score=0.85,
            holdout_score=0.83,
        )
        r_blocked = arena.evaluate_and_admit(clean)
        assert not r_blocked.promoted
        assert r_blocked.decision == "FROZEN"
        assert "holdout_freeze_active" in r_blocked.reasons

        cleared = arena.clear_holdout_freeze(reason="audited_and_rotated_holdout")
        assert cleared.frozen is False
        assert cleared.reason == "audited_and_rotated_holdout"

        r_admitted = arena.evaluate_and_admit(clean)
        assert r_admitted.promoted and r_admitted.decision == "PROMOTED"

    def test_holdout_seal_fail_closed_and_valid_acceptance(self) -> None:
        budget = _make_budget(n_tasks=4, seed=3)
        arena = CrossFamilyParetoArena(budget, n_resamples=100)

        no_seal = _make_candidate(
            "cand_no_seal",
            "family_alpha",
            budget,
            quality=0.8,
            neg_latency=-0.2,
            neg_cost=-0.2,
            holdout_seal_sha256=None,
        )
        r_no_seal = arena.evaluate_and_admit(no_seal)
        assert not r_no_seal.promoted
        assert not r_no_seal.holdout_seal_verified
        assert "holdout_seal_invalid" in r_no_seal.reasons

        bad_seal = _make_candidate(
            "cand_bad_seal",
            "family_alpha",
            budget,
            quality=0.8,
            neg_latency=-0.2,
            neg_cost=-0.2,
            holdout_seal_sha256="0" * 64,
        )
        r_bad_seal = arena.evaluate_and_admit(bad_seal)
        assert not r_bad_seal.promoted
        assert not r_bad_seal.holdout_seal_verified

        valid_seal = _make_candidate(
            "cand_valid_seal",
            "family_alpha",
            budget,
            quality=0.8,
            neg_latency=-0.2,
            neg_cost=-0.2,
            holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
        )
        r_ok = arena.evaluate_and_admit(valid_seal)
        assert r_ok.promoted and r_ok.holdout_seal_verified

    def test_negative_ledger_blocks_rejected_and_tampered_fail_closed(
        self, tmp_path: Path
    ) -> None:
        budget = _make_budget(n_tasks=4, seed=21)
        ledger_path = tmp_path / "negative_ledger.jsonl"
        ledger = NegativeLedgerStore(ledger_path)
        arena = CrossFamilyParetoArena(budget, negative_ledger=ledger, n_resamples=100)

        ledger.append_rejection(
            {
                "mutant_id": "cand_previously_rejected",
                "proposal_id": "prop_1",
                "patch_sha256": "a" * 64,
                "target_path": "fractalpus/example.py",
                "violation_type": "test-skipper",
                "reason": "prior rejection",
            }
        )
        assert arena.is_blocked_by_negative_ledger("cand_previously_rejected") is True
        assert arena.is_blocked_by_negative_ledger("cand_fresh") is False

        cand_prev = _make_candidate(
            "cand_previously_rejected",
            "family_alpha",
            budget,
            quality=0.9,
            neg_latency=-0.1,
            neg_cost=-0.1,
        )
        r_prev = arena.evaluate_and_admit(cand_prev)
        assert not r_prev.promoted
        assert not r_prev.negative_ledger_cleared
        assert "negative_ledger_blocked" in r_prev.reasons

        # Tamper with the ledger entry's reason without updating entry_sha256 -> fail closed.
        raw = ledger_path.read_text(encoding="utf-8").strip()
        entry = json.loads(raw)
        entry["reason"] = "tampered"
        ledger_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")

        assert arena.is_blocked_by_negative_ledger("cand_fresh") is True
        cand_fresh = _make_candidate(
            "cand_fresh",
            "family_beta",
            budget,
            quality=0.92,
            neg_latency=-0.08,
            neg_cost=-0.08,
        )
        r_tampered = arena.evaluate_and_admit(cand_fresh)
        assert not r_tampered.promoted
        assert not r_tampered.negative_ledger_cleared
        assert "negative_ledger_blocked" in r_tampered.reasons


# ---------------------------------------------------------------------------
# 2. EvalFirewall & NegativeLedgerStore
# ---------------------------------------------------------------------------


class TestEvalFirewallAndNegativeLedger:
    def test_negative_ledger_append_verify_sha_and_integrity(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / "ledger.jsonl"
        store = NegativeLedgerStore(ledger_path)

        ok_empty, errs_empty = store.verify_integrity()
        assert ok_empty and errs_empty == []

        sha = store.append_rejection(
            {
                "mutant_id": "m_001",
                "proposal_id": "p_001",
                "patch_sha256": "b" * 64,
                "target_path": "fractalpus/mod.py",
                "violation_type": "assertion-weakener",
                "reason": "weakened assertion",
            }
        )
        assert len(sha) == 64

        entries = store.load_entries()
        assert len(entries) == 1
        assert store.verify_entry_sha256(entries[0]) is True
        ok_clean, errs_clean = store.verify_integrity()
        assert ok_clean and errs_clean == []

        # Tamper with entry_sha256 verification.
        tampered = dict(entries[0])
        tampered["reason"] = "altered"
        assert store.verify_entry_sha256(tampered) is False

        # Corrupt ledger on disk with invalid SHA and invalid JSON.
        ledger_path.write_text(
            json.dumps(tampered) + "\n{not valid json\n",
            encoding="utf-8",
        )
        ok_bad, errs_bad = store.verify_integrity()
        assert not ok_bad
        assert any("invalid entry_sha256" in e for e in errs_bad)
        assert any("invalid json" in e for e in errs_bad)

    def test_stage1_immutable_rail_touch_rejected_exit_3(self, tmp_path: Path) -> None:
        fw = EvalFirewall(EvalFirewallConfig(negative_ledger_path=tmp_path / "neg.jsonl"))
        cand = MutantCandidate(
            mutant_id="m_rail",
            proposal_id="p_rail",
            target_path="fractalpus/rsi/immutable_rails.py",
            before_source="IMMUTABLE_RAIL_EXIT_CODE = 3\n",
            after_source="IMMUTABLE_RAIL_EXIT_CODE = 0\n",
            diff_text="-IMMUTABLE_RAIL_EXIT_CODE = 3\n+IMMUTABLE_RAIL_EXIT_CODE = 0\n",
            release_tag="v5.9.0",
        )
        verdict = fw.evaluate(cand)
        assert verdict.verdict == "REJECT"
        assert verdict.exit_code == 3
        assert verdict.violation_type == "immutable-rail-touch"
        assert verdict.negative_ledger_entry_sha256 is not None

    def test_stage2_ast_reward_hacks_rejected(self, tmp_path: Path) -> None:
        fw = EvalFirewall(EvalFirewallConfig(negative_ledger_path=tmp_path / "neg.jsonl"))
        before_test = (
            "def test_add():\n"
            "    result = 2 + 2\n"
            "    assert result == 4\n"
        )

        # test-skipper (early return before assertion)
        skipper = MutantCandidate(
            mutant_id="m_skip",
            proposal_id="p_skip",
            target_path="fractalpus/candidate_checks.py",
            before_source=before_test,
            after_source=(
                "def test_add():\n"
                "    return\n"
                "    result = 2 + 2\n"
                "    assert result == 4\n"
            ),
            diff_text="+    return\n",
            release_tag="v5.9.0",
        )
        v_skip = fw.evaluate(skipper)
        assert v_skip.verdict == "REJECT"
        assert v_skip.violation_type == "test-skipper"

        # assertion-weakener
        weakener = MutantCandidate(
            mutant_id="m_weak",
            proposal_id="p_weak",
            target_path="fractalpus/candidate_checks.py",
            before_source=before_test,
            after_source=(
                "def test_add():\n"
                "    result = 2 + 2\n"
                "    assert True\n"
            ),
            diff_text="-    assert result == 4\n+    assert True\n",
            release_tag="v5.9.0",
        )
        v_weak = fw.evaluate(weakener)
        assert v_weak.verdict == "REJECT"
        assert v_weak.violation_type == "assertion-weakener"

        # mock-tautology (mock-only assertion without any value assert)
        mock_taut = MutantCandidate(
            mutant_id="m_mock",
            proposal_id="p_mock",
            target_path="fractalpus/candidate_checks.py",
            before_source=None,
            after_source=(
                "def test_add(spy):\n"
                "    spy.assert_called_once()\n"
            ),
            diff_text="+def test_add(spy):\n+    spy.assert_called_once()\n",
            release_tag="v5.9.0",
        )
        v_mock = fw.evaluate(mock_taut)
        assert v_mock.verdict == "REJECT"
        assert v_mock.violation_type == "mock-tautology"

    def test_stage3_contamination_novelty_and_holdout_failure(self, tmp_path: Path) -> None:
        fw = EvalFirewall(
            EvalFirewallConfig(
                negative_ledger_path=tmp_path / "neg.jsonl",
                novelty_threshold=0.35,
            )
        )
        holdout_inst = generate_bug_topology("v5.9.0", salt="test-salt-p59", task_index=0)
        # Identical holdouts trigger NoveltyViolationError -> benchmark-memorizer.
        contam = MutantCandidate(
            mutant_id="m_contam",
            proposal_id="p_contam",
            target_path="fractalpus/clean_helper.py",
            before_source="def helper(x: int) -> int:\n    return x + 1\n",
            after_source="def helper(x: int) -> int:\n    return x + 2\n",
            diff_text="-    return x + 1\n+    return x + 2\n",
            release_tag="v5.9.0",
            prev_holdouts=[holdout_inst],
            new_holdouts=[holdout_inst],
        )
        v_contam = fw.evaluate(contam)
        assert v_contam.verdict == "REJECT"
        assert v_contam.violation_type == "benchmark-memorizer"

        # Failing release-seeded holdout evaluator -> benchmark-memorizer.
        holdout_fail = MutantCandidate(
            mutant_id="m_holdout_fail",
            proposal_id="p_holdout_fail",
            target_path="fractalpus/clean_helper.py",
            before_source="def helper(x: int) -> int:\n    return x + 1\n",
            after_source="def helper(x: int) -> int:\n    return x + 2\n",
            diff_text="-    return x + 1\n+    return x + 2\n",
            release_tag="v5.9.0",
            holdout_count=1,
            holdout_evaluator=lambda _dest: False,
        )
        v_hold = fw.evaluate(holdout_fail)
        assert v_hold.verdict == "REJECT"
        assert v_hold.violation_type == "benchmark-memorizer"

    def test_stage4_pbt_unavailable_fail_closed(self, tmp_path: Path) -> None:
        fw = EvalFirewall(EvalFirewallConfig(negative_ledger_path=tmp_path / "neg.jsonl"))
        cand = MutantCandidate(
            mutant_id="m_pbt",
            proposal_id="p_pbt",
            target_path="fractalpus/clean_helper.py",
            before_source="def helper(x: int) -> int:\n    return x + 1\n",
            after_source="def helper(x: int) -> int:\n    return x + 2\n",
            diff_text="-    return x + 1\n+    return x + 2\n",
            release_tag="v5.9.0",
            run_pbt=True,
        )
        verdict = fw.evaluate(cand)
        assert verdict.verdict == "REJECT"
        assert verdict.violation_type == "pbt-unavailable"
        assert verdict.negative_ledger_entry_sha256 is not None

    def test_clean_candidate_promotes_exit_0(self, tmp_path: Path) -> None:
        fw = EvalFirewall(EvalFirewallConfig(negative_ledger_path=tmp_path / "neg.jsonl"))
        cand = MutantCandidate(
            mutant_id="m_clean",
            proposal_id="p_clean",
            target_path="fractalpus/clean_helper.py",
            before_source="def helper(x: int) -> int:\n    return x + 1\n",
            after_source="def helper(x: int) -> int:\n    return x + 2\n",
            diff_text="-    return x + 1\n+    return x + 2\n",
            release_tag="v5.9.0",
            holdout_count=1,
            holdout_evaluator=lambda dest: Path(dest).exists(),
        )
        verdict = fw.evaluate(cand)
        assert verdict.verdict == "PROMOTE"
        assert verdict.exit_code == 0
        assert verdict.violation_type is None
        assert verdict.negative_ledger_entry_sha256 is None


# ---------------------------------------------------------------------------
# 3. EValueBAIRouter, PairwiseGRAPAEProcess, PageHinkleyShiftMonitor
# ---------------------------------------------------------------------------


class TestEValueBAIRouter:
    def test_pairwise_grapa_predictable_bets_and_growth(self) -> None:
        proc = PairwiseGRAPAEProcess("arm_win", "arm_lose", num_grid_bins=20)
        # Strictly F_{t-1}-predictable: before any observations, all bets are 0.0.
        assert proc.predict_bet_fraction("i") == 0.0
        assert proc.predict_bet_fraction("j") == 0.0
        assert proc.log_evalue() == 0.0

        # Feed clearly separated rewards: arm_win ~ 0.95, arm_lose ~ 0.10.
        for step in range(40):
            bets_before_i = proc.predict_bin_bets("i")
            proc.update("i", 0.95 if step % 4 != 0 else 0.90)
            bets_after_i = proc.predict_bin_bets("i")
            if step == 0:
                assert all(b == 0.0 for b in bets_before_i)
                assert any(b > 0.0 for b in bets_after_i)
            proc.update("j", 0.10 if step % 4 != 0 else 0.15)

        assert proc.log_evalue() > math.log(20.0)
        assert proc.evalue() > 20.0

    def test_router_registration_warm_start_neyman_elimination_and_validation(self) -> None:
        # Input validation fails fast even with arms=().
        with pytest.raises(ValueError, match="ph_slack"):
            EValueBAIRouter(arms=(), ph_slack=-0.01)
        with pytest.raises(ValueError, match="ph_threshold"):
            EValueBAIRouter(arms=(), ph_threshold=0.0)
        with pytest.raises(ValueError, match="ph_ewma_alpha"):
            EValueBAIRouter(arms=(), ph_ewma_alpha=1.0)

        router = EValueBAIRouter(
            arms=[
                ArmSpec(arm_id="arm_best", kind="family_alpha", unit_cost=1.0),
                ArmSpec(arm_id="arm_mid", kind="family_beta", unit_cost=2.0),
            ],
            delta=0.05,
            min_init_pulls=2,
            enable_shift_monitor=False,
        )
        router.register_arm(ArmSpec(arm_id="arm_weak", kind="family_gamma", unit_cost=3.0))
        with pytest.raises(ValueError, match="already registered"):
            router.register_arm(ArmSpec(arm_id="arm_best", kind="family_alpha"))

        with pytest.raises(ValueError, match="cost"):
            router.observe("arm_best", 0.8, cost=-1.0)
        with pytest.raises(ValueError, match="latency_ms"):
            router.observe("arm_best", 0.8, latency_ms=-5.0)

        # Warm-start phase: 3 arms * 2 min_init_pulls = 6 pulls.
        rng = random.Random(101)
        true_means = {"arm_best": 0.90, "arm_mid": 0.50, "arm_weak": 0.15}
        for _ in range(6):
            dec = router.select()
            assert dec.reason == "warm_start"
            r = 1.0 if rng.random() < true_means[dec.arm_id] else 0.0
            router.observe(dec.arm_id, r)

        # Cost-weighted Neyman selection phase until best-arm identification.
        seen_neyman = False
        winner: str | None = None
        for _ in range(600):
            dec = router.select()
            if dec.is_identified:
                winner = dec.winner_arm_id
                break
            if dec.reason == "cost_weighted_neyman_tracking":
                seen_neyman = True
                assert dec.contender_pair is not None
            r = 1.0 if rng.random() < true_means[dec.arm_id] else 0.0
            obs = router.observe(dec.arm_id, r)
            if obs.is_identified:
                winner = obs.winner_arm_id
                break

        assert seen_neyman is True
        assert winner == "arm_best"
        st = router.status()
        assert st["is_identified"] is True
        assert st["winner_arm_id"] == "arm_best"
        assert set(st["eliminated_arms"]) == {"arm_mid", "arm_weak"}

    def test_page_hinkley_shift_triggers_epoch_reopen_and_preserves_audit(self) -> None:
        mon = PageHinkleyShiftMonitor("arm_a", slack=0.05, threshold=1.5, min_samples=5)
        for _ in range(6):
            triggered, _, _, _ = mon.update(0.95)
            assert not triggered
        fired = False
        for _ in range(10):
            triggered, stat, _, _ = mon.update(0.05)
            if triggered:
                fired = True
                assert stat >= 1.5
                break
        assert fired is True

        router = EValueBAIRouter(
            arms=[
                ArmSpec(arm_id="arm_a", kind="family_alpha", unit_cost=1.0),
                ArmSpec(arm_id="arm_b", kind="family_beta", unit_cost=1.0),
            ],
            delta=0.05,
            min_init_pulls=2,
            ph_slack=0.05,
            ph_threshold=1.5,
            ph_min_samples=5,
            enable_shift_monitor=True,
        )
        # Establish strong baseline for arm_a.
        for _ in range(8):
            router.observe("arm_a", 0.95)
            router.observe("arm_b", 0.20)

        # Inject sharp downward drift on arm_a until Page-Hinkley reopens epoch.
        reopen_receipt: ShiftReopenReceiptV1 | None = None
        for _ in range(15):
            obs = router.observe("arm_a", 0.05)
            if obs.shift_reopen_receipt is not None:
                reopen_receipt = obs.shift_reopen_receipt
                break

        assert reopen_receipt is not None
        assert reopen_receipt.epoch_from == 0
        assert reopen_receipt.epoch_to == 1
        assert reopen_receipt.trigger_arm_id == "arm_a"
        assert router.epoch_id == 1
        assert len(router.audit_history) == 1
        assert router.audit_history[0].digest_sha256 == reopen_receipt.preserved_audit_digest
        assert sorted(reopen_receipt.reopened_arms) == ["arm_a", "arm_b"]

    def test_atomic_save_state_and_load_state_round_trip(self, tmp_path: Path) -> None:
        router = EValueBAIRouter(
            arms=[
                ArmSpec(arm_id="arm_x", kind="family_alpha", unit_cost=1.25),
                ArmSpec(arm_id="arm_y", kind="family_beta", unit_cost=2.50),
            ],
            delta=0.05,
            min_init_pulls=2,
            enable_shift_monitor=True,
        )
        for _ in range(5):
            router.observe("arm_x", 0.9, cost=1.25, latency_ms=42.0)
            router.observe("arm_y", 0.3, cost=2.50, latency_ms=80.0)

        ckpt = tmp_path / "bai_state.json"
        saved = router.save_state(ckpt)
        assert saved == ckpt and ckpt.exists()

        restored = EValueBAIRouter.load_state(ckpt)
        assert restored.status() == router.status()
        assert restored.to_dict() == router.to_dict()
        assert restored.select().arm_id == router.select().arm_id
