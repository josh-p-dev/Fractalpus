"""Cross-repo offline Smartscript-Depot SHA-384 / PQC pack lockfile pinning resolver.

Pure Python 3.10+ stdlib ONLY (zero third-party runtime imports, zero sockets).

Verifies:
1. Deterministic ``SHA-384`` content-addressed digest pinning (constant-time
   ``hmac.compare_digest``).
2. Post-quantum ``SignatureEnvelopeV2`` verification via
   :mod:`fractalpus.security.pqc_crypto` (NIST FIPS 205 ``SLH-DSA`` built-in,
   plus registered FIPS 204 ``ML-DSA-87`` backend hook).
3. Strict fail-closed rejection of 1-byte tampering, missing/invalid PQC
   envelope metadata, unsupported/deprecated algorithms, algorithm-swap
   mismatches, and unsigned downgrade attempts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from fractalpus.security.pqc_crypto import (
    BUILTIN_PQC_ALGS,
    DEFAULT_PQC_ALG,
    DEPRECATED_ALGS,
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_UNSUPPORTED_ALG,
    ML_DSA_87_ALG,
    KeyPair,
    SignatureEnvelopeV2,
    sign_envelope,
    verify_envelope,
)

SUPPORTED_PQC_ALGS: Final[frozenset[str]] = frozenset((*BUILTIN_PQC_ALGS, ML_DSA_87_ALG))
UNSIGNED_MARKERS: Final[frozenset[str]] = frozenset({"", "none", "unsigned", "plain", "plaintext"})
_SHA384_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{96}$")
_DEPOT_URI_RE: Final[re.Pattern[str]] = re.compile(r"^depot://([^/@]+)/([^/@]+)@(.+)$")
_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
_PACK_LOCKFILE_SCHEMA: Final[str] = "smartscript.pack_lock.v1"

__all__ = [
    "SUPPORTED_PQC_ALGS",
    "OfflinePackReceipt",
    "PackDigestMismatchError",
    "PackLockfileError",
    "PackPQCVerificationError",
    "PackUnsignedDowngradeError",
    "PackUnsupportedAlgorithmError",
    "PinnedPackEntry",
    "compute_sha384_hex",
    "create_pinned_pack_entry",
    "load_pack_lockfile",
    "resolve_offline_pqc_pack",
    "verify_pqc_pack_bytes",
]


class PackLockfileError(Exception):
    """Base error for offline SHA-384/PQC pack lockfile resolution."""


class PackDigestMismatchError(PackLockfileError):
    """Raised when a pack payload SHA-384 digest does not match its lockfile pin."""


class PackPQCVerificationError(PackLockfileError):
    """Raised when PQC envelope metadata or signature verification fails."""


class PackUnsignedDowngradeError(PackPQCVerificationError):
    """Raised when an unsigned or deprecated-algorithm downgrade is attempted."""


class PackUnsupportedAlgorithmError(PackPQCVerificationError):
    """Raised when a pack specifies an algorithm outside SUPPORTED_PQC_ALGS."""


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_alg(alg: Any) -> str:
    if not isinstance(alg, str):
        return ""
    return alg.strip().lower()


def _compute_key_id(public_key: bytes) -> str:
    return hashlib.sha256(public_key).hexdigest()[:24]


def compute_sha384_hex(data: bytes) -> str:
    """Return lowercase 96-char hex SHA-384 digest of *data*."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"data must be bytes-like, got {type(data).__name__}")
    return hashlib.sha384(bytes(data)).hexdigest()


def _parse_pack_uri(uri: str) -> tuple[str, str, str]:
    """Parse ``depot://<namespace>/<name>@<version>`` safely."""
    if not isinstance(uri, str) or not uri.strip():
        raise PackLockfileError(f"Invalid pack URI: {uri!r}")
    cleaned = uri.strip()
    match = _DEPOT_URI_RE.fullmatch(cleaned)
    if not match:
        raise PackLockfileError(
            f"Invalid depot pack URI {uri!r}; expected depot://<namespace>/<pack>@<version>"
        )
    namespace, name, version = match.groups()
    if not _IDENT_RE.fullmatch(namespace) or not _IDENT_RE.fullmatch(name):
        raise PackLockfileError(f"Invalid namespace/pack identifier in URI {uri!r}")
    if ".." in version or "/" in version or "\\" in version or "\x00" in version:
        raise PackLockfileError(f"Unsafe version segment in URI {uri!r}")
    return namespace.lower(), name.lower(), version.strip()


