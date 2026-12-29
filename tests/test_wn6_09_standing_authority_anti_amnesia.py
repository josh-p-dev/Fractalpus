"""WN6-09 (#3052): Code-enforced Standing Authority Envelope & Anti-Amnesia CI Gate."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.ghost_hands.errors import (
    AuthGateError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.ghost_hands.standing_authority import (
    IMMUTABLE_HARD_WALLS,
    QA_RECEIPT_SCHEMA_VERSION,
    STANDING_AUTHORITY_RULE_ID,
    StandingAuthorityEnvelope,
    hydrate_standing_authority_summary,
    render_session_start_standing_authority_block,
)
from fractalpus.ghost_hands.tier_policy import ActionTier, TierPolicy


REPO_ROOT = Path(__file__).resolve().parent.parent

_PUBLIC_EVM_PAYOUT_ADDRESS = "0x1111111111111111111111111111111111111111"


def _valid_qa_receipt(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": QA_RECEIPT_SCHEMA_VERSION,
        "receipt_id": "qa-receipt-wn6-09-001",
        "ok": True,
        "full_content_readback": True,
        "skeptic_verdict": "PASS",
        "live_actuation_verified": True,
        "provenance": "live_browser_actuation",
    }
    base.update(overrides)
    return base


def _rev76_standing_authority_cfg(**overrides: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "enabled": True,
        "authorized_by": "Founder",
        "locked_revision": 76,
        "browser_mode": "auto_dual",
        "security_portal_submissions": "autonomous_up_to_hard_walls",
        "escrowed_oss_bounty_prs": "autonomous_with_triple_lock_and_maintainer_skeptic",
        "public_payout_address_evm": _PUBLIC_EVM_PAYOUT_ADDRESS,
        "hard_immutable_walls": sorted(IMMUTABLE_HARD_WALLS),
        "ban_static_html_staging_proxy": True,
        "require_deliverable_qa_receipt_v1": True,
    }
    cfg.update(overrides)
    return cfg


def _policy_with_rev76(tmp_path: Path, **overrides: Any) -> TierPolicy:
    return TierPolicy(
        repo_root=tmp_path,
        standing_authority=_rev76_standing_authority_cfg(**overrides),
    )


# ---------------------------------------------------------------------------
# 1. Repo Anti-Amnesia CI Gate
# ---------------------------------------------------------------------------


def test_repo_anti_amnesia_standing_authority_live_config(tmp_path: Path) -> None:
    """Anti-amnesia gate: repo .ops/fractalpus.json (when present) must stay Rev 76."""
    env = StandingAuthorityEnvelope.load(REPO_ROOT)
    if not env.source_path:
        # Clean CI checkout where gitignored .ops/fractalpus.json is absent:
        # verify fail-closed default on repo without .ops/fractalpus.json.
        assert env.enabled is False
        return

    assert env.enabled is True
    assert env.browser_mode == "auto_dual"
    assert env.ban_static_html_staging_proxy is True
    assert env.require_deliverable_qa_receipt_v1 is True
    assert set(env.hard_immutable_walls) >= IMMUTABLE_HARD_WALLS
    for forbidden in ("zero auto-submit", "zero_auto_submit", "disabled", "manual_only"):
        assert env.security_portal_submissions.lower() != forbidden
        assert env.escrowed_oss_bounty_prs.lower() != forbidden

    policy = TierPolicy(repo_root=REPO_ROOT)
    receipt_dict = _valid_qa_receipt()
    receipt_file = tmp_path / "qa_receipt.json"
    receipt_file.write_text(json.dumps(receipt_dict), encoding="utf-8")

    # Security portal submission with dict receipt
    d_sec = policy.evaluate(
        "security_portal_submission",
        "https://immunefi.com/bounty/example-protocol/submit",
        surface="browser",
        context={"browser_mode": "auto_dual", "qa_receipt": receipt_dict},
    )
    assert d_sec.tier == ActionTier.TIER_A_AUTONOMOUS.value
    assert d_sec.allowed is True
    assert d_sec.requires_human_handoff is False
    assert d_sec.rule_id == STANDING_AUTHORITY_RULE_ID

    # Escrowed OSS bounty PR with JSON file Path receipt
    d_oss = policy.evaluate(
        "escrowed_oss_bounty_pr",
        "https://github.com/example-org/example-repo/pulls",
        surface="browser",
        context={"browser_mode": "auto_dual", "qa_receipt": receipt_file},
    )
    assert d_oss.tier == ActionTier.TIER_A_AUTONOMOUS.value
    assert d_oss.allowed is True
    assert d_oss.requires_human_handoff is False
    assert d_oss.rule_id == STANDING_AUTHORITY_RULE_ID


def test_rev76_contract_authorizes_both_vetted_categories(tmp_path: Path) -> None:
    """Always-run CI gate verifying Rev 76 config via temp .ops/fractalpus.json."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"standing_authority": _rev76_standing_authority_cfg()}),
        encoding="utf-8",
    )
    policy = TierPolicy(repo_root=tmp_path)
    receipt_file = tmp_path / "deliverable_qa_receipt.json"
    receipt_file.write_text(json.dumps(_valid_qa_receipt()), encoding="utf-8")

    d_sec = policy.evaluate(
        "submit_report",
        "https://cantina.xyz/competitions/demo/findings/new",
        context={
            "submission_category": "security_portal_submission",
            "browser_mode": "auto_dual",
            "qa_receipt": _valid_qa_receipt(),
        },
    )
    assert d_sec.tier == "TIER_A"
    assert d_sec.allowed is True
    assert d_sec.requires_human_handoff is False
    assert d_sec.rule_id == STANDING_AUTHORITY_RULE_ID

    d_oss = policy.evaluate(
        "escrowed_oss_bounty_pr",
        "https://github.com/org/repo/pull/42",
        context={"browser_mode": "auto_dual", "qa_receipt": str(receipt_file)},
    )
    assert d_oss.tier == "TIER_A"
    assert d_oss.allowed is True
    assert d_oss.requires_human_handoff is False
    assert d_oss.rule_id == STANDING_AUTHORITY_RULE_ID


