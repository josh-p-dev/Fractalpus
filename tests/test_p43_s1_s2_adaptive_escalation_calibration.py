"""Behavioral tests for P43-3 (#5261): Live S1 <-> S2 Adaptive Escalation Calibration.

Verifies:
1. AdaptiveEscalationCalibrator online threshold updates, Brier/regret tracking,
   and atomic state persistence.
2. Distribution-shift detection & adaptation (tightening act_threshold above
   overconfident S1 predictions and bounding further regret), plus "hold"
   outcome on high semantic ambiguity.
3. Honest hosted-Jev receipt fields (hosted_api=True, HOSTED_JEV_ENDPOINT,
   HOSTED_JEV_MODEL_ID, MODEL_SLUG_JEV_1_16_0, positive cost_usd) and ZERO caps
   (daily_budget_usd=None, max_tokens=None, provider_sort="price").
4. Real live entrypoint S2FloorArbitrageActivator.dispatch(...) & scorecard().
5. Real live entrypoint SpeculativeCascadeRouter.route(...) & record_s1_outcome(...).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.routing._model_slugs import MODEL_SLUG_JEV_1_16_0
from fractalpus.routing.s2_floor_arbitrage import (
    AdaptiveEscalationCalibrator,
    CalibrationOutcomeReceipt,
    EscalationCalibrationDecision,
    S2FloorArbitrageActivator,
)
from fractalpus.routing.speculative_cascade.receipts import (
    SUBSTRATE_DEEPSEEK_S2A,
    SUBSTRATE_GEMINI_S2B,
    SUBSTRATE_JEV_S1,
    CascadeRequest,
)
from fractalpus.routing.speculative_cascade.router import SpeculativeCascadeRouter
from fractalpus.routing.subscription_arbitrage import (
    OPENROUTER_FLOOR_MODEL_ID,
    OPENROUTER_PROVIDER_SORT,
)
from fractalpus.routing.thompson_bandit import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)


def _positive_jev_cost() -> float:
    cost = estimate_hosted_jev_cost_usd(input_tokens=512, output_tokens=128)
    return float(cost) if cost and cost > 0.0 else 0.0005


# ---------------------------------------------------------------------------
# 1. AdaptiveEscalationCalibrator online threshold updates & persistence
# ---------------------------------------------------------------------------


def test_calibrator_overconfident_errors_raise_threshold_brier_and_regret(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "calibration_state.json"
    cal = AdaptiveEscalationCalibrator(act_threshold=0.80, state_path=state_path)
    initial_threshold = cal.act_threshold

    for _ in range(5):
        snap = cal.record_outcome(
            CalibrationOutcomeReceipt(
                predicted_confidence=0.90,
                actual_correct=False,
                action_taken="act",
                s1_cost_usd=_positive_jev_cost(),
                workload="smartscript_summarization",
            )
        )

    assert snap["act_threshold"] > initial_threshold
    assert snap["brier_score"] > 0.5
    assert snap["cumulative_regret"] > 0.0
    assert snap["sample_count"] >= 5


def test_calibrator_well_calibrated_successes_lower_brier_and_relax_threshold(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "calibration_state.json"
    cal = AdaptiveEscalationCalibrator(act_threshold=0.92, state_path=state_path)

    # Seed with one error so Brier score starts elevated, then feed accurate successes.
    err_snap = cal.record_outcome(
        CalibrationOutcomeReceipt(
            predicted_confidence=0.90,
            actual_correct=False,
            action_taken="act",
            s1_cost_usd=_positive_jev_cost(),
        )
    )
    elevated_brier = err_snap["brier_score"]
    elevated_threshold = err_snap["act_threshold"]

    latest = err_snap
    for _ in range(25):
        latest = cal.record_outcome(
            CalibrationOutcomeReceipt(
                predicted_confidence=0.95,
                actual_correct=True,
                action_taken="act",
                s1_cost_usd=_positive_jev_cost(),
            )
        )

    assert latest["brier_score"] < elevated_brier
    assert latest["act_threshold"] < elevated_threshold
    assert 0.55 <= latest["act_threshold"] <= 0.98
    assert latest["hold_threshold"] <= latest["act_threshold"] - 0.05


def test_calibrator_persists_and_reloads_state(tmp_path: Path) -> None:
    state_path = tmp_path / "persisted_cal.json"
    cal1 = AdaptiveEscalationCalibrator(act_threshold=0.80, state_path=state_path)

    for _ in range(4):
        cal1.record_outcome(
            CalibrationOutcomeReceipt(
                predicted_confidence=0.88,
                actual_correct=False,
                action_taken="act",
                s1_cost_usd=_positive_jev_cost(),
            )
        )
    snap1 = cal1.snapshot()
    assert state_path.is_file()

    cal2 = AdaptiveEscalationCalibrator(state_path=state_path)
    snap2 = cal2.snapshot()

    assert snap2["act_threshold"] == pytest.approx(snap1["act_threshold"])
    assert snap2["hold_threshold"] == pytest.approx(snap1["hold_threshold"])
    assert snap2["brier_score"] == pytest.approx(snap1["brier_score"])
    assert snap2["cumulative_regret"] == pytest.approx(snap1["cumulative_regret"])
    assert snap2["sample_count"] == snap1["sample_count"]


# ---------------------------------------------------------------------------
# 2. Distribution-shift adaptation, regret bounding & "hold" on ambiguity
# ---------------------------------------------------------------------------


def test_calibrator_detects_distribution_shift_and_transitions_act_to_escalate(
    tmp_path: Path,
) -> None:
    cal = AdaptiveEscalationCalibrator(
        act_threshold=0.80,
        state_path=tmp_path / "shift_cal.json",
    )

    before = cal.evaluate(0.85, semantic_ambiguity=0.1)
    assert isinstance(before, EscalationCalibrationDecision)
    assert before.outcome == "act"
    assert before.shift_detected is False

    # Simulate distribution shift: S1 stays ~0.85 confident but actual_correct drops to False.
    for _ in range(8):
        cal.record_outcome(
            CalibrationOutcomeReceipt(
                predicted_confidence=0.85,
                actual_correct=False,
                action_taken="act",
                s1_cost_usd=_positive_jev_cost(),
            )
        )

    after = cal.evaluate(0.85, semantic_ambiguity=0.1)
    assert after.shift_detected is True
    assert after.act_threshold > 0.85
    assert after.outcome == "escalate"

    # Once escalated instead of acting wrongly, additional regret per step is bounded
    # (only small s2_cost_usd if unnecessary, rather than full wrong-act penalty).
    regret_before_escalate = cal.snapshot()["cumulative_regret"]
    cal.record_outcome(
        CalibrationOutcomeReceipt(
            predicted_confidence=0.85,
            actual_correct=False,
            action_taken="escalate",
            s1_cost_usd=_positive_jev_cost(),
            s2_cost_usd=0.0002,
        )
    )
    regret_after_escalate = cal.snapshot()["cumulative_regret"]
    assert regret_after_escalate == pytest.approx(regret_before_escalate)


def test_calibrator_holds_on_high_semantic_ambiguity(tmp_path: Path) -> None:
    cal = AdaptiveEscalationCalibrator(state_path=tmp_path / "hold_cal.json")
    decision = cal.evaluate(0.95, semantic_ambiguity=0.75)
    assert decision.outcome == "hold"
    assert decision.daily_budget_usd is None
    assert decision.max_tokens is None


# ---------------------------------------------------------------------------
# 3. Honest hosted-Jev receipt fields & ZERO caps
# ---------------------------------------------------------------------------


def test_honest_hosted_jev_receipt_and_zero_caps(tmp_path: Path) -> None:
    s1_cost = _positive_jev_cost()
    receipt = CalibrationOutcomeReceipt(
        predicted_confidence=0.91,
        actual_correct=True,
        action_taken="act",
        s1_cost_usd=s1_cost,
    )
    receipt_dict = receipt.to_dict()
    assert receipt_dict["hosted_api"] is True
    assert receipt_dict["endpoint"] == HOSTED_JEV_ENDPOINT
    assert receipt_dict["model_id"] == HOSTED_JEV_MODEL_ID
    assert receipt_dict["s1_cost_usd"] > 0.0

    cal = AdaptiveEscalationCalibrator(state_path=tmp_path / "honest_cal.json")
    cal.record_outcome(receipt)
    snap = cal.snapshot()
    assert snap["s1_hosted_api"] is True
    assert snap["s1_endpoint"] == HOSTED_JEV_ENDPOINT
    assert snap["s1_model_id"] == HOSTED_JEV_MODEL_ID
    assert snap["s1_model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert snap["s2_model_slug"] == OPENROUTER_FLOOR_MODEL_ID
    assert snap["s2_provider_sort"] == "price"
    assert snap["s2_provider_sort"] == OPENROUTER_PROVIDER_SORT
    assert snap["daily_budget_usd"] is None
    assert snap["max_tokens"] is None

    decision = cal.evaluate(0.91)
    dec_dict = decision.to_dict()
    assert dec_dict["s1_hosted_api"] is True
    assert dec_dict["s1_endpoint"] == HOSTED_JEV_ENDPOINT
    assert dec_dict["s1_model_id"] == HOSTED_JEV_MODEL_ID
    assert dec_dict["s2_provider_sort"] == "price"
    assert dec_dict["daily_budget_usd"] is None
    assert dec_dict["max_tokens"] is None


# ---------------------------------------------------------------------------
# 4. Live entrypoint: S2FloorArbitrageActivator.dispatch(...) & scorecard()
# ---------------------------------------------------------------------------


def test_s2_floor_activator_dispatch_act_hold_escalate_and_scorecard(
    tmp_path: Path,
) -> None:
    cal = AdaptiveEscalationCalibrator(
        act_threshold=0.80,
        state_path=tmp_path / "activator_cal.json",
    )
    activator = S2FloorArbitrageActivator(
        repo_root=tmp_path,
        cache_dir=tmp_path / "s2_cache",
        receipts_path=tmp_path / "s2_receipts.jsonl",
        model_slug=OPENROUTER_FLOOR_MODEL_ID,
        calibrator=cal,
    )

    # (a) High S1 confidence -> "act" at hosted Jev S1
    act_res = activator.dispatch(
        "smartscript_summarization",
        "Summarize this deterministic build log.",
        s1_confidence=0.92,
        semantic_ambiguity=0.1,
    )
    assert act_res["routed"] is True
    assert act_res["escalated_to_s2"] is False
    assert act_res["outcome"] == "act"
    assert act_res["receipt"]["hosted_api"] is True
    assert act_res["receipt"]["endpoint"] == HOSTED_JEV_ENDPOINT
    assert act_res["receipt"]["model"] == HOSTED_JEV_MODEL_ID
    assert act_res["receipt"]["cost_usd"] > 0.0
    assert act_res["receipt"]["daily_budget_usd"] is None
    assert act_res["receipt"]["max_tokens"] is None
    assert act_res["calibration_decision"]["outcome"] == "act"

    # (b) High semantic ambiguity -> "hold"
    hold_res = activator.dispatch(
        "smartscript_summarization",
        "Ambiguous instruction with conflicting constraints.",
        s1_confidence=0.90,
        semantic_ambiguity=0.80,
    )
    assert hold_res["routed"] is False
    assert hold_res["escalated_to_s2"] is False
    assert hold_res["outcome"] == "hold"
    assert hold_res["calibration_decision"]["outcome"] == "hold"
    assert hold_res["receipt"]["hosted_api"] is True
    assert hold_res["receipt"]["cost_usd"] > 0.0

    # (c) Below-threshold S1 confidence -> "escalate" to S2 :floor (cache miss then hit)
    calls: list[tuple[str, str]] = []

    def _fake_s2_executor(model_slug: str, prompt: str) -> str:
        calls.append((model_slug, prompt))
        return f"escalated-summary:{prompt[:20]}"

    prompt_s2 = "Compress multi-stage CI failure trace for root-cause triage."
    esc_miss = activator.dispatch(
        "log_compression",
        prompt_s2,
        executor=_fake_s2_executor,
        s1_confidence=0.60,
        semantic_ambiguity=0.2,
    )
    assert esc_miss["routed"] is True
    assert esc_miss["escalated_to_s2"] is True
    assert esc_miss["outcome"] == "escalate"
    assert esc_miss["cache_hit"] is False
    assert esc_miss["provider_sort"] == "price"
    assert esc_miss["receipt"]["provider_sort"] == "price"
    assert esc_miss["receipt"]["daily_budget_usd"] is None
    assert esc_miss["receipt"]["max_tokens"] is None
    assert esc_miss["calibration_decision"]["outcome"] == "escalate"
    assert len(calls) == 1

    esc_hit = activator.dispatch(
        "log_compression",
        prompt_s2,
        executor=_fake_s2_executor,
        s1_confidence=0.60,
        semantic_ambiguity=0.2,
    )
    assert esc_hit["routed"] is True
    assert esc_hit["escalated_to_s2"] is True
    assert esc_hit["outcome"] == "escalate"
    assert esc_hit["cache_hit"] is True
    assert esc_hit["cache_key"] == esc_miss["cache_key"]
    assert esc_hit["receipt"]["provider_sort"] == "price"
    assert esc_hit["receipt"]["daily_budget_usd"] is None
    assert esc_hit["receipt"]["max_tokens"] is None
    assert len(calls) == 1  # Executor not re-invoked on SHA-256 cache hit

    card = activator.scorecard()
    assert card["provider_sort"] == "price"
    assert card["daily_budget_usd"] is None
    assert card["max_tokens"] is None
    assert isinstance(card["calibration"], dict)
    assert card["calibration"]["s1_model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert card["calibration"]["s1_hosted_api"] is True


# ---------------------------------------------------------------------------
# 5. Live entrypoint: SpeculativeCascadeRouter.route(...) & record_s1_outcome(...)
# ---------------------------------------------------------------------------


def test_speculative_cascade_router_adapts_s1_to_s2a_and_preserves_high_risk(
    tmp_path: Path,
) -> None:
    cal = AdaptiveEscalationCalibrator(
        act_threshold=0.80,
        state_path=tmp_path / "router_cal.json",
    )
    s2a_calls: list[str] = []

    def _s2a_handler(req: CascadeRequest) -> dict[str, object]:
        s2a_calls.append(req.task_id)
        return {
            "resolved": True,
            "quality_score": 0.91,
            "input_tokens": 400,
            "output_tokens": 120,
            "output": {"summary": f"s2a:{req.prompt[:24]}"},
        }

    router = SpeculativeCascadeRouter(
        meter_path=tmp_path / "pareto_meter.jsonl",
        cache_dir=tmp_path / "s2a_cache",
        calibrator=cal,
        s2a_handler=_s2a_handler,
    )

    low_amb_req = CascadeRequest(
        task_id="p43-s1-initial",
        prompt="Classify routine lint warning in a single utility file.",
        risk_tier="low",
        semantic_ambiguity=0.15,
        deterministic_rule_match=False,
    )

    # Initially resolves at jev_s1 ("act") with honest hosted-Jev telemetry & calibration detail.
    res1 = router.route(low_amb_req)
    assert res1.ok is True
    assert res1.entry.selected_substrate == SUBSTRATE_JEV_S1
    assert res1.entry.final_outcome == "act"
    assert res1.entry.hosted_api is True
    assert res1.entry.cost_usd > 0.0
    assert res1.entry.daily_budget_usd is None
    s1_hops = [h for h in res1.hops if h.substrate_id == SUBSTRATE_JEV_S1]
    assert len(s1_hops) >= 1
    assert s1_hops[0].hosted_api is True
    assert s1_hops[0].endpoint == HOSTED_JEV_ENDPOINT
    assert s1_hops[0].model_id == HOSTED_JEV_MODEL_ID
    assert s1_hops[0].cost_usd > 0.0
    assert isinstance(s1_hops[0].detail.get("calibration"), dict)
    assert s1_hops[0].detail["calibration"]["outcome"] == "act"

    # Record overconfident S1 errors (distribution shift) via router.record_s1_outcome(...)
    for _ in range(10):
        snap = router.record_s1_outcome(
            predicted_confidence=0.92,
            actual_correct=False,
            action_taken="act",
        )
    assert snap["shift_detected"] is True
    assert snap["act_threshold"] > 0.92

    # Same request now adapts and escalates from jev_s1 to deepseek_s2a (OpenRouter :floor, sort=price)
    res2 = router.route(
        CascadeRequest(
            task_id="p43-s2a-miss",
            prompt=low_amb_req.prompt,
            risk_tier="low",
            semantic_ambiguity=0.15,
            deterministic_rule_match=False,
        )
    )
    assert res2.ok is True
    assert res2.entry.selected_substrate == SUBSTRATE_DEEPSEEK_S2A
    assert res2.entry.provider_sort == "price"
    assert res2.entry.cache_hit is False
    assert res2.entry.cache_key_sha256 is not None
    assert res2.entry.daily_budget_usd is None
    assert len(s2a_calls) == 1

    # Second identical request hits SHA-256 disk cache without re-invoking s2a_handler.
    res3 = router.route(
        CascadeRequest(
            task_id="p43-s2a-hit",
            prompt=low_amb_req.prompt,
            risk_tier="low",
            semantic_ambiguity=0.15,
            deterministic_rule_match=False,
        )
    )
    assert res3.ok is True
    assert res3.entry.selected_substrate == SUBSTRATE_DEEPSEEK_S2A
    assert res3.entry.cache_hit is True
    assert res3.entry.cache_key_sha256 == res2.entry.cache_key_sha256
    assert res3.entry.provider_sort == "price"
    assert len(s2a_calls) == 1

    # High-risk request still fails closed / escalates to gemini_s2b.
    high_risk_req = CascadeRequest(
        task_id="p43-high-risk",
        prompt="Modify authentication and cross-subsystem security boundary.",
        risk_tier="high",
        semantic_ambiguity=0.10,
        deterministic_rule_match=False,
    )
    res_high = router.route(high_risk_req)
    assert res_high.entry.selected_substrate == SUBSTRATE_GEMINI_S2B
