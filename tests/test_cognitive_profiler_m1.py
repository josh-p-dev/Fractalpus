"""Tests for fractalpus.cognitive_profiler and fractalpus.trace_jit (M1)."""

from __future__ import annotations

from decimal import Decimal
import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveProfiler,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
    SpendBudgetGate,
    canonical_digest,
    canonical_json,
    summarize_traces,
)
from fractalpus.smartscripts._primitives import (
    GuardedTrace,
    IRTGuard,
    ReadSetMemoGraph,
    SnapBailout,
    TraceStep,
    digest_guard,
    non_null_guard,
    range_guard,
    run_stack_descent_ablation,
    schema_guard,
)


def _make_record(
    *,
    sig: str = "sig-alpha",
    tier: str = "T4",
    perception_input_hash: str = "hash-1",
    perception_diff_bytes: int = 12,
    read_set_keys: tuple[str, ...] = ("k1",),
    residual_llm_slots: int = 0,
    guard_result: str = "pass",
    bailout_reason: str | None = None,
    tokens_in: int = 100,
    tokens_out: int = 20,
    wall_clock_ms: float = 1.5,
    outcome_verified: bool = True,
    timestamp_utc: str = "2026-01-01T00:00:00Z",
    schema_version: str = "1.0",
) -> CognitiveTraceRecord:
    return CognitiveTraceRecord(
        trace_signature_hash=sig,
        tier=tier,
        perception_input_hash=perception_input_hash,
        perception_diff_bytes=perception_diff_bytes,
        read_set_keys=read_set_keys,
        binding_classification=BindingClassification(
            constants=["c1"],
            inputs=["i1"],
            transforms=["t1"],
            residual_llm_slots=residual_llm_slots,
        ),
        guard_result=guard_result,
        bailout_reason=bailout_reason,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        wall_clock_ms=wall_clock_ms,
        outcome_verified=outcome_verified,
        timestamp_utc=timestamp_utc,
        schema_version=schema_version,
    )


# ---------------------------------------------------------------------------
# 1. BindingClassification / CognitiveTraceRecord / canonical_digest
# ---------------------------------------------------------------------------


