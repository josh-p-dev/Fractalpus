"""4-Rung Autonomic Crystallizer package for Fractalpus.

Crystallizes recurring Python workflows down the four-rung ladder:
1. Frontier GUI S2 trajectory capture
2. Ephemeral mind distillation
3. Taste-the-Sauce ``smartscript.v2`` compilation
4. Sovereign native kernel synthesis (Blood / Mojo), differential oracle
   verification, and Rev-62 Pillar-4 strangler deletion planning.
"""

from __future__ import annotations

from .differential_oracle import (
    DEFAULT_E_VALUE_THRESHOLD,
    DEFAULT_MIN_VECTORS,
    DifferentialMismatch,
    DifferentialOracleReport,
    canonical_json_bytes,
    run_differential_oracle,
)
from .pipeline import (
    BASELINE_PYTHON_LOC,
    TARGET_PYTHON_LOC,
    CrystallizationRunReport,
    FourRungCrystallizer,
    ModuleCrystallizationScore,
    RungReceipt,
    ingest_external_bounty_portals,
    rank_python_modules,
    run_post_wave_consolidation,
)
from .strangler_deleter import (
    DeletionCandidate,
    StranglerDeletionManifest,
    plan_strangler_deletion,
)
from .wave_closeout_hook import (
    DEFAULT_MIN_REPETITIONS,
    DEFAULT_QUEUE_FILENAME,
    DEFAULT_TOKENS_PER_STEP,
    CrystallizationCandidate,
    WaveCloseoutReport,
    enqueue_crystallization_candidates,
    evaluate_wave_crystallization_candidates,
)

__all__: list[str] = [
    "BASELINE_PYTHON_LOC",
    "DEFAULT_E_VALUE_THRESHOLD",
    "DEFAULT_MIN_REPETITIONS",
    "DEFAULT_MIN_VECTORS",
    "DEFAULT_QUEUE_FILENAME",
    "DEFAULT_TOKENS_PER_STEP",
    "TARGET_PYTHON_LOC",
    "CrystallizationCandidate",
    "CrystallizationRunReport",
    "DeletionCandidate",
    "DifferentialMismatch",
    "DifferentialOracleReport",
    "FourRungCrystallizer",
    "ModuleCrystallizationScore",
    "RungReceipt",
    "StranglerDeletionManifest",
    "WaveCloseoutReport",
    "canonical_json_bytes",
    "enqueue_crystallization_candidates",
    "evaluate_wave_crystallization_candidates",
    "ingest_external_bounty_portals",
    "plan_strangler_deletion",
    "rank_python_modules",
    "run_differential_oracle",
    "run_post_wave_consolidation",
]

try:
    from .blood_transpiler import BloodTranspileResult as BloodTranspileResult
    from .blood_transpiler import transpile_python_to_blood as transpile_python_to_blood
    from .blood_transpiler import (
        verify_blood_source_via_cli as verify_blood_source_via_cli,
    )
except ImportError:
    pass
else:
    __all__.extend(
        [
            "BloodTranspileResult",
            "transpile_python_to_blood",
            "verify_blood_source_via_cli",
        ]
    )

try:
    from .mojo_transpiler import (
        SOVEREIGN_KERNEL_ABI_VERSION as SOVEREIGN_KERNEL_ABI_VERSION,
    )
    from .mojo_transpiler import MojoTranspileResult as MojoTranspileResult
    from .mojo_transpiler import transpile_python_to_mojo as transpile_python_to_mojo
    from .mojo_transpiler import validate_mojo_kernel_abi as validate_mojo_kernel_abi
except ImportError:
    pass
else:
    __all__.extend(
        [
            "SOVEREIGN_KERNEL_ABI_VERSION",
            "MojoTranspileResult",
            "transpile_python_to_mojo",
            "validate_mojo_kernel_abi",
        ]
    )