def _validate_sha384_hex(value: Any, *, context: str = "pack") -> str:
    if not isinstance(value, str):
        raise PackDigestMismatchError(f"Missing or non-string SHA-384 digest for {context}")
    digest = value.strip().lower()
    if not _SHA384_RE.fullmatch(digest):
        raise PackDigestMismatchError(
            f"Malformed SHA-384 digest {value!r} for {context} (expected 96 lowercase hex chars)"
        )
    return digest


def _validate_pqc_alg(alg: Any, *, context: str = "pack") -> str:
    norm = _normalize_alg(alg)
    if norm in UNSIGNED_MARKERS:
        raise PackUnsignedDowngradeError(
            f"Unsigned downgrade rejected for {context}: algorithm is {alg!r}"
        )
    if norm in DEPRECATED_ALGS:
        raise PackUnsignedDowngradeError(
            f"{ERR_DEPRECATED_ALG_BLOCKED}: deprecated algorithm {norm!r} rejected for {context}"
        )
    if norm not in SUPPORTED_PQC_ALGS:
        raise PackUnsupportedAlgorithmError(
            f"{ERR_UNSUPPORTED_ALG}: unsupported algorithm {alg!r} for {context}; "
            f"allowed={sorted(SUPPORTED_PQC_ALGS)}"
        )
    return norm


@dataclass(frozen=True)
class PinnedPackEntry:
    """Offline SHA-384 + PQC pinned lockfile entry for a Smartscript-Depot pack."""

    pack_uri: str
    pack_id: str
    version: str
    sha384: str
    pqc_alg: str
    key_id: str
    envelope: dict[str, Any]
    signer: str = ""
    created_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_uri": self.pack_uri,
            "pack_id": self.pack_id,
            "version": self.version,
            "sha384": self.sha384.lower(),
            "pqc_alg": self.pqc_alg.lower(),
            "key_id": self.key_id,
            "envelope": dict(self.envelope),
            "signer": self.signer,
            "created_utc": self.created_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PinnedPackEntry:
        if not isinstance(data, Mapping):
            raise PackLockfileError("Pinned pack entry must be a mapping")
        pack_uri = str(data.get("pack_uri") or "").strip()
        if not pack_uri:
            raise PackLockfileError("Pinned pack entry missing required 'pack_uri'")
        namespace, name, parsed_version = _parse_pack_uri(pack_uri)
        pack_id = str(data.get("pack_id") or f"{namespace}/{name}").strip()
        version = str(data.get("version") or parsed_version).strip()
        sha384 = _validate_sha384_hex(data.get("sha384"), context=pack_uri)

        raw_alg = data.get("pqc_alg")
        raw_env = data.get("envelope")
        if raw_env is None or (isinstance(raw_env, Mapping) and not raw_env):
            raise PackUnsignedDowngradeError(
                f"Unsigned downgrade rejected for {pack_uri}: missing PQC envelope"
            )
        if isinstance(raw_env, str):
            try:
                raw_env = json.loads(raw_env)
            except (json.JSONDecodeError, ValueError) as exc:
                raise PackPQCVerificationError(
                    f"Malformed PQC envelope JSON for {pack_uri}: {exc}"
                ) from exc
        if not isinstance(raw_env, Mapping):
            raise PackPQCVerificationError(
                f"Malformed PQC envelope for {pack_uri}: expected mapping"
            )

        if raw_alg is None:
            raw_alg = raw_env.get("alg")
        pqc_alg = _validate_pqc_alg(raw_alg, context=pack_uri)

        key_id = str(data.get("key_id") or raw_env.get("key_id") or "").strip()
        if not key_id:
            raise PackPQCVerificationError(
                f"Missing PQC key_id metadata for {pack_uri}"
            )

        return cls(
            pack_uri=pack_uri,
            pack_id=pack_id,
            version=version,
            sha384=sha384,
            pqc_alg=pqc_alg,
            key_id=key_id,
            envelope=dict(raw_env),
            signer=str(data.get("signer") or "").strip(),
            created_utc=str(data.get("created_utc") or "").strip(),
        )


