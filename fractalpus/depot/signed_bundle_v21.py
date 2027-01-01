"""SmartScript v2.1 signed-bundle builder and fail-closed verifier.

Pure Python 3.10+ stdlib only. Includes a pure-Python integer-arithmetic
RFC 8032 Ed25519 verifier fallback with zero ``cryptography`` dependency.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.depot.depot_verifier import (
    SIGNATURE_ALG_ED25519,
    SIGNATURE_ALG_HMAC_SHA256,
    canonical_manifest_bytes,
    sign_manifest_hmac,
    verify_manifest_signature,
)
from fractalpus.fs_atomic import atomic_write_bytes, atomic_write_json
from fractalpus.security.pqc_crypto import (
    BUILTIN_PQC_ALGS,
    DEFAULT_PQC_ALG,
    ERR_DEPRECATED_ALG_BLOCKED,
    KeyPair,
    sign_envelope,
)

SCHEMA_VERSION_V21 = "smartscript.v2.1"
MANIFEST_FILENAME = "manifest.json"
DEFAULT_DIGEST_ALG = "sha384"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX96_RE = re.compile(r"^[0-9a-f]{96}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# ============================================================================
# Pure-Python RFC 8032 Ed25519 Verifier (Zero External Dependencies)
# ============================================================================
_ED25519_P = 2**255 - 19
_ED25519_L = 2**252 + 27742317777372353535851937790883648493
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_I = pow(2, (_ED25519_P - 1) // 4, _ED25519_P)


def _ed25519_recover_x(y: int, sign: int) -> int | None:
    if y >= _ED25519_P:
        return None
    y2 = (y * y) % _ED25519_P
    u = (y2 - 1) % _ED25519_P
    v = (_ED25519_D * y2 + 1) % _ED25519_P
    x2 = (u * pow(v, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
    if x2 == 0:
        return 0 if sign == 0 else None
    x = pow(x2, (_ED25519_P + 3) // 8, _ED25519_P)
    if (x * x - x2) % _ED25519_P != 0:
        x = (x * _ED25519_I) % _ED25519_P
    if (x * x - x2) % _ED25519_P != 0:
        return None
    if (x & 1) != sign:
        x = _ED25519_P - x
    return x


def _ed25519_point_add(
    p1: tuple[int, int, int, int],
    p2: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _ED25519_P
    b = ((y1 + x1) * (y2 + x2)) % _ED25519_P
    c = (2 * _ED25519_D * t1 * t2) % _ED25519_P
    d = (2 * z1 * z2) % _ED25519_P
    e = (b - a) % _ED25519_P
    f = (d - c) % _ED25519_P
    g = (d + c) % _ED25519_P
    h = (b + a) % _ED25519_P
    return (
        (e * f) % _ED25519_P,
        (g * h) % _ED25519_P,
        (f * g) % _ED25519_P,
        (e * h) % _ED25519_P,
    )


def _ed25519_scalar_mult(
    point: tuple[int, int, int, int],
    scalar: int,
) -> tuple[int, int, int, int]:
    result = (0, 1, 1, 0)
    addend = point
    k = scalar
    while k > 0:
        if k & 1:
            result = _ed25519_point_add(result, addend)
        addend = _ed25519_point_add(addend, addend)
        k >>= 1
    return result


def _ed25519_encode_point(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = point
    zi = pow(z, _ED25519_P - 2, _ED25519_P)
    ax = (x * zi) % _ED25519_P
    ay = (y * zi) % _ED25519_P
    encoded = bytearray(ay.to_bytes(32, "little"))
    if ax & 1:
        encoded[31] |= 0x80
    return bytes(encoded)


def _ed25519_decode_point(raw: bytes) -> tuple[int, int, int, int] | None:
    if len(raw) != 32:
        return None
    y_int = int.from_bytes(raw, "little")
    sign = (y_int >> 255) & 1
    y = y_int & ((1 << 255) - 1)
    if y >= _ED25519_P:
        return None
    x = _ed25519_recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _ED25519_P)


_ED25519_GY = (4 * pow(5, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_GX = _ed25519_recover_x(_ED25519_GY, 0)
assert _ED25519_GX is not None
_ED25519_BASE = (
    _ED25519_GX,
    _ED25519_GY,
    1,
    (_ED25519_GX * _ED25519_GY) % _ED25519_P,
)


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify an RFC 8032 Ed25519 signature using pure-Python integer arithmetic.

    Uses ``hmac.compare_digest`` for the final encoded-point comparison.
    Zero external dependencies (works when ``cryptography`` is absent/blocked).
    """
    if not isinstance(public_key, (bytes, bytearray)) or len(public_key) != 32:
        return False
    if not isinstance(signature, (bytes, bytearray)) or len(signature) != 64:
        return False
    pub = bytes(public_key)
    sig = bytes(signature)
    a_point = _ed25519_decode_point(pub)
    if a_point is None:
        return False
    r_bytes = sig[:32]
    r_point = _ed25519_decode_point(r_bytes)
    if r_point is None:
        return False
    s_int = int.from_bytes(sig[32:], "little")
    if s_int >= _ED25519_L:
        return False
    k_hash = hashlib.sha512(r_bytes + pub + bytes(message)).digest()
    k_int = int.from_bytes(k_hash, "little") % _ED25519_L
    lhs = _ed25519_scalar_mult(_ED25519_BASE, s_int)
    rhs = _ed25519_point_add(r_point, _ed25519_scalar_mult(a_point, k_int))
    return hmac.compare_digest(_ed25519_encode_point(lhs), _ed25519_encode_point(rhs))


