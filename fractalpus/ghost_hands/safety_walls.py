"""Consolidated Ghost Hands safety walls, Tier A/B policy, input purity, privacy rail, and errors.

Unifies into a single self-contained module:
1. Five Immutable Hard Safety Walls (``FIVE_IMMUTABLE_HARD_WALLS``).
2. Fail-closed Tier A autonomous / Tier B human-pause policy engine
   (``SafetyWallGate``, ``TierPolicy``, ``ActionTier``, ``PolicyDecision``,
   ``fence_untrusted_web_content``, ``is_fenced_web_content``).
3. Canon Law 1 hardware-input purity gate (``INPUT_PURITY_EXIT_CODE = 3``,
   ``InputPurityVerdict``, ``InputPurityViolation``, ``verify_input_purity``,
   ``assert_hardware_input_only``).
4. Hard Local-Only Privacy Rail & ``#000000`` redaction verification
   (``PrivatePathViolationError``, ``is_inside_git_repo_or_worktree``,
   ``validate_private_capture_path``, ``validate_private_output_dir``,
   ``redact_sensitive_regions_black``, ``verify_redacted_regions_black``).
5. Typed Ghost Hands error hierarchy (``GhostHandsError`` and subclasses).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import tempfile
import threading
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from fractalpus.ghost_hands.perception import decode_png, encode_png
from fractalpus.ghost_hands.tier_b_consent_journal import TierBConsentJournal

# ---------------------------------------------------------------------------
# Constants: 5 Immutable Hard Safety Walls & Canon Law 1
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

INPUT_PURITY_EXIT_CODE: int = 3
DEFAULT_FOREGROUND_COPILOT_TTL_SECONDS: float = 30.0


@dataclass
class ForegroundCopilotLease:
    """Short-TTL foreground_copilot lease that auto-disarms on expiry or focus loss."""

    lease_id: str
    armed_at: float
    ttl_seconds: float
    expires_at: float
    foreground_window: str | None = None
    disarmed_reason: str | None = None

VALID_HARDWARE_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_down",
        "mouse_up",
        "mouse_drag",
        "mouse_scroll",
        "key_down",
        "key_up",
        "key_press",
        "key_chord",
        "scancode",
        "send_input",
        "cgevent",
        "uinput",
    }
)

VALID_HARDWARE_BACKENDS: frozenset[str] = frozenset(
    {
        "sendinput",
        "win32_sendinput",
        "cgevent",
        "evdev",
        "uinput",
        "xdotool_xtest",
        "hardware_hid",
        "os_hardware",
    }
)

BANNED_INPUT_BACKENDS: frozenset[str] = frozenset(
    {
        "mock",
        "synthetic",
        "cdp",
        "wm_settext",
        "osc",
        "rpc",
        "cli",
        "api",
        "script",
    }
)

_BANNED_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_HEADLESS_BG", re.compile(r"\s--background\b", re.IGNORECASE), "--background"),
    ("SHORTCUT_HEADLESS_PY", re.compile(r"\s--python\b", re.IGNORECASE), "--python"),
    ("SHORTCUT_HTTP_API", re.compile(r"\burllib\b", re.IGNORECASE), "urllib"),
    ("SHORTCUT_HTTP_API", re.compile(r"\bcurl\b", re.IGNORECASE), "curl"),
    ("SHORTCUT_HTTP_API", re.compile(r"\bwget\b", re.IGNORECASE), "wget"),
    ("SHORTCUT_HTTP_API", re.compile(r"\brequests\.get\b", re.IGNORECASE), "requests.get"),
    ("SHORTCUT_HTTP_API", re.compile(r"\brequests\.post\b", re.IGNORECASE), "requests.post"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bRuntime\.evaluate\b"), "Runtime.evaluate"),
    (
        "SHORTCUT_CDP_INJECT",
        re.compile(r"\bPage\.addScriptToEvaluateOnNewDocument\b"),
        "Page.addScriptToEvaluateOnNewDocument",
    ),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE), "WM_SETTEXT"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bSendMessage\b", re.IGNORECASE), "SendMessage"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bPostMessage\b", re.IGNORECASE), "PostMessage"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bosc_bypass\b", re.IGNORECASE), "osc_bypass"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\brpc_bypass\b", re.IGNORECASE), "rpc_bypass"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bprivate_osc\b", re.IGNORECASE), "private_osc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bprivate_rpc\b", re.IGNORECASE), "private_rpc"),
    ("SHORTCUT_CLI_API", re.compile(r"\bcli_bypass\b", re.IGNORECASE), "cli_bypass"),
    ("SHORTCUT_CLI_API", re.compile(r"\bapi_bypass\b", re.IGNORECASE), "api_bypass"),
)

# ---------------------------------------------------------------------------
# Typed error hierarchy
# ---------------------------------------------------------------------------


class GhostHandsError(RuntimeError):
    """Base exception for all Ghost Hands errors."""

    code: str = "ghost_hands_error"
    retryable: bool = False
    terminal: bool = False

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code: str = code if code is not None else self.__class__.code
        self.details: dict[str, Any] = dict(details) if details is not None else {}


class RetryableUIError(GhostHandsError):
    """UI error that may succeed if the observation or action is retried."""

    code: str = "retryable_ui_error"
    retryable: bool = True
    terminal: bool = False


class StaleLocatorError(RetryableUIError):
    """Raised when a referenced UI element locator is no longer valid."""

    code: str = "stale_locator"


class TransientUIError(RetryableUIError):
    """Raised for temporary UI state or timing failures."""

    code: str = "transient_ui_error"


class TerminalUIError(GhostHandsError):
    """UI error that cannot be resolved by retrying the same action."""

    code: str = "terminal_ui_error"
    retryable: bool = False
    terminal: bool = True


class AuthGateError(TerminalUIError):
    """Raised when an operation is blocked by an authentication or challenge gate."""

    code: str = "auth_gate"


class BlockedOriginError(TerminalUIError):
    """Raised when an operation targets a disallowed or blocked origin."""

    code: str = "blocked_origin"


class PermissionDeniedError(TerminalUIError):
    """Raised when an operation lacks required authorization or permission."""

    code: str = "permission_denied"


class KillSwitchError(TerminalUIError):
    """Raised when the Ghost Hands kill switch is engaged and halts execution."""

    code: str = "kill_switch"


class BudgetExhaustedError(GhostHandsError):
    """Raised when an execution or paid-tier budget has been exhausted."""

    code: str = "budget_exhausted"
    retryable: bool = False
    terminal: bool = False
    blocks_paid_tier_only: bool = True


class BridgeError(GhostHandsError):
    """Base exception for transport and framing errors in the Ghost Hands bridge."""

    code: str = "bridge_error"


class BridgeFrameSizeError(BridgeError):
    """Raised when a bridge message frame exceeds the permitted size limit."""

    code: str = "bridge_frame_size"


class BridgeBackpressureError(BridgeError):
    """Raised when the bridge queue or transport applies backpressure."""

    code: str = "bridge_backpressure"


def is_terminal_error(exc: BaseException) -> bool:
    """Return True if *exc* is a terminal Ghost Hands error."""
    return isinstance(exc, GhostHandsError) and bool(exc.terminal)


def is_retryable_error(exc: BaseException) -> bool:
    """Return True if *exc* is a retryable Ghost Hands error."""
    return isinstance(exc, GhostHandsError) and bool(exc.retryable)


def is_budget_error(exc: BaseException) -> bool:
    """Return True if *exc* is a :class:`BudgetExhaustedError`."""
    return isinstance(exc, BudgetExhaustedError)


# ---------------------------------------------------------------------------
# Untrusted web content fencing
# ---------------------------------------------------------------------------

_UNTRUSTED_TAG_NAME = "UNTRUSTED_WEB_CONTENT"
_OPEN_TAG_RE = re.compile(r"^\[UNTRUSTED_WEB_CONTENT(?:[ \t]+[^\]\r\n]*)?\]\r?\n")
_CLOSE_TAG = "[/UNTRUSTED_WEB_CONTENT]"
_EMBEDDED_TAG_RE = re.compile(r"\[\s*/?\s*UNTRUSTED_WEB_CONTENT[^\]]*\]?", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_OBFUSCATION_CHARS_RE = re.compile(
    r"[\u200b-\u200d\u2060\ufeff\u202a-\u202e\u2066-\u2069\u200e\u200f\U000e0000-\U000e007f]"
)
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_EVM_ADDRESS_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")
_SCHEMELESS_HOST_RE = re.compile(r"^[A-Za-z0-9.\[\]-]+(?::\d+)?(?:/.*)?$")
_SCHEME_PREFIX_RE = re.compile(r"^([a-z][a-z0-9+.-]*):")


def _neutralize_tag_match(match: re.Match[str]) -> str:
    return match.group(0).replace("[", "(").replace("]", ")")


def _sanitize_fenced_payload(payload: str) -> str:
    text = "" if payload is None else str(payload)
    while True:
        updated = _EMBEDDED_TAG_RE.sub(_neutralize_tag_match, text)
        if updated == text:
            return updated
        text = updated


def _sanitize_source_url(source_url: str) -> str:
    if source_url is None:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(source_url))
    cleaned = cleaned.replace("[", "(").replace("]", ")")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return _sanitize_fenced_payload(cleaned)


def fence_untrusted_web_content(payload: str, *, source_url: str = "") -> str:
    """Wrap untrusted web text in an escape-resistant canonical fence."""
    clean_payload = _sanitize_fenced_payload(payload)
    clean_url = _sanitize_source_url(source_url)
    if clean_url:
        open_tag = f"[{_UNTRUSTED_TAG_NAME} source={clean_url}]"
    else:
        open_tag = f"[{_UNTRUSTED_TAG_NAME}]"
    return f"{open_tag}\n{clean_payload}\n{_CLOSE_TAG}"


def is_fenced_web_content(text: str) -> bool:
    """Return True iff *text* has a single clean outer untrusted-content fence."""
    if not isinstance(text, str):
        return False
    candidate = text.strip()
    open_match = _OPEN_TAG_RE.match(candidate)
    if open_match is None or not candidate.endswith("\n" + _CLOSE_TAG):
        return False
    close_start = len(candidate) - len(_CLOSE_TAG)
    if close_start < open_match.end():
        return False
    inner = candidate[open_match.end() : close_start]
    return _EMBEDDED_TAG_RE.search(inner) is None


# ---------------------------------------------------------------------------
# Tokenization & hard-wall signal matching
# ---------------------------------------------------------------------------


def _strip_obfuscation(text: str) -> str:
    return "" if not text else _OBFUSCATION_CHARS_RE.sub("", str(text))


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


def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", str(text))
    return _TOKEN_RE.findall(spaced.lower())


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
        for idx in range(count - plen + 1):
            if tuple(tokens[idx : idx + plen]) == phrase:
                return "_".join(phrase)
    return None


_SECRET_CONTEXT_FLAGS = (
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

_CAPTCHA_CONTEXT_FLAGS = (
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

_AUTH_CONTEXT_FLAGS = (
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

_KYC_CONTEXT_FLAGS = (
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

_FINANCIAL_CONTEXT_FLAGS = (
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

_DESTRUCTIVE_PHRASES = _compile_phrases(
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
_EXTERNAL_COMMS_PHRASES = _compile_phrases(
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

_ACCOUNT_SECURITY_PHRASES = _compile_phrases(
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

_PASSIVE_READ_OR_NAV_ACTIONS = frozenset(
    {
        "browse",
        "research",
        "read",
        "read_payload",
        "read_dom",
        "read_text",
        "read_page",
        "navigate",
        "goto",
        "open",
        "open_tab",
        "extract",
        "extract_text",
        "search",
        "scroll",
        "axtree",
        "axtree_snapshot",
        "dom_read",
        "dom_snapshot",
        "snapshot",
        "screenshot",
        "inspect",
        "get_text",
        "get_title",
        "get_url",
        "query",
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
        "probe",
        "status",
    }
)

_DESKTOP_READ_PROBES = frozenset(
    {
        "capture",
        "screenshot",
        "dxgi_capture",
        "printwindow",
        "uia_probe",
        "uia_snapshot",
        "vision_probe",
        "inspect",
        "read",
        "snapshot",
        "list_windows",
        "window_info",
        "get_tree",
        "focus_check",
        "probe",
        "status",
        "axtree_snapshot",
        "pixel_diff",
        "locate",
        "hover",
    }
)

_DESKTOP_ACTIONS = frozenset(
    {
        "move",
        "mouse_move",
        "click",
        "left_click",
        "right_click",
        "double_click",
        "middle_click",
        "mouse_down",
        "mouse_up",
        "drag",
        "drag_drop",
        "scroll",
        "scroll_horizontal",
        "wheel",
        "key_press",
        "press_key",
        "key_down",
        "key_up",
        "key_chord",
        "hotkey",
        "shortcut",
        "type_unicode",
        "type_text",
        "text_input",
        "type",
        "input",
        "press",
        "launch_app",
        "launch",
        "focus_window",
        "focus",
        "resize_window",
        "move_window",
        "minimize_window",
        "maximize_window",
        "close_window",
        "close",
        "invoke",
        "select",
        "fill",
        "submit",
        "wait",
    }
)

_LOCAL_SAFE_UI_ACTIONS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "fill",
        "type",
        "type_text",
        "type_unicode",
        "input",
        "submit",
        "submit_form",
        "form_submit",
        "select",
        "check",
        "uncheck",
        "press",
        "press_key",
        "key_press",
        "key_chord",
        "hotkey",
        "clear",
        "focus",
        "hover",
        "drag",
        "toggle",
        "reset",
        "scroll",
        "wait",
        "test",
        "interact",
    }
)

_DEFAULT_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_DANGEROUS_SCHEMES = frozenset({"javascript", "data", "file", "vbscript", "ftp"})
_LOCAL_HTTP_SCHEMES = frozenset({"http", "https", ""})
_CANONICAL_DESKTOP_TIERS = frozenset(
    {"isolated_hdesk", "watchable_os_desktop", "foreground_copilot"}
)


def _normalize_desktop_tier(tier: str | None) -> str:
    if not isinstance(tier, str) or not tier.strip():
        return "isolated_hdesk"
    cleaned = tier.strip().lower()
    return "watchable_os_desktop" if cleaned == "watchable_vd" else cleaned


def _default_port(scheme: str) -> int | None:
    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    return None


def _extract_dangerous_scheme(target: str) -> str | None:
    if not target:
        return None
    for candidate in (target, _unquote_bounded(target)):
        cleaned = _CONTROL_CHARS_RE.sub("", candidate).strip().lower()
        match = _SCHEME_PREFIX_RE.match(cleaned)
        if match is not None and match.group(1) in _DANGEROUS_SCHEMES:
            return match.group(1)
    return None


def _parse_target(target: str) -> tuple[bool, str, str, str, str, str, int | None, bool]:
    raw = (target or "").strip()
    if not raw:
        return (False, "", "", "", "", "", None, False)
    has_backslash = "\\" in raw
    if "://" in raw:
        try:
            parts = urlsplit(raw)
        except ValueError:
            return (False, "", "", "", "", "", None, has_backslash)
        scheme = parts.scheme.lower()
        hostname = (parts.hostname or "").lower().rstrip(".")
        if not hostname:
            return (False, "", "", "", "", "", None, has_backslash)
        try:
            port = parts.port
        except ValueError:
            return (False, "", "", "", "", "", None, True)
        authority_invalid = has_backslash or parts.username is not None or parts.password is not None
        return (
            True,
            scheme,
            hostname,
            (parts.path or "").lower(),
            (parts.query or "").lower(),
            (parts.fragment or "").lower(),
            port,
            authority_invalid,
        )
    if any(ch.isspace() for ch in raw):
        return (False, "", "", "", "", "", None, has_backslash)
    if _SCHEMELESS_HOST_RE.match(raw) and (
        "." in raw or ":" in raw or "/" in raw or raw.lower() == "localhost"
    ):
        try:
            parts = urlsplit(f"http://{raw}")
        except ValueError:
            return (False, "", "", "", "", "", None, has_backslash)
        hostname = (parts.hostname or "").lower().rstrip(".")
        if hostname and (hostname in _DEFAULT_LOCAL_HOSTS or "." in hostname or parts.port is not None):
            try:
                port = parts.port
            except ValueError:
                return (False, "", "", "", "", "", None, True)
            authority_invalid = has_backslash or parts.username is not None or parts.password is not None
            return (
                True,
                "",
                hostname,
                (parts.path or "").lower(),
                (parts.query or "").lower(),
                (parts.fragment or "").lower(),
                port,
                authority_invalid,
            )
    return (False, "", "", "", "", "", None, has_backslash)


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


# ---------------------------------------------------------------------------
# Tier A / Tier B Policy Engine & SafetyWallGate
# ---------------------------------------------------------------------------


class ActionTier(str, Enum):
    """Execution authorization tier for Ghost Hands actions."""

    TIER_A_AUTONOMOUS = "TIER_A"
    TIER_B_HUMAN_CONFIRM = "TIER_B"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class SeatPauseState:
    """Per-seat isolation state for Tier B safety-wall pauses, resumes, and aborts."""

    seat_id: str
    status: str  # "running" | "paused" | "resumed" | "aborted"
    hard_wall_id: str = ""
    tier: str = ""
    rule_id: str = ""
    reason: str = ""
    decision: dict[str, Any] | None = None
    updated_at: float = 0.0
    action_fingerprint: str = ""
    consent_token: str = ""
    human_decision: str = ""
    stage_b_paused: bool = False
    receipt_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


_VALID_HUMAN_RESUME_DECISIONS: frozenset[str] = frozenset({"approve", "approved", "resume"})


def compute_action_fingerprint(
    seat_id: str,
    action: str,
    target: str = "",
    surface: str = "browser",
    rule_id: str = "",
    hard_wall_id: str = "",
) -> str:
    """Return a deterministic SHA-256 fingerprint for a normalized Tier B action."""
    payload = json.dumps(
        {
            "seat_id": str(seat_id or "").strip(),
            "action": str(action or "").strip().lower(),
            "target": str(target or "").strip().lower(),
            "surface": str(surface or "browser").strip().lower(),
            "rule_id": str(rule_id or "").strip().upper(),
            "hard_wall_id": str(hard_wall_id or "").strip().lower(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON to ``path`` via same-dir temp file + flush + fsync + replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(dict(payload), sort_keys=True, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".consent-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class PolicyDecision:
    """Immutable decision produced by :class:`TierPolicy` / :class:`SafetyWallGate`."""

    tier: str
    allowed: bool
    requires_human_handoff: bool
    reason: str
    rule_id: str
    action: str
    target: str = ""
    surface: str = "browser"
    scope_isolated: bool = True
    kill_switch_engaged: bool = False
    handoff_hint: str = ""
    denial_reason: str | None = None
    hard_wall_id: str = ""
    hard_wall_class: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def check_five_immutable_hard_walls(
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
    decoded_action = _strip_obfuscation(_unquote_bounded("" if action is None else str(action)))
    decoded_target = _strip_obfuscation(_unquote_bounded("" if target is None else str(target)))
    decoded_ctx = _strip_obfuscation(_unquote_bounded(_collect_context_text(ctx)))
    combined_raw = f"{decoded_action} {decoded_target} {decoded_ctx}".strip()
    sanitized_raw = _EVM_ADDRESS_RE.sub("", combined_raw)
    tokens = _tokenize(sanitized_raw)
    token_set = frozenset(tokens)

    # 1. secret_keystore_or_private_key_access -> BLOCKED
    active_secret = [f for f in _SECRET_CONTEXT_FLAGS if ctx.get(f)]
    secret_hit = _matches_any_phrase(tokens, token_set, _SECRET_PHRASES)
    if active_secret or secret_hit is not None or _SECRET_PATH_RE.search(sanitized_raw) is not None:
        detail = f"flags={','.join(active_secret)}" if active_secret else (secret_hit or "secret_path")
        return (
            "secret_keystore_or_private_key_access",
            ActionTier.BLOCKED.value,
            f"Immutable hard wall triggered: secret keystore or private key access ({detail}).",
        )

    # 2. captcha_or_turnstile -> TIER_B
    active_captcha = [f for f in _CAPTCHA_CONTEXT_FLAGS if ctx.get(f)]
    captcha_hit = _matches_any_phrase(tokens, token_set, _CAPTCHA_PHRASES)
    if active_captcha or captcha_hit is not None:
        detail = f"flags={','.join(active_captcha)}" if active_captcha else captcha_hit
        return (
            "captcha_or_turnstile",
            ActionTier.TIER_B_HUMAN_CONFIRM.value,
            f"Immutable hard wall triggered: CAPTCHA or anti-bot challenge ({detail}).",
        )

    # 3. missing_login_or_mfa -> TIER_B
    active_auth = [f for f in _AUTH_CONTEXT_FLAGS if ctx.get(f)]
    auth_hit = _matches_any_phrase(tokens, token_set, _AUTH_PHRASES)
    if active_auth or auth_hit is not None:
        detail = f"flags={','.join(active_auth)}" if active_auth else auth_hit
        return (
            "missing_login_or_mfa",
            ActionTier.TIER_B_HUMAN_CONFIRM.value,
            f"Immutable hard wall triggered: login or MFA required ({detail}).",
        )

    # 4. kyc_identity_verification -> TIER_B
    active_kyc = [f for f in _KYC_CONTEXT_FLAGS if ctx.get(f)]
    kyc_hit = _matches_any_phrase(tokens, token_set, _KYC_PHRASES)
    if active_kyc or kyc_hit is not None:
        detail = f"flags={','.join(active_kyc)}" if active_kyc else kyc_hit
        return (
            "kyc_identity_verification",
            ActionTier.TIER_B_HUMAN_CONFIRM.value,
            f"Immutable hard wall triggered: KYC or identity verification ({detail}).",
        )

    # 5. outbound_financial_spend -> TIER_B
    active_fin = [f for f in _FINANCIAL_CONTEXT_FLAGS if ctx.get(f)]
    fin_hit = _matches_any_phrase(tokens, token_set, _FINANCIAL_PHRASES)
    if active_fin or fin_hit is not None or _BROADCAST_FLAG_RE.search(sanitized_raw) is not None:
        detail = f"flags={','.join(active_fin)}" if active_fin else (fin_hit or "--broadcast")
        return (
            "outbound_financial_spend",
            ActionTier.TIER_B_HUMAN_CONFIRM.value,
            f"Immutable hard wall triggered: outbound financial spend ({detail}).",
        )

    return None


class TierPolicy:
    """Fail-closed Tier A / Tier B policy evaluator for browser and desktop actions."""

    def __init__(
        self,
        *,
        repo_root: Path | str = ".",
        kill_switch_path: Path | str | None = None,
        consent_state_path: Path | str | None = None,
        consent_journal_path: Path | str | None = None,
        allowlisted_origins: Iterable[str] = (),
        extra_local_hosts: Iterable[str] = (),
    ) -> None:
        self.repo_root = Path(repo_root)
        if kill_switch_path is None:
            self.kill_switch_path = self.repo_root / ".ops" / "ghost_hands_kill_switch"
        else:
            ks_path = Path(kill_switch_path)
            self.kill_switch_path = ks_path if ks_path.is_absolute() else self.repo_root / ks_path

        if consent_state_path is None:
            self.consent_state_path: Path | None = None
        else:
            cs_path = Path(consent_state_path)
            self.consent_state_path = cs_path if cs_path.is_absolute() else self.repo_root / cs_path

        if consent_journal_path is None:
            self.consent_journal: TierBConsentJournal | None = None
        else:
            cj_path = Path(consent_journal_path)
            resolved_cj = cj_path if cj_path.is_absolute() else self.repo_root / cj_path
            self.consent_journal = TierBConsentJournal(resolved_cj)

        self._lock = threading.Lock()
        self._foreground_lease: ForegroundCopilotLease | None = None
        self._counts: dict[str, int] = {
            "tier_a_allowed": 0,
            "tier_b_paused": 0,
            "blocked": 0,
        }
        self._seat_states: dict[str, SeatPauseState] = {}
        self._seat_counts: dict[str, dict[str, int]] = {}

        if self.consent_state_path is not None and self.consent_state_path.exists():
            self.load_seat_states()

        self._extra_local_exact: set[str] = set()
        self._extra_local_suffixes: set[str] = set()
        for entry in extra_local_hosts:
            raw = str(entry).strip().lower()
            if not raw:
                continue
            if raw.startswith("*.") and len(raw) > 2:
                self._extra_local_suffixes.add(raw[1:].rstrip("."))
            else:
                self._extra_local_exact.add(raw.rstrip("."))

        self._allowlisted_origins: set[tuple[str, str, int | None]] = set()
        self._allowlisted_hosts: set[str] = set()
        self._allowlisted_suffixes: set[str] = set()
        for entry in allowlisted_origins:
            raw = str(entry).strip().lower()
            if not raw:
                continue
            if "://" in raw:
                is_url, scheme, host, _, _, _, port, invalid = _parse_target(raw)
                if is_url and scheme in {"http", "https"} and host and not invalid:
                    self._allowlisted_origins.add((scheme, host, port if port is not None else _default_port(scheme)))
            elif raw.startswith("*.") and len(raw) > 2:
                self._allowlisted_suffixes.add(raw[1:].rstrip("."))
            else:
                self._allowlisted_hosts.add(raw.rstrip("."))

    def open_consent_journal(self, journal_path: Path | str) -> TierBConsentJournal:
        """Open (or reopen) a crash-safe Tier B consent journal at ``journal_path``."""
        j_path = Path(journal_path)
        resolved = j_path if j_path.is_absolute() else self.repo_root / j_path
        self.consent_journal = TierBConsentJournal(resolved)
        return self.consent_journal

    def is_kill_switch_engaged(self) -> bool:
        """Return True if the kill-switch sentinel file exists or stat fails."""
        try:
            os.stat(self.kill_switch_path)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def get_counts(self) -> dict[str, int]:
        """Return a thread-safe shallow copy of policy decision counters."""
        with self._lock:
            return dict(self._counts)

    def get_seat_counts(self, seat_id: str) -> dict[str, int]:
        """Return a thread-safe shallow copy of decision counters for one seat."""
        with self._lock:
            return dict(
                self._seat_counts.get(
                    str(seat_id),
                    {"tier_a_allowed": 0, "tier_b_paused": 0, "blocked": 0},
                )
            )

    def get_seat_state(self, seat_id: str) -> SeatPauseState | None:
        """Return the isolated pause/lifecycle state for ``seat_id``, if any."""
        with self._lock:
            return self._seat_states.get(str(seat_id))

    def list_seat_states(self) -> dict[str, SeatPauseState]:
        """Return a thread-safe shallow copy of all tracked seat states."""
        with self._lock:
            return dict(self._seat_states)

    def persist_seat_states(self) -> Path | None:
        """Atomically persist all tracked seat pause/resume states to disk if configured."""
        if self.consent_state_path is None:
            return None
        with self._lock:
            snapshot = {sid: st.to_dict() for sid, st in self._seat_states.items()}
        _atomic_write_json(
            self.consent_state_path,
            {"schema_version": "1.0", "seats": snapshot},
        )
        return self.consent_state_path

    def load_seat_states(self) -> dict[str, SeatPauseState]:
        """Load persisted seat pause/resume states from disk if configured."""
        if self.consent_state_path is None or not self.consent_state_path.exists():
            return self.list_seat_states()
        try:
            raw = json.loads(self.consent_state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return self.list_seat_states()
        seats_raw = raw.get("seats") if isinstance(raw, Mapping) else None
        if not isinstance(seats_raw, Mapping):
            return self.list_seat_states()
        loaded: dict[str, SeatPauseState] = {}
        for sid, entry in seats_raw.items():
            if not isinstance(entry, Mapping):
                continue
            loaded[str(sid)] = SeatPauseState(
                seat_id=str(entry.get("seat_id") or sid),
                status=str(entry.get("status") or "paused"),
                hard_wall_id=str(entry.get("hard_wall_id") or ""),
                tier=str(entry.get("tier") or ""),
                rule_id=str(entry.get("rule_id") or ""),
                reason=str(entry.get("reason") or ""),
                decision=dict(entry["decision"]) if isinstance(entry.get("decision"), Mapping) else None,
                updated_at=float(entry.get("updated_at") or 0.0),
                action_fingerprint=str(entry.get("action_fingerprint") or ""),
                consent_token=str(entry.get("consent_token") or ""),
                human_decision=str(entry.get("human_decision") or ""),
                stage_b_paused=bool(entry.get("stage_b_paused", False)),
                receipt_id=str(entry.get("receipt_id") or ""),
            )
        with self._lock:
            self._seat_states.update(loaded)
        return self.list_seat_states()

    def pause_seat(
        self,
        seat_id: str,
        *,
        reason: str = "",
        hard_wall_id: str = "",
        tier: str = ActionTier.TIER_B_HUMAN_CONFIRM.value,
        rule_id: str = "MANUAL_SEAT_PAUSE",
        decision: dict[str, Any] | None = None,
        action_fingerprint: str = "",
        consent_token: str = "",
        human_decision: str = "",
        stage_b_paused: bool = False,
        receipt_id: str = "",
    ) -> SeatPauseState:
        """Pause a single seat without affecting any sibling seat."""
        sid = str(seat_id)
        fp = action_fingerprint or compute_action_fingerprint(
            sid,
            str((decision or {}).get("action") or rule_id),
            str((decision or {}).get("target") or ""),
            str((decision or {}).get("surface") or "desktop"),
            rule_id,
            hard_wall_id,
        )
        token = consent_token or secrets.token_urlsafe(16)
        rid = receipt_id or f"receipt-{uuid.uuid4().hex[:12]}"
        state = SeatPauseState(
            seat_id=sid,
            status="paused",
            hard_wall_id=hard_wall_id,
            tier=tier,
            rule_id=rule_id,
            reason=reason,
            decision=dict(decision) if isinstance(decision, Mapping) else None,
            updated_at=time.time(),
            action_fingerprint=fp,
            consent_token=token,
            human_decision=human_decision,
            stage_b_paused=bool(stage_b_paused),
            receipt_id=rid,
        )
        with self._lock:
            self._seat_states[sid] = state
        self.persist_seat_states()
        return state

    def resume_seat(
        self,
        seat_id: str,
        *,
        human_decision: str = "",
        action_fingerprint: str = "",
        consent_token: str = "",
        receipt_id: str = "",
    ) -> SeatPauseState:
        """Resume a single paused seat with fail-closed consent validation."""
        sid = str(seat_id)
        norm_decision = str(human_decision or "").strip().lower()
        with self._lock:
            current = self._seat_states.get(sid)
            if current is not None and current.stage_b_paused:
                raise PermissionDeniedError(
                    f"Seat '{sid}' is gated by Stage B (#5610) pause; auto-unpause or bypass is forbidden."
                )
            if current is not None and current.status == "paused":
                if norm_decision not in _VALID_HUMAN_RESUME_DECISIONS:
                    raise PermissionDeniedError(
                        f"Seat '{sid}' resume rejected: explicit human decision (approve/approved/resume) required."
                    )
                if current.action_fingerprint and action_fingerprint != current.action_fingerprint:
                    raise PermissionDeniedError(
                        f"Seat '{sid}' resume rejected: action_fingerprint mismatch."
                    )
                if current.consent_token and (
                    not consent_token
                    or not hmac.compare_digest(str(consent_token), current.consent_token)
                ):
                    raise PermissionDeniedError(
                        f"Seat '{sid}' resume rejected: missing or mismatched consent_token."
                    )
            elif current is not None and current.status == "resumed":
                if current.action_fingerprint and action_fingerprint and action_fingerprint != current.action_fingerprint:
                    raise PermissionDeniedError(
                        f"Seat '{sid}' resume replay rejected: action_fingerprint mismatch."
                    )
                if current.consent_token and consent_token and not hmac.compare_digest(str(consent_token), current.consent_token):
                    raise PermissionDeniedError(
                        f"Seat '{sid}' resume replay rejected: consent_token mismatch."
                    )
                return current
            state = SeatPauseState(
                seat_id=sid,
                status="resumed",
                updated_at=time.time(),
                action_fingerprint=action_fingerprint or (current.action_fingerprint if current else ""),
                consent_token=consent_token or (current.consent_token if current else ""),
                human_decision=norm_decision or "approved",
                stage_b_paused=False,
                receipt_id=receipt_id or (current.receipt_id if current else f"receipt-{uuid.uuid4().hex[:12]}"),
            )
            self._seat_states[sid] = state
        self.persist_seat_states()
        return state

    def abort_seat(self, seat_id: str, *, reason: str = "aborted") -> SeatPauseState:
        """Abort a single seat without affecting any sibling seat."""
        sid = str(seat_id)
        state = SeatPauseState(
            seat_id=sid,
            status="aborted",
            tier=ActionTier.BLOCKED.value,
            rule_id="SEAT_ABORTED",
            reason=reason,
            updated_at=time.time(),
        )
        with self._lock:
            self._seat_states[sid] = state
        self.persist_seat_states()
        return state

    def clear_seat_state(self, seat_id: str) -> None:
        """Remove tracked state and counters for a single seat."""
        sid = str(seat_id)
        with self._lock:
            self._seat_states.pop(sid, None)
            self._seat_counts.pop(sid, None)
        self.persist_seat_states()

    def _record(
        self,
        decision: PolicyDecision,
        *,
        seat_id: str | None = None,
    ) -> PolicyDecision:
        if decision.kill_switch_engaged or decision.tier == ActionTier.BLOCKED.value:
            bucket = "blocked"
        elif decision.tier == ActionTier.TIER_A_AUTONOMOUS.value:
            bucket = "tier_a_allowed"
        else:
            bucket = "tier_b_paused"
        with self._lock:
            self._counts[bucket] += 1
            if seat_id is not None:
                sid = str(seat_id)
                sc = self._seat_counts.setdefault(
                    sid,
                    {"tier_a_allowed": 0, "tier_b_paused": 0, "blocked": 0},
                )
                sc[bucket] += 1
                if (not decision.allowed or decision.kill_switch_engaged) and decision.rule_id != "SEAT_ABORTED":
                    self._seat_states[sid] = SeatPauseState(
                        seat_id=sid,
                        status="paused",
                        hard_wall_id=decision.hard_wall_id,
                        tier=decision.tier,
                        rule_id=decision.rule_id,
                        reason=decision.reason,
                        decision=decision.to_dict(),
                        updated_at=time.time(),
                    )
        return decision

    def _is_strict_local_host(self, hostname: str) -> bool:
        if not hostname:
            return False
        if hostname in _DEFAULT_LOCAL_HOSTS:
            return True
        if hostname.endswith((".localhost", ".local")):
            return True
        if hostname in self._extra_local_exact:
            return True
        return any(hostname.endswith(s) for s in self._extra_local_suffixes)

    def _is_allowlisted_target(
        self,
        is_url: bool,
        scheme: str,
        hostname: str,
        port: int | None,
        *,
        authority_invalid: bool = False,
    ) -> bool:
        if not is_url or authority_invalid or not hostname or scheme not in _LOCAL_HTTP_SCHEMES:
            return False
        if scheme and self._allowlisted_origins:
            norm_port = port if port is not None else _default_port(scheme)
            if (scheme, hostname, norm_port) in self._allowlisted_origins:
                return True
        if hostname in self._allowlisted_hosts:
            return True
        return any(hostname.endswith(s) for s in self._allowlisted_suffixes)

    def arm_foreground_copilot(
        self,
        *,
        ttl_seconds: float = DEFAULT_FOREGROUND_COPILOT_TTL_SECONDS,
        foreground_window: str | int | None = None,
        now: float | None = None,
    ) -> ForegroundCopilotLease:
        """Arm a short-TTL foreground_copilot lease that auto-disarms on expiry or focus loss."""
        ttl = float(ttl_seconds)
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("ttl_seconds must be a positive finite number")
        ts = time.monotonic() if now is None else float(now)
        fg_win = None if foreground_window is None else str(foreground_window).strip()
        lease = ForegroundCopilotLease(
            lease_id=f"fg-{uuid.uuid4().hex[:12]}",
            armed_at=ts,
            ttl_seconds=ttl,
            expires_at=ts + ttl,
            foreground_window=fg_win if fg_win else None,
        )
        with self._lock:
            self._foreground_lease = lease
        return lease

    def disarm_foreground_copilot(self, *, reason: str = "manual_disarm") -> None:
        """Disarm any active foreground_copilot lease."""
        with self._lock:
            if self._foreground_lease is not None:
                self._foreground_lease.disarmed_reason = str(reason)
                self._foreground_lease = None

    def get_foreground_copilot_lease(self) -> ForegroundCopilotLease | None:
        """Return the current foreground_copilot lease if any (without mutating it)."""
        with self._lock:
            return self._foreground_lease

    def check_foreground_copilot_lease(
        self,
        *,
        current_foreground_window: str | int | None = None,
        now: float | None = None,
    ) -> tuple[bool, str | None]:
        """Validate the active foreground_copilot lease; auto-disarm on TTL expiry or focus loss."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            lease = self._foreground_lease
            if lease is None:
                return False, "foreground_copilot_not_armed"
            if ts >= lease.expires_at:
                lease.disarmed_reason = "ttl_expired"
                self._foreground_lease = None
                return False, "foreground_copilot_expired"
            if lease.foreground_window is not None and current_foreground_window is not None:
                cur_win = str(current_foreground_window).strip()
                if cur_win != lease.foreground_window:
                    lease.disarmed_reason = "focus_lost"
                    self._foreground_lease = None
                    return False, "foreground_copilot_focus_lost"
            return True, None

    def evaluate(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "browser",
        context: Mapping[str, Any] | None = None,
        arm_foreground_copilot: bool | None = None,
        seat_id: str | None = None,
    ) -> PolicyDecision:
        """Evaluate an action against the 5 Immutable Hard Walls and Tier A/B rules."""
        if seat_id is not None:
            seat_state = self.get_seat_state(seat_id)
            if seat_state is not None and seat_state.status == "aborted":
                return self._record(
                    PolicyDecision(
                        tier=ActionTier.BLOCKED.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"Seat '{seat_id}' is aborted ({seat_state.reason or 'aborted'}).",
                        rule_id="SEAT_ABORTED",
                        action="" if action is None else str(action),
                        target="" if target is None else str(target),
                        surface="browser" if surface is None else str(surface).strip().lower(),
                        denial_reason="seat_aborted",
                    ),
                    seat_id=seat_id,
                )
        decision = self._evaluate_core(
            action,
            target,
            surface=surface,
            context=context,
            arm_foreground_copilot=arm_foreground_copilot,
        )
        if seat_id is not None:
            sid = str(seat_id)
            if decision.kill_switch_engaged or decision.tier == ActionTier.BLOCKED.value:
                bucket = "blocked"
            elif decision.tier == ActionTier.TIER_A_AUTONOMOUS.value:
                bucket = "tier_a_allowed"
            else:
                bucket = "tier_b_paused"
            with self._lock:
                sc = self._seat_counts.setdefault(
                    sid,
                    {"tier_a_allowed": 0, "tier_b_paused": 0, "blocked": 0},
                )
                sc[bucket] += 1
                if not decision.allowed or decision.kill_switch_engaged:
                    self._seat_states[sid] = SeatPauseState(
                        seat_id=sid,
                        status="paused",
                        hard_wall_id=decision.hard_wall_id,
                        tier=decision.tier,
                        rule_id=decision.rule_id,
                        reason=decision.reason,
                        decision=decision.to_dict(),
                        updated_at=time.time(),
                        action_fingerprint=compute_action_fingerprint(
                            sid,
                            decision.action,
                            decision.target,
                            decision.surface,
                            decision.rule_id,
                            decision.hard_wall_id,
                        ),
                        consent_token=secrets.token_urlsafe(16),
                        stage_b_paused=bool(
                            decision.rule_id == "STAGE_B_PAUSED"
                            or (isinstance(context, Mapping) and context.get("stage_b_paused") is True)
                        ),
                        receipt_id=f"receipt-{uuid.uuid4().hex[:12]}",
                    )
                    should_persist = True
                else:
                    should_persist = False
            if should_persist:
                self.persist_seat_states()
        return decision

    def _evaluate_core(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "browser",
        context: Mapping[str, Any] | None = None,
        arm_foreground_copilot: bool | None = None,
    ) -> PolicyDecision:
        if context is not None and not isinstance(context, Mapping):
            return self._record(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Malformed action context type '{type(context).__name__}'; failing closed.",
                    rule_id="MALFORMED_ACTION_DESCRIPTOR",
                    action=str(action) if action is not None else "",
                    target=str(target) if target is not None else "",
                    surface="browser" if surface is None else str(surface).strip().lower(),
                    denial_reason="malformed_action_descriptor",
                )
            )
        if not isinstance(action, str) or not action.strip():
            return self._record(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason="Missing or invalid action descriptor; failing closed.",
                    rule_id="MALFORMED_ACTION_DESCRIPTOR",
                    action="" if action is None else str(action),
                    target="" if target is None else str(target),
                    surface="browser" if surface is None else str(surface).strip().lower(),
                    denial_reason="malformed_action_descriptor",
                )
            )
        if target is not None and not isinstance(target, str):
            return self._record(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Malformed action target type '{type(target).__name__}'; failing closed.",
                    rule_id="MALFORMED_ACTION_DESCRIPTOR",
                    action=action,
                    target=str(target),
                    surface="browser" if surface is None else str(surface).strip().lower(),
                    denial_reason="malformed_action_descriptor",
                )
            )
        ctx: Mapping[str, Any] = context if isinstance(context, Mapping) else {}
        action_str = action
        target_str = "" if target is None else target
        surface_str = "browser" if surface is None else str(surface).strip().lower()

        arm_values = (
            arm_foreground_copilot,
            ctx.get("arm_foreground_copilot"),
            ctx.get("copilot_armed"),
        )
        armed = (not any(v is False for v in arm_values)) and any(v is True for v in arm_values)

        if self.is_kill_switch_engaged():
            return self._record(
                PolicyDecision(
                    tier=ActionTier.BLOCKED.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Ghost Hands kill-switch engaged at {self.kill_switch_path.name}",
                    rule_id="KILL_SWITCH_ENGAGED",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    kill_switch_engaged=True,
                    handoff_hint="Remove the kill-switch sentinel file after review to resume.",
                )
            )

        wall_hit = check_five_immutable_hard_walls(action_str, target_str, ctx)
        if wall_hit is not None:
            wall_id, wall_tier, wall_reason = wall_hit
            return self._record(
                PolicyDecision(
                    tier=wall_tier,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=wall_reason,
                    rule_id=wall_id.upper(),
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    handoff_hint=f"Human intervention required for hard wall '{wall_id}'.",
                    denial_reason=wall_id,
                    hard_wall_id=wall_id,
                    hard_wall_class=IMMUTABLE_HARD_WALL_CLASSES.get(wall_id, ""),
                )
            )

        action_tokens = _tokenize(_strip_obfuscation(_unquote_bounded(action_str)))
        action_token_set = frozenset(action_tokens)
        action_key = "_".join(action_tokens)

        is_url, scheme, hostname, path, query, fragment, port, authority_invalid = _parse_target(
            _strip_obfuscation(target_str)
        )
        target_text = f"{hostname} {path} {query} {fragment}" if is_url else target_str
        target_tokens = _tokenize(_strip_obfuscation(_unquote_bounded(target_text)))
        combined_tokens = action_tokens + target_tokens
        combined_set = frozenset(combined_tokens)

        if _matches_any_phrase(combined_tokens, combined_set, _ACCOUNT_SECURITY_PHRASES) is not None:
            return self._record(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason="Account or security mutation requires human confirmation.",
                    rule_id="ACCOUNT_SECURITY_MUTATION",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    handoff_hint="Apply credential, 2FA, OAuth, or key changes manually.",
                )
            )

        is_passive = action_key in _PASSIVE_READ_OR_NAV_ACTIONS
        if not is_passive:
            prod_destructive = bool(
                (combined_set & _PROD_ENV_TOKENS) and (combined_set & _DESTRUCTIVE_VERBS)
            )
            if prod_destructive or _matches_any_phrase(combined_tokens, combined_set, _DESTRUCTIVE_PHRASES) is not None:
                return self._record(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason="Destructive or irreversible mutation requires human confirmation.",
                        rule_id="DESTRUCTIVE_PRODUCTION_ACTION",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        handoff_hint="Confirm destructive operations manually.",
                    )
                )

            active_comms = [f for f in _EXTERNAL_COMMS_CONTEXT_FLAGS if ctx.get(f)]
            if active_comms or _matches_any_phrase(action_tokens, action_token_set, _EXTERNAL_COMMS_PHRASES) is not None:
                return self._record(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason="External public communication requires human confirmation.",
                        rule_id="EXTERNAL_PUBLIC_COMMS",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        handoff_hint="Review and send external posts or messages manually.",
                    )
                )

        if surface_str in {"desktop", "computer"}:
            desktop_tier = _normalize_desktop_tier(
                ctx.get("desktop_tier") if isinstance(ctx.get("desktop_tier"), str) else "isolated_hdesk"
            )
            if desktop_tier not in _CANONICAL_DESKTOP_TIERS:
                return self._record(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"Unknown desktop tier '{desktop_tier}'; failing closed.",
                        rule_id="DESKTOP_UNKNOWN_FAIL_CLOSED",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                    )
                )
            if action_key in _DESKTOP_READ_PROBES:
                return self._record(
                    PolicyDecision(
                        tier=ActionTier.TIER_A_AUTONOMOUS.value,
                        allowed=True,
                        requires_human_handoff=False,
                        reason=f"Read-only desktop probe '{action_key}' permitted.",
                        rule_id="TIER_A_DESKTOP_PROBE",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                    )
                )
            if action_key in _DESKTOP_ACTIONS:
                lease_denial: str | None = None
                if desktop_tier == "foreground_copilot" and not armed:
                    cur_fg = ctx.get("current_foreground_window")
                    now_val = ctx.get("lease_now")
                    lease_ok, lease_denial = self.check_foreground_copilot_lease(
                        current_foreground_window=cur_fg,
                        now=float(now_val) if isinstance(now_val, (int, float)) and not isinstance(now_val, bool) else None,
                    )
                    if lease_ok:
                        armed = True
                if desktop_tier in {"isolated_hdesk", "watchable_os_desktop"} or armed:
                    return self._record(
                        PolicyDecision(
                            tier=ActionTier.TIER_A_AUTONOMOUS.value,
                            allowed=True,
                            requires_human_handoff=False,
                            reason=f"Desktop action '{action_key}' permitted on '{desktop_tier}'.",
                            rule_id="TIER_A_DESKTOP_ISOLATED" if desktop_tier != "foreground_copilot" else "TIER_A_DESKTOP_COPILOT_ARMED",
                            action=action_str,
                            target=target_str,
                            surface=surface_str,
                            scope_isolated=desktop_tier != "foreground_copilot",
                        )
                    )
                denial_code = lease_denial or "foreground_copilot_not_armed"
                if denial_code == "foreground_copilot_expired":
                    denial_msg = (
                        "foreground_copilot lease expired and was auto-disarmed. "
                        "Re-run with --arm-foreground (optional --arm-foreground-ttl <seconds>)."
                    )
                    denial_rule = "FOREGROUND_COPILOT_EXPIRED"
                elif denial_code == "foreground_copilot_focus_lost":
                    denial_msg = (
                        "foreground_copilot focus changed and was auto-disarmed. "
                        "Re-focus the target window and re-run with --arm-foreground."
                    )
                    denial_rule = "FOREGROUND_COPILOT_FOCUS_LOST"
                else:
                    denial_msg = (
                        "foreground_copilot requires --arm-foreground "
                        "(optional --arm-foreground-ttl <seconds>, auto-disarms on TTL expiry or focus loss)."
                    )
                    denial_rule = "FOREGROUND_COPILOT_UNARMED"
                return self._record(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=denial_msg,
                        rule_id=denial_rule,
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        handoff_hint=(
                            "Re-run with --arm-foreground (optional --arm-foreground-ttl 30) "
                            "to arm a short-TTL foreground co-pilot session; it auto-disarms on "
                            "TTL expiry or foreground window focus loss."
                        ),
                        denial_reason=denial_code,
                    )
                )
            return self._record(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Unknown desktop action '{action_str}'; failing closed.",
                    rule_id="DESKTOP_UNKNOWN_FAIL_CLOSED",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                )
            )

        dangerous_scheme = _extract_dangerous_scheme(target_str) or (scheme if scheme in _DANGEROUS_SCHEMES else None)
        if dangerous_scheme:
            return self._record(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Dangerous URL scheme '{dangerous_scheme}:' blocked.",
                    rule_id="DANGEROUS_URL_SCHEME",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                )
            )

        if is_passive:
            return self._record(
                PolicyDecision(
                    tier=ActionTier.TIER_A_AUTONOMOUS.value,
                    allowed=True,
                    requires_human_handoff=False,
                    reason=f"Read-only or navigation action '{action_key}' permitted.",
                    rule_id="TIER_A_READ_OR_NAV",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                )
            )

        is_local = (
            is_url
            and not authority_invalid
            and scheme in _LOCAL_HTTP_SCHEMES
            and (self._is_strict_local_host(hostname) or hostname.startswith("staging."))
        ) or (not is_url and ctx.get("is_local_or_staging") is True)

        if is_local and action_key in _LOCAL_SAFE_UI_ACTIONS:
            return self._record(
                PolicyDecision(
                    tier=ActionTier.TIER_A_AUTONOMOUS.value,
                    allowed=True,
                    requires_human_handoff=False,
                    reason=f"Local/staging non-financial action '{action_key}' permitted.",
                    rule_id="TIER_A_LOCAL_OR_STAGING",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                )
            )

        if self._is_allowlisted_target(is_url, scheme, hostname, port, authority_invalid=authority_invalid) and action_key in _LOCAL_SAFE_UI_ACTIONS:
            return self._record(
                PolicyDecision(
                    tier=ActionTier.TIER_A_AUTONOMOUS.value,
                    allowed=True,
                    requires_human_handoff=False,
                    reason=f"Allowlisted origin action '{action_key}' permitted for '{hostname}'.",
                    rule_id="TIER_A_ALLOWLISTED_ORIGIN",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                )
            )

        return self._record(
            PolicyDecision(
                tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                allowed=False,
                requires_human_handoff=True,
                reason=f"Unclassified or external mutating action '{action_str}'; failing closed.",
                rule_id="FAIL_CLOSED_EXTERNAL_MUTATION",
                action=action_str,
                target=target_str,
                surface=surface_str,
                handoff_hint="Review and approve manually or target a local/staging origin.",
            )
        )

    def enforce(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "browser",
        context: Mapping[str, Any] | None = None,
        arm_foreground_copilot: bool | None = None,
        raise_on_tier_b: bool = False,
    ) -> PolicyDecision:
        """Evaluate once and raise typed errors for kill-switch or Tier B pauses."""
        decision = self.evaluate(
            action,
            target,
            surface=surface,
            context=context,
            arm_foreground_copilot=arm_foreground_copilot,
        )
        if decision.kill_switch_engaged:
            raise KillSwitchError(decision.reason, details=decision.to_dict())
        if raise_on_tier_b and decision.tier == ActionTier.TIER_B_HUMAN_CONFIRM.value:
            if decision.hard_wall_id in {"captcha_or_turnstile", "missing_login_or_mfa"}:
                raise AuthGateError(decision.reason, details=decision.to_dict())
            raise PermissionDeniedError(decision.reason, details=decision.to_dict())
        if raise_on_tier_b and decision.tier == ActionTier.BLOCKED.value:
            raise PermissionDeniedError(decision.reason, details=decision.to_dict())
        return decision


