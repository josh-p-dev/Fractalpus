"""Fail-closed release asset bundle wheel/sdist & SHA-384 manifest parity verifier.

# cli-only-intentional: reason=hp3-9350-scoped-to-3-disjoint-files-wire-into-release-train-in-followup expiry=2027-02-01

Issue #9350 (Epic #9343 — Wave-30 Epic HP).

Pure Python 3.10+ stdlib ONLY (zero third-party runtime dependencies).
"""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    SHA384SUMS_FILENAME,
    _parse_checksum_file,
    hash_bytes,
    verify_digest,
)
from fractalpus.upgrade_cells.release_asset_bundle_verifier import (
    RELEASE_ASSET_EXTENSIONS,
    _normalize_rel_name,
    _resolve_safe_asset_path,
    verify_release_asset_bundle,
)

REASON_MISSING_WHEEL: Final[str] = "MISSING_WHEEL"
REASON_MISSING_SDIST: Final[str] = "MISSING_SDIST"
REASON_MISSING_MANIFEST: Final[str] = "MISSING_MANIFEST"
REASON_MALFORMED_MANIFEST: Final[str] = "MALFORMED_MANIFEST"
REASON_PATH_TRAVERSAL: Final[str] = "PATH_TRAVERSAL"
REASON_MISSING_ASSET: Final[str] = "MISSING_ASSET"
REASON_SHA384_MISMATCH: Final[str] = "SHA384_MISMATCH"
REASON_UNCATALOGUED_ASSET: Final[str] = "UNCATALOGUED_ASSET"
REASON_FULL_BUNDLE_VERIFICATION_FAILED: Final[str] = "FULL_BUNDLE_VERIFICATION_FAILED"
REASON_RECEIPT_TAMPERED: Final[str] = "RECEIPT_TAMPERED"

__all__ = [
    "REASON_FULL_BUNDLE_VERIFICATION_FAILED",
    "REASON_MALFORMED_MANIFEST",
    "REASON_MISSING_ASSET",
    "REASON_MISSING_MANIFEST",
    "REASON_MISSING_SDIST",
    "REASON_MISSING_WHEEL",
    "REASON_PATH_TRAVERSAL",
    "REASON_RECEIPT_TAMPERED",
    "REASON_SHA384_MISMATCH",
    "REASON_UNCATALOGUED_ASSET",
    "ReleaseBundlePqcParityInput",
    "ReleaseBundlePqcParityReceipt",
    "compute_parity_receipt_sha384",
    "verify_parity_receipt_integrity",
    "verify_release_bundle_pqc_parity",
]


