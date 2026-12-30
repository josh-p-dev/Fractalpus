"""Backward-compatible re-export shim for ``fractalpus.hardware``.

All implementation now lives in the first-class ``fractalpus.hardware`` package:
- ``fractalpus.hardware.accelerator_probe``
- ``fractalpus.hardware.python_env_ranker``

Every public symbol from base ``0f4e4ad7`` is preserved here so existing
callers and monkeypatching tests continue to work without modification.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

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
from fractalpus.hardware.cross_repo_headroom_broker import (
    CrossRepoHeadroomBroker,
    HardwareHeadroomSnapshot,
    HeadroomArbitration,
    RepoTenantLease,
    sample_hardware_headroom,
)
from fractalpus.hardware.python_env_ranker import (
    discover_hardware as _discover_hardware_impl,
)
from fractalpus.hardware.python_env_ranker import (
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


def discover_hardware_headroom(
    *,
    prefer_gpu: bool = True,
    device_preference: str | None = None,
    candidates: Sequence[Path | str] | None = None,
    required_packages: Sequence[str] = (),
    deep_import: bool = True,
    timeout_s: float = 10.0,
    env: Mapping[str, str] | None = None,
    current_python: Path | str | None = None,
    ram_sampler: Callable[[], tuple[float | None, float | None]] | None = None,
    cpu_sampler: Callable[[], float | None] | None = None,
    gpu_sampler: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run hardware discovery and pair it with a live hardware headroom snapshot.

    Preserves ``prefer_gpu=True`` default, explicit ``device_preference``, and
    honest CUDA/ROCm/Apple Silicon capability reporting.
    """
    report = discover_hardware(
        prefer_gpu=prefer_gpu,
        device_preference=device_preference,
        candidates=candidates,
        required_packages=required_packages,
        deep_import=deep_import,
        timeout_s=timeout_s,
        env=env,
        current_python=current_python,
    )

    if report.cuda.driver_detected:
        gpu_available = True
        gpu_backend: str | None = "cuda"
        gpu_names: tuple[str, ...] = tuple(
            str(g.get("name", "")) if isinstance(g, Mapping) else str(g)
            for g in report.cuda.gpus
            if (g.get("name") if isinstance(g, Mapping) else g)
        )
    elif report.rocm.driver_detected:
        gpu_available = True
        gpu_backend = "rocm"
        gpu_names = tuple(str(g) for g in getattr(report.rocm, "gpus", ()) if g)
    elif report.apple_silicon.hardware_supported:
        gpu_available = True
        gpu_backend = "mps"
        chip = getattr(report.apple_silicon, "chip_name", None)
        gpu_names = (str(chip),) if chip else ()
    else:
        gpu_available = False
        gpu_backend = None
        gpu_names = ()

    headroom = sample_hardware_headroom(
        ram_sampler=ram_sampler,
        cpu_sampler=cpu_sampler,
        gpu_sampler=gpu_sampler,
        gpu_backend_override=gpu_backend,
        gpu_available_override=gpu_available,
        gpu_names_override=gpu_names,
    )

    return {
        "hardware_report": report,
        "headroom": headroom,
        "prefer_gpu": prefer_gpu,
        "device_preference": device_preference,
        "recommended_backend": report.selected_device,
    }


__all__ = [
    "ERROR_SCHEMA_VERSION",
    "GPU_BACKENDS",
    "ONNX_CPU_PROVIDERS",
    "SCHEMA_VERSION",
    "VALID_DEVICE_PREFERENCES",
    "AppleSiliconCapability",
    "CpuCapability",
    "CrossRepoHeadroomBroker",
    "CudaCapability",
    "HardwareDiscoveryReport",
    "HardwareHeadroomSnapshot",
    "HeadroomArbitration",
    "InterpreterProbe",
    "OnnxCapability",
    "RepoTenantLease",
    "RocmCapability",
    "augment_macos_gui_path",
    "discover_hardware",
    "discover_hardware_headroom",
    "discover_python_candidates",
    "filter_onnx_accelerator_providers",
    "format_human",
    "is_onnx_accelerator_provider",
    "probe_apple_silicon",
    "probe_cpu_info",
    "probe_cuda_driver",
    "probe_interpreter",
    "probe_rocm_driver",
    "sample_hardware_headroom",
]
