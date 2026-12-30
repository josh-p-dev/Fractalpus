"""Live-runtime tests for hardware accelerator probing, Python env ranking, and headroom broker."""

from __future__ import annotations

import sys
from pathlib import Path

from fractalpus.hardware.accelerator_probe import (
    AppleSiliconCapability,
    CpuCapability,
    CudaCapability,
    InterpreterProbe,
    RocmCapability,
    filter_onnx_accelerator_providers,
    is_onnx_accelerator_provider,
    probe_interpreter,
)
from fractalpus.hardware.cross_repo_headroom_broker import (
    PRESSURE_AMPLE,
    PRESSURE_CRITICAL,
    PRESSURE_ELEVATED,
    PRESSURE_PRESSURED,
    CrossRepoHeadroomBroker,
    HardwareHeadroomSnapshot,
    compute_pressure_state,
    recommend_wave_concurrency,
    sample_hardware_headroom,
)
from fractalpus.hardware.python_env_ranker import (
    discover_hardware,
    rank_python_interpreters,
)


def _cpu_cap() -> CpuCapability:
    return CpuCapability(
        logical_cores=16,
        architecture="AMD64",
        os="Windows",
        processor="TestCPU",
        total_ram_mb=65536,
        simd_flags=["avx2"],
    )


def _make_snapshot(
    *,
    ram_total_mb: float = 262144.0,
    ram_available_mb: float = 200000.0,
    cpu_count: int = 32,
    cpu_utilization_pct: float = 15.0,
    vram_total_mb: float | None = 49152.0,
    vram_free_mb: float | None = 45000.0,
    gpu_utilization_pct: float | None = 10.0,
    gpu_backend: str = "cuda",
    gpu_available: bool = True,
) -> HardwareHeadroomSnapshot:
    ram_used_pct = round(((ram_total_mb - ram_available_mb) / ram_total_mb) * 100.0, 2)
    vram_used_pct = (
        round(((vram_total_mb - vram_free_mb) / vram_total_mb) * 100.0, 2)
        if vram_total_mb and vram_free_mb is not None
        else None
    )
    pressure_level, pressure_score = compute_pressure_state(
        ram_used_pct,
        cpu_utilization_pct,
        vram_used_pct,
        gpu_utilization_pct,
    )
    return HardwareHeadroomSnapshot(
        measured_utc="2026-01-01T00:00:00+00:00",
        ram_total_mb=ram_total_mb,
        ram_available_mb=ram_available_mb,
        ram_used_pct=ram_used_pct,
        cpu_count=cpu_count,
        cpu_utilization_pct=cpu_utilization_pct,
        vram_total_mb=vram_total_mb,
        vram_free_mb=vram_free_mb,
        vram_used_pct=vram_used_pct,
        gpu_utilization_pct=gpu_utilization_pct,
        gpu_backend=gpu_backend,
        gpu_available=gpu_available,
        gpu_names=("Test GPU",) if gpu_available else (),
        pressure_level=pressure_level,
        pressure_score=pressure_score,
        source="test_telemetry",
    )


# ---------------------------------------------------------------------------
# 1. GPU Preference Preservation (scar-c8e9776679bf) & Fallback Paths
# ---------------------------------------------------------------------------


def test_discover_hardware_default_preserves_gpu_preference() -> None:
    cpu_py = "/envs/cpu/python"
    gpu_py = "/envs/cuda/python"
    probes = {
        cpu_py: InterpreterProbe(
            python=cpu_py,
            healthy=True,
            python_version="3.12.4",
        ),
        gpu_py: InterpreterProbe(
            python=gpu_py,
            healthy=True,
            python_version="3.11.9",
            torch_installed=True,
            torch_cuda_version="12.4",
            cuda_available=True,
            runtime_cuda_verified=True,
            gpu_name="RTX 4090",
            gpu_count=1,
            gpu_vram_mb=24576,
        ),
    }

    report = discover_hardware(
        candidates=[cpu_py, gpu_py],
        current_python=cpu_py,
        env={},
        _probe_cuda_driver=lambda **_: CudaCapability(driver_detected=True, driver_version="560.0"),
        _probe_apple_silicon=lambda **_: AppleSiliconCapability(),
        _probe_rocm_driver=lambda **_: RocmCapability(),
        _probe_cpu_info=_cpu_cap,
        _probe_interpreter=lambda p, **_: probes[Path(p).as_posix()],
    )

    assert report.prefer_gpu is True
    assert report.device_preference == "auto"
    assert report.selected_python == gpu_py
    assert report.selected_device == "cuda"
    assert report.runtime_cuda_verified is True
    assert report.cuda_available is True
    assert report.gpu_name == "RTX 4090"


