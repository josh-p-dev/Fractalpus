"""3-Arena External Gauntlet Harness (Polyglot Coding, Visual Actuation, Repo Transfer).

Provides isolated temp-workspace execution across three arenas with strict
anti-leakage blind grading, paired ``(quality, latency_s, cost_usd, success_rate)``
cohort accounting, and SHA-256-chained ``GauntletReceiptV1`` JSONL receipts.
"""

from .arenas import (
    run_polyglot_arena,
    run_repo_transfer_arena,
    run_visual_actuation_arena,
)
from .blind_grader import (
    LEAK_FORBIDDEN_KEYS,
    BlindGrade,
    BlindSubmission,
    BlindTokenVault,
    LeakageError,
    assert_no_leakage,
    grade_blind_batch,
    unblind_grades,
)
from .contracts import (
    ARENA_IDS,
    COHORT_BASELINE,
    COHORT_TREATMENT,
    GAUNTLET_RECEIPT_SCHEMA,
    GENESIS_SHA256,
    PROVENANCE_LIVE_CUL,
    PROVENANCE_LIVE_EXECUTION,
    PROVENANCE_LIVE_LLM,
    PROVENANCE_LOCAL_FIXTURE,
    ArenaTaskResult,
    CohortMetrics,
    GauntletReceiptV1,
    compute_chain_sha256,
    compute_receipt_sha256,
    read_receipt_jsonl,
    resolve_jev_endpoint,
    resolve_jev_model,
    resolve_live_model,
    resolve_openrouter_endpoint,
    resolve_openrouter_s2_model,
    verify_receipt_chain,
    write_receipt_jsonl,
)
from .runner import compute_paired_summary, run_gauntlet

__all__ = [
    "ARENA_IDS",
    "ArenaTaskResult",
    "BlindGrade",
    "BlindSubmission",
    "BlindTokenVault",
    "COHORT_BASELINE",
    "COHORT_TREATMENT",
    "CohortMetrics",
    "GAUNTLET_RECEIPT_SCHEMA",
    "GENESIS_SHA256",
    "GauntletReceiptV1",
    "LEAK_FORBIDDEN_KEYS",
    "LeakageError",
    "PROVENANCE_LIVE_CUL",
    "PROVENANCE_LIVE_EXECUTION",
    "PROVENANCE_LIVE_LLM",
    "PROVENANCE_LOCAL_FIXTURE",
    "assert_no_leakage",
    "compute_chain_sha256",
    "compute_paired_summary",
    "compute_receipt_sha256",
    "grade_blind_batch",
    "read_receipt_jsonl",
    "resolve_jev_endpoint",
    "resolve_jev_model",
    "resolve_live_model",
    "resolve_openrouter_endpoint",
    "resolve_openrouter_s2_model",
    "run_gauntlet",
    "run_polyglot_arena",
    "run_repo_transfer_arena",
    "run_visual_actuation_arena",
    "unblind_grades",
    "verify_receipt_chain",
    "write_receipt_jsonl",
]
