"""Deterministic unit and falsification suite for Epic G-1 (#349).

Covers:
- EXP-G1-1: StigmergicBlackboard (TTL decay, salience ranking, zero stale resurrection,
  per-consumer delivery independence, <800 char injection budget, atomic save/load)
- EXP-G1-2: CausalGraveyard (bi-temporal queries, causal ancestry/descendants, cycle
  rejection, anytime-valid e-value auto-quarantine, atomic save/load)
- EXP-G1-3: PlanCrossoverEngine (plan diversification, S* distinguishing inputs,
  seeded bug benchmark, 100% permutation invariance, 1-pass ColMAD cap, mechanism synthesis)
- EXP-G1-4: PeerReputationLedger (receipt-gated counterexample bounties, slot-decay
  fingerprint deduplication, Brier/reputation damping against rubber-stampers and
  nitpickers, atomic save/load)
"""

from __future__ import annotations

import hashlib
import itertools
from pathlib import Path

import pytest

from fractalpus.blackboard_g1 import (
    DEFAULT_INJECTION_BUDGET_CHARS,
    ENTRY_KINDS,
    BlackboardEntry,
    CausalGraveyard,
    CausalScar,
    CrossoverResult,
    DeliveryRecord,
    DistinguishingInput,
    ExecutionReceipt,
    PeerAuditRecord,
    PeerReputationLedger,
    PlanBranch,
    PlanCrossoverEngine,
    StigmergicBlackboard,
)


def _make_receipt(
    *,
    exit_code: int = 1,
    failing_test: str = "tests/test_sample.py::test_edge_case",
    output_text: str = "AssertionError: expected 2, got 1",
    output_sha256: str | None = None,
) -> ExecutionReceipt:
    digest = (
        output_sha256
        if output_sha256 is not None
        else hashlib.sha256(output_text.encode("utf-8")).hexdigest()
    )
    return ExecutionReceipt(
        exit_code=exit_code,
        failing_test=failing_test,
        output_text=output_text,
        output_sha256=digest,
    )


def _make_entry(
    artifact_id: str,
    *,
    kind: str = "hypothesis",
    author_id: str = "agent_a",
    summary: str = "Concise observation",
    salience: float = 0.5,
    created_at: float = 100.0,
    ttl_seconds: float = 100.0,
    scope_tags: tuple[str, ...] = ("core",),
    payload: dict | None = None,
) -> BlackboardEntry:
    return BlackboardEntry(
        artifact_id=artifact_id,
        kind=kind,
        author_id=author_id,
        summary=summary,
        salience=salience,
        created_at=created_at,
        ttl_seconds=ttl_seconds,
        scope_tags=scope_tags,
        payload=payload or {},
    )


# ---------------------------------------------------------------------------
# EXP-G1-1: StigmergicBlackboard
# ---------------------------------------------------------------------------


