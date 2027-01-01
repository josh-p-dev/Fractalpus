"""Federated ``depot://`` content-addressed resolver & SHA-256 ``depot.lock.json``.

Pure Python 3.10+ stdlib only (zero third-party runtime dependencies).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.smartscripts_cells.pack_lockfile_resolver import (
    resolve_offline_pqc_pack as _resolve_offline_pqc_pack_cell,
)

LOCKFILE_FILENAME = "depot.lock.json"
LOCKFILE_SCHEMA_VERSION = "depot.lock.v1"

_DEPOT_URI_RE = re.compile(r"^depot://([^/@]+)/([^/@]+)@(.+)$")
_IDENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

__all__ = [
    "LOCKFILE_FILENAME",
    "LOCKFILE_SCHEMA_VERSION",
    "CorruptLockfileError",
    "DigestMismatchError",
    "FederatedSource",
    "LockfileEntry",
    "LockfileError",
    "ResolvedPackReceipt",
    "UnpinnedFetchError",
    "compute_sha256_bytes",
    "default_federated_sources",
    "load_lockfile",
    "parse_depot_uri",
    "reject_unpinned_version",
    "resolve_depot_uri",
    "resolve_offline_pqc_pack",
    "verify_lockfile_digest",
    "write_lockfile",
]


class LockfileError(Exception):
    """Base error for federated depot URI resolution and lockfile operations."""


class CorruptLockfileError(LockfileError):
    """Raised when ``depot.lock.json`` cannot be parsed or fails schema validation."""


class UnpinnedFetchError(LockfileError):
    """Raised when an unpinned ``@latest`` fetch is attempted without a lockfile."""


class DigestMismatchError(LockfileError):
    """Raised when a fetched pack's SHA-256 digest mismatches ``depot.lock.json``."""


