"""Behavioral-delta matrix tests for ``fractalpus.hardware`` (#3239).

Verifies:
1. Cross-OS accelerator priority matrix:
   - Windows NVIDIA CUDA
   - macOS Apple Silicon (arm64 + MLX / mlx_audio / MPS / CoreML)
   - Linux CUDA-absent-driver (driver detected, runtime absent => CPU fallback)
   - ONNX CPUExecutionProvider-only (MUST select ``cpu``, NEVER ``onnx``)
   - ONNX with non-CPU accelerator execution provider (selects ``onnx``)
   - CPU-only fallback
2. Never reports ``cuda_available=True`` when ``torch`` is missing,
   ``torch.cuda.is_available()`` is False, driver probe fails, or ROCm/HIP is
   present (``scar-c8e9776679bf``).
3. Verifiable JSON hardware receipts from both Python API and
   ``hardware_probe_cmd --json``, plus valid stdout JSON error documents on
   malformed CLI input and runtime probe failures.
4. Backward-compatible ``fractalpus.hardware_discovery`` public API parity with
   base ``0f4e4ad7``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import hardware as hw
from fractalpus import hardware_discovery as hd
from fractalpus.commands import hardware_probe_cmd as cli_cmd
from fractalpus.hardware import accelerator_probe as ap
from fractalpus.hardware import python_env_ranker as ranker


def _probe(
    python: str,
    *,
    healthy: bool = True,
    torch_installed: bool = True,
    cuda: bool = False,
    rocm: bool = False,
    mps: bool = False,
    mlx: bool = False,
    mlx_audio: bool = False,
    coreml: bool = False,
    onnxruntime_installed: bool = False,
    onnx_providers: list[str] | None = None,
    gpu_name: str | None = None,
    error: str | None = None,
) -> hw.InterpreterProbe:
    provs = list(onnx_providers or [])
    accel_provs = hw.filter_onnx_accelerator_providers(provs)
    return hw.InterpreterProbe(
        python=python,
        healthy=healthy,
        probe_mode="deep_import",
        python_version="3.12.0" if healthy else None,
        torch_installed=torch_installed,
        torch_cuda_version="12.4" if cuda else None,
        torch_hip_version="6.1" if rocm else None,
        mlx_installed=mlx,
        mlx_audio_installed=mlx_audio,
        coreml_installed=coreml,
        onnxruntime_installed=onnxruntime_installed,
        onnx_providers=provs,
        onnx_accelerator_providers=accel_provs,
        cuda_available=cuda,
        runtime_cuda_verified=cuda,
        runtime_rocm_verified=rocm,
        runtime_mps_verified=mps,
        runtime_mlx_verified=mlx,
        runtime_coreml_verified=coreml,
        runtime_onnx_verified=bool(accel_provs),
        gpu_name=gpu_name,
        gpu_count=1 if (cuda or rocm) else 0,
        error=error,
    )


def _mock_drivers(
    *,
    cuda_cap: hw.CudaCapability | None = None,
    apple_cap: hw.AppleSiliconCapability | None = None,
    rocm_cap: hw.RocmCapability | None = None,
) -> dict[str, Any]:
    return {
        "_probe_cuda_driver": lambda **kw: cuda_cap or hw.CudaCapability(),
        "_probe_apple_silicon": lambda **kw: apple_cap or hw.AppleSiliconCapability(),
        "_probe_rocm_driver": lambda **kw: rocm_cap or hw.RocmCapability(),
    }


def test_windows_cuda_selects_verified_cuda_interpreter() -> None:
    probes = {
        "/win/cpu/python.exe": _probe("/win/cpu/python.exe", cuda=False),
        "/win/cuda/python.exe": _probe(
            "/win/cuda/python.exe", cuda=True, gpu_name="NVIDIA RTX 4090"
        ),
    }
    report = ranker.discover_hardware(
        prefer_gpu=True,
        candidates=list(probes),
        current_python="/win/cpu/python.exe",
        env={},
        _probe_interpreter=lambda p, **kw: probes[Path(p).as_posix()],
        **_mock_drivers(
            cuda_cap=hw.CudaCapability(
                driver_detected=True,
                driver_version="566.03",
                gpus=[{"name": "NVIDIA RTX 4090", "memory_mb": 24564}],
            )
        ),
    )
    assert report.selected_device == "cuda"
    assert report.selected_python == "/win/cuda/python.exe"
    assert report.cuda_available is True
    assert report.runtime_cuda_verified is True
    assert report.any_runtime_gpu_verified is True


def test_macos_apple_silicon_ranks_mlx_mps_coreml() -> None:
    probes = {
        "/opt/homebrew/bin/python3": _probe(
            "/opt/homebrew/bin/python3",
            mps=True,
            mlx=True,
            mlx_audio=True,
            coreml=True,
        ),
        "/usr/bin/python3": _probe("/usr/bin/python3", torch_installed=False),
    }
    report = ranker.discover_hardware(
        prefer_gpu=True,
        candidates=list(probes),
        current_python="/usr/bin/python3",
        env={},
        _probe_interpreter=lambda p, **kw: probes[Path(p).as_posix()],
        **_mock_drivers(
            apple_cap=hw.AppleSiliconCapability(
                hardware_supported=True,
                chip_name="Apple M4 Max",
                memory_mb=65536,
                cpu_count=16,
            )
        ),
    )
    assert report.selected_device == "mlx"
    assert report.selected_python == "/opt/homebrew/bin/python3"
    assert report.apple_silicon.runtime_mps_verified is True
    assert report.apple_silicon.runtime_mlx_verified is True
    assert report.apple_silicon.runtime_coreml_verified is True
    assert report.runtime_coreml_verified is True
    assert report.cuda_available is False


def test_linux_cuda_driver_without_cuda_runtime_falls_back_to_cpu() -> None:
    probes = {
        "/usr/bin/python3": _probe("/usr/bin/python3", torch_installed=False, cuda=False),
        "/venv/cpu/bin/python": _probe("/venv/cpu/bin/python", torch_installed=True, cuda=False),
    }
    report = ranker.discover_hardware(
        prefer_gpu=True,
        candidates=list(probes),
        current_python="/usr/bin/python3",
        env={},
        _probe_interpreter=lambda p, **kw: probes[Path(p).as_posix()],
        **_mock_drivers(
            cuda_cap=hw.CudaCapability(
                driver_detected=True,
                driver_version="550.54",
                gpus=[{"name": "NVIDIA L4", "memory_mb": 23034}],
            )
        ),
    )
    assert report.cuda_driver_detected is True
    assert report.cuda_available is False
    assert report.runtime_cuda_verified is False
    assert report.selected_device == "cpu"
    assert report.any_runtime_gpu_verified is False
    assert any("nvidia-smi" in d.lower() for d in report.diagnostics)


def test_onnx_cpu_execution_provider_only_never_counts_as_accelerator() -> None:
    assert hw.is_onnx_accelerator_provider("CPUExecutionProvider") is False
    assert hw.is_onnx_accelerator_provider("") is False
    assert hw.is_onnx_accelerator_provider("CUDAExecutionProvider") is True
    assert hw.filter_onnx_accelerator_providers(["CPUExecutionProvider"]) == []
    assert hw.filter_onnx_accelerator_providers(
        ["CPUExecutionProvider", "CoreMLExecutionProvider"]
    ) == ["CoreMLExecutionProvider"]

    probes = {
        "/py/onnx-cpu/python": _probe(
            "/py/onnx-cpu/python",
            torch_installed=False,
            onnxruntime_installed=True,
            onnx_providers=["CPUExecutionProvider"],
        )
    }
    report = ranker.discover_hardware(
        prefer_gpu=True,
        candidates=list(probes),
        current_python="/py/onnx-cpu/python",
        env={},
        _probe_interpreter=lambda p, **kw: probes[Path(p).as_posix()],
        **_mock_drivers(),
    )
    assert report.selected_device == "cpu"
    assert report.runtime_onnx_verified is False
    assert report.any_runtime_onnx_verified is False
    assert report.any_runtime_gpu_verified is False
    assert report.onnx.onnxruntime_installed is True
    assert report.onnx.accelerator_providers == []
    assert report.onnx.runtime_onnx_verified is False
    assert report.interpreters[0].verified_backends == []


def test_onnx_with_non_cpu_provider_selects_onnx_accelerator() -> None:
    probes = {
        "/py/cpu/python": _probe("/py/cpu/python", torch_installed=False),
        "/py/onnx-dml/python": _probe(
            "/py/onnx-dml/python",
            torch_installed=False,
            onnxruntime_installed=True,
            onnx_providers=["DmlExecutionProvider", "CPUExecutionProvider"],
        ),
    }
    report = ranker.discover_hardware(
        prefer_gpu=True,
        candidates=list(probes),
        current_python="/py/cpu/python",
        env={},
        _probe_interpreter=lambda p, **kw: probes[Path(p).as_posix()],
        **_mock_drivers(),
    )
    assert report.selected_device == "onnx"
    assert report.selected_python == "/py/onnx-dml/python"
    assert report.runtime_onnx_verified is True
    assert report.any_runtime_onnx_verified is True
    assert report.onnx.accelerator_providers == ["DmlExecutionProvider"]
    assert "onnx" in report.interpreters[1].verified_backends


def test_probe_interpreter_guards_against_false_cuda_and_onnx_cpu_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_py = tmp_path / "python"
    fake_py.write_text("", encoding="utf-8")

    # 1. Payload claims runtime_cuda_verified=True without torch_installed => forced False
    def _fake_run_no_torch(argv, **kw):
        payload = {
            "python_version": "3.12.0",
            "torch_installed": False,
            "torch_cuda_version": None,
            "torch_hip_version": None,
            "runtime_cuda_verified": True,
            "runtime_rocm_verified": False,
            "onnxruntime_installed": True,
            "onnx_providers": ["CPUExecutionProvider"],
            "runtime_onnx_verified": True,
            "missing_packages": [],
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run_no_torch)
    p1 = ap.probe_interpreter(fake_py, deep_import=True)
    assert p1.healthy is True
    assert p1.cuda_available is False
    assert p1.runtime_cuda_verified is False
    assert p1.runtime_onnx_verified is False
    assert p1.onnx_accelerator_providers == []

    # 2. Payload has ROCm/HIP => never reports cuda_available=True
    def _fake_run_rocm(argv, **kw):
        payload = {
            "python_version": "3.12.0",
            "torch_installed": True,
            "torch_cuda_version": None,
            "torch_hip_version": "6.2",
            "runtime_cuda_verified": True,
            "runtime_rocm_verified": True,
            "missing_packages": [],
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run_rocm)
    p2 = ap.probe_interpreter(fake_py, deep_import=True)
    assert p2.cuda_available is False
    assert p2.runtime_cuda_verified is False
    assert p2.runtime_rocm_verified is True


def test_json_receipt_and_error_docs_from_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Valid --json receipt
    rc_ok = cli_cmd.main(["--json", "--fast", "--python", sys.executable])
    assert rc_ok == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["schema_version"] == hw.SCHEMA_VERSION
    assert receipt["selected_device"] == "cpu"
    assert "onnx" in receipt

    # 2. Malformed --timeout emits valid JSON error doc on stdout
    with pytest.raises(SystemExit) as exc_bad_timeout:
        cli_cmd.main(["--json", "--timeout", "not-a-number"])
    assert exc_bad_timeout.value.code == 2
    err_doc = json.loads(capsys.readouterr().out)
    assert err_doc["ok"] is False
    assert err_doc["schema_version"] == hw.ERROR_SCHEMA_VERSION
    assert err_doc["error_code"] == "invalid_arguments"

    # 3. Non-positive --timeout emits valid JSON error doc on stdout
    with pytest.raises(SystemExit) as exc_neg_timeout:
        cli_cmd.main(["--json", "--timeout", "-5"])
    assert exc_neg_timeout.value.code == 2
    err_neg = json.loads(capsys.readouterr().out)
    assert err_neg["ok"] is False
    assert "timeout" in err_neg["error"].lower()

    # 4. Runtime probe failure emits valid JSON error doc on stdout
    def _boom(**kw):
        raise RuntimeError("synthetic probe boom")

    monkeypatch.setattr(cli_cmd, "discover_hardware", _boom)
    rc_fail = cli_cmd.main(["--json", "--python", sys.executable])
    assert rc_fail == 1
    err_fail = json.loads(capsys.readouterr().out)
    assert err_fail["ok"] is False
    assert err_fail["error_code"] == "probe_failure"
    assert "synthetic probe boom" in err_fail["error"]


def test_hardware_discovery_shim_preserves_base_public_api() -> None:
    base_public_symbols = {
        "AppleSiliconCapability",
        "CpuCapability",
        "CudaCapability",
        "GPU_BACKENDS",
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
    }
    missing = {name for name in base_public_symbols if not hasattr(hd, name)}
    assert missing == set()
    for name in base_public_symbols:
        assert name in hd.__all__