class TestStigmergicBlackboard:
    def test_entry_validation_errors(self) -> None:
        assert "hypothesis" in ENTRY_KINDS
        assert DEFAULT_INJECTION_BUDGET_CHARS < 800

        with pytest.raises(ValueError):
            _make_entry("a1", kind="unknown_kind")

        for bad_salience in (-0.01, 1.01):
            with pytest.raises(ValueError):
                _make_entry("a1", salience=bad_salience)

        for bad_ttl in (0.0, -10.0):
            with pytest.raises(ValueError):
                _make_entry("a1", ttl_seconds=bad_ttl)

        for bad_id in ("", "   "):
            with pytest.raises(ValueError):
                _make_entry(bad_id)

        for bad_author in ("", "   "):
            with pytest.raises(ValueError):
                _make_entry("a1", author_id=bad_author)

    def test_blackboard_budget_validation(self) -> None:
        for bad_budget in (0, -5, 800, 1200):
            with pytest.raises(ValueError):
                StigmergicBlackboard(max_injection_chars=bad_budget)

    def test_ttl_decay_and_expiry_boundaries(self) -> None:
        entry = _make_entry("e1", created_at=100.0, ttl_seconds=200.0)

        assert entry.is_expired(100.0) is False
        assert entry.ttl_decay_factor(100.0) == pytest.approx(1.0)

        assert entry.is_expired(200.0) is False
        assert entry.ttl_decay_factor(200.0) == pytest.approx(0.5)

        assert entry.is_expired(300.0) is True
        assert entry.ttl_decay_factor(300.0) == pytest.approx(0.0)

        assert entry.is_expired(350.0) is True
        assert entry.ttl_decay_factor(350.0) == pytest.approx(0.0)

    def test_salience_ranking_beats_fifo_and_excludes_expired(self) -> None:
        bb = StigmergicBlackboard()
        now = 200.0

        # Expired high-salience entries (must NEVER be resurrected)
        bb.publish(_make_entry("exp_1", salience=1.0, created_at=10.0, ttl_seconds=50.0))
        bb.publish(_make_entry("exp_2", salience=0.99, created_at=140.0, ttl_seconds=60.0))

        # Live entries: newest ones have low salience; older live ones have high salience
        bb.publish(_make_entry("high_1", salience=0.95, created_at=150.0, ttl_seconds=200.0))
        bb.publish(_make_entry("high_2", salience=0.90, created_at=155.0, ttl_seconds=200.0))
        bb.publish(_make_entry("low_1", salience=0.10, created_at=195.0, ttl_seconds=200.0))
        bb.publish(_make_entry("low_2", salience=0.05, created_at=199.0, ttl_seconds=200.0))

        k = 2
        ranked = bb.query_ranked(now=now, k=k)
        ranked_ids = [e.artifact_id for e in ranked]
        relevant = {"high_1", "high_2"}

        # FIFO (newest k entries regardless of salience) gets low_2, low_1 -> precision@2 == 0.0
        fifo_ids = ["low_2", "low_1"]
        fifo_precision = sum(1 for x in fifo_ids if x in relevant) / k
        ranked_precision = sum(1 for x in ranked_ids if x in relevant) / k

        assert ranked_precision > fifo_precision
        assert ranked_precision == pytest.approx(1.0)
        assert not ({"exp_1", "exp_2"} & set(ranked_ids))

    def test_adversarial_ranker_cannot_resurrect_expired_entries(self) -> None:
        def adversarial_ranker(entry: BlackboardEntry, _now: float) -> float:
            if entry.artifact_id.startswith("expired_"):
                return 1e9
            return 0.1

        bb = StigmergicBlackboard(ranker=adversarial_ranker)
        bb.publish(_make_entry("expired_a", salience=1.0, created_at=0.0, ttl_seconds=10.0, summary="STALE_A"))
        bb.publish(_make_entry("expired_b", salience=1.0, created_at=5.0, ttl_seconds=10.0, summary="STALE_B"))
        bb.publish(_make_entry("live_a", salience=0.2, created_at=50.0, ttl_seconds=100.0, summary="LIVE_A"))

        ranked = bb.query_ranked(now=60.0, k=5)
        assert [e.artifact_id for e in ranked] == ["live_a"]

        rendered = bb.render_injection(now=60.0, k=5)
        assert "STALE_A" not in rendered
        assert "STALE_B" not in rendered
        assert "LIVE_A" in rendered

    def test_deterministic_tie_breaking(self) -> None:
        bb = StigmergicBlackboard(ranker=lambda _e, _n: 0.75)
        # Same score, different created_at and artifact_id
        bb.publish(_make_entry("b_id", created_at=100.0, ttl_seconds=500.0))
        bb.publish(_make_entry("a_id", created_at=100.0, ttl_seconds=500.0))
        bb.publish(_make_entry("z_newer", created_at=150.0, ttl_seconds=500.0))

        ordered = [e.artifact_id for e in bb.query_ranked(now=200.0, k=3)]
        assert ordered == ["z_newer", "a_id", "b_id"]

    def test_per_consumer_delivery_independence_and_consumed_ack(self) -> None:
        bb = StigmergicBlackboard()
        bb.publish(_make_entry("art_1", created_at=10.0, ttl_seconds=500.0))
        bb.publish(_make_entry("art_2", created_at=20.0, ttl_seconds=500.0))

        rec_a = bb.deliver("art_1", "consumer_a", now=30.0)
        assert isinstance(rec_a, DeliveryRecord)
        assert rec_a.artifact_id == "art_1"
        assert rec_a.consumer_id == "consumer_a"
        assert rec_a.consumed_at is None  # delivered != consumed

        # Consumer A still sees art_1 when include_delivered_unconsumed=True
        pending_a_all = [e.artifact_id for e in bb.pending_for_consumer("consumer_a", now=30.0, include_delivered_unconsumed=True)]
        assert set(pending_a_all) == {"art_1", "art_2"}

        # Consumer B is completely unaffected by delivery to A
        pending_b = [e.artifact_id for e in bb.pending_for_consumer("consumer_b", now=30.0, include_delivered_unconsumed=False)]
        assert set(pending_b) == {"art_1", "art_2"}

        # Acknowledge consumption for consumer A only
        ack_a = bb.acknowledge_consumed("art_1", "consumer_a", now=35.0)
        assert ack_a.consumed_at == pytest.approx(35.0)

        pending_a_after = [e.artifact_id for e in bb.pending_for_consumer("consumer_a", now=35.0)]
        assert pending_a_after == ["art_2"]

        ranked_a_excl = [e.artifact_id for e in bb.query_ranked(now=35.0, consumer_id="consumer_a", exclude_consumed=True)]
        assert ranked_a_excl == ["art_2"]

        pending_b_after = [e.artifact_id for e in bb.pending_for_consumer("consumer_b", now=35.0)]
        assert set(pending_b_after) == {"art_1", "art_2"}

    def test_acknowledge_without_delivery_rejected(self) -> None:
        bb = StigmergicBlackboard()
        bb.publish(_make_entry("art_undelivered", created_at=10.0, ttl_seconds=500.0))

        with pytest.raises(ValueError, match="undelivered"):
            bb.acknowledge_consumed("art_undelivered", "consumer_x", now=15.0)

        # Pending queue must remain intact and no delivery record manufactured
        pending = [e.artifact_id for e in bb.pending_for_consumer("consumer_x", now=15.0)]
        assert pending == ["art_undelivered"]

    def test_render_injection_strictly_under_800_chars(self) -> None:
        bb = StigmergicBlackboard(max_injection_chars=799)
        for i in range(15):
            bb.publish(
                _make_entry(
                    f"bulk_{i:02d}",
                    salience=0.9 - i * 0.02,
                    created_at=100.0 + i,
                    ttl_seconds=500.0,
                    summary="X" * 180,
                )
            )

        rendered = bb.render_injection(now=120.0, k=15)
        assert len(rendered) <= 799
        assert len(rendered) < 800

        rendered_small = bb.render_injection(now=120.0, max_chars=250, k=15)
        assert len(rendered_small) <= 250

        with pytest.raises(ValueError):
            bb.render_injection(now=120.0, max_chars=800)

        # Oversized single summary is cleanly truncated or skipped within budget
        bb_single = StigmergicBlackboard(max_injection_chars=200)
        bb_single.publish(
            _make_entry("huge_1", salience=1.0, created_at=10.0, ttl_seconds=500.0, summary="Y" * 2000)
        )
        single_out = bb_single.render_injection(now=20.0, max_chars=200, k=5)
        assert len(single_out) <= 200

    def test_atomic_save_and_load_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "blackboard.json"
        bb = StigmergicBlackboard(path=path, max_injection_chars=600)
        bb.publish(_make_entry("s1", kind="verdict", salience=0.8, created_at=10.0, ttl_seconds=300.0, summary="Check A"))
        bb.publish(_make_entry("s2", kind="peer_signal", salience=0.6, created_at=20.0, ttl_seconds=300.0, summary="Check B"))
        bb.deliver("s1", "worker_1", now=25.0)
        bb.acknowledge_consumed("s1", "worker_1", now=30.0)
        bb.save()

        loaded = StigmergicBlackboard.load(path)
        assert loaded.max_injection_chars == 600
        pending_w1 = [e.artifact_id for e in loaded.pending_for_consumer("worker_1", now=35.0)]
        assert pending_w1 == ["s2"]
        pending_w2 = [e.artifact_id for e in loaded.pending_for_consumer("worker_2", now=35.0)]
        assert set(pending_w2) == {"s1", "s2"}
        ranked = [e.artifact_id for e in loaded.query_ranked(now=35.0, k=2)]
        assert ranked == ["s1", "s2"]


