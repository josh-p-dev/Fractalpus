"""Behavioral unit tests for SmartScriptTierRouter and CanonicalRouter wiring."""

from __future__ import annotations

import pytest

from fractalpus.routing.canonical_router import build_default_router
from fractalpus.routing.smartscript_tier_router import (
    GEAR_S0,
    GEAR_S1,
    GEAR_S2,
    GEAR_S2_5,
    MODEL_SLUG_HARNESS_DEFAULT,
    TIER_S0,
    TIER_S1,
    TIER_S2,
    TIER_S2_5,
    AntiFlatteningError,
    SmartScriptTaskSpec,
    SmartScriptTierReceipt,
    SmartScriptTierRouter,
    TierAvailabilitySignal,
    assert_model_not_banned,
)


def test_deterministic_s0_selection() -> None:
    router = SmartScriptTierRouter()
    task = SmartScriptTaskSpec(task_id="det-001")
    receipt = router.select_tier(task)

    assert isinstance(receipt, SmartScriptTierReceipt)
    assert receipt.task_id == "det-001"
    assert receipt.tier_selected == TIER_S0
    assert receipt.model_slug == ""
    assert receipt.gear_chain == (GEAR_S0,)
    assert receipt.confidence == pytest.approx(1.0)
    assert receipt.fallback_reason == ""
    assert receipt.provenance_honest is True
    assert receipt.anti_flattening_violation is False
    assert receipt.tiers_skipped == ()


@pytest.mark.parametrize(
    "flags",
    [
        {"requires_semantic": True},
        {"requires_reasoning": True},
        {"requires_multi_step_harness": True},
    ],
)
def test_anti_flattening_strict_raises(flags: dict[str, bool]) -> None:
    router = SmartScriptTierRouter()
    task = SmartScriptTaskSpec(
        task_id="af-strict",
        claimed_shell_only_zero_cost=True,
        strict_anti_flattening=True,
        **flags,
    )
    with pytest.raises(AntiFlatteningError):
        router.select_tier(task)


def test_anti_flattening_non_strict_flags_and_escalates() -> None:
    router = SmartScriptTierRouter()
    task = SmartScriptTaskSpec(
        task_id="af-nonstrict",
        requires_semantic=True,
        claimed_shell_only_zero_cost=True,
        strict_anti_flattening=False,
    )
    receipt = router.select_tier(task)

    assert receipt.anti_flattening_violation is True
    assert receipt.provenance_honest is False
    assert receipt.tier_selected == TIER_S1
    assert receipt.gear_chain == (GEAR_S1,)
    assert receipt.model_slug != ""


def test_escalation_s1_to_s2_on_low_confidence() -> None:
    router = SmartScriptTierRouter()
    task = SmartScriptTaskSpec(
        task_id="esc-s1-s2",
        requires_semantic=True,
        min_confidence=0.70,
    )
    receipt = router.select_tier(task, s1_confidence=0.45, s2_confidence=0.82)

    assert receipt.tier_selected == TIER_S2
    assert receipt.gear_chain == (GEAR_S1, GEAR_S2)
    assert receipt.confidence == pytest.approx(0.82)
    assert receipt.provenance_honest is True
    assert "S1 confidence" in receipt.fallback_reason


def test_escalation_s1_to_s2_to_s2_5_on_low_confidence() -> None:
    router = SmartScriptTierRouter()
    task = SmartScriptTaskSpec(
        task_id="esc-full",
        requires_semantic=True,
        min_confidence=0.75,
    )
    receipt = router.select_tier(task, s1_confidence=0.30, s2_confidence=0.50)

    assert receipt.tier_selected == TIER_S2_5
    assert receipt.model_slug == MODEL_SLUG_HARNESS_DEFAULT
    assert receipt.gear_chain == (GEAR_S1, GEAR_S2, GEAR_S2_5)
    assert receipt.provenance_honest is True


