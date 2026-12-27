"""Behavioral tests for WN2-08 ShinkaEvolve novelty filter & UCB1 operator bandit."""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from types import SimpleNamespace

import pytest

from fractalpus.evolution import (
    DEFAULT_MUTATION_OPERATORS,
    BanditConfig,
    NoveltyDecision,
    ShinkaNoveltyConfig,
    ShinkaNoveltyFilter,
    UCB1OperatorBandit,
    extract_e_value_delta,
)
from fractalpus.evolution.shinka_novelty_ucb1 import _hash64_str

_BASE_CANDIDATE = '''
def compute_weighted_score(items, weights, threshold=0.5):
    """Compute bounded weighted average above threshold."""
    total_score = 0.0
    total_weight = 0.0
    for idx in range(len(items)):
        value = items[idx]
        weight = weights[idx]
        if value >= threshold:
            total_score += value * weight
            total_weight += weight
    if total_weight == 0.0:
        return 0.0
    return total_score / total_weight
'''


def _make_cosmetic_clone(idx: int) -> str:
    prefix = f"x{idx}"
    return f'''
def compute_weighted_score({prefix}_seq, {prefix}_w, {prefix}_cut=0.5):
    """Cosmetic clone variant #{idx} with rewritten docstring."""
    # Rewritten inline comment {idx}
    {prefix}_acc = 0.0
    {prefix}_den = 0.0
    for {prefix}_i in range(len({prefix}_seq)):
        {prefix}_val = {prefix}_seq[{prefix}_i]
        {prefix}_wt = {prefix}_w[{prefix}_i]
        if {prefix}_val >= {prefix}_cut:
            {prefix}_acc += {prefix}_val * {prefix}_wt
            {prefix}_den += {prefix}_wt
    if {prefix}_den == 0.0:
        return 0.0
    return {prefix}_acc / {prefix}_den
'''


def test_package_exports_are_available() -> None:
    assert {
        "algorithmic_rewrite",
        "boundary_hardening",
        "vectorization_blood_demotion",
        "portal_composition",
        "strangler_split",
    }.issubset(DEFAULT_MUTATION_OPERATORS)
    flt = ShinkaNoveltyFilter()
    bandit = UCB1OperatorBandit()
    assert isinstance(flt.config, ShinkaNoveltyConfig)
    assert isinstance(bandit.config, BanditConfig)


def test_cosmetic_rename_and_docstring_clones_rejected_under_2ms() -> None:
    flt = ShinkaNoveltyFilter(similarity_threshold=0.92)
    base_decision = flt.evaluate(_BASE_CANDIDATE, candidate_id="base")
    assert isinstance(base_decision, NoveltyDecision)
    assert base_decision.accepted is True
    assert base_decision.nearest_id is None
    assert base_decision.similarity == 0.0

    clone_source = _make_cosmetic_clone(1)
    # Warm-up and measure strict wall-clock latency per candidate.
    t0 = time.perf_counter()
    clone_decision = flt.evaluate(clone_source, candidate_id="clone-1")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert clone_decision.accepted is False
    assert clone_decision.similarity >= 0.92
    assert clone_decision.similarity == pytest.approx(1.0)
    assert clone_decision.nearest_id == "base"
    assert clone_decision.wl_signature == base_decision.wl_signature
    assert elapsed_ms < 2.0
    assert clone_decision.latency_ms < 2.0
    assert clone_decision.to_dict()["accepted"] is False


def test_comprehension_lambda_except_and_walrus_alpha_normalize() -> None:
    src_a = """
def parse_positive(rows):
    try:
        items = [n for raw in rows if (n := int(raw)) > 0]
        return sorted(items, key=lambda val: -val)
    except ValueError as err:
        return [len(str(err))]
"""
    src_b = """
def parse_positive(entries):
    # renamed comprehension, walrus, lambda, and except handler
    try:
        out = [num for line in entries if (num := int(line)) > 0]
        return sorted(out, key=lambda item: -item)
    except ValueError as exc:
        return [len(str(exc))]
"""
    flt = ShinkaNoveltyFilter()
    first = flt.evaluate(src_a, candidate_id="a")
    second = flt.evaluate(src_b, candidate_id="b")
    assert first.accepted is True
    assert second.accepted is False
    assert second.wl_signature == first.wl_signature
    assert second.similarity == pytest.approx(1.0)


