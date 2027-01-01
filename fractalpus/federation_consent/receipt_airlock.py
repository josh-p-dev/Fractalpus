"""Fail-closed airlock receipt verifier for cross-repo federation consent.

Pure Python 3.10+ standard library only, ``python -I`` safe, zero network calls.
Reuses privacy scanning from :mod:`fractalpus.federation_consent.capsule_guard`
and repository canonicalization from :mod:`fractalpus.federation_consent.consent_store`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from fractalpus.federation_consent.capsule_guard import scan_federation_capsule
from fractalpus.federation_consent.consent_store import canonicalize_repo_ref

__all__ = [
    "AIRLOCK_SCHEMA_VERSION",
    "DEFAULT_MAX_AGE_SECONDS",
    "DEFAULT_MAX_FUTURE_SKEW_SECONDS",
    "AirlockVerdict",
    "build_airlock_receipt",
    "is_airlock_receipt",
    "verify_airlock_receipt",
]

AIRLOCK_SCHEMA_VERSION: str = "airlock_receipt.v1"
DEFAULT_MAX_AGE_SECONDS: float = 3600.0
DEFAULT_MAX_FUTURE_SKEW_SECONDS: float = 60.0

_REQUIRED_FIELDS: tuple[str, ...] = (
    "schema_version",
    "source_repo",
    "target_repo",
    "scope",
    "consent_token",
    "issued_at",
    "expires_at",
    "digest_sha256",
)


@dataclass(frozen=True)
class AirlockVerdict:
    """Fail-closed verdict returned by :func:`verify_airlock_receipt`."""

    allowed: bool
    reason: str
    violations: tuple[str, ...] = ()
    source_repo: str = ""
    target_repo: str = ""
    scope: str = ""
    digest_sha256: str = ""
    issued_at: str = ""
    expires_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "violations": list(self.violations),
            "source_repo": self.source_repo,
            "target_repo": self.target_repo,
            "scope": self.scope,
            "digest_sha256": self.digest_sha256,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
        }


def is_airlock_receipt(receipt: Any) -> bool:
    """Return ``True`` when *receipt* declares the airlock receipt schema."""
    return (
        isinstance(receipt, Mapping)
        and receipt.get("schema_version") == AIRLOCK_SCHEMA_VERSION
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc_iso8601(value: Any) -> datetime | None:
    """Strictly parse a timezone-aware ISO-8601 timestamp into UTC."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _compute_digest(core: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json_bytes(dict(core))).hexdigest()


def _normalize_declared_peers(raw_peers: Any) -> tuple[str, ...] | None:
    """Canonicalize an optional sequence of declared peer repository refs."""
    if raw_peers is None:
        return ()
    if isinstance(raw_peers, (str, bytes, bytearray)) or not isinstance(
        raw_peers, Sequence
    ):
        return None
    peers: set[str] = set()
    for entry in raw_peers:
        if not isinstance(entry, str) or not entry.strip():
            return None
        canon = canonicalize_repo_ref(entry)
        if not canon:
            return None
        peers.add(canon)
    return tuple(sorted(peers))


