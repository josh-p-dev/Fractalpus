"""Fail-closed upgrade provenance & clean-room wheel-install parity gate.

Combines ``provenance_verifier.verify_release_bundle`` (SHA-256, optional
CycloneDX SBOM, optional Sigstore/gh attestation) with:
- CNSA 2.0 ``SHA-384`` provenance digest verification (``hmac.compare_digest``)
- Fail-closed rejection of unsigned/unhashed wheels and malformed ``SHA-384``
  provenance records (including non-finite JSON constants)
- Release version parity (expected release version vs wheel filename/METADATA
  version vs installed version)
- Post-install path-shadow drift detection (resolved import and CLI executable
  paths must stay inside the clean-room target prefix via ``Path.resolve()``)
- Deterministic CNSA 2.0 ``SHA-384`` parity receipts with fail-closed
  ``verify_parity_receipt`` verification.

Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.provenance_verifier import (
    compute_sha384_lower,
    digests_match_sha384,
    normalize_sha384,
    verify_release_bundle,
)

SCHEMA_VERSION: str = "1.0"
RECEIPT_KIND: str = "clean_room_wheel_parity_receipt"
DIGEST_ALGORITHM: str = "sha384"

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_SHA384_RE = re.compile(r"^[0-9a-f]{96}$")

_REQUIRED_RECEIPT_FIELDS: tuple[str, ...] = (
    "schema_version",
    "kind",
    "digest_algorithm",
    "artifact_name",
    "artifact_sha256",
    "artifact_sha384",
    "expected_version",
    "wheel_version",
    "installed_version",
    "clean_room_prefix",
    "resolved_import_path",
    "resolved_cli_path",
    "verification_tier",
    "verified_utc",
    "receipt_sha384",
)


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_sha256(value: str | None) -> str:
    if value is None:
        return ""
    return str(value).strip().lower()


def _parse_wheel_filename_version(wheel_path: Path) -> str:
    """Extract version segment from a PEP 427 wheel filename, or '' if unrecognized."""
    name = wheel_path.name
    if not name.endswith(".whl"):
        return ""
    parts = name[:-4].split("-")
    if len(parts) < 5:
        return ""
    return parts[1].strip()


def _parse_wheel_metadata_version(wheel_path: Path) -> str:
    """Extract ``Version:`` from ``*.dist-info/METADATA`` inside a wheel zip, if readable."""
    if not wheel_path.is_file() or not zipfile.is_zipfile(wheel_path):
        return ""
    try:
        with zipfile.ZipFile(wheel_path, "r") as zf:
            for member in zf.namelist():
                if member.endswith(".dist-info/METADATA") and member.count("/") == 1:
                    text = zf.read(member).decode("utf-8", errors="replace")
                    for line in text.splitlines():
                        if line.lower().startswith("version:"):
                            return line.split(":", 1)[1].strip()
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError):
        return ""
    return ""


def parse_wheel_version(wheel_path: Path | str) -> tuple[str, str]:
    """Return ``(effective_version, error_reason)`` for *wheel_path*.

    Rejects wheels where both filename version and ``METADATA`` version are
    present but disagree.
    """
    path = Path(str(wheel_path))
    fname_ver = _parse_wheel_filename_version(path)
    meta_ver = _parse_wheel_metadata_version(path)
    if fname_ver and meta_ver and fname_ver != meta_ver:
        return (
            "",
            f"wheel filename version {fname_ver!r} != METADATA version {meta_ver!r}",
        )
    return (meta_ver or fname_ver), ""


def load_sha384_provenance_record(
    provenance_path: Path | str,
) -> tuple[dict[str, Any] | None, str]:
    """Load and strictly validate a JSON ``SHA-384`` provenance record from disk."""
    path = Path(str(provenance_path))
    if not path.is_file():
        return None, f"provenance record not found: {path}"
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"failed to read provenance record: {type(exc).__name__}: {exc}"
    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"invalid provenance JSON: {exc}"
    return validate_sha384_provenance_record(data)


def validate_sha384_provenance_record(
    record: Any,
) -> tuple[dict[str, Any] | None, str]:
    """Validate an in-memory ``SHA-384`` provenance record dict."""
    if not isinstance(record, dict):
        return None, "provenance record must be a JSON object"
    sha384_val = normalize_sha384(record.get("sha384"))
    if not sha384_val or not _HEX_SHA384_RE.match(sha384_val):
        return (
            None,
            "provenance record 'sha384' must be a 96-character hexadecimal string",
        )
    alg = str(record.get("algorithm") or DIGEST_ALGORITHM).strip().lower()
    if alg != DIGEST_ALGORITHM:
        return None, f"unsupported provenance algorithm: {alg!r} (expected 'sha384')"
    normalized = dict(record)
    normalized["sha384"] = sha384_val
    normalized["algorithm"] = DIGEST_ALGORITHM
    return normalized, ""


def verify_path_containment(
    candidate_path: Path | str,
    clean_room_prefix: Path | str,
) -> tuple[bool, str, str]:
    """Return ``(is_contained, resolved_candidate, resolved_prefix)``."""
    raw_cand = str(candidate_path or "").strip()
    raw_pref = str(clean_room_prefix or "").strip()
    if not raw_cand or not raw_pref:
        return False, raw_cand, raw_pref
    try:
        resolved_cand = Path(raw_cand).resolve()
        resolved_pref = Path(raw_pref).resolve()
    except OSError:
        return False, raw_cand, raw_pref
    contained = resolved_cand.is_relative_to(resolved_pref)
    return contained, str(resolved_cand), str(resolved_pref)


def compute_parity_receipt_sha384(receipt: dict[str, Any]) -> str:
    """Compute canonical CNSA 2.0 ``SHA-384`` digest of a parity receipt."""
    payload = {k: v for k, v in receipt.items() if k != "receipt_sha384"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest().lower()


def build_parity_receipt(
    *,
    artifact_name: str,
    artifact_sha256: str,
    artifact_sha384: str,
    expected_version: str,
    wheel_version: str,
    installed_version: str,
    clean_room_prefix: str,
    resolved_import_path: str,
    resolved_cli_path: str,
    verification_tier: str,
    verified_utc: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic CNSA 2.0 ``SHA-384`` clean-room wheel parity receipt."""
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": RECEIPT_KIND,
        "digest_algorithm": DIGEST_ALGORITHM,
        "artifact_name": str(artifact_name),
        "artifact_sha256": _normalize_sha256(artifact_sha256),
        "artifact_sha384": normalize_sha384(artifact_sha384),
        "expected_version": str(expected_version).strip(),
        "wheel_version": str(wheel_version).strip(),
        "installed_version": str(installed_version).strip(),
        "clean_room_prefix": str(clean_room_prefix),
        "resolved_import_path": str(resolved_import_path),
        "resolved_cli_path": str(resolved_cli_path),
        "verification_tier": str(verification_tier),
        "verified_utc": str(verified_utc or _utc_now_iso()),
    }
    receipt["receipt_sha384"] = compute_parity_receipt_sha384(receipt)
    return receipt


