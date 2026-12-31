"""Cross-Project Live OS Headroom Broker.

Coordinates concurrency admission across multiple Fractalpus workspaces using
live OS CPU/RAM telemetry, optional NVIDIA GPU/VRAM telemetry, and shared
provider HTTP 429 Retry-After windows. Concurrency is strictly governed by live
headroom and fair-share lease pressure with zero static integer slot caps.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.runtime.host_smoothness_governor import (
    DEFAULT_CPU_THRESHOLD_PCT,
    DEFAULT_RAM_THRESHOLD_PCT,
    DEFAULT_SAMPLE_INTERVAL_SECONDS,
    sample_os_headroom,
)

# ---------------------------------------------------------------------------
# Default Thresholds & Broker Configuration
# ---------------------------------------------------------------------------

DEFAULT_CPU_PACE_PCT = 65.0
DEFAULT_RAM_PACE_PCT = 65.0
DEFAULT_GPU_PACE_PCT = 75.0
DEFAULT_VRAM_PACE_PCT = 75.0

DEFAULT_CPU_DEFER_PCT = DEFAULT_CPU_THRESHOLD_PCT  # 80.0
DEFAULT_RAM_DEFER_PCT = DEFAULT_RAM_THRESHOLD_PCT  # 78.0
DEFAULT_GPU_DEFER_PCT = 90.0
DEFAULT_VRAM_DEFER_PCT = 88.0

DEFAULT_LEASE_TTL_SECONDS = 120.0
DEFAULT_BROKER_STATE_FILE = Path.home() / ".fractalpus" / "headroom_broker_state.json"

_VALID_ACTIONS = frozenset({"admit", "pace", "defer_with_retry_after"})
_STATE_SCHEMA_VERSION = 1


# ---------------------------------------------------------------------------
# Frozen Telemetry & Decision Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GpuHeadroomReading:
    """Point-in-time GPU compute and VRAM utilization reading."""

    utilization_pct: float
    vram_used_mb: float
    vram_total_mb: float
    vram_utilization_pct: float
    source: str = "nvidia-smi"


@dataclass(frozen=True)
class RetryAfterWindow:
    """Shared HTTP 429 Retry-After backoff window for a provider."""

    provider: str
    retry_after_until: float
    reason: str
    recorded_at: float
    workspace: str


@dataclass(frozen=True)
class MachineHeadroomSample:
    """Point-in-time machine-wide headroom sample across CPU, RAM, GPU, and 429s."""

    cpu_pct: float
    ram_pct: float
    ram_available_mb: float
    ram_total_mb: float
    source: str
    timestamp: float
    gpu: GpuHeadroomReading | None = None
    active_429_windows: tuple[RetryAfterWindow, ...] = ()


@dataclass(frozen=True)
class HeadroomBrokerDecision:
    """Structured admission decision emitted by the headroom broker."""

    action: str
    admitted: bool
    retry_after_seconds: float
    reason: str
    workspace: str
    priority_score: float
    active_workspace_leases: int
    total_active_leases: int
    sample: MachineHeadroomSample
    timestamp: float
    lease_id: str | None = None


# ---------------------------------------------------------------------------
# Live Telemetry Samplers
# ---------------------------------------------------------------------------


def _sample_ram_mb() -> tuple[float, float]:
    """Return ``(ram_available_mb, ram_total_mb)`` using native OS APIs."""
    if sys.platform == "win32":
        from ctypes import wintypes

        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            mb = 1024.0 * 1024.0
            avail_mb = round(max(0.0, float(status.ullAvailPhys) / mb), 2)
            total_mb = round(max(0.0, float(status.ullTotalPhys) / mb), 2)
            return avail_mb, total_mb

    if os.path.exists("/proc/meminfo"):
        mem_total_kb = 0
        mem_available_kb = 0
        mem_free_kb = 0
        try:
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        mem_total_kb = int(line.split()[1])
                    elif line.startswith("MemAvailable:"):
                        mem_available_kb = int(line.split()[1])
                    elif line.startswith("MemFree:"):
                        mem_free_kb = int(line.split()[1])
            if mem_total_kb > 0:
                avail_kb = mem_available_kb if mem_available_kb > 0 else mem_free_kb
                return (
                    round(max(0.0, avail_kb / 1024.0), 2),
                    round(max(0.0, mem_total_kb / 1024.0), 2),
                )
        except (OSError, ValueError, IndexError):
            pass

    try:
        import psutil  # type: ignore[import-not-found]

        vm = psutil.virtual_memory()
        mb = 1024.0 * 1024.0
        return (
            round(max(0.0, float(vm.available) / mb), 2),
            round(max(0.0, float(vm.total) / mb), 2),
        )
    except (ImportError, OSError, AttributeError, RuntimeError):
        return 0.0, 0.0


def sample_gpu_headroom(timeout_seconds: float = 2.0) -> GpuHeadroomReading | None:
    """Query live NVIDIA GPU utilization and VRAM via ``nvidia-smi``.

    Returns ``None`` gracefully when ``nvidia-smi`` is absent, times out, fails,
    or emits unparseable output.
    """
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return None

    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    try:
        proc = subprocess.run(
            [
                nvidia_smi,
                "--query-gpu=utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode != 0 or not proc.stdout:
        return None

    readings: list[tuple[float, float, float]] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            util = float(parts[0])
            used_mb = float(parts[1])
            total_mb = float(parts[2])
        except ValueError:
            continue
        if total_mb < 0.0 or used_mb < 0.0:
            continue
        readings.append((min(100.0, max(0.0, util)), used_mb, total_mb))

    if not readings:
        return None

    max_util = max(r[0] for r in readings)
    total_used_mb = sum(r[1] for r in readings)
    total_vram_mb = sum(r[2] for r in readings)
    vram_util_pct = (
        min(100.0, max(0.0, (total_used_mb / total_vram_mb) * 100.0))
        if total_vram_mb > 0.0
        else 0.0
    )

    return GpuHeadroomReading(
        utilization_pct=round(max_util, 2),
        vram_used_mb=round(total_used_mb, 2),
        vram_total_mb=round(total_vram_mb, 2),
        vram_utilization_pct=round(vram_util_pct, 2),
        source="nvidia-smi",
    )


def sample_machine_headroom(
    sample_interval_seconds: float = DEFAULT_SAMPLE_INTERVAL_SECONDS,
    *,
    active_429_windows: Sequence[RetryAfterWindow] = (),
) -> MachineHeadroomSample:
    """Sample live CPU%, RAM%, RAM MBs, and optional GPU/VRAM headroom."""
    snapshot = sample_os_headroom(sample_interval_seconds)
    ram_available_mb, ram_total_mb = _sample_ram_mb()
    gpu = sample_gpu_headroom()
    return MachineHeadroomSample(
        cpu_pct=snapshot.cpu_pct,
        ram_pct=snapshot.ram_pct,
        ram_available_mb=ram_available_mb,
        ram_total_mb=ram_total_mb,
        source=snapshot.source,
        timestamp=snapshot.timestamp,
        gpu=gpu,
        active_429_windows=tuple(active_429_windows),
    )


# ---------------------------------------------------------------------------
# Pure Admission Decision Evaluator
# ---------------------------------------------------------------------------


def _pressure_ratio(value: float, pace_pct: float, defer_pct: float) -> float:
    span = max(1.0, defer_pct - pace_pct)
    return min(1.0, max(0.0, (value - pace_pct) / span))


def _defer_delay(value: float, defer_pct: float) -> float:
    headroom = max(1.0, 100.0 - defer_pct)
    excess = max(0.0, value - defer_pct)
    ratio = min(2.0, excess / headroom)
    return round(1.0 + ratio * 4.0, 3)


def evaluate_headroom_decision(
    sample: MachineHeadroomSample,
    *,
    workspace: str = "",
    provider: str | None = None,
    active_workspace_leases: int = 0,
    total_active_leases: int = 0,
    wait_age_seconds: float = 0.0,
    now: float | None = None,
    cpu_pace_pct: float = DEFAULT_CPU_PACE_PCT,
    ram_pace_pct: float = DEFAULT_RAM_PACE_PCT,
    gpu_pace_pct: float = DEFAULT_GPU_PACE_PCT,
    vram_pace_pct: float = DEFAULT_VRAM_PACE_PCT,
    cpu_defer_pct: float = DEFAULT_CPU_DEFER_PCT,
    ram_defer_pct: float = DEFAULT_RAM_DEFER_PCT,
    gpu_defer_pct: float = DEFAULT_GPU_DEFER_PCT,
    vram_defer_pct: float = DEFAULT_VRAM_DEFER_PCT,
) -> HeadroomBrokerDecision:
    """Evaluate a headroom sample into an ``admit`` / ``pace`` / ``defer_with_retry_after`` decision.

    No static integer concurrency limit is applied: under green headroom,
    requests are admitted regardless of active lease count.
    """
    decision_ts = float(sample.timestamp if now is None else now)
    ws_leases = max(0, int(active_workspace_leases))
    all_leases = max(ws_leases, int(total_active_leases))
    wait_age = max(0.0, float(wait_age_seconds))

    share_ratio = (ws_leases / all_leases) if all_leases > 0 else 0.0
    priority_score = round((1.0 - share_ratio) + min(1.0, wait_age / 60.0) * 0.5, 4)

    # 1. Shared HTTP 429 Retry-After window check
    matching_windows: list[RetryAfterWindow] = []
    provider_key = provider.strip().lower() if provider is not None else None
    for win in sample.active_429_windows:
        remaining = win.retry_after_until - decision_ts
        if remaining <= 0.0:
            continue
        if provider_key is None or win.provider.strip().lower() == provider_key:
            matching_windows.append(win)

    if matching_windows:
        longest = max(matching_windows, key=lambda w: w.retry_after_until)
        remaining = max(0.001, round(longest.retry_after_until - decision_ts, 3))
        return HeadroomBrokerDecision(
            action="defer_with_retry_after",
            admitted=False,
            retry_after_seconds=remaining,
            reason=f"rate_limit_429:{longest.provider}",
            workspace=workspace,
            priority_score=priority_score,
            active_workspace_leases=ws_leases,
            total_active_leases=all_leases,
            sample=sample,
            timestamp=decision_ts,
        )

    # 2. High OS pressure -> defer_with_retry_after
    defer_reasons: list[str] = []
    defer_delays: list[float] = []

    if sample.cpu_pct >= cpu_defer_pct:
        defer_reasons.append("cpu_defer")
        defer_delays.append(_defer_delay(sample.cpu_pct, cpu_defer_pct))
    if sample.ram_pct >= ram_defer_pct:
        defer_reasons.append("ram_defer")
        defer_delays.append(_defer_delay(sample.ram_pct, ram_defer_pct))
    if sample.gpu is not None:
        if sample.gpu.utilization_pct >= gpu_defer_pct:
            defer_reasons.append("gpu_defer")
            defer_delays.append(_defer_delay(sample.gpu.utilization_pct, gpu_defer_pct))
        if sample.gpu.vram_utilization_pct >= vram_defer_pct:
            defer_reasons.append("vram_defer")
            defer_delays.append(_defer_delay(sample.gpu.vram_utilization_pct, vram_defer_pct))

    if defer_reasons:
        return HeadroomBrokerDecision(
            action="defer_with_retry_after",
            admitted=False,
            retry_after_seconds=max(defer_delays),
            reason=",".join(defer_reasons),
            workspace=workspace,
            priority_score=priority_score,
            active_workspace_leases=ws_leases,
            total_active_leases=all_leases,
            sample=sample,
            timestamp=decision_ts,
        )

    # 3. Moderate OS pressure -> fair-share admit for starved sibling, pace otherwise
    pace_reasons: list[str] = []
    pace_ratios: list[float] = []

    if sample.cpu_pct >= cpu_pace_pct:
        pace_reasons.append("cpu_pace")
        pace_ratios.append(_pressure_ratio(sample.cpu_pct, cpu_pace_pct, cpu_defer_pct))
    if sample.ram_pct >= ram_pace_pct:
        pace_reasons.append("ram_pace")
        pace_ratios.append(_pressure_ratio(sample.ram_pct, ram_pace_pct, ram_defer_pct))
    if sample.gpu is not None:
        if sample.gpu.utilization_pct >= gpu_pace_pct:
            pace_reasons.append("gpu_pace")
            pace_ratios.append(
                _pressure_ratio(sample.gpu.utilization_pct, gpu_pace_pct, gpu_defer_pct)
            )
        if sample.gpu.vram_utilization_pct >= vram_pace_pct:
            pace_reasons.append("vram_pace")
            pace_ratios.append(
                _pressure_ratio(
                    sample.gpu.vram_utilization_pct, vram_pace_pct, vram_defer_pct
                )
            )

    if pace_reasons:
        if ws_leases == 0 and all_leases > 0:
            return HeadroomBrokerDecision(
                action="admit",
                admitted=True,
                retry_after_seconds=0.0,
                reason="fair_share_starved_workspace_admit",
                workspace=workspace,
                priority_score=priority_score,
                active_workspace_leases=ws_leases,
                total_active_leases=all_leases,
                sample=sample,
                timestamp=decision_ts,
            )

        max_pressure = max(pace_ratios)
        if ws_leases > 0:
            delay = round(0.25 + max_pressure * 1.25 + share_ratio * 0.75, 3)
        else:
            delay = round(0.2 + max_pressure * 0.8, 3)
        return HeadroomBrokerDecision(
            action="pace",
            admitted=False,
            retry_after_seconds=delay,
            reason=",".join(pace_reasons),
            workspace=workspace,
            priority_score=priority_score,
            active_workspace_leases=ws_leases,
            total_active_leases=all_leases,
            sample=sample,
            timestamp=decision_ts,
        )

    # 4. Green headroom and no active 429 -> unbounded admit
    return HeadroomBrokerDecision(
        action="admit",
        admitted=True,
        retry_after_seconds=0.0,
        reason="ok",
        workspace=workspace,
        priority_score=priority_score,
        active_workspace_leases=ws_leases,
        total_active_leases=all_leases,
        sample=sample,
        timestamp=decision_ts,
    )


# ---------------------------------------------------------------------------
# File-Backed Cross-Project Headroom Broker
# ---------------------------------------------------------------------------


class CrossProjectHeadroomBroker:
    """Atomic file-backed headroom broker shared across sibling workspaces."""

    def __init__(
        self,
        *,
        state_file: Path | str | None = None,
        ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
        sample_interval_seconds: float = DEFAULT_SAMPLE_INTERVAL_SECONDS,
        headroom_sampler: Callable[[Sequence[RetryAfterWindow]], MachineHeadroomSample]
        | None = None,
        clock: Callable[[], float] = time.time,
        cpu_pace_pct: float = DEFAULT_CPU_PACE_PCT,
        ram_pace_pct: float = DEFAULT_RAM_PACE_PCT,
        gpu_pace_pct: float = DEFAULT_GPU_PACE_PCT,
        vram_pace_pct: float = DEFAULT_VRAM_PACE_PCT,
        cpu_defer_pct: float = DEFAULT_CPU_DEFER_PCT,
        ram_defer_pct: float = DEFAULT_RAM_DEFER_PCT,
        gpu_defer_pct: float = DEFAULT_GPU_DEFER_PCT,
        vram_defer_pct: float = DEFAULT_VRAM_DEFER_PCT,
    ) -> None:
        self.state_file = (
            Path(state_file) if state_file is not None else DEFAULT_BROKER_STATE_FILE
        )
        self.ttl_seconds = float(ttl_seconds)
        self.sample_interval_seconds = float(sample_interval_seconds)
        self._headroom_sampler = headroom_sampler
        self._clock = clock
        self.cpu_pace_pct = float(cpu_pace_pct)
        self.ram_pace_pct = float(ram_pace_pct)
        self.gpu_pace_pct = float(gpu_pace_pct)
        self.vram_pace_pct = float(vram_pace_pct)
        self.cpu_defer_pct = float(cpu_defer_pct)
        self.ram_defer_pct = float(ram_defer_pct)
        self.gpu_defer_pct = float(gpu_defer_pct)
        self.vram_defer_pct = float(vram_defer_pct)

    def _empty_state(self) -> dict[str, Any]:
        return {
            "version": _STATE_SCHEMA_VERSION,
            "leases": {},
            "rate_limits": [],
        }

    def _prune_state(self, state: dict[str, Any], now: float) -> dict[str, Any]:
        raw_leases = state.get("leases")
        pruned_leases: dict[str, dict[str, Any]] = {}
        if isinstance(raw_leases, dict):
            for lease_id, entry in raw_leases.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    heartbeat_at = float(entry.get("heartbeat_at", 0.0))
                except (TypeError, ValueError):
                    continue
                if now - heartbeat_at <= self.ttl_seconds:
                    pruned_leases[str(lease_id)] = {
                        "lease_id": str(lease_id),
                        "workspace": str(entry.get("workspace", "")),
                        "provider": (
                            str(entry["provider"])
                            if entry.get("provider") is not None
                            else None
                        ),
                        "acquired_at": float(entry.get("acquired_at", heartbeat_at)),
                        "heartbeat_at": heartbeat_at,
                    }

        raw_limits = state.get("rate_limits")
        pruned_limits: list[dict[str, Any]] = []
        if isinstance(raw_limits, list):
            for entry in raw_limits:
                if not isinstance(entry, dict):
                    continue
                try:
                    until = float(entry.get("retry_after_until", 0.0))
                    recorded_at = float(entry.get("recorded_at", 0.0))
                except (TypeError, ValueError):
                    continue
                if until > now:
                    pruned_limits.append(
                        {
                            "provider": str(entry.get("provider", "")),
                            "retry_after_until": until,
                            "reason": str(entry.get("reason", "http_429")),
                            "recorded_at": recorded_at,
                            "workspace": str(entry.get("workspace", "")),
                        }
                    )

        return {
            "version": _STATE_SCHEMA_VERSION,
            "leases": pruned_leases,
            "rate_limits": pruned_limits,
        }

    def _load_state(self, now: float | None = None) -> dict[str, Any]:
        ts = self._clock() if now is None else float(now)
        if not self.state_file.exists():
            return self._empty_state()
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return self._empty_state()
        if not isinstance(data, dict):
            return self._empty_state()
        return self._prune_state(data, ts)

    def _save_state(self, state: dict[str, Any], now: float | None = None) -> None:
        ts = self._clock() if now is None else float(now)
        clean = self._prune_state(state, ts)
        parent = self.state_file.parent
        parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(clean, indent=2, sort_keys=True)

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(parent),
                prefix=f".{self.state_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())

            last_err: PermissionError | None = None
            for attempt in range(5):
                try:
                    os.replace(tmp_path, self.state_file)
                    tmp_path = None
                    return
                except PermissionError as exc:
                    last_err = exc
                    time.sleep(0.02 * (attempt + 1))
            if last_err is not None:
                raise last_err
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _limits_from_state(self, state: dict[str, Any]) -> tuple[RetryAfterWindow, ...]:
        windows: list[RetryAfterWindow] = []
        for entry in state.get("rate_limits", []):
            windows.append(
                RetryAfterWindow(
                    provider=str(entry.get("provider", "")),
                    retry_after_until=float(entry.get("retry_after_until", 0.0)),
                    reason=str(entry.get("reason", "http_429")),
                    recorded_at=float(entry.get("recorded_at", 0.0)),
                    workspace=str(entry.get("workspace", "")),
                )
            )
        return tuple(windows)

    def active_rate_limits(
        self, *, provider: str | None = None
    ) -> tuple[RetryAfterWindow, ...]:
        """Return currently active HTTP 429 Retry-After windows."""
        now = self._clock()
        state = self._load_state(now)
        windows = self._limits_from_state(state)
        if provider is None:
            return windows
        key = provider.strip().lower()
        return tuple(w for w in windows if w.provider.strip().lower() == key)

    def record_rate_limit(
        self,
        provider: str,
        retry_after_seconds: float,
        *,
        workspace: str = "",
        reason: str = "http_429",
    ) -> RetryAfterWindow:
        """Persist a shared HTTP 429 Retry-After window for ``provider``."""
        now = self._clock()
        delay = max(0.001, float(retry_after_seconds))
        until = now + delay
        window = RetryAfterWindow(
            provider=str(provider),
            retry_after_until=until,
            reason=str(reason),
            recorded_at=now,
            workspace=str(workspace),
        )
        state = self._load_state(now)
        limits = list(state["rate_limits"])
        limits.append(
            {
                "provider": window.provider,
                "retry_after_until": window.retry_after_until,
                "reason": window.reason,
                "recorded_at": window.recorded_at,
                "workspace": window.workspace,
            }
        )
        state["rate_limits"] = limits
        self._save_state(state, now)
        return window

    def sample_headroom(self) -> MachineHeadroomSample:
        """Sample live machine headroom enriched with active shared 429 windows."""
        now = self._clock()
        state = self._load_state(now)
        active_windows = self._limits_from_state(state)
        if self._headroom_sampler is not None:
            return self._headroom_sampler(active_windows)
        return sample_machine_headroom(
            self.sample_interval_seconds,
            active_429_windows=active_windows,
        )

    def request_admission(
        self,
        *,
        workspace: str = "",
        provider: str | None = None,
        wait_age_seconds: float = 0.0,
        acquire_lease: bool = True,
    ) -> HeadroomBrokerDecision:
        """Evaluate live headroom and optionally acquire an active workspace lease."""
        now = self._clock()
        state = self._load_state(now)
        active_windows = self._limits_from_state(state)

        leases: dict[str, dict[str, Any]] = state["leases"]
        total_active = len(leases)
        ws_active = sum(
            1 for entry in leases.values() if entry.get("workspace", "") == workspace
        )

        if self._headroom_sampler is not None:
            sample = self._headroom_sampler(active_windows)
        else:
            sample = sample_machine_headroom(
                self.sample_interval_seconds,
                active_429_windows=active_windows,
            )

        decision = evaluate_headroom_decision(
            sample,
            workspace=workspace,
            provider=provider,
            active_workspace_leases=ws_active,
            total_active_leases=total_active,
            wait_age_seconds=wait_age_seconds,
            now=now,
            cpu_pace_pct=self.cpu_pace_pct,
            ram_pace_pct=self.ram_pace_pct,
            gpu_pace_pct=self.gpu_pace_pct,
            vram_pace_pct=self.vram_pace_pct,
            cpu_defer_pct=self.cpu_defer_pct,
            ram_defer_pct=self.ram_defer_pct,
            gpu_defer_pct=self.gpu_defer_pct,
            vram_defer_pct=self.vram_defer_pct,
        )

        if decision.admitted and acquire_lease:
            lease_id = uuid.uuid4().hex
            leases[lease_id] = {
                "lease_id": lease_id,
                "workspace": workspace,
                "provider": provider,
                "acquired_at": now,
                "heartbeat_at": now,
            }
            self._save_state(state, now)
            return HeadroomBrokerDecision(
                action=decision.action,
                admitted=decision.admitted,
                retry_after_seconds=decision.retry_after_seconds,
                reason=decision.reason,
                workspace=decision.workspace,
                priority_score=decision.priority_score,
                active_workspace_leases=ws_active + 1,
                total_active_leases=total_active + 1,
                sample=decision.sample,
                timestamp=decision.timestamp,
                lease_id=lease_id,
            )

        return decision

    def heartbeat_lease(self, lease_id: str) -> bool:
        """Refresh a lease's heartbeat timestamp; returns False if absent or expired."""
        now = self._clock()
        state = self._load_state(now)
        entry = state["leases"].get(lease_id)
        if entry is None:
            return False
        entry["heartbeat_at"] = now
        self._save_state(state, now)
        return True

    def release_lease(self, lease_id: str) -> bool:
        """Release an active lease by ID; returns False if not found."""
        now = self._clock()
        state = self._load_state(now)
        if lease_id not in state["leases"]:
            return False
        del state["leases"][lease_id]
        self._save_state(state, now)
        return True

    def snapshot_state(self) -> dict[str, Any]:
        """Return pruned broker state summary with active leases and 429 windows."""
        now = self._clock()
        state = self._load_state(now)
        leases = state["leases"]
        workspace_counts: dict[str, int] = {}
        for entry in leases.values():
            ws = str(entry.get("workspace", ""))
            workspace_counts[ws] = workspace_counts.get(ws, 0) + 1
        return {
            "version": _STATE_SCHEMA_VERSION,
            "state_file": str(self.state_file),
            "ttl_seconds": self.ttl_seconds,
            "total_active_leases": len(leases),
            "workspace_lease_counts": workspace_counts,
            "active_429_count": len(state["rate_limits"]),
            "leases": dict(leases),
            "rate_limits": list(state["rate_limits"]),
        }

    def aggregate_cross_project_pressure_telemetry(
        self,
        *,
        repos: Sequence[str | Path | Mapping[str, Any]] = (),
        sample: MachineHeadroomSample | None = None,
        disk_readings: Mapping[str, Any] | Sequence[Any] | None = None,
        hygiene_receipts: Mapping[str, Mapping[str, Any]] | None = None,
        provider: str | None = None,
        now: float | None = None,
        warning_free_gb: float = 15.0,
        critical_free_gb: float = 5.0,
        warning_free_pct: float = 10.0,
        critical_free_pct: float = 5.0,
        disk_usage_fn: Callable[[str | Path], Any] | None = None,
    ) -> Any:
        """Aggregate cross-project live pressure telemetry using this broker."""
        from fractalpus.rsi_cockpit.cross_project_pressure_telemetry import (
            aggregate_cross_project_pressure_telemetry as _aggregate,
        )

        return _aggregate(
            self,
            repos=repos,
            sample=sample,
            disk_readings=disk_readings,
            hygiene_receipts=hygiene_receipts,
            provider=provider,
            now=now,
            warning_free_gb=warning_free_gb,
            critical_free_gb=critical_free_gb,
            warning_free_pct=warning_free_pct,
            critical_free_pct=critical_free_pct,
            disk_usage_fn=disk_usage_fn,
        )


HeadroomBroker = CrossProjectHeadroomBroker


__all__ = [
    "DEFAULT_BROKER_STATE_FILE",
    "DEFAULT_CPU_DEFER_PCT",
    "DEFAULT_CPU_PACE_PCT",
    "DEFAULT_GPU_DEFER_PCT",
    "DEFAULT_GPU_PACE_PCT",
    "DEFAULT_LEASE_TTL_SECONDS",
    "DEFAULT_RAM_DEFER_PCT",
    "DEFAULT_RAM_PACE_PCT",
    "DEFAULT_VRAM_DEFER_PCT",
    "DEFAULT_VRAM_PACE_PCT",
    "CrossProjectHeadroomBroker",
    "GpuHeadroomReading",
    "HeadroomBroker",
    "HeadroomBrokerDecision",
    "MachineHeadroomSample",
    "RetryAfterWindow",
    "evaluate_headroom_decision",
    "sample_gpu_headroom",
    "sample_machine_headroom",
]
