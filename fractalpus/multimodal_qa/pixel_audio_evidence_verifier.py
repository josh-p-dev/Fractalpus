"""Pure-stdlib SHA-384 evidence receipt verifier for pixel & audio deliverables.

Implements IE-1 (#9447, Epic #9446): fails closed on empty/malformed receipts,
missing or mismatched SHA-384 digests, byte-size mismatches, unverified receipts,
and Canon Law 1 hollow-bypass flags while scrubbing machine-local paths.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .types import assert_privacy_safe_path, scrub_local_path, scrub_value

EvidenceStatus = Literal["PASS", "FAIL"]
MediaKind = Literal["pixel", "audio", "pair", "unknown"]
EVIDENCE_SCHEMA_VERSION = "1.0"

_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")

_HOLLOW_BYPASS_BOOL_KEYS: tuple[str, ...] = (
    "synthetic_bypass",
    "hollow_cli_bypass",
    "skip_pixel_check",
    "skip_audio_check",
    "cdp_evaluate",
    "wm_settext",
    "bpy_background",
    "reaper_renderproject",
    "fluidsynth_cli",
)

_HOLLOW_BYPASS_TOKENS: tuple[str, ...] = (
    "synthetic_bypass",
    "hollow_cli_bypass",
    "skip_pixel_check",
    "skip_audio_check",
    "cdp_evaluate",
    "wm_settext",
    "bpy_background",
    "reaper_renderproject",
    "fluidsynth_cli",
    "hollow_bypass",
)

_VALID_MEDIA_KINDS: frozenset[str] = frozenset({"pixel", "audio", "pair", "unknown"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_sha384_hex(data: bytes) -> str:
    """Compute lowercase hexadecimal SHA-384 digest for raw bytes."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("data must be bytes or bytearray")
    return hashlib.sha384(bytes(data)).hexdigest()


def compute_file_sha384_hex(path: str | Path) -> str:
    """Compute lowercase hexadecimal SHA-384 digest for a file on disk."""
    assert_privacy_safe_path(path)
    file_path = Path(path)
    h = hashlib.sha384()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65_536), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_hollow_bypass_reasons(receipt: dict[str, Any]) -> list[str]:
    """Detect Canon Law 1 hollow-bypass flags or provenance tokens."""
    reasons: list[str] = []

    for key in _HOLLOW_BYPASS_BOOL_KEYS:
        val = receipt.get(key)
        if val is True or (isinstance(val, str) and val.strip().lower() in {"1", "true", "yes", "on"}):
            reasons.append(f"canon_law1_hollow_bypass:{key}")

    bypass_flags = receipt.get("bypass_flags")
    if isinstance(bypass_flags, (list, tuple, set)):
        for item in bypass_flags:
            if item:
                token = str(item).strip().lower()
                reasons.append(f"canon_law1_hollow_bypass:{token}")
    elif isinstance(bypass_flags, dict):
        for k, v in bypass_flags.items():
            if v:
                reasons.append(f"canon_law1_hollow_bypass:{str(k).strip().lower()}")
    elif isinstance(bypass_flags, str) and bypass_flags.strip():
        reasons.append(f"canon_law1_hollow_bypass:{bypass_flags.strip().lower()}")

    provenance = str(receipt.get("provenance") or "").strip().lower()
    if provenance:
        for token in _HOLLOW_BYPASS_TOKENS:
            if token in provenance:
                reasons.append(f"canon_law1_hollow_bypass:provenance:{token}")

    return list(dict.fromkeys(reasons))


def _normalize_media_kind(value: Any) -> MediaKind:
    kind = str(value or "unknown").strip().lower()
    if kind in _VALID_MEDIA_KINDS:
        return kind  # type: ignore[return-value]
    return "unknown"


@dataclass(frozen=True)
class EvidenceReceiptVerification:
    """Structured SHA-384 verification verdict for a media evidence receipt."""

    status: EvidenceStatus
    ok: bool
    media_kind: MediaKind
    asset_ref: str
    byte_size: int
    expected_sha384: str | None
    actual_sha384: str | None
    verified_at_utc: str
    provenance: str
    failure_reasons: tuple[str, ...]
    summary: str
    schema_version: str = EVIDENCE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "schema_version": self.schema_version,
                "status": self.status,
                "ok": self.ok,
                "media_kind": self.media_kind,
                "asset_ref": self.asset_ref,
                "byte_size": self.byte_size,
                "expected_sha384": self.expected_sha384,
                "actual_sha384": self.actual_sha384,
                "verified_at_utc": self.verified_at_utc,
                "provenance": self.provenance,
                "failure_reasons": list(self.failure_reasons),
                "summary": self.summary,
            }
        )


def build_evidence_receipt(
    *,
    media_kind: str,
    asset_ref: str,
    data: bytes,
    provenance: str,
    ok: bool,
    status: str,
    verified_at_utc: str | None = None,
) -> dict[str, Any]:
    """Build a privacy-scrubbed media evidence receipt with SHA-384 digest."""
    raw = bytes(data)
    digest = compute_sha384_hex(raw)
    timestamp = verified_at_utc if verified_at_utc is not None else _utc_now_iso()
    return scrub_value(
        {
            "schema_version": EVIDENCE_SCHEMA_VERSION,
            "media_kind": _normalize_media_kind(media_kind),
            "asset_ref": scrub_local_path(asset_ref),
            "byte_size": len(raw),
            "sha384": digest,
            "evidence_sha384": digest,
            "provenance": str(provenance),
            "ok": bool(ok),
            "status": str(status),
            "verified_at_utc": timestamp,
        }
    )


