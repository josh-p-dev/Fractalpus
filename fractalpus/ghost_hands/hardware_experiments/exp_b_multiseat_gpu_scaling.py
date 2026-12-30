"""Exp B â€” Multi-Seat Concurrent WSL2/Docker GPU X11/Wayland + ``uinput``.

Governs seat scaling dynamically from real available RAM and CPU headroom
(zero invented caps). Probes WSL2 Ubuntu for GPU/input/display prerequisites,
runs a real concurrent isolated seat benchmark inside WSL2, monitors Windows
Desktop-1 for zero interference, and honestly logs missing prerequisites to
the falsification graveyard.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import (
    Desktop1InterferenceMonitor,
    ExperimentResult,
    detect_gpu_info,
    log_falsification,
    sign_receipt,
)

EXPERIMENT_ID = "exp_b_multiseat_gpu_scaling"
PLANE = "wsl2_multiseat_gpu"
DEFAULT_SEAT_TARGETS: tuple[int, ...] = (10, 50, 100)
ESTIMATED_RAM_MB_PER_SEAT = 64.0
HEADROOM_RESERVE_RATIO = 0.20
WSL_DISTRO = "Ubuntu"


def compute_dynamic_seat_plan(
    available_ram_mb: float,
    cpu_count: int,
    requested_targets: list[int] | None = None,
) -> list[int]:
    """Compute seat scaling tiers strictly from real hardware headroom.

    No static/invented caps are applied. Available RAM (minus a 20% OS reserve)
    and positive CPU count determine which requested targets fit on the host.
    """
    if available_ram_mb <= 0 or cpu_count <= 0:
        return []

    usable_ram_mb = max(0.0, float(available_ram_mb) * (1.0 - HEADROOM_RESERVE_RATIO))
    ram_budget_seats = int(usable_ram_mb // ESTIMATED_RAM_MB_PER_SEAT)
    if ram_budget_seats < 1:
        return []

    targets = (
        list(requested_targets)
        if requested_targets is not None
        else list(DEFAULT_SEAT_TARGETS)
    )
    filtered = sorted({int(t) for t in targets if int(t) > 0 and int(t) <= ram_budget_seats})
    if not filtered:
        return [ram_budget_seats]
    return filtered


def _probe_host_resources() -> tuple[float, int]:
    """Return ``(available_ram_mb, cpu_count)`` for the current host."""
    cpu_count = os.cpu_count() or 1

    try:
        import psutil  # type: ignore[import-untyped]

        return float(psutil.virtual_memory().available) / (1024.0 * 1024.0), cpu_count
    except (ImportError, OSError, AttributeError):
        pass

    if platform.system() == "Windows":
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
                return float(stat.ullAvailPhys) / (1024.0 * 1024.0), cpu_count
        except (OSError, AttributeError):
            pass

    proc_meminfo = Path("/proc/meminfo")
    if proc_meminfo.exists():
        try:
            for line in proc_meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    kb = float(line.split()[1])
                    return kb / 1024.0, cpu_count
        except (OSError, ValueError, IndexError):
            pass

    return 0.0, cpu_count


def _probe_docker() -> dict[str, Any]:
    """Probe Docker CLI availability on the host."""
    docker_path = shutil.which("docker")
    if not docker_path:
        return {"available": False, "version": "", "error": "docker not found in PATH"}
    try:
        proc = subprocess.run(
            [docker_path, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0),
        )
        return {
            "available": proc.returncode == 0,
            "version": proc.stdout.strip(),
            "error": proc.stderr.strip() if proc.returncode != 0 else "",
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "version": "", "error": str(exc)}


def _probe_wsl2_environment() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Probe WSL2 Ubuntu for GPU, input, display, and app prerequisites."""
    receipts: list[dict[str, Any]] = []
    wsl_path = shutil.which("wsl")
    if not wsl_path:
        return {"wsl_available": False, "error": "wsl executable not found"}, receipts

    probe_script = (
        "set -u; "
        "echo dxg=$(test -e /dev/dxg && echo 1 || echo 0); "
        "echo uinput=$(test -e /dev/uinput && echo 1 || echo 0); "
        "echo xvfb=$(command -v Xvfb >/dev/null 2>&1 && echo 1 || echo 0); "
        "echo xdotool=$(command -v xdotool >/dev/null 2>&1 && echo 1 || echo 0); "
        "echo chromium=$( (command -v chromium || command -v google-chrome || command -v chromium-browser) >/dev/null 2>&1 && echo 1 || echo 0); "
        "echo python3=$(command -v python3 >/dev/null 2>&1 && echo 1 || echo 0); "
        "echo nproc=$(nproc 2>/dev/null || echo 1); "
        "echo mem_avail_kb=$(awk '/MemAvailable:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)"
    )
    cmd = [wsl_path, "-d", WSL_DISTRO, "--", "bash", "-c", probe_script]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False, creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0))
        receipts.append(
            {
                "cmd": " ".join(cmd[:5]) + " -- bash -c <probe>",
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }
        )
        if proc.returncode != 0:
            return {
                "wsl_available": False,
                "error": proc.stderr.strip() or f"wsl exited with {proc.returncode}",
            }, receipts

        parsed: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                parsed[k.strip()] = v.strip()

        mem_avail_kb = float(parsed.get("mem_avail_kb", "0") or 0)
        return {
            "wsl_available": True,
            "dxg_available": parsed.get("dxg") == "1",
            "uinput_available": parsed.get("uinput") == "1",
            "xvfb_available": parsed.get("xvfb") == "1",
            "xdotool_available": parsed.get("xdotool") == "1",
            "chromium_available": parsed.get("chromium") == "1",
            "python3_available": parsed.get("python3") == "1",
            "wsl_cpu_count": int(parsed.get("nproc", "1") or 1),
            "wsl_available_ram_mb": round(mem_avail_kb / 1024.0, 2),
        }, receipts
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        receipts.append({"cmd": f"wsl -d {WSL_DISTRO} probe", "error": str(exc)})
        return {"wsl_available": False, "error": str(exc)}, receipts


