"""Fail-closed SHA-256 and OSS-Shield verifier for Fractalpus Depot packs.

Pure Python 3.10+ stdlib only (no external dependencies).
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "DepotVerificationError",
    "VerificationResult",
    "compute_sha256",
    "verify_pack",
    "verify_pack_or_raise",
]


@dataclass(frozen=True)
class VerificationResult:
    """Result of verifying a Depot pack payload."""

    ok: bool
    verdict: str
    reason: str
    sha256: str
    expected_sha256: str | None
    findings: list[dict[str, Any]]
    pack_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verdict": self.verdict,
            "reason": self.reason,
            "sha256": self.sha256,
            "expected_sha256": self.expected_sha256,
            "findings": list(self.findings),
            "pack_id": self.pack_id,
        }


class DepotVerificationError(Exception):
    """Raised when a Depot pack fails fail-closed verification."""

    def __init__(self, message: str, result: VerificationResult) -> None:
        super().__init__(message)
        self.result = result


def _normalize_sha256(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith("sha256:"):
        cleaned = cleaned[7:]
    return cleaned.strip().lower() or None


def _normalize_payload(payload: bytes | str | Path | Mapping[str, Any]) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, Path):
        return payload.read_bytes()
    if isinstance(payload, Mapping):
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    if isinstance(payload, str):
        return payload.encode("utf-8")
    raise TypeError(f"Unsupported payload type for depot verification: {type(payload).__name__}")


def compute_sha256(content: bytes | str | Path) -> str:
    """Compute the 64-char lowercase hexadecimal SHA-256 digest of *content*."""
    if isinstance(content, Path):
        raw = content.read_bytes()
    elif isinstance(content, str):
        raw = content.encode("utf-8")
    elif isinstance(content, bytes):
        raw = content
    else:
        raise TypeError(f"Unsupported content type for SHA-256: {type(content).__name__}")
    return hashlib.sha256(raw).hexdigest()


def verify_pack(
    payload: bytes | str | Path | Mapping[str, Any],
    expected_sha256: str | None = None,
    *,
    require_hash: bool = True,
    pack_id: str = "",
) -> VerificationResult:
    """Verify a Depot pack payload with fail-closed SHA-256 and OSS-Shield checks."""
    raw = _normalize_payload(payload)
    actual_sha256 = hashlib.sha256(raw).hexdigest()
    norm_expected = _normalize_sha256(expected_sha256)

    # 1. Fail-closed SHA-256 verification.
    if norm_expected is None:
        if require_hash:
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="missing_sha256",
                sha256=actual_sha256,
                expected_sha256=None,
                findings=[],
                pack_id=pack_id,
            )
    elif not hmac.compare_digest(actual_sha256, norm_expected):
        return VerificationResult(
            ok=False,
            verdict="BLOCK",
            reason="sha256_mismatch",
            sha256=actual_sha256,
            expected_sha256=norm_expected,
            findings=[],
            pack_id=pack_id,
        )

    # 2. Fail-closed OSS-Shield verification.
    try:
        from fractalpus.oss_shield import (
            VERDICT_BLOCK,
            evaluate_verdict,
            scan_metadata,
            scan_text,
        )

        text = raw.decode("utf-8", errors="replace")
        source_label = pack_id or "depot_pack"
        findings = list(scan_text(text, source=source_label))
        sensitive_paths: list[str] = []

        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, Mapping):
            meta_findings, meta_sensitive = scan_metadata(parsed)
            findings.extend(meta_findings)
            sensitive_paths.extend(meta_sensitive)

        dedup_findings = list(dict.fromkeys(findings))
        verdict = evaluate_verdict(dedup_findings, sensitive_paths)
        finding_dicts = [f.to_dict() for f in verdict.findings]

        if verdict.verdict == VERDICT_BLOCK or any(f.severity == "BLOCK" for f in verdict.findings):
            return VerificationResult(
                ok=False,
                verdict="BLOCK",
                reason="oss_shield_blocked",
                sha256=actual_sha256,
                expected_sha256=norm_expected,
                findings=finding_dicts,
                pack_id=pack_id,
            )

        return VerificationResult(
            ok=True,
            verdict=verdict.verdict,
            reason="ok",
            sha256=actual_sha256,
            expected_sha256=norm_expected,
            findings=finding_dicts,
            pack_id=pack_id,
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on any OSS-Shield failure
        return VerificationResult(
            ok=False,
            verdict="BLOCK",
            reason="oss_shield_error",
            sha256=actual_sha256,
            expected_sha256=norm_expected,
            findings=[
                {
                    "category": "oss_shield",
                    "rule_id": "OSS-ERR",
                    "severity": "BLOCK",
                    "source": pack_id or "depot_pack",
                    "line": None,
                    "excerpt": "",
                    "message": f"OSS-Shield verification error: {exc}",
                }
            ],
            pack_id=pack_id,
        )


def verify_pack_or_raise(
    payload: bytes | str | Path | Mapping[str, Any],
    expected_sha256: str | None = None,
    *,
    require_hash: bool = True,
    pack_id: str = "",
) -> VerificationResult:
    """Verify a Depot pack payload and raise :class:`DepotVerificationError` on failure."""
    result = verify_pack(
        payload,
        expected_sha256=expected_sha256,
        require_hash=require_hash,
        pack_id=pack_id,
    )
    if not result.ok:
        target = pack_id or "<unnamed>"
        raise DepotVerificationError(
            f"Depot pack verification failed for {target}: {result.reason}",
            result,
        )
    return result