def test_structurally_novel_ast_mutations_are_accepted() -> None:
    flt = ShinkaNoveltyFilter(similarity_threshold=0.92)
    assert flt.evaluate(_BASE_CANDIDATE, candidate_id="base").accepted is True

    novel_variants = {
        "vectorized_zip": """
def compute_weighted_score(items, weights, threshold=0.5):
    pairs = [(v, w) for v, w in zip(items, weights) if v >= threshold]
    if not pairs:
        return 0.0
    num = sum(v * w for v, w in pairs)
    den = sum(w for _, w in pairs)
    return num / den if den else 0.0
""",
        "boundary_guard": """
def compute_weighted_score(items, weights, threshold=0.5):
    if len(items) != len(weights):
        raise ValueError("mismatched lengths")
    if not items:
        return 0.0
    weighted = {}
    for v, w in zip(items, weights):
        if v >= threshold and w > 0.0:
            weighted[v] = weighted.get(v, 0.0) + w
    total_w = sum(weighted.values())
    if total_w <= 0.0:
        return 0.0
    return sum(k * w for k, w in weighted.items()) / total_w
""",
        "median_fallback": """
def compute_weighted_score(items, weights, threshold=0.5):
    filtered = sorted(v for v in items if v >= threshold)
    if not filtered:
        return min(items) if items else 0.0
    mid = len(filtered) // 2
    if len(filtered) % 2 == 1:
        return float(filtered[mid])
    return (filtered[mid - 1] + filtered[mid]) / 2.0
""",
        "distinct_builtin_call": """
def aggregate(values):
    return sum(values)
""",
    }
    for name, src in novel_variants.items():
        decision = flt.evaluate(src, candidate_id=name)
        assert decision.accepted is True, f"Expected {name} to be accepted: {decision}"

    # Verify distinct builtin calls do not collapse to identical WL signatures.
    min_decision = flt.evaluate(
        "def aggregate(values):\n    return min(values)\n",
        candidate_id="distinct_builtin_min",
    )
    assert min_decision.accepted is True


def test_fifty_candidate_tournament_achieves_40pct_plus_reduction() -> None:
    flt = ShinkaNoveltyFilter(similarity_threshold=0.92)

    novel_candidates = [
        _BASE_CANDIDATE,
        """
def compute_weighted_score(items, weights, threshold=0.5):
    active = [(a, b) for a, b in zip(items, weights) if a >= threshold]
    den = sum(b for _, b in active)
    return sum(a * b for a, b in active) / den if den > 0 else 0.0
""",
        """
def compute_weighted_score(items, weights, threshold=0.5):
    best = 0.0
    for a, b in zip(items, weights):
        if a >= threshold:
            cand = a * b
            if cand > best:
                best = cand
    return best
""",
        """
def compute_weighted_score(items, weights, threshold=0.5):
    buckets = []
    for a, b in zip(items, weights):
        if a >= threshold and b > 0:
            buckets.append(a * b)
    return max(buckets) if buckets else 0.0
""",
        """
def compute_weighted_score(items, weights, threshold=0.5):
    if not items or not weights:
        raise ValueError("empty input")
    return float(sum(items) / len(items))
""",
        """
def compute_weighted_score(items, weights, threshold=0.5):
    lo = 0
    hi = len(items) - 1
    acc = 0.0
    while lo <= hi:
        if items[lo] >= threshold:
            acc += items[lo] * weights[lo]
        lo += 1
    return acc
""",
        """
def compute_weighted_score(items, weights, threshold=0.5):
    seen = set()
    total = 0.0
    for a, b in zip(items, weights):
        if a >= threshold and a not in seen:
            seen.add(a)
            total += a * b
    return total
""",
        """
def compute_weighted_score(items, weights, threshold=0.5):
    def _term(pair):
        return pair[0] * pair[1] if pair[0] >= threshold else 0.0
    return sum(map(_term, zip(items, weights)))
""",
        """
def compute_weighted_score(items, weights, threshold=0.5):
    counts = {}
    for v in items:
        if v >= threshold:
            counts[v] = counts.get(v, 0) + 1
    return float(max(counts.values())) if counts else 0.0
""",
        """
def compute_weighted_score(items, weights, threshold=0.5):
    return round(min(items) + max(weights), 4) if items and weights else 0.0
""",
    ]

    # Build a 50-candidate tournament: 10 novel high-fitness + 40 cosmetic clones.
    tournament: list[tuple[str, str, bool]] = []
    for i, src in enumerate(novel_candidates):
        tournament.append((f"novel-{i}", src, True))
    for i in range(40):
        tournament.append((f"clone-{i}", _make_cosmetic_clone(i + 100), False))

    assert len(tournament) == 50
    accepted_novel = 0
    latencies: list[float] = []
    for cid, src, is_novel in tournament:
        decision = flt.evaluate(src, candidate_id=cid)
        latencies.append(decision.latency_ms)
        if is_novel:
            assert decision.accepted is True, f"Novel candidate {cid} rejected!"
            accepted_novel += 1

    assert accepted_novel == len(novel_candidates)
    assert flt.total_evaluated == 50
    assert flt.rejection_rate >= 0.40
    assert flt.rejection_rate == pytest.approx(0.80)
    assert max(latencies) < 5.0
    assert (sum(latencies) / len(latencies)) < 2.0