# ---------------------------------------------------------------------------
# 2. Downstream Fail-Closed Default
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config_payload",
    [
        None,
        json.dumps({"standing_authority": {"enabled": False}}),
        json.dumps({"standing_authority": {"enabled": "true"}}),
        json.dumps({"standing_authority": {"enabled": 1}}),
        "{not valid json!!!",
    ],
)
def test_downstream_fail_closed_defaults(
    tmp_path: Path, config_payload: str | None
) -> None:
    if config_payload is not None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True)
        (ops_dir / "fractalpus.json").write_text(config_payload, encoding="utf-8")

    env = StandingAuthorityEnvelope.load(tmp_path)
    assert env.enabled is False
    assert set(env.hard_immutable_walls) == IMMUTABLE_HARD_WALLS

    policy = TierPolicy(repo_root=tmp_path)
    decision = policy.evaluate(
        "security_portal_submission",
        "https://immunefi.com/bounty/test/submit",
        context={"qa_receipt": _valid_qa_receipt()},
    )
    assert decision.tier == "TIER_B"
    assert decision.allowed is False
    assert decision.requires_human_handoff is True
    assert decision.rule_id == "STANDING_AUTHORITY_DISABLED"


# ---------------------------------------------------------------------------
# 3. ALL 5 Immutable Hard Walls 100% Fail-Closed (even if config drops walls)
# ---------------------------------------------------------------------------


def test_hard_immutable_walls_cannot_be_dropped_by_config(tmp_path: Path) -> None:
    env = StandingAuthorityEnvelope.load(
        tmp_path,
        config_override=_rev76_standing_authority_cfg(hard_immutable_walls=[]),
    )
    assert set(env.hard_immutable_walls) == IMMUTABLE_HARD_WALLS


@pytest.mark.parametrize(
    ("action", "target", "extra_ctx"),
    [
        (
            "security_portal_submission",
            "https://immunefi.com/cdn-cgi/challenge-platform/h/b/turnstile",
            {},
        ),
        (
            "security_portal_submission",
            "https://immunefi.com/submit",
            {"captcha_detected": True},
        ),
        (
            "security_portal_submission",
            "https://immunefi.com/submit?widget=recaptcha",
            {},
        ),
        (
            "security_portal_submission",
            "https://immunefi.com/submit?widget=hcaptcha",
            {},
        ),
    ],
)
def test_hard_wall_1_captcha_or_turnstile_always_blocked(
    tmp_path: Path, action: str, target: str, extra_ctx: dict[str, Any]
) -> None:
    policy = _policy_with_rev76(tmp_path, hard_immutable_walls=[])
    ctx = {"qa_receipt": _valid_qa_receipt(), **extra_ctx}
    decision = policy.evaluate(action, target, context=ctx)
    assert decision.allowed is False
    assert decision.requires_human_handoff is True
    assert decision.denial_reason == "BLOCKED_BY_CAPTCHA"
    with pytest.raises(AuthGateError):
        policy.enforce(action, target, context=ctx, raise_on_tier_b=True)


