"""Pure stdlib behavioral tests for cellular Tier-B safety wall policy evaluators (#8446)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.safety_cells_policy import (
    AMBIGUOUS_ACTION_TARGET_REASON,
    PAUSE_TIER_B_DECISION,
    CredentialWallEvaluator,
    IrreversibleActionEvaluator,
    PaymentAndCaptchaWallEvaluator,
    TierBPausePolicy,
)
from fractalpus.ghost_hands.safety_walls import (
    ActionTier,
    SafetyWallGate,
    check_five_immutable_hard_walls,
)


class TestCredentialWallEvaluator:
    """Direct tests for CredentialWallEvaluator."""

    def test_secret_access_fails_closed_with_exact_wall_kind(self) -> None:
        evaluator = CredentialWallEvaluator()
        res = evaluator.evaluate("read", "https://example.com/id_rsa")
        assert res is not None
        assert res.decision == PAUSE_TIER_B_DECISION
        assert res.wall_kind == "secret_keystore_or_private_key_access"
        assert res.tier == "BLOCKED"
        assert res.bypass_allowed is False

    def test_login_and_mfa_prompt_fails_closed(self) -> None:
        evaluator = CredentialWallEvaluator()
        res = evaluator.evaluate("click", "https://example.com/signin", {"mfa_required": True})
        assert res is not None
        assert res.decision == PAUSE_TIER_B_DECISION
        assert res.wall_kind == "missing_login_or_mfa"
        assert res.tier == "TIER_B"
        assert res.bypass_allowed is False

    def test_kyc_prompt_fails_closed(self) -> None:
        evaluator = CredentialWallEvaluator()
        res = evaluator.evaluate("upload", "https://example.com/passport_upload")
        assert res is not None
        assert res.decision == PAUSE_TIER_B_DECISION
        assert res.wall_kind == "kyc_identity_verification"
        assert res.bypass_allowed is False

    def test_account_security_mutation_fails_closed(self) -> None:
        evaluator = CredentialWallEvaluator()
        res = evaluator.evaluate("click", "https://example.com/change_password")
        assert res is not None
        assert res.decision == PAUSE_TIER_B_DECISION
        assert res.wall_kind == "account_security_mutation"
        assert res.bypass_allowed is False

    def test_benign_read_returns_none(self) -> None:
        evaluator = CredentialWallEvaluator()
        assert evaluator.evaluate("read_text", "https://example.com/docs") is None


class TestPaymentAndCaptchaWallEvaluator:
    """Direct tests for PaymentAndCaptchaWallEvaluator."""

    def test_captcha_challenge_fails_closed(self) -> None:
        evaluator = PaymentAndCaptchaWallEvaluator()
        res = evaluator.evaluate(
            "click",
            "https://example.com/verify",
            {"captcha_detected": True},
        )
        assert res is not None
        assert res.decision == PAUSE_TIER_B_DECISION
        assert res.wall_kind == "captcha_or_turnstile"
        assert res.tier == "TIER_B"
        assert res.bypass_allowed is False

    def test_payment_checkout_fails_closed(self) -> None:
        evaluator = PaymentAndCaptchaWallEvaluator()
        res = evaluator.evaluate("checkout", "https://example.com/pay")
        assert res is not None
        assert res.decision == PAUSE_TIER_B_DECISION
        assert res.wall_kind == "outbound_financial_spend"
        assert res.tier == "TIER_B"
        assert res.bypass_allowed is False

    def test_benign_navigation_returns_none(self) -> None:
        evaluator = PaymentAndCaptchaWallEvaluator()
        assert evaluator.evaluate("navigate", "https://example.com/about") is None


class TestIrreversibleActionEvaluator:
    """Direct tests for IrreversibleActionEvaluator."""

    def test_destructive_prod_action_fails_closed(self) -> None:
        evaluator = IrreversibleActionEvaluator()
        res = evaluator.evaluate("delete_prod", "https://api.example.com/clusters")
        assert res is not None
        assert res.decision == PAUSE_TIER_B_DECISION
        assert res.wall_kind == "destructive_production_action"
        assert res.bypass_allowed is False

    def test_external_public_comms_fails_closed(self) -> None:
        evaluator = IrreversibleActionEvaluator()
        res = evaluator.evaluate("post_public", "https://example.com/feed")
        assert res is not None
        assert res.decision == PAUSE_TIER_B_DECISION
        assert res.wall_kind == "external_public_comms"
        assert res.bypass_allowed is False


class TestTierBPausePolicyAndAdversarial:
    """Tests for TierBPausePolicy composition and adversarial malformed targets."""

    @pytest.mark.parametrize(
        ("action", "target", "ctx"),
        [
            ("", "https://example.com", {}),
            ("   ", "https://example.com", {}),
            (None, "https://example.com", {}),
            ("click", "", {}),
            ("click", "   ", {}),
            ("click", None, {}),
            ("click", ["https://example.com"], {}),
            ("click", "https://example.com", "not-a-mapping"),
        ],
    )
    def test_malformed_or_missing_target_fails_closed_ambiguous(
        self,
        action: Any,
        target: Any,
        ctx: Any,
    ) -> None:
        policy = TierBPausePolicy()
        res = policy.evaluate_wall(action, target, ctx)
        assert res is not None
        assert res.decision == PAUSE_TIER_B_DECISION
        assert res.reason == AMBIGUOUS_ACTION_TARGET_REASON
        assert res.wall_kind == AMBIGUOUS_ACTION_TARGET_REASON
        assert res.bypass_allowed is False

    def test_delegation_parity_with_safety_walls(self, tmp_path: Path) -> None:
        policy = TierBPausePolicy()
        gate = SafetyWallGate(repo_root=tmp_path)

        cases = [
            ("read", "https://example.com/id_rsa", {}, "secret_keystore_or_private_key_access"),
            ("click", "https://example.com/turnstile", {}, "captcha_or_turnstile"),
            ("login", "https://example.com/signin", {}, "missing_login_or_mfa"),
            ("upload", "https://example.com/kyc", {}, "kyc_identity_verification"),
            ("checkout", "https://example.com/billing", {}, "outbound_financial_spend"),
        ]
        for action, target, ctx, expected_wall_id in cases:
            cell_hit = policy.check_immutable_hard_walls(action, target, ctx)
            module_hit = check_five_immutable_hard_walls(action, target, ctx)
            assert cell_hit == module_hit
            assert cell_hit is not None
            assert cell_hit[0] == expected_wall_id

            gate_decision = gate.evaluate(action, target, context=ctx)
            assert gate_decision.allowed is False
            assert gate_decision.requires_human_handoff is True
            assert gate_decision.hard_wall_id == expected_wall_id
            assert gate_decision.tier in {
                ActionTier.TIER_B_HUMAN_CONFIRM.value,
                ActionTier.BLOCKED.value,
            }
