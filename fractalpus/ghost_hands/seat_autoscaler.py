"""Hardware-aware adaptive seat autoscaler for Ghost Hands.

Computes target concurrent seat counts directly from live host RAM, CPU,
optional GPU VRAM/temperature telemetry, and API 429 / Retry-After signals.
Scaling is proportional to real host headroom with no artificial upper ceiling.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fractalpus.ghost_hands.aimd_governor import (
    AimdConcurrencyGovernor,
    AimdDecision,
    HostTelemetry,
    probe_host_telemetry,
)
from fractalpus.vitals.common import windows_silent_subprocess_kwargs

_LOG = logging.getLogger(__name__)

_NVIDIA_SMI_CMD: tuple[str, ...] = (
    "nvidia-smi",
    "--query-gpu=memory.free,memory.total,temperature.gpu",
    "--format=csv,noheader,nounits",
)


@dataclass(frozen=True)
class SeatProfile:
    """Per-seat resource footprint for a Ghost Hands workload class."""

    name: str
    ram_mb_per_seat: float
    cpu_cores_per_seat: float
    gpu_vram_mb_per_seat: float
    uses_gpu_when_available: bool

    def to_host_telemetry(self) -> HostTelemetry:
        """Convert to a unified HostTelemetry snapshot for AimdConcurrencyGovernor."""
        return HostTelemetry(
            free_ram_mb=self.free_ram_mb,
            total_ram_mb=self.total_ram_mb,
            cpu_percent=self.cpu_percent,
            timestamp=self.timestamp,
            source=self.source,
            free_vram_mb=self.gpu.free_vram_mb,
            total_vram_mb=self.gpu.total_vram_mb,
            gpu_temp_c=self.gpu.gpu_temp_c,
            cuda_available=self.gpu.cuda_available,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ram_mb_per_seat": self.ram_mb_per_seat,
            "cpu_cores_per_seat": self.cpu_cores_per_seat,
            "gpu_vram_mb_per_seat": self.gpu_vram_mb_per_seat,
            "uses_gpu_when_available": self.uses_gpu_when_available,
        }


SEAT_PROFILES: dict[str, SeatProfile] = {
    "browser": SeatProfile(
        name="browser",
        ram_mb_per_seat=1024.0,
        cpu_cores_per_seat=0.5,
        gpu_vram_mb_per_seat=0.0,
        uses_gpu_when_available=False,
    ),
    "creative_3d": SeatProfile(
        name="creative_3d",
        ram_mb_per_seat=4096.0,
        cpu_cores_per_seat=2.0,
        gpu_vram_mb_per_seat=2048.0,
        uses_gpu_when_available=True,
    ),
    "audio_daw": SeatProfile(
        name="audio_daw",
        ram_mb_per_seat=2048.0,
        cpu_cores_per_seat=1.5,
        gpu_vram_mb_per_seat=0.0,
        uses_gpu_when_available=False,
    ),
    "mixed": SeatProfile(
        name="mixed",
        ram_mb_per_seat=2048.0,
        cpu_cores_per_seat=1.0,
        gpu_vram_mb_per_seat=512.0,
        uses_gpu_when_available=True,
    ),
}


@dataclass(frozen=True)
class GpuTelemetry:
    """Honest GPU/CUDA probe snapshot."""

    cuda_available: bool
    gpu_probe_status: str
    gpu_probe_error: str | None = None
    free_vram_mb: float | None = None
    total_vram_mb: float | None = None
    gpu_temp_c: float | None = None
    gpu_count: int = 0

    def to_host_telemetry(self) -> HostTelemetry:
        """Convert to a unified HostTelemetry snapshot for AimdConcurrencyGovernor."""
        return HostTelemetry(
            free_ram_mb=self.free_ram_mb,
            total_ram_mb=self.total_ram_mb,
            cpu_percent=self.cpu_percent,
            timestamp=self.timestamp,
            source=self.source,
            free_vram_mb=self.gpu.free_vram_mb,
            total_vram_mb=self.gpu.total_vram_mb,
            gpu_temp_c=self.gpu.gpu_temp_c,
            cuda_available=self.gpu.cuda_available,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cuda_available": self.cuda_available,
            "gpu_probe_status": self.gpu_probe_status,
            "gpu_probe_error": self.gpu_probe_error,
            "free_vram_mb": self.free_vram_mb,
            "total_vram_mb": self.total_vram_mb,
            "gpu_temp_c": self.gpu_temp_c,
            "gpu_count": self.gpu_count,
        }


@dataclass(frozen=True)
class SeatHostTelemetry:
    """Cross-platform host RAM, CPU, and GPU telemetry snapshot."""

    free_ram_mb: float
    total_ram_mb: float
    cpu_cores: int
    cpu_percent: float
    gpu: GpuTelemetry
    timestamp: float
    source: str

    def to_host_telemetry(self) -> HostTelemetry:
        """Convert to a unified HostTelemetry snapshot for AimdConcurrencyGovernor."""
        return HostTelemetry(
            free_ram_mb=self.free_ram_mb,
            total_ram_mb=self.total_ram_mb,
            cpu_percent=self.cpu_percent,
            timestamp=self.timestamp,
            source=self.source,
            free_vram_mb=self.gpu.free_vram_mb,
            total_vram_mb=self.gpu.total_vram_mb,
            gpu_temp_c=self.gpu.gpu_temp_c,
            cuda_available=self.gpu.cuda_available,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "free_ram_mb": self.free_ram_mb,
            "total_ram_mb": self.total_ram_mb,
            "cpu_cores": self.cpu_cores,
            "cpu_percent": self.cpu_percent,
            "gpu": self.gpu.to_dict(),
            "timestamp": self.timestamp,
            "source": self.source,
        }


@dataclass(frozen=True)
class ScalingDecision:
    """Autoscaling recommendation with full telemetry and constraint receipts."""

    seat_profile: str
    current_seats: int
    target_seats: int
    scale_delta: int
    action: str
    binding_constraint: str
    reason: str
    retry_after_seconds: float | None
    api_429_count: int
    telemetry: SeatHostTelemetry
    ram_seat_capacity: int
    cpu_seat_capacity: int
    gpu_vram_seat_capacity: int | None

    def to_host_telemetry(self) -> HostTelemetry:
        """Convert to a unified HostTelemetry snapshot for AimdConcurrencyGovernor."""
        return HostTelemetry(
            free_ram_mb=self.free_ram_mb,
            total_ram_mb=self.total_ram_mb,
            cpu_percent=self.cpu_percent,
            timestamp=self.timestamp,
            source=self.source,
            free_vram_mb=self.gpu.free_vram_mb,
            total_vram_mb=self.gpu.total_vram_mb,
            gpu_temp_c=self.gpu.gpu_temp_c,
            cuda_available=self.gpu.cuda_available,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_profile": self.seat_profile,
            "current_seats": self.current_seats,
            "target_seats": self.target_seats,
            "scale_delta": self.scale_delta,
            "action": self.action,
            "binding_constraint": self.binding_constraint,
            "reason": self.reason,
            "retry_after_seconds": self.retry_after_seconds,
            "api_429_count": self.api_429_count,
            "telemetry": self.telemetry.to_dict(),
            "ram_seat_capacity": self.ram_seat_capacity,
            "cpu_seat_capacity": self.cpu_seat_capacity,
            "gpu_vram_seat_capacity": self.gpu_vram_seat_capacity,
        }

    def format_summary(self) -> str:
        return format_headroom_summary(self)


def _normalize_runner_result(result: Any) -> tuple[int, str, str]:
    """Normalize subprocess.CompletedProcess or (returncode, stdout, stderr) tuples."""
    if isinstance(result, subprocess.CompletedProcess):
        return (
            int(result.returncode),
            str(result.stdout or ""),
            str(result.stderr or ""),
        )
    if isinstance(result, tuple) and len(result) == 3:
        return (int(result[0]), str(result[1] or ""), str(result[2] or ""))
    if hasattr(result, "returncode"):
        return (
            int(result.returncode),
            str(getattr(result, "stdout", "") or ""),
            str(getattr(result, "stderr", "") or ""),
        )
    raise TypeError(f"Unsupported nvidia-smi runner result type: {type(result).__name__}")


def probe_gpu_telemetry(
    nvidia_smi_runner: Callable[..., Any] | None = None,
    timeout_seconds: float = 3.0,
) -> GpuTelemetry:
    """Probe NVIDIA GPU VRAM and temperature via ``nvidia-smi``.

    Honest CUDA reporting: never reports ``cuda_available=True`` when
    ``nvidia-smi`` is missing, times out, exits non-zero, or returns
    unparseable output.
    """
    cmd = list(_NVIDIA_SMI_CMD)
    try:
        if nvidia_smi_runner is None:
            raw = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        else:
            raw = nvidia_smi_runner(cmd, timeout_seconds)
    except FileNotFoundError:
        return GpuTelemetry(
            cuda_available=False,
            gpu_probe_status="unavailable",
            gpu_probe_error="nvidia-smi not found on PATH",
        )
    except subprocess.TimeoutExpired:
        return GpuTelemetry(
            cuda_available=False,
            gpu_probe_status="error",
            gpu_probe_error=f"nvidia-smi timed out after {timeout_seconds}s",
        )
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        return GpuTelemetry(
            cuda_available=False,
            gpu_probe_status="error",
            gpu_probe_error=f"nvidia-smi invocation failed: {exc}",
        )

    try:
        returncode, stdout, stderr = _normalize_runner_result(raw)
    except TypeError as exc:
        return GpuTelemetry(
            cuda_available=False,
            gpu_probe_status="error",
            gpu_probe_error=str(exc),
        )

    if returncode != 0:
        detail = stderr.strip() or stdout.strip() or f"exit code {returncode}"
        return GpuTelemetry(
            cuda_available=False,
            gpu_probe_status="error",
            gpu_probe_error=f"nvidia-smi failed (rc={returncode}): {detail}",
        )

    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        return GpuTelemetry(
            cuda_available=False,
            gpu_probe_status="error",
            gpu_probe_error="nvidia-smi returned empty output",
        )

    total_free_vram = 0.0
    total_vram = 0.0
    hottest_temp: float | None = None
    gpu_count = 0

    for line in lines:
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 3:
            return GpuTelemetry(
                cuda_available=False,
                gpu_probe_status="error",
                gpu_probe_error=f"unparseable nvidia-smi row: {line!r}",
            )
        try:
            free_mb = float(parts[0])
            total_mb = float(parts[1])
            temp_c = float(parts[2])
        except ValueError:
            return GpuTelemetry(
                cuda_available=False,
                gpu_probe_status="error",
                gpu_probe_error=f"non-numeric nvidia-smi values: {line!r}",
            )
        if free_mb < 0.0 or total_mb <= 0.0:
            return GpuTelemetry(
                cuda_available=False,
                gpu_probe_status="error",
                gpu_probe_error=f"invalid nvidia-smi memory values: {line!r}",
            )
        total_free_vram += free_mb
        total_vram += total_mb
        hottest_temp = temp_c if hottest_temp is None else max(hottest_temp, temp_c)
        gpu_count += 1

    return GpuTelemetry(
        cuda_available=True,
        gpu_probe_status="ok",
        gpu_probe_error=None,
        free_vram_mb=total_free_vram,
        total_vram_mb=total_vram,
        gpu_temp_c=hottest_temp,
        gpu_count=gpu_count,
    )


def _probe_macos_memory() -> tuple[float, float] | None:
    """Fallback macOS memory probe via ``sysctl`` and ``vm_stat``."""
    if sys.platform != "darwin":
        return None
    try:
        total_proc = subprocess.run(
            ["sysctl", "-n", "hw.memsize"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if total_proc.returncode != 0:
            return None
        total_bytes = float(total_proc.stdout.strip())
        vm_proc = subprocess.run(
            ["vm_stat"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if vm_proc.returncode != 0:
            return None
        page_size = 4096.0
        free_pages = 0.0
        for line in vm_proc.stdout.splitlines():
            if "page size of" in line:
                tokens = line.split()
                for idx, tok in enumerate(tokens):
                    if tok == "of" and idx + 1 < len(tokens):
                        try:
                            page_size = float(tokens[idx + 1])
                        except ValueError:
                            pass
            elif line.startswith(("Pages free:", "Pages inactive:", "Pages speculative:")):
                value_str = line.split(":", 1)[1].strip().rstrip(".")
                try:
                    free_pages += float(value_str)
                except ValueError:
                    pass
        bytes_per_mb = 1024.0 * 1024.0
        return ((free_pages * page_size) / bytes_per_mb, total_bytes / bytes_per_mb)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def probe_seat_host_telemetry(
    clock: Callable[[], float] | None = None,
    nvidia_smi_runner: Callable[..., Any] | None = None,
) -> SeatHostTelemetry:
    """Probe cross-platform host RAM, CPU cores/load, and GPU telemetry."""
    base = probe_host_telemetry(clock=clock)
    free_ram_mb = base.free_ram_mb
    total_ram_mb = base.total_ram_mb
    source = base.source

    if source == "stdlib_fallback" and sys.platform == "darwin":
        mac_mem = _probe_macos_memory()
        if mac_mem is not None:
            free_ram_mb, total_ram_mb = mac_mem
            source = "macos_sysctl"

    cpu_cores = max(1, os.cpu_count() or 1)
    gpu = probe_gpu_telemetry(nvidia_smi_runner=nvidia_smi_runner)
    return SeatHostTelemetry(
        free_ram_mb=max(0.0, free_ram_mb),
        total_ram_mb=max(0.0, total_ram_mb),
        cpu_cores=cpu_cores,
        cpu_percent=max(0.0, min(100.0, base.cpu_percent)),
        gpu=gpu,
        timestamp=base.timestamp,
        source=source,
    )


class SeatAutoScaler:
    """Hardware-aware adaptive seat autoscaler with no artificial upper ceiling."""

    def __init__(
        self,
        *,
        thermal_throttle_c: float = 83.0,
        thermal_critical_c: float = 90.0,
        ram_reserve_mb: float = 1024.0,
        cpu_reserve_fraction: float = 0.15,
        backoff_factor: float = 0.5,
        telemetry_probe: Callable[[], SeatHostTelemetry] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if thermal_throttle_c > thermal_critical_c:
            raise ValueError("thermal_throttle_c must be <= thermal_critical_c")
        if ram_reserve_mb < 0.0:
            raise ValueError("ram_reserve_mb must be >= 0")
        if not (0.0 <= cpu_reserve_fraction < 1.0):
            raise ValueError("cpu_reserve_fraction must be in [0.0, 1.0)")
        if not (0.0 < backoff_factor < 1.0):
            raise ValueError("backoff_factor must be strictly between 0 and 1")

        self._thermal_throttle_c = float(thermal_throttle_c)
        self._thermal_critical_c = float(thermal_critical_c)
        self._ram_reserve_mb = float(ram_reserve_mb)
        self._cpu_reserve_fraction = float(cpu_reserve_fraction)
        self._backoff_factor = float(backoff_factor)
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._telemetry_probe: Callable[[], SeatHostTelemetry] = (
            telemetry_probe
            if telemetry_probe is not None
            else (lambda: probe_seat_host_telemetry(clock=self._clock))
        )

    def evaluate(
        self,
        *,
        seat_profile: str = "browser",
        current_seats: int = 1,
        retry_after_seconds: float | None = None,
        api_429_count: int = 0,
        telemetry: SeatHostTelemetry | None = None,
    ) -> ScalingDecision:
        """Evaluate host headroom, thermal state, and 429 pressure to size seats."""
        if seat_profile not in SEAT_PROFILES:
            valid = ", ".join(sorted(SEAT_PROFILES))
            raise ValueError(f"Unknown seat_profile {seat_profile!r}; expected one of: {valid}")
        if current_seats < 0:
            raise ValueError("current_seats must be >= 0")
        if api_429_count < 0:
            raise ValueError("api_429_count must be >= 0")
        if retry_after_seconds is not None and retry_after_seconds < 0.0:
            raise ValueError("retry_after_seconds must be >= 0")

        profile = SEAT_PROFILES[seat_profile]
        snap = telemetry if telemetry is not None else self._telemetry_probe()

        usable_ram_mb = max(0.0, snap.free_ram_mb - self._ram_reserve_mb)
        ram_seat_capacity = int(usable_ram_mb // profile.ram_mb_per_seat)

        available_cpu_fraction = max(
            0.0,
            1.0 - (snap.cpu_percent / 100.0) - self._cpu_reserve_fraction,
        )
        available_cpu_cores = float(snap.cpu_cores) * available_cpu_fraction
        cpu_seat_capacity = int(available_cpu_cores // profile.cpu_cores_per_seat)

        gpu_vram_seat_capacity: int | None = None
        if (
            profile.uses_gpu_when_available
            and profile.gpu_vram_mb_per_seat > 0.0
            and snap.gpu.cuda_available
            and snap.gpu.free_vram_mb is not None
        ):
            gpu_vram_seat_capacity = int(
                max(0.0, snap.gpu.free_vram_mb) // profile.gpu_vram_mb_per_seat
            )

        candidates: list[tuple[str, int]] = [
            ("ram", ram_seat_capacity),
            ("cpu", cpu_seat_capacity),
        ]
        if gpu_vram_seat_capacity is not None:
            candidates.append(("gpu_vram", gpu_vram_seat_capacity))

        min_capacity = min(cap for _, cap in candidates)
        headroom_target = max(1, min_capacity) if current_seats >= 1 else min_capacity
        resource_binding = next(name for name, cap in candidates if cap == min_capacity)

        # 1. Thermal throttling takes precedence for hardware safety.
        gpu_temp = snap.gpu.gpu_temp_c
        if gpu_temp is not None and gpu_temp >= self._thermal_throttle_c:
            if gpu_temp >= self._thermal_critical_c:
                reduced = max(1, int(current_seats * self._backoff_factor))
                target_seats = min(reduced, headroom_target) if current_seats >= 1 else 0
                reason = (
                    f"GPU temperature {gpu_temp:.1f}C >= critical threshold "
                    f"{self._thermal_critical_c:.1f}C; scaling down to {target_seats} seat(s)."
                )
            else:
                reduced = max(1, int(current_seats * self._backoff_factor))
                target_seats = min(reduced, current_seats, headroom_target) if current_seats >= 1 else 0
                reason = (
                    f"GPU temperature {gpu_temp:.1f}C >= throttle threshold "
                    f"{self._thermal_throttle_c:.1f}C; throttling to {target_seats} seat(s)."
                )
            return ScalingDecision(
                seat_profile=seat_profile,
                current_seats=current_seats,
                target_seats=target_seats,
                scale_delta=target_seats - current_seats,
                action="thermal_throttle",
                binding_constraint="thermal",
                reason=reason,
                retry_after_seconds=retry_after_seconds,
                api_429_count=api_429_count,
                telemetry=snap,
                ram_seat_capacity=ram_seat_capacity,
                cpu_seat_capacity=cpu_seat_capacity,
                gpu_vram_seat_capacity=gpu_vram_seat_capacity,
            )

        # 2. API 429 / Retry-After multiplicative backoff.
        if api_429_count > 0 or (retry_after_seconds is not None and retry_after_seconds > 0.0):
            exponent = max(1, api_429_count)
            reduced = max(1, int(current_seats * (self._backoff_factor**exponent)))
            target_seats = min(reduced, headroom_target) if current_seats >= 1 else 0
            retry_note = (
                f", retry_after={retry_after_seconds:.1f}s"
                if retry_after_seconds is not None
                else ""
            )
            reason = (
                f"API 429 rate-limit pressure (count={api_429_count}{retry_note}); "
                f"backing off from {current_seats} to {target_seats} seat(s)."
            )
            return ScalingDecision(
                seat_profile=seat_profile,
                current_seats=current_seats,
                target_seats=target_seats,
                scale_delta=target_seats - current_seats,
                action="rate_limit_backoff",
                binding_constraint="api_429",
                reason=reason,
                retry_after_seconds=retry_after_seconds,
                api_429_count=api_429_count,
                telemetry=snap,
                ram_seat_capacity=ram_seat_capacity,
                cpu_seat_capacity=cpu_seat_capacity,
                gpu_vram_seat_capacity=gpu_vram_seat_capacity,
            )

        # 3. Normal host-headroom proportional scaling.
        target_seats = headroom_target
        scale_delta = target_seats - current_seats
        if scale_delta > 0:
            action = "scale_up"
            reason = (
                f"Host headroom supports {target_seats} {seat_profile} seat(s) "
                f"(+{scale_delta}); binding constraint: {resource_binding}."
            )
        elif scale_delta < 0:
            action = "scale_down"
            reason = (
                f"Host headroom supports {target_seats} {seat_profile} seat(s) "
                f"({scale_delta}); binding constraint: {resource_binding}."
            )
        else:
            action = "hold"
            reason = (
                f"Holding at {target_seats} {seat_profile} seat(s); "
                f"binding constraint: {resource_binding}."
            )

        return ScalingDecision(
            seat_profile=seat_profile,
            current_seats=current_seats,
            target_seats=target_seats,
            scale_delta=scale_delta,
            action=action,
            binding_constraint=resource_binding,
            reason=reason,
            retry_after_seconds=retry_after_seconds,
            api_429_count=api_429_count,
            telemetry=snap,
            ram_seat_capacity=ram_seat_capacity,
            cpu_seat_capacity=cpu_seat_capacity,
            gpu_vram_seat_capacity=gpu_vram_seat_capacity,
        )

    def step_aimd(
        self,
        *,
        governor: AimdConcurrencyGovernor,
        seat_profile: str = "browser",
        current_seats: int = 1,
        retry_after_seconds: float | None = None,
        api_429_count: int = 0,
        telemetry: SeatHostTelemetry | None = None,
        provision_seat: Callable[[int], Any] | None = None,
        release_seat: Callable[[int], Any] | None = None,
    ) -> AimdSeatStepReceipt:
        """Execute one closed-loop AIMD + hardware headroom step and reconcile seats."""
        snap = telemetry if telemetry is not None else self._telemetry_probe()
        scaling_decision = self.evaluate(
            seat_profile=seat_profile,
            current_seats=current_seats,
            retry_after_seconds=retry_after_seconds,
            api_429_count=api_429_count,
            telemetry=snap,
        )
        host_tel = snap.to_host_telemetry()
        if api_429_count > 0 or (retry_after_seconds is not None and retry_after_seconds > 0.0):
            aimd_decision = governor.record_http_429(
                retry_after_seconds=retry_after_seconds if retry_after_seconds is not None else 5.0,
                telemetry=host_tel,
            )
        else:
            aimd_decision = governor.evaluate(telemetry=host_tel)

        if aimd_decision.action == "hold":
            desired_seats = max(1, min(current_seats, scaling_decision.target_seats))
        else:
            desired_seats = max(1, min(aimd_decision.new_concurrency, scaling_decision.target_seats))

        active_seats, provisioned, released = reconcile_seats(
            current_seats=current_seats,
            target_seats=desired_seats,
            provision_seat=provision_seat,
            release_seat=release_seat,
        )
        return AimdSeatStepReceipt(
            seat_profile=seat_profile,
            previous_active_seats=current_seats,
            active_seats=active_seats,
            desired_seats=desired_seats,
            provisioned_seats=provisioned,
            released_seats=released,
            scaling_decision=scaling_decision,
            aimd_decision=aimd_decision,
            timestamp=float(self._clock()),
        )


@dataclass(frozen=True)
class AimdSeatStepReceipt:
    """Closed-loop receipt combining hardware headroom, AIMD state, and seat reconciliation."""

    seat_profile: str
    previous_active_seats: int
    active_seats: int
    desired_seats: int
    provisioned_seats: int
    released_seats: int
    scaling_decision: ScalingDecision
    aimd_decision: AimdDecision
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_profile": self.seat_profile,
            "previous_active_seats": self.previous_active_seats,
            "active_seats": self.active_seats,
            "desired_seats": self.desired_seats,
            "provisioned_seats": self.provisioned_seats,
            "released_seats": self.released_seats,
            "scaling_decision": self.scaling_decision.to_dict(),
            "aimd_decision": self.aimd_decision.to_dict(),
            "timestamp": self.timestamp,
        }


def reconcile_seats(
    *,
    current_seats: int,
    target_seats: int,
    provision_seat: Callable[[int], Any] | None = None,
    release_seat: Callable[[int], Any] | None = None,
) -> tuple[int, int, int]:
    """Reconcile active seats toward target_seats via provision/release callbacks.

    Returns ``(new_active_seats, provisioned_count, released_count)``.
    """
    if current_seats < 0 or target_seats < 0:
        raise ValueError("current_seats and target_seats must be >= 0")

    provisioned = 0
    released = 0
    active = current_seats

    if target_seats > active:
        for seat_num in range(active + 1, target_seats + 1):
            if provision_seat is not None:
                provision_seat(seat_num)
            provisioned += 1
        active = target_seats
    elif target_seats < active:
        for seat_num in range(active, target_seats, -1):
            if release_seat is not None:
                release_seat(seat_num)
            released += 1
        active = target_seats

    return active, provisioned, released


class AimdSeatAutoscalerLoop:
    """Closed-loop AIMD elastic seat controller for multi-seat Ghost Hands.

    Connects live host telemetry (RAM, CPU, GPU VRAM/thermal) and HTTP 429 /
    Retry-After backpressure directly to ``SeatAutoScaler``,
    ``AimdConcurrencyGovernor``, and seat provision/release callbacks with zero
    hardcoded seat ceilings.
    """

    def __init__(
        self,
        *,
        seat_profile: str = "browser",
        initial_seats: int = 1,
        additive_step: int = 1,
        backoff_factor: float = 0.5,
        min_free_ram_mb: float = 1024.0,
        max_cpu_percent: float = 85.0,
        min_free_vram_mb: float | None = None,
        max_gpu_temp_c: float | None = 83.0,
        scaler: SeatAutoScaler | None = None,
        governor: AimdConcurrencyGovernor | None = None,
        telemetry_probe: Callable[[], SeatHostTelemetry] | None = None,
        clock: Callable[[], float] | None = None,
        provision_seat: Callable[[int], Any] | None = None,
        release_seat: Callable[[int], Any] | None = None,
    ) -> None:
        if seat_profile not in SEAT_PROFILES:
            valid = ", ".join(sorted(SEAT_PROFILES))
            raise ValueError(f"Unknown seat_profile {seat_profile!r}; expected one of: {valid}")
        if initial_seats < 1:
            raise ValueError("initial_seats must be >= 1")

        self._seat_profile = seat_profile
        self._active_seats = int(initial_seats)
        self._clock = clock if clock is not None else time.time
        self._scaler = (
            scaler
            if scaler is not None
            else SeatAutoScaler(
                ram_reserve_mb=min_free_ram_mb,
                backoff_factor=backoff_factor,
                thermal_throttle_c=max_gpu_temp_c if max_gpu_temp_c is not None else 83.0,
                thermal_critical_c=max(
                    90.0, max_gpu_temp_c if max_gpu_temp_c is not None else 90.0
                ),
                telemetry_probe=telemetry_probe,
                clock=self._clock,
            )
        )
        self._governor = (
            governor
            if governor is not None
            else AimdConcurrencyGovernor(
                initial_concurrency=initial_seats,
                additive_step=additive_step,
                backoff_factor=backoff_factor,
                min_free_ram_mb=min_free_ram_mb,
                max_cpu_percent=max_cpu_percent,
                min_free_vram_mb=min_free_vram_mb,
                max_gpu_temp_c=max_gpu_temp_c,
                clock=self._clock,
            )
        )
        self._provision_seat = provision_seat
        self._release_seat = release_seat
        self._last_receipt: AimdSeatStepReceipt | None = None

    @property
    def active_seats(self) -> int:
        return self._active_seats

    @property
    def governor(self) -> AimdConcurrencyGovernor:
        return self._governor

    @property
    def scaler(self) -> SeatAutoScaler:
        return self._scaler

    @property
    def last_receipt(self) -> AimdSeatStepReceipt | None:
        return self._last_receipt

    def step(
        self,
        *,
        telemetry: SeatHostTelemetry | None = None,
        retry_after_seconds: float | None = None,
        api_429_count: int = 0,
    ) -> AimdSeatStepReceipt:
        """Run one closed-loop evaluate -> AIMD -> reconcile iteration."""
        receipt = self._scaler.step_aimd(
            governor=self._governor,
            seat_profile=self._seat_profile,
            current_seats=self._active_seats,
            retry_after_seconds=retry_after_seconds,
            api_429_count=api_429_count,
            telemetry=telemetry,
            provision_seat=self._provision_seat,
            release_seat=self._release_seat,
        )
        self._active_seats = receipt.active_seats
        self._last_receipt = receipt
        return receipt

    def record_http_429(
        self,
        retry_after_seconds: float = 5.0,
        *,
        telemetry: SeatHostTelemetry | None = None,
    ) -> AimdSeatStepReceipt:
        """Apply immediate 429 multiplicative backoff and release excess seats."""
        return self.step(
            telemetry=telemetry,
            retry_after_seconds=retry_after_seconds,
            api_429_count=1,
        )


def format_headroom_summary(decision: ScalingDecision) -> str:
    """Render a concise plain-English headroom and scaling summary."""
    t = decision.telemetry
    gpu = t.gpu
    if gpu.cuda_available and gpu.free_vram_mb is not None and gpu.total_vram_mb is not None:
        temp_part = f", {gpu.gpu_temp_c:.0f}C" if gpu.gpu_temp_c is not None else ""
        gpu_text = (
            f"GPU: {gpu.gpu_count} CUDA device(s), "
            f"{gpu.free_vram_mb:.0f}/{gpu.total_vram_mb:.0f} MB VRAM free{temp_part}"
        )
    else:
        err = f" ({gpu.gpu_probe_error})" if gpu.gpu_probe_error else ""
        gpu_text = f"GPU: unavailable [{gpu.gpu_probe_status}]{err}"

    vram_cap = (
        f", gpu_vram={decision.gpu_vram_seat_capacity}"
        if decision.gpu_vram_seat_capacity is not None
        else ""
    )
    delta_sign = "+" if decision.scale_delta > 0 else ""
    lines = [
        (
            f"Ghost Hands Seat Autoscaler [{decision.seat_profile}]: "
            f"{decision.action} ({decision.current_seats} -> {decision.target_seats}, "
            f"delta {delta_sign}{decision.scale_delta})"
        ),
        (
            f"Host: RAM {t.free_ram_mb:.0f}/{t.total_ram_mb:.0f} MB free, "
            f"CPU {t.cpu_cores} cores ({t.cpu_percent:.1f}% busy), {gpu_text}"
        ),
        (
            f"Capacity: ram={decision.ram_seat_capacity}, "
            f"cpu={decision.cpu_seat_capacity}{vram_cap} | "
            f"binding={decision.binding_constraint}"
        ),
        f"Reason: {decision.reason}",
    ]
    return "\n".join(lines)