def test_discover_hardware_invalid_preference_and_unhealthy_override_preserve_gpu() -> None:
    broken_py = "/envs/broken/python"
    cpu_py = "/envs/cpu/python"
    dml_py = "/envs/dml/python"
    probes = {
        broken_py: InterpreterProbe(
            python=broken_py,
            healthy=False,
            error="Interpreter crashed",
        ),
        cpu_py: InterpreterProbe(
            python=cpu_py,
            healthy=True,
            python_version="3.12.5",
        ),
        dml_py: InterpreterProbe(
            python=dml_py,
            healthy=True,
            python_version="3.11.8",
            torch_directml_installed=True,
            runtime_directml_verified=True,
            gpu_name="Radeon RX 7900 XTX",
            gpu_count=1,
            gpu_vram_mb=24576,
        ),
    }

    report = discover_hardware(
        device_preference="invalid_backend_xyz",
        candidates=[cpu_py, dml_py],
        current_python=cpu_py,
        env={"FRACTALPUS_ACCELERATOR_PYTHON": broken_py},
        _probe_cuda_driver=lambda **_: CudaCapability(),
        _probe_apple_silicon=lambda **_: AppleSiliconCapability(),
        _probe_rocm_driver=lambda **_: RocmCapability(),
        _probe_cpu_info=_cpu_cap,
        _probe_interpreter=lambda p, **_: probes[Path(p).as_posix()],
    )

    assert report.prefer_gpu is True
    assert report.device_preference == "auto"
    assert report.selected_python == dml_py
    assert report.selected_device == "directml"
    assert dml_py in report.gpu_interpreters
    assert report.any_runtime_gpu_verified is True
    assert len(report.warnings) >= 2


def test_discover_hardware_explicit_directml_metal_gpu_auto_preferences() -> None:
    dml_onnx_py = "/envs/dml_onnx/python"
    metal_py = "/envs/metal/python"
    cuda_py = "/envs/cuda/python"
    probes = {
        dml_onnx_py: InterpreterProbe(
            python=dml_onnx_py,
            healthy=True,
            python_version="3.11.9",
            onnxruntime_installed=True,
            onnx_providers=["DmlExecutionProvider", "CPUExecutionProvider"],
            onnx_accelerator_providers=["DmlExecutionProvider"],
            runtime_onnx_verified=True,
            runtime_directml_verified=True,
            gpu_name="DirectML Adapter",
            gpu_vram_mb=16384,
        ),
        metal_py: InterpreterProbe(
            python=metal_py,
            healthy=True,
            python_version="3.12.2",
            mlx_installed=True,
            runtime_mlx_verified=True,
            runtime_mps_verified=True,
            runtime_metal_verified=True,
            gpu_name="Apple M3 Max",
            gpu_vram_mb=65536,
        ),
        cuda_py: InterpreterProbe(
            python=cuda_py,
            healthy=True,
            python_version="3.11.7",
            torch_installed=True,
            torch_cuda_version="12.1",
            cuda_available=True,
            runtime_cuda_verified=True,
            gpu_name="RTX 3090",
            gpu_vram_mb=24576,
        ),
    }

    common_kwargs = {
        "candidates": [dml_onnx_py, metal_py, cuda_py],
        "current_python": dml_onnx_py,
        "env": {},
        "_probe_cuda_driver": lambda **_: CudaCapability(driver_detected=True),
        "_probe_apple_silicon": lambda **_: AppleSiliconCapability(),
        "_probe_rocm_driver": lambda **_: RocmCapability(),
        "_probe_cpu_info": _cpu_cap,
        "_probe_interpreter": lambda p, **_: probes[Path(p).as_posix()],
    }

    dml_report = discover_hardware(device_preference="directml", **common_kwargs)
    assert dml_report.selected_python == dml_onnx_py
    assert dml_report.selected_device == "directml"

    metal_report = discover_hardware(device_preference="metal", **common_kwargs)
    assert metal_report.selected_python == metal_py
    assert metal_report.selected_device == "metal"
    assert metal_report.any_runtime_mps_verified is True
    assert metal_report.any_runtime_mlx_verified is True

    gpu_report = discover_hardware(device_preference="gpu", **common_kwargs)
    assert gpu_report.selected_device in {"cuda", "directml", "metal", "mlx", "mps", "onnx"}
    assert gpu_report.selected_device != "cpu"

    auto_report = discover_hardware(device_preference="auto", **common_kwargs)
    assert auto_report.selected_device == "cuda"
    assert auto_report.selected_python == cuda_py


