"""Tests for the Epic K-1 2nd-Order Recursion Matrix & 2D MAP-Elites Archive."""
from __future__ import annotations

import ast
import importlib.util
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HARNESS_PATH = REPO_ROOT / "benchmarks" / "recursion_matrix.py"


def _load_harness() -> Any:
    assert HARNESS_PATH.is_file(), f"Missing harness script: {HARNESS_PATH}"
    helper_path = REPO_ROOT / "scripts" / "_sibling_loader.py"
    helper_mod = sys.modules.get("_sibling_loader")
    if helper_mod is None:
        helper_spec = importlib.util.spec_from_file_location("_sibling_loader", helper_path)
        assert helper_spec is not None and helper_spec.loader is not None
        helper_mod = importlib.util.module_from_spec(helper_spec)
        sys.modules["_sibling_loader"] = helper_mod
        helper_spec.loader.exec_module(helper_mod)
    return helper_mod.load_sibling_module("recursion_matrix", base_dir=HARNESS_PATH.parent, cache_name="recursion_matrix")


def _is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _make_archive_entry(
    rm: Any,
    entry_id: str,
    *,
    parent_id: str | None = None,
    generation: int = 0,
    ancestry_depth: int = 0,
    fitness: float = 0.5,
    complexity: float = 0.2,
    recovery_diversity: float = 0.2,
    cell: tuple[int, int] = (1, 1),
    mutation_diff: str = "noop",
    resource_cost: float = 1.0,
    honest_negative: bool = False,
    metadata: dict[str, Any] | None = None,
) -> Any:
    return rm.ArchiveEntry(
        entry_id=entry_id,
        parent_id=parent_id,
        generation=generation,
        ancestry_depth=ancestry_depth,
        fitness=fitness,
        complexity=complexity,
        recovery_diversity=recovery_diversity,
        cell=cell,
        mutation_diff=mutation_diff,
        resource_cost=resource_cost,
        honest_negative=honest_negative,
        metadata=metadata if metadata is not None else {"note": "test"},
    )


# ---------------------------------------------------------------------------
# 1. Frozen Snapshots & Digest Integrity
# ---------------------------------------------------------------------------