# Crypto-agile verifier registry (Ed25519 is legacy/transitional; upcoming PQC
# algorithms such as FIPS 204 ML-DSA-87 and FIPS 205 SLH-DSA plug in here
# without rewriting verify_signed_bundle_v21).
VERIFY_ALGORITHMS: dict[str, Any] = {
    SIGNATURE_ALG_ED25519: ed25519_verify,
}


__all__ = [
    "MANIFEST_FILENAME",
    "SCHEMA_VERSION_V21",
    "VERIFY_ALGORITHMS",
    "SignedBundleV21Report",
    "build_signed_bundle_v21",
    "ed25519_verify",
    "verify_signed_bundle_v21",
]


@dataclass(frozen=True)
class SignedBundleV21Report:
    """Result of verifying a ``smartscript.v2.1`` signed bundle."""

    ok: bool
    verdict: str
    reason: str
    schema_version: str
    manifest_digest: str
    file_digests: dict[str, str]
    signature_alg: str
    signer: str
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verdict": self.verdict,
            "reason": self.reason,
            "schema_version": self.schema_version,
            "manifest_digest": self.manifest_digest,
            "file_digests": dict(self.file_digests),
            "signature_alg": self.signature_alg,
            "signer": self.signer,
            "errors": list(self.errors),
        }


def _block_report(
    reason: str,
    error: str,
    *,
    schema_version: str = "",
    manifest_digest: str = "",
    file_digests: Mapping[str, str] | None = None,
    signature_alg: str = "",
    signer: str = "",
) -> SignedBundleV21Report:
    return SignedBundleV21Report(
        ok=False,
        verdict="BLOCK",
        reason=reason,
        schema_version=schema_version,
        manifest_digest=manifest_digest,
        file_digests=dict(file_digests) if file_digests else {},
        signature_alg=signature_alg,
        signer=signer,
        errors=(error,),
    )


def _validate_rel_path(rel_path: str) -> str:
    """Validate that *rel_path* is a safe relative POSIX path with no traversal."""
    if not isinstance(rel_path, str):
        raise TypeError(f"Bundle file path must be str, got {type(rel_path).__name__}")
    if not rel_path or "\x00" in rel_path:
        raise ValueError(f"Invalid empty or NUL-containing bundle path: {rel_path!r}")
    if rel_path.startswith(("/", "\\")):
        raise ValueError(f"Absolute bundle path is forbidden: {rel_path!r}")
    if _WIN_DRIVE_RE.match(rel_path):
        raise ValueError(f"Drive-prefixed bundle path is forbidden: {rel_path!r}")
    if "\\" in rel_path:
        raise ValueError(f"Backslash in bundle path is forbidden: {rel_path!r}")
    parts = rel_path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError(f"Path traversal or non-canonical segment in bundle path: {rel_path!r}")
    return rel_path


