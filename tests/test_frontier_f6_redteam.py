"""Hostile Red-Team Falsification Suite for Frontier F6 Effect-Aware E-Graph Optimizer.

Adversarial, zero-mock tests verifying:
1. Effect-barrier non-reordering (nested combinators, 3-stage barriers, asymmetric
   commutativity traps, and negative oracle falsification).
2. Strict cost & latency Pareto improvement + 100% differential semantic equivalence
   and read/write conflict soundness.
3. Bit-identical determinism and congruence closure soundness.
4. Live CLI subprocess end-to-end execution, >300-byte inline --dag-json Cross-OS
   guard, and DecisionContractV1 / DecisionEffectV1 telemetry contracts.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fractalpus.frontier.egraph_dag_optimizer import (
    Cache,
    EGraph,
    EffectOp,
    Fallback,
    Gate,
    Par,
    PureOp,
    Seq,
    build_benchmark_dag,
    dag_effect_signature,
    dag_to_dict,
    optimize_dag,
    saturate_dag,
    verify_differential_equivalence,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "frontier-egraph", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _contains_par(node: object) -> bool:
    if isinstance(node, Par):
        return True
    if isinstance(node, Seq):
        return _contains_par(node.left) or _contains_par(node.right)
    if isinstance(node, (Gate, Cache)):
        return _contains_par(node.body)
    if isinstance(node, Fallback):
        return _contains_par(node.primary) or _contains_par(node.fallback)
    return False


# ---------------------------------------------------------------------------
# 1. Effect-Barrier Non-Reordering (Adversarial)
# ---------------------------------------------------------------------------


def test_nested_effect_barrier_never_reorders() -> None:
    write_a = EffectOp("write_a", effect_tag="write_a", cost_usd=0.004, latency_ms=12.0, op_id="ea")
    write_b = EffectOp("write_b", effect_tag="write_b", cost_usd=0.003, latency_ms=9.0, op_id="eb")
    commit = EffectOp("commit", effect_tag="commit", cost_usd=0.002, latency_ms=5.0, op_id="ec")
    pure_left = PureOp("p_left", cost_usd=0.001, latency_ms=6.0, reads=("k1",), writes=("o1",), op_id="pl")

    # 3-stage nested barrier wrapped in Gate/Cache/Fallback/Par
    dag = Seq(
        Par(pure_left, Cache(Cache(write_a, cache_key="wa"), cache_key="wa")),
        Seq(
            Gate("g_ok", Gate("g_ok", write_b, gate_cost_usd=0.001, gate_latency_ms=2.0), gate_cost_usd=0.001, gate_latency_ms=2.0),
            Fallback(commit, commit, primary_guaranteed=False),
        ),
    )
    res = optimize_dag(dag, verify_vectors=64, seed=101)
    assert res.extraction.effect_signature_before == ("write_a", "write_b", "commit")
    assert res.extraction.effect_signature_after == res.extraction.effect_signature_before
    assert res.extraction.effect_barrier_preserved is True
    assert res.saturation.effect_barriers_preserved >= 1

    diff = verify_differential_equivalence(dag, res.extraction.extracted_dag, num_vectors=64, seed=101)
    assert diff.equivalent is True
    assert diff.effect_trace_match is True
    assert diff.vectors_passed == 64


def test_asymmetric_commutativity_trap_preserves_barrier() -> None:
    # Trap: a claims to commute with b, but b does NOT claim to commute with a!
    op_a = EffectOp("write_a", effect_tag="write_a", cost_usd=0.003, latency_ms=15.0, commutes_with=("write_b",), op_id="asym_a")
    op_b = EffectOp("write_b", effect_tag="write_b", cost_usd=0.002, latency_ms=14.0, commutes_with=(), op_id="asym_b")
    dag = Seq(op_a, op_b)

    res = optimize_dag(dag, verify_vectors=64, seed=77)
    assert res.extraction.effect_signature_before == ("write_a", "write_b")
    assert res.extraction.effect_signature_after == ("write_a", "write_b")
    assert res.extraction.effect_barrier_preserved is True
    assert res.saturation.effect_barriers_preserved >= 1
    assert not _contains_par(res.extraction.extracted_dag)

    diff = verify_differential_equivalence(dag, res.extraction.extracted_dag, num_vectors=64, seed=77)
    assert diff.equivalent is True
    assert diff.effect_trace_match is True


def test_negative_oracle_catches_reordered_effects() -> None:
    write_a = EffectOp("write_a", effect_tag="write_a", cost_usd=0.002, latency_ms=5.0, op_id="neg_a")
    write_b = EffectOp("write_b", effect_tag="write_b", cost_usd=0.002, latency_ms=5.0, op_id="neg_b")
    original = Seq(write_a, write_b)
    broken = Seq(write_b, write_a)

    diff = verify_differential_equivalence(original, broken, num_vectors=64, seed=42)
    assert diff.equivalent is False
    assert diff.effect_trace_match is False
    assert diff.first_mismatch is not None


# ---------------------------------------------------------------------------
# 2. Strict Cost & Latency Pareto Improvement + RW Conflict Soundness
# ---------------------------------------------------------------------------


def test_benchmarks_and_adversarial_workflow_pareto_improvement() -> None:
    for scenario in ("redundant_workflow", "effect_barrier", "speculative_pipeline"):
        dag = build_benchmark_dag(scenario)
        res = optimize_dag(dag, verify_vectors=64, seed=42)
        assert res.differential.equivalent is True
        assert res.differential.effect_trace_match is True
        assert res.extraction.effect_barrier_preserved is True
        if scenario == "redundant_workflow":
            assert res.extraction.extracted_cost.cost_usd < res.extraction.input_cost.cost_usd
            assert res.extraction.extracted_cost.latency_ms < res.extraction.input_cost.latency_ms

    # Custom adversarial workflow combining all redundant patterns + ordered effect barrier
    triple_cache = Cache(
        Cache(
            Cache(
                PureOp("embed", cost_usd=0.006, latency_ms=14.0, reads=("doc",), writes=("vec",), op_id="op_embed"),
                cache_key="emb",
                hit_cost_usd=0.002,
                hit_latency_ms=3.0,
            ),
            cache_key="emb",
            hit_cost_usd=0.002,
            hit_latency_ms=3.0,
        ),
        cache_key="emb",
        hit_cost_usd=0.002,
        hit_latency_ms=3.0,
    )
    stacked_gate = Gate(
        "g_policy",
        Gate(
            "g_policy",
            PureOp("classify", cost_usd=0.005, latency_ms=12.0, reads=("meta",), writes=("label",), op_id="op_cls"),
            gate_cost_usd=0.001,
            gate_latency_ms=2.0,
        ),
        gate_cost_usd=0.001,
        gate_latency_ms=2.0,
    )
    dead_fb = Fallback(
        PureOp("rank", cost_usd=0.004, latency_ms=10.0, reads=("items",), writes=("ranked",), op_id="op_rank"),
        PureOp("rank_slow", cost_usd=0.020, latency_ms=50.0, reads=("items",), writes=("ranked",), op_id="op_rank_slow"),
        primary_guaranteed=True,
    )
    dup_node = PureOp("format", cost_usd=0.002, latency_ms=8.0, reads=("tpl",), writes=("fmt",), op_id="op_fmt")
    dup_fb = Fallback(dup_node, dup_node, primary_guaranteed=False)
    indep_seq = Seq(
        PureOp("p1", cost_usd=0.001, latency_ms=9.0, reads=("a",), writes=("out_a",), op_id="op_p1"),
        PureOp("p2", cost_usd=0.001, latency_ms=11.0, reads=("b",), writes=("out_b",), op_id="op_p2"),
    )
    barrier = Seq(
        EffectOp("stage_1", effect_tag="stage_1", cost_usd=0.002, latency_ms=4.0, op_id="e_s1"),
        EffectOp("stage_2", effect_tag="stage_2", cost_usd=0.002, latency_ms=4.0, op_id="e_s2"),
    )
    adv_dag = Seq(Seq(Seq(triple_cache, stacked_gate), Seq(dead_fb, dup_fb)), Seq(indep_seq, barrier))

    res = optimize_dag(adv_dag, verify_vectors=64, seed=99)
    assert res.improved is True
    assert res.extraction.extracted_cost.cost_usd < res.extraction.input_cost.cost_usd
    assert res.extraction.extracted_cost.latency_ms < res.extraction.input_cost.latency_ms
    assert res.extraction.effect_signature_after == ("stage_1", "stage_2")
    assert res.extraction.effect_barrier_preserved is True
    assert res.differential.equivalent is True
    assert res.differential.effect_trace_match is True
    assert res.differential.vectors_tested == 64


def test_rw_conflict_not_hoisted_to_par() -> None:
    writer = PureOp("produce_x", cost_usd=0.002, latency_ms=10.0, reads=("seed",), writes=("x",), op_id="rw_w")
    reader = PureOp("consume_x", cost_usd=0.002, latency_ms=10.0, reads=("x",), writes=("y",), op_id="rw_r")
    dag = Seq(writer, reader)

    res = optimize_dag(dag, verify_vectors=64, seed=17)
    assert not _contains_par(res.extraction.extracted_dag)
    assert res.differential.equivalent is True
    assert dag_effect_signature(res.extraction.extracted_dag) == ()


# ---------------------------------------------------------------------------
# 3. Bit-Identical Determinism & Congruence Closure Soundness
# ---------------------------------------------------------------------------


def test_bit_identical_determinism_and_congruence_closure() -> None:
    dag = build_benchmark_dag("redundant_workflow")
    r1 = optimize_dag(dag, verify_vectors=64, seed=42)
    r2 = optimize_dag(dag, verify_vectors=64, seed=42)
    assert r1.extracted_hash == r2.extracted_hash
    assert r1.receipt_hash == r2.receipt_hash
    assert r1.saturation.receipt_hash == r2.saturation.receipt_hash
    assert dag_to_dict(r1.extraction.extracted_dag) == dag_to_dict(r2.extraction.extracted_dag)

    s1 = saturate_dag(dag)
    s2 = saturate_dag(dag)
    assert s1["receipt_hash"] == s2["receipt_hash"]

    # Congruence closure: unifying equivalent child e-classes unifies parent Seq/Gate e-classes
    eg = EGraph()
    c1 = eg.add_dag(PureOp("leaf_a", cost_usd=0.002, latency_ms=5.0, reads=("x",), writes=("y",), op_id="ca"))
    c2 = eg.add_dag(PureOp("leaf_b", cost_usd=0.001, latency_ms=4.0, reads=("x",), writes=("y",), op_id="cb"))
    tail = eg.add_dag(PureOp("tail", cost_usd=0.001, latency_ms=2.0, reads=("y",), writes=("z",), op_id="ct"))

    p_seq1 = eg.add_dag(Seq(PureOp("leaf_a", cost_usd=0.002, latency_ms=5.0, reads=("x",), writes=("y",), op_id="ca"), PureOp("tail", cost_usd=0.001, latency_ms=2.0, reads=("y",), writes=("z",), op_id="ct")))
    p_seq2 = eg.add_dag(Seq(PureOp("leaf_b", cost_usd=0.001, latency_ms=4.0, reads=("x",), writes=("y",), op_id="cb"), PureOp("tail", cost_usd=0.001, latency_ms=2.0, reads=("y",), writes=("z",), op_id="ct")))
    p_gate1 = eg.add_dag(Gate("g1", PureOp("leaf_a", cost_usd=0.002, latency_ms=5.0, reads=("x",), writes=("y",), op_id="ca")))
    p_gate2 = eg.add_dag(Gate("g1", PureOp("leaf_b", cost_usd=0.001, latency_ms=4.0, reads=("x",), writes=("y",), op_id="cb")))

    assert tail >= 0
    assert eg.find(p_seq1) != eg.find(p_seq2)
    assert eg.find(p_gate1) != eg.find(p_gate2)

    eg.union(c1, c2)
    eg.rebuild()

    assert eg.find(p_seq1) == eg.find(p_seq2)
    assert eg.find(p_gate1) == eg.find(p_gate2)


# ---------------------------------------------------------------------------
# 4. Live CLI Subprocess E2E, >300-Byte Inline JSON Guard & Telemetry Contract
# ---------------------------------------------------------------------------


def _assert_telemetry_contract(payload: dict[str, object]) -> None:
    tc = payload["telemetry_contract"]
    assert isinstance(tc, dict)
    dc = tc["decision_contract"]
    de = tc["decision_effect"]
    assert isinstance(dc, dict)
    assert isinstance(de, dict)
    assert dc["schema_version"] == "DecisionContractV1"
    assert dc["producer_id"] == "fractalpus.commands.frontier_egraph_cmd"
    assert dc["default_on"] is True
    assert de["schema_version"] == "DecisionEffectV1"
    assert de["provenance"] == "live_execution"
    assert de["claimed_state"] in ("EFFECTIVE", "INVOKED")


def test_live_cli_subprocesses_and_large_inline_dag_json() -> None:
    # 1. status --json
    p_status = _run_cli("status", "--json")
    assert p_status.returncode == 0, p_status.stderr
    status_data = json.loads(p_status.stdout)
    assert status_data["ok"] is True
    assert status_data["available"] is True
    _assert_telemetry_contract(status_data)

    # 2. saturate --json
    p_sat = _run_cli("saturate", "--json")
    assert p_sat.returncode == 0, p_sat.stderr
    sat_data = json.loads(p_sat.stdout)
    assert sat_data["ok"] is True
    assert sat_data["rewrites_applied"] >= 1
    _assert_telemetry_contract(sat_data)

    # 3. optimize --json with >300-byte inline --dag-json (Cross-OS Linux ENAMETOOLONG guard)
    inline_dag_json = json.dumps(dag_to_dict(build_benchmark_dag("redundant_workflow")), sort_keys=True)
    assert len(inline_dag_json) > 300
    p_opt = _run_cli("optimize", "--dag-json", inline_dag_json, "--json")
    assert p_opt.returncode == 0, p_opt.stderr
    opt_data = json.loads(p_opt.stdout)
    assert opt_data["ok"] is True
    assert opt_data["improved"] is True
    _assert_telemetry_contract(opt_data)

    # 4. verify --json --fail-on-violation
    p_ver = _run_cli("verify", "--json", "--fail-on-violation")
    assert p_ver.returncode == 0, p_ver.stderr
    ver_data = json.loads(p_ver.stdout)
    assert ver_data["ok"] is True
    _assert_telemetry_contract(ver_data)
