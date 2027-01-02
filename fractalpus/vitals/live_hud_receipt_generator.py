"""Real-Time Live Organism HUD Receipt Generators & Multi-Seat Headroom Telemetry.

Generates crash-safe atomic receipts for:
- ``organ_activation_audit`` (``.ops/organ_activation_audit.json``)
- ``orphan_sweep_audit`` (``.ops/orphan_sweep_audit.json``)
- ``depot_parity`` (``.ops/depot_parity.json``)
- ``multiseat`` with live GPU/RAM/CPU headroom telemetry
  (``.ops/win_multiseat_research_receipt.json``)

Provides an Autopilot-tick refresh hook that atomically updates all HUD receipts
and verifies 0 ``"unavailable"`` cells in ``organism-hud --json``.

Honors:
- GPU preference scar ``[scar-c8e9776679bf]``: preserves configured GPU preference
  and never reports false CUDA availability.
- Zero Invented Caps: reports real OS CPU/RAM/GPU headroom without invented
  concurrency ceilings.
- Wheel-safe ``fractalpus.*`` imports only (no unconditional ``scripts.*`` imports).
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.organism_hud import collect_organism_hud, resolve_release_version
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
HUD_SECTIONS: tuple[str, ...] = (
    "organ_activation_audit",
    "orphan_sweep_audit",
    "degraded_organs",
    "compounding_scorecard",
    "depot_parity",
    "multiseat",
    "release_version",
)
_PYPROJECT_VERSION_RE = re.compile(r'^\s*version\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_COMMAND_SPEC_RE = re.compile(r"\b(COMMAND_SPEC|register_command)\b")
_GEAR_TOKEN_RE = re.compile(r"[^a-z0-9]+")
_PLUMBING_SKILL_IDS: frozenset[str] = frozenset({"worktree-forge", "retire-and-prune"})


def _is_plumbing_receipt(row: Mapping[str, Any]) -> bool:
    """Return True for internal plumbing receipts excluded from adoption %."""
    kind_val = str(row.get("kind") or "").strip().lower()
    if kind_val == "plumbing":
        return True
    detail = row.get("detail") if isinstance(row.get("detail"), Mapping) else {}
    if str(detail.get("kind") or "").strip().lower() == "plumbing":
        return True
    for key in ("skill_id", "smartscript_name", "capability_id", "organ", "name"):
        val = str(row.get(key) or detail.get(key) or "").strip().lower()
        if val in _PLUMBING_SKILL_IDS:
            return True
    return False


def _infer_gear(row: Mapping[str, Any]) -> str | None:
    """Infer execution gear (S0/S1/S2) from tier, gear, or execution_mode fields."""
    detail = row.get("detail") if isinstance(row.get("detail"), Mapping) else {}
    for source in (row, detail):
        raw_gear = source.get("gear") or source.get("tier") or source.get("smartscript_tier")
        if isinstance(raw_gear, str):
            gear_key = raw_gear.strip().upper()
            if gear_key in ("S0", "S1", "S2"):
                return gear_key
    kind_val = str(row.get("kind") or "").strip().lower()
    state_val = str(row.get("state") or "").strip().lower()
    has_exec_mode = any(
        str(source.get("execution_mode") or "").strip()
        for source in (row, detail)
    )
    is_ss_event = (
        (kind_val == "smartscript" and state_val in {"executed", "effective", "verified"})
        or (row.get("success") is True and bool(row.get("skill_id")))
        or (has_exec_mode and kind_val in {"", "smartscript"})
    )
    if not is_ss_event:
        return None
    hint = " ".join(
        str(source.get(k) or "")
        for source in (row, detail)
        for k in ("execution_mode", "model", "s2_model", "s1_model")
    ).lower()
    tokens = set(_GEAR_TOKEN_RE.split(hint))
    if "system2" in hint or "system_2" in hint or "deepseek" in hint or "s2" in tokens:
        return "S2"
    if "system1" in hint or "system_1" in hint or "jev" in hint or "s1" in tokens:
        return "S1"
    return "S0"


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    """Write JSON atomically via sibling temp file + fsync + ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _windows_silent_kwargs() -> dict[str, Any]:
    return windows_silent_subprocess_kwargs()


def probe_cpu_headroom() -> dict[str, Any]:
    """Probe real OS logical CPU count and load average (zero invented caps)."""
    logical_cores = os.cpu_count() or 1
    load_avg_1m: float | None = None
    load_avg_5m: float | None = None
    load_avg_15m: float | None = None
    if hasattr(os, "getloadavg"):
        try:
            l1, l5, l15 = os.getloadavg()
            load_avg_1m = round(float(l1), 3)
            load_avg_5m = round(float(l5), 3)
            load_avg_15m = round(float(l15), 3)
        except OSError:
            pass
    return {
        "logical_cores": logical_cores,
        "load_avg_1m": load_avg_1m,
        "load_avg_5m": load_avg_5m,
        "load_avg_15m": load_avg_15m,
    }


