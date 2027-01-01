"""Fail-closed release asset bundle verifier (Issue #9071, Epic #9065).

# cli-only-intentional: reason=fz3-9071-scoped-to-3-files-wire-into-release-train-in-followup expiry=2027-02-01

Pure Python 3.10+ stdlib ONLY (zero third-party runtime dependencies).

Verifies a release bundle across three mandatory pillars:
1. CNSA 2.0 SHA-384 manifest integrity (``SHA384SUMS.txt``) with path traversal
   rejection, missing asset detection, uncatalogued release asset detection, and
   constant-time digest verification.
2. CycloneDX 1.5 SBOM structure and component-to-asset SHA-384 hash binding.
3. Crypto-agile Cosign/PQC signature verification (``SignatureEnvelopeV2`` direct
   or combined bundle format) using ``fractalpus.security.pqc_crypto``.
"""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Final

from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    SHA384SUMS_FILENAME,
    _parse_checksum_file,
    hash_bytes,
    verify_digest,
)
from fractalpus.security.pqc_crypto import (
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_MALFORMED_ENVELOPE,
    verify_envelope,
)

DEFAULT_SBOM_FILENAME: Final[str] = "sbom.cdx.json"
DEFAULT_SIGNATURE_BUNDLE_FILENAME: Final[str] = f"{SHA384SUMS_FILENAME}.sig.json"
SUPPORTED_SBOM_FORMAT: Final[str] = "CycloneDX"
SUPPORTED_SBOM_SPEC_VERSION: Final[str] = "1.5"
RELEASE_ASSET_EXTENSIONS: Final[tuple[str, ...]] = (".whl", ".tar.gz", ".zip", ".tgz")

REASON_MISSING_MANIFEST: Final[str] = "MISSING_MANIFEST"
REASON_MALFORMED_MANIFEST: Final[str] = "MALFORMED_MANIFEST"
REASON_PATH_TRAVERSAL: Final[str] = "PATH_TRAVERSAL"
REASON_MISSING_ASSET: Final[str] = "MISSING_ASSET"
REASON_UNCATALOGUED_ASSET: Final[str] = "UNCATALOGUED_ASSET"
REASON_SHA384_MISMATCH: Final[str] = "SHA384_MISMATCH"
REASON_MISSING_SBOM: Final[str] = "MISSING_SBOM"
REASON_MALFORMED_SBOM: Final[str] = "MALFORMED_SBOM"
REASON_SBOM_FORMAT_INVALID: Final[str] = "SBOM_FORMAT_INVALID"
REASON_SBOM_SPEC_VERSION_INVALID: Final[str] = "SBOM_SPEC_VERSION_INVALID"
REASON_SBOM_COMPONENTS_INVALID: Final[str] = "SBOM_COMPONENTS_INVALID"
REASON_SBOM_COMPONENT_MISSING: Final[str] = "SBOM_COMPONENT_MISSING"
REASON_SBOM_HASH_MISMATCH: Final[str] = "SBOM_HASH_MISMATCH"
REASON_MISSING_SIGNATURE_BUNDLE: Final[str] = "MISSING_SIGNATURE_BUNDLE"
REASON_MALFORMED_SIGNATURE_BUNDLE: Final[str] = "MALFORMED_SIGNATURE_BUNDLE"
REASON_SIGNATURE_VERIFICATION_FAILED: Final[str] = "SIGNATURE_VERIFICATION_FAILED"
REASON_BUNDLE_DIGEST_MISMATCH: Final[str] = "BUNDLE_DIGEST_MISMATCH"
REASON_DEPRECATED_ALG_BLOCKED: Final[str] = ERR_DEPRECATED_ALG_BLOCKED

_SHA384_SBOM_ALG_NORMALIZED: Final[str] = "SHA384"

