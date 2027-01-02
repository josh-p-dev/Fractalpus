"""Host resource probing, dynamic concurrency admission, and per-host rate limiting."""

from __future__ import annotations

import asyncio
import ctypes
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from .constants import (
    _BROWSER_MODES,
    DEFAULT_BROWSER_SOURCE_RAM_MB,
    DEFAULT_LIGHTWEIGHT_SOURCE_RAM_MB,
    DEFAULT_MAX_PER_DOMAIN,
    DEFAULT_RAM_HEADROOM_FLOOR_MB,
    DEFAULT_RAM_HEADROOM_FRACTION,
    MIN_HOST_INTERVAL_MS,
)


def probe_host_resources() -> dict[str, Any]:
    """Return live OS free/total physical RAM (MiB) and CPU thread count (pure stdlib)."""
    cpu_count = max(1, os.cpu_count() or 1)
    platform = sys.platform
    total_ram_mb: float | None = None
    free_ram_mb: float | None = None
    probe_source = "fallback_unknown"

    try:
        if platform == "win32":

            class _MEMORYSTATUSEX(ctypes.Structure):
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

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                total_ram_mb = round(stat.ullTotalPhys / (1024.0 * 1024.0), 2)
                free_ram_mb = round(stat.ullAvailPhys / (1024.0 * 1024.0), 2)
                probe_source = "win32_GlobalMemoryStatusEx"
        elif platform.startswith("linux"):
            meminfo_path = Path("/proc/meminfo")
            if meminfo_path.is_file():
                kv: dict[str, float] = {}
                for line in meminfo_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    m = re.match(r"^([A-Za-z_]+):\s+(\d+)\s*kB", line)
                    if m:
                        kv[m.group(1)] = float(m.group(2)) / 1024.0
                if "MemTotal" in kv:
                    total_ram_mb = round(kv["MemTotal"], 2)
                if "MemAvailable" in kv:
                    free_ram_mb = round(kv["MemAvailable"], 2)
                elif "MemFree" in kv:
                    free_ram_mb = round(
                        kv["MemFree"] + kv.get("Buffers", 0.0) + kv.get("Cached", 0.0),
                        2,
                    )
                if total_ram_mb is not None or free_ram_mb is not None:
                    probe_source = "linux_proc_meminfo"
        elif platform == "darwin":
            tot_proc = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if tot_proc.returncode == 0 and tot_proc.stdout.strip().isdigit():
                total_ram_mb = round(int(tot_proc.stdout.strip()) / (1024.0 * 1024.0), 2)
            vm_proc = subprocess.run(
                ["vm_stat"],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            if vm_proc.returncode == 0 and vm_proc.stdout:
                page_size = 4096
                m_ps = re.search(r"page size of (\d+) bytes", vm_proc.stdout)
                if m_ps:
                    page_size = int(m_ps.group(1))
                free_pages = 0
                for label in ("Pages free", "Pages inactive", "Pages speculative"):
                    m_pg = re.search(rf"^{re.escape(label)}:\s+(\d+)\.", vm_proc.stdout, re.MULTILINE)
                    if m_pg:
                        free_pages += int(m_pg.group(1))
                if free_pages > 0:
                    free_ram_mb = round((free_pages * page_size) / (1024.0 * 1024.0), 2)
            if total_ram_mb is not None or free_ram_mb is not None:
                probe_source = "darwin_sysctl_vm_stat"
    except Exception:  # noqa: BLE001
        total_ram_mb = None
        free_ram_mb = None
        probe_source = "fallback_unknown"

    return {
        "os": platform,
        "cpu_count": cpu_count,
        "total_ram_mb": total_ram_mb,
        "free_ram_mb": free_ram_mb,
        "probe_source": probe_source,
    }


def _safe_call_resource_probe(
    resource_probe: Callable[[], Mapping[str, Any]] | None,
) -> dict[str, Any]:
    probe_fn = resource_probe or probe_host_resources
    cpu_fallback = max(1, os.cpu_count() or 1)
    try:
        raw = probe_fn()
        if not isinstance(raw, Mapping):
            raise TypeError(f"Expected mapping from resource_probe, got {type(raw).__name__}")
        cpu_raw = raw.get("cpu_count")
        cpu_count = max(1, int(cpu_raw)) if cpu_raw is not None else cpu_fallback
        tot_raw = raw.get("total_ram_mb")
        total_ram_mb = float(tot_raw) if tot_raw is not None else None
        free_raw = raw.get("free_ram_mb")
        free_ram_mb = float(free_raw) if free_raw is not None else None
        probe_source = str(raw.get("probe_source") or "fallback_unknown")
        os_name = str(raw.get("os") or sys.platform)
        return {
            "os": os_name,
            "cpu_count": cpu_count,
            "total_ram_mb": total_ram_mb,
            "free_ram_mb": free_ram_mb,
            "probe_source": probe_source,
        }
    except Exception:  # noqa: BLE001
        return {
            "os": sys.platform,
            "cpu_count": cpu_fallback,
            "total_ram_mb": None,
            "free_ram_mb": None,
            "probe_source": "fallback_unknown",
        }


def resolve_effective_concurrency(
    requested: int | None,
    *,
    source_count: int | None = None,
    resource_probe: Callable[[], Mapping[str, Any]] | None = None,
    mode: str = "auto",
    ram_headroom_fraction: float = DEFAULT_RAM_HEADROOM_FRACTION,
    ram_headroom_floor_mb: float = DEFAULT_RAM_HEADROOM_FLOOR_MB,
    per_source_ram_mb: float | None = None,
) -> dict[str, Any]:
    """Resolve effective concurrency using live OS RAM/CPU headroom with zero static caps."""
    probe = _safe_call_resource_probe(resource_probe)
    cpu_count = probe["cpu_count"]
    total_ram_mb = probe["total_ram_mb"]
    free_ram_mb = probe["free_ram_mb"]
    probe_source = probe["probe_source"]

    if per_source_ram_mb is not None and per_source_ram_mb > 0:
        per_src_mb = float(per_source_ram_mb)
    elif mode in _BROWSER_MODES:
        per_src_mb = DEFAULT_BROWSER_SOURCE_RAM_MB
    else:
        per_src_mb = DEFAULT_LIGHTWEIGHT_SOURCE_RAM_MB

    headroom_mb: float | None = None
    ram_budget: int | None = None
    if free_ram_mb is not None:
        ref_total = total_ram_mb if (total_ram_mb is not None and total_ram_mb > 0) else free_ram_mb
        abs_floor = min(ram_headroom_floor_mb, ref_total * 0.5)
        headroom_mb = max(abs_floor, ref_total * ram_headroom_fraction)
        usable_mb = max(0.0, free_ram_mb - headroom_mb)
        ram_budget = max(1, int(usable_mb // per_src_mb))

    if requested is not None:
        effective_concurrency = max(1, int(requested))
        admission_mode = "explicit_verbatim"
    elif ram_budget is not None:
        admission_mode = "live_ram_adaptive"
        if source_count is not None and source_count > 0:
            effective_concurrency = max(1, min(ram_budget, int(source_count)))
        else:
            effective_concurrency = ram_budget
    else:
        admission_mode = "cpu_adaptive"
        cpu_budget = max(1, cpu_count * 4)
        if source_count is not None and source_count > 0:
            effective_concurrency = max(1, min(cpu_budget, int(source_count)))
        else:
            effective_concurrency = cpu_budget

    return {
        "requested_concurrency": None if requested is None else max(1, int(requested)),
        "effective_concurrency": effective_concurrency,
        "admission_mode": admission_mode,
        "host_free_ram_mb": free_ram_mb,
        "host_total_ram_mb": total_ram_mb,
        "host_cpu_count": cpu_count,
        "ram_headroom_mb": headroom_mb,
        "ram_budget_concurrency": ram_budget,
        "source_count": source_count,
        "per_source_ram_mb": per_src_mb,
        "probe_source": probe_source,
        "pressure_throttled": False,
        "pressure_events": 0,
    }


def parse_retry_after_seconds(value: Any) -> float | None:
    """Parse an HTTP ``Retry-After`` header value (seconds or RFC 7231 HTTP-date)."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, float(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, float(delta))
    except Exception:  # noqa: BLE001
        return None


class _AsyncNoopContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


class _HostRateLimiter:
    """Enforces per-host concurrency politeness, spacing, and HTTP 429 Retry-After."""

    def __init__(
        self,
        *,
        max_per_host: int | None = DEFAULT_MAX_PER_DOMAIN,
        min_interval_ms: float = MIN_HOST_INTERVAL_MS,
    ) -> None:
        self._max_per_host: int | None = (
            max(1, int(max_per_host)) if max_per_host is not None else None
        )
        self._min_interval_s = max(0.0, float(min_interval_ms) / 1000.0)
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_start: dict[str, float] = {}
        self._retry_after_until: dict[str, float] = {}
        self.rate_limit_events: dict[str, int] = {}

    def semaphore(self, host: str) -> Any:
        if self._max_per_host is None:
            return _AsyncNoopContext()
        sem = self._sems.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self._max_per_host)
            self._sems[host] = sem
        return sem

    def record_rate_limit(
        self,
        host: str,
        retry_after_s: float | None = None,
        *,
        default_backoff_s: float = 1.0,
    ) -> None:
        if not host:
            return
        self.rate_limit_events[host] = self.rate_limit_events.get(host, 0) + 1
        wait_s = (
            max(0.0, float(retry_after_s))
            if retry_after_s is not None
            else max(0.0, float(default_backoff_s))
        )
        until = time.monotonic() + wait_s
        prev = self._retry_after_until.get(host, 0.0)
        if until > prev:
            self._retry_after_until[host] = until

    async def wait_turn(self, host: str) -> None:
        if not host:
            return
        if self._min_interval_s <= 0.0 and host not in self._retry_after_until:
            return
        lock = self._locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[host] = lock
        async with lock:
            now = time.monotonic()
            retry_until = self._retry_after_until.get(host)
            if retry_until is not None and retry_until > now:
                await asyncio.sleep(retry_until - now)
                now = time.monotonic()
            if self._min_interval_s > 0.0:
                last = self._last_start.get(host)
                if last is not None:
                    delay = self._min_interval_s - (now - last)
                    if delay > 0.0:
                        await asyncio.sleep(delay)
            self._last_start[host] = time.monotonic()


class _DynamicMemoryAdmissionController:
    """Live RAM pressure backpressure gate that never deadlocks or clamps up front."""

    def __init__(
        self,
        *,
        resource_probe: Callable[[], Mapping[str, Any]] | None = None,
        headroom_mb: float | None = None,
        probe_min_interval_s: float = 0.25,
        max_wait_cycles: int = 8,
        backoff_s: float = 0.02,
    ) -> None:
        self._custom_probe = resource_probe is not None
        self._resource_probe = resource_probe
        self._headroom_mb = headroom_mb
        self._probe_min_interval_s = max(0.0, float(probe_min_interval_s))
        self._max_wait_cycles = max(1, int(max_wait_cycles))
        self._backoff_s = max(0.001, float(backoff_s))
        self._cond = asyncio.Condition()
        self._in_flight = 0
        self._last_probe_ts = 0.0
        self._last_free_ram_mb: float | None = None
        self.pressure_throttled = False
        self.pressure_events = 0
        self.min_observed_free_ram_mb: float | None = None

    def _sample_free_ram_mb(self) -> float | None:
        now = time.monotonic()
        if not self._custom_probe and (now - self._last_probe_ts) < self._probe_min_interval_s:
            return self._last_free_ram_mb
        probe = _safe_call_resource_probe(self._resource_probe)
        self._last_probe_ts = now
        free_mb = probe["free_ram_mb"]
        self._last_free_ram_mb = free_mb
        if free_mb is not None and (
            self.min_observed_free_ram_mb is None or free_mb < self.min_observed_free_ram_mb
        ):
            self.min_observed_free_ram_mb = free_mb
        return free_mb

    async def acquire(self) -> None:
        async with self._cond:
            for _ in range(self._max_wait_cycles):
                if self._in_flight < 1 or self._headroom_mb is None:
                    break
                free_mb = self._sample_free_ram_mb()
                if free_mb is None or free_mb >= self._headroom_mb:
                    break
                self.pressure_throttled = True
                self.pressure_events += 1
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout=self._backoff_s)
                except asyncio.TimeoutError:
                    pass
            self._in_flight += 1

    async def release(self) -> None:
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify()