def probe_ram_headroom() -> dict[str, Any]:
    """Probe real OS RAM headroom using pure stdlib."""
    total_mb: float | None = None
    available_mb: float | None = None

    if os.name == "nt":
        try:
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
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_mb = round(stat.ullTotalPhys / (1024 * 1024), 1)
                available_mb = round(stat.ullAvailPhys / (1024 * 1024), 1)
        except (AttributeError, OSError, ValueError):
            total_mb = None
            available_mb = None
    else:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                values: dict[str, int] = {}
                for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                    if ":" not in line:
                        continue
                    key, rest = line.split(":", 1)
                    parts = rest.strip().split()
                    if parts and parts[0].isdigit():
                        values[key.strip()] = int(parts[0])
                if "MemTotal" in values:
                    total_mb = round(values["MemTotal"] / 1024.0, 1)
                if "MemAvailable" in values:
                    available_mb = round(values["MemAvailable"] / 1024.0, 1)
                elif "MemFree" in values:
                    available_mb = round(values["MemFree"] / 1024.0, 1)
            except OSError:
                pass

    used_mb: float | None = None
    utilization_pct: float | None = None
    if total_mb is not None and available_mb is not None and total_mb > 0:
        used_mb = round(max(0.0, total_mb - available_mb), 1)
        utilization_pct = round((used_mb / total_mb) * 100.0, 2)

    return {
        "total_mb": total_mb,
        "available_mb": available_mb,
        "used_mb": used_mb,
        "utilization_pct": utilization_pct,
    }


def _resolve_gpu_preference(gpu_preference: str | None = None) -> str:
    """Resolve and preserve GPU preference without mutating environment state."""
    if gpu_preference is not None and str(gpu_preference).strip():
        return str(gpu_preference).strip()
    for env_key in ("FRACTALPUS_GPU_PREFERENCE", "CUDA_VISIBLE_DEVICES"):
        val = os.environ.get(env_key)
        if val is not None and val.strip():
            return val.strip()
    return "auto"


def _parse_nvidia_smi_csv(stdout: str) -> list[dict[str, Any]]:
    devices: list[dict[str, Any]] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        name = parts[0]
        try:
            vram_total = float(parts[1])
            vram_free = float(parts[2])
            util_pct = float(parts[3])
        except ValueError:
            continue
        devices.append(
            {
                "name": name,
                "vram_total_mb": round(vram_total, 1),
                "vram_free_mb": round(vram_free, 1),
                "utilization_pct": round(util_pct, 1),
            }
        )
    return devices


def probe_gpu_headroom(
    *,
    gpu_preference: str | None = None,
    nvidia_smi_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Probe GPU/CUDA headroom while honoring scar ``[scar-c8e9776679bf]``.

    Never reports ``cuda_available=True`` unless a live GPU probe actually
    succeeds and returns at least one verified CUDA device. Preserves the
    configured ``gpu_preference`` verbatim.
    """
    resolved_pref = _resolve_gpu_preference(gpu_preference)
    pref_lower = resolved_pref.lower()
    cuda_disabled_by_pref = pref_lower in ("none", "cpu", "-1", "disabled")

    if cuda_disabled_by_pref:
        return {
            "gpu_preference": resolved_pref,
            "cuda_available": False,
            "cuda_status": "disabled_by_preference",
            "device_count": 0,
            "devices": [],
            "vram_total_mb": 0.0,
            "vram_free_mb": 0.0,
        }

    cmd = [
        "nvidia-smi",
        "--query-gpu=name,memory.total,memory.free,utilization.gpu",
        "--format=csv,noheader,nounits",
    ]
    devices: list[dict[str, Any]] = []
    cuda_status = "unavailable"

    if nvidia_smi_runner is not None:
        try:
            proc = nvidia_smi_runner(cmd)
            rc = getattr(proc, "returncode", 1)
            out = str(getattr(proc, "stdout", "") or "")
            if rc == 0:
                devices = _parse_nvidia_smi_csv(out)
                cuda_status = "available" if devices else "no_devices"
            else:
                cuda_status = "probe_failed"
        except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
            cuda_status = "probe_error"
    else:
        exe = shutil.which("nvidia-smi")
        if exe:
            try:
                proc = subprocess.run(
                    [exe, *cmd[1:]],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                    **_windows_silent_kwargs(),
                )
                if proc.returncode == 0:
                    devices = _parse_nvidia_smi_csv(proc.stdout or "")
                    cuda_status = "available" if devices else "no_devices"
                else:
                    cuda_status = "probe_failed"
            except (OSError, subprocess.SubprocessError):
                cuda_status = "probe_error"
        else:
            cuda_status = "unavailable"

    cuda_available = len(devices) > 0 and cuda_status == "available"
    vram_total = round(sum(d["vram_total_mb"] for d in devices), 1)
    vram_free = round(sum(d["vram_free_mb"] for d in devices), 1)

    return {
        "gpu_preference": resolved_pref,
        "cuda_available": cuda_available,
        "cuda_status": cuda_status,
        "device_count": len(devices),
        "devices": devices,
        "vram_total_mb": vram_total,
        "vram_free_mb": vram_free,
    }


def generate_organ_activation_audit(
    repo_root: Path | str,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate a live ``organ_activation_audit`` receipt from command & vitals cells."""
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)
    organs: list[dict[str, Any]] = []

    commands_dir = root / "fractalpus" / "commands"
    if commands_dir.is_dir():
        for py_file in sorted(commands_dir.glob("*_cmd.py")):
            text = py_file.read_text(encoding="utf-8", errors="replace")
            is_active = bool(_COMMAND_SPEC_RE.search(text))
            organs.append(
                {
                    "name": py_file.stem,
                    "kind": "command_cell",
                    "active": is_active,
                    "status": "active" if is_active else "inactive",
                }
            )

    vitals_dir = root / "fractalpus" / "vitals"
    if vitals_dir.is_dir():
        for py_file in sorted(vitals_dir.glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            is_active = py_file.stat().st_size > 0
            organs.append(
                {
                    "name": py_file.stem,
                    "kind": "vitals_organ",
                    "active": is_active,
                    "status": "active" if is_active else "inactive",
                }
            )

    total_count = len(organs)
    active_count = sum(1 for item in organs if item["active"])
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "active_count": active_count,
        "total_count": total_count,
        "ratio": round(active_count / total_count, 4) if total_count else 0.0,
        "organs": organs,
    }