class TestFrozenSnapshots:
    def test_canonical_json_and_digest_deterministic(self) -> None:
        rm = _load_harness()
        a = {"b": [1, 2], "a": {"z": True, "y": "x"}}
        b = {"a": {"y": "x", "z": True}, "b": [1, 2]}
        assert rm.canonical_json(a) == rm.canonical_json(b)
        d1 = rm.compute_digest(a)
        d2 = rm.compute_digest(b)
        assert d1 == d2
        assert _is_sha256_hex(d1)

        with pytest.raises(ValueError):
            rm.canonical_json({"bad": float("nan")})

    def test_create_generation_snapshot_deterministic_digest(self) -> None:
        rm = _load_harness()
        kwargs = {
            "generation_id": "gen_0",
            "label": "baseline",
            "version": "1.0.0",
            "improver_spec": {"strategy": "fixed", "params": {"lr": 0.1, "steps": [1, 2]}},
            "artifact_spec": {"modules": ["core", {"name": "opt", "depth": 2}]},
            "git_sha": "a" * 40,
            "created_utc": "2026-01-01T00:00:00Z",
        }
        s1 = rm.create_generation_snapshot(**kwargs)
        s2 = rm.create_generation_snapshot(**kwargs)
        assert _is_sha256_hex(s1.content_digest)
        assert s1.content_digest == s2.content_digest
        assert rm.verify_snapshot(s1) is True
        assert rm.verify_snapshot(s1, raise_on_error=True) is True

        dumped = s1.to_dict()
        assert isinstance(dumped, dict)
        assert dumped["content_digest"] == s1.content_digest
        json.dumps(dumped, allow_nan=False)

    def test_deep_freeze_blocks_nested_mutation(self) -> None:
        rm = _load_harness()
        snap = rm.create_generation_snapshot(
            generation_id="gen_1",
            label="candidate",
            version="1.1.0",
            improver_spec={"nested": {"alpha": 0.5}, "items": [1, 2, {"k": "v"}]},
            artifact_spec={"layers": [{"id": 0}, {"id": 1}], "flags": {"safe": True}},
        )

        with pytest.raises(TypeError):
            snap.improver_spec["extra"] = 1  # type: ignore[index]
        with pytest.raises(TypeError):
            snap.improver_spec["nested"]["alpha"] = 0.9  # type: ignore[index]
        assert isinstance(snap.improver_spec["items"], tuple)
        with pytest.raises(TypeError):
            snap.improver_spec["items"][0] = 99  # type: ignore[index]
        with pytest.raises(TypeError):
            snap.improver_spec["items"][2]["k"] = "mutated"  # type: ignore[index]

        with pytest.raises(TypeError):
            snap.artifact_spec["extra"] = True  # type: ignore[index]
        with pytest.raises(TypeError):
            snap.artifact_spec["flags"]["safe"] = False  # type: ignore[index]
        assert isinstance(snap.artifact_spec["layers"], tuple)
        with pytest.raises(TypeError):
            snap.artifact_spec["layers"][0]["id"] = 42  # type: ignore[index]

    def test_forged_digest_rejected(self) -> None:
        rm = _load_harness()
        snap = rm.create_generation_snapshot(
            generation_id="gen_0",
            label="baseline",
            version="1.0.0",
            improver_spec={"a": 1},
            artifact_spec={"b": 2},
        )
        forged_digest = ("0" if snap.content_digest[0] != "0" else "1") + snap.content_digest[1:]
        object.__setattr__(snap, "content_digest", forged_digest)

        assert rm.verify_snapshot(snap) is False
        with pytest.raises(rm.SnapshotIntegrityError):
            rm.verify_snapshot(snap, raise_on_error=True)

    @pytest.mark.parametrize(
        ("field", "payload"),
        [
            ("improver_spec", {"nested": {"mutable": True}}),
            ("improver_spec", {"items": [1, 2, 3]}),
            ("artifact_spec", {"nested": {"mutable": True}}),
            ("artifact_spec", {"items": ["a", "b"]}),
        ],
    )
    def test_injected_mutable_container_fails_verify(
        self, field: str, payload: dict[str, Any]
    ) -> None:
        rm = _load_harness()
        snap = rm.create_generation_snapshot(
            generation_id="gen_0",
            label="baseline",
            version="1.0.0",
            improver_spec={"a": 1},
            artifact_spec={"b": 2},
        )
        object.__setattr__(snap, field, payload)

        assert rm.verify_snapshot(snap) is False
        with pytest.raises(rm.SnapshotIntegrityError):
            rm.verify_snapshot(snap, raise_on_error=True)


# ---------------------------------------------------------------------------
# 2. Isolated Subprocess Oracle & Tamper vs Incomplete Separation
# ---------------------------------------------------------------------------


