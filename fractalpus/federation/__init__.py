"""Canonical unified Fractalpus federation package.

Unifies Bucket-A airlock scanning (``airlock``), fail-closed consent & airgap
gating (``consent``), and the scar/SmartScript publish-pull-execute bridge
(``bridge``) on top of ``fractalpus.federation_consent`` and
``fractalpus.federation_v2``.
"""

from __future__ import annotations

from fractalpus.federation import airlock, bridge, compounding_crucible, consent
from fractalpus.federation.airlock import (
    AirlockDecision,
    AirlockRejectedError,
    AirlockRejectionReceipt,
    assert_bucket_a_airlock,
    scan_bucket_a_airlock,
)
from fractalpus.federation.bridge import (
    SmartScriptExecutionReceipt,
    execute_imported_smartscript,
    list_imported_scars,
    list_imported_smartscripts,
    publish_scar,
    publish_smartscript,
    pull_federated,
)
from fractalpus.federation.compounding_crucible import (
    AirlockProofReceipt,
    CompoundingCrucibleReceipt,
    CrucibleRepoSpec,
    FederationTransferReceipt,
    UpgradeRollbackReceipt,
    run_compounding_crucible,
)
from fractalpus.federation.consent import (
    ConsentRecord,
    StandingConsentCheck,
    StandingConsentGrant,
    canonicalize_repo_ref,
    check_airgap_mode,
    check_repo_consent,
    check_standing_consent,
    ensure_consent_git_exclude,
    grant_repo_consent,
    grant_standing_consent,
    is_repo_opted_in,
    list_standing_consents,
    load_consent_record,
    opt_in_federation,
    record_consent_decision,
    require_explicit_consent,
    revoke_repo_consent,
    revoke_standing_consent,
    standing_consent_status,
)
from fractalpus.federation_consent import (
    ConsentGatedFederation,
    build_federation_capsule,
    verify_federation_capsule,
)
from fractalpus.federation_v2 import (
    AirgapBlockedError,
    BucketAViolationError,
    ConsentRequiredError,
    IntegrityError,
    PublishReceipt,
    PullReport,
    hub_status,
    query_local_memory,
)

__all__ = [
    "AirgapBlockedError",
    "AirlockDecision",
    "AirlockProofReceipt",
    "AirlockRejectedError",
    "AirlockRejectionReceipt",
    "BucketAViolationError",
    "CompoundingCrucibleReceipt",
    "ConsentGatedFederation",
    "ConsentRecord",
    "ConsentRequiredError",
    "CrucibleRepoSpec",
    "FederationTransferReceipt",
    "IntegrityError",
    "PublishReceipt",
    "PullReport",
    "SmartScriptExecutionReceipt",
    "StandingConsentCheck",
    "StandingConsentGrant",
    "UpgradeRollbackReceipt",
    "airlock",
    "assert_bucket_a_airlock",
    "bridge",
    "build_federation_capsule",
    "canonicalize_repo_ref",
    "check_airgap_mode",
    "check_repo_consent",
    "check_standing_consent",
    "compounding_crucible",
    "consent",
    "ensure_consent_git_exclude",
    "execute_imported_smartscript",
    "grant_repo_consent",
    "grant_standing_consent",
    "hub_status",
    "is_repo_opted_in",
    "list_imported_scars",
    "list_imported_smartscripts",
    "list_standing_consents",
    "load_consent_record",
    "opt_in_federation",
    "publish_scar",
    "publish_smartscript",
    "pull_federated",
    "query_local_memory",
    "record_consent_decision",
    "require_explicit_consent",
    "revoke_repo_consent",
    "revoke_standing_consent",
    "run_compounding_crucible",
    "scan_bucket_a_airlock",
    "standing_consent_status",
    "verify_federation_capsule",
]