def generate_orphan_sweep_audit(
    repo_root: Path | str,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate a live ``orphan_sweep_audit`` receipt over command cells."""
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)
    orphans: list[str] = []
    scanned_count = 0

    commands_dir = root / "fractalpus" / "commands"
    if commands_dir.is_dir():
        for py_file in sorted(commands_dir.glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            scanned_count += 1
            text = py_file.read_text(encoding="utf-8", errors="replace")
            if not _COMMAND_SPEC_RE.search(text):
                orphans.append(py_file.relative_to(root).as_posix())

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "orphan_count": len(orphans),
        "scanned_count": scanned_count,
        "orphans": orphans,
    }


def generate_depot_parity(
    repo_root: Path | str,
    *,
    backend: str = "local_worktree",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate a live ``depot_parity`` receipt comparing polyglot version manifests."""
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)

    pyproject_version: str | None = None
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8", errors="replace")
        match = _PYPROJECT_VERSION_RE.search(text)
        if match:
            pyproject_version = match.group(1)

    plugin_version: str | None = None
    plugin_json = root / "plugin.json"
    if plugin_json.is_file():
        try:
            data = json.loads(plugin_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, Mapping) and isinstance(data.get("version"), str):
                plugin_version = data["version"].strip()
        except (OSError, json.JSONDecodeError):
            pass

    resolved = resolve_release_version(root)
    release_version = str(resolved.get("version") or "n/a")
    version_source = str(resolved.get("source_path") or "n/a")

    if pyproject_version and plugin_version:
        in_parity = pyproject_version == plugin_version
    else:
        in_parity = resolved.get("status") == "ok"

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "in_parity": in_parity,
        "ok": in_parity,
        "backend": backend,
        "pyproject_version": pyproject_version,
        "plugin_version": plugin_version,
        "release_version": release_version,
        "version_source": version_source,
    }


