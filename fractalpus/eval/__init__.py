"""Fractalpus evaluation, perturbation sweep, and anti-skim prior-art verification gates."""

from __future__ import annotations

from fractalpus.eval.prior_art_gate import (
    CitationReceipt,
    PriorArtCitation,
    PriorArtGateReport,
    SCHEMA_VERSION as PRIOR_ART_GATE_SCHEMA_VERSION,
    VALID_RECEIPT_KINDS,
    extract_prior_art_citations,
    verify_plan_contract_prior_art,
    verify_prior_art_artifact,
    verify_prior_art_artifacts,
    verify_prior_art_text,
)

__all__ = [
    "CitationReceipt",
    "PRIOR_ART_GATE_SCHEMA_VERSION",
    "PriorArtCitation",
    "PriorArtGateReport",
    "VALID_RECEIPT_KINDS",
    "extract_prior_art_citations",
    "verify_plan_contract_prior_art",
    "verify_prior_art_artifact",
    "verify_prior_art_artifacts",
    "verify_prior_art_text",
]
