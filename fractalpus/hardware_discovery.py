"""Cross-OS multi-Python GPU preference & hardware capability discovery organ.

Pure-stdlib-first in the parent process (Python 3.10+). Permanently resolves:
- ``scar-c8e9776679bf``: Default discovery silently loses GPU preference and
  reports false CUDA status.
- ``scar-9e8f2b257eec``: Broken installations shadow working interpreters.

Honesty Ladder invariants:
1. ``driver_detected`` (e.g. ``nvidia-smi``) NEVER implies
   ``runtime_cuda_verified=True`` or ``cuda_available=True``.
2. A CPU-only ``sys.executable`` NEVER hides sibling GPU-capable interpreters
   when ``prefer_gpu=True``.
3. Broken/crashing/timed-out interpreters are recorded as ``healthy=False`` and
   NEVER shadow working sibling interpreters.
4. Explicit ``prefer_gpu`` and env overrides (``FRACTALPUS_ACCELERATOR_PYTHON``,
   ``FRACTALPUS_DEVICE_PREFERENCE``) are preserved across fallbacks.
5. AMD ROCm (``torch.version.hip``) is classified as ROCm, NEVER as NVIDIA CUDA.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "HardwareDiscoveryReportV1"
VALID_DEVICE_PREFERENCES = frozenset({"auto", "gpu", "cuda", "mps", "mlx", "rocm", "cpu"})
GPU_BACKENDS = ("cuda", "rocm", "mlx", "mps")

_MACOS_GUI_EXTRA_PATHS = ("/opt/homebrew/bin", "/usr/local/bin")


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
    runtime_mps_verified: bool = False
    runtime_mlx_verified: bool = False
    error: str | None = None


@dataclass
class RocmCapability:
    driver_detected: bool = False
    gpus: list[str] = field(default_factory=list)
    binary_path: str | None = None
    runtime_rocm_verified: bool = False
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
    mlx_installed: bool = False
    cuda_available: bool | None = False
    runtime_cuda_verified: bool = False
    runtime_rocm_verified: bool = False
    runtime_mps_verified: bool = False
    runtime_mlx_verified: bool = False
    gpu_name: str | None = None
    gpu_count: int = 0
    required_packages: list[str] = field(default_factory=list)
    missing_packages: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def any_gpu_verified(self) -> bool:
        return bool(
            self.runtime_cuda_verified
            or self.runtime_rocm_verified
            or self.runtime_mps_verified
            or self.runtime_mlx_verified
        )

    @property
    def verified_backends(self) -> list[str]:
        backends: list[str] = []
        if self.runtime_cuda_verified:
            backends.append("cuda")
        if self.runtime_rocm_verified:
            backends.append("rocm")
        if self.runtime_mlx_verified:
            backends.append("mlx")
        if self.runtime_mps_verified:
            backends.append("mps")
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
    runtime_mps_verified: bool = False
    runtime_mlx_verified: bool = False
    gpu_name: str | None = None
    any_runtime_cuda_verified: bool = False
    any_runtime_rocm_verified: bool = False
    any_runtime_mps_verified: bool = False
    any_runtime_mlx_verified: bool = False
    any_runtime_gpu_verified: bool = False
    gpu_interpreters: list[str] = field(default_factory=list)
    cuda: CudaCapability = field(default_factory=CudaCapability)
    apple_silicon: AppleSiliconCapability = field(default_factory=AppleSiliconCapability)
    rocm: RocmCapability = field(default_factory=RocmCapability)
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
                memory_mb = int(float(parts[1]))
            except ValueError:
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
        if "card series" in lower or "card model" in lower or "product name" in lower:
            if ":" in stripped:
                val = stripped.split(":", 1)[1].strip()
                if val and val not in gpus:
                    gpus.append(val)
    if not gpus and (proc.stdout or "").strip():
        # rocm-smi succeeded with output even if formatting varied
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
    except Exception:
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
    except Exception:
        pass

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
# Multi-Python Candidate Discovery
# ---------------------------------------------------------------------------


def _norm_key(path: Path, *, is_windows: bool) -> str:
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    return os.path.normcase(resolved) if is_windows else resolved


def _python_in_env_dir(env_dir: Path, *, is_windows: bool) -> list[Path]:
    if is_windows:
        return [
            env_dir / "python.exe",
            env_dir / "Scripts" / "python.exe",
        ]
    return [
        env_dir / "bin" / "python3",
        env_dir / "bin" / "python",
    ]


def _discover_windows_py_launcher(
    *,
    timeout_s: float = 3.0,
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    results: list[Path] = []
    env_map = os.environ if env is None else env
    if not shutil.which("py", path=env_map.get("PATH")):
        return results
    try:
        proc = _run_cmd(["py", "-0p"], timeout_s=timeout_s, env=env_map)
        if proc.returncode != 0:
            return results
        for line in (proc.stdout or "").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            # Format: "-V:3.12 *        C:\...\python.exe"
            parts = stripped.split()
            for idx, tok in enumerate(parts):
                if tok.lower().endswith("python.exe") or tok.lower().endswith("python"):
                    candidate = Path(" ".join(parts[idx:]))
                    if candidate.is_file():
                        results.append(candidate)
                    break
    except (OSError, subprocess.TimeoutExpired):
        pass
    return results


def discover_python_candidates(
    *,
    candidates: Sequence[Path | str] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    current_python: Path | str | None = None,
    is_windows: bool | None = None,
    is_darwin: bool | None = None,
) -> list[Path]:
    """Build a deduplicated ordered list of Python interpreter candidates.

    When ``candidates`` is explicitly provided, returns only those deduplicated
    paths (preserving order) without scanning host directories.
    """
    win = (sys.platform == "win32") if is_windows is None else bool(is_windows)
    darwin = (platform.system() == "Darwin") if is_darwin is None else bool(is_darwin)
    env_map = _augmented_env(env, is_darwin=darwin)
    home_dir = Path.home() if home is None else Path(home)

    ordered: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path | str | None, *, require_exists: bool = True) -> None:
        if not p:
            return
        path_obj = Path(p)
        if require_exists and not path_obj.is_file():
            return
        key = _norm_key(path_obj, is_windows=win)
        if key not in seen:
            seen.add(key)
            ordered.append(path_obj)

    if candidates is not None:
        for item in candidates:
            _add(item, require_exists=False)
        return ordered

    # 1. Explicit FRACTALPUS_ACCELERATOR_PYTHON env var
    accel_py = env_map.get("FRACTALPUS_ACCELERATOR_PYTHON", "").strip()
    if accel_py:
        _add(accel_py, require_exists=False)

    # 2. Active VIRTUAL_ENV and CONDA_PREFIX
    for var_name in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        val = env_map.get(var_name, "").strip()
        if val:
            for py in _python_in_env_dir(Path(val), is_windows=win):
                _add(py)

    # 3. Current sys.executable
    cur_py = sys.executable if current_python is None else str(current_python)
    if cur_py:
        _add(cur_py)

    # 4. PATH interpreters (with macOS GUI PATH augmentation)
    path_str = env_map.get("PATH", "")
    exe_names = ("python.exe", "python3.exe") if win else ("python3", "python")
    for directory in path_str.split(os.pathsep):
        if not directory:
            continue
        dir_path = Path(directory)
        for exe_name in exe_names:
            _add(dir_path / exe_name)

    # 5. Conda / Miniconda / Anaconda / Miniforge / Mambaforge roots & envs/*
    conda_roots: list[Path] = [
        home_dir / "miniconda3",
        home_dir / "anaconda3",
        home_dir / "miniforge3",
        home_dir / "mambaforge",
        home_dir / ".conda",
    ]
    if win:
        for base_var in ("LOCALAPPDATA", "ProgramData", "PROGRAMDATA"):
            base_val = env_map.get(base_var, "").strip()
            if base_val:
                base_p = Path(base_val)
                for name in ("miniconda3", "anaconda3", "miniforge3", "mambaforge"):
                    conda_roots.append(base_p / name)
    else:
        conda_roots.extend(
            [
                Path("/opt/conda"),
                Path("/opt/miniconda3"),
                Path("/opt/homebrew/Caskroom/miniconda/base"),
                Path("/opt/homebrew/Caskroom/miniforge/base"),
            ]
        )

    for root in conda_roots:
        if not root.is_dir():
            continue
        for py in _python_in_env_dir(root, is_windows=win):
            _add(py)
        envs_dir = root / "envs"
        if envs_dir.is_dir():
            try:
                for env_sub in sorted(envs_dir.iterdir()):
                    if env_sub.is_dir():
                        for py in _python_in_env_dir(env_sub, is_windows=win):
                            _add(py)
            except OSError:
                pass

    # 6. uv managed Pythons
    uv_dirs: list[Path] = []
    uv_env = env_map.get("UV_PYTHON_INSTALL_DIR", "").strip()
    if uv_env:
        uv_dirs.append(Path(uv_env))
    uv_dirs.append(home_dir / ".local" / "share" / "uv" / "python")
    if win:
        appdata = env_map.get("APPDATA", "").strip()
        if appdata:
            uv_dirs.append(Path(appdata) / "uv" / "python")
    for uv_root in uv_dirs:
        if not uv_root.is_dir():
            continue
        try:
            for sub in sorted(uv_root.iterdir()):
                if sub.is_dir():
                    for py in _python_in_env_dir(sub, is_windows=win):
                        _add(py)
        except OSError:
            pass

    # 7. pyenv / pyenv-win
    pyenv_roots: list[Path] = []
    pyenv_env = env_map.get("PYENV_ROOT", "").strip()
    if pyenv_env:
        pyenv_roots.append(Path(pyenv_env))
    pyenv_roots.append(home_dir / ".pyenv")
    pyenv_roots.append(home_dir / ".pyenv" / "pyenv-win")
    for pyenv_root in pyenv_roots:
        versions_dir = pyenv_root / "versions"
        if not versions_dir.is_dir():
            continue
        try:
            for ver_sub in sorted(versions_dir.iterdir()):
                if ver_sub.is_dir():
                    for py in _python_in_env_dir(ver_sub, is_windows=win):
                        _add(py)
        except OSError:
            pass

    # 8. System interpreters
    if win:
        for py in _discover_windows_py_launcher(env=env_map):
            _add(py)
    else:
        for sys_py in (
            Path("/opt/homebrew/bin/python3"),
            Path("/usr/local/bin/python3"),
            Path("/usr/bin/python3"),
        ):
            _add(sys_py)

    return ordered


# ---------------------------------------------------------------------------
# Subprocess Interpreter Probe
# ---------------------------------------------------------------------------

_PROBE_SCRIPT = r"""
import importlib.util
import json
import sys