def generate_multiseat_telemetry(
    repo_root: Path | str,
    *,
    gpu_preference: str | None = None,
    nvidia_smi_runner: Callable[..., Any] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate live ``multiseat`` telemetry with real GPU/RAM/CPU headroom."""
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)

    cpu = probe_cpu_headroom()
    ram = probe_ram_headroom()
    gpu = probe_gpu_headroom(
        gpu_preference=gpu_preference,
        nvidia_smi_runner=nvidia_smi_runner,
    )

    seats: list[dict[str, Any]] = []
    seats_cfg = root / ".ops" / "multiseat_seats.json"
    if seats_cfg.is_file():
        try:
            raw = json.loads(seats_cfg.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, list):
                for idx, entry in enumerate(raw):
                    if isinstance(entry, Mapping):
                        seats.append(
                            {
                                "seat_id": str(entry.get("seat_id") or f"seat-{idx + 1}"),
                                "active": bool(entry.get("active", True)),
                                "status": str(entry.get("status") or "active"),
                            }
                        )
        except (OSError, json.JSONDecodeError):
            pass

    if not seats:
        seats.append(
            {
                "seat_id": "primary-local",
                "active": True,
                "status": "active",
            }
        )

    active_seats = sum(
        1
        for seat in seats
        if seat.get("active") is True
        or str(seat.get("status", "")).strip().lower() in ("active", "ok", "online", "ready")
    )
    total_seats = len(seats)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "ok": active_seats > 0,
        "active_seats": active_seats,
        "total_seats": total_seats,
        "seats": seats,
        "gpu_preference": gpu["gpu_preference"],
        "cuda_available": gpu["cuda_available"],
        "cuda_status": gpu["cuda_status"],
        "headroom": {
            "cpu": cpu,
            "ram": ram,
            "gpu": gpu,
        },
    }


def generate_multi_repo_hub_telemetry(
    repo_root: Path | str,
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
    prefer_native: bool = True,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate a live multi-repo hub telemetry receipt via ``aggregate_hub_state_s0``."""
    from fractalpus.autopilot.multi_repo_hub import aggregate_hub_state_s0

    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)
    agg = aggregate_hub_state_s0(
        state_path=state_path,
        hub_dir=hub_dir,
        repo_root=root,
        prefer_native=prefer_native,
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "ok": bool(agg.get("ok", True)),
        "hud_status": str(agg.get("hud_status") or "healthy"),
        "enrolled_repos_count": int(agg.get("enrolled_repos_count") or 0),
        "active_repos_count": int(agg.get("active_repos_count") or 0),
        "degraded_repos_count": int(agg.get("degraded_repos_count") or 0),
        "total_tick_count": int(agg.get("total_tick_count") or 0),
        "total_error_count": int(agg.get("total_error_count") or 0),
        "used_native": bool(agg.get("used_native", False)),
        "backend": str(agg.get("backend") or "python_fallback"),
        "zero_gil": bool(agg.get("zero_gil", False)),
        "elapsed_ms": float(agg.get("elapsed_ms", 0.0)),
    }


