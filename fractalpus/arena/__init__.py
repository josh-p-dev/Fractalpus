"""Unified evaluation arena package for Fractalpus (Pillars A & B).

Pure standard-library re-exports with zero side effects on import:
- ``singularity_arena``: Real v3.N vs v3.N+1 holdout evaluation arena (Pillar A).
- ``friction_to_pr``: Fail-closed friction-to-PR closed-loop engine (Pillar B).
"""

from __future__ import annotations

from . import friction_to_pr, singularity_arena
from .friction_to_pr import (
    EXIT_IMMUTABLE_RAIL,
    EXIT_REPRO_NOT_CONFIRMED,
    ChallengerArmScore,
    ChallengerVerdict,
    FrictionReceipt,
    FrictionRunConfig,
    RailCheckResult,
    ReproConfirmation,
    check_immutable_rails_fail_closed,
    confirm_failing_repro,
    evaluate_challenger_arms,
    generate_challenger_manifest,
    ingest_github_issue,
    ingest_graveyard_scar,
    load_friction_receipt,
    main as friction_to_pr_main,
    run_friction_to_pr,
)
from .singularity_arena import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_REGRESSION,
    SCHEMA_VERSION,
    DomainSummary,
    RegressionComparison,
    ReleaseRunReceipt,
    TaskReceipt,
    append_trajectory_jsonl,
    compare_release_receipts,
    main as singularity_arena_main,
    materialize_ref_sandbox,
    render_scoreboard_markdown,
    run_domain_1_cold_onboarding,
    run_domain_2_engineering_guards,
    run_domain_3_sensory_rsi,
    run_release_arena,
)

__all__ = [
    # Submodules
    "singularity_arena",
    "friction_to_pr",
    # Shared constants
    "SCHEMA_VERSION",
    "EXIT_OK",
    "EXIT_ERROR",
    # Pillar A: SingularityArena
    "EXIT_REGRESSION",
    "TaskReceipt",
    "DomainSummary",
    "ReleaseRunReceipt",
    "RegressionComparison",
    "materialize_ref_sandbox",
    "run_domain_1_cold_onboarding",
    "run_domain_2_engineering_guards",
    "run_domain_3_sensory_rsi",
    "run_release_arena",
    "compare_release_receipts",
    "append_trajectory_jsonl",
    "render_scoreboard_markdown",
    "singularity_arena_main",
    # Pillar B: Friction-to-PR
    "EXIT_IMMUTABLE_RAIL",
    "EXIT_REPRO_NOT_CONFIRMED",
    "FrictionReceipt",
    "RailCheckResult",
    "ReproConfirmation",
    "ChallengerArmScore",
    "ChallengerVerdict",
    "FrictionRunConfig",
    "ingest_github_issue",
    "ingest_graveyard_scar",
    "load_friction_receipt",
    "check_immutable_rails_fail_closed",
    "confirm_failing_repro",
    "generate_challenger_manifest",
    "evaluate_challenger_arms",
    "run_friction_to_pr",
    "friction_to_pr_main",
]

try:
    from . import frontier_tasks
    from .frontier_tasks import (
        FrontierAxisResult,
        FrontierSuiteReceipt,
        compare_frontier_receipts,
        run_axis_1_polyglot_swe,
        run_axis_2_ghost_hands_smartscripts,
        run_axis_3_anti_fossilization,
        run_frontier_suite,
    )
except ImportError:
    pass
else:
    __all__.extend(
        [
            "frontier_tasks",
            "FrontierAxisResult",
            "FrontierSuiteReceipt",
            "run_axis_1_polyglot_swe",
            "run_axis_2_ghost_hands_smartscripts",
            "run_axis_3_anti_fossilization",
            "run_frontier_suite",
            "compare_frontier_receipts",
        ]
    )