def _encode_file_content(raw: bytes | str) -> bytes:
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, str):
        return raw.encode("utf-8")
    raise TypeError(f"Bundle file content must be bytes or str, got {type(raw).__name__}")


def _serialize_file_entry(raw: bytes) -> str | dict[str, str]:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "encoding": "base64",
            "data": base64.b64encode(raw).decode("ascii"),
        }


def _deserialize_file_entry(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    if isinstance(value, Mapping) and value.get("encoding") == "base64":
        data = value.get("data")
        if not isinstance(data, str):
            raise ValueError("Base64 file entry 'data' must be a string")
        return base64.b64decode(data, validate=True)
    raise ValueError(f"Unsupported bundle file entry type: {type(value).__name__}")


def _build_core_manifest(
    schema_version: str,
    file_digests: Mapping[str, str],
    metadata: Mapping[str, Any] | None = None,
    *,
    digest_alg: str | None = None,
) -> dict[str, Any]:
    core: dict[str, Any] = {
        "schema_version": schema_version,
        "file_digests": {k: file_digests[k] for k in sorted(file_digests)},
    }
    if digest_alg is not None:
        core["digest_alg"] = digest_alg
    if metadata is not None:
        core["metadata"] = dict(metadata)
    return core


def _sign_ed25519(manifest: Mapping[str, Any], private_key: bytes | str) -> str:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )
    except Exception as exc:
        raise RuntimeError(f"Ed25519 signing requires cryptography package: {exc}") from exc

    if isinstance(private_key, bytes):
        key_bytes = private_key
        if len(key_bytes) != 32:
            key_bytes = key_bytes.decode("utf-8").strip().encode("ascii")
            key_bytes = _decode_private_key_text(key_bytes.decode("ascii"))
    elif isinstance(private_key, str):
        key_bytes = _decode_private_key_text(private_key)
    else:
        raise TypeError(f"Unsupported Ed25519 private key type: {type(private_key).__name__}")

    canonical = canonical_manifest_bytes(manifest)
    sig = Ed25519PrivateKey.from_private_bytes(key_bytes).sign(canonical)
    return sig.hex()


def _decode_private_key_text(text: str) -> bytes:
    cleaned = text.strip()
    try:
        raw_hex = bytes.fromhex(cleaned)
        if len(raw_hex) == 32:
            return raw_hex
    except ValueError:
        pass
    raw_b64 = base64.b64decode(cleaned, validate=True)
    if len(raw_b64) == 32:
        return raw_b64
    raise ValueError("Expected 32-byte Ed25519 private key")