def generate_smartscript_adoption_cockpit(
    repo_root: Path | str,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate a live 3-Gear SmartScript adoption cockpit receipt from `.ops/` state.

    Reports S0/S1/S2 tier mix, adoption %, Pareto token/USD uplift,
    missed-SmartScript count, and newly crystallized SmartScripts honestly.
    Missing or unmeasured dimensions are explicitly zeroed / ``None`` with
    ``status="UNMEASURED"``.
    """
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)
    ops_dir = root / ".ops"

    tier_mix: dict[str, int] = {"S0": 0, "S1": 0, "S2": 0}
    gear_mix_non_plumbing: dict[str, int] = {"S0": 0, "S1": 0, "S2": 0}
    plumbing_runs = 0
    real_workflow_runs = 0
    total_events = 0
    ss_hits = 0
    missed_count = 0
    crystallized_names: set[str] = set()
    token_uplift_sum = 0.0
    usd_uplift_sum = 0.0
    has_token_uplift = False
    has_usd_uplift = False
    measured = False
    seen_ss_ids: set[str] = set()

    receipt_path = ops_dir / "smartscript_adoption_receipt.json"
    if receipt_path.is_file():
        try:
            raw = json.loads(receipt_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            raw = None
        if isinstance(raw, Mapping):
            measured = True
            raw_mix = raw.get("tier_mix")
            if isinstance(raw_mix, Mapping):
                for gear in ("S0", "S1", "S2"):
                    val = raw_mix.get(gear)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        tier_mix[gear] = int(val)
                        gear_mix_non_plumbing[gear] = int(val)
                real_workflow_runs = sum(gear_mix_non_plumbing.values())
            raw_hits = raw.get("ss_hits")
            if isinstance(raw_hits, (int, float)) and not isinstance(raw_hits, bool):
                ss_hits = max(ss_hits, int(raw_hits))
            raw_missed = raw.get("missed_smartscript_count")
            if isinstance(raw_missed, (int, float)) and not isinstance(raw_missed, bool):
                missed_count = int(raw_missed)
            raw_names = raw.get("newly_crystallized_names")
            if isinstance(raw_names, list):
                for name in raw_names:
                    if isinstance(name, str) and name.strip():
                        crystallized_names.add(name.strip())
            raw_tok = raw.get("pareto_token_uplift")
            if isinstance(raw_tok, (int, float)) and not isinstance(raw_tok, bool):
                token_uplift_sum = float(raw_tok)
                has_token_uplift = True
            raw_usd = raw.get("pareto_usd_uplift")
            if isinstance(raw_usd, (int, float)) and not isinstance(raw_usd, bool):
                usd_uplift_sum = float(raw_usd)
                has_usd_uplift = True

    ledger_path = ops_dir / "capability_ledger.jsonl"
    if ledger_path.is_file():
        try:
            lines = ledger_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, Mapping):
                continue
            total_events += 1
            detail = row.get("detail") if isinstance(row.get("detail"), Mapping) else {}
            gear_key = _infer_gear(row)
            if gear_key in tier_mix:
                tier_mix[gear_key] += 1
                ss_hits += 1
                measured = True
                if _is_plumbing_receipt(row):
                    plumbing_runs += 1
                else:
                    gear_mix_non_plumbing[gear_key] += 1
                    real_workflow_runs += 1
                for id_val in (
                    row.get("execution_id"),
                    row.get("event_id"),
                    detail.get("receipt_id"),
                ):
                    if isinstance(id_val, str) and id_val.strip():
                        seen_ss_ids.add(id_val.strip())
            event_name = str(row.get("event") or "").strip().lower()
            state_name = str(row.get("state") or "").strip().lower()
            if (
                row.get("missed_smartscript") is True
                or event_name in {"missed_smartscript", "smartscript_missed"}
                or state_name == "missed_smartscript"
            ):
                missed_count += 1
                measured = True
            if (
                row.get("newly_crystallized") is True
                or event_name in {"smartscript_crystallized", "crystallized_smartscript"}
            ):
                name = (
                    row.get("smartscript_name")
                    or row.get("capability_id")
                    or row.get("organ")
                    or row.get("name")
                )
                if isinstance(name, str) and name.strip():
                    crystallized_names.add(name.strip())
                    measured = True
            row_tok = row.get("pareto_token_uplift")
            if row_tok is None:
                row_tok = detail.get("pareto_token_uplift")
            if row_tok is None:
                row_tok = detail.get("tokens_saved")
            if isinstance(row_tok, (int, float)) and not isinstance(row_tok, bool) and row_tok > 0:
                token_uplift_sum += float(row_tok)
                has_token_uplift = True
                measured = True
            row_usd = row.get("pareto_usd_uplift")
            if row_usd is None:
                row_usd = detail.get("pareto_usd_uplift")
            if row_usd is None:
                row_usd = detail.get("usd_saved")
            if isinstance(row_usd, (int, float)) and not isinstance(row_usd, bool) and row_usd > 0:
                usd_uplift_sum += float(row_usd)
                has_usd_uplift = True
                measured = True

    for rel_receipt in (
        ops_dir / "smartscripts" / "exec_receipts.jsonl",
        ops_dir / "smartscripts" / "receipts.jsonl",
    ):
        if not rel_receipt.is_file():
            continue
        try:
            rec_lines = rel_receipt.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw_line in rec_lines:
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, Mapping):
                continue
            if str(rec.get("execution_mode") or "").strip().lower() == "dry_run" or rec.get("dry_run") is True:
                continue
            if rec.get("success") is not True:
                continue
            rec_ids = [
                str(rec.get(k)).strip()
                for k in ("execution_id", "receipt_id")
                if isinstance(rec.get(k), str) and str(rec.get(k)).strip()
            ]
            if rec_ids and any(rid in seen_ss_ids for rid in rec_ids):
                continue
            gear_key = _infer_gear(rec) or "S0"
            tier_mix[gear_key] += 1
            ss_hits += 1
            total_events += 1
            measured = True
            if _is_plumbing_receipt(rec):
                plumbing_runs += 1
            else:
                gear_mix_non_plumbing[gear_key] += 1
                real_workflow_runs += 1
            for rid in rec_ids:
                seen_ss_ids.add(rid)
            tok_val = rec.get("tokens_saved")
            if tok_val is None:
                tok_val = rec.get("tokens_saved_est")
            if isinstance(tok_val, (int, float)) and not isinstance(tok_val, bool) and tok_val > 0:
                token_uplift_sum += float(tok_val)
                has_token_uplift = True
            usd_val = rec.get("usd_saved")
            if isinstance(usd_val, (int, float)) and not isinstance(usd_val, bool) and usd_val > 0:
                usd_uplift_sum += float(usd_val)
                has_usd_uplift = True

    cursor_path = ops_dir / "smartscripts" / "crystallizer_cursor.json"
    if cursor_path.is_file():
        try:
            cursor_data = json.loads(cursor_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            cursor_data = None
        if isinstance(cursor_data, Mapping):
            for key in ("newly_crystallized_names", "crystallized", "activated_skills"):
                vals = cursor_data.get(key)
                if isinstance(vals, list):
                    for item in vals:
                        if isinstance(item, str) and item.strip():
                            crystallized_names.add(item.strip())
                            measured = True

    non_plumbing_total = (
        gear_mix_non_plumbing["S0"]
        + gear_mix_non_plumbing["S1"]
        + gear_mix_non_plumbing["S2"]
    )
    non_plumbing_events = max(0, total_events - plumbing_runs)
    denom = max(non_plumbing_events, non_plumbing_total)
    if not measured:
        adoption_pct: float | None = None
    elif non_plumbing_total == 0:
        adoption_pct = 0.0
    else:
        adoption_pct = (
            round((non_plumbing_total / denom) * 100.0, 2) if denom > 0 else 0.0
        )
    sorted_names = sorted(crystallized_names)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "status": "MEASURED" if measured else "UNMEASURED",
        "adoption_pct": adoption_pct,
        "ss_hits": ss_hits,
        "tier_mix": tier_mix,
        "plumbing_runs": plumbing_runs,
        "real_workflow_runs": real_workflow_runs,
        "gear_mix_non_plumbing": gear_mix_non_plumbing,
        "pareto_token_uplift": round(token_uplift_sum, 3) if has_token_uplift else None,
        "pareto_usd_uplift": round(usd_uplift_sum, 6) if has_usd_uplift else None,
        "missed_smartscript_count": missed_count,
        "newly_crystallized_count": len(sorted_names),
        "newly_crystallized_names": sorted_names,
        "total_events": total_events,
    }


def verify_zero_unavailable_cells(hud_payload: Mapping[str, Any]) -> dict[str, Any]:
    """Verify that 0 cells in ``organism-hud --json`` report ``status == 'unavailable'``."""
    unavailable: list[str] = []
    for section in HUD_SECTIONS:
        cell = hud_payload.get(section)
        if not isinstance(cell, Mapping) or str(cell.get("status", "")).lower() == "unavailable":
            unavailable.append(section)
    return {
        "ok": len(unavailable) == 0,
        "unavailable_count": len(unavailable),
        "unavailable_cells": unavailable,
    }


def _ensure_live_ledgers(root: Path, now: datetime) -> None:
    ops_dir = root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    degraded_path = ops_dir / "degraded_organs.jsonl"
    if not degraded_path.exists():
        degraded_path.write_text("", encoding="utf-8")

    cap_path = ops_dir / "capability_ledger.jsonl"
    has_events = False
    if cap_path.is_file():
        try:
            has_events = bool(cap_path.read_text(encoding="utf-8", errors="replace").strip())
        except OSError:
            has_events = False
    if not has_events:
        tick_event = {
            "ts_utc": now.isoformat(),
            "system": "s0_blood",
            "organ": "live_hud_receipt_generator",
            "event": "hud_receipt_refresh",
            "status": "effective",
        }
        with cap_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(tick_event, sort_keys=True) + "\n")


def refresh_live_hud_receipts(
    repo_root: Path | str,
    *,
    gpu_preference: str | None = None,
    nvidia_smi_runner: Callable[..., Any] | None = None,
    ensure_ledgers: bool = True,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate and atomically persist all live HUD receipts and verify 0 unavailable cells."""
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)
    ops_dir = root / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    organ_receipt = generate_organ_activation_audit(root, now_utc=now)
    orphan_receipt = generate_orphan_sweep_audit(root, now_utc=now)
    depot_receipt = generate_depot_parity(root, now_utc=now)
    multiseat_receipt = generate_multiseat_telemetry(
        root,
        gpu_preference=gpu_preference,
        nvidia_smi_runner=nvidia_smi_runner,
        now_utc=now,
    )
    hub_telemetry_receipt = generate_multi_repo_hub_telemetry(
        root,
        now_utc=now,
    )
    adoption_receipt = generate_smartscript_adoption_cockpit(
        root,
        now_utc=now,
    )

    organ_path = atomic_write_json(ops_dir / "organ_activation_audit.json", organ_receipt)
    orphan_path = atomic_write_json(ops_dir / "orphan_sweep_audit.json", orphan_receipt)
    depot_path = atomic_write_json(ops_dir / "depot_parity.json", depot_receipt)
    multiseat_path = atomic_write_json(
        ops_dir / "win_multiseat_research_receipt.json",
        multiseat_receipt,
    )
    hub_telemetry_path = atomic_write_json(
        ops_dir / "multi_repo_hub_telemetry.json",
        hub_telemetry_receipt,
    )
    adoption_path = atomic_write_json(
        ops_dir / "smartscript_adoption_cockpit.json",
        adoption_receipt,
    )

    if ensure_ledgers:
        _ensure_live_ledgers(root, now)

    snapshot_dict = collect_organism_hud(root, now_utc=now).to_dict()
    snapshot_path = atomic_write_json(ops_dir / "live_hud_snapshot.json", snapshot_dict)
    verification = verify_zero_unavailable_cells(snapshot_dict)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "ok": verification["ok"],
        "unavailable_count": verification["unavailable_count"],
        "unavailable_cells": verification["unavailable_cells"],
        "receipt_paths": {
            "organ_activation_audit": str(organ_path),
            "orphan_sweep_audit": str(orphan_path),
            "depot_parity": str(depot_path),
            "multiseat": str(multiseat_path),
            "multi_repo_hub_telemetry": str(hub_telemetry_path),
            "smartscript_adoption_cockpit": str(adoption_path),
            "live_hud_snapshot": str(snapshot_path),
        },
        "multi_repo_hub_telemetry": hub_telemetry_receipt,
        "smartscript_adoption_cockpit": adoption_receipt,
        "snapshot": snapshot_dict,
    }