deep = sys.argv[1] == "1"
req_pkgs = json.loads(sys.argv[2])

result = {
    "python_version": ".".join(str(x) for x in sys.version_info[:3]),
    "torch_installed": False,
    "torch_version": None,
    "torch_cuda_version": None,
    "torch_hip_version": None,
    "mlx_installed": False,
    "cuda_available": None if not deep else False,
    "runtime_cuda_verified": False,
    "runtime_rocm_verified": False,
    "runtime_mps_verified": False,
    "runtime_mlx_verified": False,
    "gpu_name": None,
    "gpu_count": 0,
    "missing_packages": [],
}

for pkg in req_pkgs:
    if importlib.util.find_spec(pkg) is None:
        result["missing_packages"].append(pkg)

if not deep:
    result["torch_installed"] = importlib.util.find_spec("torch") is not None
    result["mlx_installed"] = importlib.util.find_spec("mlx") is not None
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
            except Exception:
                pass

        try:
            backends = getattr(torch, "backends", None)
            mps = getattr(backends, "mps", None)
            if mps is not None and bool(mps.is_available()):
                result["runtime_mps_verified"] = True
        except Exception:
            pass
    except Exception:
        pass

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
            raise ValueError("Probe JSON is not an object")
    except (json.JSONDecodeError, ValueError) as exc:
        return InterpreterProbe(
            python=py_str,
            healthy=False,
            probe_mode=mode,
            cuda_available=None if not deep_import else False,
            required_packages=req_list,
            missing_packages=list(req_list),
            error=f"Invalid probe JSON: {exc}",
        )

    rt_cuda = bool(payload.get("runtime_cuda_verified", False)) if deep_import else False
    rt_rocm = bool(payload.get("runtime_rocm_verified", False)) if deep_import else False
    rt_mps = bool(payload.get("runtime_mps_verified", False)) if deep_import else False
    rt_mlx = bool(payload.get("runtime_mlx_verified", False)) if deep_import else False
    cuda_avail: bool | None = rt_cuda if deep_import else None

    return InterpreterProbe(
        python=py_str,
        healthy=True,
        probe_mode=mode,
        python_version=payload.get("python_version"),
        torch_installed=bool(payload.get("torch_installed", False)),
        torch_version=payload.get("torch_version"),
        torch_cuda_version=payload.get("torch_cuda_version"),
        torch_hip_version=payload.get("torch_hip_version"),
        mlx_installed=bool(payload.get("mlx_installed", False)),
        cuda_available=cuda_avail,
        runtime_cuda_verified=rt_cuda,
        runtime_rocm_verified=rt_rocm,
        runtime_mps_verified=rt_mps,
        runtime_mlx_verified=rt_mlx,
        gpu_name=payload.get("gpu_name"),
        gpu_count=int(payload.get("gpu_count", 0) or 0),
        required_packages=req_list,
        missing_packages=list(payload.get("missing_packages", [])),
        error=None,
    )