@dataclass(frozen=True)
class OfflinePackReceipt:
    """Frozen receipt returned after offline SHA-384 + PQC pack verification."""

    pack_uri: str
    pack_id: str
    version: str
    sha384: str
    algorithm: str
    key_id: str
    signer: str
    verified_sha384: bool
    pqc_ok: bool
    offline: bool
    source_path: str
    payload_bytes: bytes
    verified_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_uri": self.pack_uri,
            "pack_id": self.pack_id,
            "version": self.version,
            "sha384": self.sha384,
            "algorithm": self.algorithm,
            "key_id": self.key_id,
            "signer": self.signer,
            "verified_sha384": self.verified_sha384,
            "pqc_ok": self.pqc_ok,
            "offline": self.offline,
            "source_path": self.source_path,
            "payload_size": len(self.payload_bytes),
            "verified_utc": self.verified_utc,
        }


def create_pinned_pack_entry(
    pack_uri: str,
    payload_bytes: bytes,
    keypair: KeyPair,
    *,
    version: str | None = None,
    pack_id: str | None = None,
    signer: str = "",
    alg: str | None = None,
    deterministic: bool = False,
) -> PinnedPackEntry:
    """Build a SHA-384 + PQC :class:`PinnedPackEntry` for *payload_bytes*."""
    namespace, name, parsed_version = _parse_pack_uri(pack_uri)
    effective_alg = _validate_pqc_alg(alg or keypair.alg or DEFAULT_PQC_ALG, context=pack_uri)
    sha384 = compute_sha384_hex(payload_bytes)
    envelope = sign_envelope(
        payload_bytes,
        keypair,
        alg=effective_alg,
        pqc_strict=True,
        deterministic=deterministic,
    )
    return PinnedPackEntry(
        pack_uri=pack_uri.strip(),
        pack_id=(pack_id or f"{namespace}/{name}").strip(),
        version=(version or parsed_version).strip(),
        sha384=sha384,
        pqc_alg=effective_alg,
        key_id=keypair.key_id,
        envelope=envelope.to_dict(),
        signer=signer.strip(),
        created_utc=envelope.created_utc,
    )


def load_pack_lockfile(lockfile_path: Path | str) -> dict[str, PinnedPackEntry]:
    """Load and validate an offline PQC pack lockfile (fail-closed)."""
    path = Path(lockfile_path)
    if not path.is_file():
        raise PackLockfileError(f"Pack lockfile not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise PackLockfileError(f"Corrupt pack lockfile at {path}: {exc}") from exc

    if not isinstance(data, Mapping):
        raise PackLockfileError(f"Invalid pack lockfile at {path}: expected JSON object")
    schema = data.get("schema_version")
    if schema is not None and schema != _PACK_LOCKFILE_SCHEMA:
        raise PackLockfileError(
            f"Unsupported pack lockfile schema {schema!r}; expected {_PACK_LOCKFILE_SCHEMA!r}"
        )
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, Mapping):
        raise PackLockfileError(
            f"Invalid pack lockfile at {path}: missing or non-object 'entries' mapping"
        )

    entries: dict[str, PinnedPackEntry] = {}
    for key, raw_entry in raw_entries.items():
        if not isinstance(raw_entry, Mapping):
            raise PackLockfileError(
                f"Invalid pack lockfile entry for {key!r}: expected JSON object"
            )
        entry = PinnedPackEntry.from_dict(raw_entry)
        entries[str(key).strip()] = entry
    return entries


def _coerce_envelope(
    envelope: SignatureEnvelopeV2 | Mapping[str, Any] | str | None,
    *,
    context: str,
    require_pqc: bool,
) -> SignatureEnvelopeV2:
    if envelope is None or envelope == "" or (isinstance(envelope, Mapping) and not envelope):
        if require_pqc:
            raise PackUnsignedDowngradeError(
                f"Unsigned downgrade rejected for {context}: PQC envelope is missing"
            )
        raise PackUnsignedDowngradeError(
            f"Missing PQC envelope for {context}: unsigned packs are not permitted"
        )
    if isinstance(envelope, SignatureEnvelopeV2):
        return envelope
    if isinstance(envelope, str):
        try:
            parsed = json.loads(envelope)
        except (json.JSONDecodeError, ValueError) as exc:
            raise PackPQCVerificationError(
                f"Malformed PQC envelope JSON for {context}: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise PackPQCVerificationError(
                f"Malformed PQC envelope for {context}: expected JSON object"
            )
        envelope = parsed
    if isinstance(envelope, Mapping):
        env_dict = dict(envelope)
        # Check algorithm BEFORE SignatureEnvelopeV2.from_dict so unsigned/unsupported
        # downgrades report typed downgrade/unsupported errors clearly.
        if "alg" in env_dict:
            _validate_pqc_alg(env_dict.get("alg"), context=context)
        try:
            return SignatureEnvelopeV2.from_dict(env_dict)
        except (TypeError, ValueError) as exc:
            raise PackPQCVerificationError(
                f"Invalid PQC envelope metadata for {context}: {exc}"
            ) from exc
    raise PackPQCVerificationError(
        f"Unsupported PQC envelope type for {context}: {type(envelope).__name__}"
    )