@dataclass(frozen=True)
class LockfileEntry:
    """Single content-addressed entry in ``depot.lock.json``."""

    pack_uri: str
    version: str
    sha256: str
    source_registry: str
    verified_utc: str

    def to_dict(self) -> dict[str, str]:
        return {
            "pack_uri": self.pack_uri,
            "version": self.version,
            "sha256": self.sha256.lower(),
            "source_registry": self.source_registry,
            "verified_utc": self.verified_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LockfileEntry:
        required = ("pack_uri", "version", "sha256", "source_registry", "verified_utc")
        missing = [k for k in required if not isinstance(data.get(k), str) or not str(data[k]).strip()]
        if missing:
            raise CorruptLockfileError(
                f"Invalid depot.lock.json entry missing required fields: {', '.join(missing)}. "
                "Remediation: restore depot.lock.json from version control or delete it and re-pin "
                "explicit versions via resolve_depot_uri()."
            )
        digest = str(data["sha256"]).strip().lower()
        if not _SHA256_RE.fullmatch(digest):
            raise CorruptLockfileError(
                f"Invalid sha256 digest {data['sha256']!r} for {data['pack_uri']!r}. "
                "Remediation: restore depot.lock.json from version control or re-verify the pack digest."
            )
        return cls(
            pack_uri=str(data["pack_uri"]).strip(),
            version=str(data["version"]).strip(),
            sha256=digest,
            source_registry=str(data["source_registry"]).strip(),
            verified_utc=str(data["verified_utc"]).strip(),
        )


@dataclass(frozen=True)
class FederatedSource:
    """Federated source registry descriptor."""

    name: str
    source_type: str  # "local_ops" | "enterprise_mirror" | "official_index"
    location: str


@dataclass(frozen=True)
class ResolvedPackReceipt:
    """Receipt returned by :func:`resolve_depot_uri`."""

    pack_uri: str
    version: str
    sha256: str
    source_registry: str
    verified_utc: str
    payload_bytes: bytes
    from_lockfile: bool = False
    mirror_used: str = ""


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_sha256_bytes(data: bytes) -> str:
    """Return lowercase 64-char hex SHA-256 digest of *data*."""
    return hashlib.sha256(data).hexdigest()


def parse_depot_uri(uri: str) -> tuple[str, str, str]:
    """Parse ``depot://<namespace>/<pack>@<version>`` into ``(namespace, pack, version)``."""
    if not isinstance(uri, str):
        raise LockfileError(f"Depot URI must be a string, got {type(uri).__name__}")
    cleaned = uri.strip()
    match = _DEPOT_URI_RE.fullmatch(cleaned)
    if not match:
        raise LockfileError(
            f"Invalid depot URI {uri!r}; expected depot://<namespace>/<pack>@<version>"
        )
    namespace, name, version = match.groups()
    if not _IDENT_RE.fullmatch(namespace) or not _IDENT_RE.fullmatch(name):
        raise LockfileError(f"Invalid namespace/pack identifier in depot URI {uri!r}")
    return namespace.lower(), name.lower(), version.strip()


def reject_unpinned_version(
    uri: str,
    *,
    require_pinned: bool = True,
    lockfile_present: bool = False,
) -> None:
    """Reject unpinned ``@latest`` fetches when *require_pinned* is True and unlocked."""
    _, _, version = parse_depot_uri(uri)
    if require_pinned and not lockfile_present and (not version or version.lower() == "latest"):
        raise UnpinnedFetchError(
            f"Refusing unpinned depot fetch {uri!r}: '@latest' fetches into CI without a lockfile "
            "are forbidden due to supply-chain drift. Pin an explicit version (e.g. @1.0.0) "
            "or commit a verified depot.lock.json."
        )


def load_lockfile(lockfile_path: Path | str) -> dict[str, LockfileEntry]:
    """Load and validate ``depot.lock.json``.

    Returns an empty dict when the file does not exist yet.
    Fails closed with :class:`CorruptLockfileError` if the JSON is corrupt or invalid
    instead of silently regenerating an unverified lockfile.
    """
    path = Path(lockfile_path)
    if not path.exists():
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise CorruptLockfileError(
            f"Corrupt depot.lock.json at {path}: {exc}. "
            "Remediation: do NOT silently regenerate an unverified lockfile; restore a clean "
            "depot.lock.json from git history or inspect and re-pin verified versions explicitly."
        ) from exc

    if not isinstance(data, Mapping):
        raise CorruptLockfileError(
            f"Invalid depot.lock.json at {path}: top-level value must be a JSON object. "
            "Remediation: restore depot.lock.json from git history or re-pin verified versions."
        )
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, Mapping):
        raise CorruptLockfileError(
            f"Invalid depot.lock.json at {path}: missing or non-object 'entries' mapping. "
            "Remediation: restore depot.lock.json from git history or re-pin verified versions."
        )

    entries: dict[str, LockfileEntry] = {}
    for key, raw_entry in raw_entries.items():
        if not isinstance(raw_entry, Mapping):
            raise CorruptLockfileError(
                f"Invalid depot.lock.json entry for {key!r}: expected JSON object. "
                "Remediation: restore depot.lock.json from git history or re-pin verified versions."
            )
        entries[str(key)] = LockfileEntry.from_dict(raw_entry)
    return entries


def write_lockfile(
    lockfile_path: Path | str,
    entries: Mapping[str, LockfileEntry],
) -> Path:
    """Atomically write deterministic ``depot.lock.json`` via ``fractalpus.fs_atomic``."""
    path = Path(lockfile_path)
    payload = {
        "schema_version": LOCKFILE_SCHEMA_VERSION,
        "entries": {k: entries[k].to_dict() for k in sorted(entries)},
    }
    atomic_write_json(path, payload, indent=2, sort_keys=True)
    return path