# ---------------------------------------------------------------------------
# EXP-G1-2: CausalGraveyard
# ---------------------------------------------------------------------------


class TestCausalGraveyard:
    def test_scar_validation_and_cycle_rejection(self) -> None:
        gy = CausalGraveyard()

        with pytest.raises(ValueError):
            gy.record_scar(CausalScar(scar_id="bad_status", signature="sig", summary="s", valid_at=0.0, status="bogus"))

        with pytest.raises(ValueError):
            gy.record_scar(CausalScar(scar_id="bad_eval", signature="sig", summary="s", valid_at=0.0, e_value=0.0))

        with pytest.raises(ValueError):
            gy.record_scar(
                CausalScar(scar_id="bad_time", signature="sig", summary="s", valid_at=100.0, invalid_at=50.0)
            )

        # Self cycle
        with pytest.raises(ValueError):
            gy.record_scar(
                CausalScar(scar_id="self_loop", signature="sig", summary="s", valid_at=0.0, parent_scar_id="self_loop")
            )

        # Indirect parent cycle: root -> child -> (overwrite root with parent=child)
        gy.record_scar(CausalScar(scar_id="n1", signature="sig1", summary="root", valid_at=0.0))
        gy.record_scar(CausalScar(scar_id="n2", signature="sig2", summary="child", valid_at=1.0, parent_scar_id="n1"))
        with pytest.raises(ValueError):
            gy.record_scar(CausalScar(scar_id="n1", signature="sig1", summary="cycle", valid_at=0.0, parent_scar_id="n2"))

    def test_bitemporal_point_in_time_queries(self) -> None:
        gy = CausalGraveyard()
        gy.record_scar(CausalScar(scar_id="sc_1", signature="timeout", summary="old timeout", valid_at=100.0))
        gy.record_scar(CausalScar(scar_id="sc_2", signature="oom", summary="active oom", valid_at=120.0))
        gy.invalidate_scar("sc_1", invalid_at=200.0)

        at_150 = {s.scar_id for s in gy.query_active(at_time=150.0)}
        assert at_150 == {"sc_1", "sc_2"}

        at_200 = {s.scar_id for s in gy.query_active(at_time=200.0)}
        assert at_200 == {"sc_2"}

        current = {s.scar_id for s in gy.query_active(at_time=None)}
        assert current == {"sc_2"}

        # Before valid_at
        at_50 = {s.scar_id for s in gy.query_active(at_time=50.0)}
        assert at_50 == set()

    def test_query_active_default_time_excludes_expired_and_future_scars(self, monkeypatch: pytest.MonkeyPatch) -> None:
        gy = CausalGraveyard()
        gy.record_scar(CausalScar(scar_id="expired", signature="s1", summary="expired", valid_at=10.0, invalid_at=50.0))
        gy.record_scar(CausalScar(scar_id="live", signature="s2", summary="live", valid_at=100.0, invalid_at=200.0))
        gy.record_scar(CausalScar(scar_id="future", signature="s3", summary="future", valid_at=300.0))

        monkeypatch.setattr("fractalpus.blackboard_g1.time.time", lambda: 150.0)
        assert {s.scar_id for s in gy.query_active()} == {"live"}

    def test_causal_ancestry_and_descendants(self) -> None:
        gy = CausalGraveyard()
        gy.record_scar(CausalScar(scar_id="root", signature="r", summary="root", valid_at=1.0))
        gy.record_scar(CausalScar(scar_id="mid", signature="m", summary="mid", valid_at=2.0, parent_scar_id="root"))
        gy.record_scar(CausalScar(scar_id="leaf", signature="l", summary="leaf", valid_at=3.0, parent_scar_id="mid"))
        gy.record_scar(CausalScar(scar_id="side", signature="s", summary="side", valid_at=4.0, caused_by=("mid",)))

        ancestry = [s.scar_id for s in gy.causal_ancestry("leaf")]
        assert ancestry == ["mid", "root"]

        desc_root = {s.scar_id for s in gy.causal_descendants("root")}
        assert desc_root == {"mid", "leaf", "side"}

        desc_mid = {s.scar_id for s in gy.causal_descendants("mid")}
        assert desc_mid == {"leaf", "side"}

    def test_e_value_auto_quarantine_and_floor(self) -> None:
        gy = CausalGraveyard(quarantine_threshold=20.0)
        gy.record_scar(CausalScar(scar_id="noisy", signature="fp", summary="noisy guard", valid_at=1.0))
        gy.record_scar(CausalScar(scar_id="solid", signature="tp", summary="real guard", valid_at=1.0))

        # Validation of lr_fp and lr_tp
        with pytest.raises(ValueError):
            gy.update_guard_e_value("noisy", false_positive=True, lr_fp=0.0)
        with pytest.raises(ValueError):
            gy.update_guard_e_value("solid", false_positive=False, lr_tp=-1.0)

        # 1.0 * 2.5^4 = 39.0625 >= 20.0 -> auto-quarantined
        for _ in range(4):
            sc_noisy = gy.update_guard_e_value("noisy", false_positive=True, lr_fp=2.5)
        assert sc_noisy.status == "quarantined"
        assert sc_noisy.false_alarm_count == 4
        assert sc_noisy.e_value >= 20.0

        # Excluded by default, visible with include_quarantined=True
        active_ids = {s.scar_id for s in gy.query_active()}
        assert "noisy" not in active_ids
        assert "solid" in active_ids

        all_ids = {s.scar_id for s in gy.query_active(include_quarantined=True)}
        assert "noisy" in all_ids

        # Repeated true prevents stay active with unfloored sequential e-value
        for _ in range(10):
            sc_solid = gy.update_guard_e_value("solid", false_positive=False, lr_tp=0.5)
        assert sc_solid.status == "active"
        assert sc_solid.true_prevent_count == 10
        assert sc_solid.e_value == pytest.approx(0.5 ** 10)

    def test_e_value_unfloored_preserves_anytime_valid_guarantee(self) -> None:
        gy = CausalGraveyard(quarantine_threshold=20.0)
        gy.record_scar(CausalScar(scar_id="guarded", signature="tp_fp", summary="guard", valid_at=1.0))

        # 5 true prevents (0.5^5 = 0.03125) then 7 false positives (2.5^7 = 610.3515625)
        for _ in range(5):
            gy.update_guard_e_value("guarded", false_positive=False, lr_tp=0.5)
        for _ in range(7):
            sc = gy.update_guard_e_value("guarded", false_positive=True, lr_fp=2.5)

        assert sc.e_value == pytest.approx((0.5 ** 5) * (2.5 ** 7))
        assert sc.e_value < 20.0
        assert sc.status == "active"

    def test_graveyard_atomic_save_and_load_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "graveyard.json"
        gy = CausalGraveyard(path=path, quarantine_threshold=15.0)
        gy.record_scar(CausalScar(scar_id="r0", signature="sig0", summary="root", valid_at=10.0, scope_tags=("io",)))
        gy.record_scar(
            CausalScar(
                scar_id="c1",
                signature="sig1",
                summary="child",
                valid_at=20.0,
                parent_scar_id="r0",
                caused_by=("r0",),
                scope_tags=("io",),
            )
        )
        gy.update_guard_e_value("c1", false_positive=False)
        gy.save()

        loaded = CausalGraveyard.load(path)
        assert loaded.quarantine_threshold == pytest.approx(15.0)
        anc = [s.scar_id for s in loaded.causal_ancestry("c1")]
        assert anc == ["r0"]
        active = {s.scar_id: s for s in loaded.query_active(at_time=25.0, scope_tags=("io",))}
        assert set(active.keys()) == {"r0", "c1"}
        assert active["c1"].true_prevent_count == 1
        assert active["c1"].e_value == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# EXP-G1-3: PlanCrossoverEngine
