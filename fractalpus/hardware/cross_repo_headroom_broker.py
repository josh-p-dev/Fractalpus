"""Pure-stdlib cross-repo hardware headroom broker.

Coordinates live OS/hardware telemetry (RAM, CPU, GPU/VRAM) and weighted fair
resource arbitration across multiple concurrent Fractalpus repository tenants
without any artificial concurrency ceilings.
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
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.hardware.native_headroom_bridge import (
    evaluate_headroom as evaluate_headroom_gate,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

PRESSURE_AMPLE = "ample"
PRESSURE_ELEVATED = "elevated"
PRESSURE_PRESSURED = "pressured"
PRESSURE_CRITICAL = "critical"
PRESSURE_LEVELS: tuple[str, ...] = (
    PRESSURE_AMPLE,
    PRESSURE_ELEVATED,
    PRESSURE_PRESSURED,
    PRESSURE_CRITICAL,
)

DEFAULT_STALE_TTL_SECONDS = 30.0
DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0
DEFAULT_LOCK_STALE_SECONDS = 15.0
_MIN_DEMAND_WEIGHT = 0.01


def _utc_iso(epoch: float | None = None) -> str:
    ts = time.time() if epoch is None else epoch
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


@dataclass(frozen=True)
class HardwareHeadroomSnapshot:
    """Point-in-time OS and accelerator headroom telemetry."""

    measured_utc: str
    ram_total_mb: float | None
    ram_available_mb: float | None
    ram_used_pct: float | None
    cpu_count: int
    cpu_utilization_pct: float | None
    vram_total_mb: float | None
    vram_free_mb: float | None
    vram_used_pct: float | None
    gpu_utilization_pct: float | None
    gpu_backend: str
    gpu_available: bool
    gpu_names: tuple[str, ...]
    pressure_level: str
    pressure_score: float
    source: str = "live_os"

    def to_dict(self) -> dict[str, Any]:
        return {
            "measured_utc": self.measured_utc,
            "ram_total_mb": self.ram_total_mb,
            "ram_available_mb": self.ram_available_mb,
            "ram_used_pct": self.ram_used_pct,
            "cpu_count": self.cpu_count,
            "cpu_utilization_pct": self.cpu_utilization_pct,
            "vram_total_mb": self.vram_total_mb,
            "vram_free_mb": self.vram_free_mb,
            "vram_used_pct": self.vram_used_pct,
            "gpu_utilization_pct": self.gpu_utilization_pct,
            "gpu_backend": self.gpu_backend,
            "gpu_available": self.gpu_available,
            "gpu_names": list(self.gpu_names),
            "pressure_level": self.pressure_level,
            "pressure_score": self.pressure_score,
            "source": self.source,
        }


@dataclass(frozen=True)
class RepoTenantLease:
    """Heartbeat lease held by an active repository tenant."""

    repo_id: str
    repo_path: str
    pid: int
    heartbeat_utc: str
    heartbeat_epoch: float
    active_demand_weight: float = 1.0
    process_rss_mb: float | None = None
    process_cpu_pct: float | None = None
    vram_claimed_mb: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_id": self.repo_id,
            "repo_path": self.repo_path,
            "pid": self.pid,
            "heartbeat_utc": self.heartbeat_utc,
            "heartbeat_epoch": self.heartbeat_epoch,
            "active_demand_weight": self.active_demand_weight,
            "process_rss_mb": self.process_rss_mb,
            "process_cpu_pct": self.process_cpu_pct,
            "vram_claimed_mb": self.vram_claimed_mb,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RepoTenantLease:
        return cls(
            repo_id=str(data["repo_id"]),
            repo_path=str(data.get("repo_path", "")),
            pid=int(data["pid"]),
            heartbeat_utc=str(data["heartbeat_utc"]),
            heartbeat_epoch=float(data["heartbeat_epoch"]),
            active_demand_weight=float(data.get("active_demand_weight", 1.0)),
            process_rss_mb=(
                None if data.get("process_rss_mb") is None else float(data["process_rss_mb"])
            ),
            process_cpu_pct=(
                None if data.get("process_cpu_pct") is None else float(data["process_cpu_pct"])
            ),
            vram_claimed_mb=(
                None if data.get("vram_claimed_mb") is None else float(data["vram_claimed_mb"])
            ),
        )


@dataclass(frozen=True)
class HeadroomArbitration:
    """Weighted fair-share and dynamic pacing decision for a tenant."""

    repo_id: str
    pressure_level: str
    pressure_score: float
    active_tenants: int
    evicted_stale_tenants: tuple[str, ...]
    fair_ram_share_mb: float | None
    fair_vram_share_mb: float | None
    fair_cpu_share_pct: float
    pacing_multiplier: float
    should_backpressure: bool
    snapshot: HardwareHeadroomSnapshot
    retry_after_seconds: float = 0.0
    rate_limit_429_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_id": self.repo_id,
            "pressure_level": self.pressure_level,
            "pressure_score": self.pressure_score,
            "active_tenants": self.active_tenants,
            "evicted_stale_tenants": list(self.evicted_stale_tenants),
            "fair_ram_share_mb": self.fair_ram_share_mb,
            "fair_vram_share_mb": self.fair_vram_share_mb,
            "fair_cpu_share_pct": self.fair_cpu_share_pct,
            "pacing_multiplier": self.pacing_multiplier,
            "should_backpressure": self.should_backpressure,
            "retry_after_seconds": self.retry_after_seconds,
            "rate_limit_429_count": self.rate_limit_429_count,
            "snapshot": self.snapshot.to_dict(),
        }


def sample_os_ram_mb() -> tuple[float | None, float | None]:
    """Sample total and available system RAM in MiB using pure stdlib."""
    try:
        if sys.platform == "win32":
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
                mib = 1024.0 * 1024.0
                return (round(stat.ullTotalPhys / mib, 2), round(stat.ullAvailPhys / mib, 2))
            return (None, None)

        if sys.platform.startswith("linux"):
            meminfo_path = Path("/proc/meminfo")
            if meminfo_path.is_file():
                values_kb: dict[str, float] = {}
                for line in meminfo_path.read_text(encoding="utf-8").splitlines():
                    if ":" not in line:
                        continue
                    key, rest = line.split(":", 1)
                    parts = rest.strip().split()
                    if parts:
                        try:
                            values_kb[key.strip()] = float(parts[0])
                        except ValueError:
                            continue
                total_kb = values_kb.get("MemTotal")
                avail_kb = values_kb.get("MemAvailable")
                if avail_kb is None and "MemFree" in values_kb:
                    avail_kb = (
                        values_kb["MemFree"]
                        + values_kb.get("Buffers", 0.0)
                        + values_kb.get("Cached", 0.0)
                    )
                if total_kb is not None and avail_kb is not None:
                    return (round(total_kb / 1024.0, 2), round(avail_kb / 1024.0, 2))
            return (None, None)

        if sys.platform == "darwin":
            total_proc = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if total_proc.returncode != 0 or not total_proc.stdout.strip():
                return (None, None)
            total_bytes = float(total_proc.stdout.strip())
            mib = 1024.0 * 1024.0
            total_mb = round(total_bytes / mib, 2)

            vm_proc = subprocess.run(
                ["vm_stat"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if vm_proc.returncode != 0 or not vm_proc.stdout:
                return (total_mb, None)
            page_size = 4096.0
            free_pages = 0.0
            inactive_pages = 0.0
            speculative_pages = 0.0
            for line in vm_proc.stdout.splitlines():
                if "page size of" in line:
                    tokens = line.split()
                    for idx, tok in enumerate(tokens):
                        if tok == "of" and idx + 1 < len(tokens):
                            try:
                                page_size = float(tokens[idx + 1])
                            except ValueError:
                                pass
                elif line.startswith("Pages free:"):
                    free_pages = float(line.split(":", 1)[1].strip().rstrip("."))
                elif line.startswith("Pages inactive:"):
                    inactive_pages = float(line.split(":", 1)[1].strip().rstrip("."))
                elif line.startswith("Pages speculative:"):
                    speculative_pages = float(line.split(":", 1)[1].strip().rstrip("."))
            avail_bytes = (free_pages + inactive_pages + speculative_pages) * page_size
            return (total_mb, round(avail_bytes / mib, 2))
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return (None, None)
    return (None, None)


def sample_os_cpu_pct() -> float | None:
    """Sample system CPU utilization percentage [0.0, 100.0] using pure stdlib."""
    try:
        if sys.platform == "win32":
            class _FileTime(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", ctypes.c_ulong),
                    ("dwHighDateTime", ctypes.c_ulong),
                ]

            def _ft_to_int(ft: _FileTime) -> int:
                return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

            def _read_times() -> tuple[int, int, int] | None:
                idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
                ok = ctypes.windll.kernel32.GetSystemTimes(
                    ctypes.byref(idle),
                    ctypes.byref(kernel),
                    ctypes.byref(user),
                )
                if not ok:
                    return None
                return (_ft_to_int(idle), _ft_to_int(kernel), _ft_to_int(user))

            first = _read_times()
            if first is None:
                return None
            time.sleep(0.05)
            second = _read_times()
            if second is None:
                return None
            idle_delta = second[0] - first[0]
            kernel_delta = second[1] - first[1]
            user_delta = second[2] - first[2]
            total = kernel_delta + user_delta
            if total <= 0:
                return 0.0
            busy = max(0, total - idle_delta)
            pct = (busy / total) * 100.0
            return round(min(100.0, max(0.0, pct)), 2)

        if hasattr(os, "getloadavg"):
            load_1m = os.getloadavg()[0]
            cpu_count = max(1, os.cpu_count() or 1)
            pct = (load_1m / cpu_count) * 100.0
            return round(min(100.0, max(0.0, pct)), 2)
    except (OSError, ValueError, AttributeError):
        return None
    return None


def sample_gpu_vram_telemetry() -> dict[str, Any]:
    """Sample GPU VRAM and utilization via optional nvidia-smi CLI."""
    unavailable: dict[str, Any] = {
        "gpu_available": False,
        "gpu_backend": "none",
        "gpu_names": (),
        "vram_total_mb": None,
        "vram_free_mb": None,
        "vram_used_pct": None,
        "gpu_utilization_pct": None,
    }
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return unavailable

    try:
        proc = subprocess.run(
            [
                nvidia_smi,
                "--query-gpu=name,memory.total,memory.free,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return unavailable

        names: list[str] = []
        total_mb = 0.0
        free_mb = 0.0
        utils: list[float] = []
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = [part.strip() for part in line.split(",")]
            if len(parts) < 4:
                continue
            name, mem_total_s, mem_free_s, util_s = parts[:4]
            names.append(name)
            try:
                total_mb += float(mem_total_s)
                free_mb += float(mem_free_s)
            except ValueError:
                continue
            try:
                utils.append(float(util_s))
            except ValueError:
                pass

        if not names:
            return unavailable

        vram_used_pct: float | None = None
        if total_mb > 0.0:
            used_pct = ((total_mb - free_mb) / total_mb) * 100.0
            vram_used_pct = round(min(100.0, max(0.0, used_pct)), 2)

        gpu_util_pct: float | None = None
        if utils:
            gpu_util_pct = round(min(100.0, max(0.0, max(utils))), 2)

        return {
            "gpu_available": True,
            "gpu_backend": "cuda",
            "gpu_names": tuple(names),
            "vram_total_mb": round(total_mb, 2) if total_mb > 0.0 else None,
            "vram_free_mb": round(free_mb, 2) if total_mb > 0.0 else None,
            "vram_used_pct": vram_used_pct,
            "gpu_utilization_pct": gpu_util_pct,
        }
    except (OSError, subprocess.SubprocessError, ValueError):
        return unavailable


def compute_pressure_state(
    ram_used_pct: float | None,
    cpu_utilization_pct: float | None,
    vram_used_pct: float | None,
    gpu_utilization_pct: float | None,
) -> tuple[str, float]:
    """Derive (pressure_level, pressure_score) from live utilization metrics."""
    metrics = [
        value
        for value in (ram_used_pct, cpu_utilization_pct, vram_used_pct, gpu_utilization_pct)
        if value is not None
    ]
    if not metrics:
        return (PRESSURE_AMPLE, 0.0)

    normalized = [min(1.0, max(0.0, float(metric) / 100.0)) for metric in metrics]
    score = round(max(normalized), 4)
    if score < 0.60:
        return (PRESSURE_AMPLE, score)
    if score < 0.75:
        return (PRESSURE_ELEVATED, score)
    if score < 0.90:
        return (PRESSURE_PRESSURED, score)
    return (PRESSURE_CRITICAL, score)


def sample_hardware_headroom(
    *,
    ram_sampler: Callable[[], tuple[float | None, float | None]] | None = None,
    cpu_sampler: Callable[[], float | None] | None = None,
    gpu_sampler: Callable[[], Mapping[str, Any]] | None = None,
    gpu_backend_override: str | None = None,
    gpu_available_override: bool | None = None,
    gpu_names_override: tuple[str, ...] | list[str] | None = None,
) -> HardwareHeadroomSnapshot:
    """Capture a full HardwareHeadroomSnapshot from live or injected samplers."""
    ram_total_mb, ram_available_mb = (ram_sampler or sample_os_ram_mb)()
    ram_used_pct: float | None = None
    if ram_total_mb is not None and ram_available_mb is not None and ram_total_mb > 0.0:
        used_pct = ((ram_total_mb - ram_available_mb) / ram_total_mb) * 100.0
        ram_used_pct = round(min(100.0, max(0.0, used_pct)), 2)

    cpu_count = max(1, os.cpu_count() or 1)
    cpu_utilization_pct = (cpu_sampler or sample_os_cpu_pct)()

    gpu_info = (gpu_sampler or sample_gpu_vram_telemetry)()
    vram_total_mb = gpu_info.get("vram_total_mb")
    vram_free_mb = gpu_info.get("vram_free_mb")
    vram_used_pct = gpu_info.get("vram_used_pct")
    if (
        vram_used_pct is None
        and vram_total_mb is not None
        and vram_free_mb is not None
        and float(vram_total_mb) > 0.0
    ):
        vram_pct = ((float(vram_total_mb) - float(vram_free_mb)) / float(vram_total_mb)) * 100.0
        vram_used_pct = round(min(100.0, max(0.0, vram_pct)), 2)

    gpu_utilization_pct = gpu_info.get("gpu_utilization_pct")
    raw_backend = (
        gpu_backend_override
        if gpu_backend_override is not None
        else gpu_info.get("gpu_backend")
    )
    gpu_backend = None if raw_backend is None else str(raw_backend)
    gpu_available = (
        gpu_available_override
        if gpu_available_override is not None
        else bool(gpu_info.get("gpu_available", False))
    )
    raw_names = (
        gpu_names_override if gpu_names_override is not None else gpu_info.get("gpu_names", ())
    )
    gpu_names = tuple(str(name) for name in raw_names)

    pressure_level, pressure_score = compute_pressure_state(
        ram_used_pct,
        cpu_utilization_pct,
        None if vram_used_pct is None else float(vram_used_pct),
        None if gpu_utilization_pct is None else float(gpu_utilization_pct),
    )

    return HardwareHeadroomSnapshot(
        measured_utc=_utc_iso(),
        ram_total_mb=None if ram_total_mb is None else float(ram_total_mb),
        ram_available_mb=None if ram_available_mb is None else float(ram_available_mb),
        ram_used_pct=ram_used_pct,
        cpu_count=cpu_count,
        cpu_utilization_pct=None if cpu_utilization_pct is None else float(cpu_utilization_pct),
        vram_total_mb=None if vram_total_mb is None else float(vram_total_mb),
        vram_free_mb=None if vram_free_mb is None else float(vram_free_mb),
        vram_used_pct=None if vram_used_pct is None else float(vram_used_pct),
        gpu_utilization_pct=None if gpu_utilization_pct is None else float(gpu_utilization_pct),
        gpu_backend=gpu_backend,
        gpu_available=gpu_available,
        gpu_names=gpu_names,
        pressure_level=pressure_level,
        pressure_score=pressure_score,
        source="live_os",
    )


class CrossRepoHeadroomBroker:
    """Atomic cross-repository tenant lease and hardware headroom arbitrator."""

    def __init__(
        self,
        broker_dir: Path | str | None = None,
        *,
        stale_ttl_seconds: float = DEFAULT_STALE_TTL_SECONDS,
        telemetry_sampler: Callable[[], HardwareHeadroomSnapshot] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if stale_ttl_seconds <= 0:
            raise ValueError("stale_ttl_seconds must be positive")
        self.broker_dir = (
            Path(tempfile.gettempdir()) / "fractalpus_headroom_broker"
            if broker_dir is None
            else Path(broker_dir)
        )
        self.tenants_path = self.broker_dir / "tenants.json"
        self.lock_path = self.broker_dir / "tenants.lock"
        self.stale_ttl_seconds = float(stale_ttl_seconds)
        self._telemetry_sampler = telemetry_sampler or sample_hardware_headroom
        self._clock = clock

    def _acquire_lock(self) -> None:
        self.broker_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + DEFAULT_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_RDWR,
                )
                try:
                    payload = f"{os.getpid()} {time.time()}\n".encode()
                    os.write(fd, payload)
                finally:
                    os.close(fd)
                return
            except FileExistsError:
                try:
                    stat = self.lock_path.stat()
                    if (time.time() - stat.st_mtime) > DEFAULT_LOCK_STALE_SECONDS:
                        try:
                            self.lock_path.unlink()
                        except FileNotFoundError:
                            pass
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out acquiring headroom broker lock: {self.lock_path}"
                    )
                time.sleep(0.01)

    def _release_lock(self) -> None:
        try:
            self.lock_path.unlink()
        except FileNotFoundError:
            pass

    def _load_tenants_unlocked(self) -> dict[str, RepoTenantLease]:
        if not self.tenants_path.is_file():
            return {}
        try:
            raw = json.loads(self.tenants_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        raw_tenants = raw.get("tenants", {})
        if not isinstance(raw_tenants, dict):
            return {}
        tenants: dict[str, RepoTenantLease] = {}
        for repo_id, entry in raw_tenants.items():
            if not isinstance(entry, Mapping):
                continue
            try:
                tenants[str(repo_id)] = RepoTenantLease.from_dict(entry)
            except (KeyError, TypeError, ValueError):
                continue
        return tenants

    def _save_tenants_unlocked(self, tenants: Mapping[str, RepoTenantLease]) -> None:
        self.broker_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_utc": _utc_iso(self._clock()),
            "tenants": {repo_id: lease.to_dict() for repo_id, lease in tenants.items()},
        }
        tmp_path = self.broker_dir / f"tenants.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        serialized = json.dumps(payload, indent=2, sort_keys=True)
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.tenants_path)

    def _evict_stale_from_map(
        self,
        tenants: dict[str, RepoTenantLease],
        now: float,
    ) -> tuple[str, ...]:
        evicted: list[str] = []
        for repo_id in list(tenants.keys()):
            lease = tenants[repo_id]
            if (now - lease.heartbeat_epoch) > self.stale_ttl_seconds:
                del tenants[repo_id]
                evicted.append(repo_id)
        evicted.sort()
        return tuple(evicted)

    def heartbeat(
        self,
        repo_id: str,
        *,
        repo_path: str = "",
        pid: int | None = None,
        active_demand_weight: float = 1.0,
        process_rss_mb: float | None = None,
        process_cpu_pct: float | None = None,
        vram_claimed_mb: float | None = None,
    ) -> RepoTenantLease:
        """Register or refresh a tenant lease atomically."""
        if not repo_id or not repo_id.strip():
            raise ValueError("repo_id must be a non-empty string")
        weight = max(_MIN_DEMAND_WEIGHT, float(active_demand_weight))
        now = float(self._clock())
        lease = RepoTenantLease(
            repo_id=repo_id,
            repo_path=repo_path,
            pid=os.getpid() if pid is None else int(pid),
            heartbeat_utc=_utc_iso(now),
            heartbeat_epoch=now,
            active_demand_weight=weight,
            process_rss_mb=process_rss_mb,
            process_cpu_pct=process_cpu_pct,
            vram_claimed_mb=vram_claimed_mb,
        )
        self._acquire_lock()
        try:
            tenants = self._load_tenants_unlocked()
            tenants[repo_id] = lease
            self._save_tenants_unlocked(tenants)
        finally:
            self._release_lock()
        return lease

    def release(self, repo_id: str) -> bool:
        """Release a tenant lease if present."""
        self._acquire_lock()
        try:
            tenants = self._load_tenants_unlocked()
            if repo_id not in tenants:
                return False
            del tenants[repo_id]
            self._save_tenants_unlocked(tenants)
            return True
        finally:
            self._release_lock()

    def evict_stale_tenants(self) -> tuple[str, ...]:
        """Remove and return repo_ids whose heartbeat exceeded stale_ttl_seconds."""
        now = float(self._clock())
        self._acquire_lock()
        try:
            tenants = self._load_tenants_unlocked()
            evicted = self._evict_stale_from_map(tenants, now)
            if evicted:
                self._save_tenants_unlocked(tenants)
            return evicted
        finally:
            self._release_lock()

    def list_active_tenants(self) -> tuple[RepoTenantLease, ...]:
        """Return currently active (non-stale) tenant leases sorted by repo_id."""
        now = float(self._clock())
        self._acquire_lock()
        try:
            tenants = self._load_tenants_unlocked()
        finally:
            self._release_lock()
        active = [
            lease
            for lease in tenants.values()
            if (now - lease.heartbeat_epoch) <= self.stale_ttl_seconds
        ]
        active.sort(key=lambda lease: lease.repo_id)
        return tuple(active)

    def arbitrate(
        self,
        repo_id: str,
        *,
        repo_path: str = "",
        active_demand_weight: float = 1.0,
        process_rss_mb: float | None = None,
        process_cpu_pct: float | None = None,
        vram_claimed_mb: float | None = None,
        retry_after_seconds: float = 0.0,
        rate_limit_429_count: int = 0,
    ) -> HeadroomArbitration:
        """Refresh lease, evict stale tenants, sample hardware, and compute fair shares."""
        if not repo_id or not repo_id.strip():
            raise ValueError("repo_id must be a non-empty string")
        weight = max(_MIN_DEMAND_WEIGHT, float(active_demand_weight))
        now = float(self._clock())
        lease = RepoTenantLease(
            repo_id=repo_id,
            repo_path=repo_path,
            pid=os.getpid(),
            heartbeat_utc=_utc_iso(now),
            heartbeat_epoch=now,
            active_demand_weight=weight,
            process_rss_mb=process_rss_mb,
            process_cpu_pct=process_cpu_pct,
            vram_claimed_mb=vram_claimed_mb,
        )

        self._acquire_lock()
        try:
            tenants = self._load_tenants_unlocked()
            tenants[repo_id] = lease
            evicted = self._evict_stale_from_map(tenants, now)
            self._save_tenants_unlocked(tenants)
            active_tenants = tuple(sorted(tenants.values(), key=lambda item: item.repo_id))
        finally:
            self._release_lock()

        hw_snapshot = self._telemetry_sampler()

        total_weight = sum(
            max(_MIN_DEMAND_WEIGHT, tenant.active_demand_weight) for tenant in active_tenants
        )
        weight_ratio = weight / total_weight if total_weight > 0.0 else 1.0

        fair_ram_share_mb = (
            None
            if hw_snapshot.ram_available_mb is None
            else round(hw_snapshot.ram_available_mb * weight_ratio, 2)
        )
        fair_vram_share_mb = (
            None
            if hw_snapshot.vram_free_mb is None
            else round(hw_snapshot.vram_free_mb * weight_ratio, 2)
        )
        fair_cpu_share_pct = round(100.0 * weight_ratio, 2)

        pacing_multiplier, should_backpressure = _compute_pacing(
            pressure_level=hw_snapshot.pressure_level,
            pressure_score=hw_snapshot.pressure_score,
            active_tenant_count=len(active_tenants),
        )
        retry_after = max(0.0, float(retry_after_seconds))
        rl_429 = max(0, int(rate_limit_429_count))
        if retry_after > 0.0 or rl_429 > 0:
            rate_penalty = 1.0 + (retry_after / 5.0) + (rl_429 * 0.5)
            pacing_multiplier = round(max(pacing_multiplier, rate_penalty), 4)
            should_backpressure = True

        return HeadroomArbitration(
            repo_id=repo_id,
            pressure_level=hw_snapshot.pressure_level,
            pressure_score=hw_snapshot.pressure_score,
            active_tenants=len(active_tenants),
            evicted_stale_tenants=evicted,
            fair_ram_share_mb=fair_ram_share_mb,
            fair_vram_share_mb=fair_vram_share_mb,
            fair_cpu_share_pct=fair_cpu_share_pct,
            pacing_multiplier=pacing_multiplier,
            should_backpressure=should_backpressure,
            snapshot=hw_snapshot,
            retry_after_seconds=retry_after,
            rate_limit_429_count=rl_429,
        )

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of broker state and live hardware."""
        active = self.list_active_tenants()
        hw = self._telemetry_sampler()
        return {
            "broker_dir": str(self.broker_dir),
            "stale_ttl_seconds": self.stale_ttl_seconds,
            "active_tenants": [tenant.to_dict() for tenant in active],
            "hardware": hw.to_dict(),
        }

    def allocate_wave_headroom(
        self,
        repo_id: str,
        requested_agents: int,
        *,
        repo_path: str = "",
        active_demand_weight: float = 1.0,
        process_rss_mb: float | None = None,
        process_cpu_pct: float | None = None,
        vram_claimed_mb: float | None = None,
        ram_per_agent_mb: float = 128.0,
        vram_per_agent_mb: float = 0.0,
        cpu_cores_per_agent: float = 0.0,
        retry_after_seconds: float = 0.0,
        rate_limit_429_count: int = 0,
        ram_headroom_reserve_ratio: float = 0.15,
        vram_headroom_reserve_ratio: float = 0.10,
    ) -> WaveConcurrencyRecommendation:
        """Arbitrate tenant headroom and recommend telemetry-governed wave concurrency.

        Scales dynamically to multi-hundred-agent waves based purely on live
        RAM/CPU/VRAM/rate-limit headroom and weighted multi-tenant shares with
        zero static slot caps.
        """
        arbitration = self.arbitrate(
            repo_id,
            repo_path=repo_path,
            active_demand_weight=active_demand_weight,
            process_rss_mb=process_rss_mb,
            process_cpu_pct=process_cpu_pct,
            vram_claimed_mb=vram_claimed_mb,
        )
        return recommend_wave_concurrency(
            requested_agents,
            snapshot=arbitration.snapshot,
            fair_ram_share_mb=arbitration.fair_ram_share_mb,
            fair_vram_share_mb=arbitration.fair_vram_share_mb,
            fair_cpu_share_pct=arbitration.fair_cpu_share_pct,
            active_tenants=arbitration.active_tenants,
            ram_per_agent_mb=ram_per_agent_mb,
            vram_per_agent_mb=vram_per_agent_mb,
            cpu_cores_per_agent=cpu_cores_per_agent,
            retry_after_seconds=retry_after_seconds,
            rate_limit_429_count=rate_limit_429_count,
            ram_headroom_reserve_ratio=ram_headroom_reserve_ratio,
            vram_headroom_reserve_ratio=vram_headroom_reserve_ratio,
        )

    def evaluate_scaling_gate(
        self,
        tenant_id: str,
        *,
        requested_seats: int = 1,
        ram_mb_per_seat: float = 512.0,
        vram_mb_per_seat: float = 0.0,
        cpu_pct_per_seat: float = 5.0,
        is_sibling_swarm: bool = False,
        gate: Any | None = None,
    ) -> Any:
        """Evaluate live headroom scaling admission for a tenant via LiveHeadroomScalingGate."""
        from fractalpus.hardware.live_headroom_scaling_gate import (
            LiveHeadroomScalingGate,
            SeatResourceDemand,
            evaluate_live_headroom_scaling,
        )

        snapshot = self._telemetry_sampler()
        if gate is not None:
            demand = SeatResourceDemand(
                tenant_id=tenant_id,
                requested_seats=requested_seats,
                ram_mb_per_seat=ram_mb_per_seat,
                vram_mb_per_seat=vram_mb_per_seat,
                cpu_pct_per_seat=cpu_pct_per_seat,
                is_sibling_swarm=is_sibling_swarm,
            )
            return gate.evaluate(demand, snapshot=snapshot)
        return evaluate_live_headroom_scaling(
            tenant_id,
            requested_seats=requested_seats,
            ram_mb_per_seat=ram_mb_per_seat,
            vram_mb_per_seat=vram_mb_per_seat,
            cpu_pct_per_seat=cpu_pct_per_seat,
            is_sibling_swarm=is_sibling_swarm,
            snapshot=snapshot,
            gate=LiveHeadroomScalingGate(),
        )