def verify_media_evidence_receipt(
    receipt: dict[str, Any],
    *,
    expected_bytes: bytes | None = None,
    file_path: str | Path | None = None,
    require_sha384: bool = True,
    require_verified_ok: bool = True,
) -> EvidenceReceiptVerification:
    """Verify a pixel/audio/pair evidence receipt against SHA-384 and Canon Law 1."""
    now_utc = _utc_now_iso()
    if not isinstance(receipt, dict):
        return EvidenceReceiptVerification(
            status="FAIL",
            ok=False,
            media_kind="unknown",
            asset_ref="",
            byte_size=0,
            expected_sha384=None,
            actual_sha384=None,
            verified_at_utc=now_utc,
            provenance="",
            failure_reasons=("invalid_evidence_receipt_type",),
            summary="FAIL: evidence receipt must be a dict.",
        )

    if not receipt:
        return EvidenceReceiptVerification(
            status="FAIL",
            ok=False,
            media_kind="unknown",
            asset_ref="",
            byte_size=0,
            expected_sha384=None,
            actual_sha384=None,
            verified_at_utc=now_utc,
            provenance="",
            failure_reasons=("empty_evidence_receipt",),
            summary="FAIL: evidence receipt is empty.",
        )

    media_kind = _normalize_media_kind(receipt.get("media_kind"))
    raw_asset_ref = receipt.get("asset_ref")
    if not raw_asset_ref and file_path is not None:
        raw_asset_ref = str(file_path)
    asset_ref = scrub_local_path(str(raw_asset_ref or ""))
    provenance = scrub_local_path(str(receipt.get("provenance") or ""))

    reasons: list[str] = []

    # Canon Law 1 hollow-bypass checks.
    reasons.extend(_detect_hollow_bypass_reasons(receipt))

    # Receipt verification state check.
    if require_verified_ok and (
        receipt.get("ok") is not True or str(receipt.get("status") or "").upper() != "PASS"
    ):
        reasons.append("receipt_not_verified")

    # Expected SHA-384 extraction and format validation.
    raw_expected = receipt.get("sha384")
    if raw_expected is None:
        raw_expected = receipt.get("evidence_sha384")

    expected_sha384: str | None = None
    if raw_expected is None or (isinstance(raw_expected, str) and not raw_expected.strip()):
        if require_sha384:
            reasons.append("missing_sha384_digest")
    elif not isinstance(raw_expected, str):
        reasons.append("invalid_sha384_format")
    else:
        candidate = raw_expected.strip().lower()
        if not _SHA384_HEX_RE.match(candidate):
            reasons.append("invalid_sha384_format")
        else:
            expected_sha384 = candidate

    # Compute actual SHA-384 and byte size from expected_bytes or file_path.
    actual_sha384: str | None = None
    actual_size = 0
    if expected_bytes is not None:
        raw = bytes(expected_bytes)
        actual_size = len(raw)
        if actual_size == 0:
            reasons.append("empty_evidence_payload")
        else:
            actual_sha384 = compute_sha384_hex(raw)
    elif file_path is not None:
        assert_privacy_safe_path(file_path)
        target = Path(file_path)
        if not target.is_file():
            reasons.append("evidence_file_not_found")
        else:
            actual_size = int(target.stat().st_size)
            if actual_size == 0:
                reasons.append("empty_evidence_payload")
            else:
                actual_sha384 = compute_file_sha384_hex(target)

    # Compare SHA-384 digests with constant-time compare.
    if (
        expected_sha384 is not None
        and actual_sha384 is not None
        and not hmac.compare_digest(expected_sha384, actual_sha384)
    ):
        reasons.append("sha384_digest_mismatch")

    # Compare byte_size when present in receipt and payload was inspected.
    receipt_byte_size = receipt.get("byte_size")
    if (
        isinstance(receipt_byte_size, int)
        and not isinstance(receipt_byte_size, bool)
        and (expected_bytes is not None or (file_path is not None and Path(file_path).is_file()))
        and receipt_byte_size != actual_size
    ):
        reasons.append("byte_size_mismatch")

    reported_size = (
        actual_size
        if (expected_bytes is not None or file_path is not None)
        else (receipt_byte_size if isinstance(receipt_byte_size, int) and not isinstance(receipt_byte_size, bool) else 0)
    )

    safe_reasons = tuple(dict.fromkeys(scrub_local_path(r) for r in reasons))
    ok = len(safe_reasons) == 0
    status: EvidenceStatus = "PASS" if ok else "FAIL"
    summary = (
        f"PASS: evidence receipt verified ({media_kind}, {asset_ref or '<unspecified>'}, sha384 ok)."
        if ok
        else f"FAIL: evidence receipt rejected ({', '.join(safe_reasons)})."
    )
    return EvidenceReceiptVerification(
        status=status,
        ok=ok,
        media_kind=media_kind,
        asset_ref=asset_ref,
        byte_size=reported_size,
        expected_sha384=expected_sha384,
        actual_sha384=actual_sha384,
        verified_at_utc=now_utc,
        provenance=provenance,
        failure_reasons=safe_reasons,
        summary=scrub_local_path(summary),
    )


__all__ = [
    "EVIDENCE_SCHEMA_VERSION",
    "EvidenceReceiptVerification",
    "EvidenceStatus",
    "MediaKind",
    "build_evidence_receipt",
    "compute_file_sha384_hex",
    "compute_sha384_hex",
    "verify_media_evidence_receipt",
]