def test_discover_hardware_requested_gpu_backend_falls_back_to_other_gpu_before_cpu() -> None:
    cpu_py = "/envs/cpu/python"
    rocm_py = "/envs/rocm/python"
    probes = {
        cpu_py: InterpreterProbe(python=cpu_py, healthy=True, python_version="3.12.4"),
        rocm_py: InterpreterProbe(
            python=rocm_py,
            healthy=True,
            python_version="3.11.8",
            torch_installed=True,
            torch_hip_version="6.1",
            runtime_rocm_verified=True,
            gpu_name="AMD MI300X",
            gpu_vram_mb=196608,
        ),
    }

    report = discover_hardware(
        device_preference="cuda",
        candidates=[cpu_py, rocm_py],
        current_python=cpu_py,
        env={},
        _probe_cuda_driver=lambda **_: CudaCapability(driver_detected=False),
        _probe_apple_silicon=lambda **_: AppleSiliconCapability(),
        _probe_rocm_driver=lambda **_: RocmCapability(driver_detected=True, gpus=["MI300X"]),
        _probe_cpu_info=_cpu_cap,
        _probe_interpreter=lambda p, **_: probes[Path(p).as_posix()],
    )

    assert report.selected_python == rocm_py
    assert report.selected_device == "rocm"
    assert report.runtime_rocm_verified is True
    assert report.runtime_cuda_verified is False
    assert report.cuda_available is False
    assert any("falling back to verified 'rocm'" in w for w in report.warnings)


# ---------------------------------------------------------------------------
# 2. Honest CUDA / DirectML / Metal / ROCm / ONNX / CPU Status Reporting
# ---------------------------------------------------------------------------


def test_honest_cuda_driver_without_runtime_never_claims_cuda_available() -> None:
    cpu_py = "/envs/cpu_only/python"
    probes = {
        cpu_py: InterpreterProbe(
            python=cpu_py,
            healthy=True,
            python_version="3.12.3",
            torch_installed=True,
            torch_cuda_version=None,
            cuda_available=False,
            runtime_cuda_verified=False,
        ),
    }

    report = discover_hardware(
        candidates=[cpu_py],
        current_python=cpu_py,
        env={},
        _probe_cuda_driver=lambda **_: CudaCapability(
            driver_detected=True,
            driver_version="555.85",
            gpus=[{"name": "RTX 4080", "memory_mb": 16384}],
        ),
        _probe_apple_silicon=lambda **_: AppleSiliconCapability(),
        _probe_rocm_driver=lambda **_: RocmCapability(),
        _probe_cpu_info=_cpu_cap,
        _probe_interpreter=lambda p, **_: probes[Path(p).as_posix()],
    )

    assert report.cuda_driver_detected is True
    assert report.runtime_cuda_verified is False
    assert report.any_runtime_cuda_verified is False
    assert report.cuda_available is False
    assert report.selected_device == "cpu"
    assert any("nvidia-smi" in w for w in report.warnings)


