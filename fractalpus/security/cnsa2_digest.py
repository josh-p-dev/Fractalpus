"""CNSA 2.0 Digest Agility & Dual-Hash Checksum Verification (pure stdlib).

Defaults to CNSA 2.0 ``SHA-384`` (96-char hex digests) while supporting
``SHA-512`` (128-char hex) and backwards-compatible legacy ``SHA-256``
(64-char hex). Weak or deprecated algorithms (such as ``md5`` and ``sha1``)
are rejected fail-closed.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_DIGEST_ALG: str = "sha384"
ALLOWED_DIGEST_ALGS: frozenset[str] = frozenset({"sha384", "sha512", "sha256"})
LEGACY_DIGEST_ALGS: frozenset[str] = frozenset({"sha256"})
WEAK_OR_DEPRECATED_ALGS: frozenset[str] = frozenset(
    {"md2", "md4", "md5", "sha0", "sha1", "sha-1", "ripemd160"}
)

DIGEST_HEX_LENGTHS: dict[str, int] = {
    "sha256": 64,
    "sha384": 96,
    "sha512": 128,
}
_HEX_LENGTH_TO_ALG: dict[int, str] = {v: k for k, v in DIGEST_HEX_LENGTHS.items()}

SHA384SUMS_FILENAME: str = "SHA384SUMS.txt"
SHA256SUMS_FILENAME: str = "SHA256SUMS.txt"


def normalize_digest_alg(alg: str = DEFAULT_DIGEST_ALG) -> str:
    """Normalize and validate *alg* fail-closed against the CNSA 2.0 allowlist."""
    if not isinstance(alg, str) or not alg.strip():
        raise ValueError(f"Digest algorithm must be a non-empty string, got {alg!r}")
    normalized = alg.strip().lower().replace("-", "")
    if normalized in WEAK_OR_DEPRECATED_ALGS:
        raise ValueError(f"Rejected weak or deprecated digest algorithm: {alg!r}")
    if normalized not in ALLOWED_DIGEST_ALGS:
        raise ValueError(
            f"Unsupported digest algorithm {alg!r}; allowed: {sorted(ALLOWED_DIGEST_ALGS)}"
        )
    return normalized


def is_legacy_digest(alg: str) -> bool:
    """Return True iff *alg* is a legacy (non-CNSA 2.0 default) algorithm."""
    return normalize_digest_alg(alg) in LEGACY_DIGEST_ALGS


def digest_hex_length(alg: str = DEFAULT_DIGEST_ALG) -> int:
    """Return the expected lowercase hex string length for *alg*."""
    return DIGEST_HEX_LENGTHS[normalize_digest_alg(alg)]


def infer_digest_alg_from_hex(digest_hex: str) -> str:
    """Infer digest algorithm from hex length (64=sha256, 96=sha384, 128=sha512)."""
    if not isinstance(digest_hex, str):
        raise TypeError(f"digest_hex must be a string, got {type(digest_hex).__name__}")
    alg = _HEX_LENGTH_TO_ALG.get(len(digest_hex))
    if alg is None:
        raise ValueError(
            f"Cannot infer digest algorithm from hex length {len(digest_hex)}; "
            f"expected one of {sorted(_HEX_LENGTH_TO_ALG.keys())}"
        )
    return alg


def is_valid_digest_hex(value: Any, alg: str | None = None) -> bool:
    """Return True iff *value* is a valid hex digest matching *alg* (or any allowed alg)."""
    if not isinstance(value, str):
        return False
    if alg is None:
        if len(value) not in _HEX_LENGTH_TO_ALG:
            return False
    else:
        try:
            expected_len = digest_hex_length(alg)
        except ValueError:
            return False
        if len(value) != expected_len:
            return False
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True


def genesis_hash_for_alg(alg: str = DEFAULT_DIGEST_ALG) -> str:
    """Return the all-zero genesis hash string for *alg*."""
    return "0" * digest_hex_length(alg)


def empty_tree_root_for_alg(alg: str = DEFAULT_DIGEST_ALG) -> str:
    """Return the empty Merkle tree root hash H(b'') for *alg*."""
    return hash_bytes(b"", alg=alg)


def hash_raw_bytes(data: bytes, alg: str = DEFAULT_DIGEST_ALG) -> bytes:
    """Compute raw digest bytes for *data* using *alg* (default: ``sha384``)."""
    normalized = normalize_digest_alg(alg)
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"data must be bytes-like, got {type(data).__name__}")
    return hashlib.new(normalized, bytes(data)).digest()


def hash_bytes(data: bytes, alg: str = DEFAULT_DIGEST_ALG) -> str:
    """Compute lowercase hex digest for *data* using *alg* (default: ``sha384``)."""
    return hash_raw_bytes(data, alg=alg).hex()


@dataclass(frozen=True)
class DigestVerificationResult:
    """Constant-time digest verification outcome with legacy awareness."""

    ok: bool
    alg: str
    legacy_digest: bool
    expected_hex: str
    actual_hex: str
    reason: str = "ok"

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "alg": self.alg,
            "legacy_digest": self.legacy_digest,
            "expected_hex": self.expected_hex,
            "actual_hex": self.actual_hex,
            "reason": self.reason,
        }


def verify_digest(
    data: bytes,
    expected_hex: str,
    alg: str = DEFAULT_DIGEST_ALG,
) -> DigestVerificationResult:
    """Verify *data* against *expected_hex* in constant time.

    Fails closed (``ok=False``) on weak/deprecated algorithms, malformed hex,
    or digest mismatch.
    """
    try:
        normalized = normalize_digest_alg(alg)
    except ValueError as exc:
        return DigestVerificationResult(
            ok=False,
            alg=str(alg),
            legacy_digest=False,
            expected_hex=str(expected_hex),
            actual_hex="",
            reason=str(exc),
        )

    legacy = normalized in LEGACY_DIGEST_ALGS
    if not isinstance(expected_hex, str) or not is_valid_digest_hex(expected_hex, normalized):
        return DigestVerificationResult(
            ok=False,
            alg=normalized,
            legacy_digest=legacy,
            expected_hex=str(expected_hex),
            actual_hex="",
            reason=f"invalid {normalized} hex digest",
        )

    actual = hash_bytes(data, alg=normalized)
    if not hmac.compare_digest(actual.lower(), expected_hex.lower()):
        return DigestVerificationResult(
            ok=False,
            alg=normalized,
            legacy_digest=legacy,
            expected_hex=expected_hex.lower(),
            actual_hex=actual,
            reason=f"{normalized} digest mismatch",
        )

    return DigestVerificationResult(
        ok=True,
        alg=normalized,
        legacy_digest=legacy,
        expected_hex=expected_hex.lower(),
        actual_hex=actual,
        reason="ok",
    )


@dataclass(frozen=True)
class DualChecksumManifest:
    """Paired ``SHA384SUMS.txt`` and ``SHA256SUMS.txt`` manifest."""

    sha384: dict[str, str]
    sha256: dict[str, str]
    sha384sums_text: str
    sha256sums_text: str
    sha384sums_path: Path | None = None
    sha256sums_path: Path | None = None


@dataclass(frozen=True)
class DualChecksumVerificationResult:
    """Result of verifying paired ``SHA384SUMS.txt`` and ``SHA256SUMS.txt`` files."""

    ok: bool
    reason: str
    verified_files: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "verified_files": list(self.verified_files),
            "failures": list(self.failures),
            "details": dict(self.details),
        }


def _parse_checksum_file(path: Path, alg: str) -> tuple[dict[str, str], list[str]]:
    """Parse a standard ``<hex>  <filename>`` checksum file."""
    entries: dict[str, str] = {}
    errors: list[str] = []
    if not path.is_file():
        return entries, [f"missing checksum file: {path.name}"]

    expected_len = digest_hex_length(alg)
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return entries, [f"failed to read {path.name}: {exc}"]

    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            errors.append(f"{path.name}:{line_no}: malformed checksum line")
            continue
        digest_hex, filename = parts[0].strip(), parts[1].strip()
        filename = filename.removeprefix("*")
        if not filename:
            errors.append(f"{path.name}:{line_no}: empty filename")
            continue
        if len(digest_hex) != expected_len or not is_valid_digest_hex(digest_hex, alg):
            errors.append(f"{path.name}:{line_no}: invalid {alg} digest for {filename}")
            continue
        if filename in entries:
            errors.append(f"{path.name}:{line_no}: duplicate entry for {filename}")
            continue
        entries[filename] = digest_hex.lower()

    if not entries and not errors:
        errors.append(f"{path.name}: empty checksum file")
    return entries, errors


def generate_dual_checksums(
    paths: Iterable[Path | str],
    *,
    output_dir: Path | str | None = None,
    base_dir: Path | str | None = None,
) -> DualChecksumManifest:
    """Compute paired SHA-384 and SHA-256 checksums for *paths*.

    If *output_dir* is provided, writes ``SHA384SUMS.txt`` and ``SHA256SUMS.txt``.
    """
    base_path = Path(base_dir).resolve() if base_dir is not None else None
    sha384_map: dict[str, str] = {}
    sha256_map: dict[str, str] = {}

    for raw_path in paths:
        file_path = Path(raw_path)
        if not file_path.is_file():
            raise FileNotFoundError(f"Checksum target file not found: {file_path}")
        if base_path is not None:
            rel_name = file_path.resolve().relative_to(base_path).as_posix()
        else:
            rel_name = file_path.name
        data = file_path.read_bytes()
        sha384_map[rel_name] = hash_bytes(data, alg="sha384")
        sha256_map[rel_name] = hash_bytes(data, alg="sha256")

    ordered_names = sorted(sha384_map.keys())
    sha384_text = "".join(f"{sha384_map[name]}  {name}\n" for name in ordered_names)
    sha256_text = "".join(f"{sha256_map[name]}  {name}\n" for name in ordered_names)

    sha384_path: Path | None = None
    sha256_path: Path | None = None
    if output_dir is not None:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        sha384_path = out / SHA384SUMS_FILENAME
        sha256_path = out / SHA256SUMS_FILENAME
        sha384_path.write_text(sha384_text, encoding="utf-8", newline="\n")
        sha256_path.write_text(sha256_text, encoding="utf-8", newline="\n")

    return DualChecksumManifest(
        sha384={k: sha384_map[k] for k in ordered_names},
        sha256={k: sha256_map[k] for k in ordered_names},
        sha384sums_text=sha384_text,
        sha256sums_text=sha256_text,
        sha384sums_path=sha384_path,
        sha256sums_path=sha256_path,
    )


def verify_dual_checksums(
    base_dir: Path | str,
    *,
    sha384sums_path: Path | str | None = None,
    sha256sums_path: Path | str | None = None,
) -> DualChecksumVerificationResult:
    """Verify paired ``SHA384SUMS.txt`` and ``SHA256SUMS.txt`` against *base_dir*."""
    root = Path(base_dir)
    p384 = Path(sha384sums_path) if sha384sums_path is not None else root / SHA384SUMS_FILENAME
    p256 = Path(sha256sums_path) if sha256sums_path is not None else root / SHA256SUMS_FILENAME

    entries384, errors384 = _parse_checksum_file(p384, "sha384")
    entries256, errors256 = _parse_checksum_file(p256, "sha256")
    failures: list[str] = [*errors384, *errors256]

    if failures:
        return DualChecksumVerificationResult(
            ok=False,
            reason="; ".join(failures),
            failures=tuple(failures),
            details={"sha384_count": len(entries384), "sha256_count": len(entries256)},
        )

    set384 = set(entries384.keys())
    set256 = set(entries256.keys())
    if set384 != set256:
        missing_in_256 = sorted(set384 - set256)
        missing_in_384 = sorted(set256 - set384)
        msg_parts: list[str] = []
        if missing_in_256:
            msg_parts.append(f"missing in SHA256SUMS: {missing_in_256}")
        if missing_in_384:
            msg_parts.append(f"missing in SHA384SUMS: {missing_in_384}")
        reason = "; ".join(msg_parts)
        return DualChecksumVerificationResult(
            ok=False,
            reason=reason,
            failures=(reason,),
            details={
                "missing_in_sha256sums": missing_in_256,
                "missing_in_sha384sums": missing_in_384,
            },
        )

    verified: list[str] = []
    for filename in sorted(set384):
        target = root / filename
        if not target.is_file():
            failures.append(f"missing artifact: {filename}")
            continue
        data = target.read_bytes()
        r384 = verify_digest(data, entries384[filename], alg="sha384")
        r256 = verify_digest(data, entries256[filename], alg="sha256")
        if not r384.ok:
            failures.append(f"{filename}: {r384.reason}")
        if not r256.ok:
            failures.append(f"{filename}: {r256.reason}")
        if r384.ok and r256.ok:
            verified.append(filename)

    if failures:
        return DualChecksumVerificationResult(
            ok=False,
            reason="; ".join(failures),
            verified_files=tuple(verified),
            failures=tuple(failures),
            details={"file_count": len(set384)},
        )

    return DualChecksumVerificationResult(
        ok=True,
        reason="ok",
        verified_files=tuple(verified),
        details={"file_count": len(verified), "algorithms": ["sha384", "sha256"]},
    )


def verify_cnsa2_algorithm_agility_matrix(
    *,
    pqc_strict: bool = True,
    approved_algorithms: Iterable[str] | None = None,
    deprecated_algorithms: Iterable[str] | None = None,
    probe_payload: bytes = b"cnsa2-pqc-agility-probe",
) -> Any:
    """Run the CNSA 2.0 PQC algorithm-agility matrix via lazy import."""
    from fractalpus.security.pqc_algorithm_agility_matrix import (
        run_pqc_algorithm_agility_matrix,
    )

    return run_pqc_algorithm_agility_matrix(
        pqc_strict=pqc_strict,
        approved_algorithms=approved_algorithms,
        deprecated_algorithms=deprecated_algorithms,
        probe_payload=probe_payload,
    )


def verify_cnsa2_dual_envelope_chain(
    links: Iterable[Any],
    payloads: Iterable[bytes],
    *,
    slh_public_key: bytes,
    ml_dsa_public_key: bytes,
    ml_dsa_87_backend: Any = None,
) -> Any:
    """Verify a CNSA 2.0 dual-envelope chain via lazy import."""
    from fractalpus.security.pqc_dual_envelope_attestation import (
        verify_dual_envelope_chain,
    )

    return verify_dual_envelope_chain(
        list(links),
        list(payloads),
        slh_public_key=slh_public_key,
        ml_dsa_public_key=ml_dsa_public_key,
        ml_dsa_87_backend=ml_dsa_87_backend,
    )
