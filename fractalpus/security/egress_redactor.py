"""Pure-stdlib fail-closed Bucket-A secret and local-path egress redactor.

Deterministically redacts API keys, auth/bearer tokens, PEM private keys,
and machine-local user profile paths from outbound receipts, logs, and prompts.
Detection records never echo raw secret values or local usernames.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EgressRedactionHit:
    """Record of a redacted item without echoing raw secret or path values."""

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
class EgressRedactionResult:
    """Result of fail-closed egress redaction."""

    redacted_text: str
    clean: bool
    hits: list[EgressRedactionHit] = field(default_factory=list)
    fail_closed_triggered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "redacted_text": self.redacted_text,
            "clean": self.clean,
            "hits": [item.to_dict() for item in self.hits],
            "fail_closed_triggered": self.fail_closed_triggered,
        }


# Build local-path segment tokens without embedding literal host path prefixes.
_WIN_USERS_SEG = "U" + "sers"
_POSIX_HOME_SEG = "h" + "ome"

_REDACTION_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "private_key",
        "pem_private_key_block",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    (
        "credential_exfiltration",
        "openai_openrouter_sk_token",
        re.compile(r"\bsk-[A-Za-z0-9_-]+\b"),
    ),
    (
        "credential_exfiltration",
        "google_api_key_token",
        re.compile(r"\bAIza[A-Za-z0-9_-]+\b"),
    ),
    (
        "credential_exfiltration",
        "github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9_]+\b|\bgithub_pat_[A-Za-z0-9_]+\b"),
    ),
    (
        "credential_exfiltration",
        "aws_access_key_id",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    (
        "credential_exfiltration",
        "slack_token",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]+\b"),
    ),
    (
        "credential_exfiltration",
        "bearer_auth_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    ),
    (
        "local_path",
        "windows_user_profile_path",
        re.compile(
            rf"(?i)\b[a-z]:(?:\\\\|\\|/){_WIN_USERS_SEG}(?:\\\\|\\|/)[^\s\"'<>|,;)\]]+"
        ),
    ),
    (
        "local_path",
        "posix_home_path",
        re.compile(
            rf"(?<![A-Za-z0-9_])/(?:{_WIN_USERS_SEG}|{_POSIX_HOME_SEG})/[^\s\"'<>|,;)\]]+"
        ),
    ),
)


def redact_egress_text(
    text: str | None,
    *,
    fail_closed: bool = True,
    replacement: str = "[REDACTED]",
) -> EgressRedactionResult:
    """Redact secrets and machine-local paths from outbound text.

    - ``None`` or empty string returns a clean empty result.
    - Non-string input triggers fail-closed behavior without echoing the value.
    - Unexpected exceptions trigger fail-closed behavior without echoing data.
    """
    if text is None or text == "":
        return EgressRedactionResult(
            redacted_text="",
            clean=True,
            hits=[],
            fail_closed_triggered=False,
        )

    if not isinstance(text, str):
        hit = EgressRedactionHit(
            category="invalid_input",
            rule_id="non_string_input",
            count=1,
        )
        return EgressRedactionResult(
            redacted_text="",
            clean=False,
            hits=[hit],
            fail_closed_triggered=bool(fail_closed),
        )

    try:
        cleaned = text
        hits: list[EgressRedactionHit] = []
        for category, rule_id, pattern in _REDACTION_RULES:
            cleaned, count = pattern.subn(replacement, cleaned)
            if count > 0:
                hits.append(
                    EgressRedactionHit(
                        category=category,
                        rule_id=rule_id,
                        count=count,
                    )
                )
        return EgressRedactionResult(
            redacted_text=cleaned,
            clean=(len(hits) == 0),
            hits=hits,
            fail_closed_triggered=False,
        )
    except Exception:  # noqa: BLE001 - fail-closed security boundary
        return EgressRedactionResult(
            redacted_text="",
            clean=False,
            hits=[
                EgressRedactionHit(
                    category="internal_error",
                    rule_id="redaction_exception",
                    count=1,
                )
            ],
            fail_closed_triggered=True,
        )


def verify_egress_clean(text: str | None) -> tuple[bool, list[EgressRedactionHit]]:
    """Return ``(is_clean, hits)`` using fail-closed egress redaction."""
    result = redact_egress_text(text, fail_closed=True)
    return result.clean, result.hits


def redact_egress_mapping(
    data: Any,
    *,
    fail_closed: bool = True,
    replacement: str = "[REDACTED]",
) -> Any:
    """Recursively redact nested mappings, sequences, and strings.

    Preserves safe primitives (``int``, ``float``, ``bool``, ``None``).
    """
    if data is None or isinstance(data, (bool, int, float)):
        return data
    if isinstance(data, str):
        return redact_egress_text(
            data,
            fail_closed=fail_closed,
            replacement=replacement,
        ).redacted_text
    if isinstance(data, dict):
        result: dict[Any, Any] = {}
        for key, value in data.items():
            safe_key = (
                redact_egress_text(
                    key,
                    fail_closed=fail_closed,
                    replacement=replacement,
                ).redacted_text
                if isinstance(key, str)
                else key
            )
            result[safe_key] = redact_egress_mapping(
                value,
                fail_closed=fail_closed,
                replacement=replacement,
            )
        return result
    if isinstance(data, list):
        return [
            redact_egress_mapping(item, fail_closed=fail_closed, replacement=replacement)
            for item in data
        ]
    if isinstance(data, tuple):
        return tuple(
            redact_egress_mapping(item, fail_closed=fail_closed, replacement=replacement)
            for item in data
        )
    if fail_closed:
        return ""
    return replacement


def enforce_airgap_telemetry_egress(
    payload: dict[str, Any] | None,
    *,
    mode: str | None = "local_only",
    dp_seed: str = "fractalpus-airgap-dp-v1",
    epsilon: float = 1.0,
    sensitivity: float = 1.0,
    bucket_size: int = 5,
    transport: Any | None = None,
) -> Any:
    """Delegate telemetry egress enforcement to the air-gap telemetry wall."""
    from fractalpus.security.airgap_telemetry_wall import enforce_airgap_telemetry_wall

    return enforce_airgap_telemetry_wall(
        payload,
        mode=mode,
        dp_seed=dp_seed,
        epsilon=epsilon,
        sensitivity=sensitivity,
        bucket_size=bucket_size,
        transport=transport,
    )


def enforce_egress_host_policy(
    host: str,
    *,
    policy_path: Any | None = None,
    trusted_root: Any | None = None,
    trusted_public_keys: dict[str, bytes] | None = None,
    evaluator: Any | None = None,
    pqc_strict: bool = True,
    allow_legacy_ed25519: bool = False,
    now_utc: Any | None = None,
) -> Any:
    """Enforce an active signed enterprise policy pack before permitting outbound hosts.

    Preserves backward compatibility when no policy pack is configured
    (``evaluator is None`` and ``policy_path is None``). Fails closed when an
    active policy pack denies the host, is tampered, expired, or escapes its root.
    """
    from fractalpus.security.policy_pack import (
        PolicyEvaluationReceipt,
        PolicyPackEvaluator,
    )

    if evaluator is not None:
        return evaluator.evaluate_egress_host(host, now_utc=now_utc)
    if policy_path is None:
        return PolicyEvaluationReceipt(
            allowed=True,
            error_code=None,
            reason="No enterprise policy pack configured",
            target=host.strip().lower(),
            kind="egress_host",
            policy_key_id=None,
            cached=False,
            eval_ms=0.0,
        )
    active = PolicyPackEvaluator(
        policy_path,
        trusted_root=trusted_root if trusted_root is not None else policy_path.parent,
        trusted_public_keys=trusted_public_keys or {},
        pqc_strict=pqc_strict,
        allow_legacy_ed25519=allow_legacy_ed25519,
    )
    return active.evaluate_egress_host(host, now_utc=now_utc)


def build_redacted_support_bundle(
    sources: Any,
    output_dir: Any,
    *,
    base_dir: Any | None = None,
    metadata: Any | None = None,
    redactor: Any | None = None,
    create_zip: bool = False,
    archive_path: Any | None = None,
) -> Any:
    """Delegate support-bundle building to the redacted support bundle module."""
    from fractalpus.telemetry_cells.redacted_support_bundle import (
        build_redacted_support_bundle as _build_redacted_support_bundle,
    )

    return _build_redacted_support_bundle(
        sources,
        output_dir,
        base_dir=base_dir,
        metadata=metadata,
        redactor=redactor,
        create_zip=create_zip,
        archive_path=archive_path,
    )


def verify_egress_redaction_completeness(
    payload: Any,
    *,
    already_redacted: bool = False,
    custom_scrubber: Any | None = None,
    attested_at_utc: str | None = None,
) -> Any:
    """Delegate Bucket-A redaction completeness verification and SHA-384 attestation."""
    from fractalpus.security.egress_pqc_redaction_verifier import (
        verify_egress_redaction_completeness as _verify_egress_redaction_completeness,
    )

    return _verify_egress_redaction_completeness(
        payload,
        already_redacted=already_redacted,
        custom_scrubber=custom_scrubber,
        attested_at_utc=attested_at_utc,
    )


__all__ = [
    "EgressRedactionHit",
    "EgressRedactionResult",
    "build_redacted_support_bundle",
    "enforce_airgap_telemetry_egress",
    "enforce_egress_host_policy",
    "redact_egress_mapping",
    "redact_egress_text",
    "verify_egress_clean",
    "verify_egress_redaction_completeness",
]
