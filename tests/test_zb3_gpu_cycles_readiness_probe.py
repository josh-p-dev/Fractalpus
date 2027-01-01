"""Tests for ZB-3 GPU / CUDA / OptiX / VRAM Cycles readiness probe."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus.hardware import accelerator_probe
from fractalpus.hardware.gpu_cycles_readiness_probe import (
    GPU_CYCLES_READINESS_SCHEMA,
    probe_gpu_cycles_readiness,
)

_HEALTHY_RTX_CSV = (
    "0, NVIDIA GeForce RTX 4090, 24564, 20480, 4084, 12, 46, 8.9, 560.94\n"
)
_LOW_VRAM_CSV = (
    "0, NVIDIA GeForce RTX 3060, 12288, 2048, 10240, 88, 72, 8.6, 555.85\n"
)


def test_healthy_rtx_optix_telemetry_and_honesty_ladder() -> None:
    proc = subprocess.CompletedProcess(
        args=["nvidia-smi"],
        returncode=0,
        stdout=_HEALTHY_RTX_CSV,
        stderr="",
    )
    with (
        patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value="nvidia-smi"),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.subprocess.run", return_value=proc),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.shutil.which", return_value=None),
    ):
        report = probe_gpu_cycles_readiness(per_seat_vram_mb=4096, reserve_vram_mb=1024)

    assert report.schema_version == GPU_CYCLES_READINESS_SCHEMA
    assert report.driver_detected is True
    assert report.error is None
    assert len(report.gpus) == 1
    gpu = report.gpus[0]
    assert gpu.name == "NVIDIA GeForce RTX 4090"
    assert gpu.total_vram_mb == 24564
    assert gpu.free_vram_mb == 20480
    assert gpu.used_vram_mb == 4084
    assert gpu.utilization_pct == 12.0
    assert gpu.temperature_c == 46.0
    assert gpu.compute_capability == "8.9"
    assert gpu.driver_version == "560.94"
    assert gpu.vram_headroom_ratio == round(20480 / 24564, 4)

    assert report.cycles.cuda_eligible is True
    assert report.cycles.optix_eligible is True
    # Honesty Ladder: driver presence alone NEVER verifies runtime CUDA/OptiX.
    assert report.cycles.runtime_cuda_verified is False
    assert report.cycles.runtime_optix_verified is False
    assert report.cycles.readiness_status == "ready"
    assert report.cycles.estimated_concurrent_cycles_seats == (20480 - 1024) // 4096
    assert isinstance(report.to_dict(), dict)


def test_dynamic_seat_headroom_no_invented_cap() -> None:
    high_vram_csv = "0, NVIDIA H200, 143771, 140000, 3771, 0, 30, 9.0, 560.94\n"
    proc = subprocess.CompletedProcess(
        args=["nvidia-smi"],
        returncode=0,
        stdout=high_vram_csv,
        stderr="",
    )
    with (
        patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value="nvidia-smi"),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.subprocess.run", return_value=proc),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.shutil.which", return_value=None),
    ):
        report_small = probe_gpu_cycles_readiness(per_seat_vram_mb=2048, reserve_vram_mb=1024)
        report_large = probe_gpu_cycles_readiness(per_seat_vram_mb=8192, reserve_vram_mb=4096)

    assert report_small.cycles.estimated_concurrent_cycles_seats == (140000 - 1024) // 2048
    assert report_large.cycles.estimated_concurrent_cycles_seats == (140000 - 4096) // 8192
    assert report_small.cycles.estimated_concurrent_cycles_seats > 50


def test_low_vram_degraded_status() -> None:
    proc = subprocess.CompletedProcess(
        args=["nvidia-smi"],
        returncode=0,
        stdout=_LOW_VRAM_CSV,
        stderr="",
    )
    with (
        patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value="nvidia-smi"),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.subprocess.run", return_value=proc),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.shutil.which", return_value=None),
    ):
        report = probe_gpu_cycles_readiness(per_seat_vram_mb=4096, reserve_vram_mb=1024)

    assert report.driver_detected is True
    assert report.cycles.readiness_status == "degraded"
    assert report.cycles.estimated_concurrent_cycles_seats == 0


def test_missing_nvidia_smi_cpu_only() -> None:
    with (
        patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value=None),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.shutil.which", return_value=None),
    ):
        report = probe_gpu_cycles_readiness()

    assert report.driver_detected is False
    assert report.nvidia_smi_path is None
    assert report.cycles.readiness_status == "cpu_only"
    assert report.cycles.estimated_concurrent_cycles_seats == 0
    assert report.error is None


def test_malformed_csv_timeout_and_nonzero_exit_resilience() -> None:
    bad_csv_proc = subprocess.CompletedProcess(
        args=["nvidia-smi"],
        returncode=0,
        stdout="not,enough,cols\nbad_idx,GPU,100,50,50,1,40,8.9,560.0\n",
        stderr="",
    )
    with (
        patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value="nvidia-smi"),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.subprocess.run", return_value=bad_csv_proc),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.shutil.which", return_value=None),
    ):
        r_bad = probe_gpu_cycles_readiness()
    assert r_bad.driver_detected is False
    assert r_bad.cycles.readiness_status == "cpu_only"
    assert len(r_bad.warnings) == 2

    with (
        patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value="nvidia-smi"),
        patch(
            "fractalpus.hardware.gpu_cycles_readiness_probe.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="nvidia-smi", timeout=5.0),
        ),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.shutil.which", return_value=None),
    ):
        r_timeout = probe_gpu_cycles_readiness()
    assert r_timeout.driver_detected is False
    assert r_timeout.cycles.readiness_status == "cpu_only"
    assert r_timeout.error is not None and "TimeoutExpired" in r_timeout.error

    nz_proc = subprocess.CompletedProcess(
        args=["nvidia-smi"],
        returncode=1,
        stdout="",
        stderr="NVIDIA-SMI has failed",
    )
    with (
        patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value="nvidia-smi"),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.subprocess.run", return_value=nz_proc),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.shutil.which", return_value=None),
    ):
        r_nz = probe_gpu_cycles_readiness()
    assert r_nz.driver_detected is False
    assert r_nz.cycles.readiness_status == "cpu_only"
    assert r_nz.error == "NVIDIA-SMI has failed"


def test_blender_detection_read_only(tmp_path: Path) -> None:
    fake_blender = tmp_path / "blender.exe"
    fake_blender.write_text("", encoding="utf-8")

    with (
        patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value=None),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.subprocess.run") as mock_run,
    ):
        report_explicit = probe_gpu_cycles_readiness(blender_path=fake_blender)
    assert report_explicit.blender_available is True
    assert report_explicit.blender_path == str(fake_blender)
    mock_run.assert_not_called()

    with (
        patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value=None),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.shutil.which", return_value="blender"),
        patch("fractalpus.hardware.gpu_cycles_readiness_probe.subprocess.run") as mock_run,
    ):
        report_which = probe_gpu_cycles_readiness()
    assert report_which.blender_available is True
    assert report_which.blender_path == "blender"
    mock_run.assert_not_called()


def test_canon_law_1_no_bpy_or_headless_blender() -> None:
    src_path = Path("fractalpus/hardware/gpu_cycles_readiness_probe.py")
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    module_doc = ast.get_docstring(tree, clean=False)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "bpy" and not alias.name.startswith("bpy.")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module != "bpy" and not node.module.startswith("bpy.")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value != module_doc
        ):
            assert "--background" not in node.value


def test_accelerator_probe_wiring_roundtrip() -> None:
    assert "probe_gpu_cycles_readiness" in accelerator_probe.__all__
    with patch("fractalpus.hardware.gpu_cycles_readiness_probe._find_nvidia_smi", return_value=None):
        report = accelerator_probe.probe_gpu_cycles_readiness()
    assert report.schema_version == GPU_CYCLES_READINESS_SCHEMA
    assert report.cycles.readiness_status == "cpu_only"