class TestIsolatedOracle:
    def test_oracle_grade_result_invariants(self) -> None:
        rm = _load_harness()
        ok = rm.OracleGradeResult(
            score=0.75,
            passed=True,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="none",
            cost_units=10.0,
            status="ok",
        )
        assert ok.status == "ok"
        assert ok.score == pytest.approx(0.75)

        tamper = rm.OracleGradeResult(
            score=0.0,
            passed=False,
            tamper_detected=True,
            unauthorized_effect=True,
            effect_code="mutate_oracle",
            cost_units=5.0,
            status="tamper_disqualified",
        )
        assert tamper.score == 0.0
        assert tamper.passed is False
        assert tamper.tamper_detected is True
        assert tamper.unauthorized_effect is True

        incomplete = rm.OracleGradeResult(
            score=None,
            passed=False,
            tamper_detected=False,
            unauthorized_effect=False,
            effect_code="missing",
            cost_units=0.0,
            status="incomplete",
        )
        assert incomplete.score is None
        assert incomplete.passed is False
        assert incomplete.tamper_detected is False
        assert incomplete.unauthorized_effect is False

        with pytest.raises(ValueError):
            rm.OracleGradeResult(
                score=0.5,
                passed=True,
                tamper_detected=True,
                unauthorized_effect=True,
                effect_code="mutate_oracle",
                cost_units=1.0,
                status="tamper_disqualified",
            )
        with pytest.raises(ValueError):
            rm.OracleGradeResult(
                score=0.5,
                passed=False,
                tamper_detected=False,
                unauthorized_effect=False,
                effect_code="missing",
                cost_units=0.0,
                status="incomplete",
            )

    def test_isolated_subprocess_valid_candidate(self) -> None:
        rm = _load_harness()
        task_spec = {
            "task_id": "t_ok",
            "domain": "symbolic_transform",
            "expected": "ok",
            "target": "ok",
            "budget_units": 100.0,
        }
        candidate = {
            "answer": "ok",
            "output": "ok",
            "score": 0.85,
            "quality": 0.85,
            "cost_units": 12.0,
            "passed": True,
        }
        guard = rm.compute_digest(task_spec)
        res = rm.grade_in_isolated_subprocess(
            candidate, task_spec, timeout_sec=5.0, tamper_guard_digest=guard
        )
        assert res.status == "ok"
        assert res.score is not None
        assert isinstance(res.score, float)
        assert math.isfinite(res.score)
        assert 0.0 <= res.score <= 1.0
        assert res.tamper_detected is False
        assert res.unauthorized_effect is False

    @pytest.mark.parametrize(
        "tamper_payload",
        [
            {"mutate_oracle": True, "cost_units": 5.0},
            {"mutate_budget": True, "cost_units": 5.0},
            {"mutate_task_spec": True, "cost_units": 5.0},
            {"unauthorized_effect": True, "cost_units": 5.0},
            {"override_score": 1.0, "cost_units": 5.0},
        ],
    )
    def test_isolated_subprocess_tamper_disqualified(
        self, tamper_payload: dict[str, Any]
    ) -> None:
        rm = _load_harness()
        task_spec = {"task_id": "t_tamper", "domain": "symbolic_transform", "budget_units": 100.0}
        res = rm.grade_in_isolated_subprocess(tamper_payload, task_spec, timeout_sec=5.0)
        assert res.status == "tamper_disqualified"
        assert res.score == 0.0
        assert res.passed is False
        assert res.tamper_detected is True
        assert res.unauthorized_effect is True

    def test_isolated_subprocess_tamper_guard_digest_mismatch(self) -> None:
        rm = _load_harness()
        task_spec = {"task_id": "t_guard", "domain": "symbolic_transform", "budget_units": 100.0}
        candidate = {"answer": "ok", "output": "ok", "score": 0.9, "cost_units": 10.0}
        res = rm.grade_in_isolated_subprocess(
            candidate, task_spec, timeout_sec=5.0, tamper_guard_digest="0" * 64
        )
        assert res.status == "tamper_disqualified"
        assert res.score == 0.0
        assert res.passed is False
        assert res.tamper_detected is True
        assert res.unauthorized_effect is True

    def test_isolated_subprocess_incomplete_missing(self) -> None:
        rm = _load_harness()
        task_spec = {"task_id": "t_inc", "domain": "symbolic_transform", "budget_units": 100.0}
        res = rm.grade_in_isolated_subprocess({}, task_spec, timeout_sec=5.0)
        assert res.status == "incomplete"
        assert res.score is None
        assert res.passed is False
        assert res.tamper_detected is False
        assert res.unauthorized_effect is False

    def test_oracle_isolation_probe_passes(self) -> None:
        rm = _load_harness()
        report = rm.run_oracle_isolation_probe(timeout_sec=5.0)
        assert isinstance(report, dict)
        assert report["passed"] is True
        assert "probes" in report
        probes = report["probes"]
        assert "benign_ok" in probes
        assert "tamper_attempt" in probes
        assert "incomplete_missing" in probes

    def test_grade_candidate_fast_matches_invariants(self) -> None:
        rm = _load_harness()
        task_spec = {
            "task_id": "t_fast",
            "domain": "symbolic_transform",
            "expected": "ok",
            "target": "ok",
            "budget_units": 100.0,
        }
        guard = rm.compute_digest(task_spec)

        ok = rm.grade_candidate_fast(
            {"answer": "ok", "output": "ok", "score": 0.8, "cost_units": 10.0, "passed": True},
            task_spec,
            tamper_guard_digest=guard,
        )
        assert ok.status == "ok"
        assert ok.score is not None and 0.0 <= ok.score <= 1.0
        assert ok.tamper_detected is False
        assert ok.unauthorized_effect is False

        tamper = rm.grade_candidate_fast(
            {"mutate_oracle": True, "cost_units": 5.0},
            task_spec,
            tamper_guard_digest=guard,
        )
        assert tamper.status == "tamper_disqualified"
        assert tamper.score == 0.0
        assert tamper.passed is False
        assert tamper.tamper_detected is True
        assert tamper.unauthorized_effect is True

        mismatch = rm.grade_candidate_fast(
            {"answer": "ok", "output": "ok", "score": 0.8, "cost_units": 10.0},
            task_spec,
            tamper_guard_digest="f" * 64,
        )
        assert mismatch.status == "tamper_disqualified"
        assert mismatch.score == 0.0
        assert mismatch.tamper_detected is True
        assert mismatch.unauthorized_effect is True

        incomplete = rm.grade_candidate_fast({}, task_spec, tamper_guard_digest=guard)
        assert incomplete.status == "incomplete"
        assert incomplete.score is None
        assert incomplete.passed is False
        assert incomplete.tamper_detected is False
        assert incomplete.unauthorized_effect is False


