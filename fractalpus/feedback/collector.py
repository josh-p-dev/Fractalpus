"""Emergent feedback collector, consent-gated spec gatherer, and local draft store."""

from __future__ import annotations

import ctypes
import importlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import fractalpus
from fractalpus.feedback.deep_synthesizer import (
    render_deep_feedback_markdown,
    suggest_feedback_title,
    synthesize_deep_feedback,
)
from fractalpus.feedback.redactor import redact_text, verify_redacted
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SystemSpecsLevel = Literal["none", "os_only", "full_specs"]

_VALID_SPEC_LEVELS = frozenset({"none", "os_only", "full_specs"})
_GPU_INFO_CACHE: tuple[bool, str | None] = (False, None)
_FORBIDDEN_FILENAMES = frozenset({".env", "id_rsa", "id_ed25519", "credentials.json"})
_FORBIDDEN_EXTENSIONS = frozenset({".pem", ".key", ".p12", ".pfx", ".secret"})


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _is_forbidden_path(path: Path) -> bool:
    name_low = path.name.lower()
    if name_low in _FORBIDDEN_FILENAMES or name_low.startswith(".env."):
        return True
    return path.suffix.lower() in _FORBIDDEN_EXTENSIONS


def _detect_install_channel(repo_root: Path) -> str:
    if (repo_root / "pyproject.toml").is_file() and (repo_root / ".git").exists():
        return "source-editable"
    if (repo_root / ".ops" / "fractalpus.json").is_file():
        return "project-installed"
    return "unknown"


def _get_plugin_root() -> Path | None:
    try:
        from fractalpus._paths import get_plugin_root

        return get_plugin_root()
    except (ImportError, OSError):
        return None


def _count_skills(repo_root: Path) -> int:
    candidates: list[Path] = [
        repo_root / "skills",
        repo_root / ".ops" / "skills",
    ]
    plugin_root = _get_plugin_root()
    if plugin_root is not None:
        candidates.append(plugin_root / "skills")
    if getattr(fractalpus, "__file__", None):
        candidates.append(Path(fractalpus.__file__).resolve().parent.parent / "skills")

    seen_dirs: set[Path] = set()
    seen_skills: set[Path] = set()
    for sdir in candidates:
        try:
            resolved_dir = sdir.resolve()
        except OSError:
            continue
        if resolved_dir in seen_dirs or not resolved_dir.is_dir():
            continue
        seen_dirs.add(resolved_dir)
        try:
            for p in resolved_dir.iterdir():
                if p.is_dir() and not p.name.startswith("."):
                    seen_skills.add(p.resolve())
        except OSError:
            pass
    return len(seen_skills)


def _detect_native_binary_status(repo_root: Path) -> str:
    candidates: list[Path] = [
        repo_root / "native" / "target" / "release",
        repo_root / "fractalpus" / "_native",
        repo_root / ".ops" / "native",
    ]
    if getattr(fractalpus, "__file__", None):
        candidates.append(Path(fractalpus.__file__).resolve().parent / "_native")
    plugin_root = _get_plugin_root()
    if plugin_root is not None:
        candidates.append(plugin_root / "native" / "target" / "release")
        candidates.append(plugin_root / "fractalpus" / "_native")

    seen: set[Path] = set()
    for directory in candidates:
        try:
            resolved = directory.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        for ext in ("fractalpus-native*.exe", "*.exe", "*.dll", "*.so", "*.dylib", "*.pyd"):
            if any(resolved.glob(ext)):
                return "available"
    if shutil.which("fractalpus-native"):
        return "available"
    return "python-fallback"


def _count_files(directory: Path, pattern: str = "*") -> int:
    if not directory.is_dir():
        return 0
    try:
        return sum(1 for p in directory.glob(pattern) if p.is_file() and not _is_forbidden_path(p))
    except OSError:
        return 0


_SMARTSCRIPT_SUFFIXES = frozenset({".py", ".sh", ".json", ".yaml", ".yml"})
_SMARTSCRIPT_IGNORED_DIRS = frozenset({"runs", "packs", "logs", "cache", "tmp", "__pycache__"})


