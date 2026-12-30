"""Fail-closed Tier-B standing human authority guard for semantic GUI primitives."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.errors import KillSwitchError
from fractalpus.ghost_hands.standing_authority import (
    BUCKET_A_IMMUTABLE_HARD_WALLS,
)
from fractalpus.ghost_hands.tier_policy import (
    ActionTier,
    PolicyDecision,
    TierPolicy,
)

__all__ = [
    "PrimitiveTierGuard",
    "TierGuardDecision",
]


@dataclass(frozen=True)
class TierGuardDecision:
    """Result of evaluating a semantic primitive against Tier-A/Tier-B policy."""

    allowed: bool
    tier_b_paused: bool
    pause_reason: str | None = None
    rule_id: str = ""
    policy_decision: PolicyDecision | None = None


_PRIMITIVE_TO_POLICY_ACTION: dict[str, str] = {
    "open_app": "click",
    "switch_tab": "click",
    "edit_cell": "click",
    "drag_between_windows": "click",
    "wait_visual_stable": "screenshot",
    "submit_form_field": "click",
    "invoke_menu_command": "click",
}


class PrimitiveTierGuard:
    """Fail-closed guard wrapping :class:`TierPolicy` and kill-switch checks.

    Any destructive, payment/checkout, authentication/login/MFA/CAPTCHA, or
    external-post/publish/send action is paused BEFORE actuation with zero
    side effects.
    """

    def __init__(
        self,
        policy: TierPolicy | None = None,
        *,
        kill_switch_path: Path | str | None = None,
    ) -> None:
        self._policy = policy or TierPolicy()
        self._kill_switch_path = (
            Path(kill_switch_path) if kill_switch_path is not None else None
        )

    @property
    def policy(self) -> TierPolicy:
        return self._policy

    def check_kill_switch(self) -> None:
        """Raise :class:`KillSwitchError` if the Ghost Hands kill switch is active."""
        if self._kill_switch_path is not None and self._kill_switch_path.exists():
            raise KillSwitchError(
                f"Ghost Hands kill switch engaged at {self._kill_switch_path}"
            )
        if hasattr(self._policy, "check_kill_switch"):
            self._policy.check_kill_switch()

    def evaluate(
        self,
        *,
        action: str,
        target: str = "",
        surface: str = "desktop",
        context: Mapping[str, Any] | None = None,
    ) -> TierGuardDecision:
        """Evaluate an action fail-closed before executing any actuation."""
        self.check_kill_switch()

        ctx: dict[str, Any] = dict(context or {})
        ctx.setdefault("semantic_primitive", action)
        policy_action = _PRIMITIVE_TO_POLICY_ACTION.get(action, action)
        decision = self._policy.evaluate(
            action=policy_action,
            target=target,
            surface=surface,
            context=ctx,
        )

        if decision.kill_switch_engaged:
            raise KillSwitchError(decision.reason or "Ghost Hands kill switch engaged")

        is_tier_a = (
            decision.tier == ActionTier.TIER_A_AUTONOMOUS.value
            and decision.allowed
            and not decision.requires_human_handoff
            and not decision.bucket_a_immutable_wall
        )
        if is_tier_a:
            return TierGuardDecision(
                allowed=True,
                tier_b_paused=False,
                rule_id=decision.rule_id,
                policy_decision=decision,
            )

        wall_label = (
            BUCKET_A_IMMUTABLE_HARD_WALLS.get(decision.bucket_a_wall_id, "")
            if decision.bucket_a_wall_id
            else ""
        )
        reason = decision.reason or decision.denial_reason or wall_label or decision.rule_id
        return TierGuardDecision(
            allowed=False,
            tier_b_paused=True,
            pause_reason=str(reason or "tier_b_human_confirmation_required"),
            rule_id=decision.rule_id,
            policy_decision=decision,
        )
