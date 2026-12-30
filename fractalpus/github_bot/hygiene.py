"""Bucket-A hygiene scanner and redactor aligned with `scripts/check_public_hygiene.py`.

Pure Python 3.10+ standard library. Zero external dependencies.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_PLACEHOLDER_USERS: frozenset[str] = frozenset({
    "user",
    "username",
    "name",
    "you",
    "your-user",
    "your_user",
    "yourname",
    "runner",
    "runneradmin",
})

_WINDOWS_USER_PATH_RE = re.compile(
    r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)([A-Za-z0-9._<>-]+)",
    re.IGNORECASE,
)
_WINDOWS_DRIVE_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9_:/])[A-Za-z]:(?:\\{1,2}|/)[^\s"'`<>|]+""",
)
_UNC_PATH_RE = re.compile(
    r"""(?<![A-Za-z0-9_\\])\\\\[A-Za-z0-9._-]+\\[^\s"'`<>|]+""",
)
_MACOS_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/Users/([A-Za-z0-9._<>-]+)",
)
_LINUX_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/home/([A-Za-z0-9._<>-]+)",
)
_RFC1918_IP_RE = re.compile(
    r"(?<![0-9.])("
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r")(?![0-9.])"
)
# Constructed via concatenation so the scanner never flags its own source.
_PRIVATE_KEY_HEADER_RE = re.compile(
    "-----" + "BEGIN " + r"(?:(?:RSA|EC|DSA|OPENSSH|ENCRYPTED|PGP) )?" + "PRIVATE " + "KEY" + "-----"
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "openrouter_api_key",
        re.compile(r"\bsk-or-(?:v1-)?[A-Za-z0-9_-]{20,}\b"),
        "Possible OpenRouter API key detected.",
    ),
    (
        "anthropic_api_key",
        re.compile(r"\bsk-ant-(?:api\d+-)?[A-Za-z0-9_-]{20,}\b"),
        "Possible Anthropic API key detected.",
    ),
    (
        "openai_api_key",
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
        "Possible OpenAI-style API key detected.",
    ),
    (
        "github_pat",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        "Possible GitHub personal/OAuth token detected.",
    ),
    (
        "github_fine_grained_pat",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
        "Possible GitHub fine-grained PAT detected.",
    ),
    (
        "gitlab_pat",
        re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
        "Possible GitLab personal access token detected.",
    ),
    (
        "google_api_key",
        re.compile(r"\bAIzaSy[A-Za-z0-9_-]{30,}\b"),
        "Possible Google API key detected.",
    ),
    (
        "huggingface_token",
        re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
        "Possible HuggingFace token detected.",
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "Possible AWS access key ID detected.",
    ),
    (
        "slack_token",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
        "Possible Slack token detected.",
    ),
    (
        "private_key_header",
        _PRIVATE_KEY_HEADER_RE,
        "PEM private key header detected.",
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b"),
        "Possible Bearer token detected.",
    ),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "Possible JWT token detected.",
    ),
    (
        "generic_api_key",
        re.compile(
            r"""(?i)\b(?:api[_-]?key|access[_-]?token|secret[_-]?key)\s*[:=]\s*["']?[A-Za-z0-9._~+/=-]{16,}["']?"""
        ),
        "Possible generic API key or access token detected.",
    ),
)

_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("windows_user_path", _WINDOWS_USER_PATH_RE, "Machine-local Windows user path detected."),
    ("windows_drive_path", _WINDOWS_DRIVE_PATH_RE, "Machine-local Windows drive path detected."),
    ("unc_path", _UNC_PATH_RE, "Machine-local UNC network path detected."),
    ("macos_user_path", _MACOS_USER_PATH_RE, "Machine-local macOS user path detected."),
    ("linux_home_path", _LINUX_HOME_PATH_RE, "Machine-local Linux home path detected."),
)


@dataclass(frozen=True)
class HygieneFinding:
    """Single hygiene finding detected in scanned text."""

    rule: str
    kind: str  # "secret" | "path" | "network"
    redacted_match: str
    message: str
    blocking: bool


@dataclass(frozen=True)
class HygieneResult:
    """Aggregate result of scanning and redacting text."""

    passed: bool
    sanitized_text: str
    findings: tuple[HygieneFinding, ...]


def _is_placeholder_user(username: str) -> bool:
    if username.startswith("<") and username.endswith(">") and len(username) > 2:
        return True
    stripped = username.strip("<>").lower()
    return stripped in _PLACEHOLDER_USERS


