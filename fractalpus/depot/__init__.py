"""Fractalpus SmartScript Depot: registry, verifier, pinned store, and pipeline resolver."""

from .depot_registry import (
    DepotManifest,
    DepotPackEntry,
    DepotRegistry,
    DepotRegistryError,
    PackNotFoundError,
    PackRef,
)
from .depot_store import (
    DepotStore,
    InstalledPackRecord,
)
from .depot_verifier import (
    SIGNATURE_ALG_ED25519,
    SIGNATURE_ALG_HMAC_SHA256,
    DepotVerificationError,
    VerificationResult,
    canonical_manifest_bytes,
    compute_sha256,
    scan_disallowed_shell_patterns,
    sign_manifest_hmac,
    verify_manifest_signature,
    verify_manifest_signature_or_raise,
    verify_pack,
    verify_pack_or_raise,
)
from .pipeline_uses import (
    PipelineValidationError,
    ProvenanceReceipt,
    ResolvedPipeline,
    ResolvedStep,
    resolve_pipeline,
    validate_playbook_spec,
)

__all__ = [
    "SIGNATURE_ALG_ED25519",
    "SIGNATURE_ALG_HMAC_SHA256",
    "DepotManifest",
    "DepotPackEntry",
    "DepotRegistry",
    "DepotRegistryError",
    "DepotStore",
    "DepotVerificationError",
    "InstalledPackRecord",
    "PackNotFoundError",
    "PackRef",
    "PipelineValidationError",
    "ProvenanceReceipt",
    "ResolvedPipeline",
    "ResolvedStep",
    "VerificationResult",
    "canonical_manifest_bytes",
    "compute_sha256",
    "resolve_pipeline",
    "scan_disallowed_shell_patterns",
    "sign_manifest_hmac",
    "validate_playbook_spec",
    "verify_manifest_signature",
    "verify_manifest_signature_or_raise",
    "verify_pack",
    "verify_pack_or_raise",
]
