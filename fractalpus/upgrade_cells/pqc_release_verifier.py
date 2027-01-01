"""PQC-first (SLH-DSA + SHA-384) pre-activation release artifact verifier.

# cli-only-intentional: reason=dl1-8574-scoped-to-3-files-wire-into-release-train-in-followup expiry=2027-02-01

Pure Python 3.11+ stdlib ONLY.

Verifies paired ``SHA384SUMS.txt`` digests and ``SignatureEnvelopeV2``
(NIST FIPS 205 ``SLH-DSA`` by default, or registered FIPS 204 ``ML-DSA-87``
backend) signatures before atomic release slot activation.

All failure paths fail closed.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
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
    KeyPair,
    SignatureEnvelopeV2,
    sign_envelope,
    verify_envelope,
)
from fractalpus.upgrade_cells.release_asset_bundle_verifier import (
    ReleaseAssetBundleInput,
    ReleaseBundleVerificationReceipt,
    verify_release_asset_bundle,
)

SHA384SUMS_SIG_FILENAME: Final[str] = f"{SHA384SUMS_FILENAME}.sig.json"

ERR_MISSING_MANIFEST: Final[str] = "MISSING_MANIFEST"
ERR_MALFORMED_MANIFEST: Final[str] = "MALFORMED_MANIFEST"
ERR_MISSING_ENVELOPE: Final[str] = "MISSING_ENVELOPE"
ERR_MISSING_ARTIFACT: Final[str] = "MISSING_ARTIFACT"
ERR_DIGEST_MISMATCH: Final[str] = "DIGEST_MISMATCH"
ERR_INVALID_TARGET_PATH: Final[str] = "INVALID_TARGET_PATH"


@dataclass(frozen=True, slots=True)
class ReleaseVerifyResult:
    """Structured fail-closed result of PQC release artifact verification."""

    ok: bool
    error_code: str | None
    message: str
    verified_artifacts: tuple[str, ...] = ()
    alg: str | None = None
    digest_alg: str = DEFAULT_DIGEST_ALG

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error_code": self.error_code,
            "message": self.message,
            "verified_artifacts": list(self.verified_artifacts),
            "alg": self.alg,
            "digest_alg": self.digest_alg,
        }


def _resolve_artifact_path(bundle_root: Path, rel_name: str) -> Path | None:
    """Resolve *rel_name* strictly inside *bundle_root*, rejecting escapes."""
    if not rel_name or rel_name.startswith(("/", "\\")):
        return None
    root_resolved = bundle_root.resolve()
    candidate = (bundle_root / rel_name).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    return candidate


def sign_pqc_release_bundle(
    bundle_dir: Path | str,
    keypair: KeyPair,
    *,
    artifacts: Iterable[Path | str] | None = None,
    alg: str | None = None,
    pqc_strict: bool = True,
    deterministic: bool = False,
) -> tuple[Path, Path, SignatureEnvelopeV2]:
    """Generate ``SHA384SUMS.txt`` and signed ``SHA384SUMS.txt.sig.json`` for *bundle_dir*.

    When *artifacts* is omitted, hashes all regular files directly inside *bundle_dir*
    excluding ``SHA384SUMS.txt`` and ``SHA384SUMS.txt.sig.json``.
    """
    root = Path(bundle_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Release bundle directory not found: {root}")

    root_resolved = root.resolve()
    excluded = {SHA384SUMS_FILENAME, SHA384SUMS_SIG_FILENAME}

    target_paths: list[Path]
    if artifacts is None:
        target_paths = sorted(
            p for p in root.iterdir() if p.is_file() and p.name not in excluded
        )
    else:
        target_paths = [Path(p) for p in artifacts]

    if not target_paths:
        raise ValueError(f"No release artifacts found to sign in {root}")

    digests: dict[str, str] = {}
    for file_path in target_paths:
        resolved = file_path.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Release artifact not found: {file_path}")
        rel_name = resolved.relative_to(root_resolved).as_posix()
        digests[rel_name] = hash_bytes(resolved.read_bytes(), alg=DEFAULT_DIGEST_ALG)

    ordered_names = sorted(digests.keys())
    manifest_text = "".join(f"{digests[name]}  {name}\n" for name in ordered_names)
    manifest_bytes = manifest_text.encode("utf-8")

    manifest_path = root / SHA384SUMS_FILENAME
    manifest_path.write_bytes(manifest_bytes)

    envelope = sign_envelope(
        manifest_bytes,
        keypair,
        alg=alg,
        pqc_strict=pqc_strict,
        deterministic=deterministic,
    )
    sig_path = root / SHA384SUMS_SIG_FILENAME
    sig_path.write_text(envelope.to_json(indent=2), encoding="utf-8", newline="\n")
    return manifest_path, sig_path, envelope


def verify_pqc_release_bundle(
    bundle_dir: Path | str,
    public_key: bytes,
    *,
    manifest_path: Path | str | None = None,
    envelope_path: Path | str | None = None,
    pqc_strict: bool = True,
) -> ReleaseVerifyResult:
    """Verify ``SHA384SUMS.txt``, its ``SignatureEnvelopeV2``, and all listed artifacts."""
    root = Path(bundle_dir)
    if not root.is_dir():
        return ReleaseVerifyResult(
            ok=False,
            error_code=ERR_MISSING_MANIFEST,
            message=f"Release bundle directory not found: {root}",
        )

    m_path = Path(manifest_path) if manifest_path is not None else root / SHA384SUMS_FILENAME
    if not m_path.is_file():
        return ReleaseVerifyResult(
            ok=False,
            error_code=ERR_MISSING_MANIFEST,
            message=f"Missing checksum manifest: {m_path.name}",
        )

    s_path = Path(envelope_path) if envelope_path is not None else root / SHA384SUMS_SIG_FILENAME
    if not s_path.is_file():
        return ReleaseVerifyResult(
            ok=False,
            error_code=ERR_MISSING_ENVELOPE,
            message=f"Missing signature envelope: {s_path.name}",
        )

    try:
        manifest_bytes = m_path.read_bytes()
    except OSError as exc:
        return ReleaseVerifyResult(
            ok=False,
            error_code=ERR_MALFORMED_MANIFEST,
            message=f"Failed to read checksum manifest: {exc}",
        )

    try:
        env_raw = s_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return ReleaseVerifyResult(
            ok=False,
            error_code=ERR_MALFORMED_ENVELOPE,
            message=f"Failed to read signature envelope: {exc}",
        )

    sig_result = verify_envelope(
        env_raw,
        public_key,
        payload=manifest_bytes,
        pqc_strict=pqc_strict,
    )
    if not sig_result.ok:
        error_code = sig_result.error_code or ERR_MALFORMED_ENVELOPE
        if error_code == ERR_DEPRECATED_ALG_BLOCKED:
            message = sig_result.detail or f"Deprecated algorithm blocked: {sig_result.alg}"
        else:
            message = sig_result.detail or f"Envelope verification failed ({error_code})"
        return ReleaseVerifyResult(
            ok=False,
            error_code=error_code,
            message=message,
            alg=sig_result.alg,
        )

    entries, parse_errors = _parse_checksum_file(m_path, DEFAULT_DIGEST_ALG)
    if parse_errors or not entries:
        return ReleaseVerifyResult(
            ok=False,
            error_code=ERR_MALFORMED_MANIFEST,
            message="; ".join(parse_errors) if parse_errors else "Empty checksum manifest",
            alg=sig_result.alg,
        )

    verified: list[str] = []
    for rel_name in sorted(entries.keys()):
        target = _resolve_artifact_path(root, rel_name)
        if target is None:
            return ReleaseVerifyResult(
                ok=False,
                error_code=ERR_INVALID_TARGET_PATH,
                message=f"Invalid artifact path in manifest: {rel_name}",
                verified_artifacts=tuple(verified),
                alg=sig_result.alg,
            )
        if not target.is_file():
            return ReleaseVerifyResult(
                ok=False,
                error_code=ERR_MISSING_ARTIFACT,
                message=f"Missing artifact listed in manifest: {rel_name}",
                verified_artifacts=tuple(verified),
                alg=sig_result.alg,
            )
        digest_res = verify_digest(
            target.read_bytes(),
            entries[rel_name],
            alg=DEFAULT_DIGEST_ALG,
        )
        if not digest_res.ok:
            return ReleaseVerifyResult(
                ok=False,
                error_code=ERR_DIGEST_MISMATCH,
                message=f"{rel_name}: {digest_res.reason}",
                verified_artifacts=tuple(verified),
                alg=sig_result.alg,
            )
        verified.append(rel_name)

    return ReleaseVerifyResult(
        ok=True,
        error_code=None,
        message="ok",
        verified_artifacts=tuple(verified),
        alg=sig_result.alg,
        digest_alg=DEFAULT_DIGEST_ALG,
    )


def verify_release_artifact_pre_activation(
    artifact_or_bundle: Path | str,
    public_key: bytes,
    *,
    bundle_dir: Path | str | None = None,
    manifest_path: Path | str | None = None,
    envelope_path: Path | str | None = None,
    pqc_strict: bool = True,
) -> ReleaseVerifyResult:
    """Pre-activation gate verifying a bundle directory or specific artifact before slot swap."""
    target = Path(artifact_or_bundle)
    if target.is_dir():
        return verify_pqc_release_bundle(
            target,
            public_key,
            manifest_path=manifest_path,
            envelope_path=envelope_path,
            pqc_strict=pqc_strict,
        )

    root = Path(bundle_dir) if bundle_dir is not None else target.parent
    result = verify_pqc_release_bundle(
        root,
        public_key,
        manifest_path=manifest_path,
        envelope_path=envelope_path,
        pqc_strict=pqc_strict,
    )
    if not result.ok:
        return result

    try:
        rel_name = target.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return ReleaseVerifyResult(
            ok=False,
            error_code=ERR_INVALID_TARGET_PATH,
            message=f"Target artifact {target} is outside bundle directory {root}",
            alg=result.alg,
        )

    if rel_name not in result.verified_artifacts:
        return ReleaseVerifyResult(
            ok=False,
            error_code=ERR_MISSING_ARTIFACT,
            message=f"Artifact {rel_name} is not covered by verified {SHA384SUMS_FILENAME}",
            verified_artifacts=result.verified_artifacts,
            alg=result.alg,
        )

    return result


def verify_cross_repo_release_asset_bundle(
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
    """Verify a cross-repo release bundle (SHA-384 manifest + CycloneDX 1.5 SBOM + Cosign/PQC)."""
    return verify_release_asset_bundle(
        bundle_input,
        public_key=public_key,
        manifest_path=manifest_path,
        sbom_path=sbom_path,
        signature_bundle_path=signature_bundle_path,
        expected_assets=expected_assets,
        pqc_strict=pqc_strict,
        repo_name=repo_name,
        release_tag=release_tag,
    )