def test_honest_onnx_cpu_provider_alone_never_verified_as_accelerator() -> None:
    assert is_onnx_accelerator_provider("CPUExecutionProvider") is False
    assert is_onnx_accelerator_provider("DmlExecutionProvider") is True
    assert is_onnx_accelerator_provider("CUDAExecutionProvider") is True
    assert filter_onnx_accelerator_providers(["CPUExecutionProvider"]) == []
    assert filter_onnx_accelerator_providers(
        ["CPUExecutionProvider", "DmlExecutionProvider"]
    ) == ["DmlExecutionProvider"]

    onnx_cpu_py = "/envs/onnx_cpu/python"
    probes = {
        onnx_cpu_py: InterpreterProbe(
            python=onnx_cpu_py,
            healthy=True,
            python_version="3.12.1",
            onnxruntime_installed=True,
            onnx_providers=["CPUExecutionProvider"],
            # Even if a synthetic probe erroneously sets runtime_onnx_verified=True,
            # discover_hardware must normalize it back to False.
            runtime_onnx_verified=True,
        ),
    }

    report = discover_hardware(
        candidates=[onnx_cpu_py],
        current_python=onnx_cpu_py,
        env={},
        _probe_cuda_driver=lambda **_: CudaCapability(),
        _probe_apple_silicon=lambda **_: AppleSiliconCapability(),
        _probe_rocm_driver=lambda **_: RocmCapability(),
        _probe_cpu_info=_cpu_cap,
        _probe_interpreter=lambda p, **_: probes[Path(p).as_posix()],
    )

    assert report.onnx.onnxruntime_installed is True
    assert report.onnx.accelerator_providers == []
    assert report.runtime_onnx_verified is False
    assert report.any_runtime_onnx_verified is False
    assert report.any_runtime_directml_verified is False
    assert report.selected_device == "cpu"


def test_honest_rocm_hip_never_reports_cuda_and_preserves_vram_metadata() -> None:
    rocm_py = "/envs/rocm/python"
    probes = {
        rocm_py: InterpreterProbe(
            python=rocm_py,
            healthy=True,
            python_version="3.11.9",
            torch_installed=True,
            torch_hip_version="6.0.32830",
            # Synthetic misreport: discover_hardware must clear CUDA when HIP is set
            cuda_available=True,
            runtime_cuda_verified=True,
            runtime_rocm_verified=True,
            gpu_name="AMD Instinct MI250X",
            gpu_count=2,
            gpu_vram_mb=131072,
        ),
    }

    report = discover_hardware(
        candidates=[rocm_py],
        current_python=rocm_py,
        env={},
        _probe_cuda_driver=lambda **_: CudaCapability(),
        _probe_apple_silicon=lambda **_: AppleSiliconCapability(),
        _probe_rocm_driver=lambda **_: RocmCapability(driver_detected=True, gpus=["MI250X"]),
        _probe_cpu_info=_cpu_cap,
        _probe_interpreter=lambda p, **_: probes[Path(p).as_posix()],
    )

    assert report.runtime_rocm_verified is True
    assert report.runtime_cuda_verified is False
    assert report.cuda_available is False
    assert report.selected_device == "rocm"
    assert report.gpu_name == "AMD Instinct MI250X"
    assert report.interpreters[0].gpu_vram_mb == 131072


def test_live_probe_interpreter_current_python_and_missing_path() -> None:
    live = probe_interpreter(sys.executable, deep_import=False, timeout_s=10.0)
    assert live.healthy is True
    assert live.python_version is not None
    assert live.cuda_available is None
    assert live.runtime_cuda_verified is False
    assert live.runtime_onnx_verified is False

    missing = probe_interpreter(
        Path("/nonexistent/fractalpus_missing_python_9999"),
        required_packages=["json"],
        deep_import=True,
    )
    assert missing.healthy is False
    assert missing.error is not None
    assert "not found" in missing.error.lower()
    assert "json" in missing.missing_packages


# ---------------------------------------------------------------------------
# 3. Multi-Python Environment Ranking
# ---------------------------------------------------------------------------