def build_airlock_receipt(
    *,
    source_repo: str,
    target_repo: str,
    scope: str,
    consent_token: str,
    issued_at: str | datetime | None = None,
    expires_at: str | datetime | None = None,
    ttl_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    payload: Mapping[str, Any] | None = None,
    declared_peers: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a canonical, SHA-256 digest-bound airlock consent receipt."""
    source_canon = canonicalize_repo_ref(source_repo)
    if not source_canon:
        raise ValueError("source_repo must be a valid repository reference")
    target_canon = canonicalize_repo_ref(target_repo)
    if not target_canon:
        raise ValueError("target_repo must be a valid repository reference")
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("scope must be a non-empty string")
    if not isinstance(consent_token, str) or not consent_token.strip():
        raise ValueError("consent_token must be a non-empty string")

    if issued_at is None:
        issued_dt = _utc_now()
    elif isinstance(issued_at, datetime):
        if issued_at.tzinfo is None or issued_at.utcoffset() is None:
            raise ValueError("issued_at datetime must be timezone-aware")
        issued_dt = issued_at.astimezone(timezone.utc)
    else:
        parsed_issued = _parse_utc_iso8601(issued_at)
        if parsed_issued is None:
            raise ValueError("issued_at must be a valid timezone-aware ISO-8601 string")
        issued_dt = parsed_issued

    if expires_at is None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        expires_dt = issued_dt + timedelta(seconds=ttl_seconds)
    elif isinstance(expires_at, datetime):
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValueError("expires_at datetime must be timezone-aware")
        expires_dt = expires_at.astimezone(timezone.utc)
    else:
        parsed_expires = _parse_utc_iso8601(expires_at)
        if parsed_expires is None:
            raise ValueError("expires_at must be a valid timezone-aware ISO-8601 string")
        expires_dt = parsed_expires

    if expires_dt <= issued_dt:
        raise ValueError("expires_at must be strictly later than issued_at")

    peers = _normalize_declared_peers(declared_peers)
    if peers is None:
        raise ValueError("declared_peers must be a sequence of valid repository refs")

    if payload is not None and not isinstance(payload, Mapping):
        raise TypeError(f"payload must be a Mapping, got {type(payload).__name__}")

    core: dict[str, Any] = {
        "schema_version": AIRLOCK_SCHEMA_VERSION,
        "source_repo": source_canon,
        "target_repo": target_canon,
        "scope": scope.strip(),
        "consent_token": consent_token.strip(),
        "issued_at": _format_utc_iso(issued_dt),
        "expires_at": _format_utc_iso(expires_dt),
        "declared_peers": list(peers),
        "payload": dict(payload) if payload is not None else {},
    }
    digest_sha256 = _compute_digest(core)
    receipt = dict(core)
    receipt["digest_sha256"] = digest_sha256
    return receipt


def verify_airlock_receipt(
    receipt: Any,
    *,
    expected_source_repo: str | None = None,
    expected_target_repo: str | None = None,
    expected_scope: str | None = None,
    now: datetime | str | None = None,
    max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
    max_future_skew_seconds: float = DEFAULT_MAX_FUTURE_SKEW_SECONDS,
    forbidden_usernames: Sequence[str] = (),
    forbidden_slugs: Sequence[str] = (),
) -> AirlockVerdict:
    """Verify redaction, scope isolation, token freshness, and SHA-256 digest binding.

    Fails closed on any missing, malformed, expired, future-dated, tampered,
    cross-scope, or unredacted receipt.
    """
    if not isinstance(receipt, Mapping):
        return AirlockVerdict(allowed=False, reason="invalid_receipt_type")

    missing = [field for field in _REQUIRED_FIELDS if field not in receipt]
    if missing:
        return AirlockVerdict(
            allowed=False,
            reason=f"missing_fields:{','.join(missing)}",
        )

    if receipt.get("schema_version") != AIRLOCK_SCHEMA_VERSION:
        return AirlockVerdict(allowed=False, reason="invalid_schema_version")

    raw_token = receipt.get("consent_token")
    if not isinstance(raw_token, str) or not raw_token.strip():
        return AirlockVerdict(allowed=False, reason="missing_consent_token")

    source_canon = canonicalize_repo_ref(receipt.get("source_repo"))
    target_canon = canonicalize_repo_ref(receipt.get("target_repo"))
    raw_scope = receipt.get("scope")
    scope = raw_scope.strip() if isinstance(raw_scope, str) else ""

    if not source_canon:
        return AirlockVerdict(allowed=False, reason="invalid_source_repo")
    if not target_canon:
        return AirlockVerdict(
            allowed=False,
            reason="invalid_target_repo",
            source_repo=source_canon,
        )
    if not scope:
        return AirlockVerdict(
            allowed=False,
            reason="invalid_scope",
            source_repo=source_canon,
            target_repo=target_canon,
        )

    if expected_source_repo is not None:
        exp_src = canonicalize_repo_ref(expected_source_repo)
        if not exp_src or exp_src != source_canon:
            return AirlockVerdict(
                allowed=False,
                reason="source_repo_mismatch",
                source_repo=source_canon,
                target_repo=target_canon,
                scope=scope,
            )

    if expected_target_repo is not None:
        exp_tgt = canonicalize_repo_ref(expected_target_repo)
        if not exp_tgt or exp_tgt != target_canon:
            return AirlockVerdict(
                allowed=False,
                reason="target_repo_mismatch",
                source_repo=source_canon,
                target_repo=target_canon,
                scope=scope,
            )

    if expected_scope is not None and (
        not isinstance(expected_scope, str) or expected_scope.strip() != scope
    ):
        return AirlockVerdict(
            allowed=False,
            reason="scope_mismatch",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
        )

    declared_peers = _normalize_declared_peers(receipt.get("declared_peers"))
    if declared_peers is None:
        return AirlockVerdict(
            allowed=False,
            reason="invalid_declared_peers",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
        )
    if declared_peers and target_canon not in declared_peers:
        return AirlockVerdict(
            allowed=False,
            reason="undeclared_peer_leakage",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
        )

    if now is None:
        now_dt = _utc_now()
    elif isinstance(now, datetime):
        if now.tzinfo is None or now.utcoffset() is None:
            return AirlockVerdict(
                allowed=False,
                reason="invalid_now",
                source_repo=source_canon,
                target_repo=target_canon,
                scope=scope,
            )
        now_dt = now.astimezone(timezone.utc)
    else:
        parsed_now = _parse_utc_iso8601(now)
        if parsed_now is None:
            return AirlockVerdict(
                allowed=False,
                reason="invalid_now",
                source_repo=source_canon,
                target_repo=target_canon,
                scope=scope,
            )
        now_dt = parsed_now

    issued_raw = receipt.get("issued_at")
    expires_raw = receipt.get("expires_at")
    issued_dt = _parse_utc_iso8601(issued_raw)
    if issued_dt is None:
        return AirlockVerdict(
            allowed=False,
            reason="malformed_issued_at",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
        )
    expires_dt = _parse_utc_iso8601(expires_raw)
    if expires_dt is None:
        return AirlockVerdict(
            allowed=False,
            reason="malformed_expires_at",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
            issued_at=str(issued_raw),
        )

    issued_str = _format_utc_iso(issued_dt)
    expires_str = _format_utc_iso(expires_dt)

    if expires_dt <= issued_dt:
        return AirlockVerdict(
            allowed=False,
            reason="invalid_token_window",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
            issued_at=issued_str,
            expires_at=expires_str,
        )

    if issued_dt > now_dt + timedelta(seconds=max_future_skew_seconds):
        return AirlockVerdict(
            allowed=False,
            reason="token_future_dated",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
            issued_at=issued_str,
            expires_at=expires_str,
        )

    if now_dt >= expires_dt:
        return AirlockVerdict(
            allowed=False,
            reason="token_expired",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
            issued_at=issued_str,
            expires_at=expires_str,
        )

    if (now_dt - issued_dt).total_seconds() > max_age_seconds:
        return AirlockVerdict(
            allowed=False,
            reason="token_too_old",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
            issued_at=issued_str,
            expires_at=expires_str,
        )

    provided_digest = receipt.get("digest_sha256")
    if not isinstance(provided_digest, str) or not provided_digest.strip():
        return AirlockVerdict(
            allowed=False,
            reason="missing_digest",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
            issued_at=issued_str,
            expires_at=expires_str,
        )

    core = {k: v for k, v in receipt.items() if k != "digest_sha256"}
    try:
        expected_digest = _compute_digest(core)
    except (TypeError, ValueError):
        return AirlockVerdict(
            allowed=False,
            reason="non_canonical_receipt",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
            issued_at=issued_str,
            expires_at=expires_str,
        )

    if not hmac.compare_digest(expected_digest, provided_digest.strip()):
        return AirlockVerdict(
            allowed=False,
            reason="digest_mismatch",
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
            digest_sha256=provided_digest.strip(),
            issued_at=issued_str,
            expires_at=expires_str,
        )

    scan_report = scan_federation_capsule(
        receipt,
        forbidden_usernames=forbidden_usernames,
        forbidden_slugs=forbidden_slugs,
    )
    if not scan_report.clean:
        return AirlockVerdict(
            allowed=False,
            reason="redaction_violation",
            violations=scan_report.violations,
            source_repo=source_canon,
            target_repo=target_canon,
            scope=scope,
            digest_sha256=expected_digest,
            issued_at=issued_str,
            expires_at=expires_str,
        )

    return AirlockVerdict(
        allowed=True,
        reason="ok",
        violations=(),
        source_repo=source_canon,
        target_repo=target_canon,
        scope=scope,
        digest_sha256=expected_digest,
        issued_at=issued_str,
        expires_at=expires_str,
    )
