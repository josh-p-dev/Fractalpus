"""Wave 6 Sleep Consolidation & Living Brain Engine package."""

from __future__ import annotations

from fractalpus.consolidation import (
    overlay_evolver,
    reflex_harvester,
    shift_compactor,
    sleep_engine,
)
from fractalpus.consolidation.overlay_evolver import (
    ALLOWED_OVERLAY_STATES,
    MAX_ACTIVE_OVERLAYS,
    MAX_OVERLAY_INSTRUCTIONS_CHARS,
    MAX_PCP_CHARS,
    MAX_PINS_BLOCK_CHARS,
    MIN_OVERLAY_INSTRUCTIONS_CHARS,
    OVERLAY_ID_RE,
    SHA256_HEX_RE,
    GateEvaluationResult,
    OverlayEvolutionReport,
    OverlayProposal,
    RoleSliceMetrics,
    evaluate_and_gate_overlay,
    evolve_specialization_overlays,
    mine_underperforming_slices,
    mine_underperforming_slices_with_diagnostics,
    propose_bounded_overlays,
)
from fractalpus.consolidation.reflex_harvester import (
    DEFAULT_SCAR_TTL_DAYS,
    DEFAULT_SCAR_TTL_WAVES,
    PROVENANCE_LIVE,
    CompiledSmartScriptCandidate,
    GraveyardHarvestReport,
    HarvestedScar,
    TraceCompilerReport,
    compile_traces_to_smartscripts,
    harvest_graveyard_antibodies,
    run_reflex_harvest,
)
from fractalpus.consolidation.shift_compactor import (
    classify_shift_card,
    compact_retired_shifts,
    compute_cost_efficiency_receipt,
    is_pid_alive,
    prune_bus_watches,
    run_shift_compaction,
)
from fractalpus.consolidation.sleep_engine import (
    SCHEMA_VERSION,
    VALID_ARENA_MODES,
    generate_next_wave_plan,
    globs_overlap,
    normalize_glob,
    partition_disjoint_lanes,
    run_sleep_consolidation,
    verify_lanes_disjoint,
)

__all__ = [
    # Submodules
    "reflex_harvester",
    "overlay_evolver",
    "shift_compactor",
    "sleep_engine",
    # Sleep Engine
    "SCHEMA_VERSION",
    "VALID_ARENA_MODES",
    "normalize_glob",
    "globs_overlap",
    "verify_lanes_disjoint",
    "partition_disjoint_lanes",
    "generate_next_wave_plan",
    "run_sleep_consolidation",
    # Reflex Harvester
    "DEFAULT_SCAR_TTL_DAYS",
    "DEFAULT_SCAR_TTL_WAVES",
    "PROVENANCE_LIVE",
    "HarvestedScar",
    "GraveyardHarvestReport",
    "CompiledSmartScriptCandidate",
    "TraceCompilerReport",
    "harvest_graveyard_antibodies",
    "compile_traces_to_smartscripts",
    "run_reflex_harvest",
    # Overlay Evolver
    "MAX_OVERLAY_INSTRUCTIONS_CHARS",
    "MIN_OVERLAY_INSTRUCTIONS_CHARS",
    "MAX_ACTIVE_OVERLAYS",
    "MAX_PINS_BLOCK_CHARS",
    "MAX_PCP_CHARS",
    "OVERLAY_ID_RE",
    "SHA256_HEX_RE",
    "ALLOWED_OVERLAY_STATES",
    "RoleSliceMetrics",
    "OverlayProposal",
    "GateEvaluationResult",
    "OverlayEvolutionReport",
    "mine_underperforming_slices",
    "mine_underperforming_slices_with_diagnostics",
    "propose_bounded_overlays",
    "evaluate_and_gate_overlay",
    "evolve_specialization_overlays",
    # Shift Compactor
    "is_pid_alive",
    "classify_shift_card",
    "compact_retired_shifts",
    "prune_bus_watches",
    "compute_cost_efficiency_receipt",
    "run_shift_compaction",
]