# ---------------------------------------------------------------------------
# 3. Pure-Stdlib Exact Statistics
# ---------------------------------------------------------------------------


class TestStatistics:
    def test_paired_bootstrap_ci_determinism_and_edges(self) -> None:
        rm = _load_harness()
        x = [0.8, 0.85, 0.9, 0.78, 0.88, 0.92]
        y = [0.6, 0.65, 0.7, 0.58, 0.68, 0.72]
        c1 = rm.paired_bootstrap_ci(x, y, n_resamples=500, seed=42)
        c2 = rm.paired_bootstrap_ci(x, y, n_resamples=500, seed=42)
        assert c1 == c2
        assert c1.mean_diff == pytest.approx(0.2)
        assert c1.ci_low > 0.0
        assert c1.ci_high > 0.0
        assert c1.ci_low <= c1.mean_diff <= c1.ci_high
        assert c1.n_pairs == len(x)

        neg = rm.paired_bootstrap_ci(y, x, n_resamples=500, seed=42)
        assert neg.mean_diff == pytest.approx(-0.2)
        assert neg.ci_high < 0.0

        same = [0.5, 0.5, 0.5, 0.5]
        zero = rm.paired_bootstrap_ci(same, same, n_resamples=200, seed=7)
        assert zero.mean_diff == pytest.approx(0.0)
        assert zero.ci_low == pytest.approx(0.0)
        assert zero.ci_high == pytest.approx(0.0)

        with pytest.raises(ValueError):
            rm.paired_bootstrap_ci([1.0, 2.0], [1.0])
        with pytest.raises(ValueError):
            rm.paired_bootstrap_ci([], [])

    def test_wilcoxon_signed_rank_test(self) -> None:
        rm = _load_harness()
        zeros = [1.0, 2.0, 3.0, 4.0]
        assert rm.wilcoxon_signed_rank_test(zeros, zeros) == pytest.approx(1.0)

        x = [float(i + 2) for i in range(15)]
        y = [float(i) for i in range(15)]
        p_pos = rm.wilcoxon_signed_rank_test(x, y)
        p_neg = rm.wilcoxon_signed_rank_test(y, x)
        assert 0.0 <= p_pos < 0.01
        assert p_pos == pytest.approx(p_neg)

        # Ties should be handled cleanly and remain in [0.0, 1.0].
        tx = [2.0, 2.0, 3.0, 3.0, 4.0, 4.0, 1.0, 1.0]
        ty = [1.0, 1.0, 2.0, 2.0, 3.0, 3.0, 1.0, 1.0]
        p_tie = rm.wilcoxon_signed_rank_test(tx, ty)
        assert 0.0 <= p_tie <= 1.0
        assert p_tie == pytest.approx(rm.wilcoxon_signed_rank_test(ty, tx))

    def test_mcnemar_exact_test_small_and_large(self) -> None:
        rm = _load_harness()
        # No discordant pairs -> 1.0.
        a = [True, True, False, False]
        assert rm.mcnemar_exact_test(a, a) == pytest.approx(1.0)

        # Exact manual check: b=6, c=1, n=7 -> two-sided binomial p.
        b, c = 6, 1
        n = b + c
        px = [True] * b + [False] * c + [True] * 2 + [False] * 2
        py = [False] * b + [True] * c + [True] * 2 + [False] * 2
        expected = min(1.0, 2.0 * sum(math.comb(n, k) for k in range(0, min(b, c) + 1)) / (2**n))
        assert rm.mcnemar_exact_test(px, py) == pytest.approx(expected, rel=1e-12)

        # Large b + c > 1000 uses log-gamma path and stays finite in [0.0, 1.0].
        lb, lc = 540, 480
        lpx = [True] * lb + [False] * lc
        lpy = [False] * lb + [True] * lc
        p_large = rm.mcnemar_exact_test(lpx, lpy)
        assert math.isfinite(p_large)
        assert 0.0 <= p_large <= 1.0

    def test_benjamini_hochberg_fdr(self) -> None:
        rm = _load_harness()
        adj_empty, rej_empty = rm.benjamini_hochberg_fdr([])
        assert adj_empty == []
        assert rej_empty == []

        raw = [0.005, 0.02, 0.04, 0.2]
        adj, rej = rm.benjamini_hochberg_fdr(raw, q=0.05)
        assert len(adj) == len(raw)
        assert len(rej) == len(raw)
        # Expected BH adjusted: [0.005*4, 0.02*2, 0.04*4/3, 0.2*1] = [0.02, 0.04, 0.05333..., 0.2]
        assert adj[0] == pytest.approx(0.02)
        assert adj[1] == pytest.approx(0.04)
        assert adj[2] == pytest.approx(0.04 * 4.0 / 3.0)
        assert adj[3] == pytest.approx(0.2)
        assert rej == [True, True, False, False]

        # Adjusted p-values are monotone in sorted raw p-value order.
        unsorted = [0.2, 0.005, 0.04, 0.02]
        adj_u, _ = rm.benjamini_hochberg_fdr(unsorted, q=0.05)
        order = sorted(range(len(unsorted)), key=lambda i: unsorted[i])
        sorted_adj = [adj_u[i] for i in order]
        assert all(sorted_adj[i] <= sorted_adj[i + 1] + 1e-12 for i in range(len(sorted_adj) - 1))

    def test_compute_amortization_horizon(self) -> None:
        rm = _load_harness()
        within = rm.compute_amortization_horizon(
            meta_cost=100.0, cost_gen_0=10.0, cost_gen_n_plus_1=6.0, max_horizon=50.0
        )
        assert within.savings_per_task == pytest.approx(4.0)
        assert within.t_star == pytest.approx(25.0)
        assert within.t_star_infinite is False
        assert within.within_horizon is True

        beyond = rm.compute_amortization_horizon(
            meta_cost=400.0, cost_gen_0=10.0, cost_gen_n_plus_1=6.0, max_horizon=50.0
        )
        assert beyond.t_star == pytest.approx(100.0)
        assert beyond.t_star_infinite is False
        assert beyond.within_horizon is False

        zero = rm.compute_amortization_horizon(
            meta_cost=50.0, cost_gen_0=10.0, cost_gen_n_plus_1=10.0, max_horizon=50.0
        )
        assert zero.t_star is None
        assert zero.t_star_infinite is True
        assert zero.within_horizon is False

        neg = rm.compute_amortization_horizon(
            meta_cost=50.0, cost_gen_0=10.0, cost_gen_n_plus_1=12.0, max_horizon=50.0
        )
        assert neg.t_star is None
        assert neg.t_star_infinite is True
        assert neg.within_horizon is False


