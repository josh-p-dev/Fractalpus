"""Core 6-engine self-hosting dogfood loop for Fractalpus (v1.8.0).

Wires together all six shipped Fractalpus engines on real repo/ops inputs:
  1. Cognitive Profiler + Trace-JIT (``cognitive_profiler``, ``trace_jit``)
  2. Stigmergic Blackboard & Causal Graveyard (``blackboard_g1``)
  3. Modality Router + WAL Workflow Skill Compiler (``modality_router``, ``skill_compiler``)
  4. Zero-Trust Federated Tablets Publisher/Verifier (``federated_tablets``)
  5. Live Shadow-Evolution Cycle (``evolve_engine``)
  6. Authorized Ghost Hands Session Pool Host Verification (``gh_pool``)

Pure Python 3.10+ standard library + internal ``fractalpus.*`` modules only.
All file writes are confined strictly to ``ops_dir`` (and explicit ``--json-out``)
using explicit UTF-8 encoding and atomic temp-file + ``os.replace`` swaps.

Stage implementations live in cohesive cells under ``fractalpus.dogfood_cells``
(SING-33C #9888). This module serves as the stable facade, re-export surface,
orchestrator, and CLI entrypoint.
"""

# ruff: noqa: F401 - intentional backward-compatible facade re-exports

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.blackboard_g1 import (
    BlackboardEntry,
    CausalGraveyard,
    CausalScar,
    StigmergicBlackboard,
)
from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveProfiler,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
    canonical_digest,
    utc_now_iso,
)
from fractalpus.dogfood_cells.downstream_stages import (
    _create_sterile_dogfood_repo,
    _evaluate_onboarding_payload,
    _run_git_cmd,
    _run_onboarding_probe_subprocess,
    _seed_onboarding_consumer_repo,
    verify_downstream_onboarding_defaults,
    verify_downstream_repo_mission_dogfood,
)
from fractalpus.dogfood_cells.gh_pool_and_rsi_stages import (
    _run_stage_gh_pool,
    _run_stage_rsi_empirical_checks,
)
from fractalpus.dogfood_cells.graveyard_and_cognitive import (
    _parse_trace_line_to_record,
    _run_stage_blackboard_graveyard,
    _run_stage_cognitive_profiler_and_jit,
    seed_causal_graveyard,
)
from fractalpus.dogfood_cells.modality_skill_stage import (
    _run_stage_modality_and_skill_compiler,
)
from fractalpus.dogfood_cells.tablets_and_evolution_stages import (
    _run_stage_federated_tablets,
    _run_stage_shadow_evolution,
)
from fractalpus.federated_tablets import (
    FederatedBundle,
    FederatedRegistry,
    PublisherKeyring,
    VerificationResult,
    export_bundle,
    scan_bundle_hygiene,
    verify_bundle_integrity,
)
from fractalpus.ghost_hands_pool import (
    BACKEND_HEADLESS_BROWSER_CDP,
    BACKEND_LOCAL_DESKTOP_EXCLUSIVE,
    BACKEND_VIRTUAL_DISPLAY_CONTAINER,
    ExclusiveLeaseContentionError,
    FencingViolationError,
    GhostHandsSessionPool,
    HeadlessBrowserCdpDriver,
    LocalDesktopExclusiveDriver,
    VirtualDisplayContainerDriver,
)
from fractalpus.modality_router import (
    ModalityAttemptResult,
    ModalityOutcome,
    ModalityRouter,
    ModalityRouteRequest,
    ModalityTier,
)
from fractalpus.rsi.lineage import (
    EvaluationReceipt,
    NegativeResultLedger,
    PairedTaskOutcome,
    RuleEval,
    create_heldout_split,
    create_mutation_proposal,
    pin_evaluator_manifest,
    promote_winner,
    run_auto_prune,
    run_firewalled_evaluation,
    run_paired_shadow_trial,
    verify_split_isolation,
)
from fractalpus.smartscripts._primitives import (
    GuardedTrace,
    ReadSetMemoGraph,
    SkillCompiler,
    SkillExecutor,
    TraceStep,
    TrajectoryStep,
    VerificationReceipt,
    WorkflowTrajectory,
    non_null_guard,
    range_guard,
    run_skill_compiler_r1_5,
    schema_guard,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    BLACKBOARD_FILENAME,
    COGNITIVE_TRACE_FILENAME,
    DEFAULT_SEED_SCARS,
    GRAVEYARD_FILENAME,
    GRAVEYARD_INDEX_FILENAME,
    SEEDED_TRACE_FILENAME,
    SYNTHETIC_WAL_FILENAME,
    format_brief_scar_advisories,
    query_graveyard_for_brief,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    EVAL_SCRIPT_SOURCE as _EVAL_SCRIPT_SOURCE,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    ONBOARD_CONSUMER_PYPROJECT as _ONBOARD_CONSUMER_PYPROJECT,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    ONBOARD_PROBE_SCRIPT as _ONBOARD_PROBE_SCRIPT,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    atomic_write_json as _atomic_write_json,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    atomic_write_text as _atomic_write_text,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    future_utc_iso as _future_utc_iso,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    glob_matches as _glob_matches,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    load_scar_index as _load_scar_index,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    normalize_glob_pattern as _normalize_glob_pattern,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    split_csv as _split_csv,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    EVIDENCE_CLASSES,
    NON_LIVE_EVIDENCE_CLASSES,
    SCHEMA_VERSION,
    SYNTHETIC_THEATER_ERROR_CODE,
    DogfoodCycleReport,
    EngineStageReceipt,
    EvidenceClass,
    SyntheticTheaterViolationError,
    build_dogfood_cycle_report,
    evaluate_onboarding_payload,
    summarize_stage_receipt,
    validate_stage_honesty,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    ONBOARD_CONCURRENCY_KEYS as _ONBOARD_CONCURRENCY_KEYS,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    ONBOARD_GHOST_HANDS_KEYS as _ONBOARD_GHOST_HANDS_KEYS,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    ONBOARD_GITIGNORE_ENTRIES as _ONBOARD_GITIGNORE_ENTRIES,
)

