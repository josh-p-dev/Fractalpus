"""Cross-org federated SmartScript discovery & PQC-verified auto role/skill updater.

Pure Python 3.11+ stdlib only.

Hard invariants:
1. Strictly read-only HTTP (``GET``/``HEAD`` + ``If-None-Match`` ETag ``304``).
   Any other HTTP method raises :class:`ValueError` fail-closed.
2. Deterministic catalog precedence: earlier catalog in the ordered list wins on
   URI collision; every shadowed URI is recorded in the sync receipt.
3. Fail-closed PQC signature + KRL (Key Revocation List) verification before any
   write to ``target_dir``. Unsigned, tampered, or KRL-revoked entries are
   rejected with zero writes.
4. Non-clobbering staging: locally modified or pre-existing untracked files are
   preserved verbatim unless ``force=True``.
5. Atomic sync receipts written via :func:`fractalpus.fs_atomic.atomic_write_json`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.depot.depot_verifier import compute_sha256
from fractalpus.depot.shadow_verify_orchestrator import (
    PromotionCandidate,
    PromotionReceipt,
    ShadowRunResult,
    promote_pack,
)
from fractalpus.depot.trust_chain_krl import (
    KRLSnapshot,
    TrustChainPolicy,
    parse_krl_snapshot,
    verify_krl_snapshot,
)
from fractalpus.fs_atomic import atomic_write_bytes, atomic_write_json
from fractalpus.security.pqc_crypto import (
    BUILTIN_PQC_ALGS,
    DEFAULT_PQC_ALG,
    SignatureEnvelopeV2,
    verify_envelope,
)

ALLOWED_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})
DEFAULT_TIMEOUT_SEC: float = 15.0
DEFAULT_USER_AGENT: str = "fractalpus-cross-org-discovery/1.0"
DEFAULT_STATE_FILENAME: str = ".cross_org_sync_state.json"
DEFAULT_RECEIPT_FILENAME: str = ".cross_org_sync_receipt.json"

__all__ = [
    "DEFAULT_RECEIPT_FILENAME",
    "DEFAULT_STATE_FILENAME",
    "DEFAULT_TIMEOUT_SEC",
    "DEFAULT_USER_AGENT",
    "CatalogSource",
    "CrossOrgSyncConfig",
    "CrossOrgSyncReceipt",
    "RejectedEntry",
    "ShadowedEntry",
    "SkippedLocalEdit",
    "promote_synced_pack",
    "sync_cross_org_catalogs",
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_method(method: str) -> str:
    from fractalpus.depot.inbound_auto_refresh import _validate_readonly_method

    return _validate_readonly_method(method)


def _get_default_fetcher() -> Callable[..., tuple[int, dict[str, str], bytes]]:
    from fractalpus.depot.inbound_auto_refresh import fetch_readonly_url

    return fetch_readonly_url


def _decode_public_key(raw: bytes | str) -> bytes:
    if isinstance(raw, bytes):
        return raw
    cleaned = str(raw).strip()
    try:
        return bytes.fromhex(cleaned)
    except ValueError:
        return base64.b64decode(cleaned, validate=True)


def _resolve_public_key(
    *,
    explicit_key: bytes | str | None,
    trusted_keys: Mapping[str, bytes | str] | None,
    signer: str | None,
    key_id: str | None,
) -> bytes | None:
    if explicit_key is not None:
        return _decode_public_key(explicit_key)
    if trusted_keys:
        for candidate in (key_id, signer, "default"):
            if candidate and candidate in trusted_keys:
                return _decode_public_key(trusted_keys[candidate])
    return None


def _safe_relative_path(uri: str, rel_path: str | None) -> Path:
    if rel_path:
        candidate = Path(rel_path)
    else:
        parsed = urllib.parse.urlparse(uri)
        raw_part = f"{parsed.netloc}/{parsed.path.lstrip('/')}".strip("/")
        candidate = Path(raw_part)
    if candidate.is_absolute() or ".." in candidate.parts or not candidate.parts:
        raise ValueError(f"Unsafe target relative path for URI {uri!r}: {candidate!r}")
    return candidate


def _extract_content_bytes(entry: Mapping[str, Any]) -> bytes:
    if isinstance(entry.get("content_b64"), str):
        return base64.b64decode(entry["content_b64"], validate=True)
    raw = entry.get("content")
    if raw is None:
        raw = entry.get("payload_content")
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, str):
        return raw.encode("utf-8")
    raise ValueError("Catalog entry missing content/payload_content/content_b64")


@dataclass(frozen=True)
class CatalogSource:
    """Single ordered federated org catalog source."""

    org_id: str
    catalog_url: str
    trusted_keys: Mapping[str, bytes | str] | None = None
    public_key: bytes | str | None = None
    krl: Any | None = None
    enabled: bool = True


@dataclass(frozen=True)
class CrossOrgSyncConfig:
    """Configuration for cross-org federated SmartScript discovery sync."""

    catalogs: tuple[CatalogSource, ...]
    target_dir: Path
    receipt_path: Path | None = None
    state_path: Path | None = None
    trusted_keys: Mapping[str, bytes | str] | None = None
    public_key: bytes | str | None = None
    krl: Any | None = None
    trust_policy: TrustChainPolicy | None = None
    force: bool = False
    method: str = "GET"
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    user_agent: str = DEFAULT_USER_AGENT
    pqc_strict: bool = True

    def __post_init__(self) -> None:
        _validate_method(self.method)
        object.__setattr__(self, "target_dir", Path(self.target_dir))
        if self.receipt_path is not None:
            object.__setattr__(self, "receipt_path", Path(self.receipt_path))
        if self.state_path is not None:
            object.__setattr__(self, "state_path", Path(self.state_path))


@dataclass(frozen=True)
class ShadowedEntry:
    """Record of a URI shadowed by an earlier catalog in precedence order."""

    uri: str
    winning_org: str
    winning_catalog_url: str
    shadowed_org: str
    shadowed_catalog_url: str

    def to_dict(self) -> dict[str, str]:
        return {
            "uri": self.uri,
            "winning_org": self.winning_org,
            "winning_catalog_url": self.winning_catalog_url,
            "shadowed_org": self.shadowed_org,
            "shadowed_catalog_url": self.shadowed_catalog_url,
        }


@dataclass(frozen=True)
class SkippedLocalEdit:
    """Record of a locally customized file preserved without clobbering."""

    uri: str
    target_path: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "uri": self.uri,
            "target_path": self.target_path,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RejectedEntry:
    """Record of a catalog entry rejected fail-closed before staging."""

    uri: str
    org_id: str
    reason: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "uri": self.uri,
            "org_id": self.org_id,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CrossOrgSyncReceipt:
    """Atomic receipt summarizing a cross-org federated discovery sync."""

    ok: bool
    status: str
    catalogs_checked: int
    catalogs_not_modified: int
    staged_uris: tuple[str, ...] = ()
    shadowed_uris: tuple[ShadowedEntry, ...] = ()
    skipped_local_edits: tuple[SkippedLocalEdit, ...] = ()
    rejected_entries: tuple[RejectedEntry, ...] = ()
    errors: tuple[str, ...] = ()
    receipt_path: str | None = None
    checked_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "catalogs_checked": self.catalogs_checked,
            "catalogs_not_modified": self.catalogs_not_modified,
            "staged_uris": list(self.staged_uris),
            "shadowed_uris": [item.to_dict() for item in self.shadowed_uris],
            "skipped_local_edits": [item.to_dict() for item in self.skipped_local_edits],
            "rejected_entries": [item.to_dict() for item in self.rejected_entries],
            "errors": list(self.errors),
            "receipt_path": self.receipt_path,
            "checked_at": self.checked_at,
        }


def _load_state(state_path: Path) -> tuple[dict[str, str], dict[str, str]]:
    if not state_path.is_file():
        return {}, {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}, {}
    if not isinstance(raw, Mapping):
        return {}, {}
    etags_raw = raw.get("catalog_etags")
    hashes_raw = raw.get("synced_hashes")
    etags = (
        {str(k): str(v) for k, v in etags_raw.items()}
        if isinstance(etags_raw, Mapping)
        else {}
    )
    hashes = (
        {str(k): str(v) for k, v in hashes_raw.items()}
        if isinstance(hashes_raw, Mapping)
        else {}
    )
    return etags, hashes


def _check_krl(
    krl_source: Any | None,
    *,
    key_id: str | None,
    signer: str | None,
    policy: TrustChainPolicy | None,
) -> tuple[bool, str, str]:
    if krl_source is None:
        return True, "ok", ""
    try:
        snapshot: KRLSnapshot = parse_krl_snapshot(krl_source)
    except (TypeError, ValueError, OSError) as exc:
        return False, "krl_invalid", f"Failed to parse KRL snapshot: {exc}"

    krl_ok, krl_reason = verify_krl_snapshot(
        snapshot,
        secret=policy.krl_secret if policy else None,
        trusted_keys=policy.krl_trusted_keys if policy else None,
        require_signature=bool(policy.require_signed_krl) if policy else False,
    )
    if not krl_ok:
        return False, krl_reason, f"KRL verification failed: {krl_reason}"

    for candidate in (key_id, signer):
        if candidate and candidate in snapshot.revoked_key_ids:
            return False, "key_revoked", f"Signing key {candidate!r} is revoked in KRL"

    return True, "ok", ""


def _verify_entry_pqc_and_krl(
    entry: Mapping[str, Any],
    content_bytes: bytes,
    *,
    catalog: CatalogSource,
    config: CrossOrgSyncConfig,
) -> tuple[bool, str, str]:
    expected_sha = entry.get("sha256")
    actual_sha = hashlib.sha256(content_bytes).hexdigest()
    if isinstance(expected_sha, str) and expected_sha.strip():
        norm_expected = expected_sha.strip().lower().removeprefix("sha256:")
        if not hmac.compare_digest(actual_sha, norm_expected):
            return False, "sha256_mismatch", "Content SHA-256 digest mismatch"

    raw_sig = entry.get("signature")
    if raw_sig is None or (isinstance(raw_sig, str) and not raw_sig.strip()):
        return False, "missing_signature", "PQC signature envelope is required"

    try:
        if isinstance(raw_sig, str):
            env = SignatureEnvelopeV2.from_json(raw_sig)
        elif isinstance(raw_sig, Mapping):
            env = SignatureEnvelopeV2.from_dict(dict(raw_sig))
        else:
            return False, "invalid_signature", "Unsupported signature envelope type"
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return False, "invalid_signature", f"Malformed PQC signature envelope: {exc}"

    effective_alg = str(entry.get("signature_alg") or env.alg or DEFAULT_PQC_ALG).strip().lower()
    if effective_alg not in BUILTIN_PQC_ALGS and config.pqc_strict:
        return False, "unsupported_signature_alg", f"Algorithm {effective_alg!r} blocked in pqc_strict mode"

    signer = str(entry.get("signer")).strip() if isinstance(entry.get("signer"), str) else None
    krl_source = catalog.krl if catalog.krl is not None else config.krl
    krl_ok, krl_reason, krl_detail = _check_krl(
        krl_source,
        key_id=env.key_id,
        signer=signer,
        policy=config.trust_policy,
    )
    if not krl_ok:
        return False, krl_reason, krl_detail

    merged_keys: dict[str, bytes | str] = {}
    if config.trusted_keys:
        merged_keys.update(config.trusted_keys)
    if catalog.trusted_keys:
        merged_keys.update(catalog.trusted_keys)
    explicit_pub = catalog.public_key if catalog.public_key is not None else config.public_key

    try:
        pub_bytes = _resolve_public_key(
            explicit_key=explicit_pub,
            trusted_keys=merged_keys or None,
            signer=signer,
            key_id=env.key_id,
        )
    except (ValueError, TypeError) as exc:
        return False, "invalid_public_key", f"Failed to decode public key: {exc}"

    if pub_bytes is None:
        return False, "missing_signing_key", "No trusted PQC public key found for signer/key_id"

    verdict = verify_envelope(env, pub_bytes, payload=content_bytes, pqc_strict=config.pqc_strict)
    if not verdict.ok:
        return False, verdict.error_code or "invalid_signature", verdict.detail or "PQC verification failed"

    return True, "ok", ""


def sync_cross_org_catalogs(
    config: CrossOrgSyncConfig,
    *,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
) -> CrossOrgSyncReceipt:
    """Discover, verify (PQC + KRL), and stage federated org roles/skills/smartscripts."""
    method = _validate_method(config.method)
    http_fetch = fetcher or _get_default_fetcher()
    checked_at = _now_iso()

    state_path = config.state_path or (config.target_dir / DEFAULT_STATE_FILENAME)
    receipt_path = config.receipt_path or (config.target_dir / DEFAULT_RECEIPT_FILENAME)
    catalog_etags, synced_hashes = _load_state(state_path)

    seen_uris: dict[str, CatalogSource] = {}
    staged_uris: list[str] = []
    shadowed_uris: list[ShadowedEntry] = []
    skipped_local_edits: list[SkippedLocalEdit] = []
    rejected_entries: list[RejectedEntry] = []
    errors: list[str] = []
    catalogs_checked = 0
    catalogs_not_modified = 0

    for catalog in config.catalogs:
        if not catalog.enabled:
            continue
        catalogs_checked += 1
        prev_etag = catalog_etags.get(catalog.catalog_url)

        try:
            status_code, headers, body = http_fetch(
                catalog.catalog_url,
                method=method,
                etag=prev_etag,
                timeout_sec=config.timeout_sec,
                user_agent=config.user_agent,
            )
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed per catalog
            errors.append(f"{catalog.org_id}: fetch failed: {exc}")
            continue

        new_etag = headers.get("etag") or prev_etag
        if status_code == 304:
            catalogs_not_modified += 1
            if new_etag:
                catalog_etags[catalog.catalog_url] = new_etag
            continue

        if status_code != 200:
            errors.append(f"{catalog.org_id}: HTTP {status_code}")
            continue

        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"{catalog.org_id}: invalid catalog JSON: {exc}")
            continue

        if not isinstance(parsed, Mapping):
            errors.append(f"{catalog.org_id}: catalog JSON must be an object")
            continue

        entries = parsed.get("entries")
        if entries is None:
            entries = parsed.get("packs")
        if not isinstance(entries, list):
            errors.append(f"{catalog.org_id}: catalog missing entries/packs list")
            continue

        catalog_had_failure = False
        for raw_entry in entries:
            if not isinstance(raw_entry, Mapping):
                catalog_had_failure = True
                rejected_entries.append(
                    RejectedEntry(uri="", org_id=catalog.org_id, reason="invalid_entry", detail="Entry must be an object")
                )
                continue

            uri = str(raw_entry.get("uri") or "").strip()
            if not uri:
                catalog_had_failure = True
                rejected_entries.append(
                    RejectedEntry(uri="", org_id=catalog.org_id, reason="missing_uri", detail="Entry missing uri")
                )
                continue

            winner = seen_uris.get(uri)
            if winner is not None:
                shadowed_uris.append(
                    ShadowedEntry(
                        uri=uri,
                        winning_org=winner.org_id,
                        winning_catalog_url=winner.catalog_url,
                        shadowed_org=catalog.org_id,
                        shadowed_catalog_url=catalog.catalog_url,
                    )
                )
                continue
            seen_uris[uri] = catalog

            try:
                content_bytes = _extract_content_bytes(raw_entry)
                rel_path = _safe_relative_path(uri, raw_entry.get("rel_path"))
            except (ValueError, TypeError) as exc:
                catalog_had_failure = True
                rejected_entries.append(
                    RejectedEntry(uri=uri, org_id=catalog.org_id, reason="invalid_entry", detail=str(exc))
                )
                continue

            ok, reason, detail = _verify_entry_pqc_and_krl(
                raw_entry,
                content_bytes,
                catalog=catalog,
                config=config,
            )
            if not ok:
                catalog_had_failure = True
                rejected_entries.append(
                    RejectedEntry(uri=uri, org_id=catalog.org_id, reason=reason, detail=detail)
                )
                continue

            target_root = config.target_dir.resolve()
            target_path = (target_root / rel_path).resolve()
            if target_root not in target_path.parents:
                catalog_had_failure = True
                rejected_entries.append(
                    RejectedEntry(
                        uri=uri,
                        org_id=catalog.org_id,
                        reason="path_traversal",
                        detail=f"Resolved path escapes target_dir: {rel_path}",
                    )
                )
                continue

            rel_key = rel_path.as_posix()
            new_sha = hashlib.sha256(content_bytes).hexdigest()

            if target_path.exists() and not config.force:
                current_sha = compute_sha256(target_path)
                if current_sha == new_sha:
                    continue
                recorded_sha = synced_hashes.get(rel_key)
                if recorded_sha is None:
                    skipped_local_edits.append(
                        SkippedLocalEdit(uri=uri, target_path=str(target_path), reason="preexisting_untracked")
                    )
                    continue
                if current_sha != recorded_sha:
                    skipped_local_edits.append(
                        SkippedLocalEdit(uri=uri, target_path=str(target_path), reason="local_modification")
                    )
                    continue

            atomic_write_bytes(target_path, content_bytes)
            synced_hashes[rel_key] = new_sha
            staged_uris.append(uri)

        if not catalog_had_failure and new_etag:
            catalog_etags[catalog.catalog_url] = new_etag

    if staged_uris or catalog_etags:
        atomic_write_json(
            state_path,
            {
                "catalog_etags": catalog_etags,
                "synced_hashes": synced_hashes,
                "last_checked_at": checked_at,
            },
        )

    has_failures = bool(errors or rejected_entries)
    if staged_uris and not has_failures:
        status = "updated"
        ok = True
    elif not staged_uris and not has_failures:
        status = "not_modified"
        ok = True
    elif staged_uris and has_failures:
        status = "partial"
        ok = False
    else:
        status = "failed"
        ok = False

    receipt = CrossOrgSyncReceipt(
        ok=ok,
        status=status,
        catalogs_checked=catalogs_checked,
        catalogs_not_modified=catalogs_not_modified,
        staged_uris=tuple(staged_uris),
        shadowed_uris=tuple(shadowed_uris),
        skipped_local_edits=tuple(skipped_local_edits),
        rejected_entries=tuple(rejected_entries),
        errors=tuple(errors),
        receipt_path=str(receipt_path),
        checked_at=checked_at,
    )
    atomic_write_json(receipt_path, receipt.to_dict())
    return receipt


def promote_synced_pack(
    candidate: PromotionCandidate,
    *,
    runner: Callable[[PromotionCandidate], ShadowRunResult | bool] | None = None,
    pqc_strict: bool = True,
    receipt_path: Path | str | None = None,
    skip_shadow: bool = False,
) -> PromotionReceipt:
    """Promote a synced catalog pack via the shadow verification orchestrator."""
    return promote_pack(
        candidate,
        runner=runner,
        pqc_strict=pqc_strict,
        receipt_path=receipt_path,
        skip_shadow=skip_shadow,
    )
