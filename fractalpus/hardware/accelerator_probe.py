"""Cross-OS hardware & accelerator probe primitives.

Supports:
- NVIDIA CUDA (Windows/Linux) via ``nvidia-smi`` + verified ``torch.cuda``
- AMD ROCm (Linux) via ``rocm-smi`` + verified ``torch.version.hip``
- DirectML (Windows) via verified ``torch_directml`` and/or ONNX ``DmlExecutionProvider``
- Apple Silicon / Metal (macOS ``arm64``/``aarch64``) Metal, MPS, MLX / ``mlx_audio``, CoreML
- ONNX Runtime **only** when a non-CPU accelerator execution provider is present
  (``CPUExecutionProvider`` alone is treated as CPU fallback, never as an accelerator)
- Honest CPU fallback with logical cores, RAM, and SIMD flags

Honesty Ladder invariants:
1. ``driver_detected`` (e.g. ``nvidia-smi``) NEVER implies
   ``runtime_cuda_verified=True`` or ``cuda_available=True``.
2. ``cuda_available=True`` requires BOTH ``torch.cuda.is_available()`` AND a
   non-empty ``torch.version.cuda`` WITHOUT ``torch.version.hip``.
3. Missing/broken/timed-out interpreters record ``healthy=False`` with ``error``
   and never raise.
4. ``onnxruntime.get_available_providers()`` containing only
   ``CPUExecutionProvider`` NEVER sets ``runtime_onnx_verified=True``.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "HardwareDiscoveryReportV1"
ERROR_SCHEMA_VERSION = "HardwareDiscoveryErrorV1"
VALID_DEVICE_PREFERENCES = frozenset(
    {
        "auto",
        "gpu",
        "cuda",
        "rocm",
        "directml",
        "metal",
        "mps",
        "mlx",
        "coreml",
        "onnx",
        "cpu",
    }
)
GPU_BACKENDS = ("cuda", "rocm", "directml", "mlx", "mps", "metal", "coreml", "onnx")
ONNX_CPU_PROVIDERS = frozenset({"CPUExecutionProvider"})
ONNX_DIRECTML_PROVIDER = "DmlExecutionProvider"

_MACOS_GUI_EXTRA_PATHS = ("/opt/homebrew/bin", "/usr/local/bin")


# ---------------------------------------------------------------------------
# ONNX Provider Classification
# ---------------------------------------------------------------------------


def is_onnx_accelerator_provider(provider: str) -> bool:
    """Return True iff *provider* is a non-CPU ONNX Runtime accelerator provider.

    ``onnxruntime.get_available_providers()`` always includes
    ``CPUExecutionProvider`` even on CPU-only installs, so that provider MUST
    never be counted as a hardware accelerator.
    """
    cleaned = str(provider or "").strip()
    if not cleaned:
        return False
    return cleaned not in ONNX_CPU_PROVIDERS


def filter_onnx_accelerator_providers(providers: Sequence[str]) -> list[str]:
    """Filter a sequence of ONNX Runtime providers down to non-CPU accelerators."""
    result: list[str] = []
    for p in providers:
        cleaned = str(p or "").strip()
        if is_onnx_accelerator_provider(cleaned) and cleaned not in result:
            result.append(cleaned)
    return result


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class CudaCapability:
    driver_detected: bool = False
    driver_version: str | None = None
    gpus: list[dict[str, Any]] = field(default_factory=list)
    binary_path: str | None = None
    error: str | None = None


@dataclass
class AppleSiliconCapability:
    hardware_supported: bool = False
    chip_name: str | None = None
    memory_mb: int | None = None
    cpu_count: int | None = None
    runtime_metal_verified: bool = False
    runtime_mps_verified: bool = False
    runtime_mlx_verified: bool = False
    runtime_coreml_verified: bool = False
    error: str | None = None


@dataclass
class DirectMLCapability:
    torch_directml_installed: bool = False
    onnx_dml_provider_available: bool = False
    runtime_directml_verified: bool = False
    device_name: str | None = None
    device_count: int = 0
    vram_mb: int | None = None
    error: str | None = None


@dataclass
class RocmCapability:
    driver_detected: bool = False
    gpus: list[str] = field(default_factory=list)
    binary_path: str | None = None
    runtime_rocm_verified: bool = False
    error: str | None = None


@dataclass
class OnnxCapability:
    onnxruntime_installed: bool = False
    providers: list[str] = field(default_factory=list)
    accelerator_providers: list[str] = field(default_factory=list)
    runtime_onnx_verified: bool = False
    error: str | None = None


@dataclass
class CpuCapability:
    logical_cores: int | None = None
    architecture: str = ""
    os: str = ""
    processor: str = ""
    total_ram_mb: int | None = None
    simd_flags: list[str] = field(default_factory=list)


@dataclass
class InterpreterProbe:
    python: str
    healthy: bool
    probe_mode: str = "deep_import"
    python_version: str | None = None
    torch_installed: bool = False
    torch_version: str | None = None
    torch_cuda_version: str | None = None
    torch_hip_version: str | None = None
    torch_directml_installed: bool = False
    mlx_installed: bool = False
    mlx_audio_installed: bool = False
    coreml_installed: bool = False
    onnxruntime_installed: bool = False
    onnx_providers: list[str] = field(default_factory=list)
    onnx_accelerator_providers: list[str] = field(default_factory=list)
    cuda_available: bool | None = False
    runtime_cuda_verified: bool = False
    runtime_rocm_verified: bool = False
    runtime_directml_verified: bool = False
    runtime_metal_verified: bool = False
    runtime_mps_verified: bool = False
    runtime_mlx_verified: bool = False
    runtime_coreml_verified: bool = False
    runtime_onnx_verified: bool = False
    gpu_name: str | None = None
    gpu_count: int = 0
    gpu_vram_mb: int | None = None
    required_packages: list[str] = field(default_factory=list)
    missing_packages: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def any_gpu_verified(self) -> bool:
        return bool(
            self.runtime_cuda_verified
            or self.runtime_rocm_verified
            or self.runtime_directml_verified
            or self.runtime_metal_verified
            or self.runtime_mps_verified
            or self.runtime_mlx_verified
            or self.runtime_coreml_verified
            or self.runtime_onnx_verified
        )

    @property
    def verified_backends(self) -> list[str]:
        backends: list[str] = []
        if self.runtime_cuda_verified:
            backends.append("cuda")
        if self.runtime_rocm_verified:
            backends.append("rocm")
        if self.runtime_directml_verified:
            backends.append("directml")
        if self.runtime_mlx_verified:
            backends.append("mlx")
        if self.runtime_mps_verified:
            backends.append("mps")
        if self.runtime_metal_verified:
            backends.append("metal")
        if self.runtime_coreml_verified:
            backends.append("coreml")
        if self.runtime_onnx_verified:
            backends.append("onnx")
        return backends


@dataclass
class HardwareDiscoveryReport:
    schema_version: str = SCHEMA_VERSION
    probe_mode: str = "deep_import"
    prefer_gpu: bool = True
    device_preference: str = "auto"
    override_source: str | None = None
    current_python: str = ""
    selected_python: str | None = None
    selected_device: str = "cpu"
    cuda_driver_detected: bool = False
    cuda_available: bool | None = False
    runtime_cuda_verified: bool = False
    runtime_rocm_verified: bool = False
    runtime_directml_verified: bool = False
    runtime_metal_verified: bool = False
    runtime_mps_verified: bool = False
    runtime_mlx_verified: bool = False
    runtime_coreml_verified: bool = False
    runtime_onnx_verified: bool = False
    gpu_name: str | None = None
    gpu_vram_mb: int | None = None
    any_runtime_cuda_verified: bool = False
    any_runtime_rocm_verified: bool = False
    any_runtime_directml_verified: bool = False
    any_runtime_metal_verified: bool = False
    any_runtime_mps_verified: bool = False
    any_runtime_mlx_verified: bool = False
    any_runtime_coreml_verified: bool = False
    any_runtime_onnx_verified: bool = False
    any_runtime_gpu_verified: bool = False
    gpu_interpreters: list[str] = field(default_factory=list)
    cuda: CudaCapability = field(default_factory=CudaCapability)
    apple_silicon: AppleSiliconCapability = field(default_factory=AppleSiliconCapability)
    rocm: RocmCapability = field(default_factory=RocmCapability)
    directml: DirectMLCapability = field(default_factory=DirectMLCapability)
    onnx: OnnxCapability = field(default_factory=OnnxCapability)
    cpu: CpuCapability = field(default_factory=CpuCapability)
    interpreters: list[InterpreterProbe] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# macOS GUI PATH & Subprocess Helpers
# ---------------------------------------------------------------------------


def augment_macos_gui_path(
    path_value: str | None = None,
    *,
    is_darwin: bool | None = None,
) -> str:
    """Ensure ``/opt/homebrew/bin`` and ``/usr/local/bin`` are on PATH on macOS."""
    darwin = (platform.system() == "Darwin") if is_darwin is None else bool(is_darwin)
    raw = os.environ.get("PATH", "") if path_value is None else path_value
    if not darwin:
        return raw
    parts = [p for p in raw.split(os.pathsep) if p]
    for extra in _MACOS_GUI_EXTRA_PATHS:
        if extra not in parts:
            parts.append(extra)
    return os.pathsep.join(parts)


def _augmented_env(
    base_env: Mapping[str, str] | None = None,
    *,
    is_darwin: bool | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    darwin = (platform.system() == "Darwin") if is_darwin is None else bool(is_darwin)
    if darwin:
        env["PATH"] = augment_macos_gui_path(env.get("PATH", ""), is_darwin=True)
    return env


def _run_cmd(
    argv: list[str],
    *,
    timeout_s: float = 10.0,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        shell=False,
        env=dict(env) if env is not None else None,
        **windows_silent_subprocess_kwargs(),
    )


# ---------------------------------------------------------------------------
# Hardware / Driver Probes
# ---------------------------------------------------------------------------


def _find_nvidia_smi(
    *,
    env: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
) -> str | None:
    env_map = os.environ if env is None else env
    found = shutil.which("nvidia-smi", path=env_map.get("PATH"))
    if found:
        return found
    win = (sys.platform == "win32") if is_windows is None else bool(is_windows)
    if win:
        sys_root = env_map.get("SystemRoot") or env_map.get("SYSTEMROOT") or r"C:\Windows"
        prog_files = env_map.get("ProgramFiles") or env_map.get("PROGRAMFILES") or r"C:\Program Files"
        fallbacks = [
            Path(sys_root) / "System32" / "nvidia-smi.exe",
            Path(prog_files) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe",
        ]
        for candidate in fallbacks:
            if candidate.is_file():
                return str(candidate)
    return None


def probe_cuda_driver(
    *,
    timeout_s: float = 5.0,
    env: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
) -> CudaCapability:
    """Probe NVIDIA GPU driver via ``nvidia-smi``.

    NOTE: This probes the OS driver ONLY. It never verifies Python/PyTorch CUDA.
    """
    binary = _find_nvidia_smi(env=env, is_windows=is_windows)
    if not binary:
        return CudaCapability(driver_detected=False, binary_path=None)

    try:
        proc = _run_cmd(
            [
                binary,
                "--query-gpu=name,memory.total,driver_version",
                "--format=csv,noheader,nounits",
            ],
            timeout_s=timeout_s,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CudaCapability(
            driver_detected=False,
            binary_path=binary,
            error=f"{type(exc).__name__}: {exc}",
        )

    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return CudaCapability(
            driver_detected=False,
            binary_path=binary,
            error=err_text,
        )

    gpus: list[dict[str, Any]] = []
    driver_version: str | None = None
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = [p.strip() for p in stripped.split(",")]
        name = parts[0] if len(parts) > 0 else "Unknown NVIDIA GPU"
        memory_mb: int | None = None
        if len(parts) > 1:
            try:
                parsed_mem = float(parts[1])
                if math.isfinite(parsed_mem) and parsed_mem >= 0.0:
                    memory_mb = int(parsed_mem)
            except (TypeError, ValueError, OverflowError):
                memory_mb = None
        if len(parts) > 2 and parts[2] and driver_version is None:
            driver_version = parts[2]
        gpus.append({"name": name, "memory_mb": memory_mb})

    return CudaCapability(
        driver_detected=len(gpus) > 0,
        driver_version=driver_version,
        gpus=gpus,
        binary_path=binary,
    )


def probe_apple_silicon(
    *,
    timeout_s: float = 5.0,
    env: Mapping[str, str] | None = None,
    system_name: str | None = None,
    machine_name: str | None = None,
) -> AppleSiliconCapability:
    """Probe Apple Silicon hardware on macOS (darwin + arm64/aarch64)."""
    sys_name = platform.system() if system_name is None else system_name
    mach = (platform.machine() if machine_name is None else machine_name).lower()
    if sys_name != "Darwin":
        return AppleSiliconCapability(hardware_supported=False)

    is_arm = mach in {"arm64", "aarch64"}
    aug_env = _augmented_env(env, is_darwin=True)
    chip_name: str | None = None
    memory_mb: int | None = None
    cpu_count: int | None = None
    error: str | None = None

    def _sysctl(key: str) -> str | None:
        nonlocal error
        try:
            proc = _run_cmd(["sysctl", "-n", key], timeout_s=timeout_s, env=aug_env)
            if proc.returncode == 0:
                val = (proc.stdout or "").strip()
                return val or None
        except (OSError, subprocess.TimeoutExpired) as exc:
            error = f"{type(exc).__name__}: {exc}"
        return None

    chip_name = _sysctl("machdep.cpu.brand_string")
    mem_raw = _sysctl("hw.memsize")
    if mem_raw and mem_raw.isdigit():
        memory_mb = int(mem_raw) // (1024 * 1024)
    ncpu_raw = _sysctl("hw.ncpu")
    if ncpu_raw and ncpu_raw.isdigit():
        cpu_count = int(ncpu_raw)

    return AppleSiliconCapability(
        hardware_supported=is_arm,
        chip_name=chip_name,
        memory_mb=memory_mb,
        cpu_count=cpu_count,
        error=error,
    )


def _find_rocm_smi(
    *,
    env: Mapping[str, str] | None = None,
    system_name: str | None = None,
) -> str | None:
    env_map = os.environ if env is None else env
    found = shutil.which("rocm-smi", path=env_map.get("PATH"))
    if found:
        return found
    sys_name = platform.system() if system_name is None else system_name
    if sys_name != "Windows":
        fallback = Path("/opt/rocm/bin/rocm-smi")
        if fallback.is_file():
            return str(fallback)
    return None


def probe_rocm_driver(
    *,
    timeout_s: float = 5.0,
    env: Mapping[str, str] | None = None,
    system_name: str | None = None,
) -> RocmCapability:
    """Probe AMD ROCm driver via ``rocm-smi``."""
    binary = _find_rocm_smi(env=env, system_name=system_name)
    if not binary:
        return RocmCapability(driver_detected=False, binary_path=None)

    try:
        proc = _run_cmd([binary, "--showproductname"], timeout_s=timeout_s, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return RocmCapability(
            driver_detected=False,
            binary_path=binary,
            error=f"{type(exc).__name__}: {exc}",
        )

    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return RocmCapability(
            driver_detected=False,
            binary_path=binary,
            error=err_text,
        )

    gpus: list[str] = []
    for line in (proc.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if (
            "card series" in lower or "card model" in lower or "product name" in lower
        ) and ":" in stripped:
            val = stripped.split(":", 1)[1].strip()
            if val and val not in gpus:
                gpus.append(val)
    if not gpus and (proc.stdout or "").strip():
        gpus.append("AMD ROCm GPU")

    return RocmCapability(
        driver_detected=len(gpus) > 0,
        gpus=gpus,
        binary_path=binary,
    )


def _detect_total_ram_mb(
    *,
    system_name: str | None = None,
    timeout_s: float = 3.0,
) -> int | None:
    sys_name = platform.system() if system_name is None else system_name
    try:
        if sys_name == "Windows":
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return int(stat.ullTotalPhys // (1024 * 1024))
        elif sys_name == "Linux":
            meminfo = Path("/proc/meminfo")
            if meminfo.is_file():
                for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("MemTotal:"):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            return int(parts[1]) // 1024
        elif sys_name == "Darwin":
            proc = _run_cmd(["sysctl", "-n", "hw.memsize"], timeout_s=timeout_s)
            if proc.returncode == 0:
                raw = (proc.stdout or "").strip()
                if raw.isdigit():
                    return int(raw) // (1024 * 1024)
    except (OSError, AttributeError, ValueError, subprocess.SubprocessError):
        return None
    return None


def _detect_simd_flags(
    *,
    system_name: str | None = None,
    machine_name: str | None = None,
    timeout_s: float = 3.0,
) -> list[str]:
    sys_name = platform.system() if system_name is None else system_name
    mach = (platform.machine() if machine_name is None else machine_name).lower()
    found: list[str] = []

    def _add(flag: str) -> None:
        if flag not in found:
            found.append(flag)

    try:
        if sys_name == "Windows":
            is_present = ctypes.windll.kernel32.IsProcessorFeaturePresent  # type: ignore[attr-defined]
            win_flags = (
                (38, "sse4_2"),
                (39, "avx"),
                (40, "avx2"),
                (41, "avx512"),
                (19, "neon"),
            )
            for code, name in win_flags:
                if is_present(code):
                    _add(name)
        elif sys_name == "Linux":
            cpuinfo = Path("/proc/cpuinfo")
            if cpuinfo.is_file():
                text = cpuinfo.read_text(encoding="utf-8", errors="ignore").lower()
                for line in text.splitlines():
                    if line.startswith(("flags", "features")) and ":" in line:
                        tokens = set(line.split(":", 1)[1].split())
                        for tok, canon in (
                            ("sse4_2", "sse4_2"),
                            ("avx", "avx"),
                            ("avx2", "avx2"),
                            ("avx512f", "avx512"),
                            ("asimd", "asimd"),
                            ("neon", "neon"),
                        ):
                            if tok in tokens:
                                _add(canon)
                        break
        elif sys_name == "Darwin":
            if mach in {"arm64", "aarch64"}:
                _add("neon")
            else:
                proc = _run_cmd(["sysctl", "-n", "machdep.cpu.features"], timeout_s=timeout_s)
                if proc.returncode == 0:
                    tokens = set((proc.stdout or "").lower().split())
                    if "sse4.2" in tokens:
                        _add("sse4_2")
                    if "avx1.0" in tokens or "avx" in tokens:
                        _add("avx")
                proc7 = _run_cmd(["sysctl", "-n", "machdep.cpu.leaf7_features"], timeout_s=timeout_s)
                if proc7.returncode == 0:
                    tokens7 = set((proc7.stdout or "").lower().split())
                    if "avx2" in tokens7:
                        _add("avx2")
                    if "avx512f" in tokens7:
                        _add("avx512")
    except (OSError, AttributeError, ValueError, subprocess.SubprocessError):
        return found

    if not found and mach in {"arm64", "aarch64"}:
        _add("neon")
    return found


def probe_cpu_info(
    *,
    system_name: str | None = None,
    machine_name: str | None = None,
) -> CpuCapability:
    sys_name = platform.system() if system_name is None else system_name
    mach = platform.machine() if machine_name is None else machine_name
    return CpuCapability(
        logical_cores=os.cpu_count(),
        architecture=mach,
        os=sys_name,
        processor=platform.processor(),
        total_ram_mb=_detect_total_ram_mb(system_name=sys_name),
        simd_flags=_detect_simd_flags(system_name=sys_name, machine_name=mach),
    )


# ---------------------------------------------------------------------------
# Subprocess Interpreter Probe
# ---------------------------------------------------------------------------

_PROBE_SCRIPT = r"""
import importlib.util
import json
import platform
import sys