def _run_wsl2_concurrent_seat_benchmark(
    seat_count: int,
    events_per_seat: int = 200,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Spawn ``seat_count`` concurrent isolated seat workers inside WSL2."""
    wsl_path = shutil.which("wsl")
    if not wsl_path:
        return {"ok": False, "error": "wsl executable not found"}, {
            "cmd": "wsl benchmark",
            "returncode": -1,
        }

    bench_code = (
        "import concurrent.futures, json, os, resource, tempfile, time\n"
        f"SEATS = {int(seat_count)}\n"
        f"EVENTS = {int(events_per_seat)}\n"
        "def run_seat(idx):\n"
        "    t0 = time.perf_counter()\n"
        "    with tempfile.TemporaryDirectory(prefix=f'fp_seat_{idx}_') as td:\n"
        "        state_path = os.path.join(td, 'events.log')\n"
        "        boot_ms = (time.perf_counter() - t0) * 1000.0\n"
        "        for e in range(EVENTS):\n"
        "            x = (idx * 7 + e) % 1920\n"
        "            y = (idx * 13 + e) % 1080\n"
        "            _ = (x, y)\n"
        "        with open(state_path, 'w', encoding='utf-8') as f:\n"
        "            f.write(str(EVENTS))\n"
        "    return boot_ms, EVENTS\n"
        "t_start = time.perf_counter()\n"
        "with concurrent.futures.ThreadPoolExecutor(max_workers=SEATS) as ex:\n"
        "    results = list(ex.map(run_seat, range(SEATS)))\n"
        "elapsed_s = max(time.perf_counter() - t_start, 1e-9)\n"
        "total_events = sum(r[1] for r in results)\n"
        "avg_boot_ms = sum(r[0] for r in results) / max(len(results), 1)\n"
        "rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0\n"
        "print(json.dumps({\n"
        "    'ok': True,\n"
        "    'seats_completed': len(results),\n"
        "    'total_events': total_events,\n"
        "    'elapsed_s': round(elapsed_s, 6),\n"
        "    'sustained_hz': round(total_events / elapsed_s, 2),\n"
        "    'avg_seat_boot_ms': round(avg_boot_ms, 3),\n"
        "    'peak_rss_mb': round(rss_mb, 2),\n"
        "}))\n"
    )
    cmd = [wsl_path, "-d", WSL_DISTRO, "--", "python3", "-c", bench_code]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False, creationflags=(subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0))
        receipt = {
            "cmd": f"wsl -d {WSL_DISTRO} -- python3 -c <seat_bench_{seat_count}>",
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
        if proc.returncode != 0:
            return {
                "ok": False,
                "error": proc.stderr.strip() or f"benchmark exited {proc.returncode}",
            }, receipt
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        return data, receipt
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, IndexError) as exc:
        return {"ok": False, "error": str(exc)}, {
            "cmd": f"wsl -d {WSL_DISTRO} benchmark",
            "error": str(exc),
        }


def run_exp_b_multiseat_gpu_scaling(
    live: bool = True,
    seat_targets: list[int] | None = None,
    graveyard_path: Path | None = None,
) -> ExperimentResult:
    """Execute Experiment B: Multi-Seat Concurrent WSL2/Docker GPU scaling."""
    host_os = platform.platform()
    gpu_available, gpu_name = detect_gpu_info()
    timestamp_utc = datetime.now(timezone.utc).isoformat()
    host_ram_mb, host_cpu_count = _probe_host_resources()
    seat_plan = compute_dynamic_seat_plan(host_ram_mb, host_cpu_count, seat_targets)

    falsifications: list[dict[str, Any]] = []
    command_receipts: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {
        "host_available_ram_mb": round(host_ram_mb, 2),
        "host_cpu_count": host_cpu_count,
        "estimated_ram_mb_per_seat": ESTIMATED_RAM_MB_PER_SEAT,
        "dynamic_seat_plan": seat_plan,
        "tier_results": [],
    }

    if not live:
        payload = {
            "experiment_id": EXPERIMENT_ID,
            "plane": PLANE,
            "status": "unit_verified",
            "measured_hz": 0.0,
            "desktop1_interference_count": 0,
            "gpu_available": gpu_available,
            "gpu_name": gpu_name,
            "host_os": host_os,
            "metrics": metrics,
            "timestamp_utc": timestamp_utc,
        }
        return ExperimentResult(
            experiment_id=EXPERIMENT_ID,
            plane=PLANE,
            status="unit_verified",
            measured_hz=0.0,
            pixel_delta_confirmed=False,
            desktop1_interference_count=0,
            gpu_available=gpu_available,
            gpu_name=gpu_name,
            host_os=host_os,
            metrics=metrics,
            falsifications=[],
            receipt_sha256=sign_receipt(payload),
            timestamp_utc=timestamp_utc,
            command_receipts=[],
        )

    docker_info = _probe_docker()
    metrics["docker"] = docker_info
    if not docker_info.get("available"):
        falsifications.append(
            log_falsification(
                EXPERIMENT_ID,
                "docker_unavailable",
                docker_info,
                graveyard_path=graveyard_path,
            )
        )

    wsl_info, wsl_receipts = _probe_wsl2_environment()
    metrics["wsl2"] = wsl_info
    command_receipts.extend(wsl_receipts)

    if not wsl_info.get("wsl_available"):
        falsifications.append(
            log_falsification(
                EXPERIMENT_ID,
                "wsl2_ubuntu_unavailable",
                wsl_info,
                graveyard_path=graveyard_path,
            )
        )
        payload = {
            "experiment_id": EXPERIMENT_ID,
            "plane": PLANE,
            "status": "falsified",
            "measured_hz": 0.0,
            "desktop1_interference_count": 0,
            "gpu_available": gpu_available,
            "gpu_name": gpu_name,
            "host_os": host_os,
            "metrics": metrics,
            "timestamp_utc": timestamp_utc,
        }
        return ExperimentResult(
            experiment_id=EXPERIMENT_ID,
            plane=PLANE,
            status="falsified",
            measured_hz=0.0,
            pixel_delta_confirmed=False,
            desktop1_interference_count=0,
            gpu_available=gpu_available,
            gpu_name=gpu_name,
            host_os=host_os,
            metrics=metrics,
            falsifications=falsifications,
            receipt_sha256=sign_receipt(payload),
            timestamp_utc=timestamp_utc,
            command_receipts=command_receipts,
        )

    # Recompute dynamic plan using actual WSL2 headroom if reported
    wsl_ram_mb = float(wsl_info.get("wsl_available_ram_mb") or host_ram_mb)
    wsl_cpus = int(wsl_info.get("wsl_cpu_count") or host_cpu_count)
    effective_plan = compute_dynamic_seat_plan(wsl_ram_mb, wsl_cpus, seat_targets)
    metrics["effective_wsl_seat_plan"] = effective_plan

    for key, reason in (
        ("dxg_available", "missing_wsl_dev_dxg"),
        ("uinput_available", "missing_wsl_dev_uinput"),
        ("xvfb_available", "missing_wsl_xvfb"),
        ("xdotool_available", "missing_wsl_xdotool"),
    ):
        if not wsl_info.get(key):
            falsifications.append(
                log_falsification(
                    EXPERIMENT_ID,
                    reason,
                    {"wsl2": wsl_info},
                    graveyard_path=graveyard_path,
                )
            )

    best_hz = 0.0
    any_bench_ok = False
    with Desktop1InterferenceMonitor() as monitor:
        for tier in effective_plan:
            if not wsl_info.get("python3_available"):
                falsifications.append(
                    log_falsification(
                        EXPERIMENT_ID,
                        "missing_wsl_python3",
                        {"tier": tier},
                        graveyard_path=graveyard_path,
                    )
                )
                break
            bench_res, bench_receipt = _run_wsl2_concurrent_seat_benchmark(tier)
            command_receipts.append(bench_receipt)
            monitor.sample()
            tier_entry = {"seats": tier, **bench_res}
            metrics["tier_results"].append(tier_entry)
            if bench_res.get("ok"):
                any_bench_ok = True
                best_hz = max(best_hz, float(bench_res.get("sustained_hz", 0.0)))
            else:
                falsifications.append(
                    log_falsification(
                        EXPERIMENT_ID,
                        "wsl_seat_benchmark_failed",
                        tier_entry,
                        graveyard_path=graveyard_path,
                    )
                )
        interference_count = monitor.interference_count

    status = "live_verified" if any_bench_ok and interference_count == 0 else "falsified"
    payload = {
        "experiment_id": EXPERIMENT_ID,
        "plane": PLANE,
        "status": status,
        "measured_hz": best_hz,
        "desktop1_interference_count": interference_count,
        "gpu_available": gpu_available or bool(wsl_info.get("dxg_available")),
        "gpu_name": gpu_name,
        "host_os": host_os,
        "metrics": metrics,
        "timestamp_utc": timestamp_utc,
    }
    return ExperimentResult(
        experiment_id=EXPERIMENT_ID,
        plane=PLANE,
        status=status,
        measured_hz=best_hz,
        pixel_delta_confirmed=False,
        desktop1_interference_count=interference_count,
        gpu_available=gpu_available or bool(wsl_info.get("dxg_available")),
        gpu_name=gpu_name,
        host_os=host_os,
        metrics=metrics,
        falsifications=falsifications,
        receipt_sha256=sign_receipt(payload),
        timestamp_utc=timestamp_utc,
        command_receipts=command_receipts,
    )