def verify_parity_receipt(receipt: Any) -> dict[str, Any]:
    """Fail-closed verification of a clean-room wheel parity receipt."""
    errors: list[str] = []
    if not isinstance(receipt, dict):
        return {"ok": False, "reason": "receipt_malformed", "errors": ["receipt must be a dict"]}

    for field in _REQUIRED_RECEIPT_FIELDS:
        if field not in receipt or not str(receipt.get(field) or "").strip():
            errors.append(f"missing or empty required field: {field}")

    if receipt.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"invalid schema_version: {receipt.get('schema_version')!r}")
    if receipt.get("kind") != RECEIPT_KIND:
        errors.append(f"invalid kind: {receipt.get('kind')!r}")
    if receipt.get("digest_algorithm") != DIGEST_ALGORITHM:
        errors.append(f"invalid digest_algorithm: {receipt.get('digest_algorithm')!r}")

    art_sha256 = _normalize_sha256(receipt.get("artifact_sha256"))
    if not _HEX_SHA256_RE.match(art_sha256):
        errors.append("artifact_sha256 must be a 64-character lowercase hex digest")

    art_sha384 = normalize_sha384(receipt.get("artifact_sha384"))
    if not _HEX_SHA384_RE.match(art_sha384):
        errors.append("artifact_sha384 must be a 96-character lowercase hex digest")

    actual_receipt_sha = normalize_sha384(receipt.get("receipt_sha384"))
    if not _HEX_SHA384_RE.match(actual_receipt_sha):
        errors.append("receipt_sha384 must be a 96-character lowercase hex digest")
    else:
        expected_receipt_sha = compute_parity_receipt_sha384(receipt)
        if not hmac.compare_digest(actual_receipt_sha, expected_receipt_sha):
            errors.append("receipt_sha384 mismatch: receipt has been tampered with")

    if errors:
        return {"ok": False, "reason": "receipt_invalid", "errors": errors}
    return {"ok": True, "reason": "verified", "errors": []}


