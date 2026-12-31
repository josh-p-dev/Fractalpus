"""Behavioral tests for SignedParetoLeaderboard & CrossFamilyParetoArena integrity."""

from __future__ import annotations

import hmac
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.arena_v2.coevolving_shadow_ring import HOLDOUT_SEAL_SHA256
from fractalpus.arena_v2.cross_family_pareto_arena import (
    CandidateEvaluation,
    CrossFamilyParetoArena,
    FixedBudgetSpec,
)
from fractalpus.arena_v2.signed_leaderboard import (
    ReleaseMetrics,
    SignedParetoLeaderboard,
)

_TEST_KEY = "ma3-unit-test-hmac-key"


def _metrics(q: float = 0.85, lat: float = 100.0, cost: float = 0.02, par: float = 4.0) -> ReleaseMetrics:
    return ReleaseMetrics(
        quality_score=q,
        median_latency_ms=lat,
        cost_per_task_usd=cost,
        effective_parallelism=par,
    )


def _rewrite_line(path: Path, index: int, mutator) -> None:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    obj = json.loads(lines[index])
    mutator(obj)
    lines[index] = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestSignedParetoLeaderboardIntegrity:
    def test_valid_chain_with_hmac_passes(self, tmp_path: Path) -> None:
        ledger = SignedParetoLeaderboard(tmp_path / "lb.jsonl")
        ledger.append_entry(
            release_tag="v1.0.0",
            commit_sha="aaa11111",
            metrics=_metrics(q=0.80),
            evidence_sha256="a" * 64,
            signing_key=_TEST_KEY,
        )
        ledger.append_entry(
            release_tag="v1.1.0",
            commit_sha="bbb22222",
            metrics=_metrics(q=0.90),
            evidence_sha256="b" * 64,
            signing_key=_TEST_KEY,
        )
        report = ledger.verify_chain(signing_key=_TEST_KEY, require_hmac=True)
        assert report.valid is True
        assert report.entry_count == 2
        assert report.checked_hmac is True
        assert report.offending_index is None

    @pytest.mark.parametrize(
        "field,bad_value",
        [
            ("entry_hash", ""),
            ("entry_hash", "not-a-sha256"),
            ("entry_hash", "0" * 64),
            ("hmac_sha256", ""),
            ("hmac_sha256", "bad-hmac"),
            ("hmac_sha256", "f" * 64),
        ],
    )
    def test_malformed_or_tampered_digest_fails_closed(
        self, tmp_path: Path, field: str, bad_value: str
    ) -> None:
        path = tmp_path / "lb.jsonl"
        ledger = SignedParetoLeaderboard(path)
        ledger.append_entry(
            release_tag="v1.0.0",
            commit_sha="aaa11111",
            metrics=_metrics(),
            evidence_sha256="a" * 64,
            signing_key=_TEST_KEY,
        )
        _rewrite_line(path, 0, lambda obj: obj.__setitem__(field, bad_value))
        report = ledger.verify_chain(signing_key=_TEST_KEY, require_hmac=True)
        assert report.valid is False
        assert report.offending_index == 0

    def test_missing_or_malformed_prev_hash_fails_closed(self, tmp_path: Path) -> None:
        path = tmp_path / "lb.jsonl"
        ledger = SignedParetoLeaderboard(path)
        ledger.append_entry(
            release_tag="v1.0.0",
            commit_sha="aaa11111",
            metrics=_metrics(q=0.80),
            evidence_sha256="a" * 64,
        )
        ledger.append_entry(
            release_tag="v1.1.0",
            commit_sha="bbb22222",
            metrics=_metrics(q=0.85),
            evidence_sha256="b" * 64,
        )
        _rewrite_line(path, 1, lambda obj: obj.__setitem__("prev_hash", ""))
        assert ledger.verify_chain().valid is False
        assert ledger.verify_chain().offending_index == 1

        _rewrite_line(path, 1, lambda obj: obj.__setitem__("prev_hash", "short"))
        assert ledger.verify_chain().valid is False
        assert ledger.verify_chain().offending_index == 1

    def test_verify_chain_uses_constant_time_compare_digest(self, tmp_path: Path) -> None:
        ledger = SignedParetoLeaderboard(tmp_path / "lb.jsonl")
        ledger.append_entry(
            release_tag="v1.0.0",
            commit_sha="aaa11111",
            metrics=_metrics(),
            evidence_sha256="a" * 64,
            signing_key=_TEST_KEY,
        )
        with patch.object(hmac, "compare_digest", wraps=hmac.compare_digest) as spy:
            report = ledger.verify_chain(signing_key=_TEST_KEY, require_hmac=True)
        assert report.valid is True
        # Called for prev_hash, entry_hash, and hmac_sha256.
        assert spy.call_count >= 3


