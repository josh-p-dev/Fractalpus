"""Thin strangler-fig facade for SmartScript primitives (Rev47-3A).

All implementations live in modular cells under
``fractalpus.smartscripts.primitive_cells``:
- ``common``: shared constants, helpers, and ``CompilationGateError``
- ``skill_models``: skill trajectory, condition, manifest, and receipt models
- ``skill_compiler``: ``SkillCompiler``, ``SkillExecutor``, ``run_skill_compiler_r1_5``
- ``fsm_models``: FSM workflow models and behavior freedom gate
- ``fsm_compiler``: ``TrajectoryMiner``, FSM compilation and execution
- ``memo_guards``: ``ReadSetMemoGraph`` and IRT guard factories
- ``trace_jit``: guarded traces, PIC, abort tracker, and commit-point OSR deopt
- ``ablation``: stack-descent ablation runner and report models

Includes PEP 562 ``__getattr__`` fallback so any internal symbol accessed on
``_primitives`` resolves cleanly to its owning cell module with identical
object identity.
"""

from __future__ import annotations

from typing import Any

from . import primitive_cells as _cells
from .primitive_cells.ablation import (
    AblationArmMetrics,
    AblationReport,
    _oracle_t4_compute,
    _run_ablation_with_ledger,
    run_stack_descent_ablation,
)
from .primitive_cells.common import (
    VALID_OPERATORS,
    VALID_PARAM_TYPES,
    CompilationGateError,
    _FULL_PLACEHOLDER_RE,
    _PLACEHOLDER_RE,
    _SLUG_NON_ALNUM_RE,
    _STEP_KIND_ALIASES,
    _append_jsonl,
    _canonical_json,
    _evaluate_condition,
    _infer_type_name,
    _is_strict_number,
    _matches_param_type,
    _parameterize_string,
    _parameterize_value,
    _rejection_reason,
    _render_value,
    _resolve_dot_path,
    _sha256_hex,
    _slugify,
    _strict_equal,
    _utc_now_iso,
    extract_parameter_names,
)
from .primitive_cells.fsm_compiler import (
    TrajectoryMiner,
    _render_params,
    compile_fsm_smartscript,
    execute_fsm,
    try_compile_fsm_smartscript,
)
from .primitive_cells.fsm_models import (
    CompiledFSMWorkflow,
    FreedomGateRejection,
    FSMExecutionResult,
    FSMState,
    FSMTransition,
    FSMWorkflowTrajectory,
    LeakageError,
    WorkflowStep,
    _validate_public_value,
    compute_behavior_freedom,
    sanitize_public_text,
)
from .primitive_cells.memo_guards import (
    IRTGuard,
    ReadSetMemoGraph,
    _MemoNode,
    _matches_expected_type,
    digest_guard,
    non_null_guard,
    range_guard,
    schema_guard,
)
from .primitive_cells.skill_compiler import (
    SkillCompiler,
    SkillExecutor,
    StepRunner,
    System2Fallback,
    run_skill_compiler_r1_5,
)
from .primitive_cells.skill_models import (
    CompiledSkillManifest,
    InputParamSpec,
    SkillCondition,
    SkillExecutionReceipt,
    TrajectoryStep,
    VerificationReceipt,
    WorkflowTrajectory,
)
from .primitive_cells.trace_jit import (
    PIC_K_MAX,
    TRACE_MAX_ABORTS,
    VALID_SIDE_EFFECTS,
    GuardedTrace,
    PolymorphicInlineCache,
    SnapBailout,
    TraceAbortTracker,
    TraceExecutionResult,
    TraceStep,
    _COMMIT_MUTATING_KEYWORDS,
    _PURE_KEYWORDS,
    _extract_step_field,
    build_non_replay_receipt,
    classify_step_effect,
    compute_commit_point_index,
    evaluate_deopt_disposition,
)

__all__ = [
    # skill_compiler constants & helpers
    "VALID_PARAM_TYPES",
    "VALID_OPERATORS",
    "CompilationGateError",
    "TrajectoryStep",
    "VerificationReceipt",
    "WorkflowTrajectory",
    "InputParamSpec",
    "SkillCondition",
    "CompiledSkillManifest",
    "SkillCompiler",
    "SkillExecutionReceipt",
    "SkillExecutor",
    "extract_parameter_names",
    "run_skill_compiler_r1_5",
    # stigmergy_compiler (non-pheromone)
    "LeakageError",
    "sanitize_public_text",
    "WorkflowStep",
    "FSMWorkflowTrajectory",
    "FSMTransition",
    "FSMState",
    "CompiledFSMWorkflow",
    "FSMExecutionResult",
    "FreedomGateRejection",
    "compute_behavior_freedom",
    "TrajectoryMiner",
    "compile_fsm_smartscript",
    "try_compile_fsm_smartscript",
    "execute_fsm",
    # trace_jit
    "ReadSetMemoGraph",
    "IRTGuard",
    "non_null_guard",
    "schema_guard",
    "range_guard",
    "digest_guard",
    "TraceStep",
    "SnapBailout",
    "TraceExecutionResult",
    "GuardedTrace",
    "AblationArmMetrics",
    "AblationReport",
    "run_stack_descent_ablation",
    # v3.0 Stack-Descent Tracing JIT upgrades
    "VALID_SIDE_EFFECTS",
    "classify_step_effect",
    "compute_commit_point_index",
    "evaluate_deopt_disposition",
    "build_non_replay_receipt",
    "PIC_K_MAX",
    "TRACE_MAX_ABORTS",
    "TraceAbortTracker",
    "PolymorphicInlineCache",
]


def __getattr__(name: str) -> Any:
    try:
        return getattr(_cells, name)
    except AttributeError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