def build_signed_bundle_v21(
    files: Mapping[str, bytes | str],
    *,
    secret: bytes | str | None = None,
    private_key: bytes | str | None = None,
    keypair: KeyPair | None = None,
    signature_alg: str | None = None,
    signer: str = "default",
    metadata: Mapping[str, Any] | None = None,
    output_dir: Path | str | None = None,
    pqc_strict: bool = True,
    allow_legacy_ed25519: bool = False,
    deterministic: bool = False,
) -> dict[str, Any]:
    """Build and sign a ``smartscript.v2.1`` bundle dictionary.

    Defaults to PQC-first ``slh-dsa-shake-256f`` + ``sha384`` via
    :mod:`fractalpus.security.pqc_crypto`. When ``signature_alg`` is omitted
    and only a symmetric ``secret`` is provided, infers ``hmac-sha256``.
    Legacy Ed25519 signing is blocked under ``pqc_strict=True`` and requires
    explicit opt-in (``pqc_strict=False, allow_legacy_ed25519=True``).

    When *output_dir* is provided, every file and ``manifest.json`` are written
    atomically using :mod:`fractalpus.fs_atomic`.
    """
    if not isinstance(files, Mapping):
        raise TypeError(f"files must be a Mapping, got {type(files).__name__}")

    if signature_alg is None:
        if secret is not None and keypair is None and private_key is None:
            alg = SIGNATURE_ALG_HMAC_SHA256
        else:
            alg = DEFAULT_PQC_ALG
    else:
        alg = str(signature_alg).strip().lower()
    use_sha384 = alg in BUILTIN_PQC_ALGS
    digest_fn = hashlib.sha384 if use_sha384 else hashlib.sha256
    digest_alg = DEFAULT_DIGEST_ALG if use_sha384 else "sha256"

    raw_files: dict[str, bytes] = {}
    file_digests: dict[str, str] = {}
    for rel_path, content in files.items():
        safe_rel = _validate_rel_path(rel_path)
        raw = _encode_file_content(content)
        raw_files[safe_rel] = raw
        file_digests[safe_rel] = digest_fn(raw).hexdigest()

    sorted_digests = {k: file_digests[k] for k in sorted(file_digests)}
    core = _build_core_manifest(
        SCHEMA_VERSION_V21,
        sorted_digests,
        metadata,
        digest_alg=digest_alg if use_sha384 else None,
    )
    manifest_digest = digest_fn(canonical_manifest_bytes(core)).hexdigest()
    signable = {**core, "manifest_digest": manifest_digest}

    if alg in BUILTIN_PQC_ALGS:
        if keypair is None:
            raise ValueError(f"keypair is required for {alg} signing")
        canonical = canonical_manifest_bytes(signable)
        env = sign_envelope(canonical, keypair, alg=alg, deterministic=deterministic)
        signature = env.to_json()
    elif alg == SIGNATURE_ALG_HMAC_SHA256:
        if secret is None:
            raise ValueError("secret is required for HMAC-SHA256 signing")
        signature = sign_manifest_hmac(signable, secret)
    elif alg == SIGNATURE_ALG_ED25519:
        if pqc_strict or not allow_legacy_ed25519:
            raise ValueError(
                f"{ERR_DEPRECATED_ALG_BLOCKED}: ed25519 signing is blocked under "
                "pqc_strict=True (set pqc_strict=False, allow_legacy_ed25519=True "
                "only for legacy fixtures)"
            )
        if private_key is None:
            raise ValueError("private_key is required for Ed25519 signing")
        signature = _sign_ed25519(signable, private_key)
    else:
        raise ValueError(f"Unsupported signature algorithm: {signature_alg!r}")

    bundle: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION_V21,
        "manifest_digest": manifest_digest,
        "file_digests": sorted_digests,
        "signature_alg": alg,
        "signer": str(signer),
        "signature": signature,
        "files": {k: _serialize_file_entry(raw_files[k]) for k in sorted(raw_files)},
    }
    if use_sha384:
        bundle["digest_alg"] = digest_alg
    if metadata is not None:
        bundle["metadata"] = dict(metadata)

    if output_dir is not None:
        out_root = Path(output_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        for safe_rel, raw in raw_files.items():
            atomic_write_bytes(out_root / safe_rel, raw)
        manifest_on_disk = {k: v for k, v in bundle.items() if k != "files"}
        atomic_write_json(out_root / MANIFEST_FILENAME, manifest_on_disk)

    return bundle


def _load_bundle_input(
    bundle: Mapping[str, Any] | Path | str,
    bundle_dir: Path | str | None,
) -> tuple[Mapping[str, Any] | None, Path | None, str | None]:
    if isinstance(bundle, Mapping):
        return bundle, (Path(bundle_dir) if bundle_dir is not None else None), None
    if isinstance(bundle, (Path, str)):
        root = Path(bundle)
        manifest_path = root / MANIFEST_FILENAME
        if not manifest_path.is_file():
            return None, root, f"Manifest file not found: {manifest_path}"
        try:
            parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            return None, root, f"Failed to load manifest JSON: {exc}"
        if not isinstance(parsed, Mapping):
            return None, root, "Manifest JSON must be an object"
        effective_dir = Path(bundle_dir) if bundle_dir is not None else root
        return parsed, effective_dir, None
    return None, None, f"Unsupported bundle type: {type(bundle).__name__}"


def _scan_disk_files(root: Path) -> tuple[dict[str, Path], str | None]:
    """Enumerate files under *root* (excluding manifest.json), rejecting escaping symlinks."""
    if not root.is_dir():
        return {}, f"Bundle directory does not exist: {root}"
    resolved_root = root.resolve()
    found: dict[str, Path] = {}
    for entry in root.rglob("*"):
        if entry.is_symlink():
            try:
                target = entry.resolve(strict=True)
                target.relative_to(resolved_root)
            except (OSError, ValueError):
                return {}, f"Symlink escapes bundle root: {entry.name}"
        if entry.is_dir():
            continue
        rel = entry.relative_to(root).as_posix()
        if rel == MANIFEST_FILENAME:
            continue
        try:
            safe_rel = _validate_rel_path(rel)
        except ValueError as exc:
            return {}, str(exc)
        found[safe_rel] = entry
    return found, None


def verify_signed_bundle_v21(
    bundle: Mapping[str, Any] | Path | str,
    *,
    secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    public_key: bytes | str | None = None,
    bundle_dir: Path | str | None = None,
    signer: str | None = None,
    now_epoch: float | None = None,
    pqc_strict: bool = True,
    allow_legacy_ed25519: bool = False,
) -> SignedBundleV21Report:
    """Verify a ``smartscript.v2.1`` signed bundle with fail-closed semantics."""
    manifest, effective_dir, load_err = _load_bundle_input(bundle, bundle_dir)
    if load_err is not None or manifest is None:
        return _block_report("invalid_bundle", load_err or "Bundle could not be loaded")

    schema_version = str(manifest.get("schema_version") or "")
    manifest_digest = str(manifest.get("manifest_digest") or "")
    raw_file_digests = manifest.get("file_digests")
    sig_alg = str(manifest.get("signature_alg") or "")
    norm_sig_alg = sig_alg.strip().lower()
    declared_digest_alg = str(manifest.get("digest_alg") or "").strip().lower()
    use_sha384 = declared_digest_alg == DEFAULT_DIGEST_ALG or norm_sig_alg in BUILTIN_PQC_ALGS
    digest_fn = hashlib.sha384 if use_sha384 else hashlib.sha256
    digest_re = _HEX96_RE if use_sha384 else _HEX64_RE
    digest_label = "SHA-384" if use_sha384 else "SHA-256"
    effective_signer = str(signer if signer is not None else (manifest.get("signer") or ""))

    # 1. Exact schema version check.
    if schema_version != SCHEMA_VERSION_V21:
        return _block_report(
            "schema_version_invalid",
            f"Expected schema_version {SCHEMA_VERSION_V21!r}, got {schema_version!r}",
            schema_version=schema_version,
            manifest_digest=manifest_digest,
            signature_alg=sig_alg,
            signer=effective_signer,
        )

    # 1b. Fail-closed key/bundle expiry timestamp check when declared.
    meta_for_expiry = manifest.get("metadata") if isinstance(manifest.get("metadata"), Mapping) else {}
    raw_expiry = (
        manifest.get("expires_at_epoch")
        or manifest.get("key_expires_at")
        or meta_for_expiry.get("expires_at_epoch")
        or meta_for_expiry.get("key_expires_at")
    )
    if raw_expiry is not None:
        try:
            expiry_epoch = float(raw_expiry)
        except (TypeError, ValueError):
            return _block_report(
                "invalid_expiry_timestamp",
                f"Invalid key expiry timestamp: {raw_expiry!r}",
                schema_version=schema_version,
                manifest_digest=manifest_digest,
                signature_alg=sig_alg,
                signer=effective_signer,
            )
        check_now = float(time.time() if now_epoch is None else now_epoch)
        if check_now >= expiry_epoch:
            return _block_report(
                "key_expired",
                f"Signing key or bundle expired at epoch {expiry_epoch} (now={check_now})",
                schema_version=schema_version,
                manifest_digest=manifest_digest,
                signature_alg=sig_alg,
                signer=effective_signer,
            )

    if not isinstance(raw_file_digests, Mapping):
        return _block_report(
            "invalid_file_digests",
            "Manifest 'file_digests' must be a mapping",
            schema_version=schema_version,
            manifest_digest=manifest_digest,
            signature_alg=sig_alg,
            signer=effective_signer,
        )

    # 2. Path traversal check on file_digests keys, files keys, and disk entries.
    file_digests: dict[str, str] = {}
    for rel_path, digest in raw_file_digests.items():
        try:
            safe_rel = _validate_rel_path(str(rel_path))
        except ValueError as exc:
            return _block_report(
                "path_traversal",
                str(exc),
                schema_version=schema_version,
                manifest_digest=manifest_digest,
                signature_alg=sig_alg,
                signer=effective_signer,
            )
        norm_digest = str(digest).strip().lower()
        if not digest_re.fullmatch(norm_digest):
            return _block_report(
                "invalid_file_digests",
                f"Malformed {digest_label} digest for {safe_rel!r}",
                schema_version=schema_version,
                manifest_digest=manifest_digest,
                signature_alg=sig_alg,
                signer=effective_signer,
            )
        file_digests[safe_rel] = norm_digest

    in_memory_files = manifest.get("files")
    if in_memory_files is not None:
        if not isinstance(in_memory_files, Mapping):
            return _block_report(
                "invalid_files",
                "Bundle 'files' must be a mapping",
                schema_version=schema_version,
                manifest_digest=manifest_digest,
                file_digests=file_digests,
                signature_alg=sig_alg,
                signer=effective_signer,
            )
        for rel_path in in_memory_files:
            try:
                _validate_rel_path(str(rel_path))
            except ValueError as exc:
                return _block_report(
                    "path_traversal",
                    str(exc),
                    schema_version=schema_version,
                    manifest_digest=manifest_digest,
                    file_digests=file_digests,
                    signature_alg=sig_alg,
                    signer=effective_signer,
                )

    disk_files: dict[str, Path] | None = None
    if effective_dir is not None:
        disk_files, scan_err = _scan_disk_files(effective_dir)
        if scan_err is not None:
            return _block_report(
                "path_traversal",
                scan_err,
                schema_version=schema_version,
                manifest_digest=manifest_digest,
                file_digests=file_digests,
                signature_alg=sig_alg,
                signer=effective_signer,
            )

    # 3. Canonical JSON manifest_digest verification.
    metadata = manifest.get("metadata")
    core = _build_core_manifest(
        schema_version,
        file_digests,
        metadata if isinstance(metadata, Mapping) else None,
        digest_alg=declared_digest_alg if declared_digest_alg else None,
    )
    expected_manifest_digest = digest_fn(canonical_manifest_bytes(core)).hexdigest()
    norm_declared_digest = manifest_digest.strip().lower()
    if not digest_re.fullmatch(norm_declared_digest) or not hmac.compare_digest(
        norm_declared_digest, expected_manifest_digest
    ):
        return _block_report(
            "manifest_digest_mismatch",
            f"manifest_digest does not match canonical manifest {digest_label}",
            schema_version=schema_version,
            manifest_digest=manifest_digest,
            file_digests=file_digests,
            signature_alg=sig_alg,
            signer=effective_signer,
        )

    # 4. Per-file SHA-256 verification (missing, extra, or tampered files).
    expected_keys = set(file_digests)
    if in_memory_files is not None:
        actual_keys = set(in_memory_files)
        extra = sorted(actual_keys - expected_keys)
        if extra:
            return _block_report(
                "extra_file",
                f"Unlisted file(s) in bundle: {', '.join(extra)}",
                schema_version=schema_version,
                manifest_digest=norm_declared_digest,
                file_digests=file_digests,
                signature_alg=sig_alg,
                signer=effective_signer,
            )
        missing = sorted(expected_keys - actual_keys)
        if missing:
            return _block_report(
                "missing_file",
                f"Missing file(s) in bundle: {', '.join(missing)}",
                schema_version=schema_version,
                manifest_digest=norm_declared_digest,
                file_digests=file_digests,
                signature_alg=sig_alg,
                signer=effective_signer,
            )
        for rel_path in sorted(expected_keys):
            try:
                raw = _deserialize_file_entry(in_memory_files[rel_path])
            except (ValueError, TypeError) as exc:
                return _block_report(
                    "invalid_file_content",
                    f"Invalid file entry for {rel_path!r}: {exc}",
                    schema_version=schema_version,
                    manifest_digest=norm_declared_digest,
                    file_digests=file_digests,
                    signature_alg=sig_alg,
                    signer=effective_signer,
                )
            actual_digest = digest_fn(raw).hexdigest()
            if not hmac.compare_digest(actual_digest, file_digests[rel_path]):
                return _block_report(
                    "file_digest_mismatch",
                    f"{digest_label} mismatch for file {rel_path!r}",
                    schema_version=schema_version,
                    manifest_digest=norm_declared_digest,
                    file_digests=file_digests,
                    signature_alg=sig_alg,
                    signer=effective_signer,
                )

    if disk_files is not None:
        actual_disk_keys = set(disk_files)
        extra = sorted(actual_disk_keys - expected_keys)
        if extra:
            return _block_report(
                "extra_file",
                f"Unlisted file(s) on disk: {', '.join(extra)}",
                schema_version=schema_version,
                manifest_digest=norm_declared_digest,
                file_digests=file_digests,
                signature_alg=sig_alg,
                signer=effective_signer,
            )
        missing = sorted(expected_keys - actual_disk_keys)
        if missing:
            return _block_report(
                "missing_file",
                f"Missing file(s) on disk: {', '.join(missing)}",
                schema_version=schema_version,
                manifest_digest=norm_declared_digest,
                file_digests=file_digests,
                signature_alg=sig_alg,
                signer=effective_signer,
            )
        for rel_path in sorted(expected_keys):
            try:
                raw = disk_files[rel_path].read_bytes()
            except OSError as exc:
                return _block_report(
                    "missing_file",
                    f"Failed to read file {rel_path!r}: {exc}",
                    schema_version=schema_version,
                    manifest_digest=norm_declared_digest,
                    file_digests=file_digests,
                    signature_alg=sig_alg,
                    signer=effective_signer,
                )
            actual_digest = digest_fn(raw).hexdigest()
            if not hmac.compare_digest(actual_digest, file_digests[rel_path]):
                return _block_report(
                    "file_digest_mismatch",
                    f"{digest_label} mismatch for file {rel_path!r}",
                    schema_version=schema_version,
                    manifest_digest=norm_declared_digest,
                    file_digests=file_digests,
                    signature_alg=sig_alg,
                    signer=effective_signer,
                )

    # 5. Signature verification (fail-closed, require_signature=True).
    signable = {**core, "manifest_digest": norm_declared_digest}
    if "signature" in manifest:
        signable["signature"] = manifest["signature"]
    if "signature_alg" in manifest:
        signable["signature_alg"] = manifest["signature_alg"]
    if "signer" in manifest:
        signable["signer"] = manifest["signer"]

    sig_result = verify_manifest_signature(
        signable,
        secret=secret,
        trusted_keys=trusted_keys,
        public_key=public_key,
        algorithm=sig_alg or None,
        signer=effective_signer or None,
        require_signature=True,
        pack_id=norm_declared_digest[:12],
        pqc_strict=pqc_strict,
        allow_legacy_ed25519=allow_legacy_ed25519,
    )
    if not sig_result.ok:
        return _block_report(
            sig_result.reason,
            sig_result.findings[0]["message"] if sig_result.findings else sig_result.reason,
            schema_version=schema_version,
            manifest_digest=norm_declared_digest,
            file_digests=file_digests,
            signature_alg=sig_alg,
            signer=effective_signer,
        )

    return SignedBundleV21Report(
        ok=True,
        verdict="ALLOW",
        reason="ok",
        schema_version=schema_version,
        manifest_digest=norm_declared_digest,
        file_digests=file_digests,
        signature_alg=sig_alg,
        signer=effective_signer,
        errors=(),
    )