# ---------------------------------------------------------------------------
# Main Orchestrator
# ---------------------------------------------------------------------------


def _backend_verified(probe: InterpreterProbe, backend: str) -> bool:
    if backend == "cuda":
        return probe.runtime_cuda_verified
    if backend == "rocm":
        return probe.runtime_rocm_verified
    if backend == "mps":
        return probe.runtime_mps_verified
    if backend == "mlx":
        return probe.runtime_mlx_verified
    return False


def _pick_best_gpu(
    eligible: list[InterpreterProbe],
    backend_order: Sequence[str],
    current_key: str,
    is_windows: bool,
) -> tuple[InterpreterProbe | None, str | None]:
    for backend in backend_order:
        matches = [p for p in eligible if _backend_verified(p, backend)]
        if matches:
            for m in matches:
                if _norm_key(Path(m.python), is_windows=is_windows) == current_key:
                    return m, backend
            return matches[0], backend
    return None, None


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
    """Run cross-OS hardware & multi-Python accelerator discovery."""
    env_map = dict(os.environ if env is None else env)
    is_windows = sys.platform == "win32"
    cur_py = str(sys.executable if current_python is None else current_python)
    cur_key = _norm_key(Path(cur_py), is_windows=is_windows) if cur_py else ""

    warnings_list: list[str] = []
    diagnostics_list: list[str] = []
    override_source: str | None = None

    # Resolve device preference without ever silently losing prefer_gpu=True
    raw_pref = device_preference
    if raw_pref is None:
        raw_pref = env_map.get("FRACTALPUS_DEVICE_PREFERENCE", "").strip() or "auto"
    norm_pref = raw_pref.strip().lower()
    if norm_pref not in VALID_DEVICE_PREFERENCES:
        msg = (
            f"Invalid device preference '{raw_pref}'; falling back to 'auto' "
            f"(preserving prefer_gpu={prefer_gpu})."
        )
        warnings_list.append(msg)
        diagnostics_list.append(msg)
        norm_pref = "auto"

    # Hardware / Driver probes
    cuda_cap = probe_cuda_driver(timeout_s=min(timeout_s, 5.0), env=env_map)
    apple_cap = probe_apple_silicon(timeout_s=min(timeout_s, 5.0), env=env_map)
    rocm_cap = probe_rocm_driver(timeout_s=min(timeout_s, 5.0), env=env_map)
    cpu_cap = probe_cpu_info()

    # Candidate discovery
    cand_paths = discover_python_candidates(
        candidates=candidates,
        env=env_map,
        current_python=cur_py,
    )

    # Probe all candidates concurrently (preserving deterministic order)
    def _probe_one(path: Path) -> InterpreterProbe:
        return probe_interpreter(
            path,
            required_packages=required_packages,
            deep_import=deep_import,
            timeout_s=timeout_s,
            env=env_map,
        )

    if len(cand_paths) > 1:
        max_workers = min(len(cand_paths), max(4, os.cpu_count() or 4))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            probes = list(pool.map(_probe_one, cand_paths))
    else:
        probes = [_probe_one(p) for p in cand_paths]

    # Check & merge FRACTALPUS_ACCELERATOR_PYTHON BEFORE computing global multi-Python truth
    accel_env = env_map.get("FRACTALPUS_ACCELERATOR_PYTHON", "").strip()
    override_probe: InterpreterProbe | None = None
    if accel_env:
        accel_key = _norm_key(Path(accel_env), is_windows=is_windows)
        matched = next(
            (p for p in probes if _norm_key(Path(p.python), is_windows=is_windows) == accel_key),
            None,
        )
        if matched is None:
            matched = probe_interpreter(
                accel_env,
                required_packages=required_packages,
                deep_import=deep_import,
                timeout_s=timeout_s,
                env=env_map,
            )
            probes.insert(0, matched)
        if matched.healthy and not matched.missing_packages:
            override_probe = matched
            override_source = "FRACTALPUS_ACCELERATOR_PYTHON"
        else:
            msg = (
                f"FRACTALPUS_ACCELERATOR_PYTHON='{accel_env}' is unhealthy or missing "
                f"required packages ({matched.error or matched.missing_packages}); "
                f"falling back to multi-Python discovery with prefer_gpu={prefer_gpu}."
            )
            warnings_list.append(msg)
            diagnostics_list.append(msg)

    # Global multi-Python truth (includes FRACTALPUS_ACCELERATOR_PYTHON if probed)
    any_cuda = any(p.healthy and p.runtime_cuda_verified for p in probes)
    any_rocm = any(p.healthy and p.runtime_rocm_verified for p in probes)
    any_mps = any(p.healthy and p.runtime_mps_verified for p in probes)
    any_mlx = any(p.healthy and p.runtime_mlx_verified for p in probes)
    any_gpu = any_cuda or any_rocm or any_mps or any_mlx
    gpu_interpreters = [p.python for p in probes if p.healthy and p.any_gpu_verified]

    apple_cap.runtime_mps_verified = any_mps
    apple_cap.runtime_mlx_verified = any_mlx
    rocm_cap.runtime_rocm_verified = any_rocm

    # Eligible interpreters (healthy and have all required packages)
    eligible = [p for p in probes if p.healthy and not p.missing_packages]

    # Select interpreter & device
    selected: InterpreterProbe | None = None
    selected_device = "cpu"
    backend_order = ("mlx", "mps", "cuda", "rocm") if apple_cap.hardware_supported else GPU_BACKENDS

    def _pick_cpu_fallback() -> InterpreterProbe | None:
        for p in eligible:
            if _norm_key(Path(p.python), is_windows=is_windows) == cur_key:
                return p
        return eligible[0] if eligible else None

    if override_probe is not None:
        selected = override_probe
        if not prefer_gpu or norm_pref == "cpu" or not deep_import:
            selected_device = "cpu"
        elif norm_pref in GPU_BACKENDS and _backend_verified(selected, norm_pref):
            selected_device = norm_pref
        else:
            for b in backend_order:
                if _backend_verified(selected, b):
                    selected_device = b
                    break
            else:
                selected_device = "cpu"
    elif not deep_import:
        selected = _pick_cpu_fallback()
        selected_device = "cpu"
        diagnostics_list.append(
            "Fast spec-only probe mode (--fast) does not import PyTorch/MLX; "
            "runtime GPU status is unverified."
        )
    elif not prefer_gpu or norm_pref == "cpu":
        selected = _pick_cpu_fallback()
        selected_device = "cpu"
    elif norm_pref in GPU_BACKENDS:
        chosen, chosen_backend = _pick_best_gpu(eligible, (norm_pref,), cur_key, is_windows)
        if chosen is not None and chosen_backend is not None:
            selected = chosen
            selected_device = chosen_backend
        else:
            # Requested specific GPU backend unavailable; fall back to another verified GPU before CPU
            alt_order = [b for b in backend_order if b != norm_pref]
            alt_chosen, alt_backend = _pick_best_gpu(eligible, alt_order, cur_key, is_windows)
            if alt_chosen is not None and alt_backend is not None:
                msg = (
                    f"Requested GPU backend '{norm_pref}' is unavailable; "
                    f"falling back to verified '{alt_backend}' interpreter '{alt_chosen.python}'."
                )
                warnings_list.append(msg)
                diagnostics_list.append(msg)
                selected = alt_chosen
                selected_device = alt_backend
            else:
                msg = (
                    f"Requested GPU backend '{norm_pref}' is unavailable and no other "
                    "verified GPU interpreter was found; falling back to 'cpu'."
                )
                warnings_list.append(msg)
                diagnostics_list.append(msg)
                selected = _pick_cpu_fallback()
                selected_device = "cpu"
    else:
        # "auto" or "gpu" with prefer_gpu=True
        chosen, chosen_backend = _pick_best_gpu(eligible, backend_order, cur_key, is_windows)
        if chosen is not None and chosen_backend is not None:
            selected = chosen
            selected_device = chosen_backend
        else:
            selected = _pick_cpu_fallback()
            selected_device = "cpu"

    # Honesty Ladder diagnostic: NVIDIA driver detected but no verified CUDA runtime
    if deep_import and cuda_cap.driver_detected and not any_cuda:
        msg = (
            "NVIDIA GPU driver detected via nvidia-smi, but none of the probed Python "
            "runtimes have verified CUDA-enabled PyTorch (CPU-only wheels or PyTorch not "
            "installed). Reporting runtime_cuda_verified=False and cuda_available=False."
        )
        warnings_list.append(msg)
        diagnostics_list.append(msg)

    # Honesty Ladder diagnostic: AMD ROCm driver detected but no verified ROCm runtime
    if deep_import and rocm_cap.driver_detected and not any_rocm:
        msg = (
            "AMD ROCm driver detected via rocm-smi, but none of the probed Python "
            "runtimes have verified ROCm-enabled PyTorch (CPU-only wheels or PyTorch not "
            "installed). Reporting runtime_rocm_verified=False."
        )
        warnings_list.append(msg)
        diagnostics_list.append(msg)

    sel_cuda_avail: bool | None = (
        None if not deep_import else bool(selected.runtime_cuda_verified if selected else False)
    )
    sel_rt_cuda = bool(selected.runtime_cuda_verified) if (selected and deep_import) else False
    sel_rt_rocm = bool(selected.runtime_rocm_verified) if (selected and deep_import) else False
    sel_rt_mps = bool(selected.runtime_mps_verified) if (selected and deep_import) else False
    sel_rt_mlx = bool(selected.runtime_mlx_verified) if (selected and deep_import) else False
    sel_gpu_name = selected.gpu_name if selected else None

    return HardwareDiscoveryReport(
        schema_version=SCHEMA_VERSION,
        probe_mode="deep_import" if deep_import else "fast_spec",
        prefer_gpu=prefer_gpu,
        device_preference=norm_pref,
        override_source=override_source,
        current_python=cur_py,
        selected_python=selected.python if selected else None,
        selected_device=selected_device,
        cuda_driver_detected=cuda_cap.driver_detected,
        cuda_available=sel_cuda_avail,
        runtime_cuda_verified=sel_rt_cuda,
        runtime_rocm_verified=sel_rt_rocm,
        runtime_mps_verified=sel_rt_mps,
        runtime_mlx_verified=sel_rt_mlx,
        gpu_name=sel_gpu_name,
        any_runtime_cuda_verified=any_cuda,
        any_runtime_rocm_verified=any_rocm,
        any_runtime_mps_verified=any_mps,
        any_runtime_mlx_verified=any_mlx,
        any_runtime_gpu_verified=any_gpu,
        gpu_interpreters=gpu_interpreters,
        cuda=cuda_cap,
        apple_silicon=apple_cap,
        rocm=rocm_cap,
        cpu=cpu_cap,
        interpreters=probes,
        warnings=warnings_list,
        diagnostics=diagnostics_list,
    )