def test_rank_python_interpreters_priority_order() -> None:
    broken = InterpreterProbe(
        python="/envs/broken/python",
        healthy=False,
        python_version="3.13.0",
        runtime_cuda_verified=True,
        error="segfault",
    )
    missing_pkg_gpu = InterpreterProbe(
        python="/envs/missing_pkg/python",
        healthy=True,
        python_version="3.12.6",
        runtime_cuda_verified=True,
        missing_packages=["numpy"],
    )
    cpu_newer = InterpreterProbe(
        python="/envs/cpu_312/python",
        healthy=True,
        python_version="3.12.5",
    )
    gpu_older = InterpreterProbe(
        python="/envs/gpu_311/python",
        healthy=True,
        python_version="3.11.8",
        runtime_cuda_verified=True,
    )
    gpu_newer = InterpreterProbe(
        python="/envs/gpu_312/python",
        healthy=True,
        python_version="3.12.2",
        runtime_cuda_verified=True,
    )

    ranked = rank_python_interpreters(
        [broken, missing_pkg_gpu, cpu_newer, gpu_older, gpu_newer],
        prefer_gpu=True,
        current_python=cpu_newer.python,
        is_windows=False,
    )

    assert [p.python for p in ranked] == [
        gpu_newer.python,
        gpu_older.python,
        cpu_newer.python,
        missing_pkg_gpu.python,
        broken.python,
    ]


def test_rank_python_interpreters_current_interpreter_tie_break() -> None:
    first = InterpreterProbe(
        python="/envs/a/python",
        healthy=True,
        python_version="3.12.4",
    )
    second = InterpreterProbe(
        python="/envs/b/python",
        healthy=True,
        python_version="3.12.4",
    )

    ranked = rank_python_interpreters(
        [first, second],
        prefer_gpu=True,
        current_python=second.python,
        is_windows=False,
    )
    assert ranked[0].python == second.python


# ---------------------------------------------------------------------------
# 4. Dynamic Telemetry-Driven Cross-Repo Headroom Broker & Fair-Share
# ---------------------------------------------------------------------------


def test_recommend_wave_concurrency_zero_static_cap_scales_above_500_agents() -> None:
    ample_hw = _make_snapshot(
        ram_total_mb=524288.0,
        ram_available_mb=400000.0,
        cpu_count=64,
        cpu_utilization_pct=12.0,
        vram_total_mb=81920.0,
        vram_free_mb=75000.0,
        gpu_utilization_pct=8.0,
    )

    rec_600 = recommend_wave_concurrency(
        600,
        snapshot=ample_hw,
        ram_per_agent_mb=128.0,
    )
    assert rec_600.pressure_level == PRESSURE_AMPLE
    assert rec_600.recommended_concurrency == 600
    assert rec_600.batch_size == 600
    assert rec_600.limiting_factor == "none"
    assert rec_600.should_backpressure is False

    rec_1000 = recommend_wave_concurrency(
        1000,
        snapshot=ample_hw,
        ram_per_agent_mb=128.0,
    )
    assert rec_1000.recommended_concurrency == 1000
    assert rec_1000.limiting_factor == "none"