@dataclass(frozen=True)
class WaveConcurrencyRecommendation:
    """Telemetry-governed wave concurrency decision with zero static slot caps."""

    requested_agents: int
    recommended_concurrency: int
    batch_size: int
    pressure_level: str
    pressure_score: float
    active_tenants: int
    limiting_factor: str
    pacing_multiplier: float
    retry_after_seconds: float
    should_backpressure: bool
    fair_ram_share_mb: float | None
    fair_vram_share_mb: float | None
    fair_cpu_share_pct: float
    ram_budget_agents: int | None
    vram_budget_agents: int | None
    cpu_budget_agents: int | None
    rate_limit_budget_agents: int | None
    snapshot: HardwareHeadroomSnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_agents": self.requested_agents,
            "recommended_concurrency": self.recommended_concurrency,
            "batch_size": self.batch_size,
            "pressure_level": self.pressure_level,
            "pressure_score": self.pressure_score,
            "active_tenants": self.active_tenants,
            "limiting_factor": self.limiting_factor,
            "pacing_multiplier": self.pacing_multiplier,
            "retry_after_seconds": self.retry_after_seconds,
            "should_backpressure": self.should_backpressure,
            "fair_ram_share_mb": self.fair_ram_share_mb,
            "fair_vram_share_mb": self.fair_vram_share_mb,
            "fair_cpu_share_pct": self.fair_cpu_share_pct,
            "ram_budget_agents": self.ram_budget_agents,
            "vram_budget_agents": self.vram_budget_agents,
            "cpu_budget_agents": self.cpu_budget_agents,
            "rate_limit_budget_agents": self.rate_limit_budget_agents,
            "snapshot": self.snapshot.to_dict(),
        }


