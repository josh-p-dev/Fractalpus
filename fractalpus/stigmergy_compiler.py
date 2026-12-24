# WAVE2-DELETE-SHIM
"""Backward-compat re-export shim for fractalpus.pheromones and _primitives."""
from __future__ import annotations

from fractalpus.pheromones import (  # noqa: F401
    PheromoneBlackboard,
    PheromoneEntry,
    PheromoneSignal,
    main,
    run_self_test,
)
from fractalpus.smartscripts._primitives import (  # noqa: F401
    CompiledFSMWorkflow, FSMExecutionResult, FSMState, FSMTransition,
    FSMWorkflowTrajectory, FSMWorkflowTrajectory as WorkflowTrajectory,
    FreedomGateRejection, LeakageError, TrajectoryMiner, WorkflowStep,
    _canonical_json, _sha256_hex, _utc_now_iso,
    compile_fsm_smartscript, compute_behavior_freedom, execute_fsm,
    sanitize_public_text, try_compile_fsm_smartscript,
)