__all__ = [
    "DEFAULT_SBOM_FILENAME",
    "DEFAULT_SIGNATURE_BUNDLE_FILENAME",
    "REASON_BUNDLE_DIGEST_MISMATCH",
    "REASON_DEPRECATED_ALG_BLOCKED",
    "REASON_MALFORMED_MANIFEST",
    "REASON_MALFORMED_SBOM",
    "REASON_MALFORMED_SIGNATURE_BUNDLE",
    "REASON_MISSING_ASSET",
    "REASON_MISSING_MANIFEST",
    "REASON_MISSING_SBOM",
    "REASON_MISSING_SIGNATURE_BUNDLE",
    "REASON_PATH_TRAVERSAL",
    "REASON_SBOM_COMPONENTS_INVALID",
    "REASON_SBOM_COMPONENT_MISSING",
    "REASON_SBOM_FORMAT_INVALID",
    "REASON_SBOM_HASH_MISMATCH",
    "REASON_SBOM_SPEC_VERSION_INVALID",
    "REASON_SHA384_MISMATCH",
    "REASON_SIGNATURE_VERIFICATION_FAILED",
    "REASON_UNCATALOGUED_ASSET",
    "RELEASE_ASSET_EXTENSIONS",
    "SUPPORTED_SBOM_FORMAT",
    "SUPPORTED_SBOM_SPEC_VERSION",
    "ReleaseAssetBundleInput",
    "ReleaseBundleVerificationReceipt",
    "compute_bundle_digest_sha384",
    "verify_release_asset_bundle",
    "verify_release_asset_bundle_with_wheel_sdist_parity",
]


def compute_bundle_digest_sha384(manifest_bytes: bytes, sbom_bytes: bytes) -> str:
    """Compute the canonical SHA-384 bundle digest binding manifest and SBOM bytes."""
    manifest_digest = hash_bytes(manifest_bytes, alg=DEFAULT_DIGEST_ALG)
    sbom_digest = hash_bytes(sbom_bytes, alg=DEFAULT_DIGEST_ALG)
    material = f"fractalpus:release-bundle:v1:{manifest_digest}:{sbom_digest}".encode("ascii")
    return hash_bytes(material, alg=DEFAULT_DIGEST_ALG)


@dataclass(frozen=True)
class ReleaseAssetBundleInput:
    """Input specification for verifying a release asset bundle."""

    bundle_dir: Path | str
    public_key: bytes
    manifest_path: Path | str | None = None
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
            "public_key_len": len(self.public_key),
            "manifest_path": str(self.manifest_path) if self.manifest_path is not None else None,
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
class ReleaseBundleVerificationReceipt:
    """Deterministic verification receipt for a release asset bundle."""

    verified: bool
    reason_codes: tuple[str, ...]
    verified_assets: tuple[str, ...]
    sbom_spec_version: str | None
    bundle_digest_sha384: str | None
    checked_at_utc: str
    signature_alg: str | None = None
    repo_name: str | None = None
    release_tag: str | None = None

    def __bool__(self) -> bool:
        return self.verified

    def to_dict(self) -> dict[str, Any]:
        """Serialize verification receipt to a JSON-friendly dictionary."""
        return {
            "verified": self.verified,
            "reason_codes": list(self.reason_codes),
            "verified_assets": list(self.verified_assets),
            "sbom_spec_version": self.sbom_spec_version,
            "bundle_digest_sha384": self.bundle_digest_sha384,
            "checked_at_utc": self.checked_at_utc,
            "signature_alg": self.signature_alg,
            "repo_name": self.repo_name,
            "release_tag": self.release_tag,
        }


def _normalize_rel_name(rel_name: str) -> str:
    """Normalize a validated relative asset path to POSIX form."""
    return PurePosixPath(rel_name.replace("\\", "/")).as_posix()


def _resolve_safe_asset_path(bundle_root: Path, rel_name: str) -> Path | None:
    """Resolve *rel_name* inside *bundle_root*, rejecting traversal and escapes."""
    if not isinstance(rel_name, str) or not rel_name or "\x00" in rel_name:
        return None
    if rel_name.startswith(("/", "\\")):
        return None
    win_path = PureWindowsPath(rel_name)
    if win_path.drive or win_path.is_absolute():
        return None
    if len(rel_name) >= 2 and rel_name[1] == ":":
        return None
    if PurePosixPath(rel_name).is_absolute():
        return None
    parts = rel_name.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        return None

    try:
        resolved_root = bundle_root.resolve()
        candidate = bundle_root / rel_name
        resolved_candidate = candidate.resolve()
    except OSError:
        return None

    if resolved_candidate == resolved_root:
        return None
    if not resolved_candidate.is_relative_to(resolved_root):
        return None
    return resolved_candidate