@dataclass(frozen=True)
class ReleaseBundlePqcParityInput:
    """Input specification for wheel/sdist & SHA-384 manifest parity verification."""

    bundle_dir: Path | str
    manifest_path: Path | str | None = None
    public_key: bytes | None = None
    sbom_path: Path | str | None = None
    signature_bundle_path: Path | str | None = None
    expected_assets: tuple[str, ...] | None = None
    pqc_strict: bool = True
    repo_name: str | None = None
    release_tag: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize input metadata without exposing raw public key bytes."""
        return {
            "bundle_dir": str(self.bundle_dir),
            "manifest_path": str(self.manifest_path) if self.manifest_path is not None else None,
            "public_key_len": len(self.public_key) if self.public_key is not None else 0,
            "sbom_path": str(self.sbom_path) if self.sbom_path is not None else None,
            "signature_bundle_path": (
                str(self.signature_bundle_path)
                if self.signature_bundle_path is not None
                else None
            ),
            "expected_assets": (
                list(self.expected_assets) if self.expected_assets is not None else None
            ),
            "pqc_strict": self.pqc_strict,
            "repo_name": self.repo_name,
            "release_tag": self.release_tag,
        }


@dataclass(frozen=True)
class ReleaseBundlePqcParityReceipt:
    """Deterministic, tamper-evident receipt for wheel/sdist parity verification."""

    verified: bool
    reason_codes: tuple[str, ...]
    wheel_assets: tuple[str, ...]
    sdist_assets: tuple[str, ...]
    verified_assets: tuple[str, ...]
    manifest_sha384: str | None
    parity_receipt_sha384: str
    full_bundle_verified: bool | None
    full_bundle_reason_codes: tuple[str, ...]
    full_bundle_digest_sha384: str | None
    checked_at_utc: str
    repo_name: str | None = None
    release_tag: str | None = None

    def __bool__(self) -> bool:
        return self.verified

    def to_dict(self) -> dict[str, Any]:
        """Serialize verification receipt to a JSON-friendly dictionary."""
        return {
            "verified": self.verified,
            "reason_codes": list(self.reason_codes),
            "wheel_assets": list(self.wheel_assets),
            "sdist_assets": list(self.sdist_assets),
            "verified_assets": list(self.verified_assets),
            "manifest_sha384": self.manifest_sha384,
            "parity_receipt_sha384": self.parity_receipt_sha384,
            "full_bundle_verified": self.full_bundle_verified,
            "full_bundle_reason_codes": list(self.full_bundle_reason_codes),
            "full_bundle_digest_sha384": self.full_bundle_digest_sha384,
            "checked_at_utc": self.checked_at_utc,
            "repo_name": self.repo_name,
            "release_tag": self.release_tag,
        }


def _canonical_receipt_payload(
    receipt_or_dict: ReleaseBundlePqcParityReceipt | dict[str, Any],
) -> dict[str, Any]:
    """Extract all receipt fields excluding ``parity_receipt_sha384``."""
    raw = (
        receipt_or_dict.to_dict()
        if isinstance(receipt_or_dict, ReleaseBundlePqcParityReceipt)
        else dict(receipt_or_dict)
    )
    raw.pop("parity_receipt_sha384", None)
    return raw


def compute_parity_receipt_sha384(
    receipt_or_dict: ReleaseBundlePqcParityReceipt | dict[str, Any],
) -> str:
    """Compute canonical SHA-384 over deterministic sorted-keys JSON receipt payload."""
    payload = _canonical_receipt_payload(receipt_or_dict)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hash_bytes(encoded, alg=DEFAULT_DIGEST_ALG)


def verify_parity_receipt_integrity(
    receipt: ReleaseBundlePqcParityReceipt | dict[str, Any],
) -> bool:
    """Recompute canonical SHA-384 and compare in constant time via ``hmac.compare_digest``."""
    if isinstance(receipt, ReleaseBundlePqcParityReceipt):
        recorded = receipt.parity_receipt_sha384
    elif isinstance(receipt, dict):
        recorded = receipt.get("parity_receipt_sha384")
    else:
        return False

    if not isinstance(recorded, str) or not recorded:
        return False

    try:
        expected = compute_parity_receipt_sha384(receipt)
    except (TypeError, ValueError):
        return False

    return hmac.compare_digest(expected.lower(), recorded.strip().lower())


def verify_release_bundle_pqc_parity(
    bundle_input: ReleaseBundlePqcParityInput | Path | str,
    *,
    manifest_path: Path | str | None = None,
    public_key: bytes | None = None,
    sbom_path: Path | str | None = None,
    signature_bundle_path: Path | str | None = None,
    expected_assets: tuple[str, ...] | None = None,
    pqc_strict: bool = True,
    repo_name: str | None = None,
    release_tag: str | None = None,
) -> ReleaseBundlePqcParityReceipt:
    """Verify wheel/sdist completeness, SHA-384 manifest parity, and optional full bundle."""
    if isinstance(bundle_input, ReleaseBundlePqcParityInput):
        bundle_root = Path(bundle_input.bundle_dir)
        effective_manifest = (
            Path(manifest_path)
            if manifest_path is not None
            else (
                Path(bundle_input.manifest_path)
                if bundle_input.manifest_path is not None
                else bundle_root / SHA384SUMS_FILENAME
            )
        )
        effective_pk = public_key if public_key is not None else bundle_input.public_key
        effective_sbom = sbom_path if sbom_path is not None else bundle_input.sbom_path
        effective_sig = (
            signature_bundle_path
            if signature_bundle_path is not None
            else bundle_input.signature_bundle_path
        )
        effective_expected = (
            expected_assets if expected_assets is not None else bundle_input.expected_assets
        )
        effective_pqc_strict = bundle_input.pqc_strict and pqc_strict
        effective_repo = repo_name if repo_name is not None else bundle_input.repo_name
        effective_tag = release_tag if release_tag is not None else bundle_input.release_tag
    else:
        bundle_root = Path(bundle_input)
        effective_manifest = (
            Path(manifest_path)
            if manifest_path is not None
            else bundle_root / SHA384SUMS_FILENAME
        )
        effective_pk = public_key
        effective_sbom = sbom_path
        effective_sig = signature_bundle_path
        effective_expected = expected_assets
        effective_pqc_strict = pqc_strict
        effective_repo = repo_name
        effective_tag = release_tag

    reasons: set[str] = set()
    catalogued: dict[str, str] = {}
    verified_assets: list[str] = []
    manifest_sha384: str | None = None

    if not effective_manifest.is_file():
        reasons.add(REASON_MISSING_MANIFEST)
    else:
        try:
            manifest_bytes = effective_manifest.read_bytes()
            manifest_sha384 = hash_bytes(manifest_bytes, alg=DEFAULT_DIGEST_ALG)
        except OSError:
            reasons.add(REASON_MALFORMED_MANIFEST)

        raw_entries, parse_errors = _parse_checksum_file(effective_manifest, DEFAULT_DIGEST_ALG)
        if parse_errors:
            reasons.add(REASON_MALFORMED_MANIFEST)

        for rel_name, expected_hex in raw_entries.items():
            safe_path = _resolve_safe_asset_path(bundle_root, rel_name)
            if safe_path is None:
                reasons.add(REASON_PATH_TRAVERSAL)
                continue

            norm_name = _normalize_rel_name(rel_name)
            catalogued[norm_name] = expected_hex

            if not safe_path.is_file():
                reasons.add(REASON_MISSING_ASSET)
                continue

            try:
                asset_bytes = safe_path.read_bytes()
            except OSError:
                reasons.add(REASON_MISSING_ASSET)
                continue

            digest_result = verify_digest(asset_bytes, expected_hex, alg=DEFAULT_DIGEST_ALG)
            if not digest_result.ok:
                reasons.add(REASON_SHA384_MISMATCH)
                continue

            verified_assets.append(norm_name)

    if effective_expected is not None:
        for expected_name in effective_expected:
            safe_expected = _resolve_safe_asset_path(bundle_root, expected_name)
            if safe_expected is None:
                reasons.add(REASON_PATH_TRAVERSAL)
                continue
            if _normalize_rel_name(expected_name) not in catalogued:
                reasons.add(REASON_MISSING_ASSET)

    skip_paths_list = [effective_manifest.resolve()]
    if effective_sbom is not None:
        skip_paths_list.append(Path(effective_sbom).resolve())
    if effective_sig is not None:
        skip_paths_list.append(Path(effective_sig).resolve())
    skip_paths = frozenset(skip_paths_list)

    if bundle_root.is_dir():
        try:
            resolved_root = bundle_root.resolve()
            for candidate in bundle_root.rglob("*"):
                if candidate.is_dir():
                    continue
                resolved_candidate = candidate.resolve()
                if resolved_candidate in skip_paths:
                    continue
                if not candidate.name.lower().endswith(RELEASE_ASSET_EXTENSIONS):
                    continue
                try:
                    rel_posix = resolved_candidate.relative_to(resolved_root).as_posix()
                except ValueError:
                    rel_posix = candidate.relative_to(bundle_root).as_posix()
                if rel_posix not in catalogued:
                    reasons.add(REASON_UNCATALOGUED_ASSET)
        except OSError:
            reasons.add(REASON_MALFORMED_MANIFEST)

    sorted_verified = tuple(sorted(verified_assets))
    wheel_assets = tuple(name for name in sorted_verified if name.lower().endswith(".whl"))
    sdist_assets = tuple(name for name in sorted_verified if name.lower().endswith(".tar.gz"))

    if not wheel_assets:
        reasons.add(REASON_MISSING_WHEEL)
    if not sdist_assets:
        reasons.add(REASON_MISSING_SDIST)

    full_bundle_verified: bool | None = None
    full_bundle_reason_codes: tuple[str, ...] = ()
    full_bundle_digest_sha384: str | None = None

    should_run_full_bundle = (
        effective_pk is not None or effective_sbom is not None or effective_sig is not None
    )
    if should_run_full_bundle:
        full_receipt = verify_release_asset_bundle(
            bundle_root,
            public_key=effective_pk,
            manifest_path=effective_manifest,
            sbom_path=effective_sbom,
            signature_bundle_path=effective_sig,
            expected_assets=effective_expected,
            pqc_strict=effective_pqc_strict,
            repo_name=effective_repo,
            release_tag=effective_tag,
        )
        full_bundle_verified = full_receipt.verified
        full_bundle_reason_codes = full_receipt.reason_codes
        full_bundle_digest_sha384 = full_receipt.bundle_digest_sha384
        if not full_receipt.verified:
            reasons.add(REASON_FULL_BUNDLE_VERIFICATION_FAILED)
            reasons.update(full_receipt.reason_codes)

    reason_codes = tuple(sorted(reasons))
    checked_at_utc = datetime.now(timezone.utc).isoformat()
    provisional_payload = {
        "verified": len(reason_codes) == 0,
        "reason_codes": list(reason_codes),
        "wheel_assets": list(wheel_assets),
        "sdist_assets": list(sdist_assets),
        "verified_assets": list(sorted_verified),
        "manifest_sha384": manifest_sha384,
        "full_bundle_verified": full_bundle_verified,
        "full_bundle_reason_codes": list(full_bundle_reason_codes),
        "full_bundle_digest_sha384": full_bundle_digest_sha384,
        "checked_at_utc": checked_at_utc,
        "repo_name": effective_repo,
        "release_tag": effective_tag,
    }
    parity_receipt_sha384 = compute_parity_receipt_sha384(provisional_payload)

    return ReleaseBundlePqcParityReceipt(
        verified=len(reason_codes) == 0,
        reason_codes=reason_codes,
        wheel_assets=wheel_assets,
        sdist_assets=sdist_assets,
        verified_assets=sorted_verified,
        manifest_sha384=manifest_sha384,
        parity_receipt_sha384=parity_receipt_sha384,
        full_bundle_verified=full_bundle_verified,
        full_bundle_reason_codes=full_bundle_reason_codes,
        full_bundle_digest_sha384=full_bundle_digest_sha384,
        checked_at_utc=checked_at_utc,
        repo_name=effective_repo,
        release_tag=effective_tag,
    )
