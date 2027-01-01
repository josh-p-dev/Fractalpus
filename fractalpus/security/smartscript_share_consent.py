"""Canonical fail-closed verbatim repo-name consent gate for SmartScript sharing.

Pure Python 3.10+ standard library only, ``python -I`` safe, zero network calls.

Immutable P0 Founder Security Contract:
1. Default-OFF fail-closed outbound SmartScript sharing: zero SmartScripts may
   ever automatically contribute, upload, sync, publish, or federate to any
   external/public repo for any repo (private or public, local or downstream).
2. Mandatory verbatim typed-in exact-phrase human consent receipt:
   ``I CONSENT TO SHARE SMARTSCRIPTS FROM <source_repo_name> TO <target_repo>``
   bound to ``source_repo_name``, ``target_repo``, ``pack_sha256``,
   ``preview_shown is True``, and ``bucket_a_redacted is True``.
3. Zero escape hatches: ``--yes``, ``--force``, ``--auto-approve``, and
   auto-approve environment variables are hard-rejected.
"""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "FORBIDDEN_BYPASS_ENV_VARS",
    "FORBIDDEN_BYPASS_FLAGS",
    "SmartScriptShareConsentError",
    "audit_consent_redaction_resilience",
    "build_required_consent_phrase",
    "detect_bucket_a_leaks",
    "require_verbatim_smartscript_share_consent",
    "verify_verbatim_smartscript_share_consent",
]

FORBIDDEN_BYPASS_FLAGS: frozenset[str] = frozenset(
    {
        "--yes",
        "-y",
        "--force",
        "-f",
        "--auto-approve",
        "--skip-consent",
        "--no-consent",
    }
)

FORBIDDEN_BYPASS_ENV_VARS: frozenset[str] = frozenset(
    {
        "FRACTALPUS_AUTO_APPROVE_SHARE",
        "FRACTALPUS_SKIP_CONSENT",
        "SMARTSCRIPT_SHARE_BYPASS",
        "SMARTSCRIPT_AUTO_PUBLISH",
    }
)

_WINDOWS_HOME_RE = re.compile(r"[A-Za-z]:\\Users\\[^\s\"'\\/,;:]+", re.IGNORECASE)
_MACOS_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])/Users/[^\s\"'\\/,;:]+")
_LINUX_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])/home/[^\s\"'\\/,;:]+")
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    (
        "assigned_secret",
        re.compile(
            r"(?i)\b(?:api_key|secret_key|access_token|password)\s*[:=]\s*['\"]?[A-Za-z0-9_./+=-]{12,}['\"]?"
        ),
    ),
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FORBIDDEN_RECEIPT_BYPASS_KEYS: frozenset[str] = frozenset(
    {"yes", "force", "auto_approve", "bypass", "skip_consent", "no_consent"}
)


class SmartScriptShareConsentError(PermissionError):
    """Raised when outbound SmartScript sharing lacks valid verbatim human consent."""


def build_required_consent_phrase(source_repo_name: str, target_repo: str) -> str:
    """Return the exact verbatim phrase required to share SmartScripts."""
    src = str(source_repo_name).strip()
    dst = str(target_repo).strip()
    if not src or not dst:
        raise ValueError("source_repo_name and target_repo must be non-empty strings")
    return f"I CONSENT TO SHARE SMARTSCRIPTS FROM {src} TO {dst}"


def _iter_strings(value: Any, _seen: set[int] | None = None) -> list[str]:
    found: list[str] = []
    if isinstance(value, str):
        found.append(value)
        return found
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if obj_id in _seen:
        return found
    if isinstance(value, Mapping):
        _seen.add(obj_id)
        for k, v in value.items():
            if isinstance(k, str):
                found.append(k)
            found.extend(_iter_strings(v, _seen))
    elif isinstance(value, (list, tuple, set, frozenset)):
        _seen.add(obj_id)
        for item in value:
            found.extend(_iter_strings(item, _seen))
    return found


def detect_bucket_a_leaks(payload: Any) -> list[str]:
    """Detect remaining home paths or credential patterns in *payload*.

    Returns deduplicated leak category names without echoing secret values.
    """
    if payload is None:
        return []
    leaks: list[str] = []
    seen: set[str] = set()

    def _add(category: str) -> None:
        if category not in seen:
            seen.add(category)
            leaks.append(category)

    for text in _iter_strings(payload):
        if _WINDOWS_HOME_RE.search(text):
            _add("windows_home_path")
        if _MACOS_HOME_RE.search(text):
            _add("macos_home_path")
        if _LINUX_HOME_RE.search(text):
            _add("linux_home_path")
        for category, pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                _add(category)
    return leaks


