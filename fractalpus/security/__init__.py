"""Security gates for Fractalpus intake and pull-request origin verification."""

from __future__ import annotations

import importlib
from typing import Any

from fractalpus.security.pqc_e2e_proof_crucible import (
    CrucibleReceipt,
    CrucibleReceiptVerification,
    CrucibleVerificationError,
    ProofCheckResult,
    compute_sha384_merkle_root,
    run_pqc_e2e_proof_crucible,
    verify_crucible_receipt,
)
from fractalpus.security.prompt_injection_firewall import (
    DEFAULT_MAX_SUMMARY_CHARS,
    SOLE_FOUNDER_ASSOCIATION,
    SOLE_FOUNDER_LOGIN,
    TRUST_TIER_SOLE_FOUNDER,
    TRUST_TIER_UNTRUSTED,
    FirewallDetection,
    SanitizationResult,
    classify_author_trust,
    inspect_and_sanitize,
    is_sole_founder,
    sanitize_external_text,
)

__all__ = [
    "DEFAULT_MAX_SUMMARY_CHARS",
    "SOLE_FOUNDER_ASSOCIATION",
    "SOLE_FOUNDER_LOGIN",
    "TRUST_TIER_SOLE_FOUNDER",
    "TRUST_TIER_UNTRUSTED",
    "CrucibleReceipt",
    "CrucibleReceiptVerification",
    "CrucibleVerificationError",
    "FirewallDetection",
    "ProofCheckResult",
    "SanitizationResult",
    "classify_author_trust",
    "compute_sha384_merkle_root",
    "inspect_and_sanitize",
    "is_sole_founder",
    "run_pqc_e2e_proof_crucible",
    "sanitize_external_text",
    "verify_crucible_receipt",
]


def __getattr__(name: str) -> Any:
    if name == "pr_origin_gate":
        return importlib.import_module("fractalpus.security.pr_origin_gate")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
