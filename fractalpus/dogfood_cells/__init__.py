"""Domain-cohesive stage cells extracted from ``fractalpus.self_host_dogfood``.

Each cell is independently importable with zero imports from
``fractalpus.self_host_dogfood`` to guarantee zero circular imports.
"""

from __future__ import annotations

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

__all__ = [
    "_create_sterile_dogfood_repo",
    "_evaluate_onboarding_payload",
    "_parse_trace_line_to_record",
    "_run_git_cmd",
    "_run_onboarding_probe_subprocess",
    "_run_stage_blackboard_graveyard",
    "_run_stage_cognitive_profiler_and_jit",
    "_run_stage_federated_tablets",
    "_run_stage_gh_pool",
    "_run_stage_modality_and_skill_compiler",
    "_run_stage_rsi_empirical_checks",
    "_run_stage_shadow_evolution",
    "_seed_onboarding_consumer_repo",
    "seed_causal_graveyard",
    "verify_downstream_onboarding_defaults",
    "verify_downstream_repo_mission_dogfood",
]
