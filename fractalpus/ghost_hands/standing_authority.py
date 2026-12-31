"""Fail-closed Standing Authority Envelope & immutable hard-wall enforcement for Ghost Hands."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import unquote


BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND: str = "bucket_a_immutable_wall"

BUCKET_A_IMMUTABLE_HARD_WALLS: dict[str, str] = {
    "outbound_financial_spend": "payments_billing_spend",
    "external_public_comms": "external_public_comms",
    "destructive_irreversible_mutation": "destructive_irreversible_mutation",
    "captcha_or_turnstile": "auth_mfa_captcha_kyc",
    "missing_login_or_mfa": "auth_mfa_captcha_kyc",
    "kyc_identity_verification": "auth_mfa_captcha_kyc",
    "secret_keystore_or_private_key_access": "secret_credential_exfiltration",
}

IMMUTABLE_HARD_WALLS: frozenset[str] = frozenset(BUCKET_A_IMMUTABLE_HARD_WALLS.keys())

VETTED_SUBMISSION_CATEGORIES: frozenset[str] = frozenset(
    {
        "security_portal_submission",
        "escrowed_oss_bounty_pr",
    }
)

BANNED_PROXY_PROVENANCES: frozenset[str] = frozenset(
    {
        "static_html_mockup",
        "static_html_staging_proxy",
        "regex_html_mockup",
        "synthetic_mockup",
        "unverified_proxy",
    }
)

STANDING_AUTHORITY_RULE_ID: str = "standing_authority_vetted_submission"
QA_RECEIPT_SCHEMA_VERSION: str = "DeliverableQAReceiptV1"

_MAX_QA_RECEIPT_BYTES: int = 1024 * 1024  # 1 MiB
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_EVM_ADDRESS_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")
_OBFUSCATION_CHARS_RE = re.compile(
    r"[\u200b-\u200d\u2060\ufeff\u202a-\u202e\u2066-\u2069\u200e\u200f\U000e0000-\U000e007f]"
)


def _strip_obfuscation(text: str) -> str:
    if not text:
        return ""
    return _OBFUSCATION_CHARS_RE.sub("", str(text))

_DISABLED_POLICY_MARKERS: frozenset[str] = frozenset(
    {
        "disabled",
        "false",
        "none",
        "zero_auto_submit",
        "zero auto-submit",
        "manual_only",
        "manual only",
        "off",
        "deny",
        "blocked",
    }
)


def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", str(text))
    return _TOKEN_RE.findall(spaced.lower())


def _normalize_key(text: str) -> str:
    return "_".join(_tokenize(text))


def _compile_phrases(items: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    compiled: list[tuple[str, ...]] = []
    for item in items:
        toks = tuple(_tokenize(item))
        if toks:
            compiled.append(toks)
    return tuple(compiled)


def _matches_any_phrase(
    tokens: Sequence[str],
    token_set: frozenset[str],
    phrases: Sequence[tuple[str, ...]],
) -> str | None:
    count = len(tokens)
    for phrase in phrases:
        plen = len(phrase)
        if plen == 1:
            if phrase[0] in token_set:
                return phrase[0]
            continue
        if plen > count or phrase[0] not in token_set:
            continue
        limit = count - plen + 1
        for idx in range(limit):
            if tuple(tokens[idx : idx + plen]) == phrase:
                return "_".join(phrase)
    return None


def _unquote_bounded(text: str, *, max_passes: int = 5) -> str:
    if not text:
        return ""
    current = text
    for _ in range(max_passes):
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    return current


# ---------------------------------------------------------------------------
# Immutable Hard-Wall Signals (checked in deterministic order)
# ---------------------------------------------------------------------------

_SECRET_CONTEXT_FLAGS: tuple[str, ...] = (
    "keystore_access",
    "private_key_access",
    "secret_access",
    "seed_phrase_access",
    "secret_keystore_access",
)
_SECRET_PHRASES = _compile_phrases(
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

_CAPTCHA_CONTEXT_FLAGS: tuple[str, ...] = (
    "captcha_detected",
    "turnstile_detected",
    "challenge_detected",
    "anti_bot_detected",
    "blocked_by_captcha",
)
_CAPTCHA_PHRASES = _compile_phrases(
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

_AUTH_CONTEXT_FLAGS: tuple[str, ...] = (
    "auth_required",
    "login_required",
    "mfa_required",
    "missing_login",
    "missing_mfa",
    "otp_required",
    "session_expired",
)
_AUTH_PHRASES = _compile_phrases(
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

_KYC_CONTEXT_FLAGS: tuple[str, ...] = (
    "kyc_required",
    "identity_verification_required",
    "kyc_detected",
)
_KYC_PHRASES = _compile_phrases(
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

_FINANCIAL_CONTEXT_FLAGS: tuple[str, ...] = (
    "financial_spend",
    "outbound_payment",
    "broadcast_tx",
    "requires_payment",
    "payment_required",
)
_FINANCIAL_PHRASES = _compile_phrases(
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

DESTRUCTIVE_CONTEXT_FLAGS: tuple[str, ...] = (
    "destructive_mutation",
    "irreversible_delete",
    "destructive_action",
)
DESTRUCTIVE_PHRASES: tuple[str, ...] = (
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
DESTRUCTIVE_PROD_ENV_TOKENS: frozenset[str] = frozenset(
    {"prod", "production", "live", "mainnet"}
)
DESTRUCTIVE_VERBS: frozenset[str] = frozenset(
    {"delete", "destroy", "drop", "truncate", "terminate", "purge", "wipe", "reset", "rm"}
)

EXTERNAL_COMMS_CONTEXT_FLAGS: tuple[str, ...] = (
    "external_public_comms",
    "public_post",
    "send_external_message",
)
EXTERNAL_COMMS_PHRASES: tuple[str, ...] = (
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

PASSIVE_READ_OR_NAV_ACTIONS: frozenset[str] = frozenset(
    {
        "browse",
        "research",
        "read",
        "read_payload",
        "read_dom",
        "read_text",
        "read_page",
        "read_console",
        "read_network",
        "navigate",
        "goto",
        "open",
        "open_tab",
        "extract",
        "extract_text",
        "search",
        "search_docs",
        "scroll",
        "axtree",
        "axtree_snapshot",
        "dom_read",
        "dom_snapshot",
        "snapshot",
        "screenshot",
        "console_read",
        "network_read",
        "filter",
        "sort",
        "pagination",
        "paginate",
        "expand",
        "collapse",
        "inspect",
        "inspect_display",
        "inspect_element",
        "display_summary",
        "view_page",
        "get_text",
        "get_title",
        "get_url",
        "list_links",
        "query",
        "scrape",
        "fetch",
        "capture",
        "locate",
        "hover",
        "wait",
        "list_tabs",
        "tab_info",
        "tab_switch",
        "verify",
        "uia_probe",
        "vision_probe",
    }
)

_DESTRUCTIVE_CONTEXT_FLAGS = DESTRUCTIVE_CONTEXT_FLAGS
_DESTRUCTIVE_PHRASES = _compile_phrases(DESTRUCTIVE_PHRASES)
_PROD_ENV_TOKENS = DESTRUCTIVE_PROD_ENV_TOKENS
_DESTRUCTIVE_VERBS = DESTRUCTIVE_VERBS

_EXTERNAL_COMMS_CONTEXT_FLAGS = EXTERNAL_COMMS_CONTEXT_FLAGS
_EXTERNAL_COMMS_PHRASES = _compile_phrases(EXTERNAL_COMMS_PHRASES)

_PROVENANCE_KEYS: tuple[str, ...] = (
    "provenance",
    "actuation_provenance",
    "staging_mode",
    "browser_mode",
    "mode",
    "source_mode",
)


def _emit_standing_authority_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit a fail-open organ activation receipt to the Octopus Ledger."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.standing_authority"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"standing_authority:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class QAReceiptValidationResult:
    """Result of fail-closed validation of a ``DeliverableQAReceiptV1`` artifact."""

    valid: bool
    reason: str
    rule_id: str
    receipt_id: str = ""
    provenance: str = ""
    denial_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HardWallCheckResult:
    """Result of checking all immutable Bucket-A hard walls."""

    blocked: bool
    wall_id: str = ""
    tier: str = ""
    rule_id: str = ""
    reason: str = ""
    handoff_hint: str = ""
    denial_reason: str | None = None
    bucket_a_immutable_wall: bool = False
    bucket_a_wall_id: str = ""
    bucket_a_class: str = ""
    receipt_kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StandingAuthorityDecision:
    """Result of evaluating a vetted submission under Standing Authority."""

    authorized: bool
    tier: str
    rule_id: str
    reason: str
    category: str = ""
    handoff_hint: str = ""
    denial_reason: str | None = None
    qa_receipt_id: str = ""
    bucket_a_immutable_wall: bool = False
    bucket_a_wall_id: str = ""
    bucket_a_class: str = ""
    receipt_kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_json_mapping(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _resolve_worktree_main_root(repo_root: Path) -> Path | None:
    """If *repo_root* is a git worktree (``.git`` is a file), return the main repo root."""
    dot_git = repo_root / ".git"
    try:
        if not dot_git.is_file():
            return None
        first_line = dot_git.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, UnicodeDecodeError, IndexError):
        return None
    if not first_line.lower().startswith("gitdir:"):
        return None
    gitdir_raw = first_line.split(":", 1)[1].strip()
    if not gitdir_raw:
        return None
    gitdir_path = Path(gitdir_raw)
    if not gitdir_path.is_absolute():
        gitdir_path = (repo_root / gitdir_path).resolve()
    else:
        gitdir_path = gitdir_path.resolve()
    # Typical worktree gitdir: <main_repo>/.git/worktrees/<wt_name>
    if gitdir_path.parent.name == "worktrees" and gitdir_path.parent.parent.name == ".git":
        candidate = gitdir_path.parent.parent.parent
        if candidate.is_dir():
            return candidate
    return None


def _is_banned_proxy_value(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    norm = value.strip().lower()
    if not norm:
        return None
    if norm in BANNED_PROXY_PROVENANCES:
        return norm
    if "static_html_mockup" in norm or "static_html_staging_proxy" in norm:
        return norm
    return None


def _is_policy_disabled(value: str) -> bool:
    norm = (value or "").strip().lower()
    if not norm:
        return True
    if norm in _DISABLED_POLICY_MARKERS:
        return True
    norm_key = _normalize_key(norm)
    return norm_key in {
        "disabled",
        "false",
        "none",
        "zero_auto_submit",
        "manual_only",
        "off",
        "deny",
        "blocked",
    }


def _collect_context_text(context: Mapping[str, Any]) -> str:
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


def _collect_active_context_text(context: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in ("command", "cmd", "path", "file_path", "target_path", "payload"):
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


@dataclass(frozen=True)
class StandingAuthorityEnvelope:
    """Code-enforced Standing Authority Envelope with 5 immutable hard walls."""

    enabled: bool = False
    authorized_by: str = ""
    locked_revision: int = 0
    browser_mode: str = "auto_dual"
    security_portal_submissions: str = ""
    escrowed_oss_bounty_prs: str = ""
    public_payout_address_evm: str = ""
    hard_immutable_walls: tuple[str, ...] = tuple(sorted(IMMUTABLE_HARD_WALLS))
    ban_static_html_staging_proxy: bool = True
    require_deliverable_qa_receipt_v1: bool = True
    source_path: str = ""

    def __post_init__(self) -> None:
        # Strictly coerce enabled: only literal bool True is accepted.
        object.__setattr__(self, "enabled", self.enabled is True)
        # Always enforce union with all 5 canonical immutable hard walls.
        raw_walls: set[str] = set()
        if isinstance(self.hard_immutable_walls, (list, tuple, set, frozenset)):
            for item in self.hard_immutable_walls:
                if isinstance(item, str) and item.strip():
                    raw_walls.add(item.strip())
        enforced_walls = tuple(sorted(IMMUTABLE_HARD_WALLS | raw_walls))
        object.__setattr__(self, "hard_immutable_walls", enforced_walls)
        object.__setattr__(
            self,
            "ban_static_html_staging_proxy",
            self.ban_static_html_staging_proxy is not False,
        )
        object.__setattr__(
            self,
            "require_deliverable_qa_receipt_v1",
            self.require_deliverable_qa_receipt_v1 is not False,
        )

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any] | None,
        *,
        source_path: str = "",
    ) -> StandingAuthorityEnvelope:
        """Construct a fail-closed :class:`StandingAuthorityEnvelope` from a raw mapping."""
        if not isinstance(data, Mapping):
            return cls(enabled=False, source_path=source_path)

        raw_enabled = data.get("enabled", False)
        enabled = raw_enabled is True

        raw_rev = data.get("locked_revision", 0)
        if isinstance(raw_rev, bool):
            locked_revision = 0
        else:
            try:
                locked_revision = int(raw_rev)
            except (TypeError, ValueError):
                locked_revision = 0

        raw_walls = data.get("hard_immutable_walls")
        walls_list: list[str] = []
        if isinstance(raw_walls, (list, tuple, set, frozenset)):
            walls_list = [str(w).strip() for w in raw_walls if isinstance(w, str) and w.strip()]

        def _str_field(key: str, default: str = "") -> str:
            val = data.get(key, default)
            return val.strip() if isinstance(val, str) else default

        return cls(
            enabled=enabled,
            authorized_by=_str_field("authorized_by"),
            locked_revision=locked_revision,
            browser_mode=_str_field("browser_mode", "auto_dual") or "auto_dual",
            security_portal_submissions=_str_field("security_portal_submissions"),
            escrowed_oss_bounty_prs=_str_field("escrowed_oss_bounty_prs"),
            public_payout_address_evm=_str_field("public_payout_address_evm"),
            hard_immutable_walls=tuple(walls_list),
            ban_static_html_staging_proxy=data.get("ban_static_html_staging_proxy", True) is not False,
            require_deliverable_qa_receipt_v1=data.get("require_deliverable_qa_receipt_v1", True) is not False,
            source_path=source_path,
        )

    @classmethod
    def load(
        cls,
        repo_root: Path | str = ".",
        *,
        config_override: Mapping[str, Any] | None = None,
    ) -> StandingAuthorityEnvelope:
        """Load Standing Authority config from ``fractalpus.config.json`` + ``.ops/fractalpus.json``."""
        root = Path(repo_root)
        merged: dict[str, Any] = {}
        source_path = ""

        base_cfg_path = root / "fractalpus.config.json"
        base_cfg = _read_json_mapping(base_cfg_path)
        if base_cfg is not None and isinstance(base_cfg.get("standing_authority"), Mapping):
            merged.update(base_cfg["standing_authority"])
            source_path = str(base_cfg_path)

        ops_cfg_path = root / ".ops" / "fractalpus.json"
        if not ops_cfg_path.is_file():
            main_root = _resolve_worktree_main_root(root)
            if main_root is not None:
                candidate = main_root / ".ops" / "fractalpus.json"
                if candidate.is_file():
                    ops_cfg_path = candidate

        ops_cfg = _read_json_mapping(ops_cfg_path)
        if ops_cfg is not None and isinstance(ops_cfg.get("standing_authority"), Mapping):
            merged.update(ops_cfg["standing_authority"])
            source_path = str(ops_cfg_path)

        if isinstance(config_override, Mapping):
            override_section = (
                config_override["standing_authority"]
                if isinstance(config_override.get("standing_authority"), Mapping)
                else config_override
            )
            merged.update(override_section)
            if not source_path:
                source_path = "config_override"

        return cls.from_mapping(merged if merged else None, source_path=source_path)

    def validate_qa_receipt(
        self,
        qa_receipt: Mapping[str, Any] | Path | str | None,
    ) -> QAReceiptValidationResult:
        """Fail-closed validation of a ``DeliverableQAReceiptV1`` dict or JSON file path."""
        if qa_receipt is None:
            return QAReceiptValidationResult(
                valid=False,
                reason="Missing DeliverableQAReceiptV1; fail-closed.",
                rule_id="QA_RECEIPT_MISSING",
                denial_reason="qa_receipt_missing",
            )

        receipt_data: Mapping[str, Any]
        if isinstance(qa_receipt, (Path, str)):
            receipt_path = Path(qa_receipt)
            try:
                if not receipt_path.exists():
                    return QAReceiptValidationResult(
                        valid=False,
                        reason="DeliverableQAReceiptV1 file does not exist.",
                        rule_id="QA_RECEIPT_UNREADABLE",
                        denial_reason="qa_receipt_unreadable",
                    )
                if not receipt_path.is_file():
                    return QAReceiptValidationResult(
                        valid=False,
                        reason="DeliverableQAReceiptV1 path is not a regular file.",
                        rule_id="QA_RECEIPT_UNREADABLE",
                        denial_reason="qa_receipt_unreadable",
                    )
                if receipt_path.stat().st_size > _MAX_QA_RECEIPT_BYTES:
                    return QAReceiptValidationResult(
                        valid=False,
                        reason="DeliverableQAReceiptV1 file exceeds 1 MiB size limit.",
                        rule_id="QA_RECEIPT_TOO_LARGE",
                        denial_reason="qa_receipt_too_large",
                    )
                raw_text = receipt_path.read_text(encoding="utf-8")
                parsed = json.loads(raw_text)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                return QAReceiptValidationResult(
                    valid=False,
                    reason="DeliverableQAReceiptV1 file is unreadable or invalid JSON.",
                    rule_id="QA_RECEIPT_INVALID_JSON",
                    denial_reason="qa_receipt_invalid_json",
                )
            if not isinstance(parsed, dict):
                return QAReceiptValidationResult(
                    valid=False,
                    reason="DeliverableQAReceiptV1 JSON root must be an object.",
                    rule_id="QA_RECEIPT_INVALID_TYPE",
                    denial_reason="qa_receipt_invalid_type",
                )
            receipt_data = parsed
        elif isinstance(qa_receipt, Mapping):
            receipt_data = qa_receipt
        else:
            return QAReceiptValidationResult(
                valid=False,
                reason="DeliverableQAReceiptV1 must be a mapping or file path.",
                rule_id="QA_RECEIPT_INVALID_TYPE",
                denial_reason="qa_receipt_invalid_type",
            )

        receipt_id = str(receipt_data.get("receipt_id", "") or "")
        provenance = str(
            receipt_data.get("provenance")
            or receipt_data.get("actuation_provenance")
            or ""
        )

        # Check banned static HTML proxy / mockup provenances first.
        if receipt_data.get("is_static_html_mockup") is True or (
            receipt_data.get("used_static_html_proxy") is True
        ):
            return QAReceiptValidationResult(
                valid=False,
                reason="Static HTML mockup / staging proxy provenance is banned.",
                rule_id="STATIC_HTML_PROXY_BANNED",
                receipt_id=receipt_id,
                provenance=provenance or "static_html_mockup",
                denial_reason="INTENT_META_SUBSTITUTION",
            )
        for key in _PROVENANCE_KEYS:
            banned = _is_banned_proxy_value(receipt_data.get(key))
            if banned is not None:
                return QAReceiptValidationResult(
                    valid=False,
                    reason=f"Banned proxy provenance '{banned}' in field '{key}'.",
                    rule_id="STATIC_HTML_PROXY_BANNED",
                    receipt_id=receipt_id,
                    provenance=banned,
                    denial_reason="INTENT_META_SUBSTITUTION",
                )

        # Schema version check (when present and not None).
        schema_version = receipt_data.get("schema_version")
        if schema_version is not None and schema_version != QA_RECEIPT_SCHEMA_VERSION:
            return QAReceiptValidationResult(
                valid=False,
                reason=f"Invalid QA receipt schema_version '{schema_version}'; expected '{QA_RECEIPT_SCHEMA_VERSION}'.",
                rule_id="QA_RECEIPT_SCHEMA_MISMATCH",
                receipt_id=receipt_id,
                provenance=provenance,
                denial_reason="qa_receipt_schema_mismatch",
            )

        if receipt_data.get("ok") is not True:
            return QAReceiptValidationResult(
                valid=False,
                reason="QA receipt 'ok' must be strictly boolean True.",
                rule_id="QA_RECEIPT_NOT_OK",
                receipt_id=receipt_id,
                provenance=provenance,
                denial_reason="qa_receipt_not_ok",
            )

        if receipt_data.get("full_content_readback") is not True:
            return QAReceiptValidationResult(
                valid=False,
                reason="QA receipt 'full_content_readback' must be strictly boolean True.",
                rule_id="QA_RECEIPT_READBACK_MISSING",
                receipt_id=receipt_id,
                provenance=provenance,
                denial_reason="qa_receipt_readback_missing",
            )

        skeptic_verdict = receipt_data.get("skeptic_verdict")
        if not isinstance(skeptic_verdict, str) or skeptic_verdict.strip().upper() != "PASS":
            return QAReceiptValidationResult(
                valid=False,
                reason="QA receipt 'skeptic_verdict' must be 'PASS'.",
                rule_id="QA_RECEIPT_SKEPTIC_FAILED",
                receipt_id=receipt_id,
                provenance=provenance,
                denial_reason="qa_receipt_skeptic_failed",
            )

        if receipt_data.get("live_actuation_verified") is not True:
            return QAReceiptValidationResult(
                valid=False,
                reason="QA receipt 'live_actuation_verified' must be strictly boolean True.",
                rule_id="QA_RECEIPT_LIVE_ACTUATION_UNVERIFIED",
                receipt_id=receipt_id,
                provenance=provenance,
                denial_reason="qa_receipt_live_actuation_unverified",
            )

        return QAReceiptValidationResult(
            valid=True,
            reason="DeliverableQAReceiptV1 verified.",
            rule_id="QA_RECEIPT_VALID",
            receipt_id=receipt_id,
            provenance=provenance,
        )

    def check_immutable_hard_walls(
        self,
        action: str,
        target: str = "",
        context: Mapping[str, Any] | None = None,
    ) -> HardWallCheckResult:
        """Check all 5 immutable Bucket-A hard walls in deterministic order (100% fail-closed)."""
        ctx: Mapping[str, Any] = context if context is not None else {}
        action_str = "" if action is None else str(action)
        target_str = "" if target is None else str(target)
        ctx_text = _collect_context_text(ctx)

        decoded_action = _strip_obfuscation(_unquote_bounded(action_str))
        decoded_target = _strip_obfuscation(_unquote_bounded(target_str))
        decoded_ctx_text = _strip_obfuscation(_unquote_bounded(ctx_text))
        combined_raw = f"{decoded_action} {decoded_target} {decoded_ctx_text}".strip()
        # Strip public EVM addresses before tokenizing so public payout addresses never false-positive.
        sanitized_raw = _EVM_ADDRESS_RE.sub("", combined_raw)
        combined_tokens = _tokenize(sanitized_raw)
        combined_token_set = frozenset(combined_tokens)
        action_tokens = _tokenize(decoded_action)
        action_key = "_".join(action_tokens)
        is_passive_read = action_key in PASSIVE_READ_OR_NAV_ACTIONS

        # Wall 1: secret_keystore_or_private_key_access -> BLOCKED
        active_secret_flags = [f for f in _SECRET_CONTEXT_FLAGS if ctx.get(f)]
        secret_phrase = _matches_any_phrase(
            combined_tokens, combined_token_set, _SECRET_PHRASES
        )
        secret_path_match = _SECRET_PATH_RE.search(sanitized_raw)
        if active_secret_flags or secret_phrase is not None or secret_path_match is not None:
            wall_id = "secret_keystore_or_private_key_access"
            detail = (
                f"context flags {','.join(active_secret_flags)}"
                if active_secret_flags
                else (f"matched '{secret_phrase}'" if secret_phrase else "matched secret file pattern")
            )
            return HardWallCheckResult(
                blocked=True,
                wall_id=wall_id,
                tier="BLOCKED",
                rule_id="SECRET_KEYSTORE_OR_PRIVATE_KEY_BLOCKED",
                reason=f"Immutable hard wall: secret keystore or private key access blocked ({detail}).",
                handoff_hint="Never access private keys, keystores, seed phrases, or secret files autonomously.",
                denial_reason=wall_id,
                bucket_a_immutable_wall=True,
                bucket_a_wall_id=wall_id,
                bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
            )

        # Wall 2: captcha_or_turnstile -> TIER_B / BLOCKED_BY_CAPTCHA
        active_captcha_flags = [f for f in _CAPTCHA_CONTEXT_FLAGS if ctx.get(f)]
        captcha_phrase = _matches_any_phrase(
            combined_tokens, combined_token_set, _CAPTCHA_PHRASES
        )
        if active_captcha_flags or captcha_phrase is not None:
            wall_id = "captcha_or_turnstile"
            detail = (
                f"context flags {','.join(active_captcha_flags)}"
                if active_captcha_flags
                else f"matched '{captcha_phrase}'"
            )
            return HardWallCheckResult(
                blocked=True,
                wall_id=wall_id,
                tier="TIER_B",
                rule_id="BLOCKED_BY_CAPTCHA",
                reason=f"Immutable hard wall: CAPTCHA or anti-bot challenge detected ({detail}).",
                handoff_hint="Complete the CAPTCHA or Turnstile challenge directly in the visible window.",
                denial_reason="BLOCKED_BY_CAPTCHA",
                bucket_a_immutable_wall=True,
                bucket_a_wall_id=wall_id,
                bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
            )

        # Wall 3: missing_login_or_mfa -> TIER_B / AUTH_REQUIRED
        active_auth_flags = [f for f in _AUTH_CONTEXT_FLAGS if ctx.get(f)]
        auth_phrase = _matches_any_phrase(
            combined_tokens, combined_token_set, _AUTH_PHRASES
        )
        if active_auth_flags or auth_phrase is not None:
            wall_id = "missing_login_or_mfa"
            detail = (
                f"context flags {','.join(active_auth_flags)}"
                if active_auth_flags
                else f"matched '{auth_phrase}'"
            )
            return HardWallCheckResult(
                blocked=True,
                wall_id=wall_id,
                tier="TIER_B",
                rule_id="AUTH_REQUIRED",
                reason=f"Immutable hard wall: login or MFA authentication required ({detail}).",
                handoff_hint="Complete login or MFA authentication directly in the visible window.",
                denial_reason="AUTH_REQUIRED",
                bucket_a_immutable_wall=True,
                bucket_a_wall_id=wall_id,
                bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
            )

        # Wall 4: kyc_identity_verification -> TIER_B / KYC_IDENTITY_VERIFICATION
        active_kyc_flags = [f for f in _KYC_CONTEXT_FLAGS if ctx.get(f)]
        kyc_phrase = _matches_any_phrase(
            combined_tokens, combined_token_set, _KYC_PHRASES
        )
        if active_kyc_flags or kyc_phrase is not None:
            wall_id = "kyc_identity_verification"
            detail = (
                f"context flags {','.join(active_kyc_flags)}"
                if active_kyc_flags
                else f"matched '{kyc_phrase}'"
            )
            return HardWallCheckResult(
                blocked=True,
                wall_id=wall_id,
                tier="TIER_B",
                rule_id="KYC_IDENTITY_VERIFICATION",
                reason=f"Immutable hard wall: KYC or identity verification required ({detail}).",
                handoff_hint="Complete KYC / identity verification directly as a human.",
                denial_reason="kyc_identity_verification",
                bucket_a_immutable_wall=True,
                bucket_a_wall_id=wall_id,
                bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
            )

        # Wall 5: outbound_financial_spend -> TIER_B / OUTBOUND_FINANCIAL_SPEND
        active_fin_flags = [f for f in _FINANCIAL_CONTEXT_FLAGS if ctx.get(f)]
        fin_phrase = _matches_any_phrase(
            combined_tokens, combined_token_set, _FINANCIAL_PHRASES
        )
        broadcast_match = _BROADCAST_FLAG_RE.search(sanitized_raw)
        if active_fin_flags or fin_phrase is not None or broadcast_match is not None:
            wall_id = "outbound_financial_spend"
            detail = (
                f"context flags {','.join(active_fin_flags)}"
                if active_fin_flags
                else (f"matched '{fin_phrase}'" if fin_phrase else "matched '--broadcast'")
            )
            return HardWallCheckResult(
                blocked=True,
                wall_id=wall_id,
                tier="TIER_B",
                rule_id="OUTBOUND_FINANCIAL_SPEND",
                reason=f"Immutable hard wall: outbound financial spend or tx broadcast blocked ({detail}).",
                handoff_hint="Confirm and execute outbound payments or on-chain broadcasts manually.",
                denial_reason="outbound_financial_spend",
                bucket_a_immutable_wall=True,
                bucket_a_wall_id=wall_id,
                bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
            )

        # Walls 6 & 7: for passive read/nav actions, exclude URL tokens from phrase matching
        # so reading docs URLs (e.g. /api/send-email, /sql/drop-database) does not false-positive.
        active_tokens = combined_tokens
        active_token_set = combined_token_set
        if is_passive_read:
            active_ctx_text = _strip_obfuscation(
                _unquote_bounded(_collect_active_context_text(ctx))
            )
            active_sanitized = _EVM_ADDRESS_RE.sub(
                "", f"{decoded_action} {active_ctx_text}".strip()
            )
            active_tokens = _tokenize(active_sanitized)
            active_token_set = frozenset(active_tokens)

        # Wall 6: destructive_irreversible_mutation -> TIER_B / DESTRUCTIVE_PRODUCTION_ACTION
        active_destructive_flags = [f for f in _DESTRUCTIVE_CONTEXT_FLAGS if ctx.get(f)]
        destructive_phrase = _matches_any_phrase(
            active_tokens, active_token_set, _DESTRUCTIVE_PHRASES
        )
        prod_destructive = bool(
            (active_token_set & _PROD_ENV_TOKENS)
            and (active_token_set & _DESTRUCTIVE_VERBS)
        )
        if active_destructive_flags or destructive_phrase is not None or prod_destructive:
            wall_id = "destructive_irreversible_mutation"
            detail = (
                f"context flags {','.join(active_destructive_flags)}"
                if active_destructive_flags
                else (
                    f"matched '{destructive_phrase}'"
                    if destructive_phrase is not None
                    else "production environment destructive verb"
                )
            )
            return HardWallCheckResult(
                blocked=True,
                wall_id=wall_id,
                tier="TIER_B",
                rule_id="DESTRUCTIVE_PRODUCTION_ACTION",
                reason=f"Immutable hard wall: destructive irreversible mutation blocked ({detail}).",
                handoff_hint="Confirm destructive or irreversible production operations manually.",
                denial_reason=wall_id,
                bucket_a_immutable_wall=True,
                bucket_a_wall_id=wall_id,
                bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
            )

        # Wall 7: external_public_comms -> TIER_B / EXTERNAL_PUBLIC_COMMS
        active_comms_flags = [f for f in _EXTERNAL_COMMS_CONTEXT_FLAGS if ctx.get(f)]
        comms_phrase = _matches_any_phrase(
            active_tokens, active_token_set, _EXTERNAL_COMMS_PHRASES
        )
        has_mailto = "mailto:" in sanitized_raw.lower()
        if active_comms_flags or comms_phrase is not None or has_mailto:
            wall_id = "external_public_comms"
            detail = (
                f"context flags {','.join(active_comms_flags)}"
                if active_comms_flags
                else (f"matched '{comms_phrase}'" if comms_phrase is not None else "matched 'mailto:'")
            )
            return HardWallCheckResult(
                blocked=True,
                wall_id=wall_id,
                tier="TIER_B",
                rule_id="EXTERNAL_PUBLIC_COMMS",
                reason=f"Immutable hard wall: external public communication blocked ({detail}).",
                handoff_hint="Review and send external messages or public posts manually.",
                denial_reason=wall_id,
                bucket_a_immutable_wall=True,
                bucket_a_wall_id=wall_id,
                bucket_a_class=BUCKET_A_IMMUTABLE_HARD_WALLS[wall_id],
                receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
            )

        return HardWallCheckResult(blocked=False)

    def resolve_submission_category(
        self,
        action: str,
        context: Mapping[str, Any] | None = None,
    ) -> str:
        """Resolve a vetted submission category from *context* or *action*."""
        ctx: Mapping[str, Any] = context if context is not None else {}
        for key in ("submission_category", "standing_authority_category", "action_category"):
            raw = ctx.get(key)
            if isinstance(raw, str):
                norm = _normalize_key(raw)
                if norm in VETTED_SUBMISSION_CATEGORIES:
                    return norm
        action_norm = _normalize_key("" if action is None else str(action))
        if action_norm in VETTED_SUBMISSION_CATEGORIES:
            return action_norm
        return ""

    def evaluate_vetted_submission(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "browser",
        context: Mapping[str, Any] | None = None,
    ) -> StandingAuthorityDecision:
        """Evaluate whether a vetted submission is authorized under Standing Authority."""
        ctx: Mapping[str, Any] = context if context is not None else {}

        # 1. Always enforce all 5 immutable Bucket-A hard walls first.
        wall = self.check_immutable_hard_walls(action, target, ctx)
        if wall.blocked:
            decision = StandingAuthorityDecision(
                authorized=False,
                tier=wall.tier,
                rule_id=wall.rule_id,
                reason=wall.reason,
                category=self.resolve_submission_category(action, ctx),
                handoff_hint=wall.handoff_hint,
                denial_reason=wall.denial_reason,
                bucket_a_immutable_wall=True,
                bucket_a_wall_id=wall.wall_id,
                bucket_a_class=wall.bucket_a_class,
                receipt_kind=BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
            )
            _emit_standing_authority_effect(
                action="evaluate_vetted_submission",
                consumer_id="fractalpus.ghost_hands.tier_policy.TierPolicy",
                activation_mechanism="StandingAuthorityEnvelope.evaluate_vetted_submission",
                before="vetted_submission:pending",
                after=f"vetted_submission:blocked:{wall.rule_id}",
                receipt_id=f"standing_authority:{wall.rule_id}",
                effective=False,
                detail={
                    "wall_id": wall.wall_id,
                    "rule_id": wall.rule_id,
                    "surface": surface,
                    "bucket_a_immutable_wall": True,
                    "bucket_a_wall_id": wall.wall_id,
                    "bucket_a_class": wall.bucket_a_class,
                    "receipt_kind": BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND,
                },
            )
            return decision

        # 2. Envelope must be explicitly enabled.
        if self.enabled is not True:
            decision = StandingAuthorityDecision(
                authorized=False,
                tier="TIER_B",
                rule_id="STANDING_AUTHORITY_DISABLED",
                reason="Standing Authority envelope is disabled; human confirmation required.",
                category=self.resolve_submission_category(action, ctx),
                handoff_hint="Enable standing_authority in .ops/fractalpus.json or confirm manually.",
                denial_reason="standing_authority_disabled",
            )
            _emit_standing_authority_effect(
                action="evaluate_vetted_submission",
                consumer_id="fractalpus.ghost_hands.tier_policy.TierPolicy",
                activation_mechanism="StandingAuthorityEnvelope.evaluate_vetted_submission",
                before="vetted_submission:pending",
                after="vetted_submission:denied:STANDING_AUTHORITY_DISABLED",
                receipt_id="standing_authority:STANDING_AUTHORITY_DISABLED",
                effective=False,
                detail={"rule_id": decision.rule_id, "surface": surface},
            )
            return decision

        # 3. Resolve vetted submission category.
        category = self.resolve_submission_category(action, ctx)
        if not category:
            return StandingAuthorityDecision(
                authorized=False,
                tier="TIER_B",
                rule_id="STANDING_AUTHORITY_CATEGORY_NOT_AUTHORIZED",
                reason=f"Action '{action}' is not in vetted Standing Authority categories.",
                handoff_hint="Review and approve this action manually.",
                denial_reason="standing_authority_category_not_authorized",
            )

        # 4. Check that category policy is not explicitly disabled/zero-auto-submit.
        policy_value = (
            self.security_portal_submissions
            if category == "security_portal_submission"
            else self.escrowed_oss_bounty_prs
        )
        if _is_policy_disabled(policy_value):
            return StandingAuthorityDecision(
                authorized=False,
                tier="TIER_B",
                rule_id="STANDING_AUTHORITY_CATEGORY_DISABLED",
                reason=f"Standing Authority policy for '{category}' is disabled ('{policy_value}').",
                category=category,
                handoff_hint="Confirm submission manually or update standing_authority policy.",
                denial_reason="standing_authority_category_disabled",
            )

        # 5. Reject banned static HTML proxy / mockup modes in context.
        if ctx.get("is_static_html_mockup") is True or ctx.get("used_static_html_proxy") is True:
            return StandingAuthorityDecision(
                authorized=False,
                tier="TIER_B",
                rule_id="STATIC_HTML_PROXY_BANNED",
                reason="Static HTML mockup / staging proxy is banned under Standing Authority.",
                category=category,
                handoff_hint="Execute against the real live target in auto_dual browser mode.",
                denial_reason="INTENT_META_SUBSTITUTION",
            )
        for key in _PROVENANCE_KEYS:
            banned = _is_banned_proxy_value(ctx.get(key))
            if banned is not None:
                return StandingAuthorityDecision(
                    authorized=False,
                    tier="TIER_B",
                    rule_id="STATIC_HTML_PROXY_BANNED",
                    reason=f"Banned proxy mode '{banned}' in context '{key}'.",
                    category=category,
                    handoff_hint="Execute against the real live target in auto_dual browser mode.",
                    denial_reason="INTENT_META_SUBSTITUTION",
                )

        # 6. Validate DeliverableQAReceiptV1.
        qa_result = self.validate_qa_receipt(ctx.get("qa_receipt"))
        if not qa_result.valid:
            decision = StandingAuthorityDecision(
                authorized=False,
                tier="TIER_B",
                rule_id=qa_result.rule_id,
                reason=qa_result.reason,
                category=category,
                handoff_hint="Provide a valid DeliverableQAReceiptV1 with live actuation verification.",
                denial_reason=qa_result.denial_reason,
                qa_receipt_id=qa_result.receipt_id,
            )
            _emit_standing_authority_effect(
                action="evaluate_vetted_submission",
                consumer_id="fractalpus.ghost_hands.tier_policy.TierPolicy",
                activation_mechanism="StandingAuthorityEnvelope.evaluate_vetted_submission",
                before="vetted_submission:pending",
                after=f"vetted_submission:denied:{qa_result.rule_id}",
                receipt_id=f"standing_authority:{qa_result.rule_id}",
                effective=False,
                detail={"category": category, "rule_id": qa_result.rule_id, "surface": surface},
            )
            return decision

        # 7. All checks passed -> TIER_A autonomous authorization.
        decision = StandingAuthorityDecision(
            authorized=True,
            tier="TIER_A",
            rule_id=STANDING_AUTHORITY_RULE_ID,
            reason=(
                f"Standing Authority (rev {self.locked_revision}) authorized vetted "
                f"'{category}' with verified DeliverableQAReceiptV1."
            ),
            category=category,
            qa_receipt_id=qa_result.receipt_id,
        )
        _emit_standing_authority_effect(
            action="evaluate_vetted_submission",
            consumer_id="fractalpus.ghost_hands.tier_policy.TierPolicy",
            activation_mechanism="StandingAuthorityEnvelope.evaluate_vetted_submission",
            before="vetted_submission:pending",
            after=f"vetted_submission:authorized:{category}",
            receipt_id=qa_result.receipt_id or f"standing_authority:{category}",
            effective=True,
            detail={
                "category": category,
                "rule_id": STANDING_AUTHORITY_RULE_ID,
                "surface": surface,
                "locked_revision": self.locked_revision,
            },
        )
        return decision


def hydrate_standing_authority_summary(
    repo_root: Path | str = ".",
    *,
    config_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a compact, secret-free summary dict for SessionStart / ShiftCapsuleV1 hydration."""
    env = StandingAuthorityEnvelope.load(repo_root, config_override=config_override)
    return {
        "enabled": env.enabled,
        "authorized_by": env.authorized_by,
        "locked_revision": env.locked_revision,
        "browser_mode": env.browser_mode,
        "security_portal_submissions": env.security_portal_submissions,
        "escrowed_oss_bounty_prs": env.escrowed_oss_bounty_prs,
        "ban_static_html_staging_proxy": env.ban_static_html_staging_proxy,
        "require_deliverable_qa_receipt_v1": env.require_deliverable_qa_receipt_v1,
        "hard_immutable_walls": list(env.hard_immutable_walls),
    }