class SafetyWallGate:
    """Unified fail-closed gate combining the 5 hard walls, Tier A/B policy, purity, and privacy."""

    immutable_hard_walls: tuple[str, ...] = FIVE_IMMUTABLE_HARD_WALLS

    def __init__(
        self,
        *,
        repo_root: Path | str = ".",
        kill_switch_path: Path | str | None = None,
        consent_state_path: Path | str | None = None,
        consent_journal_path: Path | str | None = None,
        allowlisted_origins: Iterable[str] = (),
        extra_local_hosts: Iterable[str] = (),
    ) -> None:
        self.policy = TierPolicy(
            repo_root=repo_root,
            kill_switch_path=kill_switch_path,
            consent_state_path=consent_state_path,
            consent_journal_path=consent_journal_path,
            allowlisted_origins=allowlisted_origins,
            extra_local_hosts=extra_local_hosts,
        )
        self.consent_journal: TierBConsentJournal | None = self.policy.consent_journal

    def open_consent_journal(self, journal_path: Path | str) -> TierBConsentJournal:
        """Open (or reopen) a crash-safe Tier B consent journal at ``journal_path``."""
        journal = self.policy.open_consent_journal(journal_path)
        self.consent_journal = journal
        return journal

    def arm_foreground_copilot(
        self,
        *,
        ttl_seconds: float = DEFAULT_FOREGROUND_COPILOT_TTL_SECONDS,
        foreground_window: str | int | None = None,
        now: float | None = None,
    ) -> ForegroundCopilotLease:
        """Arm a short-TTL foreground_copilot lease that auto-disarms on expiry or focus loss."""
        return self.policy.arm_foreground_copilot(
            ttl_seconds=ttl_seconds,
            foreground_window=foreground_window,
            now=now,
        )

    def disarm_foreground_copilot(self, *, reason: str = "manual_disarm") -> None:
        """Disarm any active foreground_copilot lease."""
        self.policy.disarm_foreground_copilot(reason=reason)

    def get_foreground_copilot_lease(self) -> ForegroundCopilotLease | None:
        """Return the current foreground_copilot lease if any (without mutating it)."""
        return self.policy.get_foreground_copilot_lease()

    def check_foreground_copilot_lease(
        self,
        *,
        current_foreground_window: str | int | None = None,
        now: float | None = None,
    ) -> tuple[bool, str | None]:
        """Validate the active foreground_copilot lease; auto-disarm on TTL expiry or focus loss."""
        return self.policy.check_foreground_copilot_lease(
            current_foreground_window=current_foreground_window,
            now=now,
        )

    def evaluate(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "browser",
        context: Mapping[str, Any] | None = None,
        arm_foreground_copilot: bool | None = None,
        seat_id: str | None = None,
    ) -> PolicyDecision:
        return self.policy.evaluate(
            action,
            target,
            surface=surface,
            context=context,
            arm_foreground_copilot=arm_foreground_copilot,
            seat_id=seat_id,
        )

    def get_seat_state(self, seat_id: str) -> SeatPauseState | None:
        return self.policy.get_seat_state(seat_id)

    def list_seat_states(self) -> dict[str, SeatPauseState]:
        return self.policy.list_seat_states()

    def get_seat_counts(self, seat_id: str) -> dict[str, int]:
        return self.policy.get_seat_counts(seat_id)

    def pause_seat(
        self,
        seat_id: str,
        *,
        reason: str = "",
        hard_wall_id: str = "",
        tier: str = ActionTier.TIER_B_HUMAN_CONFIRM.value,
        rule_id: str = "MANUAL_SEAT_PAUSE",
        decision: dict[str, Any] | None = None,
        action_fingerprint: str = "",
        consent_token: str = "",
        human_decision: str = "",
        stage_b_paused: bool = False,
        receipt_id: str = "",
    ) -> SeatPauseState:
        return self.policy.pause_seat(
            seat_id,
            reason=reason,
            hard_wall_id=hard_wall_id,
            tier=tier,
            rule_id=rule_id,
            decision=decision,
            action_fingerprint=action_fingerprint,
            consent_token=consent_token,
            human_decision=human_decision,
            stage_b_paused=stage_b_paused,
            receipt_id=receipt_id,
        )

    def resume_seat(
        self,
        seat_id: str,
        *,
        human_decision: str = "",
        action_fingerprint: str = "",
        consent_token: str = "",
        receipt_id: str = "",
    ) -> SeatPauseState:
        return self.policy.resume_seat(
            seat_id,
            human_decision=human_decision,
            action_fingerprint=action_fingerprint,
            consent_token=consent_token,
            receipt_id=receipt_id,
        )

    def persist_seat_states(self) -> Path | None:
        return self.policy.persist_seat_states()

    def load_seat_states(self) -> dict[str, SeatPauseState]:
        return self.policy.load_seat_states()

    def abort_seat(self, seat_id: str, *, reason: str = "aborted") -> SeatPauseState:
        return self.policy.abort_seat(seat_id, reason=reason)

    def clear_seat_state(self, seat_id: str) -> None:
        self.policy.clear_seat_state(seat_id)

    def enforce(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "browser",
        context: Mapping[str, Any] | None = None,
        arm_foreground_copilot: bool | None = None,
        raise_on_tier_b: bool = False,
    ) -> PolicyDecision:
        return self.policy.enforce(
            action,
            target,
            surface=surface,
            context=context,
            arm_foreground_copilot=arm_foreground_copilot,
            raise_on_tier_b=raise_on_tier_b,
        )

    def check_input_purity(self, receipt: Mapping[str, Any] | str | Path) -> InputPurityVerdict:
        return verify_input_purity(receipt)

    def validate_capture_path(self, path: str | Path, *, repo_root: str | Path | None = None) -> Path:
        return validate_private_capture_path(path, repo_root=repo_root or self.policy.repo_root)

    def summary(self) -> dict[str, Any]:
        seat_states = self.policy.list_seat_states()
        return {
            "immutable_hard_walls": list(FIVE_IMMUTABLE_HARD_WALLS),
            "input_purity_exit_code": INPUT_PURITY_EXIT_CODE,
            "kill_switch_engaged": self.policy.is_kill_switch_engaged(),
            "counts": self.policy.get_counts(),
            "paused_seats": sorted(
                sid for sid, st in seat_states.items() if st.status == "paused"
            ),
            "aborted_seats": sorted(
                sid for sid, st in seat_states.items() if st.status == "aborted"
            ),
        }


