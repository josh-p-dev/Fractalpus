"""CNSA 2.0 PQC-Signed SLH-DSA + SHA-384 SLO Telemetry Bundle Exporter.

Pure Python 3.11+ stdlib ONLY.

Exports tamper-evident SLO telemetry bundles covering hook, SQLite WAL, and
autopilot latency histograms with automatic Bucket-A redaction, canonical
JSON serialization, SHA-384 integrity digests, and NIST FIPS 205 SLH-DSA
signature envelopes via :mod:`fractalpus.security.pqc_crypto`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Final

from fractalpus.security.pqc_crypto import (
    DEFAULT_PQC_ALG,
    ERR_SIGNATURE_INVALID,
    KeyPair,
    SignatureEnvelopeV2,
    generate_keypair,
    sign_envelope,
    verify_envelope,
)

SLO_BUNDLE_SCHEMA_VERSION: Final[str] = "1.0"
DIGEST_ALG_SHA384: Final[str] = "SHA-384"

_REDACTED_PATH: Final[str] = "[REDACTED_PATH]"
_REDACTED_SECRET: Final[str] = "[REDACTED_SECRET]"

_WINDOWS_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'`,;)]*"
)
_POSIX_HOME_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_])/(?:Users|home)/[^\s\"'`,;)]*"
)
_BEARER_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"
)
_SK_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")
_KV_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(api_key|token|password|secret)\s*([=:])\s*([^\s\"'`,;)]+)"
)


def _percentile_linear(sorted_values: list[float], percentile: float) -> float:
    """Compute a percentile in ``[0, 100]`` using linear interpolation."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (percentile / 100.0) * (len(sorted_values) - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return sorted_values[lower]
    fraction = rank - lower
    return sorted_values[lower] + fraction * (sorted_values[upper] - sorted_values[lower])


@dataclass(frozen=True, slots=True)
class LatencyHistogram:
    """Summary latency histogram for an SLO telemetry series."""

    count: int
    min_ms: float
    max_ms: float
    mean_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float

    def to_dict(self) -> dict[str, int | float]:
        return asdict(self)


def compute_latency_histogram(samples_ms: Iterable[float]) -> LatencyHistogram:
    """Compute a pure-stdlib latency histogram from millisecond samples."""
    values = sorted(float(sample) for sample in samples_ms)
    if not values:
        return LatencyHistogram(
            count=0,
            min_ms=0.0,
            max_ms=0.0,
            mean_ms=0.0,
            p50_ms=0.0,
            p95_ms=0.0,
            p99_ms=0.0,
        )
    count = len(values)
    total = sum(values)
    return LatencyHistogram(
        count=count,
        min_ms=values[0],
        max_ms=values[-1],
        mean_ms=total / count,
        p50_ms=_percentile_linear(values, 50.0),
        p95_ms=_percentile_linear(values, 95.0),
        p99_ms=_percentile_linear(values, 99.0),
    )


def collect_slo_metrics(
    hook_latencies_ms: Iterable[float] = (),
    sqlite_wal_latencies_ms: Iterable[float] = (),
    autopilot_latencies_ms: Iterable[float] = (),
) -> dict[str, dict[str, int | float]]:
    """Collect SLO latency histogram dicts for hook, sqlite_wal, and autopilot."""
    return {
        "hook": compute_latency_histogram(hook_latencies_ms).to_dict(),
        "sqlite_wal": compute_latency_histogram(sqlite_wal_latencies_ms).to_dict(),
        "autopilot": compute_latency_histogram(autopilot_latencies_ms).to_dict(),
    }


def _redact_string(text: str) -> str:
    redacted = _BEARER_TOKEN_RE.sub(f"Bearer {_REDACTED_SECRET}", text)
    redacted = _SK_TOKEN_RE.sub(_REDACTED_SECRET, redacted)
    redacted = _KV_SECRET_RE.sub(rf"\1\2{_REDACTED_SECRET}", redacted)
    redacted = _WINDOWS_PATH_RE.sub(_REDACTED_PATH, redacted)
    redacted = _POSIX_HOME_PATH_RE.sub(_REDACTED_PATH, redacted)
    return redacted


