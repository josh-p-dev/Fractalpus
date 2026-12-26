"""Wave 6 Sleep Consolidation & Living Brain Engine package (PEP 562 lazy imports)."""

from __future__ import annotations

import importlib
from typing import Any

_SUBMODULES: frozenset[str] = frozenset(
    {
        "autophagy",
        "reflex_harvester",
        "overlay_evolver",
        "shift_compactor",
        "sleep_engine",
    }
)

_SYMBOL_TO_SUBMODULE: dict[str, str] = {
    # Sleep Engine
    "SCHEMA_VERSION": "sleep_engine",
    "VALID_ARENA_MODES": "sleep_engine",
    "normalize_glob": "sleep_engine",
    "globs_overlap": "sleep_engine",
    "verify_lanes_disjoint": "sleep_engine",
    "partition_disjoint_lanes": "sleep_engine",
    "generate_next_wave_plan": "sleep_engine",
    "run_sleep_consolidation": "sleep_engine",
    "run_post_wave_consolidation": "sleep_engine",
    # Reflex Harvester
    "DEFAULT_SCAR_TTL_DAYS": "reflex_harvester",
    "DEFAULT_SCAR_TTL_WAVES": "reflex_harvester",
    "PROVENANCE_LIVE": "reflex_harvester",
    "HarvestedScar": "reflex_harvester",
    "GraveyardHarvestReport": "reflex_harvester",
    "CompiledSmartScriptCandidate": "reflex_harvester",
    "TraceCompilerReport": "reflex_harvester",
    "harvest_graveyard_antibodies": "reflex_harvester",
    "compile_traces_to_smartscripts": "reflex_harvester",
    "run_reflex_harvest": "reflex_harvester",
    # Overlay Evolver
    "MAX_OVERLAY_INSTRUCTIONS_CHARS": "overlay_evolver",
    "MIN_OVERLAY_INSTRUCTIONS_CHARS": "overlay_evolver",
    "MAX_ACTIVE_OVERLAYS": "overlay_evolver",
    "MAX_PINS_BLOCK_CHARS": "overlay_evolver",
    "MAX_PCP_CHARS": "overlay_evolver",
    "OVERLAY_ID_RE": "overlay_evolver",
    "SHA256_HEX_RE": "overlay_evolver",
    "ALLOWED_OVERLAY_STATES": "overlay_evolver",
    "RoleSliceMetrics": "overlay_evolver",
    "OverlayProposal": "overlay_evolver",
    "GateEvaluationResult": "overlay_evolver",
    "OverlayEvolutionReport": "overlay_evolver",
    "mine_underperforming_slices": "overlay_evolver",
    "mine_underperforming_slices_with_diagnostics": "overlay_evolver",
    "propose_bounded_overlays": "overlay_evolver",
    "evaluate_and_gate_overlay": "overlay_evolver",
    "evolve_specialization_overlays": "overlay_evolver",
    # Shift Compactor
    "is_pid_alive": "shift_compactor",
    "classify_shift_card": "shift_compactor",
    "compact_retired_shifts": "shift_compactor",
    "prune_bus_watches": "shift_compactor",
    "compute_cost_efficiency_receipt": "shift_compactor",
    "run_shift_compaction": "shift_compactor",
    # Autophagy
    "DEFAULT_AUTOPHAGY_TTL_DAYS": "autophagy",
    "DEFAULT_AUTOPHAGY_TTL_WAVES": "autophagy",
    "DEFAULT_REPORT_RELPATH": "autophagy",
    "detect_cement_tests": "autophagy",
    "scan_ssot_literal_drift": "autophagy",
    "emit_graveyard_antibodies": "autophagy",
    "build_entropy_reaper_pr_plan": "autophagy",
    "run_autophagy_sweep": "autophagy",
    "BORAX_SHELFWARE_TAG": "autophagy",
    "detect_borax_shelfware_organs": "autophagy",
}

__all__ = [
    *sorted(_SUBMODULES),
    *_SYMBOL_TO_SUBMODULE.keys(),
]


def __getattr__(name: str) -> Any:
    if name in _SUBMODULES:
        mod = importlib.import_module(f"{__name__}.{name}")
        globals()[name] = mod
        return mod
    submod_name = _SYMBOL_TO_SUBMODULE.get(name)
    if submod_name is not None:
        mod = importlib.import_module(f"{__name__}.{submod_name}")
        value = getattr(mod, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
