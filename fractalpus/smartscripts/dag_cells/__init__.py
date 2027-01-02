"""Strangler-Fig DAG executor cells under ``fractalpus.smartscripts.dag_cells``."""

from __future__ import annotations

from fractalpus.smartscripts.dag_cells.dag_graph_planner import (
    SubPlaybookCache,
    SubPlaybookComposer,
    SubPlaybookContract,
    SubPlaybookContractError,
    SubPlaybookCycleError,
    SubPlaybookDepthError,
    SubPlaybookError,
    SubPlaybookReceipt,
    apply_output_namespace,
    bind_parameters,
    compute_acyclic_depth,
    compute_execution_waves,
    parse_immutable_ref,
    render_dag_ascii,
    render_dag_mermaid,
    validate_and_simulate_pipeline,
    validate_contract_values,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    OPENROUTER_CHAT_COMPLETIONS_URL,
    compose_dag_smartscript,
    execute_dag_wave_with_backpressure,
    execute_depot_manifest,
    run_speculative_pair,
    run_speculative_race,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    BreakerTrippedError,
    DagExecutionError,
    NodeExecutionReceipt,
    SmartScriptDagReceipt,
    TierBBlockedError,
)

__all__ = [
    "OPENROUTER_CHAT_COMPLETIONS_URL",
    "BreakerTrippedError",
    "DagExecutionError",
    "NodeExecutionReceipt",
    "SmartScriptDagReceipt",
    "SubPlaybookCache",
    "SubPlaybookComposer",
    "SubPlaybookContract",
    "SubPlaybookContractError",
    "SubPlaybookCycleError",
    "SubPlaybookDepthError",
    "SubPlaybookError",
    "SubPlaybookReceipt",
    "TierBBlockedError",
    "apply_output_namespace",
    "bind_parameters",
    "compose_dag_smartscript",
    "compute_acyclic_depth",
    "compute_execution_waves",
    "execute_dag_wave_with_backpressure",
    "execute_depot_manifest",
    "parse_immutable_ref",
    "render_dag_ascii",
    "render_dag_mermaid",
    "run_speculative_pair",
    "run_speculative_race",
    "validate_and_simulate_pipeline",
    "validate_contract_values",
]