def _component_matches_asset(component: dict[str, Any], rel_name: str, basename: str) -> bool:
    """Return True if a CycloneDX component references *rel_name* or *basename*."""
    name = component.get("name")
    if isinstance(name, str) and name in {rel_name, basename}:
        return True
    purl = component.get("purl")
    if isinstance(purl, str) and basename in purl:
        return True
    properties = component.get("properties")
    if isinstance(properties, list):
        for prop in properties:
            if isinstance(prop, dict):
                value = prop.get("value")
                if isinstance(value, str) and value in {rel_name, basename}:
                    return True
    return False


def _component_has_matching_sha384(component: dict[str, Any], expected_hex: str) -> bool:
    """Return True if a CycloneDX component carries a matching SHA-384 hash."""
    hashes = component.get("hashes")
    if not isinstance(hashes, list):
        return False
    expected_lower = expected_hex.lower()
    for hash_entry in hashes:
        if not isinstance(hash_entry, dict):
            continue
        alg = hash_entry.get("alg")
        content = hash_entry.get("content")
        if not isinstance(alg, str) or not isinstance(content, str):
            continue
        normalized_alg = alg.strip().upper().replace("-", "")
        if normalized_alg == _SHA384_SBOM_ALG_NORMALIZED and hmac.compare_digest(
            content.strip().lower(), expected_lower
        ):
            return True
    return False


def _verify_manifest_pillar(
    bundle_root: Path,
    manifest_path: Path,
    expected_assets: tuple[str, ...] | None,
    skip_paths: frozenset[Path],
    reasons: set[str],
) -> tuple[bytes | None, dict[str, str], list[str]]:
    """Verify SHA-384 manifest integrity and return ``(manifest_bytes, entries, verified)``."""
    if not manifest_path.is_file():
        reasons.add(REASON_MISSING_MANIFEST)
        return None, {}, []

    try:
        manifest_bytes = manifest_path.read_bytes()
    except OSError:
        reasons.add(REASON_MALFORMED_MANIFEST)
        return None, {}, []

    raw_entries, parse_errors = _parse_checksum_file(manifest_path, DEFAULT_DIGEST_ALG)
    if parse_errors:
        reasons.add(REASON_MALFORMED_MANIFEST)

    catalogued: dict[str, str] = {}
    verified_assets: list[str] = []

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

    if expected_assets is not None:
        for expected_name in expected_assets:
            safe_expected = _resolve_safe_asset_path(bundle_root, expected_name)
            if safe_expected is None:
                reasons.add(REASON_PATH_TRAVERSAL)
                continue
            if _normalize_rel_name(expected_name) not in catalogued:
                reasons.add(REASON_MISSING_ASSET)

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

    return manifest_bytes, catalogued, verified_assets


