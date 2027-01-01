"""Air-Gapped & Corporate-Proxy Zero-Network Signed Offline Bundle Installer.

Pure Python 3.11+ stdlib ONLY.

Validates `.tar.gz` (or `.tgz`) and `.zip` offline bundles locally with zero
outbound network calls:
  1. Rejects zip-slip / path-traversal / absolute-path / symlink / special-file
     archive members fail-closed with ``PATH_TRAVERSAL_BLOCKED``.
  2. Verifies the NIST FIPS 205/204 PQC signature envelope
     (``manifest.sig.json``) over the canonical ``manifest.json`` bytes using
     :mod:`fractalpus.security.pqc_crypto`.
  3. Verifies every file's CNSA 2.0 ``SHA-384`` digest using
     :mod:`fractalpus.security.cnsa2_digest`.
  4. Stages verified files into a temporary directory and atomically moves
     them into ``<target_dir>/releases/<slot>``.
  5. Returns a structured JSON-serializable install receipt.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import tarfile
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Final

from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    hash_bytes,
    verify_digest,
)
from fractalpus.security.pqc_crypto import (
    KeyPair,
    sign_envelope,
    verify_envelope,
)

SCHEMA_VERSION: Final[str] = "1.0"
MANIFEST_FILENAME: Final[str] = "manifest.json"
SIGNATURE_FILENAME: Final[str] = "manifest.sig.json"

ERR_PATH_TRAVERSAL_BLOCKED: Final[str] = "PATH_TRAVERSAL_BLOCKED"
ERR_BUNDLE_NOT_FOUND: Final[str] = "BUNDLE_NOT_FOUND"
ERR_UNSUPPORTED_FORMAT: Final[str] = "UNSUPPORTED_FORMAT"
ERR_MISSING_MANIFEST: Final[str] = "MISSING_MANIFEST"
ERR_MISSING_SIGNATURE: Final[str] = "MISSING_SIGNATURE"
ERR_DIGEST_MISMATCH: Final[str] = "DIGEST_MISMATCH"
ERR_SIGNATURE_INVALID: Final[str] = "SIGNATURE_INVALID"
ERR_MALFORMED_MANIFEST: Final[str] = "MALFORMED_MANIFEST"
ERR_PUBKEY_INVALID: Final[str] = "PUBKEY_INVALID"
ERR_INSTALL_FAILED: Final[str] = "INSTALL_FAILED"


class BundleSecurityError(ValueError):
    """Raised when an archive violates path-traversal or safety invariants."""

    def __init__(self, error_code: str, detail: str) -> None:
        super().__init__(f"{error_code}: {detail}")
        self.error_code = error_code
        self.detail = detail


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _detect_bundle_format(bundle_path: Path) -> str | None:
    lower = bundle_path.name.lower()
    if lower.endswith((".tar.gz", ".tgz")):
        return "tar.gz"
    if lower.endswith(".zip"):
        return "zip"
    return None


def _validate_member_path(raw_name: str) -> str:
    """Validate an archive member path against traversal and absolute escapes.

    Returns the normalized POSIX relative path, or raises
    :class:`BundleSecurityError` with ``PATH_TRAVERSAL_BLOCKED``.
    """
    if not raw_name or "\x00" in raw_name:
        raise BundleSecurityError(
            ERR_PATH_TRAVERSAL_BLOCKED,
            f"Empty or NUL-containing archive member path: {raw_name!r}",
        )

    # Reject Windows drive letters (e.g. C:\foo or C:/foo) and UNC prefixes.
    win_path = PureWindowsPath(raw_name)
    if win_path.drive or win_path.root or raw_name.startswith(("/", "\\")):
        raise BundleSecurityError(
            ERR_PATH_TRAVERSAL_BLOCKED,
            f"Absolute or drive-qualified archive member path blocked: {raw_name!r}",
        )

    normalized = raw_name.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts:
        raise BundleSecurityError(
            ERR_PATH_TRAVERSAL_BLOCKED,
            f"Invalid empty archive member path: {raw_name!r}",
        )
    if ".." in parts:
        raise BundleSecurityError(
            ERR_PATH_TRAVERSAL_BLOCKED,
            f"Path traversal member blocked: {raw_name!r}",
        )

    posix = PurePosixPath(*parts)
    if posix.is_absolute():
        raise BundleSecurityError(
            ERR_PATH_TRAVERSAL_BLOCKED,
            f"Absolute archive member path blocked: {raw_name!r}",
        )
    return posix.as_posix()


def load_public_key(pubkey_file: Path | str) -> bytes:
    """Load a PQC public key from a JSON file written by ``pqc keygen``."""
    path = Path(pubkey_file)
    if not path.is_file():
        raise BundleSecurityError(ERR_PUBKEY_INVALID, f"Public key file not found: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BundleSecurityError(ERR_PUBKEY_INVALID, f"Invalid public key JSON: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("public_key_b64"), str):
        raise BundleSecurityError(
            ERR_PUBKEY_INVALID,
            "Public key JSON missing string field 'public_key_b64'",
        )
    try:
        return base64.b64decode(doc["public_key_b64"].encode("ascii"), validate=True)
    except ValueError as exc:
        raise BundleSecurityError(
            ERR_PUBKEY_INVALID,
            f"Invalid base64 in 'public_key_b64': {exc}",
        ) from exc


def _read_tar_bundle(bundle_path: Path) -> dict[str, bytes]:
    entries: dict[str, bytes] = {}
    with tarfile.open(bundle_path, mode="r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise BundleSecurityError(
                    ERR_PATH_TRAVERSAL_BLOCKED,
                    f"Symlink or hardlink archive member blocked: {member.name!r}",
                )
            if not (member.isfile() or member.isdir()):
                raise BundleSecurityError(
                    ERR_PATH_TRAVERSAL_BLOCKED,
                    f"Unsupported special archive member blocked: {member.name!r}",
                )
            if member.isdir():
                # Still validate directory member names against traversal.
                if member.name not in (".", "./"):
                    _validate_member_path(member.name)
                continue
            rel = _validate_member_path(member.name)
            extracted = tf.extractfile(member)
            if extracted is None:
                raise BundleSecurityError(
                    ERR_INSTALL_FAILED,
                    f"Could not read archive member: {rel!r}",
                )
            entries[rel] = extracted.read()
    return entries


def _read_zip_bundle(bundle_path: Path) -> dict[str, bytes]:
    entries: dict[str, bytes] = {}
    with zipfile.ZipFile(bundle_path, mode="r") as zf:
        for info in zf.infolist():
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise BundleSecurityError(
                    ERR_PATH_TRAVERSAL_BLOCKED,
                    f"Symlink archive member blocked: {info.filename!r}",
                )
            if info.is_dir():
                if info.filename not in (".", "./"):
                    _validate_member_path(info.filename)
                continue
            rel = _validate_member_path(info.filename)
            entries[rel] = zf.read(info)
    return entries


def build_signed_bundle(
    files: dict[str, bytes],
    output_path: Path | str,
    keypair: KeyPair,
    *,
    bundle_version: str = "1.0.0",
    digest_alg: str = DEFAULT_DIGEST_ALG,
    deterministic: bool = False,
) -> Path:
    """Create a PQC-signed offline bundle (``.tar.gz`` or ``.zip``) with SHA-384 digests."""
    out = Path(output_path)
    fmt = _detect_bundle_format(out)
    if fmt is None:
        raise ValueError(f"Unsupported bundle output format: {out.name!r}")

    normalized_files: dict[str, bytes] = {}
    digests: dict[str, str] = {}
    for rel_raw, data in sorted(files.items()):
        rel = _validate_member_path(rel_raw)
        normalized_files[rel] = data
        digests[rel] = hash_bytes(data, alg=digest_alg)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "bundle_version": bundle_version,
        "digest_alg": digest_alg,
        "files": digests,
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    envelope = sign_envelope(
        manifest_bytes,
        keypair,
        pqc_strict=True,
        deterministic=deterministic,
    )
    sig_bytes = envelope.to_json(indent=2).encode("utf-8")

    out.parent.mkdir(parents=True, exist_ok=True)
    all_entries: dict[str, bytes] = {
        **normalized_files,
        MANIFEST_FILENAME: manifest_bytes,
        SIGNATURE_FILENAME: sig_bytes,
    }

    if fmt == "tar.gz":
        with tarfile.open(out, mode="w:gz") as tf:
            import io

            for name, payload in sorted(all_entries.items()):
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(payload))
    else:
        with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, payload in sorted(all_entries.items()):
                zf.writestr(name, payload)

    return out


def _failure_receipt(
    *,
    bundle_path: Path,
    target_dir: Path,
    error_code: str,
    detail: str,
    start_ns: int,
    bundle_format: str | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "error_code": error_code,
        "detail": detail,
        "bundle_path": str(bundle_path),
        "bundle_format": bundle_format,
        "target_dir": str(target_dir),
        "network_calls": 0,
        "duration_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
        "installed_utc": _utc_now_iso(),
    }


def install_offline_bundle(
    bundle_path: Path | str,
    target_dir: Path | str,
    *,
    pubkey_file: Path | str | None = None,
    public_key: bytes | None = None,
    slot_name: str | None = None,
    pqc_strict: bool = True,
) -> dict[str, Any]:
    """Verify and atomically install a signed offline bundle with zero network calls."""
    start_ns = time.monotonic_ns()
    bundle = Path(bundle_path)
    target = Path(target_dir)

    if not bundle.is_file():
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=ERR_BUNDLE_NOT_FOUND,
            detail=f"Bundle file not found: {bundle}",
            start_ns=start_ns,
        )

    fmt = _detect_bundle_format(bundle)
    if fmt is None:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=ERR_UNSUPPORTED_FORMAT,
            detail=f"Unsupported bundle extension for {bundle.name!r}; expected .tar.gz or .zip",
            start_ns=start_ns,
        )

    try:
        entries = _read_tar_bundle(bundle) if fmt == "tar.gz" else _read_zip_bundle(bundle)
    except BundleSecurityError as exc:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=exc.error_code,
            detail=exc.detail,
            start_ns=start_ns,
            bundle_format=fmt,
        )
    except (tarfile.TarError, zipfile.BadZipFile, OSError) as exc:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=ERR_INSTALL_FAILED,
            detail=f"Failed to read archive: {exc}",
            start_ns=start_ns,
            bundle_format=fmt,
        )

    if MANIFEST_FILENAME not in entries:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=ERR_MISSING_MANIFEST,
            detail=f"Archive missing required {MANIFEST_FILENAME}",
            start_ns=start_ns,
            bundle_format=fmt,
        )
    if SIGNATURE_FILENAME not in entries:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=ERR_MISSING_SIGNATURE,
            detail=f"Archive missing required {SIGNATURE_FILENAME}",
            start_ns=start_ns,
            bundle_format=fmt,
        )

    try:
        if public_key is not None:
            pub_bytes = public_key
        elif pubkey_file is not None:
            pub_bytes = load_public_key(pubkey_file)
        else:
            raise BundleSecurityError(
                ERR_PUBKEY_INVALID,
                "Either public_key or pubkey_file must be provided",
            )
    except BundleSecurityError as exc:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=exc.error_code,
            detail=exc.detail,
            start_ns=start_ns,
            bundle_format=fmt,
        )

    manifest_bytes = entries[MANIFEST_FILENAME]
    sig_raw = entries[SIGNATURE_FILENAME].decode("utf-8", errors="replace")

    sig_result = verify_envelope(
        sig_raw,
        pub_bytes,
        payload=manifest_bytes,
        pqc_strict=pqc_strict,
    )
    if not sig_result.ok:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=sig_result.error_code or ERR_SIGNATURE_INVALID,
            detail=sig_result.detail or "PQC signature verification failed",
            start_ns=start_ns,
            bundle_format=fmt,
        )

    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=ERR_MALFORMED_MANIFEST,
            detail=f"Malformed {MANIFEST_FILENAME}: {exc}",
            start_ns=start_ns,
            bundle_format=fmt,
        )

    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=ERR_MALFORMED_MANIFEST,
            detail=f"{MANIFEST_FILENAME} must contain a 'files' mapping",
            start_ns=start_ns,
            bundle_format=fmt,
        )

    digest_alg = str(manifest.get("digest_alg", DEFAULT_DIGEST_ALG))
    manifest_files: dict[str, str] = manifest["files"]
    if not manifest_files:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=ERR_MALFORMED_MANIFEST,
            detail=f"{MANIFEST_FILENAME} contains no files",
            start_ns=start_ns,
            bundle_format=fmt,
        )

    verified_payloads: dict[str, bytes] = {}
    for raw_rel, expected_hex in sorted(manifest_files.items()):
        try:
            rel = _validate_member_path(raw_rel)
        except BundleSecurityError as exc:
            return _failure_receipt(
                bundle_path=bundle,
                target_dir=target,
                error_code=exc.error_code,
                detail=exc.detail,
                start_ns=start_ns,
                bundle_format=fmt,
            )
        if rel not in entries:
            return _failure_receipt(
                bundle_path=bundle,
                target_dir=target,
                error_code=ERR_DIGEST_MISMATCH,
                detail=f"File listed in manifest missing from archive: {rel}",
                start_ns=start_ns,
                bundle_format=fmt,
            )
        payload = entries[rel]
        dres = verify_digest(payload, expected_hex, alg=digest_alg)
        if not dres.ok:
            return _failure_receipt(
                bundle_path=bundle,
                target_dir=target,
                error_code=ERR_DIGEST_MISMATCH,
                detail=f"{rel}: {dres.reason}",
                start_ns=start_ns,
                bundle_format=fmt,
            )
        verified_payloads[rel] = payload

    manifest_sha384 = hash_bytes(manifest_bytes, alg="sha384")
    slot = slot_name or f"slot-{manifest_sha384[:16]}"
    try:
        slot = _validate_member_path(slot)
    except BundleSecurityError as exc:
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=exc.error_code,
            detail=exc.detail,
            start_ns=start_ns,
            bundle_format=fmt,
        )

    releases_dir = target / "releases"
    release_path = releases_dir / slot
    staging_dir = releases_dir / f".staging-{uuid.uuid4().hex}"
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        resolved_staging = staging_dir.resolve()
        for rel, payload in sorted(verified_payloads.items()):
            dest = (staging_dir / rel).resolve()
            if not dest.is_relative_to(resolved_staging):
                raise BundleSecurityError(
                    ERR_PATH_TRAVERSAL_BLOCKED,
                    f"Destination escapes staging directory: {rel!r}",
                )
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload)

        if release_path.exists():
            shutil.rmtree(release_path)
        os.replace(staging_dir, release_path)
    except BundleSecurityError as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=exc.error_code,
            detail=exc.detail,
            start_ns=start_ns,
            bundle_format=fmt,
        )
    except OSError as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        return _failure_receipt(
            bundle_path=bundle,
            target_dir=target,
            error_code=ERR_INSTALL_FAILED,
            detail=f"Failed to stage release slot: {exc}",
            start_ns=start_ns,
            bundle_format=fmt,
        )

    sig_doc = json.loads(sig_raw)
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "bundle_path": str(bundle),
        "bundle_format": fmt,
        "bundle_version": manifest.get("bundle_version"),
        "target_dir": str(target),
        "release_slot": slot,
        "release_path": str(release_path),
        "digest_alg": digest_alg,
        "manifest_sha384": manifest_sha384,
        "pqc_alg": sig_result.alg,
        "key_id": sig_doc.get("key_id"),
        "installed_files": sorted(verified_payloads.keys()),
        "file_count": len(verified_payloads),
        "network_calls": 0,
        "duration_ms": round((time.monotonic_ns() - start_ns) / 1_000_000, 3),
        "installed_utc": _utc_now_iso(),
    }
