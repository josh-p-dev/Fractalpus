"""Standalone fail-closed Tier B policy engine for Computer-Use Layer (Ghost Hands).

Pure Python 3.10+ standard library implementation with zero dependencies on
``fractalpus.ghost_hands``.
"""

from __future__ import annotations

import fnmatch
import json
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


class PolicyValidationError(ValueError):
    """Raised when a Tier B policy rule or configuration is invalid."""


class ActionClass(str, Enum):
    """Sensitive action classes governed by Tier B human-in-the-loop policy."""

    PAYMENT = "payment"
    EXTERNAL_POST_SEND = "external_post_send"
    AUTH_MFA_CAPTCHA = "auth_mfa_captcha"
    DESTRUCTIVE_DELETE = "destructive_delete"
    SYSTEM_ADMIN = "system_admin"


_RISK_LEVELS: tuple[str, ...] = ("low", "medium", "high", "critical")
_RISK_ORDER: dict[str, int] = {
    "none": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}
_NEVER_BYPASS_CLASSES: frozenset[ActionClass] = frozenset(
    {
        ActionClass.PAYMENT,
        ActionClass.AUTH_MFA_CAPTCHA,
        ActionClass.DESTRUCTIVE_DELETE,
    }
)


def _require_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise PolicyValidationError(
            f"Field {field_name!r} must be a JSON boolean, got {type(value).__name__}: {value!r}"
        )
    return value

_SECRET_KEY_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "card",
    "cvv",
    "cvc",
    "ssn",
    "private_key",
    "privkey",
    "seed",
    "mnemonic",
    "credential",
    "session",
)

_REDACTED = "[REDACTED]"

_VALUE_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"), f"Bearer {_REDACTED}"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), _REDACTED),
    (re.compile(r"\bghp_[A-Za-z0-9]{8,}"), _REDACTED),
    (re.compile(r"\bxox[bpars]-[A-Za-z0-9\-]{8,}"), _REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*"), _REDACTED),
    (re.compile(r"\b(?:\d[ -]?){12,18}\d\b"), _REDACTED),
)


def _is_secret_key(key: str) -> bool:
    lowered = str(key).lower()
    return any(sub in lowered for sub in _SECRET_KEY_SUBSTRINGS)


def _redact_string(value: str) -> str:
    redacted = value
    for pattern, replacement in _VALUE_REDACTION_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _sanitize_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_secret_key(key_str):
                sanitized[key_str] = _REDACTED
            else:
                sanitized[key_str] = _sanitize_value(v)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, Enum):
        return _redact_string(str(value.value))
    if isinstance(value, Path):
        return _redact_string(str(value))
    return _redact_string(str(value))


def _normalize_action_class(value: str | ActionClass | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, ActionClass):
        return value.value
    cleaned = str(value).strip().lower()
    return cleaned or None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_hostname(url: str) -> str:
    if not url:
        return ""
    raw = url.strip()
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"https://{raw}"
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        return ""
    return host.lower().rstrip(".")


def _match_url_pattern(url: str, pattern: str) -> bool:
    if not url or not pattern:
        return False
    url_lower = url.lower()
    pat = pattern.strip()
    if not pat:
        return False
    if pat.startswith("re:"):
        return re.search(pat[3:], url, flags=re.IGNORECASE) is not None
    if pat.startswith("domain:"):
        domain = pat[len("domain:"):].strip().lower().lstrip(".").rstrip(".")
        host = _extract_hostname(url)
        if not domain or not host:
            return False
        return host == domain or host.endswith(f".{domain}")
    pat_lower = pat.lower()
    if pat_lower.startswith("*."):
        suffix = pat_lower[2:].rstrip(".")
        host = _extract_hostname(url)
        if host and suffix and (host == suffix or host.endswith(f".{suffix}")):
            return True
    return fnmatch.fnmatch(url_lower, pat_lower) or pat_lower in url_lower


def _match_app_title(app_title: str, pattern: str) -> bool:
    if not app_title or not pattern:
        return False
    pat = pattern.strip()
    if not pat:
        return False
    if pat.startswith("re:"):
        return re.search(pat[3:], app_title, flags=re.IGNORECASE) is not None
    title_lower = app_title.lower()
    pat_lower = pat.lower()
    if any(ch in pat_lower for ch in "*?[]"):
        return fnmatch.fnmatch(title_lower, pat_lower)
    return pat_lower in title_lower