def _verify_sbom_pillar(
    sbom_path: Path,
    manifest_entries: dict[str, str],
    reasons: set[str],
) -> tuple[bytes | None, str | None]:
    """Verify CycloneDX 1.5 SBOM structure and component SHA-384 bindings."""
    if not sbom_path.is_file():
        reasons.add(REASON_MISSING_SBOM)
        return None, None

    try:
        sbom_bytes = sbom_path.read_bytes()
    except OSError:
        reasons.add(REASON_MALFORMED_SBOM)
        return None, None

    try:
        doc = json.loads(sbom_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        reasons.add(REASON_MALFORMED_SBOM)
        return sbom_bytes, None

    if not isinstance(doc, dict):
        reasons.add(REASON_MALFORMED_SBOM)
        return sbom_bytes, None

    raw_spec = doc.get("specVersion")
    sbom_spec_version = raw_spec if isinstance(raw_spec, str) else None

    if doc.get("bomFormat") != SUPPORTED_SBOM_FORMAT:
        reasons.add(REASON_SBOM_FORMAT_INVALID)
    if sbom_spec_version != SUPPORTED_SBOM_SPEC_VERSION:
        reasons.add(REASON_SBOM_SPEC_VERSION_INVALID)

    components = doc.get("components")
    if (
        not isinstance(components, list)
        or not components
        or not all(isinstance(comp, dict) for comp in components)
    ):
        reasons.add(REASON_SBOM_COMPONENTS_INVALID)
        return sbom_bytes, sbom_spec_version

    for rel_name, expected_hex in manifest_entries.items():
        basename = PurePosixPath(rel_name).name
        matching = [
            comp for comp in components if _component_matches_asset(comp, rel_name, basename)
        ]
        if not matching:
            reasons.add(REASON_SBOM_COMPONENT_MISSING)
            continue
        if not any(_component_has_matching_sha384(comp, expected_hex) for comp in matching):
            reasons.add(REASON_SBOM_HASH_MISMATCH)

    return sbom_bytes, sbom_spec_version


def _compare_optional_hex(doc: dict[str, Any], field: str, actual_hex: str | None) -> bool:
    """Return True if *field* is absent or matches *actual_hex* in constant time."""
    if field not in doc:
        return True
    expected = doc.get(field)
    if not isinstance(expected, str) or actual_hex is None:
        return False
    return hmac.compare_digest(expected.strip().lower(), actual_hex.lower())


def _verify_signature_pillar(
    sig_path: Path,
    public_key: bytes,
    manifest_bytes: bytes | None,
    sbom_bytes: bytes | None,
    bundle_digest: str | None,
    *,
    pqc_strict: bool,
    reasons: set[str],
) -> str | None:
    """Verify Cosign/PQC signature bundle (direct v2 envelope or combined bundle)."""
    if not sig_path.is_file():
        reasons.add(REASON_MISSING_SIGNATURE_BUNDLE)
        return None

    try:
        doc = json.loads(sig_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        reasons.add(REASON_MALFORMED_SIGNATURE_BUNDLE)
        return None

    if not isinstance(doc, dict):
        reasons.add(REASON_MALFORMED_SIGNATURE_BUNDLE)
        return None

    if "version" in doc and "signature_b64" in doc:
        envelope: Any = doc
        payload: bytes | None = manifest_bytes
    elif "envelope" in doc or "signature_envelope" in doc:
        envelope = doc["envelope"] if "envelope" in doc else doc["signature_envelope"]
        manifest_sha = (
            hash_bytes(manifest_bytes, alg=DEFAULT_DIGEST_ALG)
            if manifest_bytes is not None
            else None
        )
        sbom_sha = (
            hash_bytes(sbom_bytes, alg=DEFAULT_DIGEST_ALG) if sbom_bytes is not None else None
        )
        if not (
            _compare_optional_hex(doc, "manifest_sha384", manifest_sha)
            and _compare_optional_hex(doc, "sbom_sha384", sbom_sha)
            and _compare_optional_hex(doc, "bundle_digest_sha384", bundle_digest)
        ):
            reasons.add(REASON_BUNDLE_DIGEST_MISMATCH)
        if doc.get("payload_type") == "bundle_digest":
            payload = bundle_digest.encode("ascii") if bundle_digest is not None else None
        else:
            payload = manifest_bytes
    else:
        reasons.add(REASON_MALFORMED_SIGNATURE_BUNDLE)
        return None

    if payload is None:
        reasons.add(REASON_SIGNATURE_VERIFICATION_FAILED)
        return envelope.get("alg") if isinstance(envelope, dict) and isinstance(envelope.get("alg"), str) else None

    result = verify_envelope(envelope, public_key, payload=payload, pqc_strict=pqc_strict)
    signature_alg = result.alg if result.alg else None
    if not result.ok:
        if result.error_code == ERR_DEPRECATED_ALG_BLOCKED:
            reasons.add(REASON_DEPRECATED_ALG_BLOCKED)
        elif result.error_code == ERR_MALFORMED_ENVELOPE:
            reasons.add(REASON_MALFORMED_SIGNATURE_BUNDLE)
        else:
            reasons.add(REASON_SIGNATURE_VERIFICATION_FAILED)
    return signature_alg


def verify_release_asset_bundle(
    bundle_input: ReleaseAssetBundleInput | Path | str,
    public_key: bytes | None = None,
    *,
    manifest_path: Path | str | None = None,
    sbom_path: Path | str | None = None,
    signature_bundle_path: Path | str | None = None,
    expected_assets: tuple[str, ...] | None = None,
    pqc_strict: bool = True,
    repo_name: str | None = None,
    release_tag: str | None = None,
) -> ReleaseBundleVerificationReceipt:
    """Verify a release asset bundle fail-closed across manifest, SBOM, and signature."""
    if isinstance(bundle_input, ReleaseAssetBundleInput):
        bundle_root = Path(bundle_input.bundle_dir)
        effective_pk = public_key if public_key is not None else bundle_input.public_key
        effective_manifest = (
            Path(manifest_path)
            if manifest_path is not None
            else (
                Path(bundle_input.manifest_path)
                if bundle_input.manifest_path is not None
                else bundle_root / SHA384SUMS_FILENAME
            )
        )
        effective_sbom = (
            Path(sbom_path)
            if sbom_path is not None
            else (
                Path(bundle_input.sbom_path)
                if bundle_input.sbom_path is not None
                else bundle_root / DEFAULT_SBOM_FILENAME
            )
        )
        effective_sig = (
            Path(signature_bundle_path)
            if signature_bundle_path is not None
            else (
                Path(bundle_input.signature_bundle_path)
                if bundle_input.signature_bundle_path is not None
                else bundle_root / DEFAULT_SIGNATURE_BUNDLE_FILENAME
            )
        )
        effective_expected = (
            expected_assets if expected_assets is not None else bundle_input.expected_assets
        )
        effective_pqc_strict = bundle_input.pqc_strict and pqc_strict
        effective_repo = repo_name if repo_name is not None else bundle_input.repo_name
        effective_tag = release_tag if release_tag is not None else bundle_input.release_tag
    else:
        bundle_root = Path(bundle_input)
        effective_pk = public_key if public_key is not None else b""
        effective_manifest = (
            Path(manifest_path)
            if manifest_path is not None
            else bundle_root / SHA384SUMS_FILENAME
        )
        effective_sbom = (
            Path(sbom_path) if sbom_path is not None else bundle_root / DEFAULT_SBOM_FILENAME
        )
        effective_sig = (
            Path(signature_bundle_path)
            if signature_bundle_path is not None
            else bundle_root / DEFAULT_SIGNATURE_BUNDLE_FILENAME
        )
        effective_expected = expected_assets
        effective_pqc_strict = pqc_strict
        effective_repo = repo_name
        effective_tag = release_tag

    reasons: set[str] = set()
    skip_paths = frozenset(
        path.resolve()
        for path in (effective_manifest, effective_sbom, effective_sig)
    )

    manifest_bytes, manifest_entries, verified_assets = _verify_manifest_pillar(
        bundle_root,
        effective_manifest,
        effective_expected,
        skip_paths,
        reasons,
    )
    sbom_bytes, sbom_spec_version = _verify_sbom_pillar(
        effective_sbom,
        manifest_entries,
        reasons,
    )
    bundle_digest = (
        compute_bundle_digest_sha384(manifest_bytes, sbom_bytes)
        if manifest_bytes is not None and sbom_bytes is not None
        else None
    )
    signature_alg = _verify_signature_pillar(
        effective_sig,
        effective_pk,
        manifest_bytes,
        sbom_bytes,
        bundle_digest,
        pqc_strict=effective_pqc_strict,
        reasons=reasons,
    )

    reason_codes = tuple(sorted(reasons))
    return ReleaseBundleVerificationReceipt(
        verified=len(reason_codes) == 0,
        reason_codes=reason_codes,
        verified_assets=tuple(sorted(verified_assets)),
        sbom_spec_version=sbom_spec_version,
        bundle_digest_sha384=bundle_digest,
        checked_at_utc=datetime.now(timezone.utc).isoformat(),
        signature_alg=signature_alg,
        repo_name=effective_repo,
        release_tag=effective_tag,
    )


def verify_release_asset_bundle_with_wheel_sdist_parity(
    bundle_input: Any,
    *,
    manifest_path: Path | str | None = None,
    public_key: bytes | None = None,
    sbom_path: Path | str | None = None,
    signature_bundle_path: Path | str | None = None,
    expected_assets: tuple[str, ...] | None = None,
    pqc_strict: bool = True,
    repo_name: str | None = None,
    release_tag: str | None = None,
) -> Any:
    """Delegate wheel/sdist & SHA-384 manifest parity verification via lazy import."""
    from fractalpus.upgrade_cells.release_bundle_pqc_parity_verifier import (
        verify_release_bundle_pqc_parity,
    )

    return verify_release_bundle_pqc_parity(
        bundle_input,
        manifest_path=manifest_path,
        public_key=public_key,
        sbom_path=sbom_path,
        signature_bundle_path=signature_bundle_path,
        expected_assets=expected_assets,
        pqc_strict=pqc_strict,
        repo_name=repo_name,
        release_tag=release_tag,
    )
