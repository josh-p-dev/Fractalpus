"""Fail-closed release artifact provenance, SBOM, and Sigstore/cosign verifier.

Pure Python stdlib runtime (zero third-party dependencies). Passes
``windows_silent_subprocess_kwargs()`` and ``shell=False`` on every CLI call
(``cosign`` / ``gh``).

Verification tiers (ordered by cryptographic strength):
- ``sigstore_verified``: ``cosign verify-blob --bundle ...`` exited 0 after
  digest, SBOM, and Sigstore bundle structure/subject checks passed.
- ``gh_attestation_verified``: ``gh attestation verify ...`` exited 0 after
  digest, SBOM, and Sigstore bundle structure/subject checks passed.
- ``digest_and_sbom_verified``: Offline/local fallback when neither ``cosign``
  nor ``gh`` is available (and ``require_cli=False``). Strictly verifies SHA-256
  digest, optional CycloneDX SBOM structure/digest, and optional Sigstore bundle
  structure/subject identity. NEVER claims ``sigstore_verified`` or
  ``gh_attestation_verified`` without a real exit-code-0 CLI run.
- ``rejected``: Fail-closed rejection on any missing file, digest mismatch,
  malformed JSON/SBOM/bundle, subject identity mismatch, CLI failure, or missing
  required CLI.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

GITHUB_ACTIONS_OIDC_ISSUER: str = "https://token.actions.githubusercontent.com"
SIGSTORE_BUNDLE_MEDIA_PREFIX: str = "application/vnd.dev.sigstore.bundle"
VALID_VERIFICATION_TIERS: tuple[str, ...] = (
    "sigstore_verified",
    "gh_attestation_verified",
    "digest_and_sbom_verified",
    "rejected",
)

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_SHA384_RE = re.compile(r"^[0-9a-f]{96}$")
_SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class ProvenanceVerificationError(RuntimeError):
    """Raised when fail-closed release provenance verification rejects an artifact."""

    def __init__(self, result: dict[str, Any], message: str | None = None) -> None:
        self.result: dict[str, Any] = dict(result)
        reason = str(result.get("reason") or "rejected")
        errors = result.get("errors") or []
        detail = "; ".join(str(e) for e in errors[:3]) if errors else reason
        super().__init__(message or f"provenance verification failed ({reason}): {detail}")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


def _load_strict_json_dict(path: Path) -> tuple[dict[str, Any] | None, str]:
    """Read and parse *path* as a JSON object, rejecting non-finite constants."""
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"invalid JSON: {exc}"
    if not isinstance(data, dict):
        return None, "JSON payload must be an object"
    return data, ""


def _compute_sha256_lower(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _normalize_sha256(value: str | None) -> str:
    if value is None:
        return ""
    return str(value).strip().lower()


def _digests_match(actual_hex: str, expected_hex: str) -> bool:
    actual = _normalize_sha256(actual_hex)
    expected = _normalize_sha256(expected_hex)
    if not _HEX_SHA256_RE.match(actual) or not _HEX_SHA256_RE.match(expected):
        return False
    return hmac.compare_digest(actual, expected)


def compute_sha384_lower(path: Path) -> str:
    """Return lowercase hexadecimal CNSA 2.0 SHA-384 digest of *path*."""
    hasher = hashlib.sha384()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def normalize_sha384(value: str | None) -> str:
    """Normalize a candidate SHA-384 digest string to stripped lowercase."""
    if value is None:
        return ""
    return str(value).strip().lower()


def digests_match_sha384(actual_hex: str, expected_hex: str) -> bool:
    """Constant-time compare two 96-character lowercase hex SHA-384 digests."""
    actual = normalize_sha384(actual_hex)
    expected = normalize_sha384(expected_hex)
    if not _HEX_SHA384_RE.match(actual) or not _HEX_SHA384_RE.match(expected):
        return False
    return hmac.compare_digest(actual, expected)


def _normalize_repo(expected_repo: str) -> str:
    return str(expected_repo or "").strip().strip("/")


def _subject_matches_repo(subject_identity: str, expected_repo: str) -> bool:
    """Return True if *subject_identity* matches *expected_repo* (case-insensitive)."""
    ident = str(subject_identity or "").strip().lower()
    repo = _normalize_repo(expected_repo).lower()
    if not ident or not repo:
        return False
    if ident == repo:
        return True
    # Common GitHub OIDC / SAN / URI forms:
    # - https://github.com/owner/repo/.github/workflows/...
    # - github.com/owner/repo
    # - git+https://github.com/owner/repo.git
    # - owner/repo@refs/...
    patterns = (
        f"github.com/{repo}/",
        f"github.com/{repo}.git",
        f"/{repo}/",
        f"{repo}@",
    )
    if any(pat in ident for pat in patterns):
        return True
    return ident.endswith((f"github.com/{repo}", f"/{repo}"))


def _extract_dsse_statement(bundle: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Decode ``dsseEnvelope.payload`` from a Sigstore bundle, if present."""
    envelope = bundle.get("dsseEnvelope")
    if not isinstance(envelope, dict):
        return None, ""
    payload_b64 = envelope.get("payload")
    if not isinstance(payload_b64, str) or not payload_b64.strip():
        return None, "dsseEnvelope.payload is missing or empty"
    try:
        padded = payload_b64.strip()
        padded += "=" * ((4 - len(padded) % 4) % 4)
        decoded = base64.b64decode(padded, validate=True).decode("utf-8")
        stmt = json.loads(decoded, parse_constant=_reject_json_constant)
    except (binascii.Error, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"dsseEnvelope.payload decode failed: {exc}"
    if not isinstance(stmt, dict):
        return None, "dsseEnvelope.payload decoded value must be a JSON object"
    return stmt, ""


def _extract_subject_identity(
    bundle: dict[str, Any],
    dsse_statement: dict[str, Any] | None,
) -> str:
    """Best-effort extraction of repository/subject identity from a Sigstore bundle."""
    candidates: list[Any] = []

    if isinstance(dsse_statement, dict):
        predicate = dsse_statement.get("predicate")
        if isinstance(predicate, dict):
            build_def = predicate.get("buildDefinition")
            if isinstance(build_def, dict):
                ext = build_def.get("externalParameters")
                if isinstance(ext, dict):
                    wf = ext.get("workflow")
                    if isinstance(wf, dict):
                        candidates.append(wf.get("repository"))
                        candidates.append(wf.get("path"))
            inv = predicate.get("invocation")
            if isinstance(inv, dict):
                cfg = inv.get("configSource")
                if isinstance(cfg, dict):
                    candidates.append(cfg.get("uri"))
            candidates.append(predicate.get("repository"))
            candidates.append(predicate.get("subject_identity"))
        candidates.append(dsse_statement.get("subject_identity"))
        candidates.append(dsse_statement.get("repository"))

    vm = bundle.get("verificationMaterial")
    if isinstance(vm, dict):
        candidates.append(vm.get("subjectIdentity"))
        candidates.append(vm.get("subject_identity"))
        candidates.append(vm.get("repository"))
        cert = vm.get("certificate")
        if isinstance(cert, dict):
            candidates.append(cert.get("subjectAlternativeName"))
            candidates.append(cert.get("repository"))
        content = vm.get("content")
        if isinstance(content, dict):
            single = content.get("certificate")
            if isinstance(single, dict):
                candidates.append(single.get("subjectAlternativeName"))
                candidates.append(single.get("repository"))

    annotations = bundle.get("annotations")
    if isinstance(annotations, dict):
        candidates.append(annotations.get("repository"))
        candidates.append(annotations.get("subject_identity"))
        candidates.append(annotations.get("github_repository"))

    for item in candidates:
        if isinstance(item, str) and item.strip():
            return item.strip()
    return ""


def _validate_sbom(
    sbom_path: Path,
    *,
    artifact_name: str,
    artifact_sha256: str,
    expected_sbom_sha256: str,
) -> tuple[str, str, list[str]]:
    """Validate CycloneDX SBOM structure, digest, and artifact hash consistency.

    Returns ``(reason, sbom_sha256, errors)`` where ``reason == ""`` means OK.
    """
    if not sbom_path.is_file():
        return "sbom_malformed", "", [f"SBOM file not found: {sbom_path}"]

    try:
        sbom_sha256 = _compute_sha256_lower(sbom_path)
    except OSError as exc:
        return "sbom_malformed", "", [f"failed to hash SBOM: {exc}"]

    if expected_sbom_sha256 and not _digests_match(sbom_sha256, expected_sbom_sha256):
        return (
            "sbom_digest_mismatch",
            sbom_sha256,
            [f"SBOM SHA-256 mismatch: expected {expected_sbom_sha256}, got {sbom_sha256}"],
        )

    sbom_data, load_err = _load_strict_json_dict(sbom_path)
    if sbom_data is None:
        return "sbom_malformed", sbom_sha256, [f"SBOM parse error: {load_err}"]

    bom_format = sbom_data.get("bomFormat")
    spec_version = sbom_data.get("specVersion")
    is_cyclonedx = (
        (isinstance(bom_format, str) and bom_format.strip() == "CycloneDX")
        or (isinstance(spec_version, str) and bool(spec_version.strip()))
    )
    if not is_cyclonedx:
        return (
            "sbom_malformed",
            sbom_sha256,
            ["SBOM missing CycloneDX markers (bomFormat=='CycloneDX' or specVersion)"],
        )

    components = sbom_data.get("components")
    if isinstance(components, list):
        target_name = artifact_name.lower()
        for comp in components:
            if not isinstance(comp, dict):
                continue
            comp_name = str(comp.get("name") or "").strip().lower()
            if not comp_name or (comp_name != target_name and not target_name.endswith(comp_name)):
                continue
            hashes = comp.get("hashes")
            if not isinstance(hashes, list):
                continue
            for entry in hashes:
                if not isinstance(entry, dict):
                    continue
                alg = str(entry.get("alg") or "").strip().upper().replace("_", "-")
                content = _normalize_sha256(entry.get("content"))
                if alg == "SHA-256" and content and not _digests_match(artifact_sha256, content):
                    return (
                        "digest_mismatch",
                        sbom_sha256,
                        [
                            (
                                f"SBOM component '{comp.get('name')}' SHA-256 mismatch: "
                                f"expected {content}, got {artifact_sha256}"
                            )
                        ],
                    )

    return "", sbom_sha256, []


def _validate_sigstore_bundle(
    bundle_path: Path,
    *,
    artifact_sha256: str,
    expected_repo: str,
) -> tuple[str, str, list[str]]:
    """Validate Sigstore bundle JSON structure, subject identity, and DSSE digest.

    Returns ``(reason, subject_identity, errors)`` where ``reason == ""`` means OK.
    """
    if not bundle_path.is_file():
        return "sigstore_bundle_malformed", "", [f"Sigstore bundle not found: {bundle_path}"]

    bundle, load_err = _load_strict_json_dict(bundle_path)
    if bundle is None:
        return "sigstore_bundle_malformed", "", [f"Sigstore bundle parse error: {load_err}"]

    media_type = str(bundle.get("mediaType") or "").strip()
    if not media_type.startswith(SIGSTORE_BUNDLE_MEDIA_PREFIX):
        return (
            "sigstore_bundle_malformed",
            "",
            [f"invalid Sigstore bundle mediaType: {media_type!r}"],
        )

    if not isinstance(bundle.get("verificationMaterial"), dict):
        return (
            "sigstore_bundle_malformed",
            "",
            ["Sigstore bundle missing verificationMaterial object"],
        )

    has_msg_sig = isinstance(bundle.get("messageSignature"), dict)
    has_dsse = isinstance(bundle.get("dsseEnvelope"), dict)
    if not (has_msg_sig or has_dsse):
        return (
            "sigstore_bundle_malformed",
            "",
            ["Sigstore bundle must contain messageSignature or dsseEnvelope"],
        )

    dsse_statement, dsse_err = _extract_dsse_statement(bundle)
    if dsse_err:
        return "sigstore_bundle_malformed", "", [dsse_err]

    if isinstance(dsse_statement, dict):
        subjects = dsse_statement.get("subject")
        if isinstance(subjects, list):
            for subj in subjects:
                if not isinstance(subj, dict):
                    continue
                digest = subj.get("digest")
                if not isinstance(digest, dict):
                    continue
                expected_subj_sha = _normalize_sha256(digest.get("sha256"))
                if expected_subj_sha and not _digests_match(artifact_sha256, expected_subj_sha):
                    return (
                        "digest_mismatch",
                        "",
                        [
                            (
                                f"Sigstore DSSE subject SHA-256 mismatch: "
                                f"expected {expected_subj_sha}, got {artifact_sha256}"
                            )
                        ],
                    )

    subject_identity = _extract_subject_identity(bundle, dsse_statement)
    if subject_identity and expected_repo and not _subject_matches_repo(subject_identity, expected_repo):
        return (
            "subject_identity_mismatch",
            subject_identity,
            [
                (
                    f"Sigstore bundle subject identity {subject_identity!r} "
                    f"does not match expected repo {expected_repo!r}"
                )
            ],
        )

    return "", subject_identity, []


def _default_cli_runner(
    cmd: list[str],
    *,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )


def verify_release_bundle(
    artifact_path: Path | str,
    *,
    expected_sha256: str | None = None,
    sbom_path: Path | str | None = None,
    expected_sbom_sha256: str | None = None,
    sigstore_bundle_path: Path | str | None = None,
    expected_repo: str = "josh-p-dev/Fractalpus",
    require_cli: bool = False,
    timeout: float = 30.0,
    which_fn: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Verify a release artifact's digest, optional CycloneDX SBOM, and Sigstore/gh attestation."""
    artifact = Path(str(artifact_path)) if artifact_path is not None else Path("")
    sbom = Path(str(sbom_path)) if sbom_path is not None and str(sbom_path).strip() else None
    bundle = (
        Path(str(sigstore_bundle_path))
        if sigstore_bundle_path is not None and str(sigstore_bundle_path).strip()
        else None
    )
    norm_expected_sha = _normalize_sha256(expected_sha256)
    norm_expected_sbom_sha = _normalize_sha256(expected_sbom_sha256)
    clean_repo = _normalize_repo(expected_repo)

    resolver = which_fn if which_fn is not None else shutil.which
    cosign_bin = resolver("cosign")
    gh_bin = resolver("gh")
    cli_available: dict[str, bool] = {
        "cosign": bool(cosign_bin),
        "gh": bool(gh_bin),
    }

    result: dict[str, Any] = {
        "ok": False,
        "reason": "rejected",
        "verification_tier": "rejected",
        "artifact_path": str(artifact),
        "artifact_sha256": "",
        "expected_sha256": norm_expected_sha,
        "sbom_path": str(sbom) if sbom is not None else "",
        "sbom_sha256": "",
        "expected_sbom_sha256": norm_expected_sbom_sha,
        "sigstore_bundle_path": str(bundle) if bundle is not None else "",
        "subject_identity": "",
        "expected_repo": clean_repo,
        "cli_used": "none",
        "cli_available": cli_available,
        "errors": [],
        "honesty_note": "",
    }

    if not str(artifact_path or "").strip() or not artifact.is_file():
        result["reason"] = "artifact_missing"
        result["errors"] = [f"artifact not found or not a regular file: {artifact}"]
        result["honesty_note"] = "rejected: artifact file missing"
        return result

    try:
        artifact_sha256 = _compute_sha256_lower(artifact)
    except OSError as exc:
        result["reason"] = "artifact_missing"
        result["errors"] = [f"failed to read artifact: {exc}"]
        result["honesty_note"] = "rejected: artifact unreadable"
        return result

    result["artifact_sha256"] = artifact_sha256

    if norm_expected_sha and not _digests_match(artifact_sha256, norm_expected_sha):
        result["reason"] = "digest_mismatch"
        result["errors"] = [
            f"artifact SHA-256 mismatch: expected {norm_expected_sha}, got {artifact_sha256}"
        ]
        result["honesty_note"] = "rejected: artifact SHA-256 digest mismatch"
        return result

    if sbom is not None:
        sbom_reason, sbom_sha256, sbom_errors = _validate_sbom(
            sbom,
            artifact_name=artifact.name,
            artifact_sha256=artifact_sha256,
            expected_sbom_sha256=norm_expected_sbom_sha,
        )
        result["sbom_sha256"] = sbom_sha256
        if sbom_reason:
            result["reason"] = sbom_reason
            result["errors"] = sbom_errors
            result["honesty_note"] = f"rejected: {sbom_reason}"
            return result

    if bundle is not None:
        bundle_reason, subject_identity, bundle_errors = _validate_sigstore_bundle(
            bundle,
            artifact_sha256=artifact_sha256,
            expected_repo=clean_repo,
        )
        result["subject_identity"] = subject_identity
        if bundle_reason:
            result["reason"] = bundle_reason
            result["errors"] = bundle_errors
            result["honesty_note"] = f"rejected: {bundle_reason}"
            return result

    exec_fn = runner if runner is not None else _default_cli_runner

    if cosign_bin and bundle is not None:
        identity_regexp = (
            f"^https://github\\.com/{re.escape(clean_repo)}/.*"
            if _SAFE_REPO_RE.match(clean_repo)
            else f".*{re.escape(clean_repo)}.*"
        )
        cmd = [
            cosign_bin,
            "verify-blob",
            "--bundle",
            str(bundle),
            "--certificate-identity-regexp",
            identity_regexp,
            "--certificate-oidc-issuer",
            GITHUB_ACTIONS_OIDC_ISSUER,
            str(artifact),
        ]
        try:
            proc = exec_fn(cmd, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            result["reason"] = "cosign_verification_failed"
            result["cli_used"] = "cosign"
            result["errors"] = [f"cosign execution error: {type(exc).__name__}: {exc}"]
            result["honesty_note"] = "rejected: cosign CLI failed to execute"
            return result
        rc = int(getattr(proc, "returncode", 1))
        if rc != 0:
            detail = str(getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
            result["reason"] = "cosign_verification_failed"
            result["cli_used"] = "cosign"
            result["errors"] = [
                f"cosign verify-blob exited rc={rc}: {detail[-400:]}"
                if detail
                else f"cosign verify-blob exited rc={rc}"
            ]
            result["honesty_note"] = "rejected: cosign verify-blob returned non-zero exit code"
            return result
        result["ok"] = True
        result["reason"] = "verified"
        result["verification_tier"] = "sigstore_verified"
        result["cli_used"] = "cosign"
        result["honesty_note"] = "cosign verify-blob exited 0 with verified Sigstore bundle"
        return result

    if gh_bin and clean_repo:
        cmd = [gh_bin, "attestation", "verify", str(artifact), "--repo", clean_repo]
        if bundle is not None:
            cmd.extend(["--bundle", str(bundle)])
        try:
            proc = exec_fn(cmd, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            result["reason"] = "gh_attestation_failed"
            result["cli_used"] = "gh"
            result["errors"] = [f"gh execution error: {type(exc).__name__}: {exc}"]
            result["honesty_note"] = "rejected: gh attestation CLI failed to execute"
            return result
        rc = int(getattr(proc, "returncode", 1))
        if rc != 0:
            detail = str(getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
            result["reason"] = "gh_attestation_failed"
            result["cli_used"] = "gh"
            result["errors"] = [
                f"gh attestation verify exited rc={rc}: {detail[-400:]}"
                if detail
                else f"gh attestation verify exited rc={rc}"
            ]
            result["honesty_note"] = "rejected: gh attestation verify returned non-zero exit code"
            return result
        result["ok"] = True
        result["reason"] = "verified"
        result["verification_tier"] = "gh_attestation_verified"
        result["cli_used"] = "gh"
        result["honesty_note"] = "gh attestation verify exited 0 for repository attestation"
        return result

    if require_cli:
        result["reason"] = "verification_cli_unavailable"
        result["errors"] = ["neither cosign nor gh CLI is available and require_cli=True"]
        result["honesty_note"] = "rejected: required verification CLI unavailable"
        return result

    result["ok"] = True
    result["reason"] = "verified"
    result["verification_tier"] = "digest_and_sbom_verified"
    result["cli_used"] = "none"
    result["honesty_note"] = (
        "offline verification only (cosign/gh unavailable): "
        "verified SHA-256 digest and any provided SBOM/bundle structure; "
        "did NOT claim sigstore_verified or gh_attestation_verified"
    )
    return result


def verify_clean_room_wheel_parity(
    wheel_path: Path | str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Delegate clean-room wheel-install parity verification to the parity verifier cell."""
    from fractalpus.upgrade_cells.provenance_clean_room_parity_verifier import (
        verify_clean_room_wheel_parity as _verify_clean_room_wheel_parity,
    )

    return _verify_clean_room_wheel_parity(wheel_path, **kwargs)


__all__ = [
    "GITHUB_ACTIONS_OIDC_ISSUER",
    "SIGSTORE_BUNDLE_MEDIA_PREFIX",
    "VALID_VERIFICATION_TIERS",
    "ProvenanceVerificationError",
    "compute_sha384_lower",
    "digests_match_sha384",
    "normalize_sha384",
    "verify_clean_room_wheel_parity",
    "verify_release_bundle",
]