def _select_public_key(
    *,
    public_key: bytes | None,
    trusted_keys: Mapping[str, bytes] | None,
    key_id: str,
    signer: str,
    context: str,
) -> bytes:
    if public_key is not None:
        if not isinstance(public_key, (bytes, bytearray)):
            raise PackPQCVerificationError(
                f"Invalid public_key type for {context}: {type(public_key).__name__}"
            )
        return bytes(public_key)
    if trusted_keys:
        if key_id and key_id in trusted_keys:
            return bytes(trusted_keys[key_id])
        if signer and signer in trusted_keys:
            return bytes(trusted_keys[signer])
    raise PackPQCVerificationError(
        f"No trusted PQC public key found for {context} (key_id={key_id!r}, signer={signer!r})"
    )


def verify_pqc_pack_bytes(
    payload_bytes: bytes,
    *,
    expected_sha384: str,
    envelope: SignatureEnvelopeV2 | Mapping[str, Any] | str | None,
    public_key: bytes | None = None,
    trusted_keys: Mapping[str, bytes] | None = None,
    expected_alg: str | None = None,
    expected_key_id: str | None = None,
    signer: str = "",
    require_pqc: bool = True,
    context: str = "pack",
) -> tuple[str, SignatureEnvelopeV2]:
    """Verify *payload_bytes* against SHA-384 digest pin and PQC envelope (fail-closed)."""
    pinned_sha384 = _validate_sha384_hex(expected_sha384, context=context)
    actual_sha384 = compute_sha384_hex(payload_bytes)
    if not hmac.compare_digest(actual_sha384, pinned_sha384):
        raise PackDigestMismatchError(
            f"SHA-384 digest mismatch for {context}: "
            f"expected {pinned_sha384}, got {actual_sha384}"
        )

    env = _coerce_envelope(envelope, context=context, require_pqc=require_pqc)
    env_alg = _validate_pqc_alg(env.alg, context=context)

    if expected_alg is not None:
        norm_expected = _validate_pqc_alg(expected_alg, context=context)
        if env_alg != norm_expected:
            raise PackPQCVerificationError(
                f"PQC algorithm mismatch for {context}: "
                f"lockfile pinned {norm_expected!r}, envelope declares {env_alg!r}"
            )

    if expected_key_id is not None and not hmac.compare_digest(expected_key_id.strip(), env.key_id):
        raise PackPQCVerificationError(
            f"PQC key_id mismatch for {context}: "
            f"lockfile pinned {expected_key_id!r}, envelope declares {env.key_id!r}"
        )

    pk = _select_public_key(
        public_key=public_key,
        trusted_keys=trusted_keys,
        key_id=env.key_id,
        signer=signer,
        context=context,
    )
    actual_key_id = _compute_key_id(pk)
    if not hmac.compare_digest(actual_key_id, env.key_id):
        raise PackPQCVerificationError(
            f"Trusted public key ID mismatch for {context}: "
            f"expected {env.key_id!r}, key hashes to {actual_key_id!r}"
        )

    result = verify_envelope(env, pk, payload=payload_bytes, pqc_strict=True)
    if not result.ok:
        code = result.error_code or "PQC_VERIFY_FAILED"
        if code == ERR_DEPRECATED_ALG_BLOCKED:
            raise PackUnsignedDowngradeError(
                f"{code} for {context}: {result.detail or result.alg}"
            )
        if code == ERR_UNSUPPORTED_ALG:
            raise PackUnsupportedAlgorithmError(
                f"{code} for {context}: {result.detail or result.alg}"
            )
        raise PackPQCVerificationError(
            f"PQC verification failed for {context} ({code}): {result.detail or result.alg}"
        )

    return actual_sha384, env