def _match_keyword(haystack: str, keyword: str) -> bool:
    if not haystack or not keyword:
        return False
    kw = keyword.strip().lower()
    if not kw:
        return False
    escaped = re.escape(kw)
    if re.match(r"^[a-z0-9]", kw) and re.search(r"[a-z0-9]$", kw):
        return re.search(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", haystack) is not None
    return kw in haystack


@dataclass(frozen=True)
class ActionContext:
    """Context describing a proposed Ghost Hands action prior to execution."""

    action_class: str | ActionClass | None = None
    url: str = ""
    app_title: str = ""
    element_role: str = ""
    description: str = ""
    target_label: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def sanitized_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable copy with secret-looking keys/values redacted."""
        action_cls = (
            self.action_class.value
            if isinstance(self.action_class, ActionClass)
            else self.action_class
        )
        return {
            "action_class": _redact_string(str(action_cls)) if action_cls is not None else None,
            "url": _redact_string(self.url),
            "app_title": _redact_string(self.app_title),
            "element_role": _redact_string(self.element_role),
            "description": _redact_string(self.description),
            "target_label": _redact_string(self.target_label),
            "metadata": _sanitize_value(self.metadata) if isinstance(self.metadata, Mapping) else {},
        }


@dataclass(frozen=True)
class TierBPolicyRule:
    """Single standing rule that classifies an action as requiring Tier B approval."""

    rule_id: str
    action_class: ActionClass
    url_patterns: tuple[str, ...] = ()
    app_titles: tuple[str, ...] = ()
    element_roles: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    risk_level: str = "high"
    require_approval: bool = True
    description: str = ""
    allow_auto_approve: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.rule_id, str) or not self.rule_id.strip():
            raise PolicyValidationError("rule_id must be a non-empty string")
        object.__setattr__(self, "rule_id", self.rule_id.strip())

        coerced_class: ActionClass
        if isinstance(self.action_class, ActionClass):
            coerced_class = self.action_class
        elif isinstance(self.action_class, str):
            try:
                coerced_class = ActionClass(self.action_class.strip().lower())
            except ValueError as exc:
                raise PolicyValidationError(
                    f"Invalid action_class {self.action_class!r} for rule {self.rule_id!r}"
                ) from exc
        else:
            raise PolicyValidationError(
                f"Invalid action_class {self.action_class!r} for rule {self.rule_id!r}"
            )
        object.__setattr__(self, "action_class", coerced_class)

        if not isinstance(self.risk_level, str):
            raise PolicyValidationError(
                f"Invalid risk_level {self.risk_level!r} for rule {self.rule_id!r}"
            )
        risk_norm = self.risk_level.strip().lower()
        if risk_norm not in _RISK_LEVELS:
            raise PolicyValidationError(
                f"Invalid risk_level {self.risk_level!r} for rule {self.rule_id!r}; "
                f"expected one of {_RISK_LEVELS}"
            )
        object.__setattr__(self, "risk_level", risk_norm)

        object.__setattr__(self, "url_patterns", tuple(self.url_patterns))
        object.__setattr__(self, "app_titles", tuple(self.app_titles))
        object.__setattr__(
            self, "element_roles", tuple(r.strip().lower() for r in self.element_roles if str(r).strip())
        )
        object.__setattr__(self, "keywords", tuple(self.keywords))

        for pat in self.url_patterns:
            if pat.startswith("re:"):
                try:
                    re.compile(pat[3:])
                except re.error as exc:
                    raise PolicyValidationError(
                        f"Invalid regex in url_patterns {pat!r} for rule {self.rule_id!r}: {exc}"
                    ) from exc

        for pat in self.app_titles:
            if pat.startswith("re:"):
                try:
                    re.compile(pat[3:])
                except re.error as exc:
                    raise PolicyValidationError(
                        f"Invalid regex in app_titles {pat!r} for rule {self.rule_id!r}: {exc}"
                    ) from exc

        _require_bool(self.require_approval, "require_approval")
        _require_bool(self.allow_auto_approve, "allow_auto_approve")

        if coerced_class in _NEVER_BYPASS_CLASSES:
            if self.allow_auto_approve:
                raise PolicyValidationError(
                    f"Rule {self.rule_id!r} cannot set allow_auto_approve=True for "
                    f"{coerced_class.value!r}"
                )
            if not self.require_approval:
                raise PolicyValidationError(
                    f"Rule {self.rule_id!r} cannot set require_approval=False for "
                    f"{coerced_class.value!r}"
                )

    def matches(self, action_ctx: ActionContext) -> bool:
        """Return True if any configured selector on this rule matches *action_ctx*."""
        url = action_ctx.url or ""
        app_title = action_ctx.app_title or ""
        role = (action_ctx.element_role or "").strip().lower()
        haystack = " ".join(
            part for part in (action_ctx.description, action_ctx.target_label, app_title) if part
        ).lower()

        if url and any(_match_url_pattern(url, pat) for pat in self.url_patterns):
            return True
        if app_title and any(_match_app_title(app_title, pat) for pat in self.app_titles):
            return True
        if role and role in self.element_roles:
            return True
        return bool(haystack and any(_match_keyword(haystack, kw) for kw in self.keywords))


@dataclass(frozen=True)
class PolicyEvaluation:
    """Deterministic result of evaluating an :class:`ActionContext`."""

    requires_approval: bool
    matched_rules: tuple[str, ...]
    action_class: str
    risk_level: str
    reason: str
    fail_closed: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize this evaluation to a JSON-compatible dictionary."""
        return {
            "requires_approval": self.requires_approval,
            "matched_rules": list(self.matched_rules),
            "action_class": self.action_class,
            "risk_level": self.risk_level,
            "reason": self.reason,
            "fail_closed": self.fail_closed,
        }


def default_standing_rules() -> tuple[TierBPolicyRule, ...]:
    """Return the built-in standing Tier B rules covering all 5 sensitive action classes."""
    return (
        TierBPolicyRule(
            rule_id="standing:payment",
            action_class=ActionClass.PAYMENT,
            url_patterns=(
                "domain:stripe.com",
                "domain:paypal.com",
                "*.checkout.*",
                "*checkout*",
                "*billing*",
                "*payment*",
            ),
            app_titles=("checkout", "billing", "payment", "stripe", "paypal"),
            element_roles=("pay_button", "checkout_button", "purchase_button"),
            keywords=(
                "buy",
                "pay",
                "purchase",
                "checkout",
                "billing",
                "stripe",
                "paypal",
                "place order",
                "subscribe",
                "credit card",
            ),
            risk_level="critical",
            require_approval=True,
            allow_auto_approve=False,
            description="Pause before any financial payment, checkout, or billing action.",
        ),
        TierBPolicyRule(
            rule_id="standing:external_post_send",
            action_class=ActionClass.EXTERNAL_POST_SEND,
            url_patterns=(
                "domain:twitter.com",
                "domain:x.com",
                "domain:reddit.com",
                "domain:linkedin.com",
                "domain:slack.com",
                "domain:discord.com",
                "domain:mail.google.com",
            ),
            app_titles=("twitter", "reddit", "linkedin", "slack", "discord", "gmail", "outlook"),
            element_roles=("send_button", "post_button", "publish_button", "tweet_button"),
            keywords=(
                "send",
                "post",
                "publish",
                "email",
                "tweet",
                "reply",
                "submit post",
                "broadcast",
            ),
            risk_level="high",
            require_approval=True,
            allow_auto_approve=False,
            description="Pause before posting, publishing, or sending external messages.",
        ),
        TierBPolicyRule(
            rule_id="standing:auth_mfa_captcha",
            action_class=ActionClass.AUTH_MFA_CAPTCHA,
            url_patterns=(
                "*login*",
                "*signin*",
                "*sign-in*",
                "*mfa*",
                "*otp*",
                "*2fa*",
                "*captcha*",
                "*recaptcha*",
                "*hcaptcha*",
                "*turnstile*",
            ),
            app_titles=("login", "sign in", "mfa", "two-factor", "captcha", "verify"),
            element_roles=("captcha", "otp_input", "mfa_input", "password_input"),
            keywords=(
                "login",
                "signin",
                "sign in",
                "mfa",
                "otp",
                "2fa",
                "captcha",
                "recaptcha",
                "hcaptcha",
                "turnstile",
                "verify human",
                "verify you are human",
                "two-factor",
            ),
            risk_level="critical",
            require_approval=True,
            allow_auto_approve=False,
            description="Pause on authentication, MFA, OTP, or CAPTCHA walls; never bypass.",
        ),
        TierBPolicyRule(
            rule_id="standing:destructive_delete",
            action_class=ActionClass.DESTRUCTIVE_DELETE,
            url_patterns=("*delete*", "*destroy*", "*purge*", "*terminate*"),
            app_titles=("delete", "confirm delete", "destroy", "wipe", "format"),
            element_roles=("delete_button", "destroy_button", "danger_button"),
            keywords=(
                "delete",
                "destroy",
                "drop table",
                "rm -rf",
                "purge",
                "terminate",
                "wipe",
                "format",
                "delete repo",
                "delete repository",
            ),
            risk_level="high",
            require_approval=True,
            allow_auto_approve=False,
            description="Pause before irreversible deletion, destruction, or wipe actions.",
        ),
        TierBPolicyRule(
            rule_id="standing:system_admin",
            action_class=ActionClass.SYSTEM_ADMIN,
            url_patterns=("*iam*", "*admin*", "*security*"),
            app_titles=(
                "regedit",
                "administrator",
                "user account control",
                "uac",
                "firewall",
                "keychain",
                "settings security",
                "system32",
            ),
            element_roles=("uac_prompt", "admin_button", "elevation_prompt"),
            keywords=(
                "sudo",
                "regedit",
                "admin",
                "uac",
                "chmod",
                "chown",
                "system32",
                "firewall",
                "keychain",
                "settings security",
                "iam",
            ),
            risk_level="high",
            require_approval=True,
            allow_auto_approve=False,
            description="Pause before privileged system administration or security changes.",
        ),
    )


def _rule_from_mapping(raw: Mapping[str, Any]) -> TierBPolicyRule:
    return TierBPolicyRule(
        rule_id=raw["rule_id"],
        action_class=raw["action_class"],
        url_patterns=tuple(raw.get("url_patterns", ())),
        app_titles=tuple(raw.get("app_titles", ())),
        element_roles=tuple(raw.get("element_roles", ())),
        keywords=tuple(raw.get("keywords", ())),
        risk_level=raw.get("risk_level", "high"),
        require_approval=_require_bool(raw.get("require_approval", True), "require_approval"),
        description=str(raw.get("description", "")),
        allow_auto_approve=_require_bool(raw.get("allow_auto_approve", False), "allow_auto_approve"),
    )


def _fail_closed_evaluation() -> PolicyEvaluation:
    return PolicyEvaluation(
        requires_approval=True,
        matched_rules=(),
        action_class="unknown",
        risk_level="critical",
        reason="fail_closed_policy_error",
        fail_closed=True,
    )


class TierBPolicyEngine:
    """Deterministic pause-before-act policy engine for Tier B sensitive actions."""

    def __init__(
        self,
        rules: Sequence[TierBPolicyRule] | None = None,
        *,
        _fail_closed_error: str | None = None,
    ) -> None:
        self._fail_closed_error: str | None = _fail_closed_error
        if _fail_closed_error is not None:
            self._standing_rules: tuple[TierBPolicyRule, ...] = ()
            self._rules: tuple[TierBPolicyRule, ...] = ()
            return
        self._standing_rules = default_standing_rules()
        if rules is None:
            self._rules = self._standing_rules
        else:
            standing_ids = {r.rule_id for r in self._standing_rules}
            extra_rules = tuple(r for r in rules if r.rule_id not in standing_ids)
            self._rules = self._standing_rules + extra_rules

    @property
    def is_healthy(self) -> bool:
        """Return True when the policy engine loaded without errors."""
        return self._fail_closed_error is None

    @property
    def load_error(self) -> str | None:
        """Return the policy load/validation error message, or None if healthy."""
        return self._fail_closed_error

    @property
    def rules(self) -> tuple[TierBPolicyRule, ...]:
        """Return the immutable tuple of active policy rules."""
        return self._rules

    @classmethod
    def from_rules(
        cls, rules: Sequence[TierBPolicyRule | Mapping[str, Any]]
    ) -> TierBPolicyEngine:
        """Build an engine from :class:`TierBPolicyRule` objects or mappings."""
        parsed: list[TierBPolicyRule] = []
        for item in rules:
            if isinstance(item, TierBPolicyRule):
                parsed.append(item)
            elif isinstance(item, Mapping):
                parsed.append(_rule_from_mapping(item))
            else:
                raise PolicyValidationError(f"Unsupported rule entry type: {type(item).__name__}")
        return cls(parsed)

    @classmethod
    def from_json_file(cls, path: str | Path) -> TierBPolicyEngine:
        """Load rules from a JSON file, failing closed on any load/validation error."""
        try:
            raw_text = Path(path).read_text(encoding="utf-8")
            payload = json.loads(raw_text)
            if isinstance(payload, Mapping) and "rules" in payload:
                raw_rules = payload["rules"]
            elif isinstance(payload, list):
                raw_rules = payload
            else:
                raise PolicyValidationError("Policy JSON must be a list or an object with 'rules'")
            if not isinstance(raw_rules, list):
                raise PolicyValidationError("Policy JSON 'rules' must be a list")
            return cls.from_rules(raw_rules)
        except Exception as exc:  # noqa: BLE001 - fail-closed policy load boundary
            return cls((), _fail_closed_error=str(exc))

    def evaluate(self, action_ctx: ActionContext) -> PolicyEvaluation:
        """Evaluate *action_ctx* and return a deterministic :class:`PolicyEvaluation`."""
        if self._fail_closed_error is not None or not isinstance(action_ctx, ActionContext):
            return _fail_closed_evaluation()
        try:
            explicit_raw = _normalize_action_class(action_ctx.action_class)
            sensitive_values = {c.value for c in ActionClass}
            matched: list[TierBPolicyRule] = []

            if explicit_raw in sensitive_values:
                class_rules = [r for r in self._rules if r.action_class.value == explicit_raw]
                matched = [r for r in class_rules if r.matches(action_ctx)]
                if not matched:
                    return PolicyEvaluation(
                        requires_approval=True,
                        matched_rules=(f"explicit:{explicit_raw}",),
                        action_class=explicit_raw,
                        risk_level="critical" if explicit_raw in {c.value for c in _NEVER_BYPASS_CLASSES} else "high",
                        reason=f"explicit_sensitive_action_class:{explicit_raw}",
                        fail_closed=False,
                    )
            else:
                matched = [r for r in self._rules if r.matches(action_ctx)]

            if not matched:
                return PolicyEvaluation(
                    requires_approval=False,
                    matched_rules=(),
                    action_class="none",
                    risk_level="none",
                    reason="tier_a_no_standing_rule_match",
                    fail_closed=False,
                )

            requires_approval = any(
                r.require_approval or not r.allow_auto_approve or r.action_class in _NEVER_BYPASS_CLASSES
                for r in matched
            )
            highest_rule = max(matched, key=lambda r: _RISK_ORDER.get(r.risk_level, 0))
            return PolicyEvaluation(
                requires_approval=requires_approval,
                matched_rules=tuple(r.rule_id for r in matched),
                action_class=explicit_raw if explicit_raw in sensitive_values else highest_rule.action_class.value,
                risk_level=highest_rule.risk_level,
                reason=f"matched_rules:{','.join(r.rule_id for r in matched)}",
                fail_closed=False,
            )
        except Exception:  # noqa: BLE001 - fail-closed policy evaluation boundary
            return _fail_closed_evaluation()

    def enforce_before_act(
        self,
        action_ctx: ActionContext,
        broker: Any,
        audit_log: Any = None,
        *,
        execute_fn: Callable[[], Any] | None = None,
        request_id: str | None = None,
        timeout_s: float = 2.0,
    ) -> tuple[Any, Any]:
        """Evaluate *action_ctx*, obtain approval when required, audit, and optionally execute."""
        from .approval_channel import ApprovalRequest, TierBPolicyReceiptV1

        start = time.monotonic()
        evaluation = self.evaluate(action_ctx)
        sanitized = action_ctx.sanitized_dict() if isinstance(action_ctx, ActionContext) else {}
        req_id = request_id or uuid.uuid4().hex

        if evaluation.requires_approval:
            req = ApprovalRequest(
                request_id=req_id,
                action_class=evaluation.action_class,
                matched_rules=evaluation.matched_rules,
                risk_level=evaluation.risk_level,
                summary=evaluation.reason,
                action_context=sanitized,
                created_at_utc=_utc_now_iso(),
            )
            receipt = broker.request_approval(req, timeout_s=timeout_s)
            if audit_log is not None and getattr(broker, "audit_log", None) is not audit_log:
                audit_log.append(receipt)
            result = None
            if (
                execute_fn is not None
                and getattr(receipt, "allowed", False) is True
                and getattr(receipt, "decision", None) == "approve"
            ):
                result = execute_fn()
            return receipt, result

        latency_ms = round((time.monotonic() - start) * 1000.0, 3)
        receipt = TierBPolicyReceiptV1(
            receipt_id=f"tbr-{uuid.uuid4().hex}",
            request_id=req_id,
            action_class=evaluation.action_class,
            matched_rules=evaluation.matched_rules,
            channel="policy",
            decision="approve",
            allowed=True,
            reason="tier_a_no_standing_rule_match",
            latency_ms=latency_ms,
            timestamp_utc=_utc_now_iso(),
            action_context=sanitized,
        )
        if audit_log is not None:
            audit_log.append(receipt)
        result = execute_fn() if execute_fn is not None else None
        return receipt, result
