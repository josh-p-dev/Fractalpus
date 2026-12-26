"""Portable domain cartridges for Fractalpus."""

from __future__ import annotations

from .composer import compose_cartridges, import_cartridge, list_cartridges
from .packager import (
    attach_cartridge_merkle_proofs,
    export_cartridge,
    find_privacy_leaks,
    scrub_structure,
    scrub_text,
    sign_cartridge,
)
from .schema import (
    CARTRIDGE_FILE_SUFFIX,
    CARTRIDGE_MERKLE_SECTIONS,
    CARTRIDGE_SCHEMA_VERSION,
    CartridgeImportReport,
    CartridgeV1,
    CartridgeVerificationResult,
    CartridgeVerificationViolation,
    PrivacyScrubReport,
)
from .verifier import replay_ast_witnesses, verify_cartridge

__all__ = [
    "CARTRIDGE_FILE_SUFFIX",
    "CARTRIDGE_MERKLE_SECTIONS",
    "CARTRIDGE_SCHEMA_VERSION",
    "CartridgeImportReport",
    "CartridgeV1",
    "CartridgeVerificationResult",
    "CartridgeVerificationViolation",
    "PrivacyScrubReport",
    "attach_cartridge_merkle_proofs",
    "compose_cartridges",
    "export_cartridge",
    "find_privacy_leaks",
    "import_cartridge",
    "list_cartridges",
    "replay_ast_witnesses",
    "scrub_structure",
    "scrub_text",
    "sign_cartridge",
    "verify_cartridge",
]
