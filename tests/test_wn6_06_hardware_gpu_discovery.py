"""Behavioral tests for WN6-06: Cross-OS Multi-Python GPU Preference & Hardware Discovery."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import hardware_discovery as hd
from fractalpus.commands import get_command_spec
from fractalpus.commands.hardware_probe_cmd import main as cli_main


def _make_probe(
    python: str,
    *,
    healthy: bool = True,
    probe_mode: str = "deep_import",
    cuda: bool = False,
    rocm: bool = False,
    mps: bool = False,
    mlx: bool = False,
    gpu_name: str | None = None,
    missing_packages: list[str] | None = None,
    error: str | None = None,
) -> hd.InterpreterProbe:
    return hd.InterpreterProbe(
        python=python,
        healthy=healthy,
        probe_mode=probe_mode,
        python_version="3.12.0" if healthy else None,
        torch_installed=healthy,
        cuda_available=None if probe_mode == "fast_spec" else cuda,
        runtime_cuda_verified=cuda,
        runtime_rocm_verified=rocm,
        runtime_mps_verified=mps,
        runtime_mlx_verified=mlx,
        gpu_name=gpu_name,
        gpu_count=1 if (cuda or rocm) else 0,
        missing_packages=list(missing_packages or []),
        error=error,
    )


def _patch_driver_probes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cuda_cap: hd.CudaCapability | None = None,
    apple_cap: hd.AppleSiliconCapability | None = None,
    rocm_cap: hd.RocmCapability | None = None,
) -> None:
    monkeypatch.setattr(hd, "probe_cuda_driver", lambda **kw: cuda_cap or hd.CudaCapability())
    monkeypatch.setattr(
        hd, "probe_apple_silicon", lambda **kw: apple_cap or hd.AppleSiliconCapability()
    )
    monkeypatch.setattr(hd, "probe_rocm_driver", lambda **kw: rocm_cap or hd.RocmCapability())


# 1. Sibling GPU Python beats CPU-only sys.executable (scar-c8e9776679bf)
def test_sibling_gpu_python_beats_cpu_only_current_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_driver_probes(
        monkeypatch,
        cuda_cap=hd.CudaCapability(
            driver_detected=True,
            driver_version="560.94",
            gpus=[{"name": "NVIDIA GeForce RTX 4090", "memory_mb": 24564}],
        ),
    )
    probes_by_path = {
        "/py/cpu/python": _make_probe("/py/cpu/python", cuda=False),
        "/py/gpu/python": _make_probe(
            "/py/gpu/python", cuda=True, gpu_name="NVIDIA GeForce RTX 4090"
        ),
    }
    monkeypatch.setattr(
        hd,
        "probe_interpreter",
        lambda p, **kw: probes_by_path[Path(p).as_posix()],
    )

    report = hd.discover_hardware(
        prefer_gpu=True,
        candidates=["/py/cpu/python", "/py/gpu/python"],
        current_python="/py/cpu/python",
        env={},
    )

    assert report.selected_python == "/py/gpu/python"
    assert report.selected_device == "cuda"
    assert report.runtime_cuda_verified is True
    assert report.cuda_available is True
    assert report.any_runtime_cuda_verified is True
    assert report.any_runtime_gpu_verified is True
    assert report.gpu_name == "NVIDIA GeForce RTX 4090"
    assert report.gpu_interpreters == ["/py/gpu/python"]


# 2. Honesty Ladder: nvidia-smi detected + CPU-only PyTorch => NEVER false cuda_available=True
def test_honesty_ladder_nvidia_driver_without_cuda_pytorch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_driver_probes(
        monkeypatch,
        cuda_cap=hd.CudaCapability(
            driver_detected=True,
            driver_version="555.42",
            gpus=[{"name": "NVIDIA RTX 3080", "memory_mb": 10240}],
        ),
    )
    monkeypatch.setattr(
        hd,
        "probe_interpreter",
        lambda p, **kw: _make_probe(str(p), cuda=False),
    )

    report = hd.discover_hardware(
        prefer_gpu=True,
        candidates=["/py/cpu-only/python"],
        current_python="/py/cpu-only/python",
        env={},
    )

    assert report.cuda_driver_detected is True
    assert report.cuda.driver_detected is True
    assert report.runtime_cuda_verified is False
    assert report.cuda_available is False
    assert report.any_runtime_cuda_verified is False
    assert report.selected_device == "cpu"
    assert any("nvidia-smi" in d.lower() for d in report.diagnostics)


# 3. Broken / crashing / timed-out interpreter never shadows working sibling GPU interpreter (scar-9e8f2b257eec)
def test_broken_interpreters_never_shadow_working_gpu_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_driver_probes(
        monkeypatch,
        cuda_cap=hd.CudaCapability(driver_detected=True),
    )
    probes_by_path = {
        "/py/missing/python": _make_probe(
            "/py/missing/python", healthy=False, error="Interpreter not found"
        ),
        "/py/crash/python": _make_probe(
            "/py/crash/python", healthy=False, error="Probe exited with code 1"
        ),
        "/py/timeout/python": _make_probe(
            "/py/timeout/python", healthy=False, error="Probe timed out after 10.0s"
        ),
        "/py/working-gpu/python": _make_probe(
            "/py/working-gpu/python", cuda=True, gpu_name="NVIDIA A100"
        ),
    }
    monkeypatch.setattr(hd, "probe_interpreter", lambda p, **kw: probes_by_path[Path(p).as_posix()])

    report = hd.discover_hardware(
        candidates=[
            "/py/missing/python",
            "/py/crash/python",
            "/py/timeout/python",
            "/py/working-gpu/python",
        ],
        current_python="/py/crash/python",
        env={},
    )

    assert report.selected_python == "/py/working-gpu/python"
    assert report.selected_device == "cuda"
    assert report.runtime_cuda_verified is True
    broken = [p for p in report.interpreters if not p.healthy]
    assert len(broken) == 3


# 4. prefer_gpu & env overrides (FRACTALPUS_ACCELERATOR_PYTHON & FRACTALPUS_DEVICE_PREFERENCE)
def test_env_overrides_and_fallbacks_preserve_gpu_preference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_driver_probes(
        monkeypatch,
        cuda_cap=hd.CudaCapability(driver_detected=True),
    )
    probes_by_path = {
        "/py/broken/python": _make_probe("/py/broken/python", healthy=False, error="missing"),
        "/py/cpu/python": _make_probe("/py/cpu/python", cuda=False),
        "/py/gpu/python": _make_probe("/py/gpu/python", cuda=True, gpu_name="RTX 4080"),
    }
    monkeypatch.setattr(hd, "probe_interpreter", lambda p, **kw: probes_by_path[Path(p).as_posix()])

    # Broken FRACTALPUS_ACCELERATOR_PYTHON falls back without losing prefer_gpu=True
    rep_broken_env = hd.discover_hardware(
        candidates=["/py/cpu/python", "/py/gpu/python"],
        current_python="/py/cpu/python",
        env={"FRACTALPUS_ACCELERATOR_PYTHON": "/py/broken/python"},
    )
    assert rep_broken_env.selected_python == "/py/gpu/python"
    assert rep_broken_env.selected_device == "cuda"
    assert rep_broken_env.override_source is None
    assert any("FRACTALPUS_ACCELERATOR_PYTHON" in w for w in rep_broken_env.warnings)

    # Valid FRACTALPUS_ACCELERATOR_PYTHON pointing to CPU-only does NOT fabricate cuda_available=True
    rep_cpu_override = hd.discover_hardware(
        candidates=["/py/cpu/python", "/py/gpu/python"],
        current_python="/py/cpu/python",
        env={"FRACTALPUS_ACCELERATOR_PYTHON": "/py/cpu/python"},
    )
    assert rep_cpu_override.selected_python == "/py/cpu/python"
    assert rep_cpu_override.override_source == "FRACTALPUS_ACCELERATOR_PYTHON"
    assert rep_cpu_override.selected_device == "cpu"
    assert rep_cpu_override.cuda_available is False
    assert rep_cpu_override.any_runtime_cuda_verified is True

    # Invalid FRACTALPUS_DEVICE_PREFERENCE warns and falls back to auto, preserving prefer_gpu=True
    rep_invalid_pref = hd.discover_hardware(
        candidates=["/py/cpu/python", "/py/gpu/python"],
        current_python="/py/cpu/python",
        env={"FRACTALPUS_DEVICE_PREFERENCE": "quantum-tpu"},
    )
    assert rep_invalid_pref.device_preference == "auto"
    assert rep_invalid_pref.selected_python == "/py/gpu/python"
    assert rep_invalid_pref.selected_device == "cuda"
    assert any("quantum-tpu" in w for w in rep_invalid_pref.warnings)

    # Explicit cpu preference selects cpu while still reporting any_runtime_gpu_verified=True
    rep_cpu_pref = hd.discover_hardware(
        candidates=["/py/cpu/python", "/py/gpu/python"],
        current_python="/py/cpu/python",
        env={"FRACTALPUS_DEVICE_PREFERENCE": "cpu"},
    )
    assert rep_cpu_pref.selected_device == "cpu"
    assert rep_cpu_pref.any_runtime_gpu_verified is True

    # Valid FRACTALPUS_ACCELERATOR_PYTHON outside candidates updates global any_runtime_* truth
    rep_outside_gpu = hd.discover_hardware(
        candidates=["/py/cpu/python"],
        current_python="/py/cpu/python",
        env={"FRACTALPUS_ACCELERATOR_PYTHON": "/py/gpu/python"},
    )
    assert rep_outside_gpu.selected_python == "/py/gpu/python"
    assert rep_outside_gpu.override_source == "FRACTALPUS_ACCELERATOR_PYTHON"
    assert rep_outside_gpu.selected_device == "cuda"
    assert rep_outside_gpu.runtime_cuda_verified is True
    assert rep_outside_gpu.any_runtime_cuda_verified is True
    assert rep_outside_gpu.any_runtime_gpu_verified is True
    assert "/py/gpu/python" in rep_outside_gpu.gpu_interpreters

    # Specific unavailable GPU backend (mlx) falls back to another verified GPU (cuda) before cpu
    rep_mlx_fallback = hd.discover_hardware(
        candidates=["/py/cpu/python", "/py/gpu/python"],
        current_python="/py/cpu/python",
        device_preference="mlx",
        env={},
    )
    assert rep_mlx_fallback.selected_python == "/py/gpu/python"
    assert rep_mlx_fallback.selected_device == "cuda"
    assert any("mlx" in w and "cuda" in w for w in rep_mlx_fallback.warnings)


# 5. Apple Silicon (darwin + arm64) MPS & MLX discovery + /opt/homebrew/bin GUI PATH awareness
def test_apple_silicon_mps_mlx_and_macos_gui_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    augmented = hd.augment_macos_gui_path("/usr/bin:/bin", is_darwin=True)
    parts = augmented.split(os.pathsep)
    assert "/opt/homebrew/bin" in parts
    assert "/usr/local/bin" in parts

    _patch_driver_probes(
        monkeypatch,
        apple_cap=hd.AppleSiliconCapability(
            hardware_supported=True,
            chip_name="Apple M3 Max",
            memory_mb=65536,
            cpu_count=16,
        ),
    )
    probes_by_path = {
        "/opt/homebrew/bin/python3": _make_probe(
            "/opt/homebrew/bin/python3", mps=True, mlx=True
        ),
    }
    monkeypatch.setattr(hd, "probe_interpreter", lambda p, **kw: probes_by_path[Path(p).as_posix()])

    report = hd.discover_hardware(
        candidates=["/opt/homebrew/bin/python3"],
        current_python="/opt/homebrew/bin/python3",
        env={},
    )
    assert report.apple_silicon.hardware_supported is True
    assert report.apple_silicon.runtime_mps_verified is True
    assert report.apple_silicon.runtime_mlx_verified is True
    assert report.selected_device == "mlx"
    assert report.runtime_mps_verified is True
    assert report.runtime_mlx_verified is True


# 6. AMD ROCm (rocm-smi + torch.version.hip) classified as ROCm, NOT NVIDIA CUDA
def test_amd_rocm_classified_as_rocm_not_cuda(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_driver_probes(
        monkeypatch,
        rocm_cap=hd.RocmCapability(
            driver_detected=True,
            gpus=["AMD Radeon RX 7900 XTX"],
            binary_path="/opt/rocm/bin/rocm-smi",
        ),
    )
    rocm_probe = _make_probe(
        "/opt/rocm-venv/bin/python",
        cuda=False,
        rocm=True,
        gpu_name="AMD Radeon RX 7900 XTX",
    )
    monkeypatch.setattr(hd, "probe_interpreter", lambda p, **kw: rocm_probe)

    report = hd.discover_hardware(
        candidates=["/opt/rocm-venv/bin/python"],
        current_python="/opt/rocm-venv/bin/python",
        env={},
    )

    assert report.selected_device == "rocm"
    assert report.runtime_rocm_verified is True
    assert report.any_runtime_rocm_verified is True
    assert report.runtime_cuda_verified is False
    assert report.cuda_available is False
    assert report.rocm.runtime_rocm_verified is True

    # Honesty Ladder: ROCm driver detected with CPU-only runtime => diagnostic emitted
    monkeypatch.setattr(
        hd,
        "probe_interpreter",
        lambda p, **kw: _make_probe(str(p), cuda=False, rocm=False),
    )
    rep_rocm_cpu = hd.discover_hardware(
        candidates=["/opt/rocm-venv/bin/python"],
        current_python="/opt/rocm-venv/bin/python",
        env={},
    )
    assert rep_rocm_cpu.rocm.driver_detected is True
    assert rep_rocm_cpu.runtime_rocm_verified is False
    assert rep_rocm_cpu.selected_device == "cpu"
    assert any("rocm-smi" in d.lower() for d in rep_rocm_cpu.diagnostics)


# 7. Multi-Python candidate discovery across Conda, uv, pyenv, VIRTUAL_ENV, CONDA_PREFIX, env override
def test_multi_python_candidate_discovery_with_tmp_path(tmp_path: Path) -> None:
    def _touch(rel: str) -> Path:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")
        return p

    fake_home = tmp_path / "home"
    is_win = sys.platform == "win32"
    py_rel = "python.exe" if is_win else "bin/python3"
    venv_py_rel = "Scripts/python.exe" if is_win else "bin/python3"

    accel_py = _touch(f"custom/{py_rel}")
    venv_dir = tmp_path / "active_venv"
    venv_py = _touch(f"active_venv/{venv_py_rel}")
    conda_prefix = tmp_path / "active_conda"
    conda_prefix_py = _touch(f"active_conda/{py_rel}")
    miniconda_env_py = _touch(f"home/miniconda3/envs/ml/{py_rel}")
    uv_py = _touch(f"home/.local/share/uv/python/cpython-3.12/{py_rel}")
    pyenv_py = _touch(f"home/.pyenv/versions/3.12.4/{py_rel}")

    env = {
        "FRACTALPUS_ACCELERATOR_PYTHON": str(accel_py),
        "VIRTUAL_ENV": str(venv_dir),
        "CONDA_PREFIX": str(conda_prefix),
        "PATH": "",
    }
    found = hd.discover_python_candidates(
        env=env,
        home=fake_home,
        current_python=str(venv_py),
        is_windows=is_win,
        is_darwin=False,
    )
    found_set = {p.resolve() for p in found}
    for expected in (accel_py, venv_py, conda_prefix_py, miniconda_env_py, uv_py, pyenv_py):
        assert expected.resolve() in found_set
    # Explicit override comes first
    assert found[0].resolve() == accel_py.resolve()


# 8. required_packages filtering + --fast mode Honesty Ladder
def test_required_packages_and_fast_mode_honesty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_driver_probes(
        monkeypatch,
        cuda_cap=hd.CudaCapability(driver_detected=True),
    )

    # Required package filtering skips GPU interpreter missing required package
    probes_by_path = {
        "/py/gpu-no-pkg/python": _make_probe(
            "/py/gpu-no-pkg/python", cuda=True, missing_packages=["kokoro"]
        ),
        "/py/gpu-with-pkg/python": _make_probe(
            "/py/gpu-with-pkg/python", cuda=True, missing_packages=[]
        ),
    }
    monkeypatch.setattr(hd, "probe_interpreter", lambda p, **kw: probes_by_path[Path(p).as_posix()])
    rep_pkg = hd.discover_hardware(
        candidates=["/py/gpu-no-pkg/python", "/py/gpu-with-pkg/python"],
        required_packages=("kokoro",),
        env={},
    )
    assert rep_pkg.selected_python == "/py/gpu-with-pkg/python"
    assert rep_pkg.selected_device == "cuda"

    # Fast mode NEVER falsely claims verified CUDA
    monkeypatch.setattr(
        hd,
        "probe_interpreter",
        lambda p, **kw: _make_probe(str(p), probe_mode="fast_spec", cuda=False),
    )
    rep_fast = hd.discover_hardware(
        candidates=["/py/gpu-with-pkg/python"],
        deep_import=False,
        env={},
    )
    assert rep_fast.probe_mode == "fast_spec"
    assert rep_fast.runtime_cuda_verified is False
    assert rep_fast.cuda_available is None
    assert rep_fast.selected_device == "cpu"


# 9. Real live subprocess probe against sys.executable (no mocks!)
def test_real_live_subprocess_probe_sys_executable() -> None:
    probe = hd.probe_interpreter(sys.executable, deep_import=False, timeout_s=10.0)
    assert probe.healthy is True
    assert probe.python_version is not None
    assert probe.probe_mode == "fast_spec"
    assert probe.runtime_cuda_verified is False
    assert probe.cuda_available is None

    # Nonexistent interpreter returns healthy=False cleanly
    missing = hd.probe_interpreter(
        Path(sys.executable).parent / "__nonexistent_python_wn6_06__",
        deep_import=False,
    )
    assert missing.healthy is False
    assert missing.error is not None


# 10. Drop-in CLI cell discovery + hardware-probe --json & human output
def test_cli_cell_discovery_and_json_human_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = get_command_spec("hardware-probe")
    assert spec is not None
    assert spec.name == "hardware-probe"
    assert spec.group == "diagnostics"

    rc_json = cli_main(["--json", "--fast", "--python", sys.executable])
    assert rc_json == 0
    out_json = capsys.readouterr().out
    data: dict[str, Any] = json.loads(out_json)
    assert data["schema_version"] == hd.SCHEMA_VERSION
    assert data["probe_mode"] == "fast_spec"
    assert data["cuda_available"] is None

    rc_human = cli_main(["--fast", "--python", sys.executable])
    assert rc_human == 0
    out_human = capsys.readouterr().out
    assert "Hardware Discovery" in out_human
    assert "Selected Device" in out_human