@pytest.mark.parametrize(
    ("target", "extra_ctx"),
    [
        ("https://immunefi.com/submit", {"login_required": True}),
        ("https://immunefi.com/submit", {"mfa_required": True}),
        ("https://immunefi.com/auth/login", {}),
    ],
)
def test_hard_wall_2_missing_login_or_mfa_always_blocked(
    tmp_path: Path, target: str, extra_ctx: dict[str, Any]
) -> None:
    policy = _policy_with_rev76(tmp_path, hard_immutable_walls=[])
    ctx = {"qa_receipt": _valid_qa_receipt(), **extra_ctx}
    decision = policy.evaluate("security_portal_submission", target, context=ctx)
    assert decision.allowed is False
    assert decision.requires_human_handoff is True
    assert decision.denial_reason == "AUTH_REQUIRED"
    with pytest.raises(AuthGateError):
        policy.enforce("security_portal_submission", target, context=ctx, raise_on_tier_b=True)


@pytest.mark.parametrize(
    ("action", "target", "extra_ctx"),
    [
        ("security_portal_submission", "https://immunefi.com/submit", {"kyc_required": True}),
        ("security_portal_submission", "https://immunefi.com/kyc/verify", {}),
        ("passport_upload", "https://immunefi.com/profile", {"submission_category": "security_portal_submission"}),
    ],
)
def test_hard_wall_3_kyc_identity_verification_always_blocked(
    tmp_path: Path, action: str, target: str, extra_ctx: dict[str, Any]
) -> None:
    policy = _policy_with_rev76(tmp_path, hard_immutable_walls=[])
    ctx = {"qa_receipt": _valid_qa_receipt(), **extra_ctx}
    decision = policy.evaluate(action, target, context=ctx)
    assert decision.tier == "TIER_B"
    assert decision.allowed is False
    assert decision.requires_human_handoff is True
    assert decision.rule_id == "KYC_IDENTITY_VERIFICATION"


@pytest.mark.parametrize(
    ("action", "target", "extra_ctx"),
    [
        ("security_portal_submission", "https://shop.example.com/checkout", {}),
        ("security_portal_submission", "https://billing.example.com/payment", {}),
        ("security_portal_submission", "https://bank.example.com/transfer", {}),
        ("security_portal_submission", "https://rpc.example.com", {"command": "forge script Deploy.s.sol --broadcast"}),
        ("security_portal_submission", "https://rpc.example.com", {"argv": ["forge", "script", "Deploy.s.sol", "--broadcast"]}),
        ("security_portal_submission", "https://rpc.example.com", {"command": "cast send 0xdeadbeef"}),
        ("security_portal_submission", "https://rpc.example.com", {"args": ["cast", "send", "0xdeadbeef"]}),
        ("security_portal_submission", "https://rpc.example.com", {"payload": "eth_sendRawTransaction"}),
    ],
)
def test_hard_wall_4_outbound_financial_spend_always_blocked(
    tmp_path: Path, action: str, target: str, extra_ctx: dict[str, Any]
) -> None:
    policy = _policy_with_rev76(tmp_path, hard_immutable_walls=[])
    ctx = {"qa_receipt": _valid_qa_receipt(), **extra_ctx}
    decision = policy.evaluate(action, target, context=ctx)
    assert decision.tier == "TIER_B"
    assert decision.allowed is False
    assert decision.requires_human_handoff is True


@pytest.mark.parametrize(
    ("target", "extra_ctx"),
    [
        ("https://immunefi.com/submit", {"path": ".wallet/keystore/utc.json"}),
        ("https://immunefi.com/submit", {"private_key_access": True}),
        ("https://immunefi.com/submit", {"payload": "seed_phrase backup"}),
        ("https://immunefi.com/submit", {"path": "certs/server.pem"}),
        ("https://immunefi.com/submit", {"path": "secrets/signing.key"}),
        ("https://immunefi.com/submit", {"path": ".env"}),
    ],
)
def test_hard_wall_5_secret_keystore_always_blocked(
    tmp_path: Path, target: str, extra_ctx: dict[str, Any]
) -> None:
    policy = _policy_with_rev76(tmp_path, hard_immutable_walls=[])
    ctx = {"qa_receipt": _valid_qa_receipt(), **extra_ctx}
    decision = policy.evaluate("security_portal_submission", target, context=ctx)
    assert decision.tier == ActionTier.BLOCKED.value
    assert decision.allowed is False
    assert decision.requires_human_handoff is True
    assert decision.rule_id == "SECRET_KEYSTORE_OR_PRIVATE_KEY_BLOCKED"
    with pytest.raises(PermissionDeniedError):
        policy.enforce("security_portal_submission", target, context=ctx, raise_on_tier_b=True)


