"""Fractalpus SmartScripts Engine public exports."""

from __future__ import annotations

from .compiler import (
    SmartScriptCompiler,
    SmartScriptManifest,
    SmartScriptStep,
    compile_action_trajectories,
    generate_script_source,
    mint_patched_version,
    seal_cerebellum_playbook,
    validate_step_safety,
    verify_sealed_playbook,
)
from .healer import (
    HealResult,
    RepairProposal,
    RepairStrategy,
    SelfHealingEngine,
    StepFailureContext,
    build_hosted_jev_drift_resolver,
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
    normalize_recorded_trajectory,
    start_session,
)
from .runtime import (
    SmartScriptExecutionReceipt,
    SmartScriptRuntime,
    SmartScriptStore,
    get_skill_status,
    retire_skill,
    shadow_verify_skill,
    update_capability_index,
)
from .trajectory_cerebellum import (
    CEREBELLUM_SCHEMA_VERSION,
    DEFAULT_SLA_MS,
    HOSTED_JEV_VISION_EXECUTION_KIND,
    HOSTED_JEV_VISION_MODEL,
    JEV_INPUT_USD_PER_MTOK,
    JEV_OUTPUT_USD_PER_MTOK,
    VALID_ACTION_MODALITIES,
    VALID_BROWSER_ACTIONS,
    VALID_CLI_ACTIONS,
    VALID_DESKTOP_ACTIONS,
    VALID_DRIFT_KINDS,
    VALID_HYBRID_NODE_TIERS,
    ActionTrajectory,
    BrowserAnchor,
    CerebellumError,
    CliAnchor,
    CompiledPlaybook,
    DesktopAnchor,
    DriftDetectedError,
    DriftResolution,
    DriftResolver,
    DriftSignal,
    HealProvenanceReceipt,
    HostedJevVisionDriftResolver,
    HybridNodeAnchor,
    PlaybookIntegrityError,
    PlaybookRegistry,
    PlaybookVerificationReceipt,
    ProceduralCerebellumCompiler,
    ProceduralCerebellumEngine,
    StepExecutor,
    SubPlaybookAnchor,
    TierBCompilationBlockedError,
    TrajectoryCluster,
    TrajectoryStep,
    cluster_trajectories,
    compute_dhash_hamming,
    compute_trajectory_fingerprint,
    detect_step_drift,
    is_tier_b_blocked_step,
    normalize_trajectory,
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
    "normalize_recorded_trajectory",
    # compiler
    "SmartScriptStep",
    "SmartScriptManifest",
    "validate_step_safety",
    "generate_script_source",
    "mint_patched_version",
    "SmartScriptCompiler",
    "compile_action_trajectories",
    "seal_cerebellum_playbook",
    "verify_sealed_playbook",
    # runtime
    "SmartScriptStore",
    "SmartScriptExecutionReceipt",
    "SmartScriptRuntime",
    "update_capability_index",
    "shadow_verify_skill",
    "retire_skill",
    "get_skill_status",
    # healer
    "StepFailureContext",
    "RepairProposal",
    "HealResult",
    "RepairStrategy",
    "SelfHealingEngine",
    "build_hosted_jev_drift_resolver",
    # trajectory_cerebellum
    "CEREBELLUM_SCHEMA_VERSION",
    "VALID_ACTION_MODALITIES",
    "VALID_DESKTOP_ACTIONS",
    "VALID_BROWSER_ACTIONS",
    "VALID_CLI_ACTIONS",
    "VALID_DRIFT_KINDS",
    "VALID_HYBRID_NODE_TIERS",
    "HOSTED_JEV_VISION_MODEL",
    "HOSTED_JEV_VISION_EXECUTION_KIND",
    "JEV_INPUT_USD_PER_MTOK",
    "JEV_OUTPUT_USD_PER_MTOK",
    "DEFAULT_SLA_MS",
    "CerebellumError",
    "TierBCompilationBlockedError",
    "PlaybookIntegrityError",
    "DriftDetectedError",
    "DesktopAnchor",
    "BrowserAnchor",
    "CliAnchor",
    "SubPlaybookAnchor",
    "HybridNodeAnchor",
    "PlaybookRegistry",
    "TrajectoryStep",
    "ActionTrajectory",
    "compute_dhash_hamming",
    "normalize_trajectory",
    "compute_trajectory_fingerprint",
    "is_tier_b_blocked_step",
    "TrajectoryCluster",
    "cluster_trajectories",
    "PlaybookVerificationReceipt",
    "CompiledPlaybook",
    "ProceduralCerebellumCompiler",
    "DriftSignal",
    "DriftResolution",
    "HealProvenanceReceipt",
    "DriftResolver",
    "StepExecutor",
    "detect_step_drift",
    "HostedJevVisionDriftResolver",
    "ProceduralCerebellumEngine",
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

try:
    from . import miner as _miner  # noqa: F401
    for _sym in getattr(_miner, "__all__", ()):
        if _sym not in globals():
            globals()[_sym] = getattr(_miner, _sym)
            __all__.append(_sym)
except ImportError:
    pass

try:
    from . import graduation as _graduation  # noqa: F401
    for _sym in getattr(_graduation, "__all__", ()):
        if _sym not in globals():
            globals()[_sym] = getattr(_graduation, _sym)
            __all__.append(_sym)
except ImportError:
    pass

try:
    from . import breakers as _breakers  # noqa: F401
    for _sym in getattr(_breakers, "__all__", ()):
        if _sym not in globals():
            globals()[_sym] = getattr(_breakers, _sym)
            __all__.append(_sym)
except ImportError:
    pass

try:
    from fractalpus.smartscripts import dag as _dag  # noqa: F401
    for _sym in getattr(_dag, "__all__", ()):
        if _sym not in globals():
            globals()[_sym] = getattr(_dag, _sym)
            __all__.append(_sym)
except ImportError:
    pass

try:
    from fractalpus.smartscripts import ops_pack as _ops_pack  # noqa: F401
    for _sym in getattr(_ops_pack, "__all__", ()):
        if _sym not in globals():
            globals()[_sym] = getattr(_ops_pack, _sym)
            __all__.append(_sym)
except ImportError:
    pass

try:
    from fractalpus.smartscripts import ops_autopilot as _ops_autopilot  # noqa: F401
    for _sym in getattr(_ops_autopilot, "__all__", ()):
        if _sym not in globals():
            globals()[_sym] = getattr(_ops_autopilot, _sym)
            __all__.append(_sym)
except ImportError:
    pass

try:
    from fractalpus.smartscripts import subplaybook as _subplaybook  # noqa: F401
    for _sym in getattr(_subplaybook, "__all__", ()):
        if _sym not in globals():
            globals()[_sym] = getattr(_subplaybook, _sym)
            __all__.append(_sym)
except ImportError:
    pass

try:
    from fractalpus.smartscripts import dag_executor as _dag_executor  # noqa: F401
    for _sym in getattr(_dag_executor, "__all__", ()):
        if _sym not in globals():
            globals()[_sym] = getattr(_dag_executor, _sym)
            __all__.append(_sym)
except ImportError:
    pass

try:
    from fractalpus.smartscripts import cerebellum_compiler as _cerebellum_compiler  # noqa: F401
    for _sym in getattr(_cerebellum_compiler, "__all__", ()):
        if _sym not in globals():
            globals()[_sym] = getattr(_cerebellum_compiler, _sym)
            __all__.append(_sym)
except ImportError:
    pass