def recommend_wave_concurrency(
    requested_agents: int,
    *,
    snapshot: HardwareHeadroomSnapshot | None = None,
    fair_ram_share_mb: float | None = None,
    fair_vram_share_mb: float | None = None,
    fair_cpu_share_pct: float = 100.0,
    active_tenants: int = 1,
    ram_per_agent_mb: float = 128.0,
    vram_per_agent_mb: float = 0.0,
    cpu_cores_per_agent: float = 0.0,
    retry_after_seconds: float = 0.0,
    rate_limit_429_count: int = 0,
    ram_headroom_reserve_ratio: float = 0.15,
    vram_headroom_reserve_ratio: float = 0.10,
) -> WaveConcurrencyRecommendation:
    """Compute telemetry-governed wave concurrency without any static slot caps.

    Governs multi-hundred-agent waves strictly from live RAM, CPU, VRAM, and
    API rate-limit (``retry_after_seconds`` / HTTP 429) telemetry.
    """
    hw = snapshot if snapshot is not None else sample_hardware_headroom()
    req = max(0, int(requested_agents))
    tenants = max(1, int(active_tenants))
    retry_after = max(0.0, float(retry_after_seconds))
    rl_429 = max(0, int(rate_limit_429_count))

    pacing_multiplier, should_backpressure = _compute_pacing(
        pressure_level=hw.pressure_level,
        pressure_score=hw.pressure_score,
        active_tenant_count=tenants,
    )

    if req == 0:
        return WaveConcurrencyRecommendation(
            requested_agents=0,
            recommended_concurrency=0,
            batch_size=0,
            pressure_level=hw.pressure_level,
            pressure_score=hw.pressure_score,
            active_tenants=tenants,
            limiting_factor="none",
            pacing_multiplier=pacing_multiplier,
            retry_after_seconds=retry_after,
            should_backpressure=should_backpressure or retry_after > 0.0 or rl_429 > 0,
            fair_ram_share_mb=fair_ram_share_mb,
            fair_vram_share_mb=fair_vram_share_mb,
            fair_cpu_share_pct=round(float(fair_cpu_share_pct), 2),
            ram_budget_agents=None,
            vram_budget_agents=None,
            cpu_budget_agents=None,
            rate_limit_budget_agents=None,
            snapshot=hw,
        )

    effective_ram_mb = fair_ram_share_mb if fair_ram_share_mb is not None else hw.ram_available_mb
    ram_budget_agents: int | None = None
    ram_exhausted = False
    if effective_ram_mb is not None and ram_per_agent_mb > 0.0:
        reserve = max(0.0, min(0.95, float(ram_headroom_reserve_ratio)))
        usable_ram = max(0.0, float(effective_ram_mb) * (1.0 - reserve))
        if float(effective_ram_mb) <= 0.0 or usable_ram < float(ram_per_agent_mb):
            ram_budget_agents = 0
            ram_exhausted = True
            should_backpressure = True
        else:
            ram_budget_agents = int(usable_ram // float(ram_per_agent_mb))

    effective_vram_mb = fair_vram_share_mb if fair_vram_share_mb is not None else hw.vram_free_mb
    vram_budget_agents: int | None = None
    if effective_vram_mb is not None and vram_per_agent_mb > 0.0:
        reserve = max(0.0, min(0.95, float(vram_headroom_reserve_ratio)))
        usable_vram = max(0.0, float(effective_vram_mb) * (1.0 - reserve))
        vram_budget_agents = max(1, int(usable_vram // float(vram_per_agent_mb)))

    cpu_budget_agents: int | None = None
    if cpu_cores_per_agent > 0.0:
        cpu_free_fraction = (
            1.0
            if hw.cpu_utilization_pct is None
            else max(0.05, (100.0 - float(hw.cpu_utilization_pct)) / 100.0)
        )
        tenant_cores = max(
            0.1,
            float(hw.cpu_count) * (max(1.0, min(100.0, float(fair_cpu_share_pct))) / 100.0),
        )
        usable_cores = tenant_cores * cpu_free_fraction
        cpu_budget_agents = max(1, int(usable_cores / float(cpu_cores_per_agent)))

    rate_limit_budget_agents: int | None = None
    if retry_after > 0.0 or rl_429 > 0:
        rate_penalty = 1.0 + (retry_after / 5.0) + (rl_429 * 0.5)
        rate_limit_budget_agents = max(1, int(req / rate_penalty))
        pacing_multiplier = round(max(pacing_multiplier, rate_penalty), 4)
        should_backpressure = True

    if ram_exhausted or hw.pressure_level == PRESSURE_CRITICAL:
        return WaveConcurrencyRecommendation(
            requested_agents=req,
            recommended_concurrency=0,
            batch_size=0,
            pressure_level=hw.pressure_level,
            pressure_score=hw.pressure_score,
            active_tenants=tenants,
            limiting_factor="ram" if ram_exhausted else "pressure",
            pacing_multiplier=pacing_multiplier,
            retry_after_seconds=retry_after,
            should_backpressure=True,
            fair_ram_share_mb=fair_ram_share_mb,
            fair_vram_share_mb=fair_vram_share_mb,
            fair_cpu_share_pct=round(float(fair_cpu_share_pct), 2),
            ram_budget_agents=ram_budget_agents,
            vram_budget_agents=vram_budget_agents,
            cpu_budget_agents=cpu_budget_agents,
            rate_limit_budget_agents=rate_limit_budget_agents,
            snapshot=hw,
        )

    pressure_budget_agents: int | None = None
    if hw.pressure_level != PRESSURE_AMPLE and pacing_multiplier > 1.0:
        pressure_budget_agents = max(1, int(req / pacing_multiplier))

    recommended = req
    limiting_factor = "none"
    for factor_name, budget in (
        ("rate_limit", rate_limit_budget_agents),
        ("ram", ram_budget_agents),
        ("vram", vram_budget_agents),
        ("cpu", cpu_budget_agents),
        ("pressure", pressure_budget_agents),
    ):
        if budget is not None and budget < recommended:
            recommended = budget
            limiting_factor = factor_name

    recommended = max(1, min(req, recommended))

    return WaveConcurrencyRecommendation(
        requested_agents=req,
        recommended_concurrency=recommended,
        batch_size=recommended,
        pressure_level=hw.pressure_level,
        pressure_score=hw.pressure_score,
        active_tenants=tenants,
        limiting_factor=limiting_factor,
        pacing_multiplier=pacing_multiplier,
        retry_after_seconds=retry_after,
        should_backpressure=should_backpressure,
        fair_ram_share_mb=fair_ram_share_mb,
        fair_vram_share_mb=fair_vram_share_mb,
        fair_cpu_share_pct=round(float(fair_cpu_share_pct), 2),
        ram_budget_agents=ram_budget_agents,
        vram_budget_agents=vram_budget_agents,
        cpu_budget_agents=cpu_budget_agents,
        rate_limit_budget_agents=rate_limit_budget_agents,
        snapshot=hw,
    )


def _compute_pacing(
    *,
    pressure_level: str,
    pressure_score: float,
    active_tenant_count: int,
) -> tuple[float, bool]:
    """Compute dynamic pacing multiplier >= 1.0 and backpressure signal."""
    if pressure_level == PRESSURE_AMPLE:
        return (1.0, False)

    excess = max(0.0, pressure_score - 0.60)
    contention = 1.0 + max(0, active_tenant_count - 1) * 0.25

    if pressure_level == PRESSURE_ELEVATED:
        multiplier = 1.0 + max(0.1, excess * 2.0) * contention
        return (round(max(1.0, multiplier), 4), False)
    if pressure_level == PRESSURE_PRESSURED:
        multiplier = 1.5 + (excess * 4.0) * contention
        return (round(max(1.0, multiplier), 4), True)
    multiplier = 2.5 + (excess * 6.0) * contention
    return (round(max(1.0, multiplier), 4), True)


def check_headroom_gate(
    *,
    ram_used_pct: float = 0.0,
    cpu_used_pct: float = 0.0,
    latency_ms: float = 0.0,
    rate_limit_429: bool = False,
    retry_after_s: float = 0.0,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Evaluate real-time headroom pressure via ``headroom_s0`` native bridge."""
    return evaluate_headroom_gate(
        {
            "ram_used_pct": ram_used_pct,
            "cpu_used_pct": cpu_used_pct,
            "latency_ms": latency_ms,
            "rate_limit_429": rate_limit_429,
            "retry_after_s": retry_after_s,
        },
        prefer_native=prefer_native,
    )


__all__ = [
    "DEFAULT_LOCK_STALE_SECONDS",
    "DEFAULT_LOCK_TIMEOUT_SECONDS",
    "DEFAULT_STALE_TTL_SECONDS",
    "PRESSURE_AMPLE",
    "PRESSURE_CRITICAL",
    "PRESSURE_ELEVATED",
    "PRESSURE_LEVELS",
    "PRESSURE_PRESSURED",
    "CrossRepoHeadroomBroker",
    "HardwareHeadroomSnapshot",
    "HeadroomArbitration",
    "RepoTenantLease",
    "WaveConcurrencyRecommendation",
    "check_headroom_gate",
    "compute_pressure_state",
    "evaluate_headroom_gate",
    "recommend_wave_concurrency",
    "sample_gpu_vram_telemetry",
    "sample_hardware_headroom",
    "sample_os_cpu_pct",
    "sample_os_ram_mb",
]