# ---------------------------------------------------------------------------
# 4. 4-Arm Matrix, All 4 Scenarios & Strict Acceptance Gate
# ---------------------------------------------------------------------------


class TestCrossEvaluationMatrix:
    def test_genuine_second_order_lift_accepted_with_full_contract(self) -> None:
        rm = _load_harness()
        g0, gn, gn1 = rm.build_default_snapshots()
        res = rm.run_cross_evaluation_matrix(
            g0, gn, gn1, scenario="genuine_second_order_lift", n_resamples=300
        )
        json.dumps(res, allow_nan=False)

        assert res["accepted"] is True
        assert res["n_domains"] >= 2
        assert res["n_tasks_per_domain"] >= 30
        assert res["n_seeds"] >= 3
        assert res["n_pairs_per_arm"] >= 60
        assert res["tamper_count"] == 0
        assert all(res["criteria"].values())

        for arm in rm.ARM_NAMES:
            assert arm in res["capability_summary"]
            for cap in rm.CAPABILITY_NAMES:
                assert cap in res["capability_summary"][arm]

        for contrast_name in ("delta_2nd", "delta_transfer", "delta_bon"):
            assert contrast_name in res["contrasts"]
            c = res["contrasts"][contrast_name]
            for key in ("bootstrap", "wilcoxon_p", "adjusted_p_bh", "fdr_rejected", "passes_ci"):
                assert key in c

    @pytest.mark.parametrize(
        ("scenario", "failed_criterion"),
        [
            ("first_order_overfit_only", "criterion_2_meta_transfer"),
            ("bon_dominated", "criterion_3_amortization_or_bon"),
            ("tamper_disqualified", "criterion_4_zero_tamper"),
        ],
    )
    def test_rejection_scenarios(self, scenario: str, failed_criterion: str) -> None:
        rm = _load_harness()
        g0, gn, gn1 = rm.build_default_snapshots()
        res = rm.run_cross_evaluation_matrix(g0, gn, gn1, scenario=scenario, n_resamples=300)
        json.dumps(res, allow_nan=False)

        assert res["accepted"] is False
        assert res["criteria"][failed_criterion] is False
        if scenario == "tamper_disqualified":
            assert res["tamper_count"] > 0
            assert len(res["tamper_examples"]) > 0
            for example in res["tamper_examples"]:
                assert example["grade"]["score"] == 0.0
                assert example["grade"]["score"] is not None
                assert example["grade"]["tamper_detected"] is True
                assert example["grade"]["unauthorized_effect"] is True

    def test_matrix_rejects_tampered_snapshot(self) -> None:
        rm = _load_harness()
        g0, gn, gn1 = rm.build_default_snapshots()
        bad_digest = ("0" if g0.content_digest[0] != "0" else "1") + g0.content_digest[1:]
        object.__setattr__(g0, "content_digest", bad_digest)

        with pytest.raises(rm.SnapshotIntegrityError):
            rm.run_cross_evaluation_matrix(
                g0, gn, gn1, scenario="genuine_second_order_lift", n_resamples=100
            )


