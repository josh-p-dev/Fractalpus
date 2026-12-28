"""First-class cross-OS hardware & multi-Python accelerator discovery package."""

from __future__ import annotations

from fractalpus.hardware.accelerator_probe import (
    ERROR_SCHEMA_VERSION,
    GPU_BACKENDS,
    ONNX_CPU_PROVIDERS,
    SCHEMA_VERSION,
    VALID_DEVICE_PREFERENCES,
    AppleSiliconCapability,
    CpuCapability,
    CudaCapability,
    HardwareDiscoveryReport,
    InterpreterProbe,
    OnnxCapability,
    RocmCapability,
    augment_macos_gui_path,
    filter_onnx_accelerator_providers,
    is_onnx_accelerator_provider,
    probe_apple_silicon,
    probe_cpu_info,
    probe_cuda_driver,
    probe_interpreter,
    probe_rocm_driver,
)
from fractalpus.hardware.python_env_ranker import (
    discover_hardware,
    discover_python_candidates,
    format_human,
)

__all__ = [
    "AppleSiliconCapability",
    "CpuCapability",
    "CudaCapability",
    "ERROR_SCHEMA_VERSION",
    "GPU_BACKENDS",
    "HardwareDiscoveryReport",
    "InterpreterProbe",
    "ONNX_CPU_PROVIDERS",
    "OnnxCapability",
    "RocmCapability",
    "SCHEMA_VERSION",
    "VALID_DEVICE_PREFERENCES",
    "augment_macos_gui_path",
    "discover_hardware",
    "discover_python_candidates",
    "filter_onnx_accelerator_providers",
    "format_human",
    "is_onnx_accelerator_provider",
    "probe_apple_silicon",
    "probe_cpu_info",
    "probe_cuda_driver",
    "probe_interpreter",
    "probe_rocm_driver",
]