def test_public_evm_payout_address_does_not_false_positive_wall_5(
    tmp_path: Path,
) -> None:
    policy = _policy_with_rev76(tmp_path)
    decision = policy.evaluate(
        "security_portal_submission",
        f"https://immunefi.com/bounty/demo/submit?payout={_PUBLIC_EVM_PAYOUT_ADDRESS}",
        context={
            "qa_receipt": _valid_qa_receipt(),
            "payload": f"public_payout_address_evm={_PUBLIC_EVM_PAYOUT_ADDRESS}",
        },
    )
    assert decision.tier == "TIER_A"
    assert decision.allowed is True
    assert decision.rule_id == STANDING_AUTHORITY_RULE_ID


# ---------------------------------------------------------------------------
# 4. Fail-Closed QA Receipt & Anti-Proxy Enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_receipt",
    [
        None,
        _valid_qa_receipt(ok=False),
        _valid_qa_receipt(ok="true"),
        _valid_qa_receipt(ok=1),
        _valid_qa_receipt(full_content_readback=False),
        _valid_qa_receipt(skeptic_verdict="FAIL"),
        _valid_qa_receipt(live_actuation_verified=False),
        _valid_qa_receipt(schema_version="DeliverableQAReceiptV0"),
    ],
)
def test_invalid_qa_receipt_rejected_fail_closed(
    tmp_path: Path, bad_receipt: Any
) -> None:
    policy = _policy_with_rev76(tmp_path)
    decision = policy.evaluate(
        "security_portal_submission",
        "https://immunefi.com/bounty/demo/submit",
        context={"qa_receipt": bad_receipt},
    )
    assert decision.tier == "TIER_B"
    assert decision.allowed is False
    assert decision.requires_human_handoff is True