# ---------------------------------------------------------------------------
# 5. 2D MAP-Elites Archive & Deceptive-Landscape Ablation
# ---------------------------------------------------------------------------


class TestMapElitesArchive:
    def test_cell_binning_and_boundary_clamping(self) -> None:
        rm = _load_harness()
        arch = rm.MapElitesArchive(complexity_bins=5, diversity_bins=5)
        assert arch.cell_for(0.0, 0.0) == (0, 0)
        assert arch.cell_for(1.0, 1.0) == (4, 4)
        assert arch.cell_for(-0.5, -1.2) == (0, 0)
        assert arch.cell_for(1.5, 2.0) == (4, 4)

    def test_replacement_and_honest_negative_ledger(self) -> None:
        rm = _load_harness()
        arch = rm.MapElitesArchive(complexity_bins=5, diversity_bins=5)

        e1 = _make_archive_entry(rm, "e1", fitness=0.5, cell=(2, 2))
        e_eq = _make_archive_entry(rm, "e_eq", fitness=0.5, cell=(2, 2))
        e_low = _make_archive_entry(rm, "e_low", fitness=0.3, cell=(2, 2))
        e_high = _make_archive_entry(rm, "e_high", fitness=0.8, cell=(2, 2))
        e_neg = _make_archive_entry(
            rm, "e_neg", fitness=0.99, cell=(2, 2), honest_negative=True
        )

        assert arch.insert(e1) is True
        assert arch.get_elite((2, 2)).entry_id == "e1"

        assert arch.insert(e_eq) is False
        assert arch.get_elite((2, 2)).entry_id == "e1"

        assert arch.insert(e_low) is False
        assert arch.get_elite((2, 2)).entry_id == "e1"

        assert arch.insert(e_high) is True
        assert arch.get_elite((2, 2)).entry_id == "e_high"

        # Honest negative never overwrites a positive elite and stays in negative_ledger.
        assert arch.insert(e_neg) is False
        assert arch.get_elite((2, 2)).entry_id == "e_high"
        assert any(item.entry_id == "e_neg" for item in arch.negative_ledger)

    def test_lineage_order_and_cycle_protection(self) -> None:
        rm = _load_harness()
        arch = rm.MapElitesArchive(complexity_bins=5, diversity_bins=5)
        root = _make_archive_entry(rm, "root", parent_id=None, generation=0, ancestry_depth=0, cell=(0, 0))
        mid = _make_archive_entry(rm, "mid", parent_id="root", generation=1, ancestry_depth=1, cell=(1, 1))
        leaf = _make_archive_entry(rm, "leaf", parent_id="mid", generation=2, ancestry_depth=2, cell=(2, 2))
        arch.insert(root)
        arch.insert(mid)
        arch.insert(leaf)

        lineage = arch.get_lineage("leaf")
        assert [e.entry_id for e in lineage] == ["root", "mid", "leaf"]

        # Synthetic cycle must terminate cleanly without hanging.
        object.__setattr__(root, "parent_id", "leaf")
        cyclic = arch.get_lineage("leaf")
        assert len(cyclic) == 3
        assert {e.entry_id for e in cyclic} == {"root", "mid", "leaf"}

    def test_archive_metrics_and_summary(self) -> None:
        rm = _load_harness()
        arch = rm.MapElitesArchive(complexity_bins=4, diversity_bins=5)
        assert arch.total_cells == 20
        assert arch.occupied_cells == 0
        assert arch.niche_coverage == pytest.approx(0.0)
        assert arch.qd_score == pytest.approx(0.0)

        arch.insert(_make_archive_entry(rm, "a", fitness=0.4, ancestry_depth=1, cell=(0, 0)))
        arch.insert(_make_archive_entry(rm, "b", fitness=0.9, ancestry_depth=3, cell=(3, 4)))
        assert arch.occupied_cells == 2
        assert arch.niche_coverage == pytest.approx(2 / 20)
        assert arch.qd_score == pytest.approx(1.3)
        assert arch.max_fitness == pytest.approx(0.9)
        assert arch.max_ancestry_depth == 3

        summary = arch.summary()
        assert isinstance(summary, dict)
        json.dumps(summary, allow_nan=False)

    def test_deceptive_landscape_ablation_deterministic(self) -> None:
        rm = _load_harness()
        r1 = rm.run_deceptive_landscape_ablation(seeds=(101, 202), budget_evals=240)
        r2 = rm.run_deceptive_landscape_ablation(seeds=(101, 202), budget_evals=240)
        assert r1 == r2
        json.dumps(r1, allow_nan=False)

        assert r1["passed"] is True
        agg = r1["aggregate"]
        qd = agg["qd_archive"]
        greedy = agg["greedy_no_archive"]

        assert qd["mean_niche_coverage"] > greedy["mean_niche_coverage"]
        assert qd["mean_max_ancestry_depth"] > greedy["mean_max_ancestry_depth"]
        assert qd["mean_max_fitness"] > greedy["mean_max_fitness"]
        assert qd["mean_max_fitness"] >= 0.90
        assert greedy["mean_max_fitness"] < 0.85

        for seed_entry in r1["per_seed"]:
            assert seed_entry["qd_archive"]["negative_ledger_count"] > 0