# ---------------------------------------------------------------------------
# Public Orchestrator
# ---------------------------------------------------------------------------


def _run_stage_safely(engine_id: str, stage_name: str, fn: Any) -> EngineStageReceipt:
    t0 = time.perf_counter()
    try:
        return fn()
    except SyntheticTheaterViolationError:
        raise
    except Exception as exc:  # noqa: BLE001 - stage isolation boundary records error receipt
        return EngineStageReceipt(
            engine_id=engine_id,
            stage_name=stage_name,
            status="error",
            unit_verified=False,
            live_verified=False,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=f"{exc.__class__.__name__}: {exc}",
            evidence_class="degraded",
            synthetic_smoke_ok=False,
            provenance_summary=f"Stage raised {exc.__class__.__name__}: {exc}",
        )


def run_self_host_dogfood_cycle(
    repo_root: str | Path,
    ops_dir: str | Path,
    live_mode: bool = True,
    *,
    downstream_repo: str | Path | None = None,
) -> DogfoodCycleReport:
    """Execute one full 6-engine self-hosting dogfood cycle.

    Never mutates ``repo_root`` tracked files; writes state exclusively inside
    ``ops_dir``. Safe and idempotent across repeated invocations.
    """
    repo_path = Path(repo_root).resolve()
    ops_path = Path(ops_dir).resolve()
    ops_path.mkdir(parents=True, exist_ok=True)

    stages = [
        _run_stage_safely(
            "cognitive_profiler_trace_jit",
            "Cognitive Profiler + Trace-JIT",
            lambda: _run_stage_cognitive_profiler_and_jit(repo_path, ops_path, live_mode),
        ),
        _run_stage_safely(
            "blackboard_causal_graveyard",
            "Stigmergic Blackboard & Causal Graveyard",
            lambda: _run_stage_blackboard_graveyard(ops_path, live_mode),
        ),
        _run_stage_safely(
            "modality_router_skill_compiler",
            "Modality Router & WAL Skill Compiler",
            lambda: _run_stage_modality_and_skill_compiler(repo_path, ops_path, live_mode),
        ),
        _run_stage_safely(
            "federated_tablets_verifier",
            "Zero-Trust Federated Tablets Publisher & Verifier",
            lambda: _run_stage_federated_tablets(ops_path, live_mode),
        ),
        _run_stage_safely(
            "shadow_evolution_cycle",
            "Live Shadow-Evolution Cycle",
            lambda: _run_stage_shadow_evolution(ops_path, live_mode),
        ),
        _run_stage_safely(
            "gh_pool_host_verification",
            "Authorized Ghost Hands Session Pool Host Verification",
            lambda: _run_stage_gh_pool(ops_path, live_mode),
        ),
    ]

    for stage in stages:
        validate_stage_honesty(stage)

    rsi_empirical_stage = _run_stage_safely(
        "rsi_empirical_checks",
        "RSI Empirical Fail-Closed Checks",
        lambda: _run_stage_rsi_empirical_checks(repo_path, ops_path, live_mode),
    )
    rsi_empirical_summary = summarize_stage_receipt(rsi_empirical_stage)

    downstream_onboarding_stage = _run_stage_safely(
        "downstream_onboarding_checks",
        "Downstream Onboarding Defaults & Clean PYTHONPATH Verification",
        lambda: verify_downstream_onboarding_defaults(
            ops_path,
            live_mode=live_mode,
            repo_root=repo_path,
        ),
    )
    downstream_onboarding_summary = summarize_stage_receipt(downstream_onboarding_stage)

    downstream_mission_stage = _run_stage_safely(
        "downstream_repo_mission_dogfood",
        "Autonomous Downstream Repo Mission Dogfood & Airlock",
        lambda: verify_downstream_repo_mission_dogfood(
            ops_path,
            downstream_repo=downstream_repo,
            live_mode=live_mode,
            repo_root=repo_path,
        ),
    )
    downstream_mission_summary = summarize_stage_receipt(downstream_mission_stage)

    return build_dogfood_cycle_report(
        repo_root=repo_path,
        ops_dir=ops_path,
        live_mode=live_mode,
        stages=stages,
        rsi_empirical_summary=rsi_empirical_summary,
        downstream_onboarding_summary=downstream_onboarding_summary,
        downstream_mission_summary=downstream_mission_summary,
        ts_utc=utc_now_iso(),
    )


