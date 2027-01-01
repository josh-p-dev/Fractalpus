"""Offline PQC (FIPS 204/205 + SHA-384) + SLSA L3 + CycloneDX 1.5 Attestation Verifier.

Verifies self-contained offline attestation bundles carrying:
- A crypto-agile PQC Signature Envelope v2 (SLH-DSA / ML-DSA-87 hook)
- A CNSA 2.0 digest algorithm policy (SHA-384 default, SHA-512 allowed)
- An in-toto SLSA v1 (L3) provenance statement
- A CycloneDX 1.5 Software Bill of Materials (SBOM)

Pure Python 3.10+ standard library only; ``python -I`` safe; zero network calls.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from fractalpus.merkle_provenance.ledger import canonical_json_bytes
from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    WEAK_OR_DEPRECATED_ALGS,
    hash_bytes,
    is_valid_digest_hex,
    normalize_digest_alg,
)
from fractalpus.security.pqc_crypto import (
    BUILTIN_PQC_ALGS,
    DEPRECATED_ALGS,
    ERR_BACKEND_UNAVAILABLE,
    ERR_DEPRECATED_ALG_BLOCKED,
    ERR_MALFORMED_ENVELOPE,
    ERR_UNSUPPORTED_ALG,
    ML_DSA_87_ALG,
    SignatureEnvelopeV2,
    verify_envelope,
)

ATTESTATION_BUNDLE_SCHEMA_VERSION: Final[str] = "1.0"
CNSA2_DIGEST_ALGS: Final[frozenset[str]] = frozenset({"sha384", "sha512"})
ALLOWED_PQC_SIG_ALGS: Final[frozenset[str]] = frozenset(
    (*BUILTIN_PQC_ALGS, ML_DSA_87_ALG)
)
SLSA_PROVENANCE_V1_TYPES: Final[frozenset[str]] = frozenset(
    {
        "https://slsa.dev/provenance/v1",
        "https://slsa.dev/provenance/v1.0",
    }
)
CYCLONEDX_BOM_FORMAT: Final[str] = "CycloneDX"
CYCLONEDX_SPEC_VERSION: Final[str] = "1.5"

WEAK_SIGNATURE_ALGS: Final[frozenset[str]] = frozenset(
    {
        *DEPRECATED_ALGS,
        "ed25519",
        "rsa",
        "ecdsa",
        "dsa",
        "es256",
        "rs256",
        "ps256",
        "sha1",
        "md5",
    }
)
_WEAK_SIG_SUBSTRINGS: Final[tuple[str, ...]] = (
    "ed25519",
    "rsa",
    "ecdsa",
    "dsa",
    "es256",
    "rs256",
    "ps256",
    "sha1",
    "md5",
)
_EXTRA_WEAK_DIGEST_NAMES: Final[frozenset[str]] = frozenset(
    {
        *WEAK_OR_DEPRECATED_ALGS,
        "sha1",
        "sha0",
        "md5",
        "md4",
        "md2",
        "ripemd160",
    }
)

# Structured failure reason codes
REASON_MALFORMED_BUNDLE: Final[str] = "MALFORMED_BUNDLE"
REASON_MALFORMED_ENVELOPE: Final[str] = "MALFORMED_ENVELOPE"
REASON_DEPRECATED_OR_WEAK_SIGNATURE_ALG: Final[str] = "DEPRECATED_OR_WEAK_SIGNATURE_ALG"
REASON_UNSUPPORTED_SIGNATURE_ALG: Final[str] = "UNSUPPORTED_SIGNATURE_ALG"
REASON_SIGNER_PUBLIC_KEY_MISSING: Final[str] = "SIGNER_PUBLIC_KEY_MISSING"
REASON_SIGNER_PUBLIC_KEY_INVALID: Final[str] = "SIGNER_PUBLIC_KEY_INVALID"
REASON_SIGNER_PUBLIC_KEY_MISMATCH: Final[str] = "SIGNER_PUBLIC_KEY_MISMATCH"
REASON_PQC_SIGNATURE_INVALID: Final[str] = "PQC_SIGNATURE_INVALID"
REASON_PQC_BACKEND_UNAVAILABLE: Final[str] = "PQC_BACKEND_UNAVAILABLE"
REASON_WEAK_DIGEST_ALG: Final[str] = "WEAK_DIGEST_ALG"
REASON_NON_CNSA2_DIGEST_ALG: Final[str] = "NON_CNSA2_DIGEST_ALG"
REASON_SLSA_STATEMENT_INVALID: Final[str] = "SLSA_STATEMENT_INVALID"
REASON_SLSA_PREDICATE_TYPE_INVALID: Final[str] = "SLSA_PREDICATE_TYPE_INVALID"
REASON_SLSA_BUILD_DEFINITION_INVALID: Final[str] = "SLSA_BUILD_DEFINITION_INVALID"
REASON_SLSA_RUN_DETAILS_INVALID: Final[str] = "SLSA_RUN_DETAILS_INVALID"
REASON_SLSA_BUILDER_ID_MISSING: Final[str] = "SLSA_BUILDER_ID_MISSING"
REASON_SLSA_SUBJECT_MISSING: Final[str] = "SLSA_SUBJECT_MISSING"
REASON_SLSA_SUBJECT_DIGEST_INVALID: Final[str] = "SLSA_SUBJECT_DIGEST_INVALID"
REASON_SLSA_SUBJECT_DIGEST_MISMATCH: Final[str] = "SLSA_SUBJECT_DIGEST_MISMATCH"
REASON_SBOM_INVALID: Final[str] = "SBOM_INVALID"
REASON_SBOM_FORMAT_INVALID: Final[str] = "SBOM_FORMAT_INVALID"
REASON_SBOM_SPEC_VERSION_INVALID: Final[str] = "SBOM_SPEC_VERSION_INVALID"
REASON_SBOM_COMPONENTS_MISSING: Final[str] = "SBOM_COMPONENTS_MISSING"
REASON_SBOM_COMPONENT_INVALID: Final[str] = "SBOM_COMPONENT_INVALID"
REASON_SBOM_COMPONENT_DIGEST_INVALID: Final[str] = "SBOM_COMPONENT_DIGEST_INVALID"
REASON_SBOM_COMPONENT_DIGEST_MISMATCH: Final[str] = "SBOM_COMPONENT_DIGEST_MISMATCH"

__all__ = [
    "ALLOWED_PQC_SIG_ALGS",
    "ATTESTATION_BUNDLE_SCHEMA_VERSION",
    "CNSA2_DIGEST_ALGS",
    "CYCLONEDX_BOM_FORMAT",
    "CYCLONEDX_SPEC_VERSION",
    "SLSA_PROVENANCE_V1_TYPES",
    "WEAK_SIGNATURE_ALGS",
    "AttestationBundle",
    "AttestationVerificationResult",
    "verify_offline_attestation_bundle",
]


def _normalize_digest_name(alg: str) -> str:
    """Normalize digest name such as ``SHA-384`` -> ``sha384``, ``SHA-1`` -> ``sha1``."""
    return alg.strip().lower().replace("-", "").replace("_", "")


def _is_weak_digest_name(alg: str) -> bool:
    norm = _normalize_digest_name(alg)
    return norm in _EXTRA_WEAK_DIGEST_NAMES


def _is_weak_or_deprecated_sig_alg(alg: str) -> bool:
    norm = alg.strip().lower()
    if norm in ALLOWED_PQC_SIG_ALGS:
        return False
    if norm in WEAK_SIGNATURE_ALGS:
        return True
    return any(token in norm for token in _WEAK_SIG_SUBSTRINGS)


def _decode_b64_strict(raw: str) -> bytes | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return base64.b64decode(raw.encode("ascii"), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError):
        return None


def _record_error(
    reason_codes: list[str],
    errors: list[str],
    code: str,
    message: str,
) -> None:
    if code not in reason_codes:
        reason_codes.append(code)
    errors.append(message)


@dataclass(frozen=True)
class AttestationBundle:
    """Offline-verifiable PQC + SLSA L3 + CycloneDX 1.5 attestation bundle."""

    schema_version: str = ATTESTATION_BUNDLE_SCHEMA_VERSION
    slsa_statement: dict[str, Any] = field(default_factory=dict)
    sbom: dict[str, Any] = field(default_factory=dict)
    signature_envelope: SignatureEnvelopeV2 | dict[str, Any] = field(default_factory=dict)
    signer_public_key_b64: str = ""
    digest_alg: str = DEFAULT_DIGEST_ALG

    def canonical_payload_bytes(self) -> bytes:
        """Return deterministic canonical JSON bytes covered by the PQC signature."""
        return canonical_json_bytes(
            {
                "schema_version": self.schema_version,
                "digest_alg": self.digest_alg,
                "slsa_statement": self.slsa_statement,
                "sbom": self.sbom,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize bundle to a plain JSON-compatible dictionary."""
        if isinstance(self.signature_envelope, SignatureEnvelopeV2):
            env_dict = self.signature_envelope.to_dict()
        else:
            env_dict = dict(self.signature_envelope)
        return {
            "schema_version": self.schema_version,
            "digest_alg": self.digest_alg,
            "slsa_statement": dict(self.slsa_statement),
            "sbom": dict(self.sbom),
            "signature_envelope": env_dict,
            "signer_public_key_b64": self.signer_public_key_b64,
        }

    def to_json(self, *, indent: int | None = None) -> str:
        """Serialize bundle to deterministic UTF-8 JSON text."""
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AttestationBundle:
        """Parse a mapping into an :class:`AttestationBundle`."""
        if not isinstance(data, Mapping):
            raise TypeError(
                f"Expected mapping for AttestationBundle, got {type(data).__name__}"
            )
        schema_version = data.get("schema_version", ATTESTATION_BUNDLE_SCHEMA_VERSION)
        if not isinstance(schema_version, str):
            raise TypeError("schema_version must be a string")

        digest_alg = data.get("digest_alg", DEFAULT_DIGEST_ALG)
        if not isinstance(digest_alg, str):
            raise TypeError("digest_alg must be a string")

        slsa_statement = data.get("slsa_statement", {})
        if not isinstance(slsa_statement, Mapping):
            raise TypeError("slsa_statement must be a mapping")

        sbom = data.get("sbom", {})
        if not isinstance(sbom, Mapping):
            raise TypeError("sbom must be a mapping")

        raw_env = data.get("signature_envelope", {})
        if isinstance(raw_env, SignatureEnvelopeV2):
            env: SignatureEnvelopeV2 | dict[str, Any] = raw_env
        elif isinstance(raw_env, Mapping):
            env = dict(raw_env)
        else:
            raise TypeError("signature_envelope must be a SignatureEnvelopeV2 or mapping")

        signer_pk_b64 = data.get("signer_public_key_b64", "")
        if not isinstance(signer_pk_b64, str):
            raise TypeError("signer_public_key_b64 must be a string")

        return cls(
            schema_version=schema_version,
            slsa_statement=dict(slsa_statement),
            sbom=dict(sbom),
            signature_envelope=env,
            signer_public_key_b64=signer_pk_b64,
            digest_alg=digest_alg,
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> AttestationBundle:
        """Deserialize a JSON string or UTF-8 bytes into an :class:`AttestationBundle`."""
        if not isinstance(raw, (str, bytes)):
            raise TypeError(f"Expected str or bytes, got {type(raw).__name__}")
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        parsed = json.loads(text)
        if not isinstance(parsed, Mapping):
            raise TypeError("JSON root must be an object")
        return cls.from_dict(parsed)


@dataclass(frozen=True)
class AttestationVerificationResult:
    """Structured fail-closed outcome of offline attestation bundle verification."""

    valid: bool
    reason_codes: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    signature_alg: str = ""
    digest_alg: str = ""
    slsa_builder_id: str = ""
    sbom_component_count: int = 0
    verified_subjects: int = 0
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize verification result to a plain JSON-friendly dict."""
        return {
            "valid": self.valid,
            "reason_codes": list(self.reason_codes),
            "errors": list(self.errors),
            "signature_alg": self.signature_alg,
            "digest_alg": self.digest_alg,
            "slsa_builder_id": self.slsa_builder_id,
            "sbom_component_count": self.sbom_component_count,
            "verified_subjects": self.verified_subjects,
            "details": dict(self.details),
        }


def _validate_bundle_digest_alg(
    raw_alg: Any,
    reason_codes: list[str],
    errors: list[str],
) -> str:
    if not isinstance(raw_alg, str) or not raw_alg.strip():
        _record_error(
            reason_codes,
            errors,
            REASON_NON_CNSA2_DIGEST_ALG,
            "Bundle digest_alg must be a non-empty string",
        )
        return ""

    if _is_weak_digest_name(raw_alg):
        _record_error(
            reason_codes,
            errors,
            REASON_WEAK_DIGEST_ALG,
            f"Weak or deprecated bundle digest algorithm rejected: {raw_alg!r}",
        )
        return _normalize_digest_name(raw_alg)

    try:
        normalized = normalize_digest_alg(raw_alg)
    except ValueError as exc:
        _record_error(
            reason_codes,
            errors,
            REASON_NON_CNSA2_DIGEST_ALG,
            str(exc),
        )
        return _normalize_digest_name(raw_alg)

    if normalized not in CNSA2_DIGEST_ALGS:
        _record_error(
            reason_codes,
            errors,
            REASON_NON_CNSA2_DIGEST_ALG,
            f"Non-CNSA 2.0 digest algorithm rejected: {normalized!r}; allowed: {sorted(CNSA2_DIGEST_ALGS)}",
        )
    return normalized


def _resolve_public_key(
    bundle: AttestationBundle,
    public_key: bytes | None,
    reason_codes: list[str],
    errors: list[str],
) -> bytes | None:
    embedded_pk: bytes | None = None
    if bundle.signer_public_key_b64:
        embedded_pk = _decode_b64_strict(bundle.signer_public_key_b64)
        if embedded_pk is None:
            _record_error(
                reason_codes,
                errors,
                REASON_SIGNER_PUBLIC_KEY_INVALID,
                "Embedded signer_public_key_b64 is not valid base64",
            )
            return None

    if public_key is not None:
        if not isinstance(public_key, (bytes, bytearray, memoryview)):
            _record_error(
                reason_codes,
                errors,
                REASON_SIGNER_PUBLIC_KEY_INVALID,
                "Explicit public_key must be bytes",
            )
            return None
        explicit = bytes(public_key)
        if embedded_pk is not None and not hmac.compare_digest(explicit, embedded_pk):
            _record_error(
                reason_codes,
                errors,
                REASON_SIGNER_PUBLIC_KEY_MISMATCH,
                "Explicit public_key does not match embedded signer_public_key_b64",
            )
            return None
        return explicit

    if embedded_pk is not None:
        return embedded_pk

    _record_error(
        reason_codes,
        errors,
        REASON_SIGNER_PUBLIC_KEY_MISSING,
        "No signer public key provided or embedded in bundle",
    )
    return None


def _verify_pqc_signature(
    bundle: AttestationBundle,
    public_key: bytes | None,
    *,
    pqc_strict: bool,
    reason_codes: list[str],
    errors: list[str],
) -> str:
    env = bundle.signature_envelope
    raw_alg = ""
    if isinstance(env, SignatureEnvelopeV2):
        raw_alg = env.alg
    elif isinstance(env, Mapping):
        alg_val = env.get("alg")
        raw_alg = alg_val if isinstance(alg_val, str) else ""
    else:
        _record_error(
            reason_codes,
            errors,
            REASON_MALFORMED_ENVELOPE,
            "signature_envelope must be a SignatureEnvelopeV2 or mapping",
        )
        return ""

    sig_alg = raw_alg.strip().lower()
    if not sig_alg:
        _record_error(
            reason_codes,
            errors,
            REASON_MALFORMED_ENVELOPE,
            "signature_envelope is missing a valid alg field",
        )
        return ""

    if _is_weak_or_deprecated_sig_alg(sig_alg):
        _record_error(
            reason_codes,
            errors,
            REASON_DEPRECATED_OR_WEAK_SIGNATURE_ALG,
            f"Deprecated or weak signature algorithm rejected: {sig_alg!r}",
        )
        return sig_alg

    if sig_alg not in ALLOWED_PQC_SIG_ALGS:
        _record_error(
            reason_codes,
            errors,
            REASON_UNSUPPORTED_SIGNATURE_ALG,
            f"Unsupported signature algorithm: {sig_alg!r}",
        )
        return sig_alg

    effective_pk = _resolve_public_key(bundle, public_key, reason_codes, errors)
    if effective_pk is None:
        return sig_alg

    try:
        canonical_payload = bundle.canonical_payload_bytes()
    except (TypeError, ValueError) as exc:
        _record_error(
            reason_codes,
            errors,
            REASON_MALFORMED_BUNDLE,
            f"Failed to serialize canonical attestation payload: {exc}",
        )
        return sig_alg

    env_input: SignatureEnvelopeV2 | dict[str, Any]
    env_input = env if isinstance(env, SignatureEnvelopeV2) else dict(env)
    sig_res = verify_envelope(
        env_input,
        effective_pk,
        payload=canonical_payload,
        pqc_strict=pqc_strict,
    )
    if not sig_res.ok:
        code = sig_res.error_code or ""
        if code == ERR_DEPRECATED_ALG_BLOCKED:
            mapped = REASON_DEPRECATED_OR_WEAK_SIGNATURE_ALG
        elif code == ERR_BACKEND_UNAVAILABLE:
            mapped = REASON_PQC_BACKEND_UNAVAILABLE
        elif code == ERR_UNSUPPORTED_ALG:
            mapped = REASON_UNSUPPORTED_SIGNATURE_ALG
        elif code == ERR_MALFORMED_ENVELOPE:
            mapped = REASON_MALFORMED_ENVELOPE
        else:
            mapped = REASON_PQC_SIGNATURE_INVALID
        _record_error(
            reason_codes,
            errors,
            mapped,
            sig_res.detail or f"Signature verification failed ({code or 'unknown'})",
        )
    return sig_alg


def _validate_slsa_statement(
    statement: Any,
    subject_payloads: Mapping[str, bytes] | None,
    reason_codes: list[str],
    errors: list[str],
) -> tuple[str, int]:
    if not isinstance(statement, Mapping):
        _record_error(
            reason_codes,
            errors,
            REASON_SLSA_STATEMENT_INVALID,
            "slsa_statement must be a mapping",
        )
        return "", 0

    predicate_type = statement.get("predicateType")
    if not isinstance(predicate_type, str) or predicate_type not in SLSA_PROVENANCE_V1_TYPES:
        _record_error(
            reason_codes,
            errors,
            REASON_SLSA_PREDICATE_TYPE_INVALID,
            f"Invalid SLSA predicateType: {predicate_type!r}",
        )

    builder_id = ""
    predicate = statement.get("predicate")
    if not isinstance(predicate, Mapping):
        _record_error(
            reason_codes,
            errors,
            REASON_SLSA_BUILD_DEFINITION_INVALID,
            "SLSA predicate must be a mapping",
        )
    else:
        build_def = predicate.get("buildDefinition")
        if not isinstance(build_def, Mapping):
            _record_error(
                reason_codes,
                errors,
                REASON_SLSA_BUILD_DEFINITION_INVALID,
                "SLSA predicate.buildDefinition must be a non-empty mapping",
            )
        else:
            build_type = build_def.get("buildType")
            ext_params = build_def.get("externalParameters")
            if (
                not isinstance(build_type, str)
                or not build_type.strip()
                or not isinstance(ext_params, Mapping)
            ):
                _record_error(
                    reason_codes,
                    errors,
                    REASON_SLSA_BUILD_DEFINITION_INVALID,
                    "SLSA buildDefinition requires non-empty buildType and externalParameters mapping",
                )

        run_details = predicate.get("runDetails")
        if not isinstance(run_details, Mapping):
            _record_error(
                reason_codes,
                errors,
                REASON_SLSA_RUN_DETAILS_INVALID,
                "SLSA predicate.runDetails must be a mapping",
            )
        else:
            builder = run_details.get("builder")
            metadata = run_details.get("metadata")
            if not isinstance(builder, Mapping):
                _record_error(
                    reason_codes,
                    errors,
                    REASON_SLSA_BUILDER_ID_MISSING,
                    "SLSA runDetails.builder must be a mapping with non-empty id",
                )
            else:
                raw_id = builder.get("id")
                if not isinstance(raw_id, str) or not raw_id.strip():
                    _record_error(
                        reason_codes,
                        errors,
                        REASON_SLSA_BUILDER_ID_MISSING,
                        "SLSA runDetails.builder.id is missing or empty",
                    )
                else:
                    builder_id = raw_id.strip()
            if not isinstance(metadata, Mapping):
                _record_error(
                    reason_codes,
                    errors,
                    REASON_SLSA_RUN_DETAILS_INVALID,
                    "SLSA runDetails.metadata must be a mapping",
                )

    subjects = statement.get("subject")
    if not isinstance(subjects, list) or not subjects:
        _record_error(
            reason_codes,
            errors,
            REASON_SLSA_SUBJECT_MISSING,
            "SLSA statement.subject must be a non-empty list",
        )
        return builder_id, 0

    verified_subjects = 0
    for idx, subj in enumerate(subjects):
        if not isinstance(subj, Mapping):
            _record_error(
                reason_codes,
                errors,
                REASON_SLSA_SUBJECT_DIGEST_INVALID,
                f"SLSA subject[{idx}] must be a mapping",
            )
            continue

        subj_name = subj.get("name")
        if not isinstance(subj_name, str) or not subj_name.strip():
            _record_error(
                reason_codes,
                errors,
                REASON_SLSA_SUBJECT_DIGEST_INVALID,
                f"SLSA subject[{idx}] must have a non-empty name",
            )
            continue

        digest_map = subj.get("digest")
        if not isinstance(digest_map, Mapping) or not digest_map:
            _record_error(
                reason_codes,
                errors,
                REASON_SLSA_SUBJECT_DIGEST_INVALID,
                f"SLSA subject {subj_name!r} is missing a digest mapping",
            )
            continue

        cnsa_digests: list[tuple[str, str]] = []
        for raw_alg, raw_hex in digest_map.items():
            if not isinstance(raw_alg, str):
                _record_error(
                    reason_codes,
                    errors,
                    REASON_SLSA_SUBJECT_DIGEST_INVALID,
                    f"SLSA subject {subj_name!r} has non-string digest key",
                )
                continue
            if _is_weak_digest_name(raw_alg):
                _record_error(
                    reason_codes,
                    errors,
                    REASON_WEAK_DIGEST_ALG,
                    f"Weak digest algorithm {raw_alg!r} in SLSA subject {subj_name!r}",
                )
                continue
            norm_alg = _normalize_digest_name(raw_alg)
            if norm_alg in CNSA2_DIGEST_ALGS:
                if is_valid_digest_hex(raw_hex, alg=norm_alg):
                    cnsa_digests.append((norm_alg, str(raw_hex).lower()))
                else:
                    _record_error(
                        reason_codes,
                        errors,
                        REASON_SLSA_SUBJECT_DIGEST_INVALID,
                        f"Invalid {norm_alg} hex digest for SLSA subject {subj_name!r}",
                    )

        if not cnsa_digests:
            _record_error(
                reason_codes,
                errors,
                REASON_SLSA_SUBJECT_DIGEST_INVALID,
                f"SLSA subject {subj_name!r} lacks a valid CNSA 2.0 digest (sha384/sha512)",
            )
            continue

        if subject_payloads is not None and subj_name in subject_payloads:
            payload = subject_payloads[subj_name]
            matched_all = True
            for norm_alg, expected_hex in cnsa_digests:
                actual_hex = hash_bytes(payload, alg=norm_alg)
                if not hmac.compare_digest(actual_hex, expected_hex):
                    matched_all = False
                    _record_error(
                        reason_codes,
                        errors,
                        REASON_SLSA_SUBJECT_DIGEST_MISMATCH,
                        f"SLSA subject {subj_name!r} {norm_alg} digest mismatch",
                    )
            if matched_all:
                verified_subjects += 1
        elif subject_payloads is None:
            verified_subjects += 1

    return builder_id, verified_subjects


def _validate_cyclonedx_sbom(
    sbom: Any,
    component_payloads: Mapping[str, bytes] | None,
    reason_codes: list[str],
    errors: list[str],
) -> int:
    if not isinstance(sbom, Mapping):
        _record_error(
            reason_codes,
            errors,
            REASON_SBOM_INVALID,
            "sbom must be a mapping",
        )
        return 0

    bom_format = sbom.get("bomFormat")
    if bom_format != CYCLONEDX_BOM_FORMAT:
        _record_error(
            reason_codes,
            errors,
            REASON_SBOM_FORMAT_INVALID,
            f"Invalid SBOM bomFormat: expected {CYCLONEDX_BOM_FORMAT!r}, got {bom_format!r}",
        )

    spec_version = sbom.get("specVersion")
    if spec_version != CYCLONEDX_SPEC_VERSION:
        _record_error(
            reason_codes,
            errors,
            REASON_SBOM_SPEC_VERSION_INVALID,
            f"Invalid SBOM specVersion: expected {CYCLONEDX_SPEC_VERSION!r}, got {spec_version!r}",
        )

    components = sbom.get("components")
    if not isinstance(components, list) or not components:
        _record_error(
            reason_codes,
            errors,
            REASON_SBOM_COMPONENTS_MISSING,
            "CycloneDX SBOM must include a non-empty components list",
        )
        return 0

    for idx, comp in enumerate(components):
        if not isinstance(comp, Mapping):
            _record_error(
                reason_codes,
                errors,
                REASON_SBOM_COMPONENT_INVALID,
                f"SBOM component[{idx}] must be a mapping",
            )
            continue

        comp_name = comp.get("name")
        if not isinstance(comp_name, str) or not comp_name.strip():
            _record_error(
                reason_codes,
                errors,
                REASON_SBOM_COMPONENT_INVALID,
                f"SBOM component[{idx}] must have a non-empty name",
            )
            continue

        bom_ref = comp.get("bom-ref")
        hashes = comp.get("hashes")
        if not isinstance(hashes, list) or not hashes:
            _record_error(
                reason_codes,
                errors,
                REASON_SBOM_COMPONENT_DIGEST_INVALID,
                f"SBOM component {comp_name!r} must have a non-empty hashes list",
            )
            continue

        cnsa_hashes: list[tuple[str, str]] = []
        for h_idx, h_entry in enumerate(hashes):
            if not isinstance(h_entry, Mapping):
                _record_error(
                    reason_codes,
                    errors,
                    REASON_SBOM_COMPONENT_DIGEST_INVALID,
                    f"SBOM component {comp_name!r} hashes[{h_idx}] must be a mapping",
                )
                continue
            raw_alg = h_entry.get("alg")
            raw_content = h_entry.get("content")
            if not isinstance(raw_alg, str) or not raw_alg.strip():
                _record_error(
                    reason_codes,
                    errors,
                    REASON_SBOM_COMPONENT_DIGEST_INVALID,
                    f"SBOM component {comp_name!r} hashes[{h_idx}] missing alg",
                )
                continue
            if _is_weak_digest_name(raw_alg):
                _record_error(
                    reason_codes,
                    errors,
                    REASON_WEAK_DIGEST_ALG,
                    f"Weak hash algorithm {raw_alg!r} in SBOM component {comp_name!r}",
                )
                continue
            norm_alg = _normalize_digest_name(raw_alg)
            if norm_alg in CNSA2_DIGEST_ALGS:
                if is_valid_digest_hex(raw_content, alg=norm_alg):
                    cnsa_hashes.append((norm_alg, str(raw_content).lower()))
                else:
                    _record_error(
                        reason_codes,
                        errors,
                        REASON_SBOM_COMPONENT_DIGEST_INVALID,
                        f"Invalid {norm_alg} hash content for SBOM component {comp_name!r}",
                    )

        if not cnsa_hashes:
            _record_error(
                reason_codes,
                errors,
                REASON_SBOM_COMPONENT_DIGEST_INVALID,
                f"SBOM component {comp_name!r} lacks a valid CNSA 2.0 hash (SHA-384/SHA-512)",
            )
            continue

        if component_payloads is not None:
            payload: bytes | None = None
            if isinstance(bom_ref, str) and bom_ref in component_payloads:
                payload = component_payloads[bom_ref]
            elif comp_name in component_payloads:
                payload = component_payloads[comp_name]
            if payload is not None:
                for norm_alg, expected_hex in cnsa_hashes:
                    actual_hex = hash_bytes(payload, alg=norm_alg)
                    if not hmac.compare_digest(actual_hex, expected_hex):
                        _record_error(
                            reason_codes,
                            errors,
                            REASON_SBOM_COMPONENT_DIGEST_MISMATCH,
                            f"SBOM component {comp_name!r} {norm_alg} digest mismatch",
                        )

    return len(components)


def verify_offline_attestation_bundle(
    bundle: AttestationBundle | Mapping[str, Any] | str | bytes,
    *,
    public_key: bytes | None = None,
    subject_payloads: Mapping[str, bytes] | None = None,
    component_payloads: Mapping[str, bytes] | None = None,
    pqc_strict: bool = True,
) -> AttestationVerificationResult:
    """Verify an offline PQC + SLSA L3 + CycloneDX 1.5 attestation bundle.

    Never raises on untrusted or malformed input; always fails closed with
    ``valid=False`` and structured ``reason_codes`` and ``errors``.
    """
    reason_codes: list[str] = []
    errors: list[str] = []

    if isinstance(bundle, AttestationBundle):
        parsed = bundle
    elif isinstance(bundle, Mapping):
        try:
            parsed = AttestationBundle.from_dict(bundle)
        except (KeyError, TypeError, ValueError) as exc:
            return AttestationVerificationResult(
                valid=False,
                reason_codes=(REASON_MALFORMED_BUNDLE,),
                errors=(f"Malformed attestation bundle: {exc}",),
            )
    elif isinstance(bundle, (str, bytes)):
        try:
            parsed = AttestationBundle.from_json(bundle)
        except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return AttestationVerificationResult(
                valid=False,
                reason_codes=(REASON_MALFORMED_BUNDLE,),
                errors=(f"Malformed attestation bundle JSON: {exc}",),
            )
    else:
        return AttestationVerificationResult(
            valid=False,
            reason_codes=(REASON_MALFORMED_BUNDLE,),
            errors=(f"Unsupported attestation bundle type: {type(bundle).__name__}",),
        )

    digest_alg = _validate_bundle_digest_alg(parsed.digest_alg, reason_codes, errors)
    sig_alg = _verify_pqc_signature(
        parsed,
        public_key,
        pqc_strict=pqc_strict,
        reason_codes=reason_codes,
        errors=errors,
    )
    builder_id, verified_subjects = _validate_slsa_statement(
        parsed.slsa_statement,
        subject_payloads,
        reason_codes,
        errors,
    )
    component_count = _validate_cyclonedx_sbom(
        parsed.sbom,
        component_payloads,
        reason_codes,
        errors,
    )

    valid = not reason_codes
    return AttestationVerificationResult(
        valid=valid,
        reason_codes=tuple(reason_codes),
        errors=tuple(errors),
        signature_alg=sig_alg,
        digest_alg=digest_alg,
        slsa_builder_id=builder_id,
        sbom_component_count=component_count,
        verified_subjects=verified_subjects,
        details={
            "schema_version": parsed.schema_version,
            "pqc_strict": pqc_strict,
            "offline": True,
        },
    )