def test_recommend_wave_concurrency_backpressure_from_rate_limit_ram_vram_cpu() -> None:
    ample_hw = _make_snapshot()

    # Rate-limit backpressure (retry_after_seconds + HTTP 429)
    rl_rec = recommend_wave_concurrency(
        600,
        snapshot=ample_hw,
        retry_after_seconds=10.0,
        rate_limit_429_count=4,
    )
    assert rl_rec.should_backpressure is True
    assert rl_rec.limiting_factor == "rate_limit"
    assert rl_rec.recommended_concurrency < 600
    assert rl_rec.pacing_multiplier > 1.0

    # Tight RAM scales down 600 requested agents strictly by RAM headroom
    tight_ram_hw = _make_snapshot(
        ram_total_mb=16384.0,
        ram_available_mb=2048.0,
        cpu_utilization_pct=20.0,
        vram_free_mb=40000.0,
    )
    ram_rec = recommend_wave_concurrency(
        600,
        snapshot=tight_ram_hw,
        ram_per_agent_mb=256.0,
    )
    assert ram_rec.limiting_factor == "ram"
    assert ram_rec.recommended_concurrency < 10
    assert ram_rec.should_backpressure is True

    # Tight VRAM scales down GPU-bound agents
    tight_vram_hw = _make_snapshot(
        ram_total_mb=262144.0,
        ram_available_mb=200000.0,
        vram_total_mb=24576.0,
        vram_free_mb=2048.0,
        gpu_utilization_pct=92.0,
    )
    vram_rec = recommend_wave_concurrency(
        600,
        snapshot=tight_vram_hw,
        vram_per_agent_mb=512.0,
    )
    assert vram_rec.pressure_level == PRESSURE_CRITICAL
    assert vram_rec.limiting_factor == "vram"
    assert vram_rec.recommended_concurrency < 10
    assert vram_rec.should_backpressure is True

    # Tight CPU scales down CPU-bound agents
    tight_cpu_hw = _make_snapshot(
        cpu_count=8,
        cpu_utilization_pct=80.0,
    )
    cpu_rec = recommend_wave_concurrency(
        600,
        snapshot=tight_cpu_hw,
        cpu_cores_per_agent=0.5,
    )
    assert cpu_rec.pressure_level == PRESSURE_PRESSURED
    assert cpu_rec.limiting_factor == "cpu"
    assert cpu_rec.recommended_concurrency < 10


def test_cross_repo_headroom_broker_multi_tenant_fair_share_and_stale_eviction(
    tmp_path: Path,
) -> None:
    now = [1000.0]
    hw = _make_snapshot(
        ram_total_mb=262144.0,
        ram_available_mb=160000.0,
        cpu_count=32,
        cpu_utilization_pct=20.0,
        vram_total_mb=49152.0,
        vram_free_mb=40000.0,
    )

    broker = CrossRepoHeadroomBroker(
        broker_dir=tmp_path / "broker",
        stale_ttl_seconds=30.0,
        telemetry_sampler=lambda: hw,
        clock=lambda: now[0],
    )

    broker.heartbeat("repo-alpha", active_demand_weight=3.0)
    broker.heartbeat("repo-beta", active_demand_weight=1.0)

    arb_alpha = broker.arbitrate("repo-alpha", active_demand_weight=3.0)
    arb_beta = broker.arbitrate("repo-beta", active_demand_weight=1.0)

    assert arb_alpha.active_tenants == 2
    assert arb_beta.active_tenants == 2
    assert arb_alpha.fair_cpu_share_pct == 75.0
    assert arb_beta.fair_cpu_share_pct == 25.0
    assert arb_alpha.fair_ram_share_mb == 120000.0
    assert arb_beta.fair_ram_share_mb == 40000.0
    assert arb_alpha.fair_vram_share_mb == 30000.0
    assert arb_beta.fair_vram_share_mb == 10000.0

    # Allocate 600 agents across multi-tenant broker: ample share grants all 600
    wave_alpha = broker.allocate_wave_headroom(
        "repo-alpha",
        600,
        active_demand_weight=3.0,
        ram_per_agent_mb=128.0,
    )
    assert wave_alpha.active_tenants == 2
    assert wave_alpha.recommended_concurrency == 600

    # Advance clock past stale TTL so repo-beta is evicted
    now[0] += 45.0
    arb_after_evict = broker.arbitrate("repo-alpha", active_demand_weight=3.0)
    assert arb_after_evict.active_tenants == 1
    assert arb_after_evict.evicted_stale_tenants == ("repo-beta",)
    assert arb_after_evict.fair_cpu_share_pct == 100.0


def test_sample_hardware_headroom_live_os_smoke() -> None:
    snap = sample_hardware_headroom()
    assert snap.cpu_count >= 1
    assert snap.pressure_level in {
        PRESSURE_AMPLE,
        PRESSURE_ELEVATED,
        PRESSURE_PRESSURED,
        PRESSURE_CRITICAL,
    }
    assert 0.0 <= snap.pressure_score <= 1.0
    payload = snap.to_dict()
    assert payload["source"] == "live_os"
