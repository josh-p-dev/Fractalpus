"""Autonomous Nightly RSI Loop package (Observe -> Diagnose -> Safety -> Verify -> PR)."""

from __future__ import annotations

from fractalpus.rsi_nightly.diagnoser import (
    classify_pillar,
    compute_dedup_fingerprint,
    compute_roi_score,
    diagnose_and_propose,
    fetch_open_gh_items,
    normalize_family_key,
)
from fractalpus.rsi_nightly.models import (
    PILLAR_CLASSES,
    PROPOSAL_SCHEMA_VERSION,
    VALID_SEVERITIES,
    FrictionSignal,
    NightlyRsiRunResult,
    RsiNightlyProposalV1,
    sanitize_text,
    slugify_key,
    utc_now_iso,
)
from fractalpus.rsi_nightly.observer import harvest_friction_signals
from fractalpus.rsi_nightly.runner import run_nightly_rsi_loop, synthesize_artifacts
from fractalpus.rsi_nightly.safety import (
    DEFAULT_COOLDOWN_HOURS,
    DEFAULT_FORBIDDEN_PATH_PATTERNS,
    DEFAULT_MAX_LIVE_PRS,
    NightlyRsiSafetyPolicy,
    assert_not_main_branch,
    check_proposal_safety,
    check_rate_limit,
    check_target_path_safe,
    is_family_in_cooldown,
    load_cooldown_ledger,
    load_safety_policy,
    read_roi_ledger,
)

__all__ = [
    "DEFAULT_COOLDOWN_HOURS",
    "DEFAULT_FORBIDDEN_PATH_PATTERNS",
    "DEFAULT_MAX_LIVE_PRS",
    "PILLAR_CLASSES",
    "PROPOSAL_SCHEMA_VERSION",
    "VALID_SEVERITIES",
    "FrictionSignal",
    "NightlyRsiRunResult",
    "NightlyRsiSafetyPolicy",
    "RsiNightlyProposalV1",
    "assert_not_main_branch",
    "check_proposal_safety",
    "check_rate_limit",
    "check_target_path_safe",
    "classify_pillar",
    "compute_dedup_fingerprint",
    "compute_roi_score",
    "diagnose_and_propose",
    "fetch_open_gh_items",
    "harvest_friction_signals",
    "is_family_in_cooldown",
    "load_cooldown_ledger",
    "load_safety_policy",
    "normalize_family_key",
    "read_roi_ledger",
    "run_nightly_rsi_loop",
    "sanitize_text",
    "slugify_key",
    "synthesize_artifacts",
    "utc_now_iso",
]