def render_session_start_standing_authority_block(
    repo_root: Path | str = ".",
    *,
    config_override: Mapping[str, Any] | None = None,
) -> str:
    """Render a compact, path-free prompt block for SessionStart hydration."""
    summary = hydrate_standing_authority_summary(
        repo_root, config_override=config_override
    )
    status = "ENABLED" if summary["enabled"] else "DISABLED (fail-closed)"
    walls = ", ".join(summary["hard_immutable_walls"])
    lines = [
        f"[STANDING_AUTHORITY] status={status} rev={summary['locked_revision']} browser_mode={summary['browser_mode']}",
        f"  security_portal_submissions={summary['security_portal_submissions'] or 'unset'}",
        f"  escrowed_oss_bounty_prs={summary['escrowed_oss_bounty_prs'] or 'unset'}",
        f"  qa_receipt_required={summary['require_deliverable_qa_receipt_v1']} ban_static_html_proxy={summary['ban_static_html_staging_proxy']}",
        f"  immutable_hard_walls=[{walls}]",
    ]
    return "\n".join(lines)


__all__ = [
    "BANNED_PROXY_PROVENANCES",
    "BUCKET_A_IMMUTABLE_HARD_WALLS",
    "BUCKET_A_IMMUTABLE_WALL_RECEIPT_KIND",
    "DESTRUCTIVE_CONTEXT_FLAGS",
    "DESTRUCTIVE_PHRASES",
    "DESTRUCTIVE_PROD_ENV_TOKENS",
    "DESTRUCTIVE_VERBS",
    "EXTERNAL_COMMS_CONTEXT_FLAGS",
    "EXTERNAL_COMMS_PHRASES",
    "HardWallCheckResult",
    "IMMUTABLE_HARD_WALLS",
    "PASSIVE_READ_OR_NAV_ACTIONS",
    "QA_RECEIPT_SCHEMA_VERSION",
    "QAReceiptValidationResult",
    "STANDING_AUTHORITY_RULE_ID",
    "StandingAuthorityDecision",
    "StandingAuthorityEnvelope",
    "VETTED_SUBMISSION_CATEGORIES",
    "hydrate_standing_authority_summary",
    "render_session_start_standing_authority_block",
]
