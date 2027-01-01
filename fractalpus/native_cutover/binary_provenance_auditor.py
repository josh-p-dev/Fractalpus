"""Automated native binary build-provenance and SHA-384 manifest auditor.

Pure Python 3.10+/3.11+ stdlib + ``fractalpus.security.pqc_crypto``.
Zero hardcoded usernames, machine-local paths, or invented concurrency caps.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import platform
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fractalpus.security.pqc_crypto import verify_envelope

_SHA384_CHUNK_SIZE = 65536
_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_TARGET_TRIPLE_RE = re.compile(r"^[a-z0-9_]+-[a-z0-9_]+-[a-z0-9_]+(?:-[a-z0-9_]+)?$")
_SUPPORTED_MANIFEST_VERSIONS = frozenset({"1", "1.0", "2", "2.0"})
_SIGNATURE_FIELDS = frozenset({"signature_envelope", "signature"})
_REQUIRED_TEXT_FIELDS = ("sha384", "target_triple", "commit_sha", "builder_id")
_OPTIONAL_TEXT_FIELDS = ("binary_name", "artifact_name")
_OPTIONAL_TIMESTAMP_FIELDS = ("built_utc", "created_utc")


@dataclass(frozen=True)
class BinaryProvenanceAuditResult:
    """Immutable outcome record for a native binary provenance audit."""

    ok: bool
    error_code: str | None
    sha384: str
    target_triple: str
    commit_sha: str
    builder_id: str
    checks: dict[str, bool]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this audit result to a plain JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "sha384": self.sha384,
            "target_triple": self.target_triple,
            "commit_sha": self.commit_sha,
            "builder_id": self.builder_id,
            "checks": dict(self.checks),
            "detail": self.detail,
        }


def compute_file_sha384(path: str | os.PathLike[str]) -> str:
    """Compute the lowercase hexadecimal SHA-384 digest of a file via streaming reads."""
    digest = hashlib.sha384()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(_SHA384_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def normalize_target_triple(raw: str) -> str:
    """Normalize a target triple string for deterministic comparison."""
    return raw.strip().lower()


def current_target_triple() -> str:
    """Return a normalized OS/architecture target triple for the current host."""
    raw_arch = platform.machine().strip().lower()
    if raw_arch in {"amd64", "x86_64", "x64"}:
        arch = "x86_64"
    elif raw_arch in {"arm64", "aarch64"}:
        arch = "aarch64"
    elif raw_arch in {"i386", "i686", "x86"}:
        arch = "i686"
    else:
        arch = raw_arch or "unknown"

    sys_plat = sys.platform.lower()
    if sys_plat == "win32":
        return f"{arch}-pc-windows-msvc"
    if sys_plat == "darwin":
        return f"{arch}-apple-darwin"
    if sys_plat.startswith("linux"):
        return f"{arch}-unknown-linux-gnu"
    os_name = platform.system().strip().lower() or sys_plat or "unknown"
    return f"{arch}-unknown-{os_name}"


def build_provenance_signing_payload(manifest: Mapping[str, Any]) -> bytes:
    """Build deterministic canonical UTF-8 JSON bytes for PQC signing/verification.

    Excludes ``signature_envelope`` and ``signature`` while normalizing core
    provenance fields so that tampering with any signed field invalidates the
    envelope.
    """
    canonical: dict[str, Any] = {}
    for key, value in manifest.items():
        if key in _SIGNATURE_FIELDS:
            continue
        if isinstance(value, str) and key in {"sha384", "target_triple", "commit_sha"}:
            canonical[key] = value.strip().lower()
        elif isinstance(value, str) and key == "builder_id":
            canonical[key] = value.strip()
        else:
            canonical[key] = value
    return json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _parse_manifest(
    manifest: Mapping[str, Any] | str | os.PathLike[str],
) -> tuple[dict[str, Any] | None, str | None, str]:
    """Load and type-check a manifest mapping or JSON file path."""
    if isinstance(manifest, Mapping):
        return dict(manifest), None, ""
    if not isinstance(manifest, (str, os.PathLike)):
        return None, "MANIFEST_INVALID", "manifest must be a mapping or JSON file path"
    try:
        raw_text = Path(manifest).read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return (
            None,
            "MANIFEST_INVALID",
            f"failed to load provenance manifest: {type(exc).__name__}: {exc}",
        )
    if not isinstance(parsed, dict):
        return None, "MANIFEST_INVALID", "provenance manifest JSON root must be an object"
    return parsed, None, ""


def _is_valid_utc_timestamp(raw: Any) -> bool:
    """Return True if ``raw`` is a valid ISO-8601 UTC timestamp string."""
    if not isinstance(raw, str) or not raw.strip():
        return False
    candidate = raw.strip()
    if candidate.endswith("Z"):
        candidate = f"{candidate[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return False
    if dt.tzinfo is None:
        return False
    return dt.utcoffset() == timedelta(0)


def _validate_manifest_structure(parsed: Mapping[str, Any]) -> str | None:
    """Return an error detail string when structural validation fails, else None."""
    for field_name in _REQUIRED_TEXT_FIELDS:
        val = parsed.get(field_name)
        if not isinstance(val, str) or not val.strip():
            return f"missing or invalid required field: {field_name}"

    for field_name in _OPTIONAL_TEXT_FIELDS:
        if field_name in parsed and parsed[field_name] is not None:
            val = parsed[field_name]
            if not isinstance(val, str) or not val.strip():
                return f"optional field {field_name} must be a non-empty string"

    if "manifest_version" in parsed and parsed["manifest_version"] is not None:
        ver = str(parsed["manifest_version"]).strip()
        if ver not in _SUPPORTED_MANIFEST_VERSIONS:
            return f"unsupported manifest_version: {parsed['manifest_version']!r}"

    for ts_field in _OPTIONAL_TIMESTAMP_FIELDS:
        if ts_field in parsed and parsed[ts_field] is not None and not _is_valid_utc_timestamp(
            parsed[ts_field]
        ):
            return f"invalid ISO-8601 UTC timestamp in field: {ts_field}"

    return None


def _fail(
    error_code: str,
    detail: str,
    checks: dict[str, bool],
    *,
    sha384: str = "",
    target_triple: str = "",
    commit_sha: str = "",
    builder_id: str = "",
) -> BinaryProvenanceAuditResult:
    """Construct a fail-closed :class:`BinaryProvenanceAuditResult`."""
    return BinaryProvenanceAuditResult(
        ok=False,
        error_code=error_code,
        sha384=sha384,
        target_triple=target_triple,
        commit_sha=commit_sha,
        builder_id=builder_id,
        checks=checks,
        detail=detail,
    )


def audit_binary_provenance(
    binary_path: str | os.PathLike[str],
    manifest: Mapping[str, Any] | str | os.PathLike[str],
    public_key: bytes | None = None,
    expected_target_triple: str | None = None,
    expected_sha384: str | None = None,
    allowed_builders: Iterable[str] | None = None,
    pqc_strict: bool = True,
    require_signature: bool = True,
) -> BinaryProvenanceAuditResult:
    """Audit a native binary against its build-provenance and SHA-384 manifest.

    Fails closed on any malformed manifest, SHA-384 mismatch, target triple
    mismatch, invalid commit SHA, disallowed builder identity, missing/invalid
    public key, or failed/deprecated PQC signature envelope verification.
    """
    checks: dict[str, bool] = {
        "manifest_valid": False,
        "sha384_format_valid": False,
        "binary_sha384_match": False,
        "target_triple_match": False,
        "commit_sha_valid": False,
        "builder_id_valid": False,
        "signature_valid": False,
    }

    parsed, parse_err, parse_detail = _parse_manifest(manifest)
    if parsed is None:
        return _fail(parse_err or "MANIFEST_INVALID", parse_detail, checks)

    struct_detail = _validate_manifest_structure(parsed)
    if struct_detail is not None:
        return _fail("MANIFEST_INVALID", struct_detail, checks)
    checks["manifest_valid"] = True

    manifest_sha384 = str(parsed["sha384"]).strip().lower()
    target_triple = normalize_target_triple(str(parsed["target_triple"]))
    commit_sha = str(parsed["commit_sha"]).strip().lower()
    builder_id = str(parsed["builder_id"]).strip()

    if not _SHA384_HEX_RE.fullmatch(manifest_sha384):
        return _fail(
            "INVALID_MANIFEST_SHA384",
            "manifest sha384 must be a 96-character hexadecimal digest",
            checks,
            sha384=manifest_sha384,
            target_triple=target_triple,
            commit_sha=commit_sha,
            builder_id=builder_id,
        )

    norm_expected_sha384: str | None = None
    if expected_sha384 is not None:
        if not isinstance(expected_sha384, str) or not expected_sha384.strip():
            return _fail(
                "INVALID_EXPECTED_SHA384",
                "expected_sha384 must be a 96-character hexadecimal digest",
                checks,
                target_triple=target_triple,
                commit_sha=commit_sha,
                builder_id=builder_id,
            )
        norm_expected_sha384 = expected_sha384.strip().lower()
        if not _SHA384_HEX_RE.fullmatch(norm_expected_sha384):
            return _fail(
                "INVALID_EXPECTED_SHA384",
                "expected_sha384 must be a 96-character hexadecimal digest",
                checks,
                target_triple=target_triple,
                commit_sha=commit_sha,
                builder_id=builder_id,
            )
    checks["sha384_format_valid"] = True

    try:
        actual_sha384 = compute_file_sha384(binary_path)
    except OSError as exc:
        return _fail(
            "BINARY_UNREADABLE",
            f"failed to read binary for provenance audit: {type(exc).__name__}: {exc}",
            checks,
            target_triple=target_triple,
            commit_sha=commit_sha,
            builder_id=builder_id,
        )

    if not hmac.compare_digest(actual_sha384, manifest_sha384):
        return _fail(
            "SHA384_MISMATCH",
            "binary SHA-384 digest does not match manifest sha384",
            checks,
            sha384=actual_sha384,
            target_triple=target_triple,
            commit_sha=commit_sha,
            builder_id=builder_id,
        )
    if norm_expected_sha384 is not None and not hmac.compare_digest(
        actual_sha384, norm_expected_sha384
    ):
        return _fail(
            "SHA384_MISMATCH",
            "binary SHA-384 digest does not match expected_sha384",
            checks,
            sha384=actual_sha384,
            target_triple=target_triple,
            commit_sha=commit_sha,
            builder_id=builder_id,
        )
    checks["binary_sha384_match"] = True

    if not _TARGET_TRIPLE_RE.fullmatch(target_triple):
        return _fail(
            "INVALID_TARGET_TRIPLE",
            f"malformed target_triple: {target_triple!r}",
            checks,
            sha384=actual_sha384,
            target_triple=target_triple,
            commit_sha=commit_sha,
            builder_id=builder_id,
        )

    if expected_target_triple is not None:
        norm_expected_triple = normalize_target_triple(expected_target_triple)
        if not norm_expected_triple or not hmac.compare_digest(
            target_triple, norm_expected_triple
        ):
            return _fail(
                "TARGET_TRIPLE_MISMATCH",
                (
                    f"manifest target_triple {target_triple!r} does not match "
                    f"expected_target_triple {norm_expected_triple!r}"
                ),
                checks,
                sha384=actual_sha384,
                target_triple=target_triple,
                commit_sha=commit_sha,
                builder_id=builder_id,
            )
    checks["target_triple_match"] = True

    if not _COMMIT_SHA_RE.fullmatch(commit_sha):
        return _fail(
            "INVALID_COMMIT_SHA",
            "commit_sha must be a 40-char SHA-1 or 64-char SHA-256 hex digest",
            checks,
            sha384=actual_sha384,
            target_triple=target_triple,
            commit_sha=commit_sha,
            builder_id=builder_id,
        )
    checks["commit_sha_valid"] = True

    if allowed_builders is not None:
        allowed_set = {
            b.strip() for b in allowed_builders if isinstance(b, str) and b.strip()
        }
        if builder_id not in allowed_set:
            return _fail(
                "BUILDER_NOT_ALLOWED",
                f"builder_id {builder_id!r} is not in allowed_builders",
                checks,
                sha384=actual_sha384,
                target_triple=target_triple,
                commit_sha=commit_sha,
                builder_id=builder_id,
            )
    checks["builder_id_valid"] = True

    envelope = parsed.get("signature_envelope")
    if envelope is None:
        if require_signature:
            return _fail(
                "MISSING_SIGNATURE",
                "manifest is missing required signature_envelope",
                checks,
                sha384=actual_sha384,
                target_triple=target_triple,
                commit_sha=commit_sha,
                builder_id=builder_id,
            )
        checks["signature_valid"] = True
    else:
        if not isinstance(public_key, (bytes, bytearray)) or len(public_key) == 0:
            return _fail(
                "MISSING_PUBLIC_KEY",
                "public_key is required to verify signature_envelope",
                checks,
                sha384=actual_sha384,
                target_triple=target_triple,
                commit_sha=commit_sha,
                builder_id=builder_id,
            )
        canonical_payload = build_provenance_signing_payload(parsed)
        vr = verify_envelope(
            envelope,
            bytes(public_key),
            payload=canonical_payload,
            pqc_strict=pqc_strict,
        )
        if not vr.ok:
            return _fail(
                vr.error_code or "SIGNATURE_INVALID",
                vr.detail or "PQC signature envelope verification failed",
                checks,
                sha384=actual_sha384,
                target_triple=target_triple,
                commit_sha=commit_sha,
                builder_id=builder_id,
            )
        checks["signature_valid"] = True

    return BinaryProvenanceAuditResult(
        ok=True,
        error_code=None,
        sha384=actual_sha384,
        target_triple=target_triple,
        commit_sha=commit_sha,
        builder_id=builder_id,
        checks=checks,
        detail="provenance audit passed",
    )