def verify_lockfile_digest(entry: LockfileEntry, payload_bytes: bytes) -> str:
    """Verify *payload_bytes* SHA-256 against *entry.sha256* fail-closed."""
    actual = compute_sha256_bytes(payload_bytes)
    if not hmac.compare_digest(actual, entry.sha256.lower()):
        raise DigestMismatchError(
            f"SHA-256 digest mismatch for {entry.pack_uri}: "
            f"expected {entry.sha256.lower()}, got {actual}. "
            "Resolution aborted fail-closed."
        )
    return actual


def default_federated_sources(
    repo_root: Path | str | None = None,
    *,
    official_index: str | None = None,
    enterprise_mirror: str | None = None,
) -> tuple[FederatedSource, ...]:
    """Return ordered federated sources: local ``.ops/depot/``, enterprise mirror, official index."""
    sources: list[FederatedSource] = []
    if repo_root is not None:
        local_dir = Path(repo_root) / ".ops" / "depot"
        sources.append(FederatedSource(name="local_ops", source_type="local_ops", location=str(local_dir)))
    if enterprise_mirror:
        sources.append(
            FederatedSource(
                name="enterprise_mirror",
                source_type="enterprise_mirror",
                location=enterprise_mirror.strip(),
            )
        )
    if official_index:
        sources.append(
            FederatedSource(
                name="official_index",
                source_type="official_index",
                location=official_index.strip(),
            )
        )
    return tuple(sources)