def redact_bucket_a(value: Any) -> Any:
    """Recursively scrub host paths and secret-like strings from metadata."""
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, Mapping):
        return {
            (_redact_string(k) if isinstance(k, str) else k): redact_bucket_a(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_bucket_a(item) for item in value]
    if isinstance(value, tuple):
        return [redact_bucket_a(item) for item in value]
    return value


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _compute_sha384_hex(canonical_bytes: bytes) -> str:
    return hashlib.sha384(canonical_bytes).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class SignedSloTelemetryBundle:
    """JSON-serializable PQC-signed SLO telemetry bundle."""

    schema_version: str
    digest_alg: str
    payload_sha384: str
    payload: dict[str, Any]
    signature_envelope: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "digest_alg": self.digest_alg,
            "payload_sha384": self.payload_sha384,
            "payload": self.payload,
            "signature_envelope": self.signature_envelope,
        }

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SignedSloTelemetryBundle:
        if not isinstance(data, Mapping):
            msg = "SLO bundle must be a mapping"
            raise TypeError(msg)
        schema_version = data.get("schema_version")
        digest_alg = data.get("digest_alg")
        payload_sha384 = data.get("payload_sha384")
        payload = data.get("payload")
        signature_envelope = data.get("signature_envelope")

        if not isinstance(schema_version, str) or not schema_version:
            msg = "Missing or invalid schema_version"
            raise ValueError(msg)
        if not isinstance(digest_alg, str) or not digest_alg:
            msg = "Missing or invalid digest_alg"
            raise ValueError(msg)
        if not isinstance(payload_sha384, str) or not payload_sha384:
            msg = "Missing or invalid payload_sha384"
            raise ValueError(msg)
        if not isinstance(payload, dict):
            msg = "Missing or invalid payload"
            raise TypeError(msg)
        if not isinstance(signature_envelope, dict):
            msg = "Missing or invalid signature_envelope"
            raise TypeError(msg)

        return cls(
            schema_version=schema_version,
            digest_alg=digest_alg,
            payload_sha384=payload_sha384,
            payload=payload,
            signature_envelope=signature_envelope,
        )

    @classmethod
    def from_json(cls, raw: str) -> SignedSloTelemetryBundle:
        parsed = json.loads(raw)
        return cls.from_dict(parsed)


@dataclass(frozen=True, slots=True)
class SloBundleVerificationResult:
    """Structured fail-closed verification result for an SLO telemetry bundle."""

    ok: bool
    alg: str
    error_code: str | None = None
    detail: str | None = None


def export_signed_slo_bundle(
    hook_latencies_ms: Iterable[float] = (),
    sqlite_wal_latencies_ms: Iterable[float] = (),
    autopilot_latencies_ms: Iterable[float] = (),
    *,
    keypair: KeyPair | None = None,
    metadata: Mapping[str, Any] | None = None,
    alg: str = DEFAULT_PQC_ALG,
    created_utc: str | None = None,
    deterministic: bool = False,
) -> SignedSloTelemetryBundle:
    """Export a Bucket-A redacted, SHA-384 + SLH-DSA signed SLO telemetry bundle."""
    active_keypair = keypair if keypair is not None else generate_keypair(alg)
    timestamp = created_utc or _utc_now_iso()
    metrics = collect_slo_metrics(
        hook_latencies_ms=hook_latencies_ms,
        sqlite_wal_latencies_ms=sqlite_wal_latencies_ms,
        autopilot_latencies_ms=autopilot_latencies_ms,
    )
    sanitized_metadata = redact_bucket_a(dict(metadata)) if metadata is not None else {}

    payload: dict[str, Any] = {
        "schema_version": SLO_BUNDLE_SCHEMA_VERSION,
        "created_utc": timestamp,
        "metrics": metrics,
        "metadata": sanitized_metadata,
    }
    canonical_bytes = _canonical_json_bytes(payload)
    payload_sha384 = _compute_sha384_hex(canonical_bytes)

    envelope = sign_envelope(
        canonical_bytes,
        active_keypair,
        alg=active_keypair.alg,
        created_utc=timestamp,
        deterministic=deterministic,
    )
    return SignedSloTelemetryBundle(
        schema_version=SLO_BUNDLE_SCHEMA_VERSION,
        digest_alg=DIGEST_ALG_SHA384,
        payload_sha384=payload_sha384,
        payload=payload,
        signature_envelope=envelope.to_dict(),
    )


