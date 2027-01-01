"""Air-gapped enterprise release mirror failover & offline SHA-384/SLSA verifier.

Pure Python 3.10+ stdlib only (zero third-party runtime dependencies).
Supports:
- Ordered failover across air-gapped local/offline release mirrors
- Real HTTP 429 / Retry-After cooldown & backpressure (numeric seconds or HTTP-date)
- Zero invented concurrency caps (governed strictly by backpressure and available mirrors)
- Constant-time offline SHA-384 artifact digest verification (fail-closed)
- Offline SLSA provenance predicate verification (in-toto statement + SLSA predicateType)
- Atomic UTF-8 (no BOM) failover receipt persistence via ``fractalpus.fs_atomic``
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")
SLSA_STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
SUPPORTED_SLSA_STATEMENT_TYPES: frozenset[str] = frozenset(
    {
        "https://in-toto.io/Statement/v0.1",
        SLSA_STATEMENT_TYPE,
    }
)
SUPPORTED_SLSA_PREDICATE_PREFIXES: tuple[str, ...] = (
    "https://slsa.dev/provenance/v0.2",
    "https://slsa.dev/provenance/v1",
)

__all__ = [
    "AirgapFailoverAttempt",
    "AirgapFailoverResult",
    "AirgapIntegrityError",
    "AirgapMirrorEndpoint",
    "AirgapMirrorResponse",
    "AirgapMirrorTransport",
    "OfflineReleaseBundle",
    "SLSAProvenanceRecord",
    "compute_sha384_hex",
    "parse_retry_after_seconds",
    "replay_verified_airgap_bundle",
    "resolve_airgap_release_mirror",
    "verify_offline_bundle",
    "verify_slsa_provenance",
    "write_airgap_failover_receipt",
]


class AirgapIntegrityError(RuntimeError):
    """Raised fail-closed on SHA-384 mismatch, invalid SLSA provenance, or exhausted mirrors."""


@dataclass(frozen=True)
class AirgapMirrorEndpoint:
    """Air-gapped release mirror descriptor."""

    name: str
    root_path: Path | None = None
    url: str = ""


@dataclass(frozen=True)
class AirgapMirrorResponse:
    """Response returned by an air-gapped mirror fetch."""

    status_code: int
    artifact_bytes: bytes | None = None
    provenance: Mapping[str, Any] | bytes | None = None
    headers: Mapping[str, str] | None = None
    error: str = ""


@dataclass(frozen=True)
class OfflineReleaseBundle:
    """Verified offline release artifact and provenance bundle."""

    artifact_name: str
    artifact_bytes: bytes
    sha384: str
    provenance: Mapping[str, Any]
    builder_id: str
    predicate_type: str


@dataclass(frozen=True)
class SLSAProvenanceRecord:
    """Validated SLSA provenance metadata."""

    statement_type: str
    predicate_type: str
    builder_id: str
    subject_name: str
    subject_sha384: str


@dataclass(frozen=True)
class AirgapFailoverAttempt:
    """Audit record for a single mirror fetch attempt."""

    mirror_name: str
    status_code: int
    retry_after_seconds: float | None = None
    error: str = ""
    sha384: str = ""


@dataclass(frozen=True)
class AirgapFailoverResult:
    """Result returned by :func:`resolve_airgap_release_mirror`."""

    mirror_used: str
    bundle: OfflineReleaseBundle
    provenance_record: SLSAProvenanceRecord
    attempts: tuple[AirgapFailoverAttempt, ...]
    cooldown_seconds_applied: dict[str, float]
    receipt_path: Path | None = None


AirgapMirrorTransport = Callable[
    [AirgapMirrorEndpoint, str, Mapping[str, str]], AirgapMirrorResponse
]


def compute_sha384_hex(data: bytes) -> str:
    """Return lowercase 96-hex SHA-384 digest of *data*."""
    return hashlib.sha384(data).hexdigest()


def _normalize_sha384(expected_sha384: str) -> str:
    if not isinstance(expected_sha384, str) or not expected_sha384.strip():
        raise AirgapIntegrityError("Missing expected SHA-384 digest; refusing unpinned release.")
    raw = expected_sha384.strip().lower()
    if raw.startswith("sha384:"):
        raw = raw.split(":", 1)[1].strip()
    if not SHA384_HEX_RE.fullmatch(raw):
        raise AirgapIntegrityError(
            f"Invalid expected SHA-384 digest {expected_sha384!r}; expected 96 lowercase hex chars."
        )
    return raw


def parse_retry_after_seconds(
    headers: Mapping[str, str] | None,
    *,
    now: datetime | None = None,
) -> float | None:
    """Parse HTTP ``Retry-After`` header (numeric seconds or HTTP-date)."""
    if not headers:
        return None
    raw_value: str | None = None
    for key, value in headers.items():
        if key.lower() == "retry-after":
            raw_value = str(value).strip()
            break
    if not raw_value:
        return None
    try:
        seconds = float(raw_value)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw_value)
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now if now is not None else datetime.now(timezone.utc)
        return max(0.0, (dt - ref).total_seconds())
    return max(0.0, seconds)


def _coerce_provenance(provenance: Mapping[str, Any] | bytes | None) -> Mapping[str, Any]:
    if provenance is None:
        raise AirgapIntegrityError("Missing SLSA provenance predicate; failing closed.")
    if isinstance(provenance, bytes):
        try:
            decoded = json.loads(provenance.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AirgapIntegrityError(f"Malformed SLSA provenance JSON: {exc}") from exc
        if not isinstance(decoded, Mapping):
            raise AirgapIntegrityError("SLSA provenance JSON must be an object.")
        return decoded
    if isinstance(provenance, Mapping):
        return provenance
    raise AirgapIntegrityError("Unsupported SLSA provenance payload type.")


def verify_slsa_provenance(
    provenance: Mapping[str, Any] | bytes | None,
    *,
    artifact_name: str,
    actual_sha384: str,
) -> SLSAProvenanceRecord:
    """Validate an in-toto SLSA provenance statement against *artifact_name* and *actual_sha384*."""
    doc = _coerce_provenance(provenance)
    statement_type = doc.get("_type")
    if not isinstance(statement_type, str) or statement_type not in SUPPORTED_SLSA_STATEMENT_TYPES:
        raise AirgapIntegrityError(
            f"Invalid or missing in-toto statement _type: {statement_type!r}."
        )
    predicate_type = doc.get("predicateType")
    if not isinstance(predicate_type, str) or not predicate_type.startswith(
        SUPPORTED_SLSA_PREDICATE_PREFIXES
    ):
        raise AirgapIntegrityError(
            f"Invalid or unsupported SLSA predicateType: {predicate_type!r}."
        )
    predicate = doc.get("predicate")
    if not isinstance(predicate, Mapping):
        raise AirgapIntegrityError("SLSA provenance predicate object is missing or invalid.")

    builder_id = ""
    run_details = predicate.get("runDetails")
    if isinstance(run_details, Mapping):
        builder = run_details.get("builder")
        if isinstance(builder, Mapping) and isinstance(builder.get("id"), str):
            builder_id = builder["id"].strip()
    if not builder_id:
        builder = predicate.get("builder")
        if isinstance(builder, Mapping) and isinstance(builder.get("id"), str):
            builder_id = builder["id"].strip()
    if not builder_id:
        raise AirgapIntegrityError("SLSA provenance predicate missing non-empty builder.id.")

    subjects = doc.get("subject")
    if not isinstance(subjects, list) or not subjects:
        raise AirgapIntegrityError("SLSA provenance missing subject entries.")

    matched_subject_name = ""
    for subj in subjects:
        if not isinstance(subj, Mapping):
            continue
        name = subj.get("name")
        digest_map = subj.get("digest")
        if not isinstance(name, str) or not isinstance(digest_map, Mapping):
            continue
        if name != artifact_name:
            continue
        subj_sha384 = digest_map.get("sha384")
        if not isinstance(subj_sha384, str):
            raise AirgapIntegrityError(
                f"SLSA provenance subject {artifact_name!r} missing sha384 digest."
            )
        norm_subj = _normalize_sha384(subj_sha384)
        if not hmac.compare_digest(norm_subj, actual_sha384):
            raise AirgapIntegrityError(
                f"SLSA provenance sha384 mismatch for {artifact_name!r}: "
                f"expected {norm_subj}, got {actual_sha384}."
            )
        matched_subject_name = name
        break

    if not matched_subject_name:
        raise AirgapIntegrityError(
            f"SLSA provenance does not contain matching subject for {artifact_name!r}."
        )

    return SLSAProvenanceRecord(
        statement_type=statement_type,
        predicate_type=predicate_type,
        builder_id=builder_id,
        subject_name=matched_subject_name,
        subject_sha384=actual_sha384,
    )


def verify_offline_bundle(
    *,
    artifact_name: str,
    artifact_bytes: bytes,
    expected_sha384: str,
    provenance: Mapping[str, Any] | bytes | None,
) -> tuple[OfflineReleaseBundle, SLSAProvenanceRecord]:
    """Verify artifact SHA-384 digest and SLSA provenance predicate offline (fail-closed)."""
    expected_hex = _normalize_sha384(expected_sha384)
    actual_hex = compute_sha384_hex(artifact_bytes)
    if not hmac.compare_digest(actual_hex, expected_hex):
        raise AirgapIntegrityError(
            f"SHA-384 digest mismatch for {artifact_name!r}: "
            f"expected {expected_hex}, got {actual_hex}."
        )
    prov_record = verify_slsa_provenance(
        provenance,
        artifact_name=artifact_name,
        actual_sha384=actual_hex,
    )
    prov_doc = _coerce_provenance(provenance)
    bundle = OfflineReleaseBundle(
        artifact_name=artifact_name,
        artifact_bytes=artifact_bytes,
        sha384=actual_hex,
        provenance=prov_doc,
        builder_id=prov_record.builder_id,
        predicate_type=prov_record.predicate_type,
    )
    return bundle, prov_record


def _default_file_transport(
    mirror: AirgapMirrorEndpoint,
    artifact_name: str,
    headers: Mapping[str, str],
) -> AirgapMirrorResponse:
    del headers
    if mirror.root_path is None:
        return AirgapMirrorResponse(status_code=503, error="missing_root_path")
    artifact_path = mirror.root_path / artifact_name
    prov_path = mirror.root_path / f"{artifact_name}.intoto.jsonl"
    if not prov_path.is_file():
        prov_path = mirror.root_path / f"{artifact_name}.slsa.json"
    if not artifact_path.is_file():
        return AirgapMirrorResponse(status_code=404, error="artifact_not_found")
    artifact_bytes = artifact_path.read_bytes()
    prov_bytes = prov_path.read_bytes() if prov_path.is_file() else None
    return AirgapMirrorResponse(
        status_code=200,
        artifact_bytes=artifact_bytes,
        provenance=prov_bytes,
    )


def write_airgap_failover_receipt(
    receipt_path: Path,
    *,
    artifact_name: str,
    result: AirgapFailoverResult,
) -> Path:
    """Persist an atomic UTF-8 (no BOM) JSON failover receipt."""
    payload = {
        "schema_version": "1.0",
        "artifact_name": artifact_name,
        "mirror_used": result.mirror_used,
        "sha384": result.bundle.sha384,
        "predicate_type": result.provenance_record.predicate_type,
        "builder_id": result.provenance_record.builder_id,
        "cooldown_seconds_applied": dict(result.cooldown_seconds_applied),
        "attempts": [
            {
                "mirror_name": att.mirror_name,
                "status_code": att.status_code,
                "retry_after_seconds": att.retry_after_seconds,
                "error": att.error,
                "sha384": att.sha384,
            }
            for att in result.attempts
        ],
        "verified_utc": datetime.now(timezone.utc).isoformat(),
    }
    atomic_write_json(receipt_path, payload)
    return receipt_path


def resolve_airgap_release_mirror(
    artifact_name: str,
    mirrors: Sequence[AirgapMirrorEndpoint],
    *,
    expected_sha384: str,
    transport: AirgapMirrorTransport | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    receipt_path: Path | None = None,
) -> AirgapFailoverResult:
    """Resolve an air-gapped release artifact across mirrors with 429 cooldown and SHA-384/SLSA verification.

    Fail-closed: raises :class:`AirgapIntegrityError` on any digest mismatch,
    1-byte tampering, missing/invalid SLSA provenance, or exhausted mirrors.
    """
    if not mirrors:
        raise AirgapIntegrityError(
            f"No air-gapped mirrors configured to resolve {artifact_name!r}."
        )
    expected_hex = _normalize_sha384(expected_sha384)
    fetcher = transport if transport is not None else _default_file_transport
    sleeper = sleep_fn if sleep_fn is not None else time.sleep

    attempts: list[AirgapFailoverAttempt] = []
    cooldowns: dict[str, float] = {}

    for mirror in mirrors:
        resp = fetcher(mirror, artifact_name, {})
        if resp.status_code == 429:
            retry_after = parse_retry_after_seconds(resp.headers)
            attempts.append(
                AirgapFailoverAttempt(
                    mirror_name=mirror.name,
                    status_code=429,
                    retry_after_seconds=retry_after,
                    error=resp.error or "rate_limited",
                )
            )
            if retry_after is not None and retry_after > 0:
                cooldowns[mirror.name] = retry_after
                sleeper(retry_after)
            continue

        if 500 <= resp.status_code < 600:
            attempts.append(
                AirgapFailoverAttempt(
                    mirror_name=mirror.name,
                    status_code=resp.status_code,
                    error=resp.error or f"http_{resp.status_code}",
                )
            )
            continue

        if not (200 <= resp.status_code < 300) or resp.artifact_bytes is None:
            attempts.append(
                AirgapFailoverAttempt(
                    mirror_name=mirror.name,
                    status_code=resp.status_code,
                    error=resp.error or f"http_{resp.status_code}",
                )
            )
            continue

        bundle, prov_record = verify_offline_bundle(
            artifact_name=artifact_name,
            artifact_bytes=resp.artifact_bytes,
            expected_sha384=expected_hex,
            provenance=resp.provenance,
        )
        attempts.append(
            AirgapFailoverAttempt(
                mirror_name=mirror.name,
                status_code=resp.status_code,
                sha384=bundle.sha384,
            )
        )
        result = AirgapFailoverResult(
            mirror_used=mirror.name,
            bundle=bundle,
            provenance_record=prov_record,
            attempts=tuple(attempts),
            cooldown_seconds_applied=cooldowns,
            receipt_path=receipt_path,
        )
        if receipt_path is not None:
            write_airgap_failover_receipt(receipt_path, artifact_name=artifact_name, result=result)
        return result

    raise AirgapIntegrityError(
        f"Exhausted all {len(mirrors)} air-gapped mirror(s) without a verified "
        f"SHA-384/SLSA bundle for {artifact_name!r}."
    )


def replay_verified_airgap_bundle(
    bundle_dir: Path | str,
    dest_dir: Path | str,
    *,
    receipt_path: Path | str | None = None,
    manifest_name: str = "manifest.json",
) -> Any:
    """Delegate to :func:`fractalpus.enterprise_cells.airgap_bundle_replayer.replay_airgap_release_bundle`."""
    from fractalpus.enterprise_cells.airgap_bundle_replayer import (
        replay_airgap_release_bundle,
    )

    return replay_airgap_release_bundle(
        bundle_dir,
        dest_dir,
        receipt_path=receipt_path,
        manifest_name=manifest_name,
    )
