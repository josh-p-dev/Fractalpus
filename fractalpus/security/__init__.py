"""Security gates for Fractalpus intake and pull-request origin verification."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # pqc_e2e_proof_crucible
    "CrucibleReceipt": ("fractalpus.security.pqc_e2e_proof_crucible", "CrucibleReceipt"),
    "CrucibleReceiptVerification": ("fractalpus.security.pqc_e2e_proof_crucible", "CrucibleReceiptVerification"),
    "CrucibleVerificationError": ("fractalpus.security.pqc_e2e_proof_crucible", "CrucibleVerificationError"),
    "ProofCheckResult": ("fractalpus.security.pqc_e2e_proof_crucible", "ProofCheckResult"),
    "compute_sha384_merkle_root": ("fractalpus.security.pqc_e2e_proof_crucible", "compute_sha384_merkle_root"),
    "run_pqc_e2e_proof_crucible": ("fractalpus.security.pqc_e2e_proof_crucible", "run_pqc_e2e_proof_crucible"),
    "verify_crucible_receipt": ("fractalpus.security.pqc_e2e_proof_crucible", "verify_crucible_receipt"),
    # prompt_injection_firewall
    "DEFAULT_MAX_SUMMARY_CHARS": ("fractalpus.security.prompt_injection_firewall", "DEFAULT_MAX_SUMMARY_CHARS"),
    "SOLE_FOUNDER_ASSOCIATION": ("fractalpus.security.prompt_injection_firewall", "SOLE_FOUNDER_ASSOCIATION"),
    "SOLE_FOUNDER_LOGIN": ("fractalpus.security.prompt_injection_firewall", "SOLE_FOUNDER_LOGIN"),
    "TRUST_TIER_SOLE_FOUNDER": ("fractalpus.security.prompt_injection_firewall", "TRUST_TIER_SOLE_FOUNDER"),
    "TRUST_TIER_UNTRUSTED": ("fractalpus.security.prompt_injection_firewall", "TRUST_TIER_UNTRUSTED"),
    "FirewallDetection": ("fractalpus.security.prompt_injection_firewall", "FirewallDetection"),
    "SanitizationResult": ("fractalpus.security.prompt_injection_firewall", "SanitizationResult"),
    "classify_author_trust": ("fractalpus.security.prompt_injection_firewall", "classify_author_trust"),
    "inspect_and_sanitize": ("fractalpus.security.prompt_injection_firewall", "inspect_and_sanitize"),
    "is_sole_founder": ("fractalpus.security.prompt_injection_firewall", "is_sole_founder"),
    "sanitize_external_text": ("fractalpus.security.prompt_injection_firewall", "sanitize_external_text"),
}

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
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        module_path, attr_name = target
        module = importlib.import_module(module_path)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