# ---------------------------------------------------------------------------
# Canon Law 1: Input Purity Enforcement
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InputPurityVerdict:
    """Immutable verdict returned by Canon Law 1 input purity verification."""

    ok: bool
    exit_code: int
    violations: tuple[str, ...]
    reason: str
    hardware_event_count: int
    pixel_delta: float
    pre_capture_sha256: str | None
    post_capture_sha256: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "violations": list(self.violations),
            "reason": self.reason,
            "hardware_event_count": self.hardware_event_count,
            "pixel_delta": self.pixel_delta,
            "pre_capture_sha256": self.pre_capture_sha256,
            "post_capture_sha256": self.post_capture_sha256,
        }


class InputPurityViolation(RuntimeError):
    """Raised when a Ghost Hands receipt fails Canon Law 1 hardware-input purity."""

    exit_code = INPUT_PURITY_EXIT_CODE

    def __init__(self, verdict: InputPurityVerdict) -> None:
        self.verdict = verdict
        self.exit_code = INPUT_PURITY_EXIT_CODE
        super().__init__(verdict.reason)


def _fail_verdict(
    violations: Sequence[str],
    reason: str,
    *,
    hardware_event_count: int = 0,
    pixel_delta: float = 0.0,
    pre_capture_sha256: str | None = None,
    post_capture_sha256: str | None = None,
) -> InputPurityVerdict:
    return InputPurityVerdict(
        ok=False,
        exit_code=INPUT_PURITY_EXIT_CODE,
        violations=tuple(dict.fromkeys(violations)),
        reason=reason,
        hardware_event_count=hardware_event_count,
        pixel_delta=pixel_delta,
        pre_capture_sha256=pre_capture_sha256,
        post_capture_sha256=post_capture_sha256,
    )


