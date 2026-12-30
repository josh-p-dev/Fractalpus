"""Cross-Harness Astra Peer Sniper Pool v2.

Semantic diff-risk-triggered cross-family red-team auditing with strict
1-pass-per-PR caps, graceful Codex unavailability degradation, and
receipt-verified witness scars.
"""

from __future__ import annotations

from fractalpus.astra_pool_v2.pool import (
    AstraPoolV2,
    AuditReceipt,
    OnePassLedger,
    resolve_peer_sniper_model,
    run_peer_sniper_audit,
)
from fractalpus.astra_pool_v2.risk import (
    RISK_BANDS,
    DiffRiskAssessment,
    classify_diff_risk,
    collect_git_diff,
)
from fractalpus.astra_pool_v2.witness import (
    CommandReceipt,
    UnverifiedFinding,
    WitnessScar,
    WitnessVerificationResult,
    verify_astra_findings,
)

__all__ = [
    "RISK_BANDS",
    "AstraPoolV2",
    "AuditReceipt",
    "CommandReceipt",
    "DiffRiskAssessment",
    "OnePassLedger",
    "UnverifiedFinding",
    "WitnessScar",
    "WitnessVerificationResult",
    "classify_diff_risk",
    "collect_git_diff",
    "resolve_peer_sniper_model",
    "run_peer_sniper_audit",
    "verify_astra_findings",
]