# ---------------------------------------------------------------------------


class TestPlanCrossoverEngine:
    def test_diversify_plans_removes_near_duplicates_and_is_order_invariant(self) -> None:
        engine = PlanCrossoverEngine()
        b1 = PlanBranch(
            branch_id="b_alpha",
            plan_summary="use binary search over sorted array to find target index",
            mechanisms=("binary_search",),
            candidate_fn=lambda x: x,
        )
        b2 = PlanBranch(
            branch_id="b_beta",
            plan_summary="use binary search over sorted array to locate target index",
            mechanisms=("binary_search_dup",),
            candidate_fn=lambda x: x,
        )
        b3 = PlanBranch(
            branch_id="b_gamma",
            plan_summary="build hash map frequency table and aggregate unique buckets",
            mechanisms=("hash_table",),
            candidate_fn=lambda x: x,
        )

        out_fwd = [b.branch_id for b in engine.diversify_plans([b1, b2, b3], min_jaccard_distance=0.25)]
        out_rev = [b.branch_id for b in engine.diversify_plans([b3, b2, b1], min_jaccard_distance=0.25)]
        assert out_fwd == out_rev
        assert len(out_fwd) == 2
        assert "b_gamma" in out_fwd

    def test_find_distinguishing_inputs_catches_exceptions_and_sorts(self) -> None:
        engine = PlanCrossoverEngine()

        def safe_div(pair: tuple[int, int]) -> float:
            a, b = pair
            return 0.0 if b == 0 else a / b

        def raw_div(pair: tuple[int, int]) -> float:
            a, b = pair
            return a / b

        branches = [
            PlanBranch("b_safe", "guard zero divisor", ("zero_guard",), safe_div),
            PlanBranch("b_raw", "direct division", ("direct_div",), raw_div),
        ]
        probes = [
            DistinguishingInput("p_zero", (10, 0), lambda r: r == 0.0, "division by zero"),
            DistinguishingInput("p_common", (10, 2), lambda r: r == 5.0, "normal division"),
            DistinguishingInput("p_alt_zero", (0, 0), lambda r: r == 0.0, "zero over zero"),
        ]

        dist = engine.find_distinguishing_inputs(branches, probes)
        assert [p.input_id for p in dist] == ["p_alt_zero", "p_zero"]

    def test_seeded_bug_benchmark_beats_majority_voting_and_is_permutation_invariant(self) -> None:
        engine = PlanCrossoverEngine()

        # Two correlated buggy branches share the same off-by-one/empty-list defect.
        def buggy_a(xs: list[int]) -> int:
            return xs[0]  # crashes on empty list

        def buggy_b(xs: list[int]) -> int:
            return xs[0]  # identical bug -> majority voting picks the buggy answer!

        def correct_fn(xs: list[int]) -> int:
            return sum(xs) if xs else 0

        def correct_alt_fn(xs: list[int]) -> int:
            total = 0
            for val in xs:
                total += val
            return total

        branches = [
            PlanBranch("b_bug_1", "take first element directly", ("fast_head",), buggy_a, confidence=0.9),
            PlanBranch("b_bug_2", "index head element immediately", ("fast_head_v2",), buggy_b, confidence=0.85),
            PlanBranch(
                "b_correct",
                "aggregate all items safely with empty guard",
                ("empty_guard", "full_sum"),
                correct_fn,
                confidence=0.6,
            ),
            PlanBranch(
                "b_correct_2",
                "iterate accumulator safely returning zero on empty",
                ("empty_guard", "iterative_accum"),
                correct_alt_fn,
                confidence=0.55,
            ),
        ]

        probes = [
            DistinguishingInput("i_single", [7], lambda r: r == 7, "single element agrees across all"),
            DistinguishingInput("i_empty", [], lambda r: r == 0, "empty list separates buggy from correct"),
            DistinguishingInput("i_multi", [2, 3, 5], lambda r: r == 10, "multi element separates buggy from correct"),
        ]

        # Test ALL 4! = 24 permutations for strict order-invariance
        baseline: CrossoverResult | None = None
        for perm in itertools.permutations(branches):
            res = engine.evaluate_and_crossover(perm, probes, max_colmad_rounds=1)
            assert res.colmad_rounds_executed == 1
            assert res.evidence_saturated is True
            assert res.selected_branch_id in {"b_correct", "b_correct_2"}
            assert set(res.distinguishing_witnesses) == {"i_empty", "i_multi"}
            assert res.branch_scores["b_correct"] == 3
            assert res.branch_scores["b_bug_1"] == 1
            assert res.branch_scores["b_bug_2"] == 1

            # Synthesized mechanisms deduplicated across top passing branches
            assert len(res.synthesized_mechanisms) == len(set(res.synthesized_mechanisms))
            assert "empty_guard" in res.synthesized_mechanisms
            assert "full_sum" in res.synthesized_mechanisms
            assert "iterative_accum" in res.synthesized_mechanisms

            if baseline is None:
                baseline = res
            else:
                assert res.selected_branch_id == baseline.selected_branch_id
                assert res.order_invariant_digest == baseline.order_invariant_digest
                assert res.synthesized_mechanisms == baseline.synthesized_mechanisms
                assert res.distinguishing_witnesses == baseline.distinguishing_witnesses

    def test_rejects_multi_round_colmad(self) -> None:
        engine = PlanCrossoverEngine()
        branch = PlanBranch("b1", "simple identity", ("id",), lambda x: x)
        probe = DistinguishingInput("p1", 1, lambda r: r == 1)

        for bad_rounds in (0, 2, 5):
            with pytest.raises(ValueError):
                engine.evaluate_and_crossover([branch], [probe], max_colmad_rounds=bad_rounds)

    def test_rejects_duplicate_branch_and_probe_ids(self) -> None:
        engine = PlanCrossoverEngine()
        a_fail = PlanBranch("a", "fail", ("m1",), lambda _x: 0)
        a_pass = PlanBranch("a", "pass", ("m2",), lambda _x: 1)
        b_pass = PlanBranch("b", "pass", ("m3",), lambda _x: 1)
        probe = DistinguishingInput("p1", 1, lambda r: r == 1)

        with pytest.raises(ValueError, match="Duplicate branch_id"):
            engine.evaluate_and_crossover([a_fail, a_pass, b_pass], [probe])

        with pytest.raises(ValueError, match="Duplicate input_id"):
            engine.evaluate_and_crossover([a_pass, b_pass], [probe, probe])

    def test_rejects_empty_probe_inputs(self) -> None:
        engine = PlanCrossoverEngine()
        branch = PlanBranch("b1", "simple identity", ("id",), lambda x: x)

        with pytest.raises(ValueError, match="probe_inputs must not be empty"):
            engine.evaluate_and_crossover([branch], [])


