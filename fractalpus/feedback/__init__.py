"""Emergent feedback collector and privacy-preserving redactor package."""

from __future__ import annotations

from fractalpus.feedback.collector import (
    SystemSpecsLevel,
    build_feedback_draft,
    collect_ops_signals,
    collect_runtime_metadata,
    collect_system_specs,
    list_feedback_drafts,
    load_feedback_draft,
    save_feedback_draft,
)
from fractalpus.feedback.discussion_ingestor import (
    fetch_github_discussions,
    ingest_discussions,
)
from fractalpus.feedback.redactor import (
    CONSENT_PHRASE,
    LeakFinding,
    RedactionAudit,
    RedactionResult,
    RedactionTier,
    VerificationResult,
    redact_text,
    verify_redacted,
)

__all__ = [
    "CONSENT_PHRASE",
    "LeakFinding",
    "RedactionAudit",
    "RedactionResult",
    "RedactionTier",
    "SystemSpecsLevel",
    "VerificationResult",
    "build_feedback_draft",
    "collect_ops_signals",
    "collect_runtime_metadata",
    "collect_system_specs",
    "fetch_github_discussions",
    "ingest_discussions",
    "list_feedback_drafts",
    "load_feedback_draft",
    "redact_text",
    "save_feedback_draft",
    "verify_redacted",
]