def test_non_python_fallback_shingle_similarity() -> None:
    flt = ShinkaNoveltyFilter(similarity_threshold=0.90)
    sql_a = """
    -- calculate daily revenue
    SELECT region, SUM(amount) AS revenue
    FROM orders
    WHERE status = 'paid'
    GROUP BY region;
    """
    sql_a_dup = """
    /* same query with different comment */
    SELECT region, SUM(amount) AS revenue
    FROM orders
    WHERE status = 'paid'
    GROUP BY region;
    """
    sql_b = """
    DELETE FROM stale_sessions
    WHERE expired_at < CURRENT_TIMESTAMP
    LIMIT 500;
    """

    d1 = flt.evaluate(sql_a, candidate_id="sql-1")
    d2 = flt.evaluate(sql_a_dup, candidate_id="sql-1-dup")
    d3 = flt.evaluate(sql_b, candidate_id="sql-2")

    assert d1.accepted is True
    assert d1.reason == "fallback_shingle_accepted"
    assert d2.accepted is False
    assert d2.reason == "fallback_shingle_duplicate"
    assert d2.similarity == pytest.approx(1.0)
    assert d3.accepted is True
    assert d3.reason == "fallback_shingle_accepted"
    assert flt.telemetry()["fallback_count"] == 3


def test_semantic_callback_only_fires_in_tiebreak_band() -> None:
    calls: list[tuple[str, str]] = []

    def fake_semantic(cand: str, ref: str) -> float:
        calls.append((cand, ref))
        return 0.99  # force duplicate classification

    flt = ShinkaNoveltyFilter(
        similarity_threshold=0.90,
        semantic_tiebreak_band=0.08,
        semantic_callback=fake_semantic,
    )
    assert flt.evaluate(_BASE_CANDIDATE, candidate_id="base").accepted is True
    assert len(calls) == 0

    # Far below threshold: callback must NOT fire.
    far_candidate = (
        "def totally_different(z):\n    return {str(k): k * 2 for k in range(z)}\n"
    )
    assert flt.evaluate(far_candidate, candidate_id="far").accepted is True
    assert len(calls) == 0

    # Slightly modified candidate inside tiebreak band: callback fires and breaks tie.
    near_candidate = """
def compute_weighted_score(items, weights, threshold=0.5):
    total_score = 0.0
    total_weight = 0.0
    for idx in range(len(items)):
        value = items[idx]
        weight = weights[idx]
        if value > threshold:
            total_score += value * weight
            total_weight += weight
    if total_weight == 0.0:
        return 0.0
    return total_score / total_weight
"""
    near_decision = flt.evaluate(near_candidate, candidate_id="near")
    assert len(calls) == 1
    assert near_decision.accepted is False
    assert near_decision.reason == "semantic_tiebreak_duplicate"
    assert near_decision.similarity == pytest.approx(0.99)
    assert flt.telemetry()["semantic_callback_calls"] == 1


def test_ucb1_bandit_cold_start_and_stationary_convergence() -> None:
    bandit = UCB1OperatorBandit(discount_gamma=0.95, window_size=60, exploration_c=0.8)

    # Cold-start must pull every arm once in deterministic tuple order.
    seen_order: list[str] = []
    for _ in DEFAULT_MUTATION_OPERATORS:
        op = bandit.select_operator()
        assert math.isinf(bandit.ucb_scores()[op])
        seen_order.append(op)
        bandit.record_outcome(op, 0.2)
    assert tuple(seen_order) == DEFAULT_MUTATION_OPERATORS

    rewards = {
        "algorithmic_rewrite": 0.95,
        "boundary_hardening": 0.25,
        "vectorization_blood_demotion": 0.30,
        "portal_composition": 0.15,
        "strangler_split": 0.10,
    }
    pulls = {op: 0 for op in DEFAULT_MUTATION_OPERATORS}
    for _ in range(80):
        op = bandit.select_operator()
        pulls[op] += 1
        bandit.record_outcome(op, rewards[op])

    assert pulls["algorithmic_rewrite"] > max(
        v for k, v in pulls.items() if k != "algorithmic_rewrite"
    )
    assert bandit.total_steps == 85
    summary = bandit.summary()
    assert summary["arms"]["algorithmic_rewrite"][
        "discounted_mean_reward"
    ] == pytest.approx(0.95)


