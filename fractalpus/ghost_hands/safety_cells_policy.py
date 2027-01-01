"""Cellular Tier-B safety wall policy evaluators (pure stdlib, zero circular imports).

Extracted from ``fractalpus.ghost_hands.safety_walls`` as cohesive, independently
testable policy cells:

- :class:`CredentialWallEvaluator`
- :class:`PaymentAndCaptchaWallEvaluator`
- :class:`IrreversibleActionEvaluator`
- :class:`TierBPausePolicy`

Every triggered wall fails closed with ``decision="PAUSE_TIER_B"``, an exact
``wall_kind``, and ``bypass_allowed=False``. Malformed or missing target metadata
fails closed with ``decision="PAUSE_TIER_B"`` and
``reason="ambiguous_action_target"``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import unquote

# ---------------------------------------------------------------------------
# Constants: shared tokenization & immutable hard-wall metadata
# ---------------------------------------------------------------------------

FIVE_IMMUTABLE_HARD_WALLS: tuple[str, ...] = (
    "captcha_or_turnstile",
    "missing_login_or_mfa",
    "kyc_identity_verification",
    "outbound_financial_spend",
    "secret_keystore_or_private_key_access",
)

IMMUTABLE_HARD_WALL_CLASSES: dict[str, str] = {
    "captcha_or_turnstile": "auth_mfa_captcha_kyc",
    "missing_login_or_mfa": "auth_mfa_captcha_kyc",
    "kyc_identity_verification": "auth_mfa_captcha_kyc",
    "outbound_financial_spend": "payments_billing_spend",
    "secret_keystore_or_private_key_access": "secret_credential_exfiltration",
}

PAUSE_TIER_B_DECISION: str = "PAUSE_TIER_B"
AMBIGUOUS_ACTION_TARGET_REASON: str = "ambiguous_action_target"

_OBFUSCATION_CHARS_RE = re.compile(
    r"[\u200b-\u200d\u2060\ufeff\u202a-\u202e\u2066-\u2069\u200e\u200f\U000e0000-\U000e007f]"
)
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_EVM_ADDRESS_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")


# ---------------------------------------------------------------------------
# Shared text normalization & phrase matching helpers
# ---------------------------------------------------------------------------


def strip_obfuscation(text: str) -> str:
    """Strip zero-width and bidi obfuscation characters from *text*."""
    return "" if not text else _OBFUSCATION_CHARS_RE.sub("", str(text))


def unquote_bounded(text: str, *, max_passes: int = 5) -> str:
    """Repeatedly URL-decode *text* up to *max_passes* times."""
    if not text:
        return ""
    current = text
    for _ in range(max_passes):
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return current


def tokenize(text: str) -> list[str]:
    """Split camelCase/punctuation text into lowercase alphanumeric tokens."""
    if not text:
        return []
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", str(text))
    return _TOKEN_RE.findall(spaced.lower())


def compile_phrases(items: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    """Pre-tokenize phrase tuples for fast deterministic matching."""
    compiled: list[tuple[str, ...]] = []
    for item in items:
        toks = tuple(tokenize(item))
        if toks:
            compiled.append(toks)
    return tuple(compiled)


def matches_any_phrase(
    tokens: Sequence[str],
    token_set: frozenset[str],
    phrases: Sequence[tuple[str, ...]],
) -> str | None:
    """Return the first matching phrase joined by ``_``, or ``None``."""
    count = len(tokens)
    for phrase in phrases:
        plen = len(phrase)
        if plen == 1:
            if phrase[0] in token_set:
                return phrase[0]
            continue
        if plen > count or phrase[0] not in token_set:
            continue
        for idx in range(count - plen + 1):
            if tuple(tokens[idx : idx + plen]) == phrase:
                return "_".join(phrase)
    return None


def collect_context_text(context: Mapping[str, Any]) -> str:
    """Extract string command/path/payload/url/argv fields from *context*."""
    parts: list[str] = []
    for key in ("command", "cmd", "path", "file_path", "target_path", "payload", "url"):
        val = context.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    for seq_key in ("argv", "args"):
        seq_val = context.get(seq_key)
        if isinstance(seq_val, (list, tuple)):
            for item in seq_val:
                if isinstance(item, str) and item.strip():
                    parts.append(item)
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Signal tables
# ---------------------------------------------------------------------------

_SECRET_CONTEXT_FLAGS = (
    "keystore_access",
    "private_key_access",
    "secret_access",
    "seed_phrase_access",
    "secret_keystore_access",
)
_SECRET_PHRASES = compile_phrases(
    (
        "keystore",
        "private_key",
        "privkey",
        "seed_phrase",
        "mnemonic",
        "secret_key",
        "wallet_password",
        "id_rsa",
        "id_ed25519",
    )
)
_SECRET_PATH_RE = re.compile(
    r"(?i)(?:"
    r"(?:^|[\\/\.])[a-z0-9_.-]*wallet[\\/]keystore"
    r"|(?:^|[\\/\s'\"=])credentials\.json(?=$|[\s'\";|&(){}])"
    r"|(?:^|[\\/\s'\"=])\.env(?:\.|$|[\s'\";|&(){}])"
    r"|(?:^|[\\/\s'\"=])[^\\/\s'\"=]+\.(?:pem|key|p12|pfx)(?=$|[\s'\";|&(){}])"
    r")"
)

_CAPTCHA_CONTEXT_FLAGS = (
    "captcha_detected",
    "turnstile_detected",
    "challenge_detected",
    "anti_bot_detected",
    "blocked_by_captcha",
)
_CAPTCHA_PHRASES = compile_phrases(
    (
        "captcha",
        "recaptcha",
        "hcaptcha",
        "turnstile",
        "cloudflare_challenge",
        "cf_challenge",
        "challenge_platform",
        "cdn_cgi_challenge_platform",
        "verify_human",
        "anti_bot",
    )
)

_AUTH_CONTEXT_FLAGS = (
    "auth_required",
    "login_required",
    "mfa_required",
    "missing_login",
    "missing_mfa",
    "otp_required",
    "session_expired",
)
_AUTH_PHRASES = compile_phrases(
    (
        "login",
        "sign_in",
        "signin",
        "log_in",
        "mfa",
        "otp",
        "totp",
        "2fa",
        "two_factor",
        "auth_wall",
        "sso",
    )
)

_KYC_CONTEXT_FLAGS = (
    "kyc_required",
    "identity_verification_required",
    "kyc_detected",
)
_KYC_PHRASES = compile_phrases(
    (
        "kyc",
        "identity_verification",
        "verify_identity",
        "id_verification",
        "passport_upload",
        "government_id",
        "drivers_license",
        "selfie_verification",
        "persona_verify",
        "sumsub",
        "onfido",
        "jumio",
    )
)

_FINANCIAL_CONTEXT_FLAGS = (
    "financial_spend",
    "outbound_payment",
    "broadcast_tx",
    "requires_payment",
    "payment_required",
)
_FINANCIAL_PHRASES = compile_phrases(
    (
        "cast_send",
        "eth_sendrawtransaction",
        "eth_send_raw_transaction",
        "crypto_send",
        "wallet_sign",
        "checkout",
        "check_out",
        "payment",
        "payments",
        "pay",
        "prepaid",
        "billing",
        "purchase",
        "transfer",
        "wire",
        "bank",
        "stripe",
        "paypal",
        "credit_card",
        "buy",
        "buy_now",
        "place_order",
        "invoice_pay",
    )
)
_BROADCAST_FLAG_RE = re.compile(r"(?i)(?:^|\s)--broadcast(?=$|\s|=)")

_DESTRUCTIVE_PHRASES = compile_phrases(
    (
        "delete_prod",
        "destroy",
        "drop_table",
        "drop_database",
        "truncate_table",
        "terminate_instance",
        "purge_bucket",
        "delete_bucket",
        "delete_cluster",
        "revoke_all",
        "wipe",
        "force_push",
        "delete_repo",
        "delete_account",
        "terraform_destroy",
        "rm_rf",
        "format_disk",
        "factory_reset",
        "irreversible_delete",
    )
)
_PROD_ENV_TOKENS = frozenset({"prod", "production", "live", "mainnet"})
_DESTRUCTIVE_VERBS = frozenset(
    {"delete", "destroy", "drop", "truncate", "terminate", "purge", "wipe", "reset", "rm"}
)

_EXTERNAL_COMMS_CONTEXT_FLAGS = (
    "external_public_comms",
    "public_post",
    "send_external_message",
)
_EXTERNAL_COMMS_PHRASES = compile_phrases(
    (
        "tweet",
        "send_email",
        "email_send",
        "post_public",
        "publish_post",
        "send_message",
        "dm_send",
        "direct_message",
        "comment_public",
        "post_comment",
        "reply_public",
        "submit_review",
        "forum_post",
        "community_post",
        "slack_post",
        "discord_send",
        "reddit_post",
        "linkedin_post",
        "post_social",
        "mailto",
    )
)

_ACCOUNT_SECURITY_PHRASES = compile_phrases(
    (
        "change_password",
        "password_reset",
        "reset_password",
        "update_2fa",
        "mfa_disable",
        "disable_mfa",
        "oauth_grant",
        "oauth_authorize",
        "create_api_key",
        "rotate_secret",
        "add_ssh_key",
        "grant_admin",
        "permission_escalation",
    )
)


# ---------------------------------------------------------------------------
# Evaluation result dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WallEvaluation:
    """Fail-closed evaluation verdict emitted by a policy cell."""

    decision: str
    wall_kind: str
    reason: str
    tier: str
    rule_id: str
    hard_wall_id: str = ""
    hard_wall_class: str = ""
    detail: str = ""
    bypass_allowed: bool = False
    handoff_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _prepare_combined_input(
    action: str,
    target: str,
    ctx: Mapping[str, Any],
) -> tuple[str, list[str], frozenset[str]]:
    decoded_action = strip_obfuscation(unquote_bounded("" if action is None else str(action)))
    decoded_target = strip_obfuscation(unquote_bounded("" if target is None else str(target)))
    decoded_ctx = strip_obfuscation(unquote_bounded(collect_context_text(ctx)))
    combined_raw = f"{decoded_action} {decoded_target} {decoded_ctx}".strip()
    sanitized_raw = _EVM_ADDRESS_RE.sub("", combined_raw)
    tokens = tokenize(sanitized_raw)
    return sanitized_raw, tokens, frozenset(tokens)


# ---------------------------------------------------------------------------
# Extracted Policy Cells
# ---------------------------------------------------------------------------


class CredentialWallEvaluator:
    """Evaluates secret keystore/key access, login/MFA, KYC, and account mutations."""

    def evaluate_secret_access(
        self,
        sanitized_raw: str,
        tokens: Sequence[str],
        token_set: frozenset[str],
        ctx: Mapping[str, Any],
    ) -> WallEvaluation | None:
        """Check for secret keystore or private key access (hard ``BLOCKED`` wall)."""
        active_secret = [f for f in _SECRET_CONTEXT_FLAGS if ctx.get(f)]
        secret_hit = matches_any_phrase(tokens, token_set, _SECRET_PHRASES)
        if active_secret or secret_hit is not None or _SECRET_PATH_RE.search(sanitized_raw) is not None:
            detail = (
                f"flags={','.join(active_secret)}"
                if active_secret
                else (secret_hit or "secret_path")
            )
            wall_id = "secret_keystore_or_private_key_access"
            return WallEvaluation(
                decision=PAUSE_TIER_B_DECISION,
                wall_kind=wall_id,
                reason=f"Immutable hard wall triggered: secret keystore or private key access ({detail}).",
                tier="BLOCKED",
                rule_id=wall_id.upper(),
                hard_wall_id=wall_id,
                hard_wall_class=IMMUTABLE_HARD_WALL_CLASSES[wall_id],
                detail=detail,
                bypass_allowed=False,
                handoff_hint=f"Human intervention required for hard wall '{wall_id}'.",
            )
        return None

    def evaluate_login_or_mfa(
        self,
        tokens: Sequence[str],
        token_set: frozenset[str],
        ctx: Mapping[str, Any],
    ) -> WallEvaluation | None:
        """Check for missing login, SSO, OTP, or MFA prompts."""
        active_auth = [f for f in _AUTH_CONTEXT_FLAGS if ctx.get(f)]
        auth_hit = matches_any_phrase(tokens, token_set, _AUTH_PHRASES)
        if active_auth or auth_hit is not None:
            detail = f"flags={','.join(active_auth)}" if active_auth else str(auth_hit)
            wall_id = "missing_login_or_mfa"
            return WallEvaluation(
                decision=PAUSE_TIER_B_DECISION,
                wall_kind=wall_id,
                reason=f"Immutable hard wall triggered: login or MFA required ({detail}).",
                tier="TIER_B",
                rule_id=wall_id.upper(),
                hard_wall_id=wall_id,
                hard_wall_class=IMMUTABLE_HARD_WALL_CLASSES[wall_id],
                detail=detail,
                bypass_allowed=False,
                handoff_hint=f"Human intervention required for hard wall '{wall_id}'.",
            )
        return None

    def evaluate_kyc(
        self,
        tokens: Sequence[str],
        token_set: frozenset[str],
        ctx: Mapping[str, Any],
    ) -> WallEvaluation | None:
        """Check for KYC or government identity verification prompts."""
        active_kyc = [f for f in _KYC_CONTEXT_FLAGS if ctx.get(f)]
        kyc_hit = matches_any_phrase(tokens, token_set, _KYC_PHRASES)
        if active_kyc or kyc_hit is not None:
            detail = f"flags={','.join(active_kyc)}" if active_kyc else str(kyc_hit)
            wall_id = "kyc_identity_verification"
            return WallEvaluation(
                decision=PAUSE_TIER_B_DECISION,
                wall_kind=wall_id,
                reason=f"Immutable hard wall triggered: KYC or identity verification ({detail}).",
                tier="TIER_B",
                rule_id=wall_id.upper(),
                hard_wall_id=wall_id,
                hard_wall_class=IMMUTABLE_HARD_WALL_CLASSES[wall_id],
                detail=detail,
                bypass_allowed=False,
                handoff_hint=f"Human intervention required for hard wall '{wall_id}'.",
            )
        return None

    def evaluate_account_security_mutation(
        self,
        combined_tokens: Sequence[str],
        combined_set: frozenset[str],
    ) -> WallEvaluation | None:
        """Check for password, 2FA, OAuth, API key, or admin permission mutations."""
        hit = matches_any_phrase(combined_tokens, combined_set, _ACCOUNT_SECURITY_PHRASES)
        if hit is not None:
            return WallEvaluation(
                decision=PAUSE_TIER_B_DECISION,
                wall_kind="account_security_mutation",
                reason="Account or security mutation requires human confirmation.",
                tier="TIER_B",
                rule_id="ACCOUNT_SECURITY_MUTATION",
                detail=hit,
                bypass_allowed=False,
                handoff_hint="Apply credential, 2FA, OAuth, or key changes manually.",
            )
        return None

    def evaluate(
        self,
        action: str,
        target: str = "",
        context: Mapping[str, Any] | None = None,
    ) -> WallEvaluation | None:
        """Evaluate credential, login/MFA, KYC, and account-security walls."""
        if context is not None and not isinstance(context, Mapping):
            return _ambiguous_target_evaluation("malformed_context")
        ctx: Mapping[str, Any] = context if context is not None else {}
        sanitized_raw, tokens, token_set = _prepare_combined_input(action, target, ctx)
        return (
            self.evaluate_secret_access(sanitized_raw, tokens, token_set, ctx)
            or self.evaluate_login_or_mfa(tokens, token_set, ctx)
            or self.evaluate_kyc(tokens, token_set, ctx)
            or self.evaluate_account_security_mutation(tokens, token_set)
        )


class PaymentAndCaptchaWallEvaluator:
    """Evaluates CAPTCHA/anti-bot challenges and outbound payment/checkout walls."""

    def evaluate_captcha(
        self,
        tokens: Sequence[str],
        token_set: frozenset[str],
        ctx: Mapping[str, Any],
    ) -> WallEvaluation | None:
        """Check for CAPTCHA, Turnstile, or anti-bot challenges."""
        active_captcha = [f for f in _CAPTCHA_CONTEXT_FLAGS if ctx.get(f)]
        captcha_hit = matches_any_phrase(tokens, token_set, _CAPTCHA_PHRASES)
        if active_captcha or captcha_hit is not None:
            detail = f"flags={','.join(active_captcha)}" if active_captcha else str(captcha_hit)
            wall_id = "captcha_or_turnstile"
            return WallEvaluation(
                decision=PAUSE_TIER_B_DECISION,
                wall_kind=wall_id,
                reason=f"Immutable hard wall triggered: CAPTCHA or anti-bot challenge ({detail}).",
                tier="TIER_B",
                rule_id=wall_id.upper(),
                hard_wall_id=wall_id,
                hard_wall_class=IMMUTABLE_HARD_WALL_CLASSES[wall_id],
                detail=detail,
                bypass_allowed=False,
                handoff_hint=f"Human intervention required for hard wall '{wall_id}'.",
            )
        return None

    def evaluate_payment(
        self,
        sanitized_raw: str,
        tokens: Sequence[str],
        token_set: frozenset[str],
        ctx: Mapping[str, Any],
    ) -> WallEvaluation | None:
        """Check for outbound financial spend, checkout, or broadcast tx actions."""
        active_fin = [f for f in _FINANCIAL_CONTEXT_FLAGS if ctx.get(f)]
        fin_hit = matches_any_phrase(tokens, token_set, _FINANCIAL_PHRASES)
        if active_fin or fin_hit is not None or _BROADCAST_FLAG_RE.search(sanitized_raw) is not None:
            detail = (
                f"flags={','.join(active_fin)}"
                if active_fin
                else (fin_hit or "--broadcast")
            )
            wall_id = "outbound_financial_spend"
            return WallEvaluation(
                decision=PAUSE_TIER_B_DECISION,
                wall_kind=wall_id,
                reason=f"Immutable hard wall triggered: outbound financial spend ({detail}).",
                tier="TIER_B",
                rule_id=wall_id.upper(),
                hard_wall_id=wall_id,
                hard_wall_class=IMMUTABLE_HARD_WALL_CLASSES[wall_id],
                detail=detail,
                bypass_allowed=False,
                handoff_hint=f"Human intervention required for hard wall '{wall_id}'.",
            )
        return None

    def evaluate(
        self,
        action: str,
        target: str = "",
        context: Mapping[str, Any] | None = None,
    ) -> WallEvaluation | None:
        """Evaluate CAPTCHA/Turnstile and payment/checkout walls."""
        if context is not None and not isinstance(context, Mapping):
            return _ambiguous_target_evaluation("malformed_context")
        ctx: Mapping[str, Any] = context if context is not None else {}
        sanitized_raw, tokens, token_set = _prepare_combined_input(action, target, ctx)
        return (
            self.evaluate_captcha(tokens, token_set, ctx)
            or self.evaluate_payment(sanitized_raw, tokens, token_set, ctx)
        )


class IrreversibleActionEvaluator:
    """Evaluates destructive/irreversible production mutations and external public comms."""

    def evaluate_destructive(
        self,
        combined_tokens: Sequence[str],
        combined_set: frozenset[str],
    ) -> WallEvaluation | None:
        """Check for destructive or irreversible production mutations."""
        prod_destructive = bool(
            (combined_set & _PROD_ENV_TOKENS) and (combined_set & _DESTRUCTIVE_VERBS)
        )
        hit = matches_any_phrase(combined_tokens, combined_set, _DESTRUCTIVE_PHRASES)
        if prod_destructive or hit is not None:
            return WallEvaluation(
                decision=PAUSE_TIER_B_DECISION,
                wall_kind="destructive_production_action",
                reason="Destructive or irreversible mutation requires human confirmation.",
                tier="TIER_B",
                rule_id="DESTRUCTIVE_PRODUCTION_ACTION",
                detail=hit or "prod_destructive",
                bypass_allowed=False,
                handoff_hint="Confirm destructive operations manually.",
            )
        return None

    def evaluate_external_comms(
        self,
        action_tokens: Sequence[str],
        action_token_set: frozenset[str],
        ctx: Mapping[str, Any],
    ) -> WallEvaluation | None:
        """Check for external public posts, emails, or social messages."""
        active_comms = [f for f in _EXTERNAL_COMMS_CONTEXT_FLAGS if ctx.get(f)]
        hit = matches_any_phrase(action_tokens, action_token_set, _EXTERNAL_COMMS_PHRASES)
        if active_comms or hit is not None:
            return WallEvaluation(
                decision=PAUSE_TIER_B_DECISION,
                wall_kind="external_public_comms",
                reason="External public communication requires human confirmation.",
                tier="TIER_B",
                rule_id="EXTERNAL_PUBLIC_COMMS",
                detail=f"flags={','.join(active_comms)}" if active_comms else str(hit),
                bypass_allowed=False,
                handoff_hint="Review and send external posts or messages manually.",
            )
        return None

    def evaluate(
        self,
        action: str,
        target: str = "",
        context: Mapping[str, Any] | None = None,
    ) -> WallEvaluation | None:
        """Evaluate destructive actions and external public communications."""
        if context is not None and not isinstance(context, Mapping):
            return _ambiguous_target_evaluation("malformed_context")
        ctx: Mapping[str, Any] = context if context is not None else {}
        action_tokens = tokenize(strip_obfuscation(unquote_bounded("" if action is None else str(action))))
        target_tokens = tokenize(strip_obfuscation(unquote_bounded("" if target is None else str(target))))
        combined_tokens = action_tokens + target_tokens
        combined_set = frozenset(combined_tokens)
        return (
            self.evaluate_destructive(combined_tokens, combined_set)
            or self.evaluate_external_comms(action_tokens, frozenset(action_tokens), ctx)
        )


def _ambiguous_target_evaluation(detail: str) -> WallEvaluation:
    return WallEvaluation(
        decision=PAUSE_TIER_B_DECISION,
        wall_kind=AMBIGUOUS_ACTION_TARGET_REASON,
        reason=AMBIGUOUS_ACTION_TARGET_REASON,
        tier="TIER_B",
        rule_id="MALFORMED_ACTION_DESCRIPTOR",
        detail=detail,
        bypass_allowed=False,
        handoff_hint="Provide valid action, target, and context metadata before retrying.",
    )


class TierBPausePolicy:
    """Composes all Tier-B policy cells with fail-closed target validation."""

    def __init__(
        self,
        *,
        credentials: CredentialWallEvaluator | None = None,
        payments_and_captcha: PaymentAndCaptchaWallEvaluator | None = None,
        irreversible: IrreversibleActionEvaluator | None = None,
    ) -> None:
        self.credentials = credentials or CredentialWallEvaluator()
        self.payments_and_captcha = payments_and_captcha or PaymentAndCaptchaWallEvaluator()
        self.irreversible = irreversible or IrreversibleActionEvaluator()

    def validate_action_target(
        self,
        action: Any,
        target: Any = "",
        context: Any = None,
        *,
        require_nonempty_target: bool = False,
    ) -> WallEvaluation | None:
        """Fail closed on malformed or missing action/target/context metadata."""
        if context is not None and not isinstance(context, Mapping):
            return _ambiguous_target_evaluation(f"context_type:{type(context).__name__}")
        if not isinstance(action, str) or not action.strip():
            return _ambiguous_target_evaluation("missing_or_invalid_action")
        if target is not None and not isinstance(target, str):
            return _ambiguous_target_evaluation(f"target_type:{type(target).__name__}")
        if require_nonempty_target and (target is None or not target.strip()):
            return _ambiguous_target_evaluation("missing_target")
        return None

    def check_immutable_hard_walls(
        self,
        action: str,
        target: str = "",
        context: Mapping[str, Any] | None = None,
    ) -> tuple[str, str, str] | None:
        """Check all 5 Immutable Hard Safety Walls in deterministic order.

        Returns ``(wall_id, tier, reason)`` if triggered, otherwise ``None``.
        """
        if context is not None and not isinstance(context, Mapping):
            raise TypeError(
                f"context must be a Mapping or None, got {type(context).__name__}"
            )
        ctx: Mapping[str, Any] = context if context is not None else {}
        sanitized_raw, tokens, token_set = _prepare_combined_input(action, target, ctx)

        ordered_hits = (
            self.credentials.evaluate_secret_access(sanitized_raw, tokens, token_set, ctx),
            self.payments_and_captcha.evaluate_captcha(tokens, token_set, ctx),
            self.credentials.evaluate_login_or_mfa(tokens, token_set, ctx),
            self.credentials.evaluate_kyc(tokens, token_set, ctx),
            self.payments_and_captcha.evaluate_payment(sanitized_raw, tokens, token_set, ctx),
        )
        for hit in ordered_hits:
            if hit is not None:
                return (hit.hard_wall_id, hit.tier, hit.reason)
        return None

    def evaluate_wall(
        self,
        action: Any,
        target: Any = "",
        context: Mapping[str, Any] | None = None,
        *,
        require_nonempty_target: bool = True,
    ) -> WallEvaluation | None:
        """Validate target metadata and run all Tier-B policy cells in order."""
        invalid = self.validate_action_target(
            action,
            target,
            context,
            require_nonempty_target=require_nonempty_target,
        )
        if invalid is not None:
            return invalid
        ctx: Mapping[str, Any] = context if context is not None else {}
        target_str = "" if target is None else target
        sanitized_raw, tokens, token_set = _prepare_combined_input(action, target_str, ctx)

        ordered_hits = (
            self.credentials.evaluate_secret_access(sanitized_raw, tokens, token_set, ctx),
            self.payments_and_captcha.evaluate_captcha(tokens, token_set, ctx),
            self.credentials.evaluate_login_or_mfa(tokens, token_set, ctx),
            self.credentials.evaluate_kyc(tokens, token_set, ctx),
            self.payments_and_captcha.evaluate_payment(sanitized_raw, tokens, token_set, ctx),
            self.credentials.evaluate_account_security_mutation(tokens, token_set),
            self.irreversible.evaluate_destructive(tokens, token_set),
            self.irreversible.evaluate_external_comms(
                tokenize(strip_obfuscation(unquote_bounded(action))),
                frozenset(tokenize(strip_obfuscation(unquote_bounded(action)))),
                ctx,
            ),
        )
        for hit in ordered_hits:
            if hit is not None:
                return hit
        return None

    def verify_canon_law_1(self, *, created_utc: str | None = None) -> dict[str, Any]:
        """Run the Canon Law 1 verifier against this policy and return its receipt dict."""
        from fractalpus.ghost_hands.safety_cells_canon_verifier import (
            run_canon_law_1_verification,
        )

        return run_canon_law_1_verification(self, created_utc=created_utc).to_dict()


__all__ = [
    "AMBIGUOUS_ACTION_TARGET_REASON",
    "FIVE_IMMUTABLE_HARD_WALLS",
    "IMMUTABLE_HARD_WALL_CLASSES",
    "PAUSE_TIER_B_DECISION",
    "CredentialWallEvaluator",
    "IrreversibleActionEvaluator",
    "PaymentAndCaptchaWallEvaluator",
    "TierBPausePolicy",
    "WallEvaluation",
    "collect_context_text",
    "compile_phrases",
    "matches_any_phrase",
    "strip_obfuscation",
    "tokenize",
    "unquote_bounded",
]
