# WAVE2-DELETE-SHIM
"""Backward-compat re-export shim for fractalpus.smartscripts._primitives."""
from __future__ import annotations

from fractalpus.smartscripts._primitives import *  # noqa: F401,F403
from fractalpus.smartscripts._primitives import (  # noqa: F401
    AblationArmMetrics, AblationReport, GuardedTrace, IRTGuard,
    PIC_K_MAX, PolymorphicInlineCache, ReadSetMemoGraph, SnapBailout,
    TRACE_MAX_ABORTS, TraceAbortTracker, TraceExecutionResult, TraceStep,
    VALID_SIDE_EFFECTS, build_non_replay_receipt, classify_step_effect,
    compute_commit_point_index, digest_guard, evaluate_deopt_disposition,
    non_null_guard, range_guard, run_stack_descent_ablation, schema_guard,
    _run_ablation_with_ledger,
)
