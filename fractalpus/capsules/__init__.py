"""Canonical cryptographically signed GeniusCapsuleV1 package & System-0 airlock.

Combines:
- Cross-project co-swarm handoff engine (``export_capsule``, ``verify_capsule``,
  ``import_capsule``, ``HandoffCapsuleV1``) with canonical SHA-256 content
  digests, constant-time HMAC-SHA256 signing, ``key_id`` rotation, and TTL
  enforcement.
- Fail-closed System-0 secret & machine-local path airlock
  (``audit_capsule_airlock``, ``redact_capsule_payload``, ``enforce_capsule_airlock``,
  ``CapsuleAirlockError``).
- Full backward compatibility with all symbols in
  :mod:`fractalpus.capsules.genius_capsule_v1`.
"""

from __future__ import annotations

from fractalpus.capsules.airlock import (
    REDACTED_PATH_TOKEN,
    REDACTED_SECRET_TOKEN,
    AirlockAuditReport,
    AirlockFinding,
    CapsuleAirlockError,
    audit_capsule_airlock,
    enforce_capsule_airlock,
    redact_capsule_payload,
)
from fractalpus.capsules.genius_capsule_v1 import (
    GENIUS_CAPSULE_SCHEMA_VERSION,
    MAX_ARRIVAL_TABLET_BYTES,
    SECTION_NAMES,
    SIGNATURE_ALGORITHM,
    VALID_SCOPES,
    ArrivalTabletBudgetError,
    CapsuleExportReceipt,
    CapsuleHygieneError,
    CapsuleInspectSummary,
    CapsuleValidationError,
    CapsuleVerificationResult,
    FederationConsentBlockedError,
    GeniusCapsuleError,
    GeniusCapsuleV1,
    canonical_json_bytes,
    check_federation_consent,
    compute_merkle_root,
    export_genius_capsule,
    inspect_capsule,
    load_genius_capsule,
    pack_genius_capsule,
    save_genius_capsule,
    sign_capsule,
)
from fractalpus.capsules.handoff import (
    DEFAULT_KEYRING_ENV_VAR,
    DEFAULT_SIGNING_KEY_ENV_VAR,
    CapsuleImportReceipt,
    CapsuleVerificationError,
    HandoffCapsuleV1,
    export_capsule,
    import_capsule,
    inspect_handoff_capsule,
    is_handoff_capsule_dict,
    load_capsule,
    resolve_signing_key,
    save_capsule,
    verify_capsule,
)

__all__ = [
    "DEFAULT_KEYRING_ENV_VAR",
    "DEFAULT_SIGNING_KEY_ENV_VAR",
    "GENIUS_CAPSULE_SCHEMA_VERSION",
    "MAX_ARRIVAL_TABLET_BYTES",
    "REDACTED_PATH_TOKEN",
    "REDACTED_SECRET_TOKEN",
    "SECTION_NAMES",
    "SIGNATURE_ALGORITHM",
    "VALID_SCOPES",
    "AirlockAuditReport",
    "AirlockFinding",
    "ArrivalTabletBudgetError",
    "CapsuleAirlockError",
    "CapsuleExportReceipt",
    "CapsuleHygieneError",
    "CapsuleImportReceipt",
    "CapsuleInspectSummary",
    "CapsuleValidationError",
    "CapsuleVerificationError",
    "CapsuleVerificationResult",
    "FederationConsentBlockedError",
    "GeniusCapsuleError",
    "GeniusCapsuleV1",
    "HandoffCapsuleV1",
    "audit_capsule_airlock",
    "canonical_json_bytes",
    "check_federation_consent",
    "compute_merkle_root",
    "enforce_capsule_airlock",
    "export_capsule",
    "export_genius_capsule",
    "import_capsule",
    "inspect_capsule",
    "inspect_handoff_capsule",
    "is_handoff_capsule_dict",
    "load_capsule",
    "load_genius_capsule",
    "pack_genius_capsule",
    "redact_capsule_payload",
    "resolve_signing_key",
    "save_capsule",
    "save_genius_capsule",
    "sign_capsule",
    "verify_capsule",
]
