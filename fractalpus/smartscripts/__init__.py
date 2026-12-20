"""Fractalpus SmartScripts Engine public exports."""

from __future__ import annotations

from .compiler import (
    SmartScriptCompiler,
    SmartScriptManifest,
    SmartScriptStep,
    generate_script_source,
    mint_patched_version,
    validate_step_safety,
)
from .healer import (
    HealResult,
    RepairProposal,
    RepairStrategy,
    SelfHealingEngine,
    StepFailureContext,
)
from .recorder import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    VALID_PROVENANCES,
    VALID_STEP_KINDS,
    RecordedStep,
    RecordedTrajectory,
    TrajectoryRecorder,
    append_session_step,
    atomic_append_jsonl,
    finish_session,
    load_wal,
    start_session,
)
from .runtime import (
    SmartScriptExecutionReceipt,
    SmartScriptRuntime,
    SmartScriptStore,
)

__all__ = [
    # recorder
    "VALID_STEP_KINDS",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "VALID_PROVENANCES",
    "atomic_append_jsonl",
    "load_wal",
    "RecordedStep",
    "RecordedTrajectory",
    "TrajectoryRecorder",
    "start_session",
    "append_session_step",
    "finish_session",
    # compiler
    "SmartScriptStep",
    "SmartScriptManifest",
    "validate_step_safety",
    "generate_script_source",
    "mint_patched_version",
    "SmartScriptCompiler",
    # runtime
    "SmartScriptStore",
    "SmartScriptExecutionReceipt",
    "SmartScriptRuntime",
    # healer
    "StepFailureContext",
    "RepairProposal",
    "HealResult",
    "RepairStrategy",
    "SelfHealingEngine",
]

try:
    from .fleet_ops import (
        FLEET_SKILL_IDS,
        FleetScriptSpec,
        build_fleet_manifest,
        build_fleet_repair_callback,
        get_fleet_callable_registry,
        get_fleet_catalog,
        get_fleet_spec,
        materialize_fleet_scripts,
        materialize_fleet_skill,
        run_fleet_script,
    )

    __all__.extend(
        [
            "FLEET_SKILL_IDS",
            "FleetScriptSpec",
            "get_fleet_catalog",
            "get_fleet_spec",
            "build_fleet_manifest",
            "materialize_fleet_skill",
            "materialize_fleet_scripts",
            "get_fleet_callable_registry",
            "build_fleet_repair_callback",
            "run_fleet_script",
        ]
    )
except ImportError:
    pass
