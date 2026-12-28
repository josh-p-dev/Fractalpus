"""Thin backward-compatible CLI/module shim delegating to the unified ACTIVE
routing engine in ``fractalpus.routing.thompson_bandit`` (W1-03b, #3091).

Legacy shadow-bandit logic was ripped and unified into ``thompson_bandit.py`` +
``fractalpus.specialization.bai_racing``. Zero ``shadow_mode=True`` defaults.
"""

from __future__ import annotations

import sys

from fractalpus.routing.thompson_bandit import (
    CRITICAL_THRESHOLD,
    DEFAULT_LEDGER_REL,
    DEFAULT_TIER_MODELS,
    ELEVATED_THRESHOLD,
    ROUTINE_MAX_SCORE,
    VALID_TIERS,
    _count_diff_lines,
    format_summary_text,
    rank_specialization_triples,
    recommend_tier,
    record_outcome,
    resolve_tier_model,
    routing_bandit_main as main,
    score_diff_risk,
    summarize_ledger,
)

__all__ = [
    "CRITICAL_THRESHOLD",
    "DEFAULT_LEDGER_REL",
    "DEFAULT_TIER_MODELS",
    "ELEVATED_THRESHOLD",
    "ROUTINE_MAX_SCORE",
    "VALID_TIERS",
    "_count_diff_lines",
    "format_summary_text",
    "main",
    "rank_specialization_triples",
    "recommend_tier",
    "record_outcome",
    "resolve_tier_model",
    "score_diff_risk",
    "summarize_ledger",
]

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