def verify_verbatim_smartscript_share_consent(
    consent_receipt: Mapping[str, Any] | None = None,
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    payload: Any = None,
    source_is_private: bool = False,
    bypass_flags: Sequence[str] = (),
) -> tuple[bool, str]:
    """Verify a verbatim typed-in human consent receipt for SmartScript sharing."""
    # 1. Hard-reject bypass flags and auto-approve env vars.
    for flag in bypass_flags:
        if str(flag).strip().lower() in FORBIDDEN_BYPASS_FLAGS:
            return False, "bypass_flag_rejected"
    for env_name in FORBIDDEN_BYPASS_ENV_VARS:
        raw_val = os.environ.get(env_name, "").strip().lower()
        if raw_val in _TRUTHY_ENV_VALUES:
            return False, f"bypass_env_rejected:{env_name}"

    # 2. Require a structured mapping receipt (default-OFF fail-closed).
    if not isinstance(consent_receipt, Mapping):
        return False, "missing_consent_receipt"

    # 2b. Reject explicit bypass fields inside the consent receipt itself.
    for bypass_key in _FORBIDDEN_RECEIPT_BYPASS_KEYS:
        if consent_receipt.get(bypass_key):
            return False, f"bypass_field_rejected:{bypass_key}"

    # 2c. Enforce receipt expiry when expires_utc / expires_at is present.
    raw_expiry = consent_receipt.get("expires_utc") or consent_receipt.get("expires_at")
    if raw_expiry is not None:
        if not isinstance(raw_expiry, str) or not raw_expiry.strip():
            return False, "invalid_consent_expiry"
        try:
            expiry_dt = datetime.fromisoformat(raw_expiry.strip().replace("Z", "+00:00"))
        except ValueError:
            return False, "invalid_consent_expiry"
        if expiry_dt.tzinfo is None:
            expiry_dt = expiry_dt.replace(tzinfo=timezone.utc)
        if expiry_dt <= datetime.now(timezone.utc):
            return False, "consent_receipt_expired"

    # 3. Reject boolean-only opt-in bypasses.
    typed_phrase = consent_receipt.get("typed_phrase")
    if not isinstance(typed_phrase, str) or not typed_phrase:
        if consent_receipt.get("federation_opt_in") is True or consent_receipt.get("enabled") is True:
            return False, "boolean_opt_in_rejected"
        return False, "missing_typed_phrase"

    # 4. Validate source/target repo names and pack_sha256.
    src = str(source_repo_name).strip()
    dst = str(target_repo).strip()
    if not src or not dst:
        return False, "invalid_repo_binding"
    if not isinstance(pack_sha256, str) or not _SHA256_HEX_RE.match(pack_sha256):
        return False, "invalid_pack_sha256"

    if consent_receipt.get("source_repo_name") != src:
        return False, "source_repo_mismatch"
    if consent_receipt.get("target_repo") != dst:
        return False, "target_repo_mismatch"
    receipt_sha = consent_receipt.get("pack_sha256")
    if (
        not isinstance(receipt_sha, str)
        or not _SHA256_HEX_RE.match(receipt_sha)
        or not hmac.compare_digest(receipt_sha.lower(), pack_sha256.lower())
    ):
        return False, "pack_sha256_mismatch"

    # 5. Exact verbatim typed phrase match.
    expected_phrase = build_required_consent_phrase(src, dst)
    if typed_phrase != expected_phrase:
        return False, "typed_phrase_mismatch"

    # 6. Strict boolean preview & Bucket-A redaction attestations.
    if consent_receipt.get("preview_shown") is not True:
        return False, "preview_not_shown"
    if consent_receipt.get("bucket_a_redacted") is not True:
        return False, "bucket_a_not_redacted"

    # 7. Hard-reject unconsented private-repo provenance.
    is_private = bool(source_is_private) or bool(consent_receipt.get("source_is_private", False))
    if is_private and consent_receipt.get("private_provenance_consented") is not True:
        return False, "unconsented_private_repo_provenance"

    # 8. Scan payload for remaining Bucket-A leaks.
    if payload is not None:
        leaks = detect_bucket_a_leaks(payload)
        if leaks:
            return False, f"bucket_a_leak_detected:{','.join(leaks)}"

    return True, "ok"


def require_verbatim_smartscript_share_consent(
    consent_receipt: Mapping[str, Any] | None = None,
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
    payload: Any = None,
    source_is_private: bool = False,
    bypass_flags: Sequence[str] = (),
) -> None:
    """Enforce verbatim typed-in human consent, raising on any failure."""
    ok, reason = verify_verbatim_smartscript_share_consent(
        consent_receipt,
        source_repo_name=source_repo_name,
        target_repo=target_repo,
        pack_sha256=pack_sha256,
        payload=payload,
        source_is_private=source_is_private,
        bypass_flags=bypass_flags,
    )
    if not ok:
        raise SmartScriptShareConsentError(
            f"SmartScript sharing blocked by canonical consent gate (reason={reason})."
        )


def audit_consent_redaction_resilience(
    *,
    seed: int = 8184,
    output_path: Any = None,
) -> Any:
    """Run the deterministic adversarial consent & Bucket-A redaction fuzz audit."""
    from fractalpus.security.consent_redaction_fuzzer import (
        run_consent_redaction_fuzz_audit,
    )

    return run_consent_redaction_fuzz_audit(seed=seed, output_path=output_path)
