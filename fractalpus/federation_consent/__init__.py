"""Consent-gated local cross-project federation package."""

from __future__ import annotations

from .capsule_guard import (
    CAPSULE_KINDS,
    CapsuleScanReport,
    build_federation_capsule,
    scan_federation_capsule,
    validate_proof_carrying_capsule,
    verify_federation_capsule,
)
from .consent_store import (
    CONSENT_SCOPES,
    CONSENT_STATES,
    DEFAULT_FEDERATION_DIR_REL,
    DEFAULT_GLOBAL_CONSENT_REL,
    ConsentRecord,
    canonicalize_repo_ref,
    load_consent_record,
    mark_onboarding_prompted,
    record_consent_decision,
    should_emit_onboarding_prompt,
)
from .federation_gate import (
    ConsentGatedFederation,
    FederationBoundaryStatus,
    FederationImportResult,
    FederationTransferReceipt,
)
from .onboarding import (
    CONSENT_CHOICES,
    ONBOARDING_TAG,
    OnboardingDirective,
    evaluate_onboarding_prompt,
)

__all__ = [
    "CAPSULE_KINDS",
    "CONSENT_CHOICES",
    "CONSENT_SCOPES",
    "CONSENT_STATES",
    "CapsuleScanReport",
    "ConsentGatedFederation",
    "ConsentRecord",
    "DEFAULT_FEDERATION_DIR_REL",
    "DEFAULT_GLOBAL_CONSENT_REL",
    "FederationBoundaryStatus",
    "FederationImportResult",
    "FederationTransferReceipt",
    "ONBOARDING_TAG",
    "OnboardingDirective",
    "build_federation_capsule",
    "canonicalize_repo_ref",
    "evaluate_onboarding_prompt",
    "load_consent_record",
    "mark_onboarding_prompted",
    "record_consent_decision",
    "scan_federation_capsule",
    "should_emit_onboarding_prompt",
    "validate_proof_carrying_capsule",
    "verify_federation_capsule",
]