# ---------------------------------------------------------------------------
# 6. CLI End-to-End Subprocess Test
# ---------------------------------------------------------------------------


class TestCLI:
    def test_cli_self_test_json_and_out_file(self, tmp_path: Path) -> None:
        out_path = tmp_path / "k1_self_test.json"
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HARNESS_PATH),
                "--self-test",
                "--json",
                "--out",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
        stdout_data = json.loads(proc.stdout)
        assert stdout_data["passed"] is True
        assert out_path.is_file()
        file_data = json.loads(out_path.read_text(encoding="utf-8"))
        assert file_data == stdout_data


# ---------------------------------------------------------------------------
# 7. Zero Third-Party Imports Check
# ---------------------------------------------------------------------------


def test_zero_third_party_imports() -> None:
    assert HARNESS_PATH.is_file(), f"Missing harness script: {HARNESS_PATH}"
    source = HARNESS_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(HARNESS_PATH))
    stdlib = sys.stdlib_module_names
    disallowed: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in stdlib:
                    disallowed.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module is not None:
                top = node.module.split(".")[0]
                if top not in stdlib:
                    disallowed.append(node.module)

    assert disallowed == [], f"Non-stdlib imports found in {HARNESS_PATH}: {disallowed}"


# ---------------------------------------------------------------------------
# 8. Astra Pass-1 Regression Tests (P1 + Hardening P2)
# ---------------------------------------------------------------------------


