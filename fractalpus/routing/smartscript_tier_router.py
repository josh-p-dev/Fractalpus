"""SmartScript Tier Router (S0 -> S1 -> S2 -> S2.5).

Pure Python 3.10+ stdlib. Enforces fail-closed banned-model checks,
anti-flattening provenance honesty, and confidence / availability / 429
escalation across SmartScript execution gears without invented concurrency caps.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from fractalpus._paths import load_plugin_script
from fractalpus.routing._model_slugs import (
    MODEL_SLUG_GEMINI_4_NEON_HIGH,
    MODEL_SLUG_JEV_1_16_0,
)

_config_loader = load_plugin_script("config_loader")

MODEL_SLUG_DEEPSEEK_FLOOR: str = str(
    getattr(
        _config_loader,
        "MODEL_SLUG_DEEPSEEK_FLOOR",
        "deepseek/deepseek-v4.1-flash-1214:floor",
    )
)
MODEL_SLUG_HARNESS_DEFAULT: str = MODEL_SLUG_GEMINI_4_NEON_HIGH

TIER_S0 = "S0"
TIER_S1 = "S1"
TIER_S2 = "S2"
TIER_S2_5 = "S2.5"
TIER_ORDER: tuple[str, ...] = (TIER_S0, TIER_S1, TIER_S2, TIER_S2_5)

GEAR_S0 = "gear_0_deterministic"
GEAR_S1 = "gear_1_jev_system1"
GEAR_S2 = "gear_2_deepseek_floor"
GEAR_S2_5 = "gear_2_5_ephemeral_harness"

_ESCALATION_LADDER: tuple[str, ...] = (TIER_S1, TIER_S2, TIER_S2_5)
_TIER_TO_GEAR: dict[str, str] = {
    TIER_S0: GEAR_S0,
    TIER_S1: GEAR_S1,
    TIER_S2: GEAR_S2,
    TIER_S2_5: GEAR_S2_5,
}


class AntiFlatteningError(ValueError):
    """Raised when a semantic/reasoning/harness task falsely claims zero-cost S0."""


def assert_model_not_banned(
    model: str,
    *,
    cfg: Mapping[str, Any] | None = None,
    context: str = "",
) -> None:
    """Fail-closed guard verifying *model* is not banned by config_loader policy."""
    if not isinstance(model, str) or not model.strip():
        label = f" ({context})" if context else ""
        raise ValueError(f"Empty or invalid model slug{label}")
    banned, matched = _config_loader.is_model_banned(
        model,
        cfg=dict(cfg) if cfg is not None else None,
    )
    if banned:
        label = f" for {context}" if context else ""
        raise ValueError(
            f"Model {model!r} is banned by Fractalpus policy (matched {matched!r}){label}"
        )


@dataclass(frozen=True)
class TierAvailabilitySignal:
    """Runtime availability, 429 rate-limit, and confidence signal for a tier."""

    tier: str
    available: bool = True
    rate_limited: bool = False
    retry_after_seconds: float | None = None
    confidence: float | None = None
    error_reason: str = ""


@dataclass(frozen=True)
class SmartScriptTaskSpec:
    """Task requirements and routing preferences for SmartScript tier selection."""

    task_id: str
    requires_semantic: bool = False
    requires_reasoning: bool = False
    requires_multi_step_harness: bool = False
    claimed_shell_only_zero_cost: bool = False
    min_confidence: float = 0.70
    preferred_s1_model: str | None = None
    preferred_s2_model: str | None = None
    preferred_s2_5_model: str | None = None
    strict_anti_flattening: bool = True


@dataclass(frozen=True)
class SmartScriptTierReceipt:
    """Immutable routing receipt recording the selected tier, gear chain, and honesty."""

    task_id: str
    tier_selected: str
    model_slug: str
    gear_chain: tuple[str, ...]
    confidence: float | None
    fallback_reason: str
    provenance_honest: bool
    anti_flattening_violation: bool = False
    retry_after_seconds: float | None = None
    tiers_skipped: tuple[str, ...] = ()
    reason: str = ""


def _resolve_model_for_tier(task: SmartScriptTaskSpec, tier: str) -> str:
    if tier == TIER_S1:
        return task.preferred_s1_model or MODEL_SLUG_JEV_1_16_0
    if tier == TIER_S2:
        return task.preferred_s2_model or MODEL_SLUG_DEEPSEEK_FLOOR
    if tier == TIER_S2_5:
        return task.preferred_s2_5_model or MODEL_SLUG_HARNESS_DEFAULT
    return ""


def _minimum_tier(task: SmartScriptTaskSpec) -> str:
    if task.requires_multi_step_harness:
        return TIER_S2_5
    if task.requires_reasoning:
        return TIER_S2
    if task.requires_semantic:
        return TIER_S1
    return TIER_S0


def _signal_map(
    signals: Mapping[str, TierAvailabilitySignal] | list[TierAvailabilitySignal] | tuple[TierAvailabilitySignal, ...] | None,
) -> dict[str, TierAvailabilitySignal]:
    if signals is None:
        return {}
    if isinstance(signals, Mapping):
        return {k: v for k, v in signals.items()}
    return {sig.tier: sig for sig in signals}


class SmartScriptTierRouter:
    """Routes SmartScript tasks across S0 -> S1 -> S2 -> S2.5 with honesty guarantees."""

    def __init__(self, *, cfg: Mapping[str, Any] | None = None) -> None:
        self._cfg = dict(cfg) if cfg is not None else None

    def select_tier(
        self,
        task: SmartScriptTaskSpec,
        *,
        signals: Mapping[str, TierAvailabilitySignal] | list[TierAvailabilitySignal] | tuple[TierAvailabilitySignal, ...] | None = None,
        s1_confidence: float | None = None,
        s2_confidence: float | None = None,
    ) -> SmartScriptTierReceipt:
        needs_escalation = (
            task.requires_semantic
            or task.requires_reasoning
            or task.requires_multi_step_harness
        )
        anti_flattening_violation = False

        if task.claimed_shell_only_zero_cost and needs_escalation:
            if task.strict_anti_flattening:
                raise AntiFlatteningError(
                    f"Task {task.task_id!r} claims shell-only zero-cost execution "
                    "but requires semantic, reasoning, or multi-step harness capabilities."
                )
            anti_flattening_violation = True

        if not needs_escalation:
            return SmartScriptTierReceipt(
                task_id=task.task_id,
                tier_selected=TIER_S0,
                model_slug="",
                gear_chain=(GEAR_S0,),
                confidence=1.0,
                fallback_reason="",
                provenance_honest=True,
                anti_flattening_violation=False,
                retry_after_seconds=None,
                tiers_skipped=(),
                reason="deterministic shell-only task",
            )

        min_tier = _minimum_tier(task)
        start_idx = _ESCALATION_LADDER.index(min_tier)
        candidates = _ESCALATION_LADDER[start_idx:]
        sig_by_tier = _signal_map(signals)

        tiers_skipped: list[str] = []
        gear_chain: list[str] = []
        reasons: list[str] = []
        retry_after: float | None = None

        for idx, tier in enumerate(candidates):
            model_slug = _resolve_model_for_tier(task, tier)
            assert_model_not_banned(
                model_slug,
                cfg=self._cfg,
                context=f"task={task.task_id} tier={tier}",
            )

            sig = sig_by_tier.get(tier)
            has_higher = idx + 1 < len(candidates)

            if sig is not None and (not sig.available or sig.rate_limited):
                tiers_skipped.append(tier)
                if sig.retry_after_seconds is not None:
                    retry_after = (
                        sig.retry_after_seconds
                        if retry_after is None
                        else max(retry_after, sig.retry_after_seconds)
                    )
                if sig.rate_limited:
                    reasons.append(sig.error_reason or f"{tier} rate-limited (429)")
                else:
                    reasons.append(sig.error_reason or f"{tier} unavailable")
                continue

            confidence: float | None
            if sig is not None and sig.confidence is not None:
                confidence = sig.confidence
            elif tier == TIER_S1:
                confidence = s1_confidence
            elif tier == TIER_S2:
                confidence = s2_confidence
            else:
                confidence = None

            gear_chain.append(_TIER_TO_GEAR[tier])

            if confidence is not None and confidence < task.min_confidence and has_higher:
                tiers_skipped.append(tier)
                reasons.append(
                    f"{tier} confidence {confidence:.2f} < min_confidence {task.min_confidence:.2f}"
                )
                continue

            provenance_honest = not anti_flattening_violation
            fallback_reason = "; ".join(reasons)
            reason = (
                f"escalated to {tier} due to {fallback_reason}"
                if fallback_reason
                else f"selected minimum required tier {tier}"
            )
            return SmartScriptTierReceipt(
                task_id=task.task_id,
                tier_selected=tier,
                model_slug=model_slug,
                gear_chain=tuple(gear_chain),
                confidence=confidence,
                fallback_reason=fallback_reason,
                provenance_honest=provenance_honest,
                anti_flattening_violation=anti_flattening_violation,
                retry_after_seconds=retry_after,
                tiers_skipped=tuple(tiers_skipped),
                reason=reason,
            )

        exhaustion_detail = "; ".join(reasons) if reasons else "no eligible tiers available"
        return SmartScriptTierReceipt(
            task_id=task.task_id,
            tier_selected=TIER_S0,
            model_slug="",
            gear_chain=(GEAR_S0,),
            confidence=None,
            fallback_reason=f"all escalated tiers exhausted: {exhaustion_detail}",
            provenance_honest=False,
            anti_flattening_violation=anti_flattening_violation,
            retry_after_seconds=retry_after,
            tiers_skipped=tuple(tiers_skipped),
            reason="graceful fallback to S0 after tier exhaustion",
        )


__all__ = [
    "GEAR_S0",
    "GEAR_S1",
    "GEAR_S2",
    "GEAR_S2_5",
    "MODEL_SLUG_DEEPSEEK_FLOOR",
    "MODEL_SLUG_GEMINI_4_NEON_HIGH",
    "MODEL_SLUG_HARNESS_DEFAULT",
    "MODEL_SLUG_JEV_1_16_0",
    "TIER_ORDER",
    "TIER_S0",
    "TIER_S1",
    "TIER_S2",
    "TIER_S2_5",
    "AntiFlatteningError",
    "SmartScriptTaskSpec",
    "SmartScriptTierReceipt",
    "SmartScriptTierRouter",
    "TierAvailabilitySignal",
    "assert_model_not_banned",
]