def _reject(result: dict[str, Any], reason: str, error: str) -> dict[str, Any]:
    result["ok"] = False
    result["reason"] = reason
    result["verification_tier"] = "rejected"
    result["errors"] = [error]
    return result


def verify_clean_room_wheel_parity(
    wheel_path: Path | str,
    *,
    expected_sha256: str | None = None,
    expected_sha384: str | None = None,
    provenance_record_path: Path | str | None = None,
    provenance_record: dict[str, Any] | None = None,
    expected_version: str = "",
    installed_version: str = "",
    clean_room_prefix: Path | str = "",
    resolved_import_path: Path | str = "",
    resolved_cli_path: Path | str = "",
    sbom_path: Path | str | None = None,
    expected_sbom_sha256: str | None = None,
    sigstore_bundle_path: Path | str | None = None,
    expected_repo: str = "josh-p-dev/Fractalpus",
    require_cli: bool = False,
    timeout: float = 30.0,
    which_fn: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Verify wheel provenance (SHA-256 + SHA-384), version parity, and clean-room isolation."""
    wheel = Path(str(wheel_path)) if wheel_path is not None else Path("")
    norm_expected_sha256 = _normalize_sha256(expected_sha256)
    norm_expected_sha384 = normalize_sha384(expected_sha384)

    result: dict[str, Any] = {
        "ok": False,
        "reason": "rejected",
        "verification_tier": "rejected",
        "artifact_path": str(wheel),
        "artifact_sha256": "",
        "artifact_sha384": "",
        "expected_sha256": norm_expected_sha256,
        "expected_sha384": norm_expected_sha384,
        "expected_version": str(expected_version).strip(),
        "wheel_version": "",
        "installed_version": str(installed_version).strip(),
        "clean_room_prefix": str(clean_room_prefix),
        "resolved_import_path": str(resolved_import_path),
        "resolved_cli_path": str(resolved_cli_path),
        "provenance_result": None,
        "parity_receipt": None,
        "errors": [],
    }

    if not str(wheel_path or "").strip() or not wheel.is_file():
        return _reject(result, "artifact_missing", f"wheel not found: {wheel}")

    # Fail-closed: refuse unsigned/unhashed wheels (missing/invalid expected SHA-256).
    if not norm_expected_sha256 or not _HEX_SHA256_RE.match(norm_expected_sha256):
        return _reject(
            result,
            "missing_sha256_digest",
            "expected_sha256 is required and must be a 64-character hex digest",
        )

    # Delegate SHA-256, SBOM, and Sigstore/gh checks to provenance_verifier.py.
    prov_res = verify_release_bundle(
        wheel,
        expected_sha256=norm_expected_sha256,
        sbom_path=sbom_path,
        expected_sbom_sha256=expected_sbom_sha256,
        sigstore_bundle_path=sigstore_bundle_path,
        expected_repo=expected_repo,
        require_cli=require_cli,
        timeout=timeout,
        which_fn=which_fn,
        runner=runner,
    )
    result["provenance_result"] = prov_res
    result["artifact_sha256"] = prov_res.get("artifact_sha256", "")
    if not prov_res.get("ok"):
        errs = prov_res.get("errors") or [str(prov_res.get("reason") or "rejected")]
        return _reject(result, str(prov_res.get("reason") or "rejected"), str(errs[0]))

    # Resolve and strictly validate CNSA 2.0 SHA-384 provenance digest.
    record_sha384 = ""
    if provenance_record_path is not None and str(provenance_record_path).strip():
        rec, rec_err = load_sha384_provenance_record(provenance_record_path)
        if rec is None:
            return _reject(result, "malformed_sha384_provenance", rec_err)
        record_sha384 = rec["sha384"]
    elif provenance_record is not None:
        rec, rec_err = validate_sha384_provenance_record(provenance_record)
        if rec is None:
            return _reject(result, "malformed_sha384_provenance", rec_err)
        record_sha384 = rec["sha384"]

    if not norm_expected_sha384 and not record_sha384:
        return _reject(
            result,
            "missing_sha384_provenance",
            "SHA-384 provenance digest or record is required (fail-closed)",
        )

    if norm_expected_sha384 and not _HEX_SHA384_RE.match(norm_expected_sha384):
        return _reject(
            result,
            "malformed_sha384_provenance",
            "expected_sha384 must be a 96-character hexadecimal string",
        )

    if norm_expected_sha384 and record_sha384 and not hmac.compare_digest(
        norm_expected_sha384, record_sha384
    ):
        return _reject(
            result,
            "sha384_digest_mismatch",
            "expected_sha384 disagrees with provenance record sha384",
        )

    target_sha384 = record_sha384 or norm_expected_sha384
    result["expected_sha384"] = target_sha384

    try:
        actual_sha384 = compute_sha384_lower(wheel)
    except OSError as exc:
        return _reject(result, "artifact_missing", f"failed to hash wheel (sha384): {exc}")
    result["artifact_sha384"] = actual_sha384

    if not digests_match_sha384(actual_sha384, target_sha384):
        return _reject(
            result,
            "sha384_digest_mismatch",
            f"wheel SHA-384 mismatch: expected {target_sha384}, got {actual_sha384}",
        )

    # Release version parity check.
    exp_ver = str(expected_version).strip()
    inst_ver = str(installed_version).strip()
    wheel_ver, ver_err = parse_wheel_version(wheel)
    result["wheel_version"] = wheel_ver
    if ver_err:
        return _reject(result, "version_mismatch", ver_err)
    if not exp_ver or not inst_ver:
        return _reject(
            result,
            "version_mismatch",
            "expected_version and installed_version are required",
        )
    if inst_ver != exp_ver:
        return _reject(
            result,
            "version_mismatch",
            f"installed version {inst_ver!r} != expected release version {exp_ver!r}",
        )
    if wheel_ver and wheel_ver != exp_ver:
        return _reject(
            result,
            "version_mismatch",
            f"wheel version {wheel_ver!r} != expected release version {exp_ver!r}",
        )

    # Clean-room path-shadow drift checks.
    imp_ok, resolved_imp, resolved_pref = verify_path_containment(
        resolved_import_path, clean_room_prefix
    )
    result["resolved_import_path"] = resolved_imp
    result["clean_room_prefix"] = resolved_pref
    if not imp_ok:
        return _reject(
            result,
            "import_path_shadow_drift",
            f"resolved import path {resolved_imp!r} is outside clean-room prefix {resolved_pref!r}",
        )

    cli_ok, resolved_cli, _ = verify_path_containment(resolved_cli_path, clean_room_prefix)
    result["resolved_cli_path"] = resolved_cli
    if not cli_ok:
        return _reject(
            result,
            "cli_path_shadow_drift",
            f"resolved CLI path {resolved_cli!r} is outside clean-room prefix {resolved_pref!r}",
        )

    tier = str(prov_res.get("verification_tier") or "digest_and_sbom_verified")
    receipt = build_parity_receipt(
        artifact_name=wheel.name,
        artifact_sha256=result["artifact_sha256"],
        artifact_sha384=actual_sha384,
        expected_version=exp_ver,
        wheel_version=wheel_ver or exp_ver,
        installed_version=inst_ver,
        clean_room_prefix=resolved_pref,
        resolved_import_path=resolved_imp,
        resolved_cli_path=resolved_cli,
        verification_tier=tier,
    )

    result["ok"] = True
    result["reason"] = "verified"
    result["verification_tier"] = tier
    result["parity_receipt"] = receipt
    return result


__all__ = [
    "DIGEST_ALGORITHM",
    "RECEIPT_KIND",
    "SCHEMA_VERSION",
    "build_parity_receipt",
    "compute_parity_receipt_sha384",
    "load_sha384_provenance_record",
    "parse_wheel_version",
    "validate_sha384_provenance_record",
    "verify_clean_room_wheel_parity",
    "verify_parity_receipt",
    "verify_path_containment",
]