def autopilot_tick_refresh_hud(
    repo_root: Path | str,
    *,
    gpu_preference: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Autopilot-tick hook that refreshes all HUD receipts atomically."""
    return refresh_live_hud_receipts(
        repo_root,
        gpu_preference=gpu_preference,
        ensure_ledgers=True,
        now_utc=now_utc,
    )


FRAME_LATENCY_BUDGET_MS = 50.0
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'`<>|]+")
_UNIX_HOME_RE = re.compile(r"/(?:Users|home)/[^\s\"'`<>|]+")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_SECRET_RE = re.compile(
    r"(?i)\b(?:bearer\s+[A-Za-z0-9._\-]+|sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{12,}|"
    r"(?:api[_-]?key|token|secret)\s*[:=]\s*[^\s,;]+)"
)


def redact_plain_english(text: str) -> str:
    """Apply strict Bucket-A redaction (no host paths, UUIDs/CIDs, or secrets)."""
    cleaned = _SECRET_RE.sub("<redacted>", text)
    cleaned = _WIN_PATH_RE.sub("<path>", cleaned)
    cleaned = _UNIX_HOME_RE.sub("<path>", cleaned)
    cleaned = _UUID_RE.sub("<id>", cleaned)
    return cleaned


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 3)
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    weight = rank - low
    return round(sorted_values[low] + (sorted_values[high] - sorted_values[low]) * weight, 3)


def _load_frame_latency_samples(ops_dir: Path) -> list[float]:
    samples: list[float] = []
    jsonl_path = ops_dir / "control_room_frame_latency.jsonl"
    if jsonl_path.is_file():
        try:
            for raw_line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, Mapping):
                    val = row.get("frame_ms")
                    if val is None:
                        val = row.get("latency_ms")
                    if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                        samples.append(float(val))
        except OSError:
            pass
    json_path = ops_dir / "frame_latency_samples.json"
    if not samples and json_path.is_file():
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
            items = raw.get("samples_ms") if isinstance(raw, Mapping) else raw
            if isinstance(items, list):
                for val in items:
                    if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                        samples.append(float(val))
        except (OSError, json.JSONDecodeError):
            pass
    return samples


def generate_frame_latency_receipt(
    repo_root: Path | str,
    *,
    samples_ms: list[float] | None = None,
    budget_ms: float = FRAME_LATENCY_BUDGET_MS,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate a live ``<50ms`` control-room frame latency receipt with ``p95``."""
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)
    if samples_ms is None:
        raw_samples = _load_frame_latency_samples(root / ".ops")
    else:
        raw_samples = [
            float(v) for v in samples_ms if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
        ]
    sorted_samples = sorted(raw_samples)
    if not sorted_samples:
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_utc": now.isoformat(),
            "status": "UNMEASURED",
            "sample_count": 0,
            "budget_ms": float(budget_ms),
            "p50_ms": None,
            "p95_ms": None,
            "max_ms": None,
            "within_budget": None,
        }
    p50 = _percentile(sorted_samples, 50.0)
    p95 = _percentile(sorted_samples, 95.0)
    max_ms = round(sorted_samples[-1], 3)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "status": "MEASURED",
        "sample_count": len(sorted_samples),
        "budget_ms": float(budget_ms),
        "p50_ms": p50,
        "p95_ms": p95,
        "max_ms": max_ms,
        "within_budget": p95 < float(budget_ms),
    }


