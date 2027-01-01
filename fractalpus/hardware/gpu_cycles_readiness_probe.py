"""Read-only GPU / CUDA / OptiX / VRAM readiness probe for Blender Cycles sessions.

Canon Law 1 strict:
- Read-only hardware discovery only.
- ZERO ``bpy`` imports, ZERO ``blender --background`` / scene-mutation bypasses.
- Pure Python stdlib dependencies only (plus ``fractalpus.subprocess_utils``).
- Zero invented concurrency caps (no ``MAX_SEATS`` / ``HARD_CAP_*``).

Honesty Ladder invariants:
- Driver presence via ``nvidia-smi`` NEVER claims ``runtime_cuda_verified=True``
  or ``runtime_optix_verified=True`` without explicit runtime evidence.
- Missing ``nvidia-smi``, malformed CSV, timeouts, non-zero exit codes, and
  non-NVIDIA hosts return honest structured reports without raising.
"""

from __future__ import annotations

import csv
import io
import math
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.hardware.accelerator_probe import _find_nvidia_smi
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

GPU_CYCLES_READINESS_SCHEMA = "GpuCyclesReadinessReportV1"

_NVIDIA_SMI_QUERY = (
    "--query-gpu=index,name,memory.total,memory.free,memory.used,"
    "utilization.gpu,temperature.gpu,compute_cap,driver_version"
)


@dataclass
class GpuVramTelemetry:
    index: int
    name: str
    total_vram_mb: int | None = None
    free_vram_mb: int | None = None
    used_vram_mb: int | None = None
    utilization_pct: float | None = None
    temperature_c: float | None = None
    compute_capability: str | None = None
    driver_version: str | None = None
    vram_headroom_ratio: float | None = None


@dataclass
class CyclesDeviceReadiness:
    cuda_eligible: bool = False
    optix_eligible: bool = False
    runtime_cuda_verified: bool = False
    runtime_optix_verified: bool = False
    readiness_status: str = "cpu_only"
    estimated_concurrent_cycles_seats: int = 0
    per_seat_vram_mb: int = 4096
    reserve_vram_mb: int = 1024
    best_gpu_index: int | None = None
    best_free_vram_mb: int | None = None
    best_vram_headroom_ratio: float | None = None


@dataclass
class GpuCyclesReadinessReport:
    schema_version: str = GPU_CYCLES_READINESS_SCHEMA
    nvidia_smi_path: str | None = None
    driver_detected: bool = False
    blender_available: bool = False
    blender_path: str | None = None
    gpus: list[GpuVramTelemetry] = field(default_factory=list)
    cycles: CyclesDeviceReadiness = field(default_factory=CyclesDeviceReadiness)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"n/a", "[n/a]", "[not supported]", "unknown"}:
        return None
    try:
        val = float(cleaned)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


def _parse_non_negative_int(raw: str | None) -> int | None:
    val = _parse_float(raw)
    if val is None or val < 0.0:
        return None
    return int(val)


def _parse_compute_capability(raw: str | None) -> tuple[int, int] | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or "." not in cleaned:
        return None
    major_s, minor_s = cleaned.split(".", 1)
    if not (major_s.isdigit() and minor_s.isdigit()):
        return None
    return (int(major_s), int(minor_s))


def _detect_blender_executable(
    *,
    blender_path: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str | None]:
    """Detect Blender executable read-only without launching it."""
    if blender_path is not None:
        candidate = Path(blender_path)
        if candidate.is_file():
            return True, str(candidate)
        return False, None
    env_map = os.environ if env is None else env
    found = shutil.which("blender", path=env_map.get("PATH"))
    if found:
        return True, found
    return False, None


def _parse_nvidia_smi_csv(stdout: str) -> tuple[list[GpuVramTelemetry], list[str]]:
    gpus: list[GpuVramTelemetry] = []
    warnings: list[str] = []
    reader = csv.reader(io.StringIO(stdout or ""))
    for row_num, row in enumerate(reader, start=1):
        if not row or not any(cell.strip() for cell in row):
            continue
        if len(row) < 9:
            warnings.append(f"malformed nvidia-smi CSV row {row_num}: expected 9 columns, got {len(row)}")
            continue
        idx = _parse_non_negative_int(row[0])
        if idx is None:
            warnings.append(f"malformed nvidia-smi CSV row {row_num}: invalid GPU index {row[0]!r}")
            continue
        name = row[1].strip() or "Unknown NVIDIA GPU"
        total_mb = _parse_non_negative_int(row[2])
        free_mb = _parse_non_negative_int(row[3])
        used_mb = _parse_non_negative_int(row[4])
        util_pct = _parse_float(row[5])
        temp_c = _parse_float(row[6])
        cap_raw = row[7].strip() or None
        driver_ver = row[8].strip() or None

        headroom: float | None = None
        if total_mb is not None and total_mb > 0 and free_mb is not None:
            headroom = round(min(1.0, max(0.0, free_mb / total_mb)), 4)

        gpus.append(
            GpuVramTelemetry(
                index=idx,
                name=name,
                total_vram_mb=total_mb,
                free_vram_mb=free_mb,
                used_vram_mb=used_mb,
                utilization_pct=util_pct,
                temperature_c=temp_c,
                compute_capability=cap_raw,
                driver_version=driver_ver,
                vram_headroom_ratio=headroom,
            )
        )
    return gpus, warnings


