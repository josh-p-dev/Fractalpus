"""Public API for federated multimodal C5 Arrival Tablets."""

from __future__ import annotations

from .curated_packs import (
    CURATED_DEFAULT_CREATED_UTC,
    CURATED_DEFAULT_EXPIRY_UTC,
    CURATED_DEFAULT_PUBLISHER,
    CURATED_DOMAIN_PACKS,
    build_all_curated_tablets,
    get_curated_tablet,
    list_curated_packs,
)
from .federation_bridge import (
    DEFAULT_TABLETS_SUBDIR,
    TABLET_EXPORT_CAPABILITY_ID,
    TABLET_IMPORT_CAPABILITY_ID,
    check_tablet_federation_consent,
    export_signed_tablet,
    import_signed_tablets,
)
from .schema import (
    CANONICAL_PROVENANCES,
    CAPSULE_KIND,
    DOMAIN_PACK_KINDS,
    MAX_TABLET_BYTES,
    SIGNATURE_SCHEMES,
    TABLET_SCHEMA_VERSION,
    DomainPackTablet,
    SignedTabletCapsule,
    TabletBudgetError,
    TabletExportReceipt,
    TabletImportReceipt,
    TabletSchemaError,
    canonical_json_bytes,
    canonical_json_str,
    compute_capsule_id,
    compute_tablet_id,
    parse_iso_utc,
    utc_now_iso,
    validate_tablet_budget,
)
from .scrubber import (
    TabletHygieneError,
    TabletHygieneReport,
    TabletHygieneViolation,
    assert_tablet_clean,
    scan_tablet_hygiene,
    scrub_tablet_payload,
)
from .signing import (
    TabletKeyring,
    TabletSigningError,
    TabletTrustPolicy,
    TabletVerificationResult,
    sign_tablet_capsule,
    to_proof_carrying_capsule,
    verify_tablet_capsule,
)

__all__ = [
    # schema
    "CANONICAL_PROVENANCES",
    "CAPSULE_KIND",
    "DOMAIN_PACK_KINDS",
    "MAX_TABLET_BYTES",
    "SIGNATURE_SCHEMES",
    "TABLET_SCHEMA_VERSION",
    "DomainPackTablet",
    "SignedTabletCapsule",
    "TabletBudgetError",
    "TabletExportReceipt",
    "TabletImportReceipt",
    "TabletSchemaError",
    "canonical_json_bytes",
    "canonical_json_str",
    "compute_capsule_id",
    "compute_tablet_id",
    "parse_iso_utc",
    "utc_now_iso",
    "validate_tablet_budget",
    # scrubber
    "TabletHygieneError",
    "TabletHygieneReport",
    "TabletHygieneViolation",
    "assert_tablet_clean",
    "scan_tablet_hygiene",
    "scrub_tablet_payload",
    # signing
    "TabletKeyring",
    "TabletSigningError",
    "TabletTrustPolicy",
    "TabletVerificationResult",
    "sign_tablet_capsule",
    "to_proof_carrying_capsule",
    "verify_tablet_capsule",
    # federation_bridge
    "DEFAULT_TABLETS_SUBDIR",
    "TABLET_EXPORT_CAPABILITY_ID",
    "TABLET_IMPORT_CAPABILITY_ID",
    "check_tablet_federation_consent",
    "export_signed_tablet",
    "import_signed_tablets",
    # curated_packs
    "CURATED_DEFAULT_CREATED_UTC",
    "CURATED_DEFAULT_EXPIRY_UTC",
    "CURATED_DEFAULT_PUBLISHER",
    "CURATED_DOMAIN_PACKS",
    "build_all_curated_tablets",
    "get_curated_tablet",
    "list_curated_packs",
]