def _load_tentacles(ops_dir: Path) -> list[Mapping[str, Any]] | None:
    for filename in ("sidebar_tentacles.json", "tentacle_visibility.json"):
        candidate = ops_dir / filename
        if candidate.is_file():
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw, Mapping) and isinstance(raw.get("tentacles"), list):
                    return [t for t in raw["tentacles"] if isinstance(t, Mapping)]
                if isinstance(raw, list):
                    return [t for t in raw if isinstance(t, Mapping)]
            except (OSError, json.JSONDecodeError):
                return None
    return None


def generate_tentacle_visibility_receipt(
    repo_root: Path | str,
    *,
    tentacles: list[Mapping[str, Any]] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Generate a Bucket-A redacted sidebar tentacle visibility summary receipt."""
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)
    rows = tentacles if tentacles is not None else _load_tentacles(root / ".ops")
    if rows is None:
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_utc": now.isoformat(),
            "status": "UNMEASURED",
            "visible_count": 0,
            "hidden_count": 0,
            "total_count": 0,
            "tentacles": [],
        }

    sanitized: list[dict[str, Any]] = []
    visible_count = 0
    for idx, entry in enumerate(rows):
        is_visible = bool(entry.get("visible", True))
        if is_visible:
            visible_count += 1
        label = redact_plain_english(str(entry.get("label") or entry.get("name") or f"tentacle-{idx + 1}"))
        status = redact_plain_english(str(entry.get("status") or ("visible" if is_visible else "hidden")))
        sanitized.append({"label": label, "visible": is_visible, "status": status})

    total_count = len(sanitized)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "status": "MEASURED",
        "visible_count": visible_count,
        "hidden_count": total_count - visible_count,
        "total_count": total_count,
        "tentacles": sanitized,
    }


def generate_plain_english_hud_snapshot(
    repo_root: Path | str,
    *,
    samples_ms: list[float] | None = None,
    tentacles: list[Mapping[str, Any]] | None = None,
    budget_ms: float = FRAME_LATENCY_BUDGET_MS,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build a Bucket-A redacted Honesty Ladder JSON HUD snapshot."""
    root = Path(repo_root).resolve()
    now = _utc_now(now_utc)
    latency = generate_frame_latency_receipt(
        root, samples_ms=samples_ms, budget_ms=budget_ms, now_utc=now
    )
    visibility = generate_tentacle_visibility_receipt(
        root, tentacles=tentacles, now_utc=now
    )

    if latency["status"] == "MEASURED":
        budget_note = "within budget" if latency["within_budget"] else "over budget"
        latency_phrase = f"frame p95 {latency['p95_ms']}ms ({budget_note}, <{latency['budget_ms']}ms target)"
    else:
        latency_phrase = "frame latency unmeasured"

    if visibility["status"] == "MEASURED":
        vis_phrase = f"{visibility['visible_count']}/{visibility['total_count']} tentacles visible"
    else:
        vis_phrase = "tentacle visibility unmeasured"

    summary = redact_plain_english(f"Control room: {latency_phrase}; {vis_phrase}.")
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "bucket_a_redacted": True,
        "honesty_ladder": {
            "frame_latency": "live_measured" if latency["status"] == "MEASURED" else "unmeasured",
            "tentacle_visibility": "live_measured" if visibility["status"] == "MEASURED" else "unmeasured",
        },
        "frame_latency": latency,
        "tentacle_visibility": visibility,
        "summary": summary,
    }