def test_ucb1_bandit_adapts_to_mid_run_regime_shift() -> None:
    custom_ops = (
        "gepa_reflect",
        "gepa_merge",
        "inspiration_crossover",
        "policy_ast_mutate",
    )
    bandit = UCB1OperatorBandit(
        custom_ops,
        discount_gamma=0.85,
        window_size=24,
        exploration_c=0.7,
    )

    # Regime 1: gepa_reflect dominates.
    for _ in range(30):
        op = bandit.select_operator()
        bandit.record_outcome(op, 1.0 if op == "gepa_reflect" else 0.1)

    # Regime 2: inspiration_crossover becomes dominant while gepa_reflect collapses.
    late_pulls: dict[str, int] = {op: 0 for op in custom_ops}
    for step in range(45):
        op = bandit.select_operator()
        if step >= 20:
            late_pulls[op] += 1
        bandit.record_outcome(op, 1.0 if op == "inspiration_crossover" else 0.05)

    assert late_pulls["inspiration_crossover"] > late_pulls["gepa_reflect"]


def test_extract_e_value_delta_contracts_effects_and_crashes() -> None:
    @dataclass
    class FakeGateDecision:
        e_value: float

    # Direct numeric and bool rejection
    assert extract_e_value_delta(1.25) == pytest.approx(1.25)
    with pytest.raises(ValueError):
        extract_e_value_delta(True)
    with pytest.raises(ValueError):
        extract_e_value_delta(float("nan"))

    # DecisionEffectV1 dict with behavioral_delta after - before
    effect_dict = {
        "schema_version": "DecisionEffectV1",
        "effective_state": "EFFECTIVE",
        "behavioral_delta": {"before": 1.0, "after": 2.4},
    }
    assert extract_e_value_delta(effect_dict) == pytest.approx(1.4)

    # DecisionContractV1 wrapper with nested decision_effect
    contract_dict = {
        "schema_version": "DecisionContractV1",
        "decision_effect": {
            "schema_version": "DecisionEffectV1",
            "behavioral_delta": {"e_value_delta": 0.77},
        },
    }
    assert extract_e_value_delta(contract_dict) == pytest.approx(0.77)

    # Fail-closed crash penalty: positive delta clamped to 0.0 on crash
    crashed_effect = {
        "schema_version": "DecisionEffectV1",
        "crashed": True,
        "exit_code": 1,
        "behavioral_delta": {"e_value_delta": 3.5},
    }
    assert extract_e_value_delta(crashed_effect) == 0.0

    # Negative penalty preserved on crash
    crashed_penalty = {
        "schema_version": "DecisionEffectV1",
        "crash_count": 1,
        "behavioral_delta": {"e_value_delta": -0.5},
    }
    assert extract_e_value_delta(crashed_penalty) == pytest.approx(-0.5)

    # Attribute-bearing object (e.g., GateDecision)
    assert extract_e_value_delta(FakeGateDecision(e_value=2.1)) == pytest.approx(2.1)

    # Verify bandit record_outcome integrates smoothly and validates operator
    bandit = UCB1OperatorBandit()
    realized = bandit.record_outcome("boundary_hardening", effect=effect_dict)
    assert realized == pytest.approx(1.4)
    with pytest.raises(ValueError, match="Unknown operator"):
        bandit.record_outcome("nonexistent_operator", 0.5)


def test_crashed_objects_and_nested_containers_never_earn_positive_reward() -> None:
    assert extract_e_value_delta(SimpleNamespace(crashed=True, e_value=4)) == 0.0
    assert (
        extract_e_value_delta(
            {
                "decision_contract": {
                    "behavioral_delta": {"crashed": True, "e_value_delta": 4}
                }
            }
        )
        == 0.0
    )
    assert (
        extract_e_value_delta(
            SimpleNamespace(
                decision_contract=SimpleNamespace(
                    behavioral_delta={"crashed": True, "e_value_delta": 4}
                )
            )
        )
        == 0.0
    )
    # Negative penalty preserved on object-nested crash.
    assert extract_e_value_delta(
        SimpleNamespace(
            decision_contract=SimpleNamespace(
                behavioral_delta={"crashed": True, "e_value_delta": -1.5}
            )
        )
    ) == pytest.approx(-1.5)
    # Cycle protection.
    cyclic: dict[str, object] = {"e_value_delta": 1.25}
    cyclic["decision_effect"] = cyclic
    assert extract_e_value_delta(cyclic) == pytest.approx(1.25)

    cyclic_crash: dict[str, object] = {"crashed": True, "e_value_delta": 3.0}
    cyclic_crash["contract"] = cyclic_crash
    assert extract_e_value_delta(cyclic_crash) == 0.0