# ---------------------------------------------------------------------------
# EXP-G1-4: PeerReputationLedger
# ---------------------------------------------------------------------------


class TestPeerReputationLedger:
    def test_execution_receipt_validation(self) -> None:
        valid = _make_receipt(exit_code=1, failing_test="test_a", output_text="boom")
        assert valid.is_valid_counterexample() is True

        passing = _make_receipt(exit_code=0, failing_test="test_a", output_text="ok")
        assert passing.is_valid_counterexample() is False

        empty_test = _make_receipt(exit_code=1, failing_test="   ", output_text="boom")
        assert empty_test.is_valid_counterexample() is False

        tampered = _make_receipt(
            exit_code=1,
            failing_test="test_a",
            output_text="boom",
            output_sha256="0" * 64,
        )
        assert tampered.is_valid_counterexample() is False

    def test_submit_audit_validation_and_per_reviewer_pr_cap(self) -> None:
        ledger = PeerReputationLedger(max_audits_per_pr=1)
        receipt = _make_receipt()

        rec = ledger.submit_audit(
            audit_id="aud_1",
            reviewer_id="rev_a",
            pr_id="pr_101",
            predicted_defect_prob=0.9,
            claimed_defect=True,
            receipt=receipt,
        )
        assert isinstance(rec, PeerAuditRecord)

        # Duplicate audit_id rejected
        with pytest.raises(ValueError):
            ledger.submit_audit(
                audit_id="aud_1",
                reviewer_id="rev_b",
                pr_id="pr_102",
                predicted_defect_prob=0.1,
                claimed_defect=False,
            )

        # Out-of-range probability rejected
        for bad_prob in (-0.1, 1.1):
            with pytest.raises(ValueError):
                ledger.submit_audit(
                    audit_id=f"aud_bad_{bad_prob}",
                    reviewer_id="rev_c",
                    pr_id="pr_103",
                    predicted_defect_prob=bad_prob,
                    claimed_defect=False,
                )

        # Same reviewer exceeding max_audits_per_pr on same PR rejected
        with pytest.raises(ValueError):
            ledger.submit_audit(
                audit_id="aud_dup_pr",
                reviewer_id="rev_a",
                pr_id="pr_101",
                predicted_defect_prob=0.8,
                claimed_defect=True,
                receipt=receipt,
            )

        # Different reviewer on same PR IS allowed
        rec_b = ledger.submit_audit(
            audit_id="aud_2",
            reviewer_id="rev_b",
            pr_id="pr_101",
            predicted_defect_prob=0.85,
            claimed_defect=True,
            receipt=receipt,
        )
        assert rec_b.reviewer_id == "rev_b"

    def test_bounty_gating_and_slot_decay_deduplication(self) -> None:
        ledger = PeerReputationLedger(base_bounty=10.0, slot_decay=0.5, bounty_floor=0.5)
        valid_receipt = _make_receipt(exit_code=1, failing_test="test_x", output_text="fail_x")
        passing_receipt = _make_receipt(exit_code=0, failing_test="test_x", output_text="pass_x")
        tampered_receipt = _make_receipt(
            exit_code=1, failing_test="test_x", output_text="fail_x", output_sha256="f" * 64
        )

        # Missing / passing / tampered receipts receive 0.0 bounty
        no_rec = ledger.submit_audit(
            audit_id="b_none", reviewer_id="r0", pr_id="pr_1", predicted_defect_prob=0.9, claimed_defect=True
        )
        pass_rec = ledger.submit_audit(
            audit_id="b_pass",
            reviewer_id="r1",
            pr_id="pr_1",
            predicted_defect_prob=0.9,
            claimed_defect=True,
            receipt=passing_receipt,
        )
        tamp_rec = ledger.submit_audit(
            audit_id="b_tamp",
            reviewer_id="r2",
            pr_id="pr_1",
            predicted_defect_prob=0.9,
            claimed_defect=True,
            receipt=tampered_receipt,
        )
        not_claimed = ledger.submit_audit(
            audit_id="b_noclaim",
            reviewer_id="r3",
            pr_id="pr_1",
            predicted_defect_prob=0.1,
            claimed_defect=False,
            receipt=valid_receipt,
        )
        assert no_rec.bounty_awarded == pytest.approx(0.0)
        assert pass_rec.bounty_awarded == pytest.approx(0.0)
        assert tamp_rec.bounty_awarded == pytest.approx(0.0)
        assert not_claimed.bounty_awarded == pytest.approx(0.0)

        # Identical fingerprint claims decay: 10.0, 5.0, 2.5, 1.25, 0.625, 0.5 (floor)
        expected = [10.0, 5.0, 2.5, 1.25, 0.625, 0.5, 0.5]
        for idx, exp_bounty in enumerate(expected):
            claim = ledger.submit_audit(
                audit_id=f"dup_{idx}",
                reviewer_id=f"hunter_{idx}",
                pr_id="pr_2",
                predicted_defect_prob=0.95,
                claimed_defect=True,
                receipt=valid_receipt,
            )
            assert claim.bounty_awarded == pytest.approx(exp_bounty)

    def test_resolve_outcome_slashes_rubber_stamper_and_nitpicker(self) -> None:
        ledger = PeerReputationLedger(initial_reputation=1.0, base_bounty=10.0)
        receipt = _make_receipt(exit_code=1, failing_test="test_p0", output_text="crash")

        # 1. Rubber-stamper: misses a real P0 defect
        ledger.submit_audit(
            audit_id="rs_1",
            reviewer_id="rubber_stamper",
            pr_id="pr_p0",
            predicted_defect_prob=0.05,
            claimed_defect=False,
        )
        res_rs = ledger.resolve_outcome("rs_1", actual_defect=True)
        assert res_rs.brier_score == pytest.approx((0.05 - 1.0) ** 2)
        assert ledger.reputation("rubber_stamper") == pytest.approx(1.0 * 0.55)

        # 2. Nitpicker: false positive with receipt -> slashed & bounty revoked
        np_sub = ledger.submit_audit(
            audit_id="np_1",
            reviewer_id="nitpicker",
            pr_id="pr_clean",
            predicted_defect_prob=0.95,
            claimed_defect=True,
            receipt=receipt,
        )
        assert np_sub.bounty_awarded == pytest.approx(10.0)
        res_np = ledger.resolve_outcome("np_1", actual_defect=False)
        assert res_np.bounty_awarded == pytest.approx(0.0)
        assert res_np.brier_score == pytest.approx((0.95 - 0.0) ** 2)
        assert ledger.reputation("nitpicker") == pytest.approx(1.0 * 0.65)

        # 3. Calibrated receipt-backed reviewer: catches real P0 defect
        ledger.submit_audit(
            audit_id="cal_1",
            reviewer_id="calibrated",
            pr_id="pr_p0",
            predicted_defect_prob=0.95,
            claimed_defect=True,
            receipt=receipt,
        )
        res_cal = ledger.resolve_outcome("cal_1", actual_defect=True)
        assert res_cal.brier_score == pytest.approx((0.95 - 1.0) ** 2)
        assert res_cal.bounty_awarded == pytest.approx(10.0)

        # Calibrated reviewer strictly dominates both adversaries
        for adv in ("rubber_stamper", "nitpicker"):
            assert ledger.reputation("calibrated") > ledger.reputation(adv)
            assert (ledger.mean_brier_score("calibrated") or 1.0) < (ledger.mean_brier_score(adv) or 0.0)
            assert ledger.effective_vote_weight("calibrated") > ledger.effective_vote_weight(adv)

    def test_ledger_atomic_save_and_load_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "ledger.json"
        ledger = PeerReputationLedger(path=path, initial_reputation=1.0, base_bounty=10.0)
        receipt = _make_receipt(exit_code=1, failing_test="test_io", output_text="io error")
        ledger.submit_audit(
            audit_id="aud_s1",
            reviewer_id="rev_ok",
            pr_id="pr_10",
            predicted_defect_prob=0.9,
            claimed_defect=True,
            receipt=receipt,
        )
        ledger.resolve_outcome("aud_s1", actual_defect=True)
        ledger.save()

        loaded = PeerReputationLedger.load(path)
        assert loaded.reputation("rev_ok") == pytest.approx(ledger.reputation("rev_ok"))
        assert loaded.mean_brier_score("rev_ok") == pytest.approx(ledger.mean_brier_score("rev_ok"))
        assert loaded.effective_vote_weight("rev_ok") == pytest.approx(ledger.effective_vote_weight("rev_ok"))

    def test_rejects_max_audits_per_pr_not_equal_to_one(self, tmp_path: Path) -> None:
        for bad_cap in (0, -1, 2, 5, True):
            with pytest.raises(ValueError, match="max_audits_per_pr must be strictly 1"):
                PeerReputationLedger(max_audits_per_pr=bad_cap)  # type: ignore[arg-type]

        tampered = tmp_path / "tampered_ledger.json"
        ledger = PeerReputationLedger(path=tampered)
        ledger.save()
        import json

        data = json.loads(tampered.read_text(encoding="utf-8"))
        data["max_audits_per_pr"] = 2
        tampered.write_text(json.dumps(data), encoding="utf-8")

        with pytest.raises(ValueError, match="max_audits_per_pr must be strictly 1"):
            PeerReputationLedger.load(tampered)