def _scan_smartscripts_under_root(root: Path, seen: set[Path]) -> None:
    ops_ss_dir = root / ".ops" / "smartscripts"
    if ops_ss_dir.is_dir():
        try:
            for p in ops_ss_dir.iterdir():
                if _is_forbidden_path(p):
                    continue
                if p.is_file() and p.suffix.lower() in _SMARTSCRIPT_SUFFIXES:
                    seen.add(p.resolve())
                elif (
                    p.is_dir()
                    and not p.name.startswith(".")
                    and p.name.lower() not in _SMARTSCRIPT_IGNORED_DIRS
                ):
                    try:
                        if any(
                            child.is_file()
                            and child.suffix.lower() in _SMARTSCRIPT_SUFFIXES
                            and not _is_forbidden_path(child)
                            for child in p.iterdir()
                        ):
                            seen.add(p.resolve())
                    except OSError:
                        pass
        except OSError:
            pass
    ops_packs_dir = ops_ss_dir / "packs"
    if ops_packs_dir.is_dir():
        try:
            for p in ops_packs_dir.iterdir():
                if _is_forbidden_path(p):
                    continue
                if (
                    p.is_file() and p.suffix.lower() in _SMARTSCRIPT_SUFFIXES
                ) or (p.is_dir() and not p.name.startswith(".")):
                    seen.add(p.resolve())
        except OSError:
            pass
    packs_dir = root / "smartscripts" / "packs"
    if packs_dir.is_dir():
        try:
            for p in packs_dir.glob("*.json"):
                if p.is_file() and not _is_forbidden_path(p):
                    seen.add(p.resolve())
        except OSError:
            pass
    ss_dir = root / "smartscripts"
    if ss_dir.is_dir():
        try:
            for p in ss_dir.iterdir():
                if (
                    p.is_file()
                    and p.suffix.lower() in _SMARTSCRIPT_SUFFIXES
                    and not _is_forbidden_path(p)
                ):
                    seen.add(p.resolve())
        except OSError:
            pass


def _count_smartscript_files(repo_root: Path) -> int:
    seen: set[Path] = set()
    seen_roots: set[Path] = set()

    primary_root = Path(repo_root)
    try:
        resolved_primary = primary_root.resolve()
        if resolved_primary.is_dir():
            seen_roots.add(resolved_primary)
            _scan_smartscripts_under_root(resolved_primary, seen)
    except OSError:
        pass

    if seen:
        return len(seen)

    fallback_roots: list[Path] = []
    plugin_root = _get_plugin_root()
    if plugin_root is not None:
        fallback_roots.append(plugin_root)
    if getattr(fractalpus, "__file__", None):
        fallback_roots.append(Path(fractalpus.__file__).resolve().parent.parent)

    for candidate in fallback_roots:
        try:
            resolved_root = candidate.resolve()
        except OSError:
            continue
        if resolved_root in seen_roots or not resolved_root.is_dir():
            continue
        seen_roots.add(resolved_root)
        _scan_smartscripts_under_root(resolved_root, seen)
    return len(seen)


def _detect_fractalpus_version(repo_root: Path) -> str:
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8", errors="replace")
            match = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', text)
            if match:
                return match.group(1).strip()
        except OSError:
            pass

    ver = getattr(fractalpus, "__version__", None)
    if isinstance(ver, str) and ver.strip() and ver.strip().lower() != "unknown":
        return ver.strip()

    try:
        return importlib.metadata.version("fractalpus")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _extract_active_gear(cfg: dict[str, Any]) -> str | None:
    gear_state = cfg.get("gear_state")
    if isinstance(gear_state, dict):
        nested = gear_state.get("active_gear")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    for key in ("active_gear", "gear"):
        val = cfg.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def collect_runtime_metadata(repo_root: Path) -> dict[str, Any]:
    """Collect non-PII Fractalpus runtime metadata with zero local paths."""
    root = Path(repo_root)
    ops_cfg = _read_json_safe(root / ".ops" / "fractalpus.json") or {}
    base_cfg = _read_json_safe(root / "fractalpus.config.json") or {}

    active_gear = (
        _extract_active_gear(ops_cfg)
        or _extract_active_gear(base_cfg)
        or "unknown"
    )
    autonomy_profile = str(
        ops_cfg.get("autonomy_profile")
        or base_cfg.get("autonomy_profile")
        or "default"
    )

    smartscripts_count = _count_smartscript_files(root)
    skills_count = _count_skills(root)

    return {
        "fractalpus_version": _detect_fractalpus_version(root),
        "install_channel": _detect_install_channel(root),
        "python_version": platform.python_version(),
        "native_binary_status": _detect_native_binary_status(root),
        "active_gear": active_gear,
        "autonomy_profile": autonomy_profile,
        "smartscripts_count": smartscripts_count,
        "skills_count": skills_count,
    }


def _get_total_ram_gb() -> float | None:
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
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return round(stat.ullTotalPhys / (1024**3), 2)
            return None
        if hasattr(os, "sysconf"):
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if isinstance(pages, int) and isinstance(page_size, int) and pages > 0 and page_size > 0:
                return round((pages * page_size) / (1024**3), 2)
    except (OSError, ValueError, AttributeError):
        return None
    return None


def _get_gpu_info() -> str | None:
    global _GPU_INFO_CACHE
    cached, value = _GPU_INFO_CACHE
    if cached:
        return value
    kwargs = windows_silent_subprocess_kwargs()
    result: str | None = None
    try:
        if sys.platform == "win32":
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "(Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) -join '; '",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
                **kwargs,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                result = proc.stdout.strip()
        else:
            proc = subprocess.run(
                ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
                **kwargs,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                result = proc.stdout.strip().splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError):
        result = None
    _GPU_INFO_CACHE = (True, result)
    return result


