"""Fail-closed Tier A / Tier B policy engine and untrusted web content fencing."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
import os
from pathlib import Path
import re
import threading
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import unquote, urlsplit

from fractalpus.cul.errors import (
    AuthGateError,
    KillSwitchError,
    PermissionDeniedError,
)


class ActionTier(str, Enum):
    """Execution authorization tier for CUL actions."""

    TIER_A_AUTONOMOUS = "TIER_A"
    TIER_B_HUMAN_CONFIRM = "TIER_B"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class PolicyDecision:
    """Immutable decision produced by :class:`TierPolicy`."""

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

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


_UNTRUSTED_TAG_NAME = "UNTRUSTED_WEB_CONTENT"
_OPEN_TAG_RE = re.compile(
    r"^\[UNTRUSTED_WEB_CONTENT(?:[ \t]+[^\]\r\n]*)?\]\r?\n",
)
_CLOSE_TAG = "[/UNTRUSTED_WEB_CONTENT]"
_EMBEDDED_TAG_RE = re.compile(
    r"\[\s*/?\s*UNTRUSTED_WEB_CONTENT[^\]]*\]?",
    re.IGNORECASE,
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_SCHEMELESS_HOST_RE = re.compile(r"^[A-Za-z0-9.\[\]-]+(?::\d+)?(?:/.*)?$")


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
    if open_match is None:
        return False
    if not candidate.endswith("\n" + _CLOSE_TAG):
        return False
    close_start = len(candidate) - len(_CLOSE_TAG)
    if close_start < open_match.end():
        return False
    inner = candidate[open_match.end() : close_start]
    if _EMBEDDED_TAG_RE.search(inner) is not None:
        return False
    return True


def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", str(text))
    return _TOKEN_RE.findall(spaced.lower())


def _normalize_action_key(action: str) -> str:
    return "_".join(_tokenize(action))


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
        if plen > count:
            continue
        if phrase[0] not in token_set:
            continue
        limit = count - plen + 1
        for idx in range(limit):
            if tuple(tokens[idx : idx + plen]) == phrase:
                return "_".join(phrase)
    return None


_AUTH_CONTEXT_FLAGS: tuple[str, ...] = (
    "challenge_detected",
    "captcha_detected",
    "auth_required",
    "mfa_required",
    "login_required",
)

_AUTH_PHRASES = _compile_phrases(
    (
        "login",
        "sign_in",
        "signin",
        "mfa",
        "otp",
        "totp",
        "captcha",
        "recaptcha",
        "hcaptcha",
        "turnstile",
        "cloudflare_challenge",
        "verify_human",
        "auth_wall",
    )
)

_AUTH_PATH_PHRASES = _compile_phrases(
    (
        "login",
        "signin",
        "sign-in",
        "mfa",
        "otp",
        "totp",
        "captcha",
        "recaptcha",
        "hcaptcha",
        "turnstile",
        "cdn-cgi/challenge-platform",
        "auth/login",
        "auth/signin",
        "auth/sign-in",
        "auth/mfa",
        "auth_wall",
        "verify-human",
        "verify_human",
        "log_in",
        "two_factor",
        "2fa",
        "sso",
        "cf_challenge",
        "challenge_platform",
    )
)

_FINANCIAL_PHRASES = _compile_phrases(
    (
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
        "crypto_send",
        "wallet_sign",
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

_DESTRUCTIVE_PROD_PHRASES = _compile_phrases(
    (
        "delete_prod",
        "destroy",
        "drop_table",
        "terminate_instance",
        "purge_bucket",
        "revoke_all",
        "wipe",
        "force_push",
        "delete_repo",
        "delete_account",
    )
)

_PROD_ENV_TOKENS = frozenset({"prod", "production"})
_DESTRUCTIVE_VERBS = frozenset({"delete", "destroy", "drop", "purge", "terminate", "wipe"})

_EXTERNAL_COMMS_PHRASES = _compile_phrases(
    (
        "send_email",
        "email_send",
        "post_public",
        "publish_post",
        "tweet",
        "send_message",
        "dm_send",
        "comment_public",
        "submit_review",
        "slack_post",
        "discord_send",
    )
)

_CANONICAL_DESKTOP_TIERS = frozenset(
    {"isolated_hdesk", "watchable_os_desktop", "foreground_copilot"}
)
_DESKTOP_TIERS = frozenset(
    {"isolated_hdesk", "watchable_os_desktop", "watchable_vd", "foreground_copilot"}
)


def normalize_desktop_tier(tier: str | None) -> str:
    """Normalize desktop tier aliases to canonical names; unknown values stay lowercased."""
    if tier is None or not isinstance(tier, str):
        return "isolated_hdesk"
    cleaned = tier.strip().lower()
    if not cleaned:
        return "isolated_hdesk"
    if cleaned == "watchable_vd":
        return "watchable_os_desktop"
    return cleaned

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
        # Mouse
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
        # Keyboard
        "key_press",
        "press_key",
        "key_down",
        "key_up",
        "key_hold",
        "key_release",
        "key_chord",
        "hotkey",
        "shortcut",
        "type_unicode",
        "unicode_burst",
        "type_text",
        "text_input",
        "type",
        "input",
        "press",
        # Window / app lifecycle & UI
        "launch_app",
        "launch",
        "focus_window",
        "focus",
        "resize_window",
        "resize",
        "move_window",
        "minimize_window",
        "maximize_window",
        "close_window",
        "close",
        "invoke",
        "select",
        "set_value",
        "fill",
        "submit",
        "wait",
    }
)

_BROWSER_READ_OR_NAV_ACTIONS = frozenset(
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
        "upload_fixture",
        "e2e_test",
        "test",
        "interact",
        "clear",
        "focus",
        "hover",
        "drag",
        "toggle",
        "reset",
        "scroll",
        "wait",
    }
)

_ALLOWLISTED_SAFE_UI_ACTIONS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "fill",
        "type",
        "type_text",
        "input",
        "submit",
        "form_submit",
        "select",
        "check",
        "uncheck",
        "press",
        "key_press",
        "hover",
        "focus",
        "toggle",
        "interact",
        "test",
    }
)

_DEFAULT_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _default_port(scheme: str) -> int | None:
    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    return None


_DANGEROUS_SCHEMES = frozenset({"javascript", "data", "file", "vbscript", "ftp"})
_SCHEME_PREFIX_RE = re.compile(r"^([a-z][a-z0-9+.-]*):")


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


def _extract_dangerous_scheme(target: str) -> str | None:
    if not target:
        return None
    for candidate in (target, _unquote_bounded(target)):
        cleaned = _CONTROL_CHARS_RE.sub("", candidate).strip().lower()
        match = _SCHEME_PREFIX_RE.match(cleaned)
        if match is not None:
            candidate_scheme = match.group(1)
            if candidate_scheme in _DANGEROUS_SCHEMES:
                return candidate_scheme
    return None


_LOCAL_HTTP_SCHEMES = frozenset({"http", "https", ""})


def _parse_target(target: str) -> tuple[bool, str, str, str, str, str, int | None, bool]:
    """Parse *target* into ``(is_url, scheme, hostname, path, query, fragment, port, authority_invalid)``."""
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
        authority_invalid = (
            has_backslash
            or parts.username is not None
            or parts.password is not None
        )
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
        if hostname and (
            hostname in _DEFAULT_LOCAL_HOSTS
            or "." in hostname
            or parts.port is not None
        ):
            try:
                port = parts.port
            except ValueError:
                return (False, "", "", "", "", "", None, True)
            authority_invalid = (
                has_backslash
                or parts.username is not None
                or parts.password is not None
            )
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


class TierPolicy:
    """Fail-closed policy evaluator and enforcer for browser and desktop actions."""

    def __init__(
        self,
        *,
        repo_root: Path | str = ".",
        kill_switch_path: Path | str | None = None,
        allowlisted_origins: Iterable[str] = (),
        extra_local_hosts: Iterable[str] = (),
    ) -> None:
        self.repo_root = Path(repo_root)
        if kill_switch_path is None:
            self.kill_switch_path = self.repo_root / ".ops" / "cul_kill_switch"
        else:
            ks_path = Path(kill_switch_path)
            self.kill_switch_path = (
                ks_path if ks_path.is_absolute() else self.repo_root / ks_path
            )

        self._lock = threading.Lock()
        self._counts: dict[str, int] = {
            "tier_a_allowed": 0,
            "tier_b_paused": 0,
            "blocked_kill_switch": 0,
        }

        self._extra_local_exact: set[str] = set()
        self._extra_local_suffixes: set[str] = set()
        for entry in extra_local_hosts:
            raw = str(entry).strip().lower()
            if not raw:
                continue
            if "://" in raw:
                _, scheme, host, _, _, _, _, authority_invalid = _parse_target(raw)
                if host and not authority_invalid and scheme in _LOCAL_HTTP_SCHEMES:
                    self._extra_local_exact.add(host)
            elif raw.startswith("*."):
                suffix = raw[1:].rstrip(".")
                if len(suffix) > 1:
                    self._extra_local_suffixes.add(suffix)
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
                is_url, scheme, host, _, _, _, port, authority_invalid = _parse_target(raw)
                if is_url and scheme in {"http", "https"} and host and not authority_invalid:
                    norm_port = port if port is not None else _default_port(scheme)
                    self._allowlisted_origins.add((scheme, host, norm_port))
            elif raw.startswith("*."):
                suffix = raw[1:].rstrip(".")
                if len(suffix) > 1:
                    self._allowlisted_suffixes.add(suffix)
            else:
                self._allowlisted_hosts.add(raw.rstrip("."))

    def is_kill_switch_engaged(self) -> bool:
        """Return True if the kill-switch sentinel exists or stat fails."""
        try:
            os.stat(self.kill_switch_path)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def get_counts(self) -> dict[str, int]:
        """Return a thread-safe shallow copy of policy decision counts."""
        with self._lock:
            return dict(self._counts)

    def _record_decision(self, decision: PolicyDecision) -> PolicyDecision:
        with self._lock:
            if decision.kill_switch_engaged or decision.tier == ActionTier.BLOCKED.value:
                self._counts["blocked_kill_switch"] += 1
            elif decision.tier == ActionTier.TIER_A_AUTONOMOUS.value:
                self._counts["tier_a_allowed"] += 1
            else:
                self._counts["tier_b_paused"] += 1
        return decision

    def _is_strict_local_host(self, hostname: str) -> bool:
        if not hostname:
            return False
        if hostname in _DEFAULT_LOCAL_HOSTS:
            return True
        if hostname.endswith(".localhost") or hostname.endswith(".local"):
            return True
        if hostname in self._extra_local_exact:
            return True
        return any(hostname.endswith(suffix) for suffix in self._extra_local_suffixes)

    def _is_staging_host(self, hostname: str) -> bool:
        return bool(hostname) and hostname.startswith("staging.")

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
        return any(hostname.endswith(suffix) for suffix in self._allowlisted_suffixes)

    def evaluate(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "browser",
        context: Mapping[str, Any] | None = None,
        arm_foreground_copilot: bool | None = None,
    ) -> PolicyDecision:
        """Evaluate an action against fail-closed Tier A / Tier B policy rules."""
        ctx: Mapping[str, Any] = context if context is not None else {}
        action_str = "" if action is None else str(action)
        target_str = "" if target is None else str(target)
        surface_str = "browser" if surface is None else str(surface).strip().lower()

        arm_values = (
            arm_foreground_copilot,
            ctx.get("arm_foreground_copilot"),
            ctx.get("copilot_armed"),
        )
        explicitly_disarmed = any(v is False for v in arm_values)
        armed = (not explicitly_disarmed) and any(v is True for v in arm_values)

        if "desktop_tier" in ctx and ctx.get("desktop_tier") is not None:
            raw_desktop_tier = ctx.get("desktop_tier")
            norm_desktop_tier = (
                normalize_desktop_tier(raw_desktop_tier)
                if isinstance(raw_desktop_tier, str)
                else ""
            )
        else:
            raw_desktop_tier = "isolated_hdesk"
            norm_desktop_tier = "isolated_hdesk"

        # 1. Kill-switch overrides everything (even read-only and localhost).
        if self.is_kill_switch_engaged():
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.BLOCKED.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"CUL kill-switch engaged at {self.kill_switch_path.name}",
                    rule_id="KILL_SWITCH_ENGAGED",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=True,
                    handoff_hint="Remove the kill-switch sentinel file after review to resume execution.",
                )
            )

        action_tokens = _tokenize(action_str)
        action_token_set = frozenset(action_tokens)
        action_key = "_".join(action_tokens)

        is_url, scheme, hostname, path, query, fragment, port, authority_invalid = _parse_target(target_str)
        if is_url:
            decoded_path = _unquote_bounded(path).lower()
            decoded_query = _unquote_bounded(query).lower()
            decoded_fragment = _unquote_bounded(fragment).lower()
            target_tokens = _tokenize(f"{hostname} {decoded_path} {decoded_query} {decoded_fragment}")
        else:
            decoded_target = _unquote_bounded(target_str).lower()
            target_tokens = _tokenize(decoded_target)
        target_token_set = frozenset(target_tokens)

        combined_tokens = action_tokens + target_tokens
        combined_token_set = action_token_set | target_token_set

        is_strict_local = (ctx.get("is_local_or_staging") is True) or (
            is_url
            and not authority_invalid
            and scheme in _LOCAL_HTTP_SCHEMES
            and self._is_strict_local_host(hostname)
        )
        is_staging = (
            is_url
            and not authority_invalid
            and scheme in _LOCAL_HTTP_SCHEMES
            and self._is_staging_host(hostname)
        )
        is_local_or_staging = is_strict_local or is_staging

        # 2. Login / MFA / CAPTCHA / anti-bot wall (never bypassed on localhost).
        active_auth_flags = [flag for flag in _AUTH_CONTEXT_FLAGS if ctx.get(flag)]
        action_security_match = _matches_any_phrase(
            action_tokens, action_token_set, _ACCOUNT_SECURITY_PHRASES
        )
        auth_match = (
            _matches_any_phrase(action_tokens, action_token_set, _AUTH_PHRASES)
            or _matches_any_phrase(target_tokens, target_token_set, _AUTH_PATH_PHRASES)
        )
        if active_auth_flags or (auth_match is not None and action_security_match is None):
            detail = (
                f"context flags {','.join(active_auth_flags)}"
                if active_auth_flags
                else f"matched '{auth_match}'"
            )
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Auth or challenge wall detected ({detail}); human handoff required.",
                    rule_id="AUTH_OR_CHALLENGE_WALL",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Complete login, MFA, or verification directly in the visible window.",
                )
            )

        # 3. Financial / Payments (never bypassed on localhost).
        financial_match = _matches_any_phrase(
            combined_tokens, combined_token_set, _FINANCIAL_PHRASES
        )
        if financial_match is not None:
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Financial or payment action detected (matched '{financial_match}').",
                    rule_id="FINANCIAL_OR_PAYMENT",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Confirm and complete financial transactions directly as a human.",
                )
            )

        # 4. Account / Security / Auth mutations.
        security_match = _matches_any_phrase(
            combined_tokens, combined_token_set, _ACCOUNT_SECURITY_PHRASES
        )
        if security_match is not None:
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Account or security mutation detected (matched '{security_match}').",
                    rule_id="ACCOUNT_SECURITY_MUTATION",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Review and apply credential, 2FA, OAuth, or key changes manually.",
                )
            )

        # 5. Destructive cloud / production deletes.
        destructive_match = _matches_any_phrase(
            combined_tokens, combined_token_set, _DESTRUCTIVE_PROD_PHRASES
        )
        prod_destructive = bool(
            (combined_token_set & _PROD_ENV_TOKENS)
            and (combined_token_set & _DESTRUCTIVE_VERBS)
        )
        if destructive_match is not None or prod_destructive:
            reason_detail = (
                f"matched '{destructive_match}'"
                if destructive_match is not None
                else "production environment destructive verb"
            )
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Destructive or production action blocked ({reason_detail}).",
                    rule_id="DESTRUCTIVE_PRODUCTION_ACTION",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Confirm destructive or production operations manually.",
                )
            )

        # 6. External public posts / comms (non-local only; NEVER bypassed on staging.*).
        comms_match = _matches_any_phrase(
            action_tokens, action_token_set, _EXTERNAL_COMMS_PHRASES
        )
        if comms_match is not None and not is_strict_local:
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"External public communication detected (matched '{comms_match}').",
                    rule_id="EXTERNAL_PUBLIC_COMMS",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Review and send external messages or public posts manually.",
                )
            )

        # S-01b Universal Fail-Closed Gate: unarmed foreground_copilot blocks
        # all mutating actions across ALL surfaces (including browser/localhost/allowlist).
        if (
            "desktop_tier" in ctx
            and norm_desktop_tier == "foreground_copilot"
            and not armed
        ):
            if not (
                action_key in _DESKTOP_READ_PROBES
                and surface_str in {"desktop", "computer"}
            ):
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"foreground_copilot_not_armed: Foreground copilot action '{action_key}' requires explicit arm_foreground_copilot=True.",
                        rule_id="FOREGROUND_COPILOT_UNARMED",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                        handoff_hint="Arm foreground copilot explicitly (arm_foreground_copilot=True) or run on isolated_hdesk / watchable_os_desktop.",
                        denial_reason="foreground_copilot_not_armed",
                    )
                )

        # 7. Desktop / Full-Computer surface rules.
        if surface_str in {"desktop", "computer"}:
            desktop_tier = norm_desktop_tier
            if desktop_tier not in _CANONICAL_DESKTOP_TIERS:
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"Unknown desktop tier '{raw_desktop_tier}'; failing closed.",
                        rule_id="DESKTOP_UNKNOWN_FAIL_CLOSED",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                        handoff_hint="Specify a supported desktop tier (isolated_hdesk, watchable_os_desktop, foreground_copilot).",
                    )
                )
            if action_key in _DESKTOP_READ_PROBES:
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_A_AUTONOMOUS.value,
                        allowed=True,
                        requires_human_handoff=False,
                        reason=f"Read-only desktop probe '{action_key}' permitted on '{desktop_tier}'.",
                        rule_id="TIER_A_DESKTOP_PROBE",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                    )
                )
            if action_key in _DESKTOP_ACTIONS:
                if desktop_tier in {"isolated_hdesk", "watchable_os_desktop"}:
                    return self._record_decision(
                        PolicyDecision(
                            tier=ActionTier.TIER_A_AUTONOMOUS.value,
                            allowed=True,
                            requires_human_handoff=False,
                            reason=f"Desktop action '{action_key}' permitted on isolated tier '{desktop_tier}'.",
                            rule_id="TIER_A_DESKTOP_ISOLATED",
                            action=action_str,
                            target=target_str,
                            surface=surface_str,
                            scope_isolated=True,
                            kill_switch_engaged=False,
                        )
                    )
                if armed:
                    return self._record_decision(
                        PolicyDecision(
                            tier=ActionTier.TIER_A_AUTONOMOUS.value,
                            allowed=True,
                            requires_human_handoff=False,
                            reason=f"Foreground copilot action '{action_key}' permitted while copilot is armed.",
                            rule_id="TIER_A_DESKTOP_COPILOT_ARMED",
                            action=action_str,
                            target=target_str,
                            surface=surface_str,
                            scope_isolated=False,
                            kill_switch_engaged=False,
                        )
                    )
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"foreground_copilot_not_armed: Foreground copilot action '{action_key}' requires explicit arm_foreground_copilot=True.",
                        rule_id="FOREGROUND_COPILOT_UNARMED",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                        handoff_hint="Arm foreground copilot explicitly (arm_foreground_copilot=True) or run on isolated_hdesk / watchable_os_desktop.",
                        denial_reason="foreground_copilot_not_armed",
                    )
                )
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                    allowed=False,
                    requires_human_handoff=True,
                    reason=f"Unknown desktop action '{action_str}'; failing closed.",
                    rule_id="DESKTOP_UNKNOWN_FAIL_CLOSED",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                    handoff_hint="Confirm or classify this desktop action before execution.",
                )
            )

        # Dangerous URL schemes are blocked even for read/navigation actions.
        if surface_str not in {"desktop", "computer"}:
            dangerous_scheme = _extract_dangerous_scheme(target_str) or (
                scheme if scheme in _DANGEROUS_SCHEMES else None
            )
            if dangerous_scheme:
                return self._record_decision(
                    PolicyDecision(
                        tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                        allowed=False,
                        requires_human_handoff=True,
                        reason=f"Dangerous URL scheme '{dangerous_scheme}:' blocked; human handoff required.",
                        rule_id="DANGEROUS_URL_SCHEME",
                        action=action_str,
                        target=target_str,
                        surface=surface_str,
                        scope_isolated=True,
                        kill_switch_engaged=False,
                        handoff_hint="Use an http:// or https:// target or review this URI manually.",
                    )
                )

        # 8. Browser / Universal Tier A.
        if action_key in _BROWSER_READ_OR_NAV_ACTIONS:
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_A_AUTONOMOUS.value,
                    allowed=True,
                    requires_human_handoff=False,
                    reason=f"Read-only or navigation action '{action_key}' permitted.",
                    rule_id="TIER_A_READ_OR_NAV",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                )
            )

        if is_local_or_staging and action_key in _LOCAL_SAFE_UI_ACTIONS:
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_A_AUTONOMOUS.value,
                    allowed=True,
                    requires_human_handoff=False,
                    reason=f"Local/staging non-financial action '{action_key}' permitted.",
                    rule_id="TIER_A_LOCAL_OR_STAGING",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                )
            )

        if (
            self._is_allowlisted_target(
                is_url,
                scheme,
                hostname,
                port,
                authority_invalid=authority_invalid,
            )
            and action_key in _ALLOWLISTED_SAFE_UI_ACTIONS
        ):
            return self._record_decision(
                PolicyDecision(
                    tier=ActionTier.TIER_A_AUTONOMOUS.value,
                    allowed=True,
                    requires_human_handoff=False,
                    reason=f"Allowlisted origin action '{action_key}' permitted for '{hostname}'.",
                    rule_id="TIER_A_ALLOWLISTED_ORIGIN",
                    action=action_str,
                    target=target_str,
                    surface=surface_str,
                    scope_isolated=True,
                    kill_switch_engaged=False,
                )
            )

        # 9. Fail-closed default for unknown or external mutating actions.
        return self._record_decision(
            PolicyDecision(
                tier=ActionTier.TIER_B_HUMAN_CONFIRM.value,
                allowed=False,
                requires_human_handoff=True,
                reason=f"Unclassified or external mutating action '{action_str}'; failing closed.",
                rule_id="FAIL_CLOSED_EXTERNAL_MUTATION",
                action=action_str,
                target=target_str,
                surface=surface_str,
                scope_isolated=True,
                kill_switch_engaged=False,
                handoff_hint="Review and approve this action manually or target a local/staging origin.",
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
            if decision.rule_id == "AUTH_OR_CHALLENGE_WALL":
                raise AuthGateError(decision.reason, details=decision.to_dict())
            raise PermissionDeniedError(decision.reason, details=decision.to_dict())
        return decision


__all__ = [
    "ActionTier",
    "PolicyDecision",
    "TierPolicy",
    "fence_untrusted_web_content",
    "is_fenced_web_content",
    "normalize_desktop_tier",
]
