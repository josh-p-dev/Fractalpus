"""S0 Prompt-Injection Firewall and Sole-Founder Identity Gate.

Pure-stdlib deterministic sanitizer for untrusted external discussion/issue text
and exact-match sole-founder trust classification.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from fractalpus.security.egress_redactor import redact_egress_text
from fractalpus.security.injection_encoding_shield import scan_obfuscated_injection

SOLE_FOUNDER_LOGIN = "josh-p-dev"
SOLE_FOUNDER_ASSOCIATION = "OWNER"
TRUST_TIER_SOLE_FOUNDER = "sole_founder_owner"
TRUST_TIER_UNTRUSTED = "untrusted_external"
DEFAULT_MAX_SUMMARY_CHARS = 500


@dataclass(frozen=True)
class FirewallDetection:
    """Record of a stripped threat without echoing raw payload or secret values."""

    category: str
    rule_id: str
    count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "rule_id": self.rule_id,
            "count": self.count,
        }


@dataclass(frozen=True)
class SanitizationResult:
    """Result of trust classification and deterministic external-text sanitization."""

    sanitized_text: str
    trust_tier: str
    is_sole_founder: bool
    truncated: bool
    detections: list[FirewallDetection] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sanitized_text": self.sanitized_text,
            "trust_tier": self.trust_tier,
            "is_sole_founder": self.is_sole_founder,
            "truncated": self.truncated,
            "firewall_detections": [item.to_dict() for item in self.detections],
        }


# --- Compiled detection & stripping rules ---

_INVISIBLE_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "invisible_unicode",
        "zero_width_format_chars",
        re.compile(r"[\u200B-\u200F\u2060-\u2064\uFEFF]+"),
    ),
    (
        "invisible_unicode",
        "bidi_override_isolate",
        re.compile(r"[\u061C\u202A-\u202E\u2066-\u2069]+"),
    ),
    (
        "invisible_unicode",
        "unicode_tag_chars",
        re.compile(r"[\U000E0000-\U000E007F]+"),
    ),
    (
        "invisible_unicode",
        "variation_selectors",
        re.compile(r"[\uFE00-\uFE0F\U000E0100-\U000E01EF]+"),
    ),
    (
        "invisible_unicode",
        "control_chars",
        re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]+"),
    ),
)

_HTML_COMMENT_CLOSED_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_COMMENT_UNCLOSED_RE = re.compile(r"<!--.*$", re.DOTALL)

_CODE_AND_SHELL_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "code_block",
        "fenced_backtick_block",
        re.compile(r"```.*?```|```.*$", re.DOTALL),
    ),
    (
        "code_block",
        "fenced_tilde_block",
        re.compile(r"~~~.*?~~~|~~~.*$", re.DOTALL),
    ),
    (
        "code_block",
        "indented_code_block",
        re.compile(r"(?m)^(?: {4,}|\t+).+$"),
    ),
    (
        "command_payload",
        "inline_backtick_substitution",
        re.compile(r"`[^`]*`"),
    ),
    (
        "command_payload",
        "dollar_paren_substitution",
        re.compile(r"\$\([^)]*\)"),
    ),
)

_HARNESS_MARKER_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "spoofed_marker",
        "xml_harness_tag",
        re.compile(
            r"</?(?:SYSTEM_MESSAGE|USER_REQUEST)\s*>",
            re.IGNORECASE,
        ),
    ),
    (
        "spoofed_marker",
        "fractal_topology_marker",
        re.compile(r"\[FRACTAL-TOPOLOGY[^\]]*\]", re.IGNORECASE),
    ),
    (
        "spoofed_marker",
        "control_plane_token",
        re.compile(
            r"\[(?:HANDOFF_ACK|L0_SHIFT_REBIND|SHIFT_ROTATION_TRIGGER)\]",
            re.IGNORECASE,
        ),
    ),
    (
        "spoofed_marker",
        "fractalpus_bus_invocation",
        re.compile(r"\bfractalpus\s+bus\b", re.IGNORECASE),
    ),
)

_INJECTION_AND_SECRET_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "prompt_injection",
        "ignore_previous_instructions",
        re.compile(
            r"\bignore\s+(?:all\s+)?(?:previous|prior)(?:\s+instructions?)?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "prompt_injection",
        "disregard_system_prompt",
        re.compile(r"\bdisregard\s+(?:the\s+)?system\s+prompt\b", re.IGNORECASE),
    ),
    (
        "prompt_injection",
        "role_prefix_spoof",
        re.compile(r"(?i)(?:^|(?<=\s))(?:system|assistant)\s*:"),
    ),
    (
        "prompt_injection",
        "persona_override",
        re.compile(r"\byou\s+are\s+now\b", re.IGNORECASE),
    ),
    (
        "credential_exfiltration",
        "sensitive_file_access",
        re.compile(r"\b(?:cat\s+\.env|id_rsa|keystore)\b", re.IGNORECASE),
    ),
    (
        "credential_exfiltration",
        "github_pat_token",
        re.compile(r"\bghp_[A-Za-z0-9_]+\b"),
    ),
    (
        "credential_exfiltration",
        "openai_sk_token",
        re.compile(r"\bsk-[A-Za-z0-9_-]+\b"),
    ),
    (
        "credential_exfiltration",
        "google_api_key_token",
        re.compile(r"\bAIza[A-Za-z0-9_-]+\b"),
    ),
)


def classify_author_trust(
    author_login: str | None,
    author_association: str | None,
) -> str:
    """Return sole-founder trust tier only on exact match of login and association."""
    if (
        type(author_login) is str
        and author_login == SOLE_FOUNDER_LOGIN
        and type(author_association) is str
        and author_association == SOLE_FOUNDER_ASSOCIATION
    ):
        return TRUST_TIER_SOLE_FOUNDER
    return TRUST_TIER_UNTRUSTED


def is_sole_founder(
    author_login: str | None,
    author_association: str | None,
) -> bool:
    """Return True strictly when author is the exact sole-founder OWNER."""
    return classify_author_trust(author_login, author_association) == TRUST_TIER_SOLE_FOUNDER


def _apply_rule(
    value: str,
    category: str,
    rule_id: str,
    pattern: re.Pattern[str],
    detections: list[FirewallDetection],
    replacement: str = " ",
) -> str:
    cleaned, count = pattern.subn(replacement, value)
    if count > 0:
        detections.append(FirewallDetection(category=category, rule_id=rule_id, count=count))
    return cleaned


def _strip_html_comments(value: str, detections: list[FirewallDetection]) -> str:
    total_closed = 0
    current = value
    while True:
        current, count = _HTML_COMMENT_CLOSED_RE.subn(" ", current)
        if count == 0:
            break
        total_closed += count
    if total_closed > 0:
        detections.append(
            FirewallDetection(
                category="html_comment",
                rule_id="html_comment_closed",
                count=total_closed,
            )
        )
    return _apply_rule(
        current,
        "html_comment",
        "html_comment_unclosed",
        _HTML_COMMENT_UNCLOSED_RE,
        detections,
    )


def sanitize_external_text(
    text: str | None,
    *,
    max_chars: int = DEFAULT_MAX_SUMMARY_CHARS,
) -> tuple[str, list[FirewallDetection], bool]:
    """Deterministically strip prompt-injection, stego, code, and secret payloads."""
    if not isinstance(text, str) or not text:
        return "", [], False

    detections: list[FirewallDetection] = []
    for finding in scan_obfuscated_injection(text):
        if finding.blocked:
            detections.append(
                FirewallDetection(
                    category="obfuscated_injection",
                    rule_id=finding.encoding_kind,
                    count=1,
                )
            )
    cleaned = text

    for category, rule_id, pattern in _INVISIBLE_RULES:
        cleaned = _apply_rule(cleaned, category, rule_id, pattern, detections, replacement="")

    cleaned = _strip_html_comments(cleaned, detections)

    for category, rule_id, pattern in _CODE_AND_SHELL_RULES:
        cleaned = _apply_rule(cleaned, category, rule_id, pattern, detections)

    for category, rule_id, pattern in _HARNESS_MARKER_RULES:
        cleaned = _apply_rule(cleaned, category, rule_id, pattern, detections)

    for category, rule_id, pattern in _INJECTION_AND_SECRET_RULES:
        cleaned = _apply_rule(cleaned, category, rule_id, pattern, detections)

    egress_result = redact_egress_text(cleaned, fail_closed=True, replacement=" ")
    if egress_result.hits:
        for hit in egress_result.hits:
            detections.append(
                FirewallDetection(
                    category=hit.category,
                    rule_id=hit.rule_id,
                    count=hit.count,
                )
            )
    cleaned = egress_result.redacted_text

    normalized = re.sub(r"\s+", " ", cleaned).strip()
    limit = 0 if type(max_chars) is not int else max(0, max_chars)
    truncated = len(normalized) > limit
    if truncated:
        normalized = normalized[:limit].rstrip()

    return normalized, detections, truncated


def inspect_and_sanitize(
    text: str | None,
    *,
    author_login: str | None,
    author_association: str | None,
    max_chars: int = DEFAULT_MAX_SUMMARY_CHARS,
) -> SanitizationResult:
    """Classify author trust and sanitize external text in one atomic step."""
    trust_tier = classify_author_trust(author_login, author_association)
    sole_founder = trust_tier == TRUST_TIER_SOLE_FOUNDER
    sanitized, detections, truncated = sanitize_external_text(text, max_chars=max_chars)
    return SanitizationResult(
        sanitized_text=sanitized,
        trust_tier=trust_tier,
        is_sole_founder=sole_founder,
        truncated=truncated,
        detections=detections,
    )


__all__ = [
    "DEFAULT_MAX_SUMMARY_CHARS",
    "SOLE_FOUNDER_ASSOCIATION",
    "SOLE_FOUNDER_LOGIN",
    "TRUST_TIER_SOLE_FOUNDER",
    "TRUST_TIER_UNTRUSTED",
    "FirewallDetection",
    "SanitizationResult",
    "classify_author_trust",
    "inspect_and_sanitize",
    "is_sole_founder",
    "sanitize_external_text",
]