def test_direct_minimum_tier_entry() -> None:
    router = SmartScriptTierRouter()

    reasoning_receipt = router.select_tier(
        SmartScriptTaskSpec(task_id="min-s2", requires_reasoning=True)
    )
    assert reasoning_receipt.tier_selected == TIER_S2
    assert reasoning_receipt.gear_chain == (GEAR_S2,)

    harness_receipt = router.select_tier(
        SmartScriptTaskSpec(task_id="min-s25", requires_multi_step_harness=True)
    )
    assert harness_receipt.tier_selected == TIER_S2_5
    assert harness_receipt.gear_chain == (GEAR_S2_5,)


@pytest.mark.parametrize(
    ("kwargs",),
    [
        ({"requires_semantic": True, "preferred_s1_model": "claude-3-opus"},),
        ({"requires_reasoning": True, "preferred_s2_model": "claude-3-opus"},),
        ({"requires_multi_step_harness": True, "preferred_s2_5_model": "claude-3-opus"},),
    ],
)
def test_banned_model_rejected_fail_closed(kwargs: dict[str, object]) -> None:
    router = SmartScriptTierRouter()
    task = SmartScriptTaskSpec(task_id="banned-001", **kwargs)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        router.select_tier(task)


def test_assert_model_not_banned_helper() -> None:
    with pytest.raises(ValueError):
        assert_model_not_banned("claude-3-opus", context="unit-test")


def test_fallback_on_unavailable_and_429_rate_limited_tiers() -> None:
    router = SmartScriptTierRouter()
    task = SmartScriptTaskSpec(task_id="fb-429", requires_semantic=True)
    signals = {
        TIER_S1: TierAvailabilitySignal(
            tier=TIER_S1,
            available=False,
            error_reason="offline",
        ),
        TIER_S2: TierAvailabilitySignal(
            tier=TIER_S2,
            available=True,
            rate_limited=True,
            retry_after_seconds=12.5,
            error_reason="429 too many requests",
        ),
    }
    receipt = router.select_tier(task, signals=signals)

    assert receipt.tier_selected == TIER_S2_5
    assert TIER_S1 in receipt.tiers_skipped
    assert TIER_S2 in receipt.tiers_skipped
    assert receipt.retry_after_seconds == pytest.approx(12.5)
    assert receipt.fallback_reason != ""


def test_all_escalated_tiers_exhausted_returns_dishonest_s0_fallback() -> None:
    router = SmartScriptTierRouter()
    task = SmartScriptTaskSpec(task_id="exhausted-001", requires_semantic=True)
    signals = {
        TIER_S1: TierAvailabilitySignal(
            tier=TIER_S1,
            available=False,
            error_reason="down",
        ),
        TIER_S2: TierAvailabilitySignal(
            tier=TIER_S2,
            available=True,
            rate_limited=True,
            retry_after_seconds=30.0,
            error_reason="429",
        ),
        TIER_S2_5: TierAvailabilitySignal(
            tier=TIER_S2_5,
            available=False,
            error_reason="capacity exhausted",
        ),
    }
    receipt = router.select_tier(task, signals=signals)

    assert receipt.tier_selected == TIER_S0
    assert receipt.model_slug == ""
    assert receipt.provenance_honest is False
    assert set(receipt.tiers_skipped) == {TIER_S1, TIER_S2, TIER_S2_5}
    assert receipt.retry_after_seconds == pytest.approx(30.0)
    assert receipt.fallback_reason != ""


def test_canonical_router_wiring_integration() -> None:
    router = build_default_router()

    det_receipt = router.route_smartscript_tier(SmartScriptTaskSpec(task_id="wire-s0"))
    assert isinstance(det_receipt, SmartScriptTierReceipt)
    assert det_receipt.tier_selected == TIER_S0
    assert det_receipt.provenance_honest is True

    esc_receipt = router.route_smartscript_tier(
        SmartScriptTaskSpec(task_id="wire-esc", requires_semantic=True, min_confidence=0.80),
        s1_confidence=0.40,
        s2_confidence=0.55,
    )
    assert isinstance(esc_receipt, SmartScriptTierReceipt)
    assert esc_receipt.tier_selected == TIER_S2_5
    assert esc_receipt.gear_chain == (GEAR_S1, GEAR_S2, GEAR_S2_5)
    assert esc_receipt.provenance_honest is True
