"""Ghost Hands hardware input experiment matrix package."""

from __future__ import annotations

from .common import (
    Desktop1InterferenceMonitor,
    ExperimentResult,
    compute_pixel_delta,
    log_falsification,
    sign_receipt,
)
from .exp_a_windows_synthetic_pointer import run_exp_a_windows_synthetic_pointer
from .exp_b_multiseat_gpu_scaling import (
    compute_dynamic_seat_plan,
    run_exp_b_multiseat_gpu_scaling,
)
from .exp_c_native_preemption_harness import (
    HumanPreemptionHarness,
    generate_bezier_trajectory,
    run_exp_c_native_preemption_harness,
)
from .matrix_runner import run_experiment_matrix

__all__ = [
    "Desktop1InterferenceMonitor",
    "ExperimentResult",
    "HumanPreemptionHarness",
    "compute_dynamic_seat_plan",
    "compute_pixel_delta",
    "generate_bezier_trajectory",
    "log_falsification",
    "run_exp_a_windows_synthetic_pointer",
    "run_exp_b_multiseat_gpu_scaling",
    "run_exp_c_native_preemption_harness",
    "run_experiment_matrix",
    "sign_receipt",
]