def _is_valid_ipv4_octets(ip_text: str) -> bool:
    parts = ip_text.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        try:
            octet = int(part)
        except ValueError:
            return False
        if not (0 <= octet <= 255):
            return False
    return True


def _redact_match(value: str) -> str:
    """Return a safely redacted preview without exposing secret material."""
    if len(value) <= 10:
        return "<redacted>"
    return f"{value[:4]}...{value[-4:]}"


def scan_and_redact(text: str) -> HygieneResult:
    """Scan text for secrets, machine-local paths, and RFC1918 IPs, and redact matches.

    Returns `passed=False` if any blocking Bucket-A violation (secrets, private keys,
    or machine-local user paths) is detected.
    """
    raw = text or ""
    if not raw:
        return HygieneResult(passed=True, sanitized_text="", findings=())

    findings: list[HygieneFinding] = []
    sanitized = raw

    # 1. Secrets and private key headers (blocking Bucket-A)
    for rule, pattern, message in _SECRET_PATTERNS:
        def _replace_secret(match: re.Match[str], _rule: str = rule, _msg: str = message) -> str:
            token = match.group(0)
            findings.append(HygieneFinding(
                rule=_rule,
                kind="secret",
                redacted_match=_redact_match(token),
                message=_msg,
                blocking=True,
            ))
            return f"[REDACTED:{_rule}]"

        sanitized = pattern.sub(_replace_secret, sanitized)

    # 2. Machine-local personal user paths and drive/UNC paths (blocking Bucket-A)
    for rule, pattern, message in _PATH_PATTERNS:
        def _replace_path(
            match: re.Match[str],
            _rule: str = rule,
            _msg: str = message,
            _text: str = sanitized,
        ) -> str:
            if match.lastindex:
                user_part = match.group(1).rstrip(".,;:!?)")
                if _is_placeholder_user(user_part):
                    return match.group(0)
            elif _rule == "windows_drive_path":
                user_match = _WINDOWS_USER_PATH_RE.match(_text, match.start())
                if user_match and _is_placeholder_user(user_match.group(1).rstrip(".,;:!?)")):
                    return match.group(0)
            matched = match.group(0).rstrip(".,;:!?)")
            findings.append(HygieneFinding(
                rule=_rule,
                kind="path",
                redacted_match=_redact_match(matched),
                message=_msg,
                blocking=True,
            ))
            trailing = match.group(0)[len(matched):]
            return f"[REDACTED:{_rule}]{trailing}"

        sanitized = pattern.sub(_replace_path, sanitized)

    # 3. RFC1918 private IPv4 addresses (redacted, non-blocking)
    def _replace_ip(match: re.Match[str]) -> str:
        ip_text = match.group(1)
        if not _is_valid_ipv4_octets(ip_text):
            return match.group(0)
        findings.append(HygieneFinding(
            rule="rfc1918_ip",
            kind="network",
            redacted_match=_redact_match(ip_text),
            message="RFC1918 private IPv4 address detected.",
            blocking=False,
        ))
        return "[REDACTED:rfc1918_ip]"

    sanitized = _RFC1918_IP_RE.sub(_replace_ip, sanitized)

    passed = not any(item.blocking for item in findings)
    return HygieneResult(
        passed=passed,
        sanitized_text=sanitized,
        findings=tuple(findings),
    )


def sanitize_value(value: Any) -> tuple[Any, tuple[HygieneFinding, ...]]:
    """Recursively scan and redact strings inside str, dict, list, and tuple without mutating input."""
    if isinstance(value, str):
        result = scan_and_redact(value)
        return result.sanitized_text, result.findings

    if isinstance(value, dict):
        findings: list[HygieneFinding] = []
        sanitized_dict: dict[Any, Any] = {}
        for k, v in value.items():
            sk, kf = sanitize_value(k)
            sv, vf = sanitize_value(v)
            findings.extend(kf)
            findings.extend(vf)
            sanitized_dict[sk] = sv
        return sanitized_dict, tuple(findings)

    if isinstance(value, list):
        findings = []
        sanitized_list: list[Any] = []
        for item in value:
            si, item_findings = sanitize_value(item)
            findings.extend(item_findings)
            sanitized_list.append(si)
        return sanitized_list, tuple(findings)

    if isinstance(value, tuple):
        findings = []
        sanitized_items: list[Any] = []
        for item in value:
            si, item_findings = sanitize_value(item)
            findings.extend(item_findings)
            sanitized_items.append(si)
        return tuple(sanitized_items), tuple(findings)

    return value, ()