def _fetch_from_local_ops(source: FederatedSource, uri: str) -> tuple[bytes, str] | None:
    namespace, name, version = parse_depot_uri(uri)
    base = Path(source.location)
    candidates = [
        base / namespace / f"{name}@{version}.json",
        base / f"{name}@{version}.json",
        base / namespace / name / f"{version}.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_bytes(), source.name
    return None


def resolve_depot_uri(
    uri: str,
    *,
    lockfile_path: Path | str | None = None,
    sources: Sequence[FederatedSource] | None = None,
    repo_root: Path | str | None = None,
    fetcher: Callable[[FederatedSource, str], tuple[bytes, str] | None] | None = None,
    require_pinned: bool = True,
    update_lockfile: bool = True,
    expected_digest: str | None = None,
    digest_algorithm: str | None = None,
    quorum: int = 1,
    mirror_transport: Callable[..., Any] | None = None,
    mirror_cache: dict[tuple[str, str], Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> ResolvedPackReceipt:
    """Resolve ``depot://library/<pack>@<ver>`` across federated sources with lockfile verification."""
    _, _, version = parse_depot_uri(uri)
    cleaned_uri = uri.strip()

    entries: dict[str, LockfileEntry] = {}
    if lockfile_path is not None:
        entries = load_lockfile(lockfile_path)

    locked_entry = entries.get(cleaned_uri)
    reject_unpinned_version(
        cleaned_uri,
        require_pinned=require_pinned,
        lockfile_present=locked_entry is not None,
    )

    active_sources = tuple(sources) if sources is not None else default_federated_sources(repo_root)

    if mirror_transport is not None or quorum > 1:
        from fractalpus.depot.mirror_quorum_resolver import (
            MirrorEndpoint,
            resolve_with_mirror_quorum,
        )

        if mirror_transport is None:
            raise LockfileError(
                f"mirror_transport is required when resolving {cleaned_uri!r} with quorum={quorum}."
            )
        mirrors = tuple(MirrorEndpoint(name=s.name, url=s.location) for s in active_sources)
        pinned_digest = expected_digest or (locked_entry.sha256 if locked_entry is not None else None)
        q_result = resolve_with_mirror_quorum(
            cleaned_uri,
            mirrors,
            transport=mirror_transport,
            expected_digest=pinned_digest,
            digest_algorithm=digest_algorithm,
            require_pinned=pinned_digest is not None or (require_pinned and locked_entry is not None),
            quorum=quorum,
            cache=mirror_cache,
            sleep_fn=sleep_fn,
        )
        payload_bytes = q_result.payload_bytes
        source_name = q_result.mirror_used
        actual_sha = compute_sha256_bytes(payload_bytes)
        if locked_entry is not None:
            actual_sha = verify_lockfile_digest(locked_entry, payload_bytes)
            return ResolvedPackReceipt(
                pack_uri=locked_entry.pack_uri,
                version=locked_entry.version,
                sha256=actual_sha,
                source_registry=locked_entry.source_registry,
                verified_utc=locked_entry.verified_utc,
                payload_bytes=payload_bytes,
                from_lockfile=True,
                mirror_used=source_name,
            )
        verified_utc = _now_utc()
        new_entry = LockfileEntry(
            pack_uri=cleaned_uri,
            version=version,
            sha256=actual_sha,
            source_registry=source_name or "unknown",
            verified_utc=verified_utc,
        )
        if lockfile_path is not None and update_lockfile:
            entries[cleaned_uri] = new_entry
            write_lockfile(lockfile_path, entries)
        return ResolvedPackReceipt(
            pack_uri=new_entry.pack_uri,
            version=new_entry.version,
            sha256=actual_sha,
            source_registry=new_entry.source_registry,
            verified_utc=verified_utc,
            payload_bytes=payload_bytes,
            from_lockfile=False,
            mirror_used=source_name,
        )

    payload_bytes = None
    source_name = ""

    for src in active_sources:
        result: tuple[bytes, str] | None = None
        if fetcher is not None:
            result = fetcher(src, cleaned_uri)
        elif src.source_type == "local_ops":
            result = _fetch_from_local_ops(src, cleaned_uri)
        if result is not None:
            payload_bytes, source_name = result
            break

    if payload_bytes is None:
        raise LockfileError(
            f"Unable to resolve depot URI {cleaned_uri!r} across {len(active_sources)} federated source(s)."
        )

    if locked_entry is not None:
        actual_sha = verify_lockfile_digest(locked_entry, payload_bytes)
        return ResolvedPackReceipt(
            pack_uri=locked_entry.pack_uri,
            version=locked_entry.version,
            sha256=actual_sha,
            source_registry=locked_entry.source_registry,
            verified_utc=locked_entry.verified_utc,
            payload_bytes=payload_bytes,
            from_lockfile=True,
        )

    actual_sha = compute_sha256_bytes(payload_bytes)
    verified_utc = _now_utc()
    new_entry = LockfileEntry(
        pack_uri=cleaned_uri,
        version=version,
        sha256=actual_sha,
        source_registry=source_name or "unknown",
        verified_utc=verified_utc,
    )
    if lockfile_path is not None and update_lockfile:
        entries[cleaned_uri] = new_entry
        write_lockfile(lockfile_path, entries)

    return ResolvedPackReceipt(
        pack_uri=new_entry.pack_uri,
        version=new_entry.version,
        sha256=actual_sha,
        source_registry=new_entry.source_registry,
        verified_utc=verified_utc,
        payload_bytes=payload_bytes,
        from_lockfile=False,
    )


def resolve_offline_pqc_pack(
    pack_uri: str,
    *,
    cache_dirs: Sequence[Path | str],
    lockfile_entry: Any = None,
    lockfile_path: Path | str | None = None,
    public_key: bytes | None = None,
    trusted_keys: Mapping[str, bytes] | None = None,
    expected_sha384: str | None = None,
    envelope: Any = None,
    require_pqc: bool = True,
) -> Any:
    """Delegate offline SHA-384 + PQC pack pinning resolution to the modular cell."""
    return _resolve_offline_pqc_pack_cell(
        pack_uri,
        cache_dirs=cache_dirs,
        lockfile_entry=lockfile_entry,
        lockfile_path=lockfile_path,
        public_key=public_key,
        trusted_keys=trusted_keys,
        expected_sha384=expected_sha384,
        envelope=envelope,
        require_pqc=require_pqc,
    )