def _load_receipt_object(
    receipt: Mapping[str, Any] | str | Path,
) -> tuple[Mapping[str, Any] | None, str | None]:
    if isinstance(receipt, Mapping):
        return (receipt, None) if receipt else (None, "MALFORMED_RECEIPT: receipt mapping is empty")
    if isinstance(receipt, Path):
        path = receipt
    elif isinstance(receipt, str):
        stripped = receipt.lstrip("\ufeff").strip()
        if not stripped:
            return None, "MALFORMED_RECEIPT: receipt string is empty"
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                return None, f"MALFORMED_RECEIPT: invalid JSON ({exc.msg})"
            if not isinstance(parsed, Mapping) or not parsed:
                return None, "MALFORMED_RECEIPT: JSON receipt must be a non-empty object"
            return parsed, None
        path = Path(receipt)
    else:
        return None, f"MALFORMED_RECEIPT: unsupported type {type(receipt).__name__}"

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"UNREADABLE_RECEIPT: cannot read '{path}': {exc}"
    if not raw.strip():
        return None, f"MALFORMED_RECEIPT: receipt file '{path}' is empty"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"MALFORMED_RECEIPT: invalid JSON in '{path}' ({exc.msg})"
    if not isinstance(parsed, Mapping) or not parsed:
        return None, f"MALFORMED_RECEIPT: receipt file '{path}' must contain a non-empty object"
    return parsed, None


