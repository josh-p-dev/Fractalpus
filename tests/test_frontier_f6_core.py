"""Behavioral test suite for fractalpus.frontier.egraph_dag_optimizer (F6 core)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.frontier.egraph_dag_optimizer import (
    ORGAN_ID,
    Cache,
    CostVector,
    DagNode,
    DifferentialReport,
    EGraph,
    ENode,
    EffectOp,
    ExecutionTrace,
    ExtractionResult,
    Fallback,
    Gate,
    OptimizationResult,
    Par,
    PureOp,
    Seq,
    Speculate,
    StatewalkDPExtractor,
    UnionFind,
    build_benchmark_dag,
    canonical_dag_hash,
    dag_effect_signature,
    dag_from_dict,
    dag_metrics,
    dag_reads_writes,
    dag_to_dict,
    default_rewrite_rules,
    evaluate_dag,
    is_pure_dag,
    optimize_dag,
    run_self_verification,
    saturate_dag,
    verify_differential_equivalence,
)


def _rule_by_name(name: str):
    rules = {rule.name: rule for rule in default_rewrite_rules()}
    assert name in rules, f"Missing rewrite rule {name!r}; got {sorted(rules)}"
    return rules[name]


def _eclass_op_kinds(eg: EGraph, eid: int) -> set[str]:
    canon = eg.find(eid)
    return {node.kind for node in eg.eclasses[canon].nodes}


# ---------------------------------------------------------------------------
# 1. IR round-trip serialization, hashing, CostVector, metrics, effect/RW info
# ---------------------------------------------------------------------------


class TestDagIRAndHelpers:
    def test_round_trip_all_node_kinds_and_json_contract(self) -> None:
        pure_a = PureOp(
            name="parse",
            cost_usd=0.01,
            latency_ms=5.0,
            reads=("raw",),
            writes=("parsed",),
            op_id="p1",
        )
        pure_b = PureOp(
            name="score",
            cost_usd=0.02,
            latency_ms=8.0,
            reads=("parsed",),
            writes=("scored",),
            op_id="p2",
        )
        eff = EffectOp(
            name="commit_tx",
            effect_tag="commit",
            cost_usd=0.05,
            latency_ms=12.0,
            commutes_with=("audit_read",),
            op_id="e1",
        )
        dag: DagNode = Fallback(
            primary=Seq(
                left=Gate(
                    guard="enabled",
                    body=Cache(
                        body=Speculate(
                            primary=Par(pure_a, pure_b),
                            speculative=PureOp(
                                name="prefetch",
                                cost_usd=0.005,
                                latency_ms=2.0,
                                reads=("raw",),
                                writes=("hint",),
                            ),
                            guard="spec_ok",
                        ),
                        cache_key="ck1",
                        hit_cost_usd=0.001,
                        hit_latency_ms=0.2,
                    ),
                    gate_cost_usd=0.002,
                    gate_latency_ms=0.5,
                ),
                right=eff,
            ),
            fallback=PureOp(name="safe_default", cost_usd=0.001, latency_ms=1.0),
            primary_guaranteed=False,
        )

        payload = dag_to_dict(dag)
        assert payload["kind"] == "Fallback"
        assert payload["primary"]["kind"] == "Seq"
        assert payload["primary"]["left"]["kind"] == "Gate"
        assert payload["primary"]["left"]["body"]["kind"] == "Cache"
        assert payload["primary"]["left"]["body"]["body"]["kind"] == "Speculate"
        assert payload["primary"]["left"]["body"]["body"]["primary"]["kind"] == "Par"
        assert payload["primary"]["left"]["body"]["body"]["primary"]["left"]["kind"] == "PureOp"
        assert payload["primary"]["right"]["kind"] == "EffectOp"

        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        rebuilt = dag_from_dict(json.loads(encoded))
        assert rebuilt == dag
        assert dag_to_dict(rebuilt) == payload

    def test_canonical_dag_hash_matches_sha256_and_is_deterministic(self) -> None:
        d1 = Seq(
            PureOp("a", cost_usd=0.1, latency_ms=3.0),
            PureOp("b", cost_usd=0.2, latency_ms=4.0),
        )
        d2 = Seq(
            PureOp("a", cost_usd=0.1, latency_ms=3.0),
            PureOp("b", cost_usd=0.2, latency_ms=4.0),
        )
        d3 = Seq(
            PureOp("b", cost_usd=0.2, latency_ms=4.0),
            PureOp("a", cost_usd=0.1, latency_ms=3.0),
        )

        expected = hashlib.sha256(
            json.dumps(dag_to_dict(d1), sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        h1 = canonical_dag_hash(d1)
        assert h1 == expected
        assert len(h1) == 64
        assert canonical_dag_hash(d2) == h1
        assert canonical_dag_hash(d3) != h1

    def test_cost_vector_dominance_scalar_and_to_dict(self) -> None:
        best = CostVector(cost_usd=1.0, latency_ms=10.0)
        same_cost_slower = CostVector(cost_usd=1.0, latency_ms=12.0)
        cheaper_equal_lat = CostVector(cost_usd=0.8, latency_ms=10.0)
        worst = CostVector(cost_usd=2.0, latency_ms=20.0)
        tradeoff = CostVector(cost_usd=0.5, latency_ms=50.0)

        assert best.dominates(worst)
        assert best.dominates(same_cost_slower)
        assert cheaper_equal_lat.dominates(best)
        assert not best.dominates(best)
        assert not best.dominates(tradeoff)
        assert not tradeoff.dominates(best)
        assert best.scalar(cost_weight=2.0, latency_weight=0.1) == pytest.approx(3.0)
        assert best.to_dict() == {"cost_usd": 1.0, "latency_ms": 10.0}

    def test_dag_metrics_all_node_kinds(self) -> None:
        a = PureOp("a", cost_usd=1.0, latency_ms=10.0)
        b = PureOp("b", cost_usd=2.0, latency_ms=25.0)
        e = EffectOp("e", effect_tag="write", cost_usd=0.5, latency_ms=5.0)

        assert dag_metrics(a) == CostVector(1.0, 10.0)
        assert dag_metrics(e) == CostVector(0.5, 5.0)
        assert dag_metrics(Seq(a, b)) == CostVector(3.0, 35.0)
        assert dag_metrics(Par(a, b)) == CostVector(3.0, 25.0)
        assert dag_metrics(Gate("g", a, gate_cost_usd=0.1, gate_latency_ms=0.5)) == CostVector(
            1.1, 10.5
        )
        assert dag_metrics(Cache(a, cache_key="k", hit_cost_usd=0.05, hit_latency_ms=0.1)) == CostVector(
            1.05, 10.1
        )
        assert dag_metrics(Speculate(a, b, guard="g")) == CostVector(3.0, 25.0)

        fb_guaranteed = dag_metrics(Fallback(a, b, primary_guaranteed=True))
        assert fb_guaranteed.cost_usd == pytest.approx(1.0001)
        assert fb_guaranteed.latency_ms == pytest.approx(10.1)

        fb_live = dag_metrics(Fallback(a, b, primary_guaranteed=False))
        assert fb_live.cost_usd == pytest.approx(1.0 + 0.25 * 2.0 + 0.001)
        assert fb_live.latency_ms == pytest.approx(10.0 + 0.25 * 25.0 + 0.1)

    def test_dag_effect_signature_and_is_pure(self) -> None:
        p = PureOp("p")
        ea = EffectOp("ea", "write_a")
        eb = EffectOp("eb", "write_b")

        assert dag_effect_signature(p) == ()
        assert is_pure_dag(p) is True
        assert dag_effect_signature(ea) == ("write_a",)
        assert is_pure_dag(ea) is False

        assert dag_effect_signature(Seq(ea, eb)) == ("write_a", "write_b")
        assert dag_effect_signature(Seq(eb, ea)) == ("write_b", "write_a")
        assert dag_effect_signature(Par(p, ea)) == ("write_a",)
        assert dag_effect_signature(Par(ea, p)) == ("write_a",)
        assert dag_effect_signature(Par(eb, ea)) == ("write_a", "write_b")
        assert dag_effect_signature(Gate("g", ea)) == ("write_a",)
        assert dag_effect_signature(Cache(ea, "k")) == ("write_a",)
        assert dag_effect_signature(Speculate(ea, eb, "g")) == ("write_a", "write_b")

        assert dag_effect_signature(Fallback(ea, eb, primary_guaranteed=True)) == ("write_a",)
        assert dag_effect_signature(Fallback(ea, ea, primary_guaranteed=False)) == ("write_a",)
        assert dag_effect_signature(Fallback(ea, eb, primary_guaranteed=False)) == (
            "write_a",
            "fallback:write_b",
        )
        assert dag_effect_signature(Fallback(ea, p, primary_guaranteed=False)) == ("write_a",)

    def test_dag_reads_writes_defaults_and_combinators(self) -> None:
        p_default = PureOp("alpha")
        r, w = dag_reads_writes(p_default)
        assert r == frozenset({"x"})
        assert w == frozenset({"out_alpha"})

        p_explicit = PureOp("beta", reads=("in1",), writes=("out1",))
        assert dag_reads_writes(p_explicit) == (frozenset({"in1"}), frozenset({"out1"}))

        e = EffectOp("commit", "tx_commit")
        assert dag_reads_writes(e) == (frozenset(), frozenset({"effect_state_tx_commit"}))

        gr, gw = dag_reads_writes(Gate("flag", p_explicit))
        assert gr == frozenset({"in1", "guard_flag"})
        assert gw == frozenset({"out1"})

        assert dag_reads_writes(Cache(p_explicit, "k")) == (frozenset({"in1"}), frozenset({"out1"}))

        fbr_g, fbw_g = dag_reads_writes(Fallback(p_explicit, p_default, primary_guaranteed=True))
        assert fbr_g == frozenset({"in1"})
        assert fbw_g == frozenset({"out1"})

        fbr_l, fbw_l = dag_reads_writes(Fallback(p_explicit, p_default, primary_guaranteed=False))
        assert fbr_l == frozenset({"in1", "x", "force_fallback"})
        assert fbw_l == frozenset({"out1", "out_alpha"})


# ---------------------------------------------------------------------------
# 2. UnionFind, EGraph hashconsing, congruence closure, effect rejection
# ---------------------------------------------------------------------------


class TestUnionFindAndEGraphCore:
    def test_union_find_lowest_id_canonicalization_and_determinism(self) -> None:
        uf1 = UnionFind()
        ids1 = [uf1.make_set() for _ in range(5)]
        assert uf1.union(ids1[4], ids1[1]) == ids1[1]
        assert uf1.union(ids1[1], ids1[3]) == ids1[1]
        assert uf1.union(ids1[2], ids1[0]) == ids1[0]
        assert uf1.union(ids1[3], ids1[2]) == ids1[0]
        for idx in ids1:
            assert uf1.find(idx) == ids1[0]

        uf2 = UnionFind()
        ids2 = [uf2.make_set() for _ in range(5)]
        uf2.union(ids2[0], ids2[2])
        uf2.union(ids2[3], ids2[1])
        uf2.union(ids2[4], ids2[1])
        uf2.union(ids2[2], ids2[4])
        for i in range(5):
            assert uf2.find(ids2[i]) == ids2[0]

    def test_egraph_hashconsing_and_congruence_closure_rebuild(self) -> None:
        eg = EGraph()
        a_dag = PureOp("a", reads=("x",), writes=("y",))
        b_dag = PureOp("b", reads=("x",), writes=("y",))
        c_dag = PureOp("c", reads=("y",), writes=("z",))

        id_a1 = eg.add_dag(a_dag)
        id_a2 = eg.add_dag(a_dag)
        assert id_a1 == id_a2

        id_b = eg.add_dag(b_dag)
        id_c = eg.add_dag(c_dag)

        seq_ac = eg.add_enode(ENode("Seq", (id_a1, id_c)))
        seq_bc = eg.add_enode(ENode("Seq", (id_b, id_c)))
        assert eg.find(seq_ac) != eg.find(seq_bc)

        eg.union(id_a1, id_b)
        merged_count = eg.rebuild()
        assert merged_count >= 1
        assert eg.find(seq_ac) == eg.find(seq_bc)

    def test_egraph_union_rejects_incompatible_effect_signatures(self) -> None:
        eg = EGraph()
        pure_id = eg.add_dag(PureOp("p"))
        eff_a_id = eg.add_dag(EffectOp("wa", "write_a"))
        with pytest.raises(ValueError):
            eg.union(pure_id, eff_a_id)
        assert eg.find(pure_id) != eg.find(eff_a_id)

        ab_id = eg.add_dag(Seq(EffectOp("wa", "write_a"), EffectOp("wb", "write_b")))
        ba_id = eg.add_dag(Seq(EffectOp("wb", "write_b"), EffectOp("wa", "write_a")))
        with pytest.raises(ValueError):
            eg.union(ab_id, ba_id)
        assert eg.find(ab_id) != eg.find(ba_id)


# ---------------------------------------------------------------------------
# 3. All 8 algebraic rewrite rules: positive firing & negative blocking
# ---------------------------------------------------------------------------


class TestRewriteRules:
    def test_default_rewrite_rules_contains_all_eight(self) -> None:
        names = {r.name for r in default_rewrite_rules()}
        assert names == {
            "par_commutativity",
            "par_associativity",
            "seq_associativity",
            "cache_idempotence",
            "gate_idempotence",
            "pure_parallel_hoist",
            "pure_speculative_hoist",
            "dead_fallback_elimination",
        }

    def test_pure_parallel_hoist_positive_and_hazards_and_effect_blocking(self) -> None:
        rule = _rule_by_name("pure_parallel_hoist")

        # Positive: disjoint pure ops hoist to Par
        eg = EGraph()
        root = eg.add_dag(
            Seq(
                PureOp("a", reads=("x",), writes=("y",)),
                PureOp("b", reads=("x",), writes=("z",)),
            )
        )
        applied, barriers = rule.apply(eg)
        assert applied >= 1
        assert barriers == 0
        assert "Par" in _eclass_op_kinds(eg, root)

        # Negative: RAW, WAR, WAW hazards block hoisting
        hazards = [
            Seq(PureOp("a", reads=("x",), writes=("y",)), PureOp("b", reads=("y",), writes=("z",))),
            Seq(PureOp("a", reads=("y",), writes=("x",)), PureOp("b", reads=("k",), writes=("y",))),
            Seq(PureOp("a", reads=("x",), writes=("y",)), PureOp("b", reads=("k",), writes=("y",))),
        ]
        for hazard in hazards:
            eg_h = EGraph()
            rh = eg_h.add_dag(hazard)
            applied_h, _ = rule.apply(eg_h)
            assert applied_h == 0
            assert "Par" not in _eclass_op_kinds(eg_h, rh)

        # Negative: EffectOp blocks hoisting and increments effect_barriers_preserved
        for eff_seq in (
            Seq(PureOp("a", reads=("x",), writes=("y",)), EffectOp("e", "write_a")),
            Seq(EffectOp("e", "write_a"), PureOp("a", reads=("x",), writes=("y",))),
        ):
            eg_e = EGraph()
            re = eg_e.add_dag(eff_seq)
            applied_e, barriers_e = rule.apply(eg_e)
            assert applied_e == 0
            assert barriers_e >= 1
            assert "Par" not in _eclass_op_kinds(eg_e, re)

    def test_par_commutativity_positive_and_effect_blocking(self) -> None:
        rule = _rule_by_name("par_commutativity")

        # Positive: independent pure ops
        eg = EGraph()
        a = PureOp("a", reads=("x",), writes=("y",))
        b = PureOp("b", reads=("x",), writes=("z",))
        root = eg.add_dag(Par(a, b))
        a_id, b_id = eg.add_dag(a), eg.add_dag(b)
        applied, barriers = rule.apply(eg)
        assert applied >= 1
        assert barriers == 0
        par_children = {
            n.children for n in eg.eclasses[eg.find(root)].nodes if n.kind == "Par"
        }
        assert (eg.find(b_id), eg.find(a_id)) in par_children

        # Positive: mutually commuting effects
        eg_c = EGraph()
        r1 = EffectOp("r1", "read_a", commutes_with=("read_b",))
        r2 = EffectOp("r2", "read_b", commutes_with=("read_a",))
        rc = eg_c.add_dag(Par(r1, r2))
        r1_id, r2_id = eg_c.add_dag(r1), eg_c.add_dag(r2)
        applied_c, barriers_c = rule.apply(eg_c)
        assert applied_c >= 1
        assert barriers_c == 0
        comm_children = {
            n.children for n in eg_c.eclasses[eg_c.find(rc)].nodes if n.kind == "Par"
        }
        assert (eg_c.find(r2_id), eg_c.find(r1_id)) in comm_children

        # Negative: non-commuting effects & one-sided commutativity
        for e1, e2 in (
            (EffectOp("w1", "write_a"), EffectOp("w2", "write_b")),
            (EffectOp("w1", "write_a", commutes_with=("write_b",)), EffectOp("w2", "write_b")),
        ):
            eg_nc = EGraph()
            rnc = eg_nc.add_dag(Par(e1, e2))
            e1_id, e2_id = eg_nc.add_dag(e1), eg_nc.add_dag(e2)
            applied_nc, barriers_nc = rule.apply(eg_nc)
            assert applied_nc == 0
            assert barriers_nc >= 1
            nc_children = {
                n.children for n in eg_nc.eclasses[eg_nc.find(rnc)].nodes if n.kind == "Par"
            }
            assert (eg_nc.find(e2_id), eg_nc.find(e1_id)) not in nc_children

    def test_par_and_seq_associativity(self) -> None:
        a = PureOp("a", reads=("x",), writes=("y",))
        b = PureOp("b", reads=("x",), writes=("z",))
        c = PureOp("c", reads=("x",), writes=("w",))

        eg_p = EGraph()
        rp = eg_p.add_dag(Par(Par(a, b), c))
        applied_p, _ = _rule_by_name("par_associativity").apply(eg_p)
        assert applied_p >= 1
        expected_bc = eg_p.find(eg_p.add_dag(Par(b, c)))
        expected_a = eg_p.find(eg_p.add_dag(a))
        assert (expected_a, expected_bc) in {
            n.children for n in eg_p.eclasses[eg_p.find(rp)].nodes if n.kind == "Par"
        }

        eg_s = EGraph()
        rs = eg_s.add_dag(Seq(Seq(a, b), c))
        applied_s, _ = _rule_by_name("seq_associativity").apply(eg_s)
        assert applied_s >= 1
        expected_sbc = eg_s.find(eg_s.add_dag(Seq(b, c)))
        expected_sa = eg_s.find(eg_s.add_dag(a))
        assert (expected_sa, expected_sbc) in {
            n.children for n in eg_s.eclasses[eg_s.find(rs)].nodes if n.kind == "Seq"
        }

    def test_cache_and_gate_idempotence(self) -> None:
        cache_rule = _rule_by_name("cache_idempotence")
        x = PureOp("x_op", reads=("x",), writes=("y",))

        # Positive: matching or empty keys on pure op
        for k1, k2 in (("k", "k"), ("", "k"), ("k", "")):
            eg = EGraph()
            root = eg.add_dag(Cache(Cache(x, k1), k2))
            x_id = eg.find(eg.add_dag(x))
            applied, _ = cache_rule.apply(eg)
            assert applied >= 1
            assert any(
                n.kind == "Cache" and n.children == (x_id,)
                for n in eg.eclasses[eg.find(root)].nodes
            )

        # Negative: distinct non-empty keys or impure effect op
        eg_diff = EGraph()
        eg_diff.add_dag(Cache(Cache(x, "k1"), "k2"))
        applied_d, _ = cache_rule.apply(eg_diff)
        assert applied_d == 0

        eg_impure = EGraph()
        eg_impure.add_dag(Cache(Cache(EffectOp("e", "write_a"), "k"), "k"))
        applied_i, _ = cache_rule.apply(eg_impure)
        assert applied_i == 0

        # Gate idempotence
        gate_rule = _rule_by_name("gate_idempotence")
        eg_g = EGraph()
        rg = eg_g.add_dag(Gate("g1", Gate("g1", x)))
        x_id = eg_g.find(eg_g.add_dag(x))
        applied_g, _ = gate_rule.apply(eg_g)
        assert applied_g >= 1
        assert any(
            n.kind == "Gate" and n.children == (x_id,)
            for n in eg_g.eclasses[eg_g.find(rg)].nodes
        )

        eg_g_diff = EGraph()
        eg_g_diff.add_dag(Gate("g1", Gate("g2", x)))
        applied_gd, _ = gate_rule.apply(eg_g_diff)
        assert applied_gd == 0

    def test_pure_speculative_hoist_positive_and_effect_blocking(self) -> None:
        rule = _rule_by_name("pure_speculative_hoist")
        a = PureOp("a", reads=("x",), writes=("y",))
        b = PureOp("b", reads=("x",), writes=("z",))

        eg = EGraph()
        root = eg.add_dag(Seq(Gate("g", a), b))
        applied, _ = rule.apply(eg)
        assert applied >= 1
        assert "Speculate" in _eclass_op_kinds(eg, root)

        eg_spec = EGraph()
        rs = eg_spec.add_dag(Speculate(a, b, guard="g"))
        applied_s, _ = rule.apply(eg_spec)
        assert applied_s >= 1
        assert "Par" in _eclass_op_kinds(eg_spec, rs)

        # Negative: NEVER hoist EffectOp past Gate
        eg_eff = EGraph()
        re = eg_eff.add_dag(Seq(Gate("g", a), EffectOp("e", "write_a")))
        applied_e, _ = rule.apply(eg_eff)
        assert applied_e == 0
        assert "Speculate" not in _eclass_op_kinds(eg_eff, re)
        assert "Par" not in _eclass_op_kinds(eg_eff, re)

    def test_dead_fallback_elimination_positive_and_negative(self) -> None:
        rule = _rule_by_name("dead_fallback_elimination")
        p = PureOp("primary", reads=("x",), writes=("y",))
        f = PureOp("fallback", reads=("x",), writes=("z",))

        # Positive 1: primary_guaranteed=True
        eg1 = EGraph()
        fb1 = eg1.add_dag(Fallback(p, f, primary_guaranteed=True))
        p_id = eg1.add_dag(p)
        applied1, _ = rule.apply(eg1)
        assert applied1 >= 1
        assert eg1.find(fb1) == eg1.find(p_id)

        # Positive 2: identical branches Fallback(x, x, False)
        eg2 = EGraph()
        fb2 = eg2.add_dag(Fallback(p, p, primary_guaranteed=False))
        p2_id = eg2.add_dag(p)
        applied2, _ = rule.apply(eg2)
        assert applied2 >= 1
        assert eg2.find(fb2) == eg2.find(p2_id)

        # Negative: live non-guaranteed distinct fallback is NEVER eliminated
        eg3 = EGraph()
        fb3 = eg3.add_dag(Fallback(p, f, primary_guaranteed=False))
        p3_id = eg3.add_dag(p)
        applied3, _ = rule.apply(eg3)
        assert applied3 == 0
        assert eg3.find(fb3) != eg3.find(p3_id)


# ---------------------------------------------------------------------------
# 4. Effect-barrier adversarial invariant
# ---------------------------------------------------------------------------


class TestEffectBarrierAdversarialInvariant:
    def test_chained_write_a_write_b_commit_never_reordered_or_dropped(self) -> None:
        wa = EffectOp("wa", "write_a", cost_usd=0.01, latency_ms=2.0)
        wb = EffectOp("wb", "write_b", cost_usd=0.01, latency_ms=2.0)
        cm = EffectOp("cm", "commit", cost_usd=0.02, latency_ms=3.0)
        pre = PureOp("pre", cost_usd=0.01, latency_ms=5.0, reads=("x",), writes=("p1",))
        post = PureOp("post", cost_usd=0.01, latency_ms=5.0, reads=("x",), writes=("p2",))

        dag = Seq(
            Gate("auth", Gate("auth", Seq(pre, wa))),
            Seq(
                Cache(Cache(wb, "wb_k"), "wb_k"),
                Fallback(
                    primary=Seq(cm, post),
                    fallback=EffectOp("rollback", "rollback_tx", cost_usd=0.01, latency_ms=1.0),
                    primary_guaranteed=False,
                ),
            ),
        )

        result = optimize_dag(dag, verify_vectors=64, seed=1337)
        assert result.extraction.effect_barrier_preserved is True
        assert result.extraction.effect_signature_after == result.extraction.effect_signature_before
        assert result.differential.equivalent is True
        assert result.differential.effect_trace_match is True

        # With guards enabled and force_fallback=False, exact effect order is preserved.
        trace = evaluate_dag(result.extraction.extracted_dag, {"x": 7, "guard_auth": True, "force_fallback": False})
        assert trace.effect_trace == ("write_a", "write_b", "commit")

        # With force_fallback=True, fallback effect must still fire.
        trace_fb = evaluate_dag(result.extraction.extracted_dag, {"x": 7, "guard_auth": True, "force_fallback": True})
        assert trace_fb.effect_trace == ("write_a", "write_b", "rollback_tx")


# ---------------------------------------------------------------------------
# 5. StatewalkDPExtractor & benchmarks
# ---------------------------------------------------------------------------


class TestStatewalkDPExtractorAndBenchmarks:
    def test_extractor_handles_egraph_cycle_safely(self) -> None:
        eg = EGraph()
        p = PureOp("p", cost_usd=1.0, latency_ms=5.0, reads=("x",), writes=("y",))
        p_id = eg.add_dag(p)
        c_id = eg.add_dag(Cache(p, "k", hit_cost_usd=0.0, hit_latency_ms=0.1))
        eg.union(p_id, c_id)  # Creates cycle p <-> Cache(p)
        eg.rebuild()

        extractor = StatewalkDPExtractor(eg, root_eclass=p_id, original_dag=p)
        res = extractor.extract()
        assert isinstance(res, ExtractionResult)
        assert res.dp_states_visited >= 1
        assert res.pareto_frontier_size >= 1
        assert res.effect_barrier_preserved is True
        assert res.extracted_cost.cost_usd <= res.input_cost.cost_usd
        assert res.extracted_cost.latency_ms <= res.input_cost.latency_ms

    def test_benchmark_redundant_workflow_strictly_reduces_cost_and_latency(self) -> None:
        dag = build_benchmark_dag("redundant_workflow")
        res = optimize_dag(dag, verify_vectors=64, seed=42)
        assert res.improved is True
        assert res.extraction.cost_delta_usd < 0.0
        assert res.extraction.latency_delta_ms < 0.0
        assert res.extraction.effect_barrier_preserved is True
        assert res.differential.equivalent is True
        assert res.differential.effect_trace_match is True

    def test_benchmark_effect_barrier_and_speculative_pipeline(self) -> None:
        eff_dag = build_benchmark_dag("effect_barrier")
        eff_res = optimize_dag(eff_dag, verify_vectors=64, seed=42)
        assert eff_res.extraction.effect_barrier_preserved is True
        assert eff_res.differential.equivalent is True
        assert eff_res.differential.effect_trace_match is True
        assert eff_res.extraction.extracted_cost.cost_usd <= eff_res.extraction.input_cost.cost_usd
        assert eff_res.extraction.extracted_cost.latency_ms <= eff_res.extraction.input_cost.latency_ms

        spec_dag = build_benchmark_dag("speculative_pipeline")
        spec_res = optimize_dag(spec_dag, verify_vectors=64, seed=42)
        assert spec_res.extraction.effect_barrier_preserved is True
        assert spec_res.differential.equivalent is True
        assert spec_res.extraction.extracted_cost.cost_usd <= spec_res.extraction.input_cost.cost_usd
        assert spec_res.extraction.extracted_cost.latency_ms <= spec_res.extraction.input_cost.latency_ms

    def test_unknown_benchmark_scenario_raises_value_error(self) -> None:
        with pytest.raises(ValueError):
            build_benchmark_dag("nonexistent_scenario")


# ---------------------------------------------------------------------------
# 6. Differential equivalence oracle (>= 64 seeded vectors + fault injection)
# ---------------------------------------------------------------------------


class TestDifferentialEquivalenceOracle:
    def test_evaluate_dag_trace_and_64_plus_vectors_equivalence(self) -> None:
        orig = Seq(
            Gate("g", Gate("g", PureOp("a", reads=("x",), writes=("y",)))),
            PureOp("b", reads=("x",), writes=("z",)),
        )
        opt_dag = Par(
            Gate("g", PureOp("a", reads=("x",), writes=("y",))),
            PureOp("b", reads=("x",), writes=("z",)),
        )
        trace = evaluate_dag(orig, {"x": 42, "guard_g": True})
        assert isinstance(trace, ExecutionTrace)
        assert trace.effect_trace == ()
        assert "y" in trace.final_state and "z" in trace.final_state
        assert len(trace.output_hash) == 64
        assert set(trace.to_dict().keys()) == {"final_state", "effect_trace", "output_hash"}

        report = verify_differential_equivalence(orig, opt_dag, num_vectors=96, seed=7)
        assert isinstance(report, DifferentialReport)
        assert report.equivalent is True
        assert report.vectors_tested == 96
        assert report.vectors_passed == 96
        assert report.effect_trace_match is True
        assert report.first_mismatch is None

    def test_detects_effect_order_swap_as_mismatch(self) -> None:
        d1 = Seq(EffectOp("wa", "write_a"), EffectOp("wb", "write_b"))
        d2 = Seq(EffectOp("wb", "write_b"), EffectOp("wa", "write_a"))
        report = verify_differential_equivalence(d1, d2, num_vectors=64, seed=42)
        assert report.equivalent is False
        assert report.effect_trace_match is False
        assert report.first_mismatch is not None

    def test_detects_dropped_live_fallback_as_mismatch(self) -> None:
        p = PureOp("primary", reads=("x",), writes=("y",))
        f = PureOp("fallback", reads=("x",), writes=("z",))
        orig = Fallback(p, f, primary_guaranteed=False)
        dropped = p
        report = verify_differential_equivalence(orig, dropped, num_vectors=64, seed=42)
        assert report.equivalent is False
        assert report.first_mismatch is not None


# ---------------------------------------------------------------------------
# 7. Top-level entrypoints, determinism, and fail-open telemetry
# ---------------------------------------------------------------------------


class TestTopLevelDeterminismAndTelemetry:
    def test_saturate_optimize_and_self_verification_are_bit_identical(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path))
        dag = build_benchmark_dag("redundant_workflow")

        sat1 = saturate_dag(dag, max_iterations=12, max_nodes=4096)
        sat2 = saturate_dag(dag, max_iterations=12, max_nodes=4096)
        assert sat1 == sat2
        assert sat1["receipt_hash"] == sat2["receipt_hash"]
        assert sat1["effect_barriers_preserved"] >= 0

        res1 = optimize_dag(dag, verify_vectors=64, seed=42)
        res2 = optimize_dag(dag, verify_vectors=64, seed=42)
        assert isinstance(res1, OptimizationResult)
        assert res1.to_dict() == res2.to_dict()
        assert res1.receipt_hash == res2.receipt_hash
        assert res1.extracted_hash == res2.extracted_hash
        assert res1.saturation.to_dict() == res2.saturation.to_dict()

        sv1 = run_self_verification(seed=42, num_vectors=64)
        sv2 = run_self_verification(seed=42, num_vectors=64)
        assert sv1["ok"] is True
        assert sv1 == sv2
        assert sv1["receipt_hash"] == sv2["receipt_hash"]
        assert sv1["seed"] == 42
        assert sv1["num_vectors"] == 64
        assert isinstance(sv1["checks"], list) and len(sv1["checks"]) > 0

    def test_telemetry_emits_to_ops_dir_and_is_fail_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops_dir = tmp_path / "ops"
        monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
        assert ORGAN_ID == "fractalpus.frontier.egraph_dag_optimizer"

        dag = build_benchmark_dag("redundant_workflow")
        res = optimize_dag(dag, verify_vectors=64, seed=42)
        sv = run_self_verification(seed=42, num_vectors=64)
        assert res.differential.equivalent is True
        assert sv["ok"] is True

        emitted_files = [p for p in ops_dir.rglob("*") if p.is_file()] if ops_dir.exists() else []
        assert len(emitted_files) >= 1
        combined_text = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in emitted_files)
        assert ORGAN_ID in combined_text

        # Fail-open: point FRACTALPUS_OPS_DIR at a regular file so directory writes fail
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("blocker", encoding="utf-8")
        monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(blocker))

        res_fo = optimize_dag(dag, verify_vectors=64, seed=42)
        sv_fo = run_self_verification(seed=42, num_vectors=64)
        assert res_fo.differential.equivalent is True
        assert sv_fo["ok"] is True
