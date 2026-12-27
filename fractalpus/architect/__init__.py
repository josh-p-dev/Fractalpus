"""Polyglot architect package for contention radar and strangler planning."""

from .contention_radar import format_scan_summary, scan_contention
from .louvain_amdahl_decomposer import (
    amdahl_speedup,
    build_cross_file_symbol_graph,
    build_python_symbol_graph,
    compute_cut_ratio,
    compute_modularity,
    decompose_swarm_tasks,
    default_coordination_cost,
    detect_cell_import_cycles,
    find_optimal_lane_count,
    louvain_communities,
    plan_louvain_strangler_split,
)
from .strangler_applier import apply_strangler_split, format_apply_summary
from .strangler_planner import (
    format_plan_markdown,
    modularize_repo,
    plan_strangler_split,
)
from .wave_compiler import compile_parallel_wave, format_wave_compile_summary
from .wave_partitioner import format_partition_summary, partition_epic_wave

__all__ = [
    "amdahl_speedup",
    "build_cross_file_symbol_graph",
    "build_python_symbol_graph",
    "compute_cut_ratio",
    "compute_modularity",
    "decompose_swarm_tasks",
    "default_coordination_cost",
    "detect_cell_import_cycles",
    "find_optimal_lane_count",
    "louvain_communities",
    "plan_louvain_strangler_split",
    "scan_contention",
    "format_scan_summary",
    "apply_strangler_split",
    "format_apply_summary",
    "plan_strangler_split",
    "format_plan_markdown",
    "modularize_repo",
    "partition_epic_wave",
    "format_partition_summary",
    "compile_parallel_wave",
    "format_wave_compile_summary",
]
