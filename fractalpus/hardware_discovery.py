"""Backward-compatible re-export shim for ``fractalpus.hardware``.

All implementation now lives in the first-class ``fractalpus.hardware`` package:
- ``fractalpus.hardware.accelerator_probe``
- ``fractalpus.hardware.python_env_ranker``

Every public symbol from base ``0f4e4ad7`` is preserved here so existing
callers and monkeypatching tests continue to work without modification.
"""

from __future__ import annotations

from pathlib import Path
from typing import Mapping, Sequence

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
    discover_hardware as _discover_hardware_impl,
    discover_python_candidates,
    format_human,
)


def discover_hardware(
    *,
    prefer_gpu: bool = True,
    device_preference: str | None = None,
    candidates: Sequence[Path | str] | None = None,
    required_packages: Sequence[str] = (),
    deep_import: bool = True,
    timeout_s: float = 10.0,
    env: Mapping[str, str] | None = None,
    current_python: Path | str | None = None,
) -> HardwareDiscoveryReport:
    """Delegate to ``fractalpus.hardware.discover_hardware``.

    Forwards this module's current ``probe_*`` attributes so callers/tests
    that monkeypatch ``fractalpus.hardware_discovery.probe_*`` keep working.
    """
    return _discover_hardware_impl(
        prefer_gpu=prefer_gpu,
        device_preference=device_preference,
        candidates=candidates,
        required_packages=required_packages,
        deep_import=deep_import,
        timeout_s=timeout_s,
        env=env,
        current_python=current_python,
        _probe_cuda_driver=probe_cuda_driver,
        _probe_apple_silicon=probe_apple_silicon,
        _probe_rocm_driver=probe_rocm_driver,
        _probe_cpu_info=probe_cpu_info,
        _probe_interpreter=probe_interpreter,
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