run_dogfood = run_self_host_dogfood_cycle


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.self_host_dogfood",
        description="Run the 6-engine Fractalpus self-hosting dogfood loop or query the causal graveyard.",
    )
    parser.add_argument("--repo-root", default=".", help="Repository root to inspect (read-only).")
    parser.add_argument(
        "--ops-dir",
        default=".ops/self_host_dogfood",
        help="Directory where dogfood state, ledgers, tablets, and indexes are written.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--live", action="store_true", help="Run full live-mode verification (default).")
    mode_group.add_argument("--unit-only", action="store_true", help="Run unit-safe verification without live subprocesses.")
    parser.add_argument("--json-out", default=None, help="Optional path to write full JSON report.")
    parser.add_argument("--query-globs", default=None, help="Comma-separated globs for graveyard recall mode.")
    parser.add_argument("--query-tags", default=None, help="Comma-separated tags for graveyard recall mode.")
    parser.add_argument(
        "--downstream-repo",
        default=None,
        help="Optional downstream repository path for autonomous mission dogfood verification.",
    )
    args = parser.parse_args(argv)

    if args.query_globs is not None:
        globs = _split_csv(args.query_globs)
        tags = _split_csv(args.query_tags)
        advisories = query_graveyard_for_brief(globs=globs, tags=tags, ops_dir=args.ops_dir, limit=5)
        if args.json_out:
            _atomic_write_json(Path(args.json_out), {"advisories": advisories})
        formatted = format_brief_scar_advisories(advisories)
        if formatted:
            print(formatted)
        return 0

    live_mode = not bool(args.unit_only)
    report = run_self_host_dogfood_cycle(
        repo_root=args.repo_root,
        ops_dir=args.ops_dir,
        live_mode=live_mode,
        downstream_repo=args.downstream_repo,
    )
    if args.json_out:
        _atomic_write_text(Path(args.json_out), report.to_json())
    print(report.to_json(), end="")
    return 0 if report.overall_status != "error" else 1


if __name__ == "__main__":
    raise SystemExit(main())