def collect_system_specs(level: str = "none") -> dict[str, Any]:
    """Collect OS/hardware specs strictly according to explicit consent level."""
    normalized = str(level).strip().lower()
    if normalized not in _VALID_SPEC_LEVELS:
        raise ValueError(
            f"Unknown system_specs level '{level}'. Expected one of: none, os_only, full_specs."
        )
    if normalized == "none":
        return {"consent_level": "none", "included": False}

    info: dict[str, Any] = {
        "consent_level": normalized,
        "included": True,
        "os_name": platform.system(),
        "os_release": platform.release(),
        "os_version": platform.version(),
        "platform_family": sys.platform,
    }
    if normalized == "full_specs":
        info["cpu_arch"] = platform.machine() or "unknown"
        info["cpu_logical_cores"] = os.cpu_count()
        info["total_ram_gb"] = _get_total_ram_gb()
        info["gpu_info"] = _get_gpu_info()
    return info


def _extract_scar_summary(item: Any) -> str | None:
    if isinstance(item, str):
        text = item.strip()
        return text[:120] if text else None
    if isinstance(item, dict):
        for key in ("title", "name", "summary", "scar", "slug", "id", "message"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:120]
    return None


def _count_jsonl_lines(path: Path) -> int:
    if not path.is_file() or _is_forbidden_path(path):
        return 0
    try:
        with path.open(encoding="utf-8", errors="ignore") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return 0


def _collect_scars_from_json(path: Path, summaries: list[str]) -> int:
    if not path.is_file() or _is_forbidden_path(path):
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return 0

    if isinstance(data, list):
        for item in data:
            if len(summaries) >= 10:
                break
            s = _extract_scar_summary(item)
            if s:
                summaries.append(s)
        return len(data)

    if isinstance(data, dict):
        list_items: list[Any] | None = None
        for key in ("scars", "items", "entries", "triaged", "records"):
            val = data.get(key)
            if isinstance(val, list):
                list_items = val
                break

        explicit_count: int | None = None
        for ckey in ("count", "total", "total_scars"):
            cval = data.get(ckey)
            if isinstance(cval, int) and not isinstance(cval, bool):
                explicit_count = cval
                break

        if list_items is not None:
            for item in list_items:
                if len(summaries) >= 10:
                    break
                s = _extract_scar_summary(item)
                if s:
                    summaries.append(s)
            if explicit_count is not None:
                return max(len(list_items), explicit_count)
            return len(list_items)

        if explicit_count is not None:
            return explicit_count

        for k, v in data.items():
            if len(summaries) >= 10:
                break
            s = _extract_scar_summary(v) or str(k)[:120]
            if s:
                summaries.append(s)
        return len(data)

    return 0