def render_hud_snapshot_markdown(snapshot: Mapping[str, Any]) -> str:
    """Render a plain-English, Bucket-A redacted Markdown HUD receipt snapshot."""
    generated = redact_plain_english(str(snapshot.get("generated_utc") or "n/a"))
    summary = redact_plain_english(str(snapshot.get("summary") or ""))
    latency = snapshot.get("frame_latency") or {}
    visibility = snapshot.get("tentacle_visibility") or {}
    ladder = snapshot.get("honesty_ladder") or {}

    lines = [
        "# Organism HUD Receipt Snapshot",
        "",
        f"- **Generated (UTC):** {generated}",
        f"- **Summary:** {summary}",
        (
            f"- **Honesty Ladder:** frame_latency=`{ladder.get('frame_latency', 'unmeasured')}`, "
            f"tentacle_visibility=`{ladder.get('tentacle_visibility', 'unmeasured')}`"
        ),
        "",
        "## Control-Room Frame Latency",
    ]
    if latency.get("status") == "MEASURED":
        status_label = "PASS" if latency.get("within_budget") else "OVER BUDGET"
        lines.extend(
            [
                f"- **Status:** {status_label} (budget `<{latency.get('budget_ms')}ms`)",
                f"- **p95:** {latency.get('p95_ms')}ms | **p50:** {latency.get('p50_ms')}ms | **max:** {latency.get('max_ms')}ms",
                f"- **Samples:** {latency.get('sample_count')}",
            ]
        )
    else:
        lines.append("- **Status:** Unmeasured (no frame latency samples recorded)")

    lines.extend(["", "## Sidebar Tentacle Visibility"])
    if visibility.get("status") == "MEASURED":
        lines.append(
            f"- **Visible:** {visibility.get('visible_count')} / {visibility.get('total_count')} "
            f"(hidden: {visibility.get('hidden_count')})"
        )
        for item in visibility.get("tentacles") or []:
            mark = "visible" if item.get("visible") else "hidden"
            lines.append(f"  - {item.get('label')}: {mark} ({item.get('status')})")
    else:
        lines.append("- **Status:** Unmeasured (no sidebar tentacle state recorded)")

    return redact_plain_english("\n".join(lines) + "\n")