class TestModelsAndDigest:
    def test_binding_classification_round_trip(self) -> None:
        bc = BindingClassification(
            constants=["mode"],
            inputs=["value"],
            transforms=["scale"],
            residual_llm_slots=1,
        )
        restored = BindingClassification.from_dict(bc.to_dict())
        assert restored == bc

    def test_binding_classification_validation(self) -> None:
        with pytest.raises(ValueError):
            BindingClassification.from_dict("not-a-mapping")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            BindingClassification(residual_llm_slots=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            BindingClassification(residual_llm_slots=-1)
        with pytest.raises(ValueError):
            BindingClassification(constants=[123])  # type: ignore[list-item]

    def test_cognitive_trace_record_round_trip(self) -> None:
        rec = _make_record(bailout_reason="range_exceeded", guard_result="bailout")
        restored = CognitiveTraceRecord.from_dict(rec.to_dict())
        assert restored == rec
        assert restored.read_set_keys == ("k1",)

    @pytest.mark.parametrize("bad_tier", ["T0", "T5", "", "t1"])
    def test_record_rejects_invalid_tier(self, bad_tier: str) -> None:
        with pytest.raises(ValueError):
            _make_record(tier=bad_tier)

    @pytest.mark.parametrize("bad_guard", ["ok", "fail", "", "PASS"])
    def test_record_rejects_invalid_guard_result(self, bad_guard: str) -> None:
        with pytest.raises(ValueError):
            _make_record(guard_result=bad_guard)

    @pytest.mark.parametrize("bad_str", ["", "   "])
    def test_record_rejects_empty_required_strings(self, bad_str: str) -> None:
        with pytest.raises(ValueError):
            _make_record(sig=bad_str)
        with pytest.raises(ValueError):
            _make_record(perception_input_hash=bad_str)
        with pytest.raises(ValueError):
            _make_record(timestamp_utc=bad_str)
        with pytest.raises(ValueError):
            _make_record(schema_version=bad_str)

    def test_record_rejects_bool_and_negative_ints(self) -> None:
        with pytest.raises(TypeError):
            _make_record(tokens_in=True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            _make_record(tokens_out=False)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            _make_record(perception_diff_bytes=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            _make_record(tokens_in=-1)
        with pytest.raises(ValueError):
            _make_record(tokens_out=-5)
        with pytest.raises(ValueError):
            _make_record(perception_diff_bytes=-1)

    @pytest.mark.parametrize("bad_ms", [math.nan, math.inf, -math.inf, -0.1])
    def test_record_rejects_non_finite_or_negative_wall_clock(self, bad_ms: float) -> None:
        with pytest.raises(ValueError):
            _make_record(wall_clock_ms=bad_ms)

    def test_record_rejects_bool_wall_clock(self) -> None:
        with pytest.raises(TypeError):
            _make_record(wall_clock_ms=True)  # type: ignore[arg-type]

    def test_canonical_digest_determinism(self) -> None:
        a = {"z": 1, "a": [2, 3], "nested": {"b": True, "a": None}}
        b = {"nested": {"a": None, "b": True}, "a": [2, 3], "z": 1}
        assert canonical_json(a) == canonical_json(b)
        assert canonical_digest(a) == canonical_digest(b)
        assert len(canonical_digest(a)) == 64


# ---------------------------------------------------------------------------
# 2. CognitiveTraceLedger
# ---------------------------------------------------------------------------


class TestCognitiveTraceLedger:
    def test_append_and_read_round_trip(self, tmp_path: Path) -> None:
        ledger = CognitiveTraceLedger(tmp_path / "traces.jsonl")
        r1 = _make_record(sig="s1", tokens_in=10)
        r2 = _make_record(sig="s2", tokens_in=20, tier="T2")
        ledger.append(r1)
        ledger.append(r2)
        assert ledger.read_records() == [r1, r2]

    def test_malformed_line_resilience(self, tmp_path: Path) -> None:
        path = tmp_path / "corrupt.jsonl"
        good = _make_record(sig="good")
        path.write_text(
            "\n".join(
                [
                    "",
                    "   ",
                    "{truncated json",
                    "[1, 2, 3]",
                    json.dumps({"trace_signature_hash": "missing-fields"}),
                    canonical_json(good.to_dict()),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        ledger = CognitiveTraceLedger(path)
        result = ledger.read_records_with_diagnostics()
        assert result.records == [good]
        assert result.skipped_lines == 3
        assert len(result.errors) == 3

    def test_observer_failure_isolation_record_safely_on_directory(
        self, tmp_path: Path
    ) -> None:
        # Passing a directory path causes opening for append to fail.
        ledger = CognitiveTraceLedger(tmp_path)
        outcome = ledger.record_safely(_make_record())
        assert outcome.recorded is False
        assert outcome.error is not None

    def test_observer_failure_isolation_observe_safely(self) -> None:
        rec = _make_record()

        def _boom(_r: CognitiveTraceRecord) -> None:
            raise RuntimeError("observer exploded")

        bad = CognitiveTraceLedger.observe_safely(_boom, rec)
        assert bad.recorded is False
        assert "RuntimeError" in (bad.error or "")

        seen: list[CognitiveTraceRecord] = []
        good = CognitiveTraceLedger.observe_safely(seen.append, rec)
        assert good.recorded is True
        assert good.error is None
        assert seen == [rec]


# ---------------------------------------------------------------------------
# 3. SpendBudgetGate
# ---------------------------------------------------------------------------


class TestSpendBudgetGate:
    def test_exact_integer_ceiling_microdollars(self) -> None:
        gate = SpendBudgetGate(max_microdollars=100, max_tokens=10_000)

        denied = gate.check_preflight(Decimal("100.0001"), 10)
        assert denied.allowed is False
        assert denied.reason == "microdollar_budget_exceeded"
        assert denied.estimated_microdollars == 101

        allowed_int = gate.check_preflight(100, 10)
        assert allowed_int.allowed is True

        allowed_dec = gate.check_preflight(Decimal("100.0"), 10)
        assert allowed_dec.allowed is True

    def test_rejects_float_bool_negative_and_non_finite(self) -> None:
        gate = SpendBudgetGate(max_microdollars=1000, max_tokens=1000)

        for bad_type in (1.5, True, False):
            with pytest.raises(TypeError):
                gate.check_preflight(bad_type, 1)  # type: ignore[arg-type]
            with pytest.raises(TypeError):
                gate.commit_spend(bad_type, 1)  # type: ignore[arg-type]

        for bad_val in (-1, Decimal("-0.01"), Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")):
            with pytest.raises(ValueError):
                gate.check_preflight(bad_val, 1)
            with pytest.raises(ValueError):
                gate.commit_spend(bad_val, 1)

    def test_cumulative_and_per_call_caps(self) -> None:
        gate = SpendBudgetGate(
            max_microdollars=200,
            max_tokens=500,
            max_per_call_microdollars=120,
            max_per_call_tokens=300,
        )
        assert gate.check_preflight(121, 10).reason == "per_call_microdollar_limit_exceeded"
        assert gate.check_preflight(10, 301).reason == "per_call_token_limit_exceeded"

        gate.commit_spend(100, 250)
        assert gate.remaining_microdollars == 100
        assert gate.remaining_tokens == 250

        assert gate.check_preflight(101, 10).reason == "microdollar_budget_exceeded"
        assert gate.check_preflight(10, 251).reason == "token_budget_exceeded"
        assert gate.check_preflight(100, 250).allowed is True


# ---------------------------------------------------------------------------
# 4. Promotion thresholds
# ---------------------------------------------------------------------------


class TestPromotionThresholds:
    def test_exact_passing_boundaries(self) -> None:
        # total_count = 5, pass_rate = 1.0, slots = 1, variants = 4
        recs_min_count = [
            _make_record(sig="min-count", read_set_keys=(f"k{i % 4}",), residual_llm_slots=1)
            for i in range(5)
        ]
        summary_min = summarize_traces(recs_min_count)["min-count"]
        assert summary_min.total_count == 5
        assert summary_min.max_residual_llm_slots == 1
        assert summary_min.unique_branch_variants == 4
        assert summary_min.tier2_promotion_eligible is True
        assert summary_min.recommended_tier == "T2"

        # pass_rate = 19/20 = 0.95 exact
        recs_95 = [
            _make_record(sig="exact-95", outcome_verified=(i < 19))
            for i in range(20)
        ]
        summary_95 = summarize_traces(recs_95)["exact-95"]
        assert summary_95.pass_rate == pytest.approx(0.95)
        assert summary_95.tier2_promotion_eligible is True

    def test_boundary_negatives(self) -> None:
        # count = 4
        recs_4 = [_make_record(sig="c4") for _ in range(4)]
        assert summarize_traces(recs_4)["c4"].tier2_promotion_eligible is False

        # pass_rate = 47/50 = 0.94
        recs_94 = [
            _make_record(sig="p94", outcome_verified=(i < 47))
            for i in range(50)
        ]
        summary_94 = summarize_traces(recs_94)["p94"]
        assert summary_94.pass_rate == pytest.approx(0.94)
        assert summary_94.tier2_promotion_eligible is False

        # slots = 2
        recs_s2 = [_make_record(sig="s2", residual_llm_slots=2) for _ in range(5)]
        assert summarize_traces(recs_s2)["s2"].tier2_promotion_eligible is False

        # unique_branch_variants = 5
        recs_v5 = [
            _make_record(sig="v5", read_set_keys=(f"k{i}",))
            for i in range(5)
        ]
        summary_v5 = summarize_traces(recs_v5)["v5"]
        assert summary_v5.unique_branch_variants == 5
        assert summary_v5.tier2_promotion_eligible is False


# ---------------------------------------------------------------------------
# 5. Demotion
# ---------------------------------------------------------------------------


class TestDemotion:
    def test_demotion_triggers_at_4_of_20(self) -> None:
        recs = [
            _make_record(
                sig="demote-yes",
                tier="T2",
                guard_result="bailout" if i < 4 else "pass",
                outcome_verified=(i >= 4),
            )
            for i in range(20)
        ]
        summary = summarize_traces(recs)["demote-yes"]
        assert summary.rolling_20_bailout_rate == pytest.approx(0.20)
        assert summary.tier2_demotion_triggered is True
        assert summary.recommended_tier == "T3"

    def test_demotion_does_not_trigger_at_3_of_20(self) -> None:
        recs = [
            _make_record(
                sig="demote-no",
                tier="T2",
                guard_result="bailout" if i < 3 else "pass",
                outcome_verified=(i >= 3),
            )
            for i in range(20)
        ]
        summary = summarize_traces(recs)["demote-no"]
        assert summary.rolling_20_bailout_rate == pytest.approx(0.15)
        assert summary.tier2_demotion_triggered is False

    def test_rolling_window_recovers_after_newer_passing_calls(self) -> None:
        bailouts = [
            _make_record(sig="recover", tier="T2", guard_result="bailout", outcome_verified=False)
            for _ in range(5)
        ]
        passes = [
            _make_record(sig="recover", tier="T2", guard_result="pass", outcome_verified=True)
            for _ in range(20)
        ]
        profiler = CognitiveProfiler()
        assert len(profiler.demotion_alerts(bailouts)) == 1
        summary = profiler.summarize(bailouts + passes)["recover"]
        assert summary.rolling_20_bailout_rate == 0.0
        assert summary.tier2_demotion_triggered is False


# ---------------------------------------------------------------------------
# 6. ReadSetMemoGraph
# ---------------------------------------------------------------------------


class TestReadSetMemoGraph:
    def test_partial_invalidation_sibling_realm_zero_recomputes(self) -> None:
        g = ReadSetMemoGraph()
        g.set_input("a", 1)
        g.set_input("b", 10)
        g.define_node("realm_a", ["a"], lambda s: s["a"] * 2)
        g.define_node("realm_b", ["b"], lambda s: s["b"] * 3)

        assert g.get("realm_a") == 2
        assert g.get("realm_b") == 30
        assert g.recompute_count("realm_a") == 1
        assert g.recompute_count("realm_b") == 1

        assert g.set_input("a", 5) is True
        assert g.get("realm_a") == 10
        assert g.get("realm_b") == 30
        assert g.recompute_count("realm_a") == 2
        assert g.recompute_count("realm_b") == 1

    def test_early_cutoff_and_backdating(self) -> None:
        g = ReadSetMemoGraph()
        g.set_input("x", 2)
        g.define_node("parity", ["x"], lambda s: s["x"] % 2)
        g.define_node("label", ["parity"], lambda s: "even" if s["parity"] == 0 else "odd")

        assert g.get("label") == "even"
        assert g.recompute_count("parity") == 1
        assert g.recompute_count("label") == 1

        # Changing x from 2 -> 4 preserves parity output digest (0).
        g.set_input("x", 4)
        assert g.get("label") == "even"
        assert g.stats("parity")["backdated_count"] >= 1
        assert g.recompute_count("label") == 1
        assert g.stats("label")["early_cutoffs"] >= 1

    def test_cycle_detection(self) -> None:
        g = ReadSetMemoGraph()
        g.set_input("seed", 1)
        with pytest.raises(ValueError):
            g.define_node("self_loop", ["self_loop"], lambda s: s["self_loop"])

        g.define_node("n1", ["seed"], lambda s: s["seed"] + 1)
        g.define_node("n2", ["n1"], lambda s: s["n1"] + 1)
        with pytest.raises(ValueError):
            g.define_node("n1", ["n2"], lambda s: s["n2"] + 1)

    def test_redefine_edge_cleanup(self) -> None:
        g = ReadSetMemoGraph()
        g.set_input("old_in", 1)
        g.set_input("new_in", 2)
        g.define_node("target", ["old_in"], lambda s: s["old_in"])
        assert g.get("target") == 1

        g.define_node("target", ["new_in"], lambda s: s["new_in"] * 10)
        assert g.get("target") == 20
        recomputes_after_redefine = g.recompute_count("target")

        g.set_input("old_in", 999)
        assert g.is_dirty("target") is False
        assert g.get("target") == 20
        assert g.recompute_count("target") == recomputes_after_redefine

    def test_identical_leaf_noop(self) -> None:
        g = ReadSetMemoGraph()
        assert g.set_input("k", {"a": 1, "b": 2}) is True
        g.define_node("n", ["k"], lambda s: s["k"]["a"] + s["k"]["b"])
        assert g.get("n") == 3
        assert g.set_input("k", {"b": 2, "a": 1}) is False
        assert g.is_dirty("n") is False
        assert g.get("n") == 3
        assert g.recompute_count("n") == 1


# ---------------------------------------------------------------------------
# 7. GuardedTrace and guard factories
# ---------------------------------------------------------------------------


class TestGuardedTrace:
    def test_all_four_guard_factories(self) -> None:
        nn = non_null_guard("v")
        assert nn.predicate({"v": 0}) is True
        assert nn.predicate({"v": None}) is False
        assert nn.predicate({}) is False

        sg_int = schema_guard("v", int)
        assert sg_int.predicate({"v": 7}) is True
        assert sg_int.predicate({"v": True}) is False
        assert sg_int.predicate({"v": "7"}) is False

        rg = range_guard("v", min_value=0, max_value=10)
        assert rg.predicate({"v": 5}) is True
        assert rg.predicate({"v": True}) is False
        assert rg.predicate({"v": -1}) is False
        assert rg.predicate({"v": 11}) is False
        assert rg.predicate({"v": math.nan}) is False

        payload = {"x": [1, 2]}
        dg = digest_guard("p", canonical_digest(payload))
        assert dg.predicate({"p": {"x": [1, 2]}}) is True
        assert dg.predicate({"p": {"x": [1, 3]}}) is False

    def test_passing_trace_uses_zero_tokens(self) -> None:
        trace = GuardedTrace(
            name="pass-trace",
            steps=[
                TraceStep(
                    name="double",
                    guards=[non_null_guard("v"), schema_guard("v", int)],
                    action=lambda s: {**s, "v": s["v"] * 2},
                )
            ],
        )
        res = trace.execute({"v": 21})
        assert res.succeeded is True
        assert res.guard_result == "pass"
        assert res.bailout is None
        assert res.tokens_used == 0
        assert res.steps_executed == 1
        assert res.final_state["v"] == 42

    def test_failing_guard_prevents_step_and_downstream_actions(self) -> None:
        side_effects: list[str] = []

        def _step1(s: dict[str, Any]) -> dict[str, Any]:
            side_effects.append("step1")
            return s

        def _step2(s: dict[str, Any]) -> dict[str, Any]:
            side_effects.append("step2")
            return s

        trace = GuardedTrace(
            name="fail-trace",
            steps=[
                TraceStep("s1", [range_guard("v", min_value=0, max_value=10)], _step1),
                TraceStep("s2", [], _step2),
            ],
        )
        res = trace.execute({"v": 99})
        assert res.succeeded is False
        assert res.guard_result == "bailout"
        assert res.steps_executed == 0
        assert side_effects == []
        assert isinstance(res.bailout, SnapBailout)
        assert res.bailout.step_index == 0
        assert res.bailout.guard_name == "range:v"
        assert res.bailout.observed == 99

    def test_guard_exception_triggers_clean_bailout(self) -> None:
        def _bad_pred(_s: dict[str, Any]) -> bool:
            raise ZeroDivisionError("oops")

        trace = GuardedTrace(
            name="exc-trace",
            steps=[
                TraceStep(
                    "s1",
                    [IRTGuard("boom", _bad_pred, "must not raise")],
                    lambda s: {**s, "ran": True},
                )
            ],
        )
        res = trace.execute({"v": 1})
        assert res.succeeded is False
        assert res.guard_result == "bailout"
        assert res.steps_executed == 0
        assert res.bailout is not None
        assert "ZeroDivisionError" in str(res.bailout.observed)

    def test_fallback_t4_escalation(self) -> None:
        trace = GuardedTrace(
            name="fallback-trace",
            steps=[
                TraceStep(
                    "s1",
                    [schema_guard("v", int)],
                    lambda s: {**s, "result": s["v"]},
                )
            ],
        )
        res = trace.execute(
            {"v": True},
            fallback_t4=lambda b: {"recovered": True, "guard": b.guard_name},
            fallback_tokens=250,
        )
        assert res.succeeded is True
        assert res.guard_result == "bailout"
        assert res.tokens_used == 250
        assert res.final_state == {"recovered": True, "guard": "schema:v"}


# ---------------------------------------------------------------------------
# 8. run_stack_descent_ablation
# ---------------------------------------------------------------------------


class TestStackDescentAblation:
    def test_ablation_deterministic_and_thresholds(self, tmp_path: Path) -> None:
        ledger_a = tmp_path / "ablation_a.jsonl"
        ledger_b = tmp_path / "ablation_b.jsonl"
        report_a = run_stack_descent_ablation(ledger_path=ledger_a, seed=42)
        report_b = run_stack_descent_ablation(ledger_path=ledger_b, seed=42)

        assert ledger_a.exists() and ledger_a.stat().st_size > 0
        assert report_a.c2_id_token_reduction_pct == report_b.c2_id_token_reduction_pct
        assert report_a.c2_vs_c3_ood_accuracy_delta == report_b.c2_vs_c3_ood_accuracy_delta
        assert report_a.c2_ood_bailout_rate == report_b.c2_ood_bailout_rate
        assert report_a.c2_id_bailout_rate == report_b.c2_id_bailout_rate

        assert report_a.c2_id_token_reduction_pct >= 50.0
        assert report_a.c2_vs_c3_ood_accuracy_delta >= 0.15
        assert report_a.c2_ood_bailout_rate > 0.0
        assert report_a.c2_id_bailout_rate < 0.10
        assert report_a.passed is True

    def test_ablation_detects_wrong_guarded_trace_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fractalpus.smartscripts import _primitives as prim

        orig_execute = prim.GuardedTrace.execute

        def _corrupt_execute(self: GuardedTrace, initial_state: dict[str, Any], *args: Any, **kwargs: Any):
            res = orig_execute(self, initial_state, *args, **kwargs)
            if self.name == "scale_fast_path" and res.guard_result == "pass":
                bad_state = dict(res.final_state)
                bad_state["result"] = -999999
                return prim.TraceExecutionResult(
                    succeeded=res.succeeded,
                    final_state=bad_state,
                    steps_executed=res.steps_executed,
                    guard_result=res.guard_result,
                    bailout=res.bailout,
                    tokens_used=res.tokens_used,
                    wall_clock_ms=res.wall_clock_ms,
                )
            return res

        monkeypatch.setattr(prim.GuardedTrace, "execute", _corrupt_execute)
        report = run_stack_descent_ablation(ledger_path=tmp_path / "corrupt_ablation.jsonl", seed=42)
        assert report.c2_guarded_jit.id_accuracy == 0.0


# ---------------------------------------------------------------------------
# 9. Astra Audit Regression Tests (M1 1-Pass Fixes)
# ---------------------------------------------------------------------------


class TestAstraAuditRegressions:
    def test_snap_captures_unmutated_state_when_predicate_and_observer_mutate(self) -> None:
        def _mutating_pred(s: dict[str, Any]) -> bool:
            s["x"] = 2
            s["y"] = 3
            return False

        def _mutating_obs(s: dict[str, Any]) -> Any:
            s["x"] = 99
            s["z"] = "mutated"
            return s["x"]

        trace = GuardedTrace(
            name="mutate-guard",
            steps=[
                TraceStep(
                    "s1",
                    [IRTGuard("mut", _mutating_pred, "must not mutate", observe_fn=_mutating_obs)],
                    lambda s: s,
                )
            ],
        )
        seen_by_fallback: list[dict[str, Any]] = []

        def _fallback(b: SnapBailout) -> dict[str, Any]:
            seen_by_fallback.append(b.snapshot_state)
            return {"recovered": True, "snap": b.snapshot_state}

        res = trace.execute({"x": 1}, fallback_t4=_fallback, fallback_tokens=10)
        assert res.guard_result == "bailout"
        assert res.bailout is not None
        assert res.bailout.snapshot_state == {"x": 1}
        assert seen_by_fallback == [{"x": 1}]
        assert res.final_state == {"recovered": True, "snap": {"x": 1}}

    def test_observer_generator_and_broken_exc_str_do_not_escape(self, tmp_path: Path) -> None:
        # 1) observe_fn returning an uncopyable generator does not break bailout or fallback_t4.
        trace = GuardedTrace(
            name="gen-obs",
            steps=[
                TraceStep(
                    "s1",
                    [
                        IRTGuard(
                            "fail_gen",
                            lambda _s: False,
                            "always fail",
                            observe_fn=lambda _s: (x for x in range(3)),
                        )
                    ],
                    lambda s: s,
                )
            ],
        )
        res = trace.execute(
            {"x": 1},
            fallback_t4=lambda b: {"ok": True, "snap": b.snapshot_state},
            fallback_tokens=5,
        )
        assert res.succeeded is True
        assert res.guard_result == "bailout"
        assert res.bailout is not None
        assert res.bailout.snapshot_state == {"x": 1}
        assert isinstance(res.bailout.observed, str)
        assert res.final_state == {"ok": True, "snap": {"x": 1}}

        # 2) Exception whose __str__ raises does not escape record_safely, observe_safely, or GuardedTrace.
        class _BrokenStrError(RuntimeError):
            def __str__(self) -> str:
                raise RuntimeError("str exploded")

        ledger = CognitiveTraceLedger(tmp_path)  # directory path forces append error
        rec = _make_record()
        obs_out = CognitiveTraceLedger.observe_safely(
            lambda _r: (_ for _ in ()).throw(_BrokenStrError("inner")),
            rec,
        )
        assert obs_out.recorded is False
        assert "_BrokenStrError" in (obs_out.error or "")

        def _broken_append(_rec: CognitiveTraceRecord) -> None:
            raise _BrokenStrError("append boom")

        ledger.append = _broken_append  # type: ignore[method-assign]
        rec_out = ledger.record_safely(rec)
        assert rec_out.recorded is False
        assert "_BrokenStrError" in (rec_out.error or "")

        def _broken_pred(_s: dict[str, Any]) -> bool:
            raise _BrokenStrError("pred boom")

        exc_trace = GuardedTrace(
            name="broken-exc",
            steps=[TraceStep("s1", [IRTGuard("g", _broken_pred, "ok")], lambda s: s)],
        )
        exc_res = exc_trace.execute({"x": 1})
        assert exc_res.guard_result == "bailout"
        assert exc_res.bailout is not None
        assert "_BrokenStrError" in str(exc_res.bailout.observed)

    def test_range_guard_rejects_non_finite_and_invalid_bounds(self) -> None:
        for kwargs in (
            {"max_value": float("nan")},
            {"min_value": float("nan")},
            {"max_value": float("inf")},
            {"min_value": float("-inf")},
            {"min_value": 10, "max_value": 5},
        ):
            with pytest.raises(ValueError):
                range_guard("x", **kwargs)

        with pytest.raises(TypeError):
            range_guard("x", min_value=True)  # type: ignore[arg-type]

        rg = range_guard("x", min_value=0, max_value=10)
        assert rg.predicate({"x": float("nan")}) is False
        assert rg.predicate({"x": float("inf")}) is False
        assert rg.predicate({"x": float("-inf")}) is False

        ran = False

        def _action(s: dict[str, Any]) -> dict[str, Any]:
            nonlocal ran
            ran = True
            return s

        trace = GuardedTrace("rg-trace", [TraceStep("s1", [rg], _action)])
        assert trace.execute({"x": float("nan")}).guard_result == "bailout"
        assert ran is False

    def test_typed_canonical_digest_prevents_salsa_collisions(self) -> None:
        assert canonical_digest({1: 5}) != canonical_digest({"1": 5})
        assert canonical_digest(True) != canonical_digest(1)
        assert canonical_digest((1, 2)) != canonical_digest([1, 2])

        g = ReadSetMemoGraph()
        g.set_input("raw", {1: 5})
        g.define_node("mid", ["raw"], lambda snap: snap["raw"])
        g.define_node("down", ["mid"], lambda snap: snap["mid"].get(1, 0))

        assert g.get("down") == 5
        assert g.recompute_count("down") == 1

        # Changing int key 1 -> str key "1" MUST NOT collide or trigger false early-cutoff.
        assert g.set_input("raw", {"1": 5}) is True
        assert g.get("down") == 0
        assert g.recompute_count("down") == 2
