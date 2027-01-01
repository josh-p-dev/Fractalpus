"""Multi-mirror federated ``depot://`` failover & lockfile digest quorum resolver.

Pure Python 3.10+ stdlib only (zero third-party runtime dependencies).
Supports:
- Ordered mirror failover on HTTP 5xx / transient errors
- ETag ``304 Not Modified`` cache reuse with fail-closed digest verification
- HTTP ``429`` / ``Retry-After`` backoff via injectable ``sleep_fn``
- Fail-closed SHA-256 and SHA-384 constant-time digest verification
- Multi-mirror quorum digest agreement (fail-closed on disagreement)
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from fractalpus.depot.lockfile_resolver import (
    DigestMismatchError,
    LockfileError,
    UnpinnedFetchError,
)
from fractalpus.enterprise_cells.airgap_mirror_failover import (
    AirgapFailoverResult,
    AirgapIntegrityError,
    AirgapMirrorEndpoint,
    AirgapMirrorTransport,
    resolve_airgap_release_mirror,
)

SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")

__all__ = [
    "AirgapFailoverResult",
    "AirgapIntegrityError",
    "AirgapMirrorEndpoint",
    "MirrorAttempt",
    "MirrorCacheEntry",
    "MirrorEndpoint",
    "MirrorQuorumError",
    "MirrorQuorumResult",
    "MirrorResponse",
    "MirrorTransport",
    "compute_digest_bytes",
    "normalize_expected_digest",
    "parse_retry_after",
    "resolve_airgap_release_mirror",
    "resolve_with_airgap_failover",
    "resolve_with_mirror_quorum",
    "verify_digest_bytes",
]


class MirrorQuorumError(LockfileError):
    """Raised when multi-mirror quorum cannot be reached."""


@dataclass(frozen=True)
class MirrorEndpoint:
    """Ordered mirror endpoint descriptor."""

    name: str
    url: str


@dataclass(frozen=True)
class MirrorResponse:
    """Response returned by a mirror transport call."""

    status_code: int
    payload_bytes: bytes | None = None
    etag: str | None = None
    headers: Mapping[str, str] | None = None
    error: str = ""


@dataclass(frozen=True)
class MirrorCacheEntry:
    """Cached mirror response keyed by ``(mirror_name, uri)``."""

    uri: str
    mirror_name: str
    etag: str
    payload_bytes: bytes
    digest: str
    digest_algorithm: str


@dataclass(frozen=True)
class MirrorAttempt:
    """Audit record for a single mirror fetch attempt."""

    mirror_name: str
    status_code: int
    from_cache: bool = False
    retry_after_seconds: float | None = None
    digest: str = ""
    error: str = ""


@dataclass(frozen=True)
class MirrorQuorumResult:
    """Result returned by :func:`resolve_with_mirror_quorum`."""

    mirror_used: str
    payload_bytes: bytes
    digest: str
    digest_algorithm: str
    etag: str | None
    from_cache: bool
    quorum_mirrors: tuple[str, ...]
    attempts: tuple[MirrorAttempt, ...]


MirrorTransport = Callable[[MirrorEndpoint, str, Mapping[str, str]], MirrorResponse]


def normalize_expected_digest(
    expected_digest: str,
    *,
    algorithm: str | None = None,
) -> tuple[str, str]:
    """Normalize *expected_digest* into ``(algorithm, lowercase_hex)``.

    Accepts ``sha256:<64hex>``, ``sha384:<96hex>``, bare 64-char hex (SHA-256),
    or bare 96-char hex (SHA-384). Fails closed on empty or invalid values.
    """
    if not isinstance(expected_digest, str) or not expected_digest.strip():
        raise UnpinnedFetchError(
            "Refusing unsigned/unpinned mirror fetch without an expected SHA-256/SHA-384 digest."
        )
    raw = expected_digest.strip().lower()
    alg = algorithm.strip().lower() if isinstance(algorithm, str) and algorithm.strip() else None

    if ":" in raw:
        prefix, value = raw.split(":", 1)
        prefix = prefix.strip()
        value = value.strip()
        if prefix not in {"sha256", "sha384"}:
            raise LockfileError(f"Unsupported digest algorithm {prefix!r}; expected 'sha256' or 'sha384'.")
        if alg is not None and alg != prefix:
            raise LockfileError(
                f"Conflicting digest algorithms: prefix {prefix!r} vs explicit {alg!r}."
            )
        alg = prefix
        raw = value

    if alg is None:
        if SHA256_HEX_RE.fullmatch(raw):
            alg = "sha256"
        elif SHA384_HEX_RE.fullmatch(raw):
            alg = "sha384"
        else:
            raise LockfileError(
                f"Invalid pinned digest {expected_digest!r}; expected 64-hex SHA-256 or 96-hex SHA-384."
            )
    elif alg == "sha256" and not SHA256_HEX_RE.fullmatch(raw):
        raise LockfileError(f"Invalid SHA-256 digest {expected_digest!r}; expected 64 lowercase hex chars.")
    elif alg == "sha384" and not SHA384_HEX_RE.fullmatch(raw):
        raise LockfileError(f"Invalid SHA-384 digest {expected_digest!r}; expected 96 lowercase hex chars.")
    elif alg not in {"sha256", "sha384"}:
        raise LockfileError(f"Unsupported digest algorithm {alg!r}; expected 'sha256' or 'sha384'.")

    return alg, raw


def compute_digest_bytes(data: bytes, algorithm: str = "sha256") -> str:
    """Compute lowercase hex digest of *data* using ``sha256`` or ``sha384``."""
    alg = algorithm.strip().lower()
    if alg == "sha256":
        return hashlib.sha256(data).hexdigest()
    if alg == "sha384":
        return hashlib.sha384(data).hexdigest()
    raise LockfileError(f"Unsupported digest algorithm {algorithm!r}; expected 'sha256' or 'sha384'.")


def verify_digest_bytes(
    data: bytes,
    expected_digest: str,
    *,
    algorithm: str | None = None,
    uri: str = "",
) -> tuple[str, str]:
    """Verify *data* against *expected_digest* using constant-time comparison.

    Returns ``(algorithm, actual_hex_digest)``. Raises :class:`DigestMismatchError`
    fail-closed on mismatch.
    """
    alg, expected_hex = normalize_expected_digest(expected_digest, algorithm=algorithm)
    actual_hex = compute_digest_bytes(data, alg)
    if not hmac.compare_digest(actual_hex, expected_hex):
        label = alg.upper()
        target = f" for {uri}" if uri else ""
        raise DigestMismatchError(
            f"{label} digest mismatch{target}: expected {expected_hex}, got {actual_hex}. "
            "Resolution aborted fail-closed."
        )
    return alg, actual_hex


def parse_retry_after(headers: Mapping[str, str] | None) -> float | None:
    """Parse HTTP ``Retry-After`` header (numeric seconds or HTTP-date)."""
    if not headers:
        return None
    raw_value: str | None = None
    for key, val in headers.items():
        if key.lower() == "retry-after":
            raw_value = str(val).strip()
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
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    if seconds < 0:
        return 0.0
    return seconds


def _extract_etag(response: MirrorResponse) -> str | None:
    if response.etag and response.etag.strip():
        return response.etag.strip()
    if response.headers:
        for key, val in response.headers.items():
            if key.lower() == "etag" and str(val).strip():
                return str(val).strip()
    return None


def resolve_with_mirror_quorum(
    uri: str,
    mirrors: Sequence[MirrorEndpoint],
    *,
    transport: MirrorTransport,
    expected_digest: str | None = None,
    digest_algorithm: str | None = None,
    require_pinned: bool = True,
    quorum: int = 1,
    cache: MutableMapping[tuple[str, str], MirrorCacheEntry] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    max_429_retries_per_mirror: int = 2,
) -> MirrorQuorumResult:
    """Resolve *uri* across *mirrors* with failover, ETag ``304`` reuse, ``429`` backoff, and quorum."""
    if not mirrors:
        raise MirrorQuorumError(f"No mirrors configured to resolve {uri!r}.")
    if quorum < 1:
        raise MirrorQuorumError(f"Quorum must be >= 1, got {quorum}.")

    norm_alg: str | None = None
    norm_expected: str | None = None
    if expected_digest is not None and expected_digest.strip():
        norm_alg, norm_expected = normalize_expected_digest(expected_digest, algorithm=digest_algorithm)
    elif require_pinned:
        raise UnpinnedFetchError(
            f"Refusing unsigned/unpinned mirror fetch for {uri!r}: expected digest is required."
        )
    else:
        norm_alg = (digest_algorithm or "sha256").strip().lower()
        if norm_alg not in {"sha256", "sha384"}:
            raise LockfileError(f"Unsupported digest algorithm {norm_alg!r}; expected 'sha256' or 'sha384'.")

    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    attempts: list[MirrorAttempt] = []
    agreed_by_digest: dict[str, list[tuple[str, bytes, str | None, bool]]] = {}

    for mirror in mirrors:
        cache_key = (mirror.name, uri)
        cached = cache.get(cache_key) if cache is not None else None
        req_headers: dict[str, str] = {}
        if cached is not None and cached.etag:
            req_headers["If-None-Match"] = cached.etag

        response: MirrorResponse | None = None
        for retry_idx in range(max_429_retries_per_mirror + 1):
            resp = transport(mirror, uri, req_headers)
            if resp.status_code == 429:
                retry_after = parse_retry_after(resp.headers)
                attempts.append(
                    MirrorAttempt(
                        mirror_name=mirror.name,
                        status_code=429,
                        retry_after_seconds=retry_after,
                        error=resp.error or "rate_limited",
                    )
                )
                if retry_idx < max_429_retries_per_mirror:
                    if retry_after is not None and retry_after > 0:
                        sleeper(retry_after)
                    continue
                response = resp
                break
            response = resp
            break

        if response is None or response.status_code == 429:
            continue

        if 500 <= response.status_code < 600:
            attempts.append(
                MirrorAttempt(
                    mirror_name=mirror.name,
                    status_code=response.status_code,
                    error=response.error or f"http_{response.status_code}",
                )
            )
            continue

        payload: bytes | None = None
        from_cache = False
        etag = _extract_etag(response)

        if response.status_code == 304:
            if cached is None:
                attempts.append(
                    MirrorAttempt(
                        mirror_name=mirror.name,
                        status_code=304,
                        error="cache_miss_on_304",
                    )
                )
                continue
            payload = cached.payload_bytes
            etag = etag or cached.etag
            from_cache = True
        elif 200 <= response.status_code < 300 and response.payload_bytes is not None:
            payload = response.payload_bytes
        else:
            attempts.append(
                MirrorAttempt(
                    mirror_name=mirror.name,
                    status_code=response.status_code,
                    error=response.error or f"http_{response.status_code}",
                )
            )
            continue

        if norm_expected is not None and norm_alg is not None:
            _, actual_digest = verify_digest_bytes(
                payload,
                norm_expected,
                algorithm=norm_alg,
                uri=uri,
            )
        else:
            assert norm_alg is not None
            actual_digest = compute_digest_bytes(payload, norm_alg)

        if cache is not None and etag:
            cache[cache_key] = MirrorCacheEntry(
                uri=uri,
                mirror_name=mirror.name,
                etag=etag,
                payload_bytes=payload,
                digest=actual_digest,
                digest_algorithm=norm_alg,
            )

        attempts.append(
            MirrorAttempt(
                mirror_name=mirror.name,
                status_code=response.status_code,
                from_cache=from_cache,
                digest=actual_digest,
            )
        )

        bucket = agreed_by_digest.setdefault(actual_digest, [])
        if all(entry[0] != mirror.name for entry in bucket):
            bucket.append((mirror.name, payload, etag, from_cache))

        if len(bucket) >= quorum:
            winner_name, winner_payload, winner_etag, winner_cached = bucket[0]
            return MirrorQuorumResult(
                mirror_used=winner_name,
                payload_bytes=winner_payload,
                digest=actual_digest,
                digest_algorithm=norm_alg,
                etag=winner_etag,
                from_cache=winner_cached,
                quorum_mirrors=tuple(entry[0] for entry in bucket),
                attempts=tuple(attempts),
            )

    if len(agreed_by_digest) > 1:
        digests_seen = ", ".join(sorted(agreed_by_digest))
        raise DigestMismatchError(
            f"Multi-mirror quorum digest disagreement for {uri!r}: observed [{digests_seen}]. "
            "Resolution aborted fail-closed."
        )

    raise MirrorQuorumError(
        f"Unable to reach quorum ({quorum}) for {uri!r} across {len(mirrors)} mirror(s)."
    )


def resolve_with_airgap_failover(
    artifact_name: str,
    mirrors: Sequence[AirgapMirrorEndpoint],
    *,
    expected_sha384: str,
    transport: AirgapMirrorTransport | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> AirgapFailoverResult:
    """Delegate air-gapped release mirror failover with offline SHA-384/SLSA verification."""
    return resolve_airgap_release_mirror(
        artifact_name,
        mirrors,
        expected_sha384=expected_sha384,
        transport=transport,
        sleep_fn=sleep_fn,
    )