def _classify_cycles_readiness(
    gpus: list[GpuVramTelemetry],
    *,
    per_seat_vram_mb: int,
    reserve_vram_mb: int,
) -> CyclesDeviceReadiness:
    safe_per_seat = max(1, int(per_seat_vram_mb))
    safe_reserve = max(0, int(reserve_vram_mb))

    if not gpus:
        return CyclesDeviceReadiness(
            cuda_eligible=False,
            optix_eligible=False,
            runtime_cuda_verified=False,
            runtime_optix_verified=False,
            readiness_status="cpu_only",
            estimated_concurrent_cycles_seats=0,
            per_seat_vram_mb=safe_per_seat,
            reserve_vram_mb=safe_reserve,
        )

    best_gpu = max(gpus, key=lambda g: (g.free_vram_mb or 0, g.total_vram_mb or 0))
    best_free = best_gpu.free_vram_mb
    best_headroom = best_gpu.vram_headroom_ratio

    cuda_eligible = False
    optix_eligible = False
    for gpu in gpus:
        cap = _parse_compute_capability(gpu.compute_capability)
        if cap is not None:
            if cap >= (5, 0):
                cuda_eligible = True
            if cap >= (7, 5):
                optix_eligible = True
        else:
            # Conservative: unknown compute capability does not imply OptiX.
            cuda_eligible = True

    seats = 0
    if best_free is not None:
        usable_mb = max(0, best_free - safe_reserve)
        seats = usable_mb // safe_per_seat

    status = "ready" if seats >= 1 else "degraded"

    return CyclesDeviceReadiness(
        cuda_eligible=cuda_eligible,
        optix_eligible=optix_eligible,
        # Honesty Ladder: driver presence alone NEVER verifies runtime CUDA/OptiX.
        runtime_cuda_verified=False,
        runtime_optix_verified=False,
        readiness_status=status,
        estimated_concurrent_cycles_seats=seats,
        per_seat_vram_mb=safe_per_seat,
        reserve_vram_mb=safe_reserve,
        best_gpu_index=best_gpu.index,
        best_free_vram_mb=best_free,
        best_vram_headroom_ratio=best_headroom,
    )


def probe_gpu_cycles_readiness(
    *,
    per_seat_vram_mb: int = 4096,
    reserve_vram_mb: int = 1024,
    blender_path: str | os.PathLike[str] | None = None,
    timeout_s: float = 5.0,
    env: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
) -> GpuCyclesReadinessReport:
    """Probe GPU / CUDA / OptiX / VRAM readiness for Blender Cycles sessions.

    Read-only: queries ``nvidia-smi`` and checks Blender executable presence
    without launching Blender or importing ``bpy``.
    """
    blender_available, resolved_blender = _detect_blender_executable(
        blender_path=blender_path,
        env=env,
    )
    nvidia_smi = _find_nvidia_smi(env=env, is_windows=is_windows)
    empty_cycles = _classify_cycles_readiness(
        [],
        per_seat_vram_mb=per_seat_vram_mb,
        reserve_vram_mb=reserve_vram_mb,
    )

    if not nvidia_smi:
        return GpuCyclesReadinessReport(
            nvidia_smi_path=None,
            driver_detected=False,
            blender_available=blender_available,
            blender_path=resolved_blender,
            gpus=[],
            cycles=empty_cycles,
            warnings=["nvidia-smi not found; reporting cpu_only readiness"],
            error=None,
        )

    try:
        proc = subprocess.run(
            [nvidia_smi, _NVIDIA_SMI_QUERY, "--format=csv,noheader,nounits"],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            shell=False,
            env=dict(env) if env is not None else None,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return GpuCyclesReadinessReport(
            nvidia_smi_path=nvidia_smi,
            driver_detected=False,
            blender_available=blender_available,
            blender_path=resolved_blender,
            gpus=[],
            cycles=empty_cycles,
            warnings=["nvidia-smi invocation failed; reporting cpu_only readiness"],
            error=f"{type(exc).__name__}: {exc}",
        )

    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return GpuCyclesReadinessReport(
            nvidia_smi_path=nvidia_smi,
            driver_detected=False,
            blender_available=blender_available,
            blender_path=resolved_blender,
            gpus=[],
            cycles=empty_cycles,
            warnings=["nvidia-smi returned non-zero exit code; reporting cpu_only readiness"],
            error=err_text,
        )

    gpus, parse_warnings = _parse_nvidia_smi_csv(proc.stdout or "")
    cycles = _classify_cycles_readiness(
        gpus,
        per_seat_vram_mb=per_seat_vram_mb,
        reserve_vram_mb=reserve_vram_mb,
    )
    return GpuCyclesReadinessReport(
        nvidia_smi_path=nvidia_smi,
        driver_detected=len(gpus) > 0,
        blender_available=blender_available,
        blender_path=resolved_blender,
        gpus=gpus,
        cycles=cycles,
        warnings=parse_warnings,
        error=None,
    )


__all__ = [
    "GPU_CYCLES_READINESS_SCHEMA",
    "CyclesDeviceReadiness",
    "GpuCyclesReadinessReport",
    "GpuVramTelemetry",
    "probe_gpu_cycles_readiness",
]