def _locate_local_pack(pack_uri: str, cache_dirs: Sequence[Path | str]) -> Path:
    """Locate a pack payload strictly inside local *cache_dirs* (zero network)."""
    namespace, name, version = _parse_pack_uri(pack_uri)
    rel_candidates = (
        Path(namespace) / f"{name}@{version}.json",
        Path(f"{name}@{version}.json"),
        Path(namespace) / name / f"{version}.json",
        Path(namespace) / f"{name}@{version}.bin",
    )
    for raw_root in cache_dirs:
        root = Path(raw_root)
        if not root.is_dir():
            continue
        root_resolved = root.resolve()
        for rel in rel_candidates:
            candidate = root / rel
            if not candidate.exists():
                continue
            try:
                resolved = candidate.resolve(strict=True)
                resolved.relative_to(root_resolved)
            except (OSError, ValueError) as exc:
                raise PackLockfileError(
                    f"Pack candidate escapes cache root {root}: {rel.as_posix()}"
                ) from exc
            if resolved.is_file():
                return resolved
    raise PackLockfileError(
        f"Offline pack {pack_uri!r} not found in {len(cache_dirs)} local cache director(ies)"
    )


def resolve_offline_pqc_pack(
    pack_uri: str,
    *,
    cache_dirs: Sequence[Path | str],
    lockfile_entry: PinnedPackEntry | Mapping[str, Any] | None = None,
    lockfile_path: Path | str | None = None,
    public_key: bytes | None = None,
    trusted_keys: Mapping[str, bytes] | None = None,
    expected_sha384: str | None = None,
    envelope: SignatureEnvelopeV2 | Mapping[str, Any] | str | None = None,
    require_pqc: bool = True,
) -> OfflinePackReceipt:
    """Resolve and verify a Smartscript-Depot pack completely offline (SHA-384 + PQC).

    Fails closed on the first located candidate if verification fails; never
    falls back to unverified local copies or network sockets.
    """
    namespace, name, parsed_version = _parse_pack_uri(pack_uri)
    cleaned_uri = pack_uri.strip()

    entry: PinnedPackEntry | None = None
    if isinstance(lockfile_entry, PinnedPackEntry):
        entry = lockfile_entry
    elif isinstance(lockfile_entry, Mapping):
        entry = PinnedPackEntry.from_dict(lockfile_entry)
    elif lockfile_path is not None:
        entries = load_pack_lockfile(lockfile_path)
        entry = entries.get(cleaned_uri)
        if entry is None:
            raise PackLockfileError(
                f"Pack {cleaned_uri!r} is not pinned in lockfile {lockfile_path}"
            )

    if entry is not None:
        if entry.pack_uri != cleaned_uri:
            raise PackLockfileError(
                f"Lockfile entry URI mismatch: requested {cleaned_uri!r}, entry is {entry.pack_uri!r}"
            )
        effective_sha384 = expected_sha384 if expected_sha384 is not None else entry.sha384
        effective_env: Any = envelope if envelope is not None else entry.envelope
        effective_alg: str | None = entry.pqc_alg
        effective_key_id: str | None = entry.key_id
        effective_signer = entry.signer
        pack_id = entry.pack_id
        version = entry.version
    else:
        if expected_sha384 is None:
            raise PackLockfileError(
                f"Missing SHA-384 pin for offline pack {cleaned_uri!r}"
            )
        effective_sha384 = expected_sha384
        effective_env = envelope
        effective_alg = None
        effective_key_id = None
        effective_signer = ""
        pack_id = f"{namespace}/{name}"
        version = parsed_version

    # Reject missing/unsigned envelope before even touching payload bytes when required.
    if effective_env is None or effective_env == "" or (isinstance(effective_env, Mapping) and not effective_env):
        raise PackUnsignedDowngradeError(
            f"Unsigned downgrade rejected for {cleaned_uri}: missing PQC signature envelope"
        )

    source_path = _locate_local_pack(cleaned_uri, cache_dirs)
    try:
        payload_bytes = source_path.read_bytes()
    except OSError as exc:
        raise PackLockfileError(
            f"Failed to read offline pack at {source_path}: {exc}"
        ) from exc

    verified_sha, verified_env = verify_pqc_pack_bytes(
        payload_bytes,
        expected_sha384=effective_sha384,
        envelope=effective_env,
        public_key=public_key,
        trusted_keys=trusted_keys,
        expected_alg=effective_alg,
        expected_key_id=effective_key_id,
        signer=effective_signer,
        require_pqc=require_pqc,
        context=cleaned_uri,
    )

    return OfflinePackReceipt(
        pack_uri=cleaned_uri,
        pack_id=pack_id,
        version=version,
        sha384=verified_sha,
        algorithm=verified_env.alg,
        key_id=verified_env.key_id,
        signer=effective_signer,
        verified_sha384=True,
        pqc_ok=True,
        offline=True,
        source_path=str(source_path),
        payload_bytes=payload_bytes,
        verified_utc=_now_utc_iso(),
    )