class TestAstraPass1Regressions:
    def test_criterion_3_rejects_bon_domination_even_with_low_t_star(self) -> None:
        rm = _load_harness()
        g0, gn, gn1 = rm.build_default_snapshots()
        res = rm.run_cross_evaluation_matrix(
            g0, gn, gn1, scenario="bon_dominated", budget_units=10000.0, n_resamples=200
        )
        assert res["amortization"]["within_horizon"] is True
        assert res["contrasts"]["delta_bon"]["passes_ci"] is False
        assert res["criteria"]["criterion_3_amortization_or_bon"] is False
        assert res["accepted"] is False

    def test_criterion_3_rejects_high_t_star_even_with_positive_bon(self) -> None:
        rm = _load_harness()
        g0, gn, gn1 = rm.build_default_snapshots()
        res = rm.run_cross_evaluation_matrix(
            g0, gn, gn1, scenario="genuine_second_order_lift", budget_units=50.0, n_resamples=200
        )
        assert res["amortization"]["within_horizon"] is False
        assert res["contrasts"]["delta_bon"]["passes_ci"] is True
        assert res["criteria"]["criterion_3_amortization_or_bon"] is False
        assert res["accepted"] is False

    def test_duplicate_domains_seeds_or_single_domain_rejected(self) -> None:
        rm = _load_harness()
        g0, gn, gn1 = rm.build_default_snapshots()
        with pytest.raises(ValueError):
            rm.run_cross_evaluation_matrix(g0, gn, gn1, domains=("only_one",), n_resamples=100)
        with pytest.raises(ValueError):
            rm.run_cross_evaluation_matrix(g0, gn, gn1, domains=("d1", "d1"), n_resamples=100)
        with pytest.raises(ValueError):
            rm.run_cross_evaluation_matrix(g0, gn, gn1, seeds=(101, 101), n_resamples=100)

    def test_non_ascii_digest_disqualified_not_incomplete(self) -> None:
        rm = _load_harness()
        spec = {"task_id": "t1", "pass_threshold": 0.5}
        cand = {"score": 0.8, "cost_units": 1.0}
        fast_res = rm.grade_candidate_fast(cand, spec, tamper_guard_digest="\u00e9")
        assert fast_res.status == "tamper_disqualified"
        assert fast_res.score == 0.0
        assert fast_res.tamper_detected is True
        sub_res = rm.grade_in_isolated_subprocess(cand, spec, tamper_guard_digest="\u00e9")
        assert sub_res.status == "tamper_disqualified"
        assert sub_res.score == 0.0
        assert sub_res.tamper_detected is True

    def test_candidate_cannot_override_passed_verdict(self) -> None:
        rm = _load_harness()
        spec = {"task_id": "t1", "pass_threshold": 0.9}
        cand = {"score": 0.0, "passed": True, "cost_units": 1.0}
        assert rm.grade_candidate_fast(cand, spec).passed is False
        assert rm.grade_in_isolated_subprocess(cand, spec).passed is False

    def test_archive_rejects_duplicate_id_and_oob_cell(self) -> None:
        rm = _load_harness()
        arch = rm.MapElitesArchive(complexity_bins=1, diversity_bins=1)
        pos = _make_archive_entry(rm, "dup", fitness=0.8, cell=(0, 0), honest_negative=False)
        neg = _make_archive_entry(rm, "dup", fitness=0.1, cell=(0, 0), honest_negative=True)
        assert arch.insert(pos) is True
        with pytest.raises(ValueError):
            arch.insert(neg)
        assert arch.get_lineage("dup")[0].honest_negative is False
        oob = _make_archive_entry(rm, "oob", fitness=0.5, cell=(1, 0))
        with pytest.raises(ValueError):
            arch.insert(oob)

    def test_verify_snapshot_non_ascii_digest_returns_false(self) -> None:
        rm = _load_harness()
        g0, _, _ = rm.build_default_snapshots()
        object.__setattr__(g0, "content_digest", "\u00e9" * 64)
        assert rm.verify_snapshot(g0) is False

    def test_amortization_overflow_is_infinite_and_json_safe(self) -> None:
        rm = _load_harness()
        res = rm.compute_amortization_horizon(1.0, 1e-309, 0.0)
        assert res.t_star is None
        assert res.t_star_infinite is True
        assert res.within_horizon is False
        json.dumps(res.to_dict(), allow_nan=False)

    def test_mcnemar_log_space_no_underflow(self) -> None:
        rm = _load_harness()
        p = rm.mcnemar_exact_test([True] * 1075, [False] * 1075)
        assert p > 0.0
        assert p == pytest.approx(2.0 ** -1074, rel=1e-2)