def _candidate(
    candidate_id: str,
    family: str,
    budget_id: str,
    task_scores: dict[str, dict[str, float]],
) -> CandidateEvaluation:
    return CandidateEvaluation(
        candidate_id=candidate_id,
        family=family,
        budget_id=budget_id,
        per_task_objectives=task_scores,
        holdout_seal_sha256=HOLDOUT_SEAL_SHA256,
    )


class TestCrossFamilyParetoDeterminism:
    def test_rank_frontier_and_tie_breaking_independent_of_insertion_order(self) -> None:
        budget = FixedBudgetSpec(
            budget_id="b-ma3",
            task_ids=("t1", "t2", "t3"),
            max_tasks=3,
            seed=7,
        )
        tied_a = _candidate(
            "cand-a",
            "fam-alpha",
            budget.budget_id,
            {t: {"quality": 0.80, "speed": 0.50} for t in budget.task_ids},
        )
        tied_b = _candidate(
            "cand-b",
            "fam-beta",
            budget.budget_id,
            {t: {"quality": 0.80, "speed": 0.50} for t in budget.task_ids},
        )
        tradeoff_c = _candidate(
            "cand-c",
            "fam-gamma",
            budget.budget_id,
            {t: {"quality": 0.90, "speed": 0.40} for t in budget.task_ids},
        )

        arena_1 = CrossFamilyParetoArena(budget, n_resamples=100)
        for cand in (tradeoff_c, tied_b, tied_a):
            assert arena_1.evaluate_and_admit(cand).promoted is True

        arena_2 = CrossFamilyParetoArena(budget, n_resamples=100)
        for cand in (tied_a, tied_b, tradeoff_c):
            assert arena_2.evaluate_and_admit(cand).promoted is True

        order_1 = [(c.candidate_id, c.family) for c in arena_1.rank_frontier()]
        order_2 = [(c.candidate_id, c.family) for c in arena_2.rank_frontier()]
        assert order_1 == order_2
        assert order_1 == [
            ("cand-c", "fam-gamma"),
            ("cand-a", "fam-alpha"),
            ("cand-b", "fam-beta"),
        ]

        ok_1, viol_1 = arena_1.verify_frontier_invariant()
        ok_2, viol_2 = arena_2.verify_frontier_invariant()
        assert ok_1 is True and viol_1 == []
        assert ok_2 is True and viol_2 == []

    def test_evicted_elites_order_is_deterministic(self) -> None:
        budget = FixedBudgetSpec(
            budget_id="b-evict",
            task_ids=("t1", "t2"),
            max_tasks=2,
            seed=11,
        )
        weak_z = _candidate(
            "weak-z",
            "fam-z",
            budget.budget_id,
            {t: {"quality": 0.20, "speed": 0.20} for t in budget.task_ids},
        )
        weak_a = _candidate(
            "weak-a",
            "fam-a",
            budget.budget_id,
            {t: {"quality": 0.20, "speed": 0.20} for t in budget.task_ids},
        )
        strong = _candidate(
            "strong",
            "fam-s",
            budget.budget_id,
            {t: {"quality": 0.95, "speed": 0.95} for t in budget.task_ids},
        )

        arena = CrossFamilyParetoArena(budget, n_resamples=100)
        assert arena.evaluate_and_admit(weak_z).promoted is True
        assert arena.evaluate_and_admit(weak_a).promoted is True
        receipt = arena.evaluate_and_admit(strong)
        assert receipt.promoted is True
        assert receipt.evicted_elites == ("weak-a", "weak-z")
