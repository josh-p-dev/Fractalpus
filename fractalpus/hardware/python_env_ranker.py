"""Multi-Python candidate discovery, ranking, and hardware report orchestration."""

from __future__ import annotations

import concurrent.futures
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Mapping, Sequence

from fractalpus.hardware.accelerator_probe import (
    GPU_BACKENDS,
    SCHEMA_VERSION,
    VALID_DEVICE_PREFERENCES,
    AppleSiliconCapability,
    CpuCapability,
    CudaCapability,
    HardwareDiscoveryReport,
    InterpreterProbe,
    OnnxCapability,
    RocmCapability,
    _augmented_env,
    _run_cmd,
    filter_onnx_accelerator_providers,
    probe_apple_silicon,
    probe_cpu_info,
    probe_cuda_driver,
    probe_interpreter,
    probe_rocm_driver,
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
# Ranking & Main Orchestrator
# ---------------------------------------------------------------------------


def _effective_onnx_verified(probe: InterpreterProbe) -> bool:
    """Enforce non-CPU ONNX provider invariant even on synthetic InterpreterProbe objects."""
    if not probe.runtime_onnx_verified and not probe.onnx_accelerator_providers:
        return False
    if probe.onnx_accelerator_providers:
        return bool(filter_onnx_accelerator_providers(probe.onnx_accelerator_providers))
    if probe.onnx_providers:
        return bool(filter_onnx_accelerator_providers(probe.onnx_providers))
    return bool(probe.runtime_onnx_verified)


def _backend_verified(probe: InterpreterProbe, backend: str) -> bool:
    if backend == "cuda":
        return bool(probe.runtime_cuda_verified)
    if backend == "rocm":
        return bool(probe.runtime_rocm_verified)
    if backend == "mps":
        return bool(probe.runtime_mps_verified)
    if backend == "mlx":
        return bool(probe.runtime_mlx_verified)
    if backend == "coreml":
        return bool(probe.runtime_coreml_verified)
    if backend == "onnx":
        return _effective_onnx_verified(probe)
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
    _probe_cuda_driver: Callable[..., CudaCapability] | None = None,
    _probe_apple_silicon: Callable[..., AppleSiliconCapability] | None = None,
    _probe_rocm_driver: Callable[..., RocmCapability] | None = None,
    _probe_cpu_info: Callable[..., CpuCapability] | None = None,
    _probe_interpreter: Callable[..., InterpreterProbe] | None = None,
) -> HardwareDiscoveryReport:
    """Run cross-OS hardware & multi-Python accelerator discovery."""
    cuda_driver_fn = probe_cuda_driver if _probe_cuda_driver is None else _probe_cuda_driver
    apple_fn = probe_apple_silicon if _probe_apple_silicon is None else _probe_apple_silicon
    rocm_driver_fn = probe_rocm_driver if _probe_rocm_driver is None else _probe_rocm_driver
    cpu_fn = probe_cpu_info if _probe_cpu_info is None else _probe_cpu_info
    interp_fn = probe_interpreter if _probe_interpreter is None else _probe_interpreter

    env_map = dict(os.environ if env is None else env)
    is_windows = sys.platform == "win32"
    cur_py = str(sys.executable if current_python is None else current_python)
    cur_key = _norm_key(Path(cur_py), is_windows=is_windows) if cur_py else ""

    warnings_list: list[str] = []
    diagnostics_list: list[str] = []
    override_source: str | None = None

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
    cuda_cap = cuda_driver_fn(timeout_s=min(timeout_s, 5.0), env=env_map)
    apple_cap = apple_fn(timeout_s=min(timeout_s, 5.0), env=env_map)
    rocm_cap = rocm_driver_fn(timeout_s=min(timeout_s, 5.0), env=env_map)
    cpu_cap = cpu_fn()

    # Candidate discovery
    cand_paths = discover_python_candidates(
        candidates=candidates,
        env=env_map,
        current_python=cur_py,
    )

    # Probe all candidates concurrently (preserving deterministic order)
    def _probe_one(path: Path) -> InterpreterProbe:
        return interp_fn(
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
            matched = interp_fn(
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

    # Normalize ONNX accelerator invariant across all probes
    for p in probes:
        if p.onnx_providers:
            p.onnx_accelerator_providers = filter_onnx_accelerator_providers(p.onnx_providers)
            p.runtime_onnx_verified = bool(p.onnx_accelerator_providers) if deep_import else False
        elif not deep_import:
            p.runtime_onnx_verified = False

    # Global multi-Python truth
    any_cuda = any(p.healthy and p.runtime_cuda_verified for p in probes)
    any_rocm = any(p.healthy and p.runtime_rocm_verified for p in probes)
    any_mps = any(p.healthy and p.runtime_mps_verified for p in probes)
    any_mlx = any(p.healthy and p.runtime_mlx_verified for p in probes)
    any_coreml = any(p.healthy and p.runtime_coreml_verified for p in probes)
    any_onnx = any(p.healthy and _effective_onnx_verified(p) for p in probes)
    any_gpu = any_cuda or any_rocm or any_mps or any_mlx or any_coreml or any_onnx
    gpu_interpreters = [p.python for p in probes if p.healthy and p.any_gpu_verified]

    apple_cap.runtime_mps_verified = any_mps
    apple_cap.runtime_mlx_verified = any_mlx
    apple_cap.runtime_coreml_verified = any_coreml
    rocm_cap.runtime_rocm_verified = any_rocm

    all_onnx_providers: list[str] = []
    all_onnx_accel: list[str] = []
    for p in probes:
        for prov in p.onnx_providers:
            if prov not in all_onnx_providers:
                all_onnx_providers.append(prov)
        for prov in p.onnx_accelerator_providers:
            if prov not in all_onnx_accel:
                all_onnx_accel.append(prov)
    onnx_cap = OnnxCapability(
        onnxruntime_installed=any(p.onnxruntime_installed for p in probes),
        providers=all_onnx_providers,
        accelerator_providers=all_onnx_accel,
        runtime_onnx_verified=any_onnx,
    )

    # Eligible interpreters (healthy and have all required packages)
    eligible = [p for p in probes if p.healthy and not p.missing_packages]

    # Select interpreter & device
    selected: InterpreterProbe | None = None
    selected_device = "cpu"
    backend_order = (
        ("mlx", "mps", "coreml", "onnx", "cuda", "rocm")
        if apple_cap.hardware_supported
        else GPU_BACKENDS
    )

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
            "Fast spec-only probe mode (--fast) does not import PyTorch/MLX/ONNX; "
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

    # Honesty Ladder diagnostic: onnxruntime installed with CPUExecutionProvider only
    if deep_import and onnx_cap.onnxruntime_installed and not any_onnx:
        msg = (
            "ONNX Runtime is installed, but only CPUExecutionProvider is available; "
            "not counting ONNX as a hardware accelerator (reporting runtime_onnx_verified=False)."
        )
        diagnostics_list.append(msg)

    sel_cuda_avail: bool | None = (
        None if not deep_import else bool(selected.runtime_cuda_verified if selected else False)
    )
    sel_rt_cuda = bool(selected.runtime_cuda_verified) if (selected and deep_import) else False
    sel_rt_rocm = bool(selected.runtime_rocm_verified) if (selected and deep_import) else False
    sel_rt_mps = bool(selected.runtime_mps_verified) if (selected and deep_import) else False
    sel_rt_mlx = bool(selected.runtime_mlx_verified) if (selected and deep_import) else False
    sel_rt_coreml = bool(selected.runtime_coreml_verified) if (selected and deep_import) else False
    sel_rt_onnx = bool(_effective_onnx_verified(selected)) if (selected and deep_import) else False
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
        runtime_coreml_verified=sel_rt_coreml,
        runtime_onnx_verified=sel_rt_onnx,
        gpu_name=sel_gpu_name,
        any_runtime_cuda_verified=any_cuda,
        any_runtime_rocm_verified=any_rocm,
        any_runtime_mps_verified=any_mps,
        any_runtime_mlx_verified=any_mlx,
        any_runtime_coreml_verified=any_coreml,
        any_runtime_onnx_verified=any_onnx,
        any_runtime_gpu_verified=any_gpu,
        gpu_interpreters=gpu_interpreters,
        cuda=cuda_cap,
        apple_silicon=apple_cap,
        rocm=rocm_cap,
        onnx=onnx_cap,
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
        f"  Apple Silicon   : {report.apple_silicon.hardware_supported} (mps={report.any_runtime_mps_verified}, mlx={report.any_runtime_mlx_verified}, coreml={report.any_runtime_coreml_verified})",
        f"  ONNX Accel      : {report.runtime_onnx_verified} (providers={','.join(report.onnx.accelerator_providers) or 'none'})",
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
    "discover_hardware",
    "discover_python_candidates",
    "format_human",
]