deep = sys.argv[1] == "1"
req_pkgs = json.loads(sys.argv[2])

result = {
    "python_version": ".".join(str(x) for x in sys.version_info[:3]),
    "torch_installed": False,
    "torch_version": None,
    "torch_cuda_version": None,
    "torch_hip_version": None,
    "torch_directml_installed": False,
    "mlx_installed": False,
    "mlx_audio_installed": False,
    "coreml_installed": False,
    "onnxruntime_installed": False,
    "onnx_providers": [],
    "onnx_accelerator_providers": [],
    "cuda_available": None if not deep else False,
    "runtime_cuda_verified": False,
    "runtime_rocm_verified": False,
    "runtime_directml_verified": False,
    "runtime_metal_verified": False,
    "runtime_mps_verified": False,
    "runtime_mlx_verified": False,
    "runtime_coreml_verified": False,
    "runtime_onnx_verified": False,
    "gpu_name": None,
    "gpu_count": 0,
    "gpu_vram_mb": None,
    "missing_packages": [],
}

for pkg in req_pkgs:
    if importlib.util.find_spec(pkg) is None:
        result["missing_packages"].append(pkg)

if not deep:
    result["torch_installed"] = importlib.util.find_spec("torch") is not None
    result["torch_directml_installed"] = importlib.util.find_spec("torch_directml") is not None
    result["mlx_installed"] = importlib.util.find_spec("mlx") is not None
    result["mlx_audio_installed"] = importlib.util.find_spec("mlx_audio") is not None
    result["coreml_installed"] = importlib.util.find_spec("coremltools") is not None
    result["onnxruntime_installed"] = importlib.util.find_spec("onnxruntime") is not None
    print(json.dumps(result))
    sys.exit(0)

