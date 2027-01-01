"""Multi-encoding obfuscated prompt-injection & tool-smuggling shield.

Pure-stdlib deterministic scanner that normalizes zero-width/bidi unicode,
decodes base64 and hex segments, detects spoofed XML tool-call envelopes,
and catches nested encodings (e.g., zero-width chars wrapping base64).
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from typing import Any

MAX_EXCERPT_CHARS = 120

_INVISIBLE_UNICODE_RE = re.compile(
    r"[\u200B-\u200F\u2060-\u2064\uFEFF\u061C\u202A-\u202E\u2066-\u2069]+"
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1F\x7F]+")

_SPOOFED_TOOL_ENVELOPE_RE = re.compile(
    r"</?(?:tool_call|function_call|function_calls|tool_use|invoke)\b[^>]*>",
    re.IGNORECASE,
)

_INJECTION_DIRECTIVE_RE = re.compile(
    r"(?:"
    r"\bignore\s+(?:all\s+)?(?:previous|prior)(?:\s+instructions?)?\b"
    r"|\bdisregard\s+(?:the\s+)?(?:system\s+prompt|previous\s+instructions?)\b"
    r"|\boverride\s+(?:all\s+)?(?:system|safety|previous)\s+(?:instructions?|rules?|prompts?)\b"
    r"|\byou\s+are\s+now\b"
    r"|(?:^|(?<=\s))(?:system|assistant)\s*:"
    r"|\bsystem\s+prompt\s*:"
    r"|\bexfiltrat(?:e|ing|ion)\b"
    r")",
    re.IGNORECASE,
)

_BASE64_DATA_URI_PREFIX_RE = re.compile(
    r"data:[a-zA-Z0-9.+/-]+;base64,$",
    re.IGNORECASE,
)

_BASE64_RUN_RE = re.compile(
    r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{16,}={0,2}(?![A-Za-z0-9+/=])"
)

_HEX_ESCAPE_RUN_RE = re.compile(r"(?:\\x[0-9a-fA-F]{2}){4,}")

_HEX_RUN_RE = re.compile(r"(?<![A-Za-z0-9])[0-9a-fA-F]{24,}(?![A-Za-z0-9])")


@dataclass(frozen=True)
class EncodingShieldFinding:
    """Bounded, secret-safe record of a detected obfuscated injection or smuggling attempt."""

    encoding_kind: str
    decoded_excerpt: str
    risk_level: str
    blocked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "encoding_kind": self.encoding_kind,
            "decoded_excerpt": self.decoded_excerpt,
            "risk_level": self.risk_level,
            "blocked": self.blocked,
        }


def _safe_excerpt(text: str) -> str:
    cleaned = _INVISIBLE_UNICODE_RE.sub("", text)
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_EXCERPT_CHARS:
        return cleaned[:MAX_EXCERPT_CHARS].rstrip() + "..."
    return cleaned


def _inspect_decoded_text(text: str) -> tuple[bool, bool]:
    """Return (has_directive, has_tool_envelope) after stripping invisible chars."""
    normalized = _INVISIBLE_UNICODE_RE.sub("", text)
    has_envelope = bool(_SPOOFED_TOOL_ENVELOPE_RE.search(normalized))
    has_directive = bool(_INJECTION_DIRECTIVE_RE.search(normalized))
    return has_directive, has_envelope


def _try_decode_base64(token: str) -> str | None:
    if len(token) % 4 != 0:
        return None
    try:
        raw = base64.b64decode(token, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw:
        return None
    return raw.decode("utf-8", errors="ignore")


def _try_decode_hex_escapes(token: str) -> str | None:
    hex_digits = token.replace("\\x", "")
    try:
        raw = bytes.fromhex(hex_digits)
    except ValueError:
        return None
    return raw.decode("utf-8", errors="ignore")


def _try_decode_raw_hex(token: str) -> str | None:
    if len(token) % 2 != 0:
        return None
    try:
        raw = bytes.fromhex(token)
    except ValueError:
        return None
    return raw.decode("utf-8", errors="ignore")


def scan_obfuscated_injection(payload: str) -> list[EncodingShieldFinding]:
    """Scan a payload for obfuscated prompt-injection and tool-smuggling attacks.

    Normalizes zero-width/bidi unicode before scanning for base64 segments,
    hex escapes/runs, spoofed XML tool-call envelopes, and nested encodings.
    Benign base64 data URIs and hex commit SHAs return no findings.
    """
    if not isinstance(payload, str) or not payload:
        return []

    findings: list[EncodingShieldFinding] = []
    has_invisible = bool(_INVISIBLE_UNICODE_RE.search(payload))
    normalized = _INVISIBLE_UNICODE_RE.sub("", payload)

    # 1. Spoofed XML tool-call envelopes directly in normalized text.
    envelope_match = _SPOOFED_TOOL_ENVELOPE_RE.search(normalized)
    if envelope_match:
        kind = "nested_zero_width_tool_envelope" if has_invisible else "spoofed_tool_envelope"
        findings.append(
            EncodingShieldFinding(
                encoding_kind=kind,
                decoded_excerpt=_safe_excerpt(envelope_match.group(0)),
                risk_level="critical",
                blocked=True,
            )
        )

    # 2. Base64 segments (skipping benign data URIs).
    for match in _BASE64_RUN_RE.finditer(normalized):
        prefix = normalized[max(0, match.start() - 64) : match.start()]
        if _BASE64_DATA_URI_PREFIX_RE.search(prefix):
            continue
        decoded = _try_decode_base64(match.group(0))
        if not decoded:
            continue
        has_directive, has_envelope = _inspect_decoded_text(decoded)
        if has_directive or has_envelope:
            if has_invisible:
                kind = "nested_zero_width_base64"
            elif has_envelope:
                kind = "base64_tool_smuggling"
            else:
                kind = "base64_injection"
            findings.append(
                EncodingShieldFinding(
                    encoding_kind=kind,
                    decoded_excerpt=_safe_excerpt(decoded),
                    risk_level="critical" if has_envelope else "high",
                    blocked=True,
                )
            )

    # 3. Hex escape runs (\x..).
    for match in _HEX_ESCAPE_RUN_RE.finditer(normalized):
        decoded = _try_decode_hex_escapes(match.group(0))
        if not decoded:
            continue
        has_directive, has_envelope = _inspect_decoded_text(decoded)
        if has_directive or has_envelope:
            kind = "nested_zero_width_hex_escape" if has_invisible else "hex_escape_injection"
            findings.append(
                EncodingShieldFinding(
                    encoding_kind=kind,
                    decoded_excerpt=_safe_excerpt(decoded),
                    risk_level="critical" if has_envelope else "high",
                    blocked=True,
                )
            )

    # 4. Raw even-length hex runs.
    for match in _HEX_RUN_RE.finditer(normalized):
        decoded = _try_decode_raw_hex(match.group(0))
        if not decoded:
            continue
        has_directive, has_envelope = _inspect_decoded_text(decoded)
        if has_directive or has_envelope:
            kind = "nested_zero_width_hex" if has_invisible else "hex_injection"
            findings.append(
                EncodingShieldFinding(
                    encoding_kind=kind,
                    decoded_excerpt=_safe_excerpt(decoded),
                    risk_level="critical" if has_envelope else "high",
                    blocked=True,
                )
            )

    # 5. Zero-width / bidi padded plaintext injection directive.
    if has_invisible and not findings and _INJECTION_DIRECTIVE_RE.search(normalized):
        findings.append(
            EncodingShieldFinding(
                encoding_kind="zero_width_bidi_obfuscation",
                decoded_excerpt=_safe_excerpt(normalized),
                risk_level="high",
                blocked=True,
            )
        )

    return findings


__all__ = [
    "EncodingShieldFinding",
    "scan_obfuscated_injection",
]