def _iter_strings(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                found.append(k)
            found.extend(_iter_strings(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found.extend(_iter_strings(item))
    return found


def _scan_banned_shortcuts(receipt: Mapping[str, Any]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    seen: set[str] = set()
    for text in _iter_strings(receipt):
        for code, pattern, label in _BANNED_SHORTCUT_PATTERNS:
            if label in seen:
                continue
            if pattern.search(text):
                seen.add(label)
                hits.append((code, f"banned shortcut detected: '{label}'"))
    return hits


def _extract_hardware_events(receipt: Mapping[str, Any]) -> list[Any] | None:
    if "hardware_input_events" in receipt and isinstance(receipt["hardware_input_events"], list):
        return receipt["hardware_input_events"]
    if "input_events" in receipt and isinstance(receipt["input_events"], list):
        return receipt["input_events"]
    hw_tel = receipt.get("hardware_telemetry")
    if isinstance(hw_tel, Mapping) and isinstance(hw_tel.get("events"), list):
        return hw_tel["events"]
    return None


def _validate_hardware_events(receipt: Mapping[str, Any]) -> tuple[int, list[str]]:
    events = _extract_hardware_events(receipt)
    if events is None:
        return 0, ["MISSING_HARDWARE_TELEMETRY: no hardware input event list present"]
    if not events:
        return 0, ["EMPTY_HARDWARE_TELEMETRY: hardware input event list is empty"]

    violations: list[str] = []
    valid_count = 0
    for idx, event in enumerate(events):
        if not isinstance(event, Mapping):
            violations.append(f"INVALID_HARDWARE_EVENT: event[{idx}] is not a mapping")
            continue
        raw_action = event.get("kind") or event.get("action") or event.get("type") or event.get("event_type")
        raw_backend = event.get("backend") or event.get("source") or event.get("driver") or event.get("method")
        action = str(raw_action).strip().lower() if raw_action is not None else ""
        backend = str(raw_backend).strip().lower() if raw_backend is not None else ""
        action_ok = action in VALID_HARDWARE_ACTIONS
        if not action_ok:
            violations.append(f"INVALID_HARDWARE_ACTION: event[{idx}] action '{action or '<missing>'}' disallowed")
        if not backend:
            backend_ok = False
            violations.append(f"MISSING_HARDWARE_BACKEND: event[{idx}] missing backend")
        elif backend in BANNED_INPUT_BACKENDS or backend not in VALID_HARDWARE_BACKENDS:
            backend_ok = False
            violations.append(f"INVALID_HARDWARE_BACKEND: event[{idx}] backend '{backend}' disallowed")
        else:
            backend_ok = True
        if action_ok and backend_ok:
            valid_count += 1
    return valid_count, violations


def _is_nonempty_str(val: Any) -> str | None:
    return val.strip() if isinstance(val, str) and val.strip() else None


def _parse_finite_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    return fval if math.isfinite(fval) else None


def _validate_visual_delta(receipt: Mapping[str, Any]) -> tuple[float, str | None, str | None, list[str]]:
    delta_obj: Mapping[str, Any] | None = None
    if isinstance(receipt.get("visual_delta"), Mapping):
        delta_obj = receipt["visual_delta"]
    elif isinstance(receipt.get("pixel_delta"), Mapping):
        delta_obj = receipt["pixel_delta"]

    pre_sha = _is_nonempty_str(receipt.get("pre_capture_sha256"))
    post_sha = _is_nonempty_str(receipt.get("post_capture_sha256"))
    if delta_obj is not None:
        pre_sha = pre_sha or _is_nonempty_str(delta_obj.get("pre_sha256")) or _is_nonempty_str(delta_obj.get("pre_capture_sha256"))
        post_sha = post_sha or _is_nonempty_str(delta_obj.get("post_sha256")) or _is_nonempty_str(delta_obj.get("post_capture_sha256"))

    raw_delta: Any = None
    for key in ("pixel_delta", "changed_pixel_ratio", "changed_pixels"):
        if key in receipt and not isinstance(receipt[key], Mapping):
            raw_delta = receipt[key]
            break
    if raw_delta is None and delta_obj is not None:
        for key in ("pixel_delta", "changed_pixel_ratio", "changed_pixels"):
            if key in delta_obj and not isinstance(delta_obj[key], Mapping):
                raw_delta = delta_obj[key]
                break

    parsed_delta = _parse_finite_number(raw_delta)
    delta_val = parsed_delta if parsed_delta is not None else 0.0

    read_only = receipt.get("read_only") is True
    mutations = receipt.get("mutations")
    zero_mutations = mutations is None or mutations == 0 or (isinstance(mutations, (list, tuple, dict)) and not mutations)
    if read_only and zero_mutations:
        return delta_val, pre_sha, post_sha, []

    violations: list[str] = []
    if pre_sha is None or post_sha is None:
        violations.append("MISSING_CAPTURE_SHA256: pre_capture_sha256 and post_capture_sha256 required")
    elif pre_sha == post_sha:
        violations.append("IDENTICAL_CAPTURE_SHA256: pre and post capture hashes are identical")
    if parsed_delta is None:
        violations.append("MISSING_PIXEL_DELTA: numeric pixel_delta is required")
    elif parsed_delta <= 0.0:
        violations.append(f"ZERO_PIXEL_DELTA: pixel delta must be > 0, got {parsed_delta}")
    return delta_val, pre_sha, post_sha, violations


def verify_input_purity(receipt: Mapping[str, Any] | str | Path) -> InputPurityVerdict:
    """Verify a Ghost Hands receipt against Canon Law 1 (fail-closed, exit 3 on violation)."""
    data, load_err = _load_receipt_object(receipt)
    if data is None:
        code = load_err.split(":", 1)[0] if load_err and ":" in load_err else "MALFORMED_RECEIPT"
        return _fail_verdict([code], load_err or "MALFORMED_RECEIPT: invalid receipt")

    violations: list[str] = []
    reasons: list[str] = []

    for code, msg in _scan_banned_shortcuts(data):
        violations.append(code)
        reasons.append(msg)

    hw_count, hw_violations = _validate_hardware_events(data)
    for msg in hw_violations:
        violations.append(msg.split(":", 1)[0])
        reasons.append(msg)

    pixel_delta, pre_sha, post_sha, delta_violations = _validate_visual_delta(data)
    for msg in delta_violations:
        violations.append(msg.split(":", 1)[0])
        reasons.append(msg)

    claims_ok = data.get("ok") is True or (
        isinstance(data.get("status"), str) and data["status"].strip().lower() in {"ok", "success"}
    )
    if claims_ok and (hw_count < 1 or delta_violations):
        violations.append("UNVERIFIED_OK_CLAIM")
        reasons.append("UNVERIFIED_OK_CLAIM: ok/success claimed without verified hardware input and visual delta")

    if violations:
        return _fail_verdict(
            violations,
            "; ".join(reasons),
            hardware_event_count=hw_count,
            pixel_delta=pixel_delta,
            pre_capture_sha256=pre_sha,
            post_capture_sha256=post_sha,
        )

    return InputPurityVerdict(
        ok=True,
        exit_code=0,
        violations=(),
        reason="verified genuine OS hardware-input telemetry and visual delta",
        hardware_event_count=hw_count,
        pixel_delta=pixel_delta,
        pre_capture_sha256=pre_sha,
        post_capture_sha256=post_sha,
    )


def assert_hardware_input_only(receipt: Mapping[str, Any] | str | Path) -> InputPurityVerdict:
    """Verify ``receipt`` under Canon Law 1 and raise :class:`InputPurityViolation` on failure."""
    verdict = verify_input_purity(receipt)
    if not verdict.ok:
        raise InputPurityViolation(verdict)
    return verdict


def audit_canon_law1_workflow(
    actions: Sequence[Mapping[str, Any] | str],
    *,
    receipt: Mapping[str, Any] | str | Path | None = None,
) -> Any:
    """Delegate studio workflow action auditing to ``canon_law1_bypass_audit``."""
    from fractalpus.ghost_hands.canon_law1_bypass_audit import audit_studio_workflow

    return audit_studio_workflow(actions, receipt=receipt)


# ---------------------------------------------------------------------------
# Hard Local-Only Privacy Rail & #000000 Redaction
# ---------------------------------------------------------------------------

_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_DRIVE_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_TRAVERSAL_SPLIT_RE = re.compile(r"[\\/]+")
_GHOST_HANDS_CAPTURE_SUBSTRING = ".ghost-hands-capture."


class PrivatePathViolationError(ValueError):
    """Raised when a capture or private output path violates the Hard Privacy Rail."""


def _normalize_for_compare(path: Path) -> Path:
    return Path(os.path.normcase(os.path.normpath(str(path))))


def _is_same_or_relative(cand: Path, base: Path) -> bool:
    try:
        _normalize_for_compare(cand).relative_to(_normalize_for_compare(base))
        return True
    except ValueError:
        return False


def _has_git_marker(directory: Path) -> bool:
    marker = directory / ".git"
    try:
        return marker.exists() or os.path.lexists(marker)
    except OSError:
        return False


def _find_package_repo_root() -> Path | None:
    cur = Path(__file__).resolve()
    for anc in (cur, *cur.parents):
        if _has_git_marker(anc):
            return anc
    return None


def _is_unc_or_device_path(raw: str) -> bool:
    if raw.startswith(("\\\\", "//")):
        return True
    upper = raw.upper()
    return upper.startswith(("\\\\?\\", "\\\\.\\"))


def _has_traversal_component(raw: str) -> bool:
    if ".." in _TRAVERSAL_SPLIT_RE.split(raw):
        return True
    try:
        return ".." in Path(raw).parts
    except (OSError, ValueError, TypeError):
        return True


def _is_strictly_absolute(raw_path: str) -> bool:
    return bool(_DRIVE_ABS_RE.match(raw_path)) if os.name == "nt" else os.path.isabs(raw_path)


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _candidate_forms(path: str | Path) -> tuple[Path, Path, Path]:
    p = Path(path)
    return (Path(os.path.abspath(str(p))), p.resolve(strict=False), Path(os.path.realpath(str(p))))


def is_inside_git_repo_or_worktree(path: str | Path) -> bool:
    """Return True if *path* (logical or resolved) lies inside any git repo or worktree."""
    if not isinstance(path, (str, Path)):
        return False
    raw = str(path)
    if not raw.strip() or "\x00" in raw:
        return False
    try:
        expanded = os.path.expanduser(raw)
        forms = _candidate_forms(expanded)
    except (OSError, ValueError):
        return False

    seen: set[str] = set()
    for candidate in forms:
        for anc in (candidate, *candidate.parents):
            key = os.path.normcase(os.path.normpath(str(anc)))
            if key in seen:
                continue
            seen.add(key)
            if _has_git_marker(anc):
                return True
    return False


def _collect_forbidden_roots(repo_root: str | Path | None) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = os.path.normcase(os.path.normpath(str(p)))
        if key not in seen:
            seen.add(key)
            roots.append(p)

    if repo_root is not None:
        rr_raw = str(repo_root)
        if rr_raw.strip() and "\x00" not in rr_raw:
            for form in _candidate_forms(os.path.expanduser(rr_raw)):
                _add(form)
    pkg_root = _find_package_repo_root()
    if pkg_root is not None:
        for form in _candidate_forms(pkg_root):
            _add(form)
    return roots


def _validate_private_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
    create: bool = False,
    is_capture: bool = False,
) -> Path:
    label = "Capture path" if is_capture else "Private output dir"
    if not isinstance(path, (str, Path)):
        raise PrivatePathViolationError(f"{label} must be a str or Path (got {type(path).__name__})")
    raw = str(path)
    if not raw.strip():
        raise PrivatePathViolationError(f"{label} must not be empty")
    if "\x00" in raw:
        raise PrivatePathViolationError(f"{label} must not contain NUL bytes")
    if _is_unc_or_device_path(raw):
        raise PrivatePathViolationError(f"{label} must not be a UNC or device path: {raw!r}")
    if _has_traversal_component(raw):
        raise PrivatePathViolationError(f"{label} must not contain '..' traversal segments: {raw!r}")

    expanded = os.path.expanduser(raw)
    if "\x00" in expanded or _is_unc_or_device_path(expanded) or _has_traversal_component(expanded):
        raise PrivatePathViolationError(f"{label} failed expanded path safety check: {raw!r}")
    if not _is_strictly_absolute(expanded):
        raise PrivatePathViolationError(f"{label} must be an absolute local path: {raw!r}")

    logical, resolved, real = _candidate_forms(expanded)
    forbidden_roots = _collect_forbidden_roots(repo_root)
    is_gh_capture = _GHOST_HANDS_CAPTURE_SUBSTRING in Path(expanded).name.lower()

    for comp in (logical, *logical.parents):
        if not _is_reparse_or_symlink(comp):
            continue
        for target in (comp.resolve(strict=False), Path(os.path.realpath(str(comp)))):
            for base in forbidden_roots:
                if _is_same_or_relative(target, base):
                    raise PrivatePathViolationError(
                        f"{label} traverses symlink/junction into forbidden repo root ({base}): {comp} -> {target}"
                    )
            if is_inside_git_repo_or_worktree(target):
                raise PrivatePathViolationError(
                    f"{label} traverses symlink/junction into a git repository or worktree: {comp} -> {target}"
                )

    for candidate in (logical, resolved, real):
        for base in forbidden_roots:
            if _is_same_or_relative(candidate, base):
                prefix = "*.ghost-hands-capture.* files" if is_gh_capture else label
                raise PrivatePathViolationError(f"{prefix} must not be inside repo_root ({base}): {candidate}")
        if is_inside_git_repo_or_worktree(candidate):
            prefix = "*.ghost-hands-capture.* files" if is_gh_capture else label
            raise PrivatePathViolationError(f"{prefix} must not be inside a git repository or worktree: {candidate}")

    if create:
        resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def validate_private_output_dir(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
    create: bool = False,
) -> Path:
    """Validate that a private output directory is strictly outside all git repos/worktrees."""
    return _validate_private_path(path, repo_root=repo_root, create=create, is_capture=False)


def validate_private_capture_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that a capture file path stays strictly outside all git repos/worktrees."""
    resolved = _validate_private_path(path, repo_root=repo_root, create=False, is_capture=True)
    _validate_private_path(resolved.parent, repo_root=repo_root, create=False, is_capture=False)
    return resolved


def _to_finite_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _extract_region_xywh(region: Any) -> tuple[int, int, int, int] | None:
    if isinstance(region, (list, tuple)) and len(region) == 4:
        x = _to_finite_int(region[0])
        y = _to_finite_int(region[1])
        w = _to_finite_int(region[2])
        h = _to_finite_int(region[3])
        if x is None or y is None or w is None or h is None:
            return None
        return (x, y, w, h) if w > 0 and h > 0 else None
    if isinstance(region, Mapping):
        if all(k in region for k in ("x", "y", "w", "h")):
            return _extract_region_xywh((region["x"], region["y"], region["w"], region["h"]))
        if all(k in region for k in ("left", "top", "right", "bottom")):
            left = _to_finite_int(region["left"])
            top = _to_finite_int(region["top"])
            right = _to_finite_int(region["right"])
            bottom = _to_finite_int(region["bottom"])
            if left is None or top is None or right is None or bottom is None:
                return None
            w, h = right - left, bottom - top
            return (left, top, w, h) if w > 0 and h > 0 else None
    return None


def redact_sensitive_regions_black(
    png_bytes: bytes,
    regions: Sequence[Any] | None,
) -> bytes:
    """Paint solid ``#000000`` pixels over every sensitive region and return PNG bytes."""
    if not png_bytes or not regions:
        return png_bytes
    width, height, channels, pixels = decode_png(png_bytes)
    stride = width * channels
    for region in regions:
        bbox = _extract_region_xywh(region)
        if bbox is None:
            raise ValueError(f"Malformed sensitive region: {region!r}")
        rx, ry, rw, rh = bbox
        x0 = max(0, min(width, rx))
        y0 = max(0, min(height, ry))
        x1 = max(0, min(width, rx + rw))
        y1 = max(0, min(height, ry + rh))
        if x1 <= x0 or y1 <= y0:
            continue
        for y in range(y0, y1):
            row_off = y * stride
            for x in range(x0, x1):
                px = row_off + x * channels
                pixels[px] = 0
                pixels[px + 1] = 0
                pixels[px + 2] = 0
                if channels == 4:
                    pixels[px + 3] = 255
    return encode_png(width, height, bytes(pixels), channels=channels)


def verify_redacted_regions_black(
    png_bytes: bytes,
    regions: Sequence[Any] | None,
) -> bool:
    """Return True iff every pixel inside *regions* is strictly ``#000000``."""
    if not regions:
        return True
    if not png_bytes:
        return False
    try:
        width, height, channels, pixels = decode_png(png_bytes)
    except (ValueError, TypeError):
        return False
    stride = width * channels
    for region in regions:
        bbox = _extract_region_xywh(region)
        if bbox is None:
            return False
        rx, ry, rw, rh = bbox
        x0 = max(0, min(width, rx))
        y0 = max(0, min(height, ry))
        x1 = max(0, min(width, rx + rw))
        y1 = max(0, min(height, ry + rh))
        if x1 <= x0 or y1 <= y0:
            continue
        for y in range(y0, y1):
            row_off = y * stride
            for x in range(x0, x1):
                px = row_off + x * channels
                if pixels[px] != 0 or pixels[px + 1] != 0 or pixels[px + 2] != 0:
                    return False
    return True


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of *data*."""
    return hashlib.sha256(bytes(data)).hexdigest()


__all__ = [
    "BANNED_INPUT_BACKENDS",
    "FIVE_IMMUTABLE_HARD_WALLS",
    "IMMUTABLE_HARD_WALL_CLASSES",
    "INPUT_PURITY_EXIT_CODE",
    "VALID_HARDWARE_ACTIONS",
    "VALID_HARDWARE_BACKENDS",
    "ActionTier",
    "AuthGateError",
    "BlockedOriginError",
    "BridgeBackpressureError",
    "BridgeError",
    "BridgeFrameSizeError",
    "BudgetExhaustedError",
    "GhostHandsError",
    "InputPurityVerdict",
    "InputPurityViolation",
    "KillSwitchError",
    "PermissionDeniedError",
    "PolicyDecision",
    "PrivatePathViolationError",
    "RetryableUIError",
    "SafetyWallGate",
    "SeatPauseState",
    "StaleLocatorError",
    "TerminalUIError",
    "TierPolicy",
    "TransientUIError",
    "assert_hardware_input_only",
    "check_five_immutable_hard_walls",
    "compute_action_fingerprint",
    "fence_untrusted_web_content",
    "is_budget_error",
    "is_fenced_web_content",
    "is_inside_git_repo_or_worktree",
    "is_retryable_error",
    "is_terminal_error",
    "redact_sensitive_regions_black",
    "sha256_bytes",
    "validate_private_capture_path",
    "validate_private_output_dir",
    "verify_input_purity",
    "verify_redacted_regions_black",
]