def format_human(report: HardwareDiscoveryReport) -> str:
    """Render a concise human-readable hardware discovery summary."""
    lines = [
        f"Hardware Discovery ({report.schema_version}, mode={report.probe_mode})",
        f"  Selected Device : {report.selected_device}",
        f"  Selected Python : {report.selected_python or 'none'}",
        f"  Prefer GPU      : {report.prefer_gpu} (preference={report.device_preference})",
        f"  CUDA Driver     : {report.cuda_driver_detected} (driver={report.cuda.driver_version or 'n/a'})",
        f"  CUDA Verified   : {report.runtime_cuda_verified} (any={report.any_runtime_cuda_verified})",
        f"  ROCm Verified   : {report.runtime_rocm_verified} (driver={report.rocm.driver_detected}, any={report.any_runtime_rocm_verified})",
        f"  Apple Silicon   : {report.apple_silicon.hardware_supported} (mps={report.any_runtime_mps_verified}, mlx={report.any_runtime_mlx_verified})",
        f"  CPU             : {report.cpu.os} {report.cpu.architecture} ({report.cpu.logical_cores} cores, RAM={report.cpu.total_ram_mb or 'n/a'} MB)",
    ]
    if report.gpu_name:
        lines.append(f"  GPU Name        : {report.gpu_name}")
    if report.override_source:
        lines.append(f"  Override Source : {report.override_source}")
    if report.interpreters:
        lines.append(f"  Interpreters ({len(report.interpreters)} probed):")
        for p in report.interpreters:
            status = "OK" if p.healthy else f"BROKEN ({p.error})"
            backends = ",".join(p.verified_backends) if p.verified_backends else "cpu"
            lines.append(f"    - {p.python} [{status}] backends={backends}")
    if report.warnings:
        lines.append("  Warnings:")
        for w in report.warnings:
            lines.append(f"    ! {w}")
    return "\n".join(lines)


__all__ = [
    "AppleSiliconCapability",
    "CpuCapability",
    "CudaCapability",
    "HardwareDiscoveryReport",
    "InterpreterProbe",
    "RocmCapability",
    "SCHEMA_VERSION",
    "VALID_DEVICE_PREFERENCES",
    "augment_macos_gui_path",
    "discover_hardware",
    "discover_python_candidates",
    "format_human",
    "probe_apple_silicon",
    "probe_cpu_info",
    "probe_cuda_driver",
    "probe_interpreter",
    "probe_rocm_driver",
]