def normalize_capability_ledger_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Normalize capability ledger record field aliases across schema versions."""
    cap_name = ""
    for key in ("capability_id", "capability", "name"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            cap_name = val.strip()
            break
    outcome = ""
    for key in ("outcome", "status"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            outcome = val.strip().lower()
            break
    return {
        **entry,
        "capability_id": cap_name,
        "outcome": outcome,
    }


def _format_ledger_diagnostic(invoked: int, effective: int, outcome_breakdown: dict[str, int]) -> str:
    if invoked > 0 and effective == 0:
        if outcome_breakdown:
            parts = ", ".join(
                f"{k}={v}"
                for k, v in sorted(outcome_breakdown.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))
            )
            return f"invoked={invoked}, effective=0 (breakdown: {parts})"
        return f"invoked={invoked}, effective=0"
    return ""


def _read_capability_ledger_summary(ops_dir: Path) -> dict[str, Any]:
    """Safely read token-savings accounting from ``.ops/(telemetry/)capability_ledger.json(l)``."""
    summary: dict[str, Any] = {
        "present": False,
        "entries_count": 0,
        "tokens_saved": 0,
        "estimated_usd_saved": 0.0,
        "invoked": 0,
        "effective": 0,
        "time_saved_ms": 0,
        "outcome_breakdown": {},
        "diagnostic": "",
    }
    json_candidates = (
        ops_dir / "capability_ledger.json",
        ops_dir / "telemetry" / "capability_ledger.json",
    )
    for json_path in json_candidates:
        if json_path.is_file() and not _is_forbidden_path(json_path):
            data = _read_json_safe(json_path)
            if data is not None:
                summary["present"] = True
                entries = data.get("entries") or data.get("events") or data.get("items")
                if isinstance(entries, list):
                    summary["entries_count"] = len(entries)
                elif isinstance(data.get("entries_count"), int) and not isinstance(data.get("entries_count"), bool):
                    summary["entries_count"] = data["entries_count"]
                elif isinstance(data.get("invoked"), int) and not isinstance(data.get("invoked"), bool):
                    summary["entries_count"] = data["invoked"]
                for key in ("invoked", "total_invoked"):
                    val = data.get(key)
                    if isinstance(val, int) and not isinstance(val, bool):
                        summary["invoked"] = val
                        break
                for key in ("effective", "total_effective"):
                    val = data.get(key)
                    if isinstance(val, int) and not isinstance(val, bool):
                        summary["effective"] = val
                        break
                for key in ("time_saved_ms", "total_time_saved_ms"):
                    val = data.get(key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        summary["time_saved_ms"] = int(val)
                        break
                for key in ("tokens_saved", "tokens_saved_est", "total_tokens_saved", "est_tokens_saved"):
                    val = data.get(key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        summary["tokens_saved"] = int(val)
                        break
                for key in ("estimated_usd_saved", "cost_usd_saved", "usd_saved", "total_usd_saved"):
                    val = data.get(key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        summary["estimated_usd_saved"] = round(float(val), 6)
                        break
                raw_breakdown = data.get("outcome_breakdown")
                outcome_breakdown: dict[str, int] = {}
                if isinstance(raw_breakdown, dict):
                    for k, v in raw_breakdown.items():
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            outcome_breakdown[str(k)] = int(v)
                elif isinstance(entries, list):
                    for raw_entry in entries:
                        if not isinstance(raw_entry, dict):
                            continue
                        norm_entry = normalize_capability_ledger_entry(raw_entry)
                        ev_type = (
                            norm_entry.get("event_type").strip().lower()
                            if isinstance(norm_entry.get("event_type"), str)
                            else ""
                        )
                        outcome = str(norm_entry.get("outcome") or "").strip().lower()
                        bd_key = outcome or ev_type or "unspecified"
                        outcome_breakdown[bd_key] = outcome_breakdown.get(bd_key, 0) + 1
                summary["outcome_breakdown"] = outcome_breakdown
                summary["diagnostic"] = _format_ledger_diagnostic(
                    summary["invoked"], summary["effective"], outcome_breakdown
                )
                return summary

    for ledger_dir in (ops_dir, ops_dir / "telemetry"):
        candidate_files = [
            p
            for name in ("capability_ledger.prev.jsonl", "capability_ledger.jsonl")
            if (p := ledger_dir / name).is_file() and not _is_forbidden_path(p)
        ]
        if not candidate_files:
            continue
        count = 0
        tokens = 0
        usd = 0.0
        invoked = 0
        effective = 0
        time_saved_ms = 0
        outcome_breakdown = {}
        seen_event_ids: set[str] = set()
        read_any = False
        for jsonl_path in candidate_files:
            try:
                with jsonl_path.open(encoding="utf-8-sig", errors="ignore") as fh:
                    read_any = True
                    for line in fh:
                        stripped = line.strip()
                        if not stripped:
                            continue
                        try:
                            raw_obj = json.loads(stripped)
                        except (json.JSONDecodeError, ValueError):
                            continue
                        if not isinstance(raw_obj, dict):
                            continue
                        obj = normalize_capability_ledger_entry(raw_obj)
                        ev_id = obj.get("event_id")
                        if isinstance(ev_id, str) and ev_id:
                            if ev_id in seen_event_ids:
                                continue
                            seen_event_ids.add(ev_id)
                        count += 1
                        ev_type = (
                            obj.get("event_type").strip().lower()
                            if isinstance(obj.get("event_type"), str)
                            else ""
                        )
                        outcome = str(obj.get("outcome") or "").strip().lower()
                        bd_key = outcome or ev_type or "unspecified"
                        outcome_breakdown[bd_key] = outcome_breakdown.get(bd_key, 0) + 1
                        if isinstance(obj.get("invoked"), int) and not isinstance(obj.get("invoked"), bool):
                            invoked += obj["invoked"]
                        elif ev_type == "invoked" or outcome in {"invoked", "called", "ran"}:
                            invoked += 1
                        if isinstance(obj.get("effective"), int) and not isinstance(obj.get("effective"), bool):
                            effective += obj["effective"]
                        elif ev_type == "effective" or outcome in {"effective", "success", "ok", "passed"}:
                            effective += 1
                        if isinstance(obj.get("time_saved_ms"), (int, float)) and not isinstance(
                            obj.get("time_saved_ms"), bool
                        ):
                            time_saved_ms += int(obj["time_saved_ms"])
                        for key in ("tokens_saved", "tokens_saved_est", "est_tokens_saved"):
                            val = obj.get(key)
                            if isinstance(val, (int, float)) and not isinstance(val, bool):
                                tokens += int(val)
                                break
                        for key in ("estimated_usd_saved", "cost_usd_saved", "usd_saved"):
                            val = obj.get(key)
                            if isinstance(val, (int, float)) and not isinstance(val, bool):
                                usd += float(val)
                                break
            except OSError:
                continue
        if read_any:
            summary["present"] = True
            summary["entries_count"] = count
            summary["tokens_saved"] = tokens
            summary["estimated_usd_saved"] = round(usd, 6)
            summary["invoked"] = invoked
            summary["effective"] = effective
            summary["time_saved_ms"] = time_saved_ms
            summary["outcome_breakdown"] = outcome_breakdown
            summary["diagnostic"] = _format_ledger_diagnostic(invoked, effective, outcome_breakdown)
            return summary
    return summary


def get_load_average_safe() -> tuple[float, float, float] | None:
    """Return ``os.getloadavg()`` when supported, else ``None`` (Windows-safe)."""
    getloadavg = getattr(os, "getloadavg", None)
    if not callable(getloadavg):
        return None
    try:
        avg = getloadavg()
        if isinstance(avg, tuple) and len(avg) == 3:
            return (float(avg[0]), float(avg[1]), float(avg[2]))
    except (AttributeError, OSError, ValueError, TypeError):
        return None
    return None


def check_ghost_hands_import_hygiene() -> dict[str, Any]:
    """Safely probe ``ghost_hands`` importability without crashing."""
    try:
        importlib.import_module("ghost_hands")
    except Exception as exc:  # noqa: BLE001
        return {
            "module": "ghost_hands",
            "available": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "module": "ghost_hands",
        "available": True,
        "error": None,
    }


def check_ps51_herestring_safety(template: str) -> dict[str, Any]:
    """Detect unsafe PowerShell 5.1 here-string patterns in a script template."""
    issues: list[str] = []
    open_quote: str | None = None
    for idx, line in enumerate(template.splitlines(), start=1):
        stripped_end = line.rstrip("\r\n")
        if open_quote is None:
            if stripped_end.endswith('@"'):
                open_quote = '"'
            elif stripped_end.endswith("@'"):
                open_quote = "'"
            continue
        terminator = f"{open_quote}@"
        if stripped_end == terminator:
            open_quote = None
        elif stripped_end.lstrip() == terminator and stripped_end != terminator:
            issues.append(f"line {idx}: indented here-string terminator {terminator!r}")
            open_quote = None
    if open_quote is not None:
        issues.append(f"unclosed here-string missing column-0 {open_quote}@")
    return {
        "safe": not issues,
        "issues": issues,
    }


def collect_ops_signals(repo_root: Path, *, depth: str = "standard") -> dict[str, Any]:
    """Safely inspect ``.ops/`` for non-secret friction and scar signals."""
    root = Path(repo_root)
    ops_dir = root / ".ops"
    result: dict[str, Any] = {
        "depth": str(depth),
        "scar_count": 0,
        "scar_summaries": [],
        "friction_events_count": 0,
        "degraded_organs_count": 0,
        "autopilot_events_count": 0,
        "smartscripts_count": _count_smartscript_files(root),
        "shifts_count": 0,
        "shift_handoffs_count": 0,
        "capability_ledger": _read_capability_ledger_summary(ops_dir),
    }
    should_synthesize = str(depth).strip().lower() in {"standard", "deep"}
    if not ops_dir.is_dir():
        if should_synthesize:
            result["deep_synthesis"] = synthesize_deep_feedback(root, ops_signals=result)
        return result

    scar_count = 0
    summaries: list[str] = []

    scars_dir = ops_dir / "scars"
    if scars_dir.is_dir():
        scar_files = sorted(
            p for p in scars_dir.iterdir() if p.is_file() and not _is_forbidden_path(p)
        )
        scar_count += len(scar_files)
        for p in scar_files:
            if len(summaries) >= 10:
                break
            try:
                first_line = p.read_text(encoding="utf-8", errors="ignore").splitlines()
                summary = first_line[0].strip().lstrip("# ") if first_line else p.stem
                if summary:
                    summaries.append(summary[:120])
            except OSError:
                summaries.append(p.stem)

    for scars_json in (
        ops_dir / "scars.json",
        ops_dir / "scars_triaged_latest.json",
        ops_dir / "rsi" / "scars_triaged_latest.json",
        ops_dir / "rsi" / "astra_witness_scars.json",
        ops_dir / "graveyard_scars_index.json",
    ):
        scar_count += _collect_scars_from_json(scars_json, summaries)

    scars_jsonl = ops_dir / "scars.jsonl"
    if scars_jsonl.is_file() and not _is_forbidden_path(scars_jsonl):
        try:
            with scars_jsonl.open(encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    scar_count += 1
                    if len(summaries) < 10:
                        try:
                            obj = json.loads(stripped)
                            s = _extract_scar_summary(obj)
                        except (json.JSONDecodeError, ValueError):
                            s = stripped[:120]
                        if s:
                            summaries.append(s)
        except OSError:
            pass

    result["scar_count"] = scar_count
    result["scar_summaries"] = summaries

    friction_paths: set[Path] = set()
    try:
        for p in ops_dir.glob("friction*.jsonl"):
            if p.is_file() and not _is_forbidden_path(p):
                friction_paths.add(p.resolve())
    except OSError:
        pass
    friction_lines = sum(_count_jsonl_lines(p) for p in sorted(friction_paths))

    degraded_organs_count = _count_jsonl_lines(ops_dir / "degraded_organs.jsonl")

    autopilot_paths: set[Path] = set()
    try:
        for p in ops_dir.glob("autopilot*.jsonl"):
            if p.is_file() and not _is_forbidden_path(p):
                autopilot_paths.add(p.resolve())
    except OSError:
        pass
    autopilot_dir = ops_dir / "autopilot"
    if autopilot_dir.is_dir():
        try:
            for p in autopilot_dir.glob("*.jsonl"):
                if p.is_file() and not _is_forbidden_path(p):
                    autopilot_paths.add(p.resolve())
        except OSError:
            pass
    autopilot_events_count = sum(_count_jsonl_lines(p) for p in sorted(autopilot_paths))

    result["degraded_organs_count"] = degraded_organs_count
    result["autopilot_events_count"] = autopilot_events_count
    result["friction_events_count"] = (
        friction_lines + degraded_organs_count + autopilot_events_count
    )

    handoff_paths: set[Path] = set()
    for hdir in (ops_dir / "handoffs", ops_dir / "shift_handoffs"):
        if hdir.is_dir():
            for pat in ("*.md", "*.json"):
                try:
                    for p in hdir.glob(pat):
                        if p.is_file() and not _is_forbidden_path(p):
                            handoff_paths.add(p.resolve())
                except OSError:
                    pass
    try:
        for p in ops_dir.glob("*HANDOFF*"):
            if p.is_file() and not _is_forbidden_path(p):
                handoff_paths.add(p.resolve())
    except OSError:
        pass
    handoffs_count = len(handoff_paths)

    shifts_paths: set[Path] = set()
    shifts_dir = ops_dir / "shifts"
    if shifts_dir.is_dir():
        try:
            for p in shifts_dir.rglob("*"):
                if (
                    p.is_file()
                    and p.suffix.lower() in {".json", ".md"}
                    and not _is_forbidden_path(p)
                ):
                    shifts_paths.add(p.resolve())
        except OSError:
            pass
    shifts_count = len(shifts_paths)

    result["shifts_count"] = shifts_count
    result["shift_handoffs_count"] = handoffs_count
    if should_synthesize:
        result["deep_synthesis"] = synthesize_deep_feedback(root, ops_signals=result)
    return result


def gather_feedback_evidence(
    repo_root: Path,
    *,
    depth: str = "standard",
    system_specs_level: str = "none",
) -> dict[str, Any]:
    """Gather runtime metadata, .ops/ signals, and consent-gated system specs."""
    root = Path(repo_root)
    return {
        "runtime_metadata": collect_runtime_metadata(root),
        "ops_signals": collect_ops_signals(root, depth=depth),
        "system_specs": collect_system_specs(system_specs_level),
    }


def redact_and_verify_feedback(
    text: str | None = None,
    *,
    tier: str = "standard",
    custom_terms: list[str] | None = None,
    repo_identifiers: list[str] | None = None,
    evidence: dict[str, Any] | None = None,
    notes: str | None = None,
    redaction_tier: str | None = None,
) -> dict[str, Any]:
    """Deterministically redact feedback text and verify zero leaks remain.

    When invoked via a SmartScript pack without an explicit ``text`` argument,
    falls back to serializing ``evidence`` and/or ``notes`` so Stage 3 never
    raises ``TypeError`` on missing ``text``.
    """
    effective_tier = (
        str(redaction_tier).strip()
        if redaction_tier and tier == "standard"
        else tier
    )
    if text is None:
        parts: list[str] = []
        if isinstance(notes, str) and notes.strip():
            parts.append(notes.strip())
        if isinstance(evidence, dict) and evidence:
            parts.append(json.dumps(evidence, indent=2, default=str))
        resolved_text = "\n\n".join(parts)
    else:
        resolved_text = str(text)

    redacted = redact_text(
        resolved_text,
        tier=effective_tier,
        custom_terms=custom_terms,
        repo_identifiers=repo_identifiers,
    )
    verification = verify_redacted(
        redacted.redacted_text,
        tier=effective_tier,
        custom_terms=custom_terms,
        repo_identifiers=repo_identifiers,
    )
    return {
        "redacted_text": redacted.redacted_text,
        "audit": redacted.audit.to_dict(),
        "verification": verification.to_dict(),
    }


def build_feedback_draft(
    repo_root: Path,
    *,
    answers: dict[str, Any],
    focus_notes: dict[str, str] | None = None,
    system_specs_level: str = "none",
    redaction_tier: str = "standard",
    custom_terms: list[str] | None = None,
    repo_identifiers: list[str] | None = None,
    depth: str = "standard",
    title: str | None = None,
    gearing: str | None = None,
    focus_areas: list[str] | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """Build a redacted Markdown feedback draft with audit and verification receipts."""
    root = Path(repo_root)
    runtime_meta = collect_runtime_metadata(root)
    system_specs = collect_system_specs(system_specs_level)
    ops_signals = collect_ops_signals(root, depth=depth)

    clean_focus = [str(item).strip() for item in (focus_areas or []) if str(item).strip()]
    clean_notes = notes.strip() if isinstance(notes, str) and notes.strip() else None

    normalized_depth = str(depth).strip().lower()
    deep_synthesis = ops_signals.get("deep_synthesis")
    if normalized_depth in {"standard", "deep"} and not isinstance(deep_synthesis, dict):
        deep_synthesis = synthesize_deep_feedback(
            root,
            ops_signals=ops_signals,
            runtime_metadata=runtime_meta,
        )
        ops_signals["deep_synthesis"] = deep_synthesis

    raw_title = title.strip() if isinstance(title, str) else ""
    if not raw_title or raw_title.lower() == "fractalpus feedback draft":
        resolved_title = suggest_feedback_title(
            deep_synthesis if isinstance(deep_synthesis, dict) else None,
            ops_signals=ops_signals,
            notes=clean_notes,
            focus_areas=clean_focus,
        )
    else:
        resolved_title = raw_title

    heading = f"# {resolved_title}"
    lines: list[str] = [
        heading,
        f"<!-- redaction_tier: {redaction_tier} -->",
        "",
        "## Runtime Metadata",
    ]
    for key, value in runtime_meta.items():
        lines.append(f"- **{key}**: {value}")
    lines.append(f"- **redaction_tier**: {redaction_tier}")
    if gearing and str(gearing).strip():
        lines.append(f"- **gearing**: {str(gearing).strip()}")

    lines.extend(["", "## System Specs"])
    if system_specs.get("included"):
        for key, value in system_specs.items():
            if key in {"included"}:
                continue
            lines.append(f"- **{key}**: {value}")
    else:
        lines.append("- Not included (`consent_level=none`).")

    lines.extend(["", "## Feedback & Friction"])
    narrative_answers = {
        k: v
        for k, v in answers.items()
        if k not in {"depth"} and v is not None and str(v).strip()
    }

    if clean_notes:
        lines.append("### notes")
        lines.append(clean_notes)
        lines.append("")
    if clean_focus and "focus_areas" not in narrative_answers:
        lines.append("### focus_areas")
        lines.append(", ".join(clean_focus))
        lines.append("")
    if narrative_answers:
        for key, value in narrative_answers.items():
            if key == "notes" and clean_notes:
                continue
            lines.append(f"### {key}")
            lines.append(str(value).strip())
            lines.append("")
    elif not clean_notes and not clean_focus:
        meta_parts = [f"depth={depth}"]
        if gearing and str(gearing).strip():
            meta_parts.append(f"gearing={str(gearing).strip()}")
        lines.append(f"- No qualitative narrative answers supplied ({', '.join(meta_parts)}).")
        lines.append("")

    if focus_notes:
        lines.append("## Focus Notes")
        for key, value in focus_notes.items():
            lines.append(f"- **{key}**: {value}")
        lines.append("")

    lines.extend(["## Ops Signals"])
    lines.append(f"- **depth**: {ops_signals['depth']}")
    lines.append(f"- **scar_count**: {ops_signals['scar_count']}")
    lines.append(f"- **friction_events_count**: {ops_signals['friction_events_count']}")
    lines.append(f"- **degraded_organs_count**: {ops_signals['degraded_organs_count']}")
    lines.append(f"- **autopilot_events_count**: {ops_signals['autopilot_events_count']}")
    lines.append(f"- **smartscripts_count**: {ops_signals['smartscripts_count']}")
    lines.append(f"- **shifts_count**: {ops_signals['shifts_count']}")
    lines.append(f"- **shift_handoffs_count**: {ops_signals['shift_handoffs_count']}")
    cap_ledger = ops_signals.get("capability_ledger")
    if isinstance(cap_ledger, dict):
        lines.append(
            f"- **capability_ledger**: present={cap_ledger.get('present', False)}, "
            f"entries={cap_ledger.get('entries_count', 0)}, "
            f"invoked={cap_ledger.get('invoked', 0)}, "
            f"effective={cap_ledger.get('effective', 0)}, "
            f"tokens_saved={cap_ledger.get('tokens_saved', 0)}, "
            f"time_saved_ms={cap_ledger.get('time_saved_ms', 0)}, "
            f"estimated_usd_saved={cap_ledger.get('estimated_usd_saved', 0.0)}"
        )
        outcome_breakdown = cap_ledger.get("outcome_breakdown")
        if isinstance(outcome_breakdown, dict) and outcome_breakdown:
            bd_text = ", ".join(
                f"{k}={v}"
                for k, v in sorted(outcome_breakdown.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))
            )
            lines.append(f"- **capability_ledger_outcome_breakdown**: {bd_text}")
        ledger_diag = cap_ledger.get("diagnostic")
        if isinstance(ledger_diag, str) and ledger_diag.strip():
            lines.append(f"- **capability_ledger_diagnostic**: {ledger_diag.strip()}")
    if ops_signals["scar_summaries"]:
        lines.append("- **scar_summaries**:")
        for summary in ops_signals["scar_summaries"]:
            lines.append(f"  - {summary}")

    if normalized_depth in {"standard", "deep"} and isinstance(deep_synthesis, dict):
        lines.extend(["", render_deep_feedback_markdown(deep_synthesis)])

    raw_markdown = "\n".join(lines).strip() + "\n"
    redacted = redact_text(
        raw_markdown,
        tier=redaction_tier,
        custom_terms=custom_terms,
        repo_identifiers=repo_identifiers,
    )
    verification = verify_redacted(
        redacted.redacted_text,
        tier=redaction_tier,
        custom_terms=custom_terms,
        repo_identifiers=repo_identifiers,
    )

    raw_metadata: dict[str, Any] = {
        "title": resolved_title,
        "runtime_metadata": runtime_meta,
        "system_specs": system_specs,
        "ops_signals": ops_signals,
        "redaction_tier": redaction_tier,
    }
    if gearing and str(gearing).strip():
        raw_metadata["gearing"] = str(gearing).strip()
    if clean_focus:
        raw_metadata["focus_areas"] = clean_focus
    if clean_notes:
        raw_metadata["notes"] = clean_notes
    return {
        "markdown": redacted.redacted_text,
        "raw_metadata": raw_metadata,
        "audit": redacted.audit.to_dict(),
        "verification": verification.to_dict(),
    }


def _ensure_ops_excluded(repo_root: Path) -> None:
    try:
        from fractalpus.skill_prefs.store import ensure_ops_git_exclude

        ensure_ops_git_exclude(repo_root)
        return
    except (ImportError, OSError):
        exclude_path = Path(repo_root) / ".git" / "info" / "exclude"
        if exclude_path.parent.is_dir():
            try:
                existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
                if ".ops/" not in existing.splitlines() and ".ops" not in existing.splitlines():
                    prefix = "\n" if existing and not existing.endswith("\n") else ""
                    exclude_path.write_text(f"{existing}{prefix}.ops/\n", encoding="utf-8")
            except OSError:
                pass
        return


def save_feedback_draft(repo_root: Path, draft: dict[str, Any]) -> tuple[Path, Path]:
    """Save a feedback draft strictly under ``<repo_root>/.ops/feedback/``."""
    root = Path(repo_root)
    feedback_dir = root / ".ops" / "feedback"
    feedback_dir.mkdir(parents=True, exist_ok=True)
    _ensure_ops_excluded(root)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    md_path = feedback_dir / f"{stamp}_feedback.md"
    json_path = feedback_dir / f"{stamp}_feedback.json"

    md_path.write_text(str(draft.get("markdown", "")), encoding="utf-8")
    companion = {
        "raw_metadata": draft.get("raw_metadata", {}),
        "audit": draft.get("audit", {}),
        "verification": draft.get("verification", {}),
        "markdown_file": md_path.name,
        "saved_at": datetime.now(timezone.utc).isoformat(),
    }
    json_path.write_text(json.dumps(companion, indent=2) + "\n", encoding="utf-8")
    return md_path, json_path


def list_feedback_drafts(repo_root: Path) -> list[Path]:
    """Return sorted list of saved ``*_feedback.md`` drafts under ``.ops/feedback/``."""
    feedback_dir = Path(repo_root) / ".ops" / "feedback"
    if not feedback_dir.is_dir():
        return []
    return sorted(p for p in feedback_dir.glob("*_feedback.md") if p.is_file())


def load_feedback_draft(draft_path: Path) -> dict[str, Any]:
    """Load a saved Markdown feedback draft and its companion ``.json`` receipt."""
    md_path = Path(draft_path)
    markdown = md_path.read_text(encoding="utf-8")
    json_path = md_path.with_suffix(".json")
    metadata: dict[str, Any] = {}
    if json_path.is_file():
        loaded = _read_json_safe(json_path)
        if loaded is not None:
            metadata = loaded
    return {
        "path": str(md_path),
        "markdown": markdown,
        "metadata": metadata,
    }


count_smartscripts = _count_smartscript_files

__all__ = [
    "SystemSpecsLevel",
    "build_feedback_draft",
    "check_ghost_hands_import_hygiene",
    "check_ps51_herestring_safety",
    "collect_ops_signals",
    "collect_runtime_metadata",
    "collect_system_specs",
    "count_smartscripts",
    "gather_feedback_evidence",
    "get_load_average_safe",
    "list_feedback_drafts",
    "load_feedback_draft",
    "normalize_capability_ledger_entry",
    "redact_and_verify_feedback",
    "save_feedback_draft",
]