def test_explicit_numeric_reward_preserved_with_metadata() -> None:
    assert extract_e_value_delta(-2, effect={"crashed": True}) == pytest.approx(-2.0)
    assert extract_e_value_delta(4, effect={"crashed": True}) == 0.0
    assert extract_e_value_delta(3, contract={"id": 1}) == pytest.approx(3.0)

    bandit = UCB1OperatorBandit()
    realized = bandit.record_outcome(
        "algorithmic_rewrite", -2, effect={"crashed": True}
    )
    assert realized == pytest.approx(-2.0)


def test_canonicalization_distinguishes_lexical_binding_field_roles_and_none_fields() -> (
    None
):
    flt_lambda = ShinkaNoveltyFilter()
    d_outer = flt_lambda.evaluate(
        "def f(x): return (lambda y: x)\n", candidate_id="outer"
    )
    d_inner = flt_lambda.evaluate(
        "def f(x): return (lambda y: y)\n", candidate_id="inner"
    )
    assert d_outer.accepted is True
    assert d_inner.wl_signature != d_outer.wl_signature
    assert d_inner.accepted is True
    assert d_inner.latency_ms < 2.0

    flt_slice = ShinkaNoveltyFilter()
    d_prefix = flt_slice.evaluate("def f(x): return x[:2]\n", candidate_id="prefix")
    d_suffix = flt_slice.evaluate("def f(x): return x[2:]\n", candidate_id="suffix")
    assert d_prefix.accepted is True
    assert d_suffix.wl_signature != d_prefix.wl_signature
    assert d_suffix.accepted is True
    assert d_suffix.latency_ms < 2.0

    flt_sub = ShinkaNoveltyFilter()
    d_ab = flt_sub.evaluate("def f(a, b): return a - b\n", candidate_id="ab")
    d_ba = flt_sub.evaluate("def f(a, b): return b - a\n", candidate_id="ba")
    assert d_ab.accepted is True
    assert d_ba.wl_signature != d_ab.wl_signature
    assert d_ba.accepted is True


def test_ucb1_sliding_window_prevents_operator_starvation() -> None:
    bandit = UCB1OperatorBandit(window_size=2)
    for _ in range(15):
        op = bandit.select_operator()
        bandit.record_outcome(op, 1.0)
    summary = bandit.summary()
    pulls = [
        summary["arms"][op]["cumulative_pulls"] for op in DEFAULT_MUTATION_OPERATORS
    ]
    assert pulls == [3, 3, 3, 3, 3]

    # Never-pulled operators must be prioritized ahead of evicted previously-pulled arms.
    bandit2 = UCB1OperatorBandit(window_size=2)
    bandit2.record_outcome(DEFAULT_MUTATION_OPERATORS[0], 1.0)
    bandit2.record_outcome(DEFAULT_MUTATION_OPERATORS[1], 1.0)
    bandit2.record_outcome(DEFAULT_MUTATION_OPERATORS[2], 1.0)
    assert bandit2.select_operator() == DEFAULT_MUTATION_OPERATORS[3]


def test_auto_candidate_id_skips_existing_archive_ids() -> None:
    flt = ShinkaNoveltyFilter()
    src_a = "def alpha(x):\n    return x + 1\n"
    src_b = "def beta(values):\n    return sum(v * v for v in values)\n"

    flt.register("cand-1", src_a)
    d_b = flt.evaluate(src_b)
    assert d_b.accepted is True
    assert "cand-1" in flt._by_id
    assert "cand-2" in flt._by_id

    dup_a = flt.evaluate(src_a, candidate_id="dup-a")
    assert dup_a.accepted is False
    assert dup_a.nearest_id == "cand-1"


def test_hash64_str_cache_is_bounded() -> None:
    assert _hash64_str.cache_info().maxsize == 4096
    for i in range(4200):
        _hash64_str(f"wn2-08-bound-check-{i}")
    info = _hash64_str.cache_info()
    assert info.maxsize == 4096
    assert info.currsize <= 4096
