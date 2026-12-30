"""Live Concurrent Seat Headroom & Thermal/RAM/GPU/429 Backpressure Controller.

Samples real host telemetry (RAM, CPU, GPU VRAM/util/thermals, and HTTP 429
``Retry-After`` pressure) and applies a smooth AIMD (Additive Increase /
Multiplicative Decrease) admission control loop with zero static concurrency
caps.

Preserves explicit GPU preference (``prefer_gpu`` / ``gpu_device_index``)
across all telemetry samples and controller state transitions
(``[scar-c8e9776679bf]``).
"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import subprocess
import sys
import time
from collections import deque
from dataclasses import asdict, dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class HostTelemetry:
    """Snapshot of live or injected host telemetry."""

    ram_total_mb: float
    ram_available_mb: float
    ram_used_percent: float
    cpu_percent: float
    cpu_count: int
    prefer_gpu: bool = True
    gpu_device_index: int | None = None
    gpu_backend: str = "none"
    cuda_available: bool = False
    gpu_preference_preserved: bool = True
    gpu_vram_used_percent: float | None = None
    gpu_util_percent: float | None = None
    gpu_temp_c: float | None = None
    http_429_count: int = 0
    retry_after_seconds: float | None = None
    provenance: str = "live_verified"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HeadroomDecision:
    """Structured decision receipt emitted by :class:`LiveHeadroomController`."""

    previous_window: int
    next_window: int
    action: str
    limiting_factor: str
    reason: str
    telemetry: HostTelemetry
    gpu_preference_preserved: bool
    prefer_gpu: bool
    gpu_device_index: int | None
    gpu_backend: str
    cuda_available: bool
    retry_after_until: float | None
    provenance: str

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["telemetry"] = self.telemetry.to_dict()
        return payload

    def format_summary(self) -> str:
        gpu_info = f"gpu={self.gpu_backend} cuda={self.cuda_available}"
        if self.gpu_device_index is not None:
            gpu_info += f" dev={self.gpu_device_index}"
        retry_info = ""
        if self.retry_after_until is not None:
            retry_info = f" retry_after_until={self.retry_after_until:.2f}"
        return (
            f"[{self.action.upper()}] window {self.previous_window} -> {self.next_window} "
            f"(limit={self.limiting_factor}, {gpu_info}, "
            f"pref_preserved={self.gpu_preference_preserved}, "
            f"provenance={self.provenance}{retry_info}) | {self.reason}"
        )


def _sample_ram_and_cpu() -> tuple[float, float, float, float, int]:
    """Return (ram_total_mb, ram_available_mb, ram_used_percent, cpu_percent, cpu_count)."""
    cpu_count = os.cpu_count() or 1
    try:
        import psutil  # type: ignore[import-untyped]

        vm = psutil.virtual_memory()
        total_mb = vm.total / (1024.0 * 1024.0)
        avail_mb = vm.available / (1024.0 * 1024.0)
        used_pct = float(vm.percent)
        cpu_pct = float(psutil.cpu_percent(interval=None))
        return total_mb, avail_mb, used_pct, cpu_pct, int(psutil.cpu_count(logical=True) or cpu_count)
    except (ImportError, OSError, RuntimeError, ValueError, AttributeError) as exc:
        logger.debug("psutil telemetry fallback triggered: %s", exc)

    if sys.platform == "win32":
        try:
            class _MemoryStatusEx(ctypes.Structure):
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

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_mb = stat.ullTotalPhys / (1024.0 * 1024.0)
                avail_mb = stat.ullAvailPhys / (1024.0 * 1024.0)
                used_pct = float(stat.dwMemoryLoad)
                return total_mb, avail_mb, used_pct, 0.0, cpu_count
        except (OSError, AttributeError, ValueError) as exc:
            logger.debug("GlobalMemoryStatusEx fallback failed: %s", exc)

    if os.path.exists("/proc/meminfo"):
        try:
            info: dict[str, float] = {}
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 2:
                        key = parts[0].rstrip(":")
                        info[key] = float(parts[1])
            total_kb = info.get("MemTotal", 0.0)
            avail_kb = info.get("MemAvailable", info.get("MemFree", 0.0))
            if total_kb > 0.0:
                total_mb = total_kb / 1024.0
                avail_mb = avail_kb / 1024.0
                used_pct = ((total_kb - avail_kb) / total_kb) * 100.0
                return total_mb, avail_mb, used_pct, 0.0, cpu_count
        except (OSError, ValueError) as exc:
            logger.debug("/proc/meminfo fallback failed: %s", exc)

    return 0.0, 0.0, 0.0, 0.0, cpu_count


def _sample_gpu(
    prefer_gpu: bool,
    gpu_device_index: int | None,
) -> tuple[str, bool, float | None, float | None, float | None]:
    """Return (gpu_backend, cuda_available, vram_used_percent, util_percent, temp_c)."""
    device_idx = gpu_device_index if gpu_device_index is not None else 0

    if not prefer_gpu:
        return "none", False, None, None, None

    # 1. Try pynvml (NVML)
    try:
        import pynvml  # type: ignore[import-untyped]

        pynvml.nvmlInit()
        try:
            count = pynvml.nvmlDeviceGetCount()
            if count > device_idx:
                handle = pynvml.nvmlDeviceGetHandleByIndex(device_idx)
                mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
                util = pynvml.nvmlDeviceGetUtilizationRates(handle)
                temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
                vram_pct = (mem.used / mem.total) * 100.0 if mem.total else None
                return "nvml", True, vram_pct, float(util.gpu), float(temp)
        finally:
            pynvml.nvmlShutdown()
    except (ImportError, OSError, RuntimeError, AttributeError) as exc:
        logger.debug("pynvml GPU query unavailable: %s", exc)

    # 2. Try nvidia-smi
    if shutil.which("nvidia-smi"):
        try:
            proc = subprocess.run(
                [
                    "nvidia-smi",
                    f"--id={device_idx}",
                    "--query-gpu=memory.used,memory.total,utilization.gpu,temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                line = proc.stdout.strip().splitlines()[0]
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 4:
                    mem_used = float(parts[0])
                    mem_total = float(parts[1])
                    util_pct = float(parts[2])
                    temp_c = float(parts[3])
                    vram_pct = (mem_used / mem_total) * 100.0 if mem_total > 0 else None
                    return "nvidia-smi", True, vram_pct, util_pct, temp_c
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logger.debug("nvidia-smi GPU query failed: %s", exc)

    # 3. Try torch.cuda
    try:
        import torch  # type: ignore[import-untyped]

        if torch.cuda.is_available() and torch.cuda.device_count() > device_idx:
            free_b, total_b = torch.cuda.mem_get_info(device_idx)
            vram_pct = ((total_b - free_b) / total_b) * 100.0 if total_b > 0 else None
            return "torch_cuda", True, vram_pct, None, None
    except (ImportError, OSError, RuntimeError, AttributeError) as exc:
        logger.debug("torch.cuda GPU query unavailable: %s", exc)

    return "none", False, None, None, None


def sample_live_telemetry(
    prefer_gpu: bool = True,
    gpu_device_index: int | None = None,
    http_429_count: int = 0,
    retry_after_seconds: float | None = None,
) -> HostTelemetry:
    """Sample live host RAM, CPU, GPU, and API backpressure telemetry."""
    total_mb, avail_mb, used_pct, cpu_pct, cpu_count = _sample_ram_and_cpu()
    gpu_backend, cuda_available, vram_pct, gpu_util, gpu_temp = _sample_gpu(
        prefer_gpu=prefer_gpu,
        gpu_device_index=gpu_device_index,
    )
    return HostTelemetry(
        ram_total_mb=total_mb,
        ram_available_mb=avail_mb,
        ram_used_percent=used_pct,
        cpu_percent=cpu_pct,
        cpu_count=cpu_count,
        prefer_gpu=bool(prefer_gpu),
        gpu_device_index=gpu_device_index,
        gpu_backend=gpu_backend,
        cuda_available=bool(cuda_available),
        gpu_preference_preserved=True,
        gpu_vram_used_percent=vram_pct,
        gpu_util_percent=gpu_util,
        gpu_temp_c=gpu_temp,
        http_429_count=max(0, int(http_429_count)),
        retry_after_seconds=retry_after_seconds,
        provenance="live_verified",
    )


class LiveHeadroomController:
    """Unbounded AIMD seat headroom controller driven by live host telemetry."""

    def __init__(
        self,
        initial_window: int = 1,
        prefer_gpu: bool = True,
        gpu_device_index: int | None = None,
        additive_step: int = 1,
        multiplicative_factor: float = 0.5,
        ram_caution_percent: float = 75.0,
        ram_high_percent: float = 88.0,
        cpu_caution_percent: float = 80.0,
        cpu_high_percent: float = 92.0,
        gpu_vram_caution_percent: float = 80.0,
        gpu_vram_high_percent: float = 92.0,
        gpu_util_caution_percent: float = 85.0,
        gpu_util_high_percent: float = 95.0,
        gpu_thermal_caution_c: float = 78.0,
        gpu_thermal_high_c: float = 85.0,
        rate_limit_window_seconds: float = 60.0,
    ) -> None:
        if initial_window < 1:
            raise ValueError("initial_window must be >= 1")
        if additive_step < 1:
            raise ValueError("additive_step must be >= 1")
        if not (0.0 < multiplicative_factor < 1.0):
            raise ValueError("multiplicative_factor must be in (0, 1)")

        self.window = int(initial_window)
        self.prefer_gpu = bool(prefer_gpu)
        self.gpu_device_index = gpu_device_index
        self.additive_step = int(additive_step)
        self.multiplicative_factor = float(multiplicative_factor)

        self.ram_caution_percent = float(ram_caution_percent)
        self.ram_high_percent = float(ram_high_percent)
        self.cpu_caution_percent = float(cpu_caution_percent)
        self.cpu_high_percent = float(cpu_high_percent)
        self.gpu_vram_caution_percent = float(gpu_vram_caution_percent)
        self.gpu_vram_high_percent = float(gpu_vram_high_percent)
        self.gpu_util_caution_percent = float(gpu_util_caution_percent)
        self.gpu_util_high_percent = float(gpu_util_high_percent)
        self.gpu_thermal_caution_c = float(gpu_thermal_caution_c)
        self.gpu_thermal_high_c = float(gpu_thermal_high_c)
        self.rate_limit_window_seconds = float(rate_limit_window_seconds)

        self._rate_limit_events: deque[float] = deque()
        self.cooldown_until: float | None = None

    def _prune_rate_limits(self, now_ts: float) -> None:
        cutoff = now_ts - self.rate_limit_window_seconds
        while self._rate_limit_events and self._rate_limit_events[0] < cutoff:
            self._rate_limit_events.popleft()

    def step(
        self,
        telemetry: HostTelemetry | None = None,
        current_window: int | None = None,
        http_429_count: int = 0,
        retry_after_seconds: float | None = None,
        now: float | None = None,
    ) -> HeadroomDecision:
        """Advance the AIMD admission controller by one telemetry sample."""
        now_ts = time.time() if now is None else float(now)
        prev_window = max(1, int(current_window if current_window is not None else self.window))

        if telemetry is None:
            sample = sample_live_telemetry(
                prefer_gpu=self.prefer_gpu,
                gpu_device_index=self.gpu_device_index,
                http_429_count=http_429_count,
                retry_after_seconds=retry_after_seconds,
            )
            provenance = sample.provenance
        else:
            sample = telemetry
            provenance = telemetry.provenance or "unit_verified"
            if http_429_count > 0:
                sample.http_429_count = max(sample.http_429_count, int(http_429_count))
            if retry_after_seconds is not None:
                sample.retry_after_seconds = retry_after_seconds

        # Preserve explicit GPU preference across transitions [scar-c8e9776679bf]
        pref_preserved = (
            sample.prefer_gpu == self.prefer_gpu
            and sample.gpu_device_index == self.gpu_device_index
            and bool(sample.gpu_preference_preserved)
        )
        effective_prefer_gpu = self.prefer_gpu
        effective_gpu_device = self.gpu_device_index

        # Sliding-window HTTP 429 / Retry-After tracking
        self._prune_rate_limits(now_ts)
        effective_429 = max(0, int(http_429_count), int(sample.http_429_count))
        for _ in range(effective_429):
            self._rate_limit_events.append(now_ts)

        effective_retry_after = (
            retry_after_seconds
            if retry_after_seconds is not None
            else sample.retry_after_seconds
        )
        if effective_retry_after is not None and effective_retry_after > 0:
            candidate_until = now_ts + float(effective_retry_after)
            if self.cooldown_until is None or candidate_until > self.cooldown_until:
                self.cooldown_until = candidate_until

        cooldown_active = self.cooldown_until is not None and now_ts < self.cooldown_until

        # Determine backpressure or caution signals
        action = "scale_up"
        limiting_factor = "none"
        reason = "Ample headroom; additive increase applied."
        next_window = prev_window + self.additive_step

        backoff_factor: tuple[str, str] | None = None
        hold_factor: tuple[str, str] | None = None

        if cooldown_active or effective_429 > 0:
            msg = (
                f"HTTP 429 rate-limit backpressure active "
                f"(events_in_window={len(self._rate_limit_events)}, "
                f"cooldown_until={self.cooldown_until:.2f})"
                if self.cooldown_until is not None
                else f"HTTP 429 rate-limit backpressure active (events_in_window={len(self._rate_limit_events)})"
            )
            backoff_factor = ("http_429", msg)
        elif sample.gpu_temp_c is not None and sample.gpu_temp_c >= self.gpu_thermal_high_c:
            backoff_factor = (
                "gpu_thermal",
                f"GPU thermal high ({sample.gpu_temp_c:.1f}C >= {self.gpu_thermal_high_c:.1f}C).",
            )
        elif sample.gpu_vram_used_percent is not None and sample.gpu_vram_used_percent >= self.gpu_vram_high_percent:
            backoff_factor = (
                "gpu_vram",
                f"GPU VRAM high ({sample.gpu_vram_used_percent:.1f}% >= {self.gpu_vram_high_percent:.1f}%).",
            )
        elif sample.ram_used_percent >= self.ram_high_percent:
            backoff_factor = (
                "ram",
                f"RAM high ({sample.ram_used_percent:.1f}% >= {self.ram_high_percent:.1f}%).",
            )
        elif sample.cpu_percent >= self.cpu_high_percent:
            backoff_factor = (
                "cpu",
                f"CPU high ({sample.cpu_percent:.1f}% >= {self.cpu_high_percent:.1f}%).",
            )
        elif sample.gpu_util_percent is not None and sample.gpu_util_percent >= self.gpu_util_high_percent:
            backoff_factor = (
                "gpu_util",
                f"GPU utilization high ({sample.gpu_util_percent:.1f}% >= {self.gpu_util_high_percent:.1f}%).",
            )

        if backoff_factor is None:
            if sample.gpu_temp_c is not None and sample.gpu_temp_c >= self.gpu_thermal_caution_c:
                hold_factor = (
                    "gpu_thermal",
                    f"GPU thermal caution ({sample.gpu_temp_c:.1f}C >= {self.gpu_thermal_caution_c:.1f}C).",
                )
            elif (
                sample.gpu_vram_used_percent is not None
                and sample.gpu_vram_used_percent >= self.gpu_vram_caution_percent
            ):
                hold_factor = (
                    "gpu_vram",
                    f"GPU VRAM caution ({sample.gpu_vram_used_percent:.1f}% >= {self.gpu_vram_caution_percent:.1f}%).",
                )
            elif sample.ram_used_percent >= self.ram_caution_percent:
                hold_factor = (
                    "ram",
                    f"RAM caution ({sample.ram_used_percent:.1f}% >= {self.ram_caution_percent:.1f}%).",
                )
            elif sample.cpu_percent >= self.cpu_caution_percent:
                hold_factor = (
                    "cpu",
                    f"CPU caution ({sample.cpu_percent:.1f}% >= {self.cpu_caution_percent:.1f}%).",
                )
            elif sample.gpu_util_percent is not None and sample.gpu_util_percent >= self.gpu_util_caution_percent:
                hold_factor = (
                    "gpu_util",
                    f"GPU utilization caution ({sample.gpu_util_percent:.1f}% >= {self.gpu_util_caution_percent:.1f}%).",
                )

        if backoff_factor is not None:
            action = "backoff"
            limiting_factor, reason = backoff_factor
            next_window = max(1, int(prev_window * self.multiplicative_factor))
        elif hold_factor is not None:
            action = "hold"
            limiting_factor, reason = hold_factor
            next_window = prev_window

        self.window = next_window
        retry_until_out = self.cooldown_until if cooldown_active or (
            effective_retry_after is not None and effective_retry_after > 0
        ) else None

        return HeadroomDecision(
            previous_window=prev_window,
            next_window=next_window,
            action=action,
            limiting_factor=limiting_factor,
            reason=reason,
            telemetry=sample,
            gpu_preference_preserved=pref_preserved,
            prefer_gpu=effective_prefer_gpu,
            gpu_device_index=effective_gpu_device,
            gpu_backend=sample.gpu_backend,
            cuda_available=sample.cuda_available,
            retry_after_until=retry_until_out,
            provenance=provenance,
        )

    def evaluate(
        self,
        telemetry: HostTelemetry | None = None,
        current_window: int | None = None,
        http_429_count: int = 0,
        retry_after_seconds: float | None = None,
        now: float | None = None,
    ) -> HeadroomDecision:
        """Alias for :meth:`step`."""
        return self.step(
            telemetry=telemetry,
            current_window=current_window,
            http_429_count=http_429_count,
            retry_after_seconds=retry_after_seconds,
            now=now,
        )