if importlib.util.find_spec("torch") is not None:
    try:
        import torch  # type: ignore

        result["torch_installed"] = True
        result["torch_version"] = getattr(torch, "__version__", None)
        torch_ver = getattr(torch, "version", None)
        cuda_ver = getattr(torch_ver, "cuda", None) if torch_ver is not None else None
        hip_ver = getattr(torch_ver, "hip", None) if torch_ver is not None else None
        result["torch_cuda_version"] = cuda_ver
        result["torch_hip_version"] = hip_ver

        raw_cuda = False
        try:
            raw_cuda = bool(torch.cuda.is_available())
        except Exception:
            raw_cuda = False

        if raw_cuda and hip_ver:
            result["runtime_rocm_verified"] = True
            result["runtime_cuda_verified"] = False
            result["cuda_available"] = False
        elif raw_cuda and cuda_ver:
            result["runtime_cuda_verified"] = True
            result["runtime_rocm_verified"] = False
            result["cuda_available"] = True
        else:
            result["runtime_cuda_verified"] = False
            result["runtime_rocm_verified"] = False
            result["cuda_available"] = False

        if result["runtime_cuda_verified"] or result["runtime_rocm_verified"]:
            try:
                cnt = int(torch.cuda.device_count())
                result["gpu_count"] = cnt
                if cnt > 0:
                    result["gpu_name"] = str(torch.cuda.get_device_name(0))
                    props = torch.cuda.get_device_properties(0)
                    total_mem = getattr(props, "total_memory", None)
                    if isinstance(total_mem, (int, float)) and total_mem > 0:
                        result["gpu_vram_mb"] = int(total_mem // (1024 * 1024))
            except Exception:
                pass

        try:
            backends = getattr(torch, "backends", None)
            mps = getattr(backends, "mps", None)
            if mps is not None and bool(mps.is_available()):
                result["runtime_mps_verified"] = True
                result["runtime_metal_verified"] = True
        except Exception:
            pass
    except Exception:
        result["runtime_cuda_verified"] = False
        result["cuda_available"] = False

if importlib.util.find_spec("torch_directml") is not None:
    try:
        import torch_directml  # type: ignore

        result["torch_directml_installed"] = True
        is_avail = getattr(torch_directml, "is_available", None)
        dml_avail = bool(is_avail()) if callable(is_avail) else False
        if dml_avail:
            result["runtime_directml_verified"] = True
            dev_count_fn = getattr(torch_directml, "device_count", None)
            cnt = int(dev_count_fn()) if callable(dev_count_fn) else 1
            if cnt > 0:
                if result["gpu_count"] == 0:
                    result["gpu_count"] = cnt
                dev_name_fn = getattr(torch_directml, "device_name", None)
                if callable(dev_name_fn) and result["gpu_name"] is None:
                    dml_name = str(dev_name_fn(0) or "").strip()
                    if dml_name:
                        result["gpu_name"] = dml_name
    except Exception:
        pass

if importlib.util.find_spec("mlx_audio") is not None:
    result["mlx_audio_installed"] = True

if importlib.util.find_spec("mlx") is not None:
    try:
        import mlx.core as mx  # type: ignore

        result["mlx_installed"] = True
        metal = getattr(mx, "metal", None)
        if metal is not None and hasattr(metal, "is_available"):
            result["runtime_mlx_verified"] = bool(metal.is_available())
        else:
            dev = str(mx.default_device()).lower()
            result["runtime_mlx_verified"] = "gpu" in dev or "metal" in dev
        if result["runtime_mlx_verified"]:
            result["runtime_metal_verified"] = True
            if metal is not None and hasattr(metal, "device_info"):
                try:
                    info = metal.device_info()
                    if isinstance(info, dict):
                        if result["gpu_name"] is None and info.get("architecture"):
                            result["gpu_name"] = str(info["architecture"])
                        max_mem = info.get("max_recommended_working_set_size")
                        if (
                            result["gpu_vram_mb"] is None
                            and isinstance(max_mem, (int, float))
                            and max_mem > 0
                        ):
                            result["gpu_vram_mb"] = int(max_mem // (1024 * 1024))
                except Exception:
                    pass
    except Exception:
        pass

if importlib.util.find_spec("coremltools") is not None:
    try:
        import coremltools  # type: ignore  # noqa: F401

        result["coreml_installed"] = True
        is_apple_arm = (
            platform.system() == "Darwin"
            and platform.machine().lower() in {"arm64", "aarch64"}
        )
        result["runtime_coreml_verified"] = bool(is_apple_arm)
    except Exception:
        pass

if importlib.util.find_spec("onnxruntime") is not None:
    try:
        import onnxruntime as ort  # type: ignore

        result["onnxruntime_installed"] = True
        get_providers = getattr(ort, "get_available_providers", None)
        raw_providers = list(get_providers()) if callable(get_providers) else []
        providers = [str(p).strip() for p in raw_providers if str(p).strip()]
        accel_providers = [p for p in providers if p != "CPUExecutionProvider"]
        result["onnx_providers"] = providers
        result["onnx_accelerator_providers"] = accel_providers
        result["runtime_onnx_verified"] = bool(accel_providers)
        if "DmlExecutionProvider" in accel_providers:
            result["runtime_directml_verified"] = True
    except Exception:
        pass

print(json.dumps(result))
"""


def probe_interpreter(
    python_path: Path | str,
    *,
    required_packages: Sequence[str] = (),
    deep_import: bool = True,
    timeout_s: float = 10.0,
    env: Mapping[str, str] | None = None,
) -> InterpreterProbe:
    """Probe a single Python interpreter in a bounded subprocess.

    Never raises on broken, missing, crashing, or timed-out interpreters;
    records ``healthy=False`` with a clear ``error`` instead.
    """
    py_str = str(python_path)
    req_list = [str(p) for p in required_packages if str(p).strip()]
    mode = "deep_import" if deep_import else "fast_spec"

    if not Path(py_str).is_file():
        return InterpreterProbe(
            python=py_str,
            healthy=False,
            probe_mode=mode,
            cuda_available=None if not deep_import else False,
            required_packages=req_list,
            missing_packages=list(req_list),
            error=f"Interpreter not found: {py_str}",
        )

    aug_env = _augmented_env(env)
    try:
        proc = _run_cmd(
            [py_str, "-c", _PROBE_SCRIPT, "1" if deep_import else "0", json.dumps(req_list)],
            timeout_s=timeout_s,
            env=aug_env,
        )
    except subprocess.TimeoutExpired:
        return InterpreterProbe(
            python=py_str,
            healthy=False,
            probe_mode=mode,
            cuda_available=None if not deep_import else False,
            required_packages=req_list,
            missing_packages=list(req_list),
            error=f"Probe timed out after {timeout_s}s",
        )
    except OSError as exc:
        return InterpreterProbe(
            python=py_str,
            healthy=False,
            probe_mode=mode,
            cuda_available=None if not deep_import else False,
            required_packages=req_list,
            missing_packages=list(req_list),
            error=f"OSError: {exc}",
        )

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return InterpreterProbe(
            python=py_str,
            healthy=False,
            probe_mode=mode,
            cuda_available=None if not deep_import else False,
            required_packages=req_list,
            missing_packages=list(req_list),
            error=f"Probe exited with code {proc.returncode}: {err}",
        )

    stdout_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not stdout_lines:
        return InterpreterProbe(
            python=py_str,
            healthy=False,
            probe_mode=mode,
            cuda_available=None if not deep_import else False,
            required_packages=req_list,
            missing_packages=list(req_list),
            error="Probe produced empty stdout",
        )

    try:
        payload = json.loads(stdout_lines[-1])
        if not isinstance(payload, dict):
            raise TypeError("Probe JSON is not an object")
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        return InterpreterProbe(
            python=py_str,
            healthy=False,
            probe_mode=mode,
            cuda_available=None if not deep_import else False,
            required_packages=req_list,
            missing_packages=list(req_list),
            error=f"Invalid probe JSON: {exc}",
        )

    # Re-apply Honesty Ladder invariants strictly on parsed payload
    raw_onnx_providers = [
        str(p).strip() for p in (payload.get("onnx_providers") or []) if str(p).strip()
    ]
    accel_onnx_providers = filter_onnx_accelerator_providers(raw_onnx_providers)

    if deep_import:
        rt_rocm = bool(payload.get("runtime_rocm_verified", False))
        raw_rt_cuda = bool(payload.get("runtime_cuda_verified", False))
        torch_installed = bool(payload.get("torch_installed", False))
        torch_cuda_ver = payload.get("torch_cuda_version")
        torch_hip_ver = payload.get("torch_hip_version")
        # Never report cuda_available=True unless torch is installed, CUDA version
        # is present, HIP/ROCm is absent, and runtime verification succeeded.
        rt_cuda = bool(
            raw_rt_cuda
            and torch_installed
            and not rt_rocm
            and not torch_hip_ver
            and (torch_cuda_ver is None or bool(torch_cuda_ver))
        )
        rt_mps = bool(payload.get("runtime_mps_verified", False))
        rt_mlx = bool(payload.get("runtime_mlx_verified", False))
        rt_metal = bool(payload.get("runtime_metal_verified", False) or rt_mps or rt_mlx)
        rt_directml = bool(
            payload.get("runtime_directml_verified", False)
            or (ONNX_DIRECTML_PROVIDER in accel_onnx_providers)
        )
        rt_coreml = bool(payload.get("runtime_coreml_verified", False))
        # ONNX is an accelerator ONLY when at least one non-CPU provider is present.
        rt_onnx = bool(accel_onnx_providers)
        cuda_avail: bool | None = rt_cuda
    else:
        rt_cuda = False
        rt_rocm = False
        rt_directml = False
        rt_metal = False
        rt_mps = False
        rt_mlx = False
        rt_coreml = False
        rt_onnx = False
        cuda_avail = None

    raw_vram = payload.get("gpu_vram_mb")
    gpu_vram_mb = (
        int(raw_vram)
        if (
            isinstance(raw_vram, (int, float))
            and not isinstance(raw_vram, bool)
            and math.isfinite(float(raw_vram))
            and raw_vram > 0
        )
        else None
    )
    raw_gpu_count = payload.get("gpu_count", 0)
    gpu_count = (
        int(raw_gpu_count)
        if (
            isinstance(raw_gpu_count, (int, float))
            and not isinstance(raw_gpu_count, bool)
            and math.isfinite(float(raw_gpu_count))
            and raw_gpu_count >= 0
        )
        else 0
    )

    return InterpreterProbe(
        python=py_str,
        healthy=True,
        probe_mode=mode,
        python_version=payload.get("python_version"),
        torch_installed=bool(payload.get("torch_installed", False)),
        torch_version=payload.get("torch_version"),
        torch_cuda_version=payload.get("torch_cuda_version"),
        torch_hip_version=payload.get("torch_hip_version"),
        torch_directml_installed=bool(payload.get("torch_directml_installed", False)),
        mlx_installed=bool(payload.get("mlx_installed", False)),
        mlx_audio_installed=bool(payload.get("mlx_audio_installed", False)),
        coreml_installed=bool(payload.get("coreml_installed", False)),
        onnxruntime_installed=bool(payload.get("onnxruntime_installed", False)),
        onnx_providers=raw_onnx_providers,
        onnx_accelerator_providers=accel_onnx_providers,
        cuda_available=cuda_avail,
        runtime_cuda_verified=rt_cuda,
        runtime_rocm_verified=rt_rocm,
        runtime_directml_verified=rt_directml,
        runtime_metal_verified=rt_metal,
        runtime_mps_verified=rt_mps,
        runtime_mlx_verified=rt_mlx,
        runtime_coreml_verified=rt_coreml,
        runtime_onnx_verified=rt_onnx,
        gpu_name=payload.get("gpu_name"),
        gpu_count=gpu_count,
        gpu_vram_mb=gpu_vram_mb,
        required_packages=req_list,
        missing_packages=list(payload.get("missing_packages", [])),
        error=None,
    )


def probe_gpu_cycles_readiness(**kwargs: Any) -> Any:
    """Delegate lazily to ``gpu_cycles_readiness_probe.probe_gpu_cycles_readiness``."""
    from fractalpus.hardware.gpu_cycles_readiness_probe import (
        probe_gpu_cycles_readiness as _probe,
    )

    return _probe(**kwargs)


__all__ = [
    "ERROR_SCHEMA_VERSION",
    "GPU_BACKENDS",
    "ONNX_CPU_PROVIDERS",
    "ONNX_DIRECTML_PROVIDER",
    "SCHEMA_VERSION",
    "VALID_DEVICE_PREFERENCES",
    "AppleSiliconCapability",
    "CpuCapability",
    "CudaCapability",
    "DirectMLCapability",
    "HardwareDiscoveryReport",
    "InterpreterProbe",
    "OnnxCapability",
    "RocmCapability",
    "augment_macos_gui_path",
    "filter_onnx_accelerator_providers",
    "is_onnx_accelerator_provider",
    "probe_apple_silicon",
    "probe_cpu_info",
    "probe_cuda_driver",
    "probe_gpu_cycles_readiness",
    "probe_interpreter",
    "probe_rocm_driver",
]