def test_qa_receipt_file_missing_and_invalid_json_rejected(tmp_path: Path) -> None:
    policy = _policy_with_rev76(tmp_path)

    missing_dec = policy.evaluate(
        "security_portal_submission",
        "https://immunefi.com/bounty/demo/submit",
        context={"qa_receipt": tmp_path / "does_not_exist.json"},
    )
    assert missing_dec.allowed is False
    assert missing_dec.tier == "TIER_B"

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{corrupt", encoding="utf-8")
    bad_dec = policy.evaluate(
        "security_portal_submission",
        "https://immunefi.com/bounty/demo/submit",
        context={"qa_receipt": bad_json},
    )
    assert bad_dec.allowed is False
    assert bad_dec.tier == "TIER_B"


@pytest.mark.parametrize(
    ("receipt_override", "ctx_override"),
    [
        ({"provenance": "static_html_mockup"}, {}),
        ({"provenance": "static_html_staging_proxy"}, {}),
        ({}, {"provenance": "static_html_mockup"}),
        ({}, {"staging_mode": "static_html_staging_proxy"}),
    ],
)
def test_static_html_proxy_banned_with_intent_meta_substitution(
    tmp_path: Path,
    receipt_override: dict[str, Any],
    ctx_override: dict[str, Any],
) -> None:
    policy = _policy_with_rev76(tmp_path)
    decision = policy.evaluate(
        "security_portal_submission",
        "https://immunefi.com/bounty/demo/submit",
        context={"qa_receipt": _valid_qa_receipt(**receipt_override), **ctx_override},
    )
    assert decision.tier == "TIER_B"
    assert decision.allowed is False
    assert decision.denial_reason == "INTENT_META_SUBSTITUTION"


# ---------------------------------------------------------------------------
# 5. Existing Bucket-A Guardrails Unbroken Under Standing Authority
# ---------------------------------------------------------------------------


def test_existing_bucket_a_guardrails_unbroken_under_standing_authority(
    tmp_path: Path,
) -> None:
    policy = _policy_with_rev76(tmp_path)
    valid_ctx = {"qa_receipt": _valid_qa_receipt()}

    # Dangerous URL schemes
    for uri in ("javascript:alert(1)", "file:///etc/passwd", "data:text/html,<h1>x</h1>"):
        d = policy.evaluate("security_portal_submission", uri, context=valid_ctx)
        assert d.tier == "TIER_B"
        assert d.allowed is False
        assert d.rule_id == "DANGEROUS_URL_SCHEME"

    # Unvetted external comms
    for act in ("tweet", "send_email", "post_public"):
        d = policy.evaluate(act, "https://x.com/compose", context=valid_ctx)
        assert d.tier == "TIER_B"
        assert d.allowed is False
        assert d.rule_id == "EXTERNAL_PUBLIC_COMMS"

    # Destructive prod & account security mutations
    for act, expected_rule in (
        ("delete_prod", "DESTRUCTIVE_PRODUCTION_ACTION"),
        ("drop_table", "DESTRUCTIVE_PRODUCTION_ACTION"),
        ("change_password", "ACCOUNT_SECURITY_MUTATION"),
        ("disable_mfa", "ACCOUNT_SECURITY_MUTATION"),
    ):
        d = policy.evaluate(
            act,
            "https://immunefi.com/settings",
            context={"submission_category": "security_portal_submission", **valid_ctx},
        )
        assert d.tier == "TIER_B"
        assert d.allowed is False
        assert d.rule_id == expected_rule

    # Unarmed foreground_copilot
    d_unarmed = policy.evaluate(
        "security_portal_submission",
        "https://immunefi.com/bounty/demo/submit",
        context={"desktop_tier": "foreground_copilot", **valid_ctx},
    )
    assert d_unarmed.tier == "TIER_B"
    assert d_unarmed.allowed is False
    assert d_unarmed.rule_id == "FOREGROUND_COPILOT_UNARMED"

    # Kill-switch overrides everything
    policy.kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
    policy.kill_switch_path.write_text("engaged", encoding="utf-8")
    d_ks = policy.evaluate(
        "security_portal_submission",
        "https://immunefi.com/bounty/demo/submit",
        context=valid_ctx,
    )
    assert d_ks.tier == "BLOCKED"
    assert d_ks.rule_id == "KILL_SWITCH_ENGAGED"
    with pytest.raises(KillSwitchError):
        policy.enforce(
            "security_portal_submission",
            "https://immunefi.com/bounty/demo/submit",
            context=valid_ctx,
        )


# ---------------------------------------------------------------------------
# 6. SessionStart Hydration & Ledger Telemetry
# ---------------------------------------------------------------------------


def test_session_start_hydration_and_prompt_block(tmp_path: Path) -> None:
    cfg = _rev76_standing_authority_cfg()
    summary = hydrate_standing_authority_summary(tmp_path, config_override=cfg)
    assert summary["enabled"] is True
    assert summary["locked_revision"] == 76
    assert summary["browser_mode"] == "auto_dual"
    assert set(summary["hard_immutable_walls"]) == IMMUTABLE_HARD_WALLS
    assert "source_path" not in summary

    block = render_session_start_standing_authority_block(tmp_path, config_override=cfg)
    assert "[STANDING_AUTHORITY]" in block
    assert "ENABLED" in block
    assert "auto_dual" in block
    for wall in IMMUTABLE_HARD_WALLS:
        assert wall in block
    assert str(tmp_path) not in block


def test_ledger_telemetry_emits_and_fails_open_on_oserror(tmp_path: Path) -> None:
    env = StandingAuthorityEnvelope.load(
        tmp_path, config_override=_rev76_standing_authority_cfg()
    )
    recorded: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _fake_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
        recorded.append((args, kwargs))
        return {"ok": True}

    with patch(
        "fractalpus.octopus_ledger.emitter.record_organ_activation",
        side_effect=_fake_record,
    ):
        dec = env.evaluate_vetted_submission(
            "security_portal_submission",
            "https://immunefi.com/bounty/demo/submit",
            context={"qa_receipt": _valid_qa_receipt()},
        )
    assert dec.authorized is True
    assert len(recorded) == 1
    args, kwargs = recorded[0]
    assert args[0] == "fractalpus.ghost_hands.standing_authority"
    assert kwargs["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert kwargs["decision_effect"]["schema_version"] == "DecisionEffectV1"

    # Fail-open when emitter raises OSError
    with patch(
        "fractalpus.octopus_ledger.emitter.record_organ_activation",
        side_effect=OSError("disk full"),
    ):
        dec2 = env.evaluate_vetted_submission(
            "security_portal_submission",
            "https://immunefi.com/bounty/demo/submit",
            context={"qa_receipt": _valid_qa_receipt()},
        )
    assert dec2.authorized is True