def verify_slo_bundle(
    bundle: SignedSloTelemetryBundle | Mapping[str, Any] | str,
    public_key: bytes,
) -> SloBundleVerificationResult:
    """Verify SHA-384 integrity digest and SLH-DSA signature envelope (fail-closed)."""
    parsed_bundle: SignedSloTelemetryBundle
    if isinstance(bundle, str):
        try:
            parsed_bundle = SignedSloTelemetryBundle.from_json(bundle)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return SloBundleVerificationResult(
                ok=False,
                alg="unknown",
                error_code=ERR_SIGNATURE_INVALID,
                detail=f"Malformed SLO bundle JSON: {exc}",
            )
    elif isinstance(bundle, Mapping):
        try:
            parsed_bundle = SignedSloTelemetryBundle.from_dict(bundle)
        except (TypeError, ValueError) as exc:
            return SloBundleVerificationResult(
                ok=False,
                alg="unknown",
                error_code=ERR_SIGNATURE_INVALID,
                detail=f"Malformed SLO bundle mapping: {exc}",
            )
    elif isinstance(bundle, SignedSloTelemetryBundle):
        parsed_bundle = bundle
    else:
        return SloBundleVerificationResult(
            ok=False,
            alg="unknown",
            error_code=ERR_SIGNATURE_INVALID,
            detail="Invalid SLO bundle type",
        )

    env_alg = str(parsed_bundle.signature_envelope.get("alg", "unknown"))
    if parsed_bundle.digest_alg != DIGEST_ALG_SHA384:
        return SloBundleVerificationResult(
            ok=False,
            alg=env_alg,
            error_code=ERR_SIGNATURE_INVALID,
            detail=f"Unsupported digest algorithm: {parsed_bundle.digest_alg!r}",
        )

    try:
        canonical_bytes = _canonical_json_bytes(parsed_bundle.payload)
    except (TypeError, ValueError) as exc:
        return SloBundleVerificationResult(
            ok=False,
            alg=env_alg,
            error_code=ERR_SIGNATURE_INVALID,
            detail=f"Failed to canonicalize payload: {exc}",
        )

    actual_sha384 = _compute_sha384_hex(canonical_bytes)
    if not hmac.compare_digest(actual_sha384, parsed_bundle.payload_sha384):
        return SloBundleVerificationResult(
            ok=False,
            alg=env_alg,
            error_code=ERR_SIGNATURE_INVALID,
            detail="Payload SHA-384 digest mismatch",
        )

    try:
        envelope = SignatureEnvelopeV2.from_dict(parsed_bundle.signature_envelope)
    except (TypeError, ValueError) as exc:
        return SloBundleVerificationResult(
            ok=False,
            alg=env_alg,
            error_code=ERR_SIGNATURE_INVALID,
            detail=f"Malformed signature envelope: {exc}",
        )

    verification = verify_envelope(
        envelope,
        public_key,
        payload=canonical_bytes,
    )
    if not verification.ok:
        return SloBundleVerificationResult(
            ok=False,
            alg=verification.alg,
            error_code=ERR_SIGNATURE_INVALID,
            detail=verification.detail or verification.error_code,
        )

    return SloBundleVerificationResult(
        ok=True,
        alg=verification.alg,
        error_code=None,
        detail=None,
    )
