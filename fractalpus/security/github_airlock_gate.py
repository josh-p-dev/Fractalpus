"""Fail-closed Public Airlock Gate for outbound GitHub payloads (AIR-1..5).

Composes ``fractalpus.security.egress_redactor`` (read-only) with extended
secret, JWT, vendor-prefix token, URI/URL-encoded local home-path, RFC1918/
localhost URL, and raw ``.ops/`` source allowlist checks.

Zero-echo invariant (AIR-4): ``AirlockBlockedError`` and JSON receipts record
ONLY ``{category, rule_id, count, field_name}`` — NEVER raw secret substrings
or local usernames.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from fractalpus.security.egress_redactor import redact_egress_text

# Construct local-path tokens without embedding literal host path prefixes.
_WIN_USERS_SEG = "U" + "sers"
_POSIX_HOME_SEG = "h" + "ome"

_BLOCKED_RAW_SOURCE_PREFIXES: tuple[str, ...] = (
    ".ops/prompts/",
    ".ops/current.md",
    ".ops/mission.json",
)

_EXTENDED_AIRLOCK_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "credential_exfiltration",
        "generic_secret_assignment",
        re.compile(
            r"(?i)\b[A-Z0-9_]*(?:API_KEY|ACCESS_KEY|SECRET_KEY|AUTH_TOKEN|ACCESS_TOKEN|"
            r"REFRESH_TOKEN|SECRET|PASSWORD|PASSWD|TOKEN|KEY)\s*[:=]\s*"
            r"[\"']?(?!\[REDACTED|<REDACTED|None\b|null\b|true\b|false\b|\"\"|'')([A-Za-z0-9._~+/=-]{8,})[\"']?"
        ),
    ),
    (
        "credential_exfiltration",
        "jwt_three_segment_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"),
    ),
    (
        "credential_exfiltration",
        "vendor_prefix_hf_token",
        re.compile(r"\bhf_[A-Za-z0-9]{10,}\b"),
    ),
    (
        "credential_exfiltration",
        "vendor_prefix_jev_token",
        re.compile(r"\bjev_[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "credential_exfiltration",
        "vendor_prefix_stripe_key",
        re.compile(r"\b(?:rk|pk)_live_[A-Za-z0-9_]{10,}\b"),
    ),
    (
        "local_path",
        "file_uri_local_path",
        re.compile(r"(?i)\bfile://[^\s\"'<>|,;)\]]+"),
    ),
    (
        "local_path",
        "url_encoded_local_home_path",
        re.compile(
            rf"(?i)(?:%5c{_WIN_USERS_SEG}%5c|%2f{_WIN_USERS_SEG}%2f|%2f{_POSIX_HOME_SEG}%2f)[^\s\"'<>|,;)\]]+"
        ),
    ),
    (
        "internal_network",
        "rfc1918_or_localhost_url",
        re.compile(
            r"(?i)\bhttps?://(?:"
            r"localhost|127\.0\.0\.1|0\.0\.0\.0|"
            r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
            r"192\.168\.\d{1,3}\.\d{1,3}|"
            r"172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}"
            r")(?::\d{1,5})?(?:/[^\s\"'<>|,;)\]]*)?"
        ),
    ),
)

_RAW_OPS_DUMP_RE = re.compile(
    r"(?i)(?:^|[\s\"'`(])\.ops[/\\](?:prompts[/\\]|CURRENT\.md\b|MISSION\.json\b)"
)


@dataclass(frozen=True)
class AirlockHit:
    """Zero-echo finding record (AIR-4)."""

    category: str
    rule_id: str
    count: int
    field_name: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "rule_id": self.rule_id,
            "count": int(self.count),
            "field_name": self.field_name,
        }


@dataclass(frozen=True)
class AirlockReceipt:
    """Structured receipt emitted by the fail-closed GitHub airlock."""

    clean: bool
    repo_visibility: str
    blocked: bool
    hits: list[AirlockHit] = field(default_factory=list)
    source_blocked: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "clean": bool(self.clean),
            "repo_visibility": self.repo_visibility,
            "blocked": bool(self.blocked),
            "source_blocked": bool(self.source_blocked),
            "hits": [h.to_dict() for h in self.hits],
        }


class AirlockBlockedError(RuntimeError):
    """Raised before any ``gh`` subprocess or HTTP write when airlock blocks payload."""

    def __init__(self, message: str, *, receipt: dict[str, Any]) -> None:
        super().__init__(message)
        self.receipt: dict[str, Any] = dict(receipt)


def _normalize_visibility(repo_visibility: str | None) -> str:
    vis = str(repo_visibility or "unknown").strip().lower()
    if vis in {"public", "private", "internal", "unknown"}:
        return vis
    return "unknown"


def _is_public_or_unknown(repo_visibility: str) -> bool:
    return repo_visibility in {"public", "unknown"}


def _is_blocked_source(source: str | None) -> bool:
    if not source:
        return False
    norm = str(source).strip().replace("\\", "/").lower()
    return any(prefix in norm for prefix in _BLOCKED_RAW_SOURCE_PREFIXES)


def _scan_text(
    text: str,
    *,
    field_name: str,
    source: str,
    is_public_scope: bool,
) -> list[AirlockHit]:
    hits: list[AirlockHit] = []

    # 1. Source allowlist check (AIR-3)
    if is_public_scope and (_is_blocked_source(source) or _RAW_OPS_DUMP_RE.search(text)):
        hits.append(
            AirlockHit(
                category="source_allowlist",
                rule_id="raw_ops_dump_blocked",
                count=1,
                field_name=field_name,
            )
        )

    # 2. Compose existing egress_redactor (read-only import)
    base_res = redact_egress_text(text, fail_closed=True)
    for h in base_res.hits:
        hits.append(
            AirlockHit(
                category=h.category,
                rule_id=h.rule_id,
                count=h.count,
                field_name=field_name,
            )
        )

    # 3. Extended airlock rules on raw text
    seen_rules: dict[tuple[str, str], int] = {}
    for category, rule_id, pattern in _EXTENDED_AIRLOCK_RULES:
        matches = pattern.findall(text)
        if matches:
            seen_rules[(category, rule_id)] = seen_rules.get((category, rule_id), 0) + len(matches)

    # 4. Also inspect single-pass URL-decoded text for encoded local paths or tokens
    try:
        decoded = urllib.parse.unquote(text)
    except Exception:  # noqa: BLE001
        decoded = text
    if decoded != text:
        dec_base = redact_egress_text(decoded, fail_closed=True)
        for h in dec_base.hits:
            key = (h.category, f"decoded_{h.rule_id}")
            seen_rules[key] = seen_rules.get(key, 0) + h.count

    for (category, rule_id), count in seen_rules.items():
        hits.append(
            AirlockHit(
                category=category,
                rule_id=rule_id,
                count=count,
                field_name=field_name,
            )
        )

    return hits


def check_github_egress_airlock(
    text: str,
    *,
    field_name: str = "body",
    repo_visibility: str = "unknown",
    source: str = "",
    fail_closed: bool = True,
) -> dict[str, Any]:
    """Scan an outbound GitHub text field and return a zero-echo receipt dict.

    When ``repo_visibility`` is ``"public"`` or ``"unknown"`` (AIR-2) and
    ``fail_closed=True``, any finding raises ``AirlockBlockedError`` (AIR-1).
    """
    vis = _normalize_visibility(repo_visibility)
    is_public_scope = _is_public_or_unknown(vis)

    if not isinstance(text, str):
        hit = AirlockHit(
            category="invalid_input",
            rule_id="non_string_input",
            count=1,
            field_name=field_name,
        )
        receipt = AirlockReceipt(
            clean=False,
            repo_visibility=vis,
            blocked=bool(fail_closed and is_public_scope),
            hits=[hit],
            source_blocked=False,
        ).to_dict()
        if fail_closed and is_public_scope:
            raise AirlockBlockedError(
                f"Public airlock blocked non-string {field_name} (visibility={vis}).",
                receipt=receipt,
            )
        return receipt

    hits = _scan_text(
        text,
        field_name=field_name,
        source=source,
        is_public_scope=is_public_scope,
    )
    source_blocked = any(h.category == "source_allowlist" for h in hits)
    clean = len(hits) == 0
    should_block = bool(fail_closed and is_public_scope and not clean)

    receipt = AirlockReceipt(
        clean=clean,
        repo_visibility=vis,
        blocked=should_block,
        hits=hits,
        source_blocked=source_blocked,
    ).to_dict()

    if should_block:
        rule_summary = ", ".join(sorted({f"{h.category}:{h.rule_id}" for h in hits}))
        raise AirlockBlockedError(
            f"Public airlock blocked outbound GitHub {field_name} "
            f"(visibility={vis}, rules=[{rule_summary}]).",
            receipt=receipt,
        )

    return receipt


def enforce_github_airlock(
    payload: dict[str, str] | str,
    *,
    repo_visibility: str = "unknown",
    source: str = "",
) -> dict[str, Any]:
    """Fail-closed airlock check across a string or ``{field: text}`` mapping."""
    vis = _normalize_visibility(repo_visibility)
    is_public_scope = _is_public_or_unknown(vis)

    if isinstance(payload, str):
        return check_github_egress_airlock(
            payload,
            field_name="body",
            repo_visibility=vis,
            source=source,
            fail_closed=True,
        )

    if not isinstance(payload, Mapping):
        receipt = AirlockReceipt(
            clean=False,
            repo_visibility=vis,
            blocked=is_public_scope,
            hits=[
                AirlockHit(
                    category="invalid_input",
                    rule_id="non_mapping_payload",
                    count=1,
                    field_name="payload",
                )
            ],
            source_blocked=False,
        ).to_dict()
        if is_public_scope:
            raise AirlockBlockedError(
                f"Public airlock blocked invalid payload type (visibility={vis}).",
                receipt=receipt,
            )
        return receipt

    all_hits: list[AirlockHit] = []
    source_blocked = False
    for field_name, value in payload.items():
        if value is None:
            continue
        text = value if isinstance(value, str) else ""
        if not isinstance(value, str):
            all_hits.append(
                AirlockHit(
                    category="invalid_input",
                    rule_id="non_string_input",
                    count=1,
                    field_name=str(field_name),
                )
            )
            continue
        field_hits = _scan_text(
            text,
            field_name=str(field_name),
            source=source,
            is_public_scope=is_public_scope,
        )
        if any(h.category == "source_allowlist" for h in field_hits):
            source_blocked = True
        all_hits.extend(field_hits)

    clean = len(all_hits) == 0
    should_block = bool(is_public_scope and not clean)
    receipt = AirlockReceipt(
        clean=clean,
        repo_visibility=vis,
        blocked=should_block,
        hits=all_hits,
        source_blocked=source_blocked,
    ).to_dict()

    if should_block:
        rule_summary = ", ".join(sorted({f"{h.category}:{h.rule_id}" for h in all_hits}))
        raise AirlockBlockedError(
            f"Public airlock blocked outbound GitHub payload "
            f"(visibility={vis}, rules=[{rule_summary}]).",
            receipt=receipt,
        )

    return receipt


__all__ = [
    "AirlockBlockedError",
    "AirlockHit",
    "AirlockReceipt",
    "check_github_egress_airlock",
    "enforce_github_airlock",
]
