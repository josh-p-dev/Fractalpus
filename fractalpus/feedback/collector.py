"""Emergent feedback collector, consent-gated spec gatherer, and local draft store."""

from __future__ import annotations

import ctypes
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import fractalpus
from fractalpus.feedback.redactor import redact_text, verify_redacted
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SystemSpecsLevel = Literal["none", "os_only", "full_specs"]

_VALID_SPEC_LEVELS = frozenset({"none", "os_only", "full_specs"})
_FORBIDDEN_FILENAMES = frozenset({".env", "id_rsa", "id_ed25519", "credentials.json"})
_FORBIDDEN_EXTENSIONS = frozenset({".pem", ".key", ".p12", ".pfx", ".secret"})


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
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


def _detect_native_binary_status(repo_root: Path) -> str:
    candidates = (
        repo_root / "native" / "target" / "release",
        repo_root / "fractalpus" / "_native",
    )
    for directory in candidates:
        if directory.is_dir():
            for ext in ("*.exe", "*.dll", "*.so", "*.dylib", "*.pyd"):
                if any(directory.glob(ext)):
                    return "available"
    return "python-fallback"


def _count_files(directory: Path, pattern: str = "*") -> int:
    if not directory.is_dir():
        return 0
    try:
        return sum(1 for p in directory.glob(pattern) if p.is_file() and not _is_forbidden_path(p))
    except OSError:
        return 0


def collect_runtime_metadata(repo_root: Path) -> dict[str, Any]:
    """Collect non-PII Fractalpus runtime metadata with zero local paths."""
    root = Path(repo_root)
    ops_cfg = _read_json_safe(root / ".ops" / "fractalpus.json") or {}
    base_cfg = _read_json_safe(root / "fractalpus.config.json") or {}

    active_gear = str(
        ops_cfg.get("active_gear")
        or ops_cfg.get("gear")
        or base_cfg.get("active_gear")
        or base_cfg.get("gear")
        or "unknown"
    )
    autonomy_profile = str(
        ops_cfg.get("autonomy_profile")
        or base_cfg.get("autonomy_profile")
        or "default"
    )

    smartscripts_count = _count_files(root / ".ops" / "smartscripts", "*.py") + _count_files(
        root / ".ops" / "smartscripts", "*.sh"
    )
    skills_dir = root / "skills"
    skills_count = (
        sum(1 for p in skills_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
        if skills_dir.is_dir()
        else 0
    )

    return {
        "fractalpus_version": str(getattr(fractalpus, "__version__", "unknown")),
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
    kwargs = windows_silent_subprocess_kwargs()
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
                timeout=5,
                **kwargs,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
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
                return proc.stdout.strip().splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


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


def collect_ops_signals(repo_root: Path, *, depth: str = "standard") -> dict[str, Any]:
    """Safely inspect ``.ops/`` for non-secret friction and scar signals."""
    ops_dir = Path(repo_root) / ".ops"
    result: dict[str, Any] = {
        "depth": str(depth),
        "scar_count": 0,
        "scar_summaries": [],
        "friction_events_count": 0,
        "smartscripts_count": 0,
        "shift_handoffs_count": 0,
    }
    if not ops_dir.is_dir():
        return result

    scars_dir = ops_dir / "scars"
    if scars_dir.is_dir():
        scar_files = sorted(
            p for p in scars_dir.iterdir() if p.is_file() and not _is_forbidden_path(p)
        )
        result["scar_count"] = len(scar_files)
        summaries: list[str] = []
        for p in scar_files[:10]:
            try:
                first_line = p.read_text(encoding="utf-8", errors="ignore").splitlines()
                summary = first_line[0].strip().lstrip("# ") if first_line else p.stem
                if summary:
                    summaries.append(summary[:120])
            except OSError:
                summaries.append(p.stem)
        result["scar_summaries"] = summaries

    friction_file = ops_dir / "friction_events.jsonl"
    if friction_file.is_file() and not _is_forbidden_path(friction_file):
        try:
            with friction_file.open(encoding="utf-8", errors="ignore") as fh:
                result["friction_events_count"] = sum(1 for line in fh if line.strip())
        except OSError:
            pass

    result["smartscripts_count"] = _count_files(ops_dir / "smartscripts", "*.py") + _count_files(
        ops_dir / "smartscripts", "*.sh"
    )
    result["shift_handoffs_count"] = _count_files(ops_dir / "handoffs", "*.md") + _count_files(
        ops_dir / "handoffs", "*.json"
    )
    return result


def build_feedback_draft(
    repo_root: Path,
    *,
    answers: dict[str, Any],
    focus_notes: dict[str, str] | None = None,
    system_specs_level: str = "none",
    redaction_tier: str = "standard",
    custom_terms: list[str] | None = None,
    repo_identifiers: list[str] | None = None,
) -> dict[str, Any]:
    """Build a redacted Markdown feedback draft with audit and verification receipts."""
    root = Path(repo_root)
    runtime_meta = collect_runtime_metadata(root)
    system_specs = collect_system_specs(system_specs_level)
    ops_signals = collect_ops_signals(root)

    lines: list[str] = [
        "# Fractalpus Feedback Draft",
        "",
        "## Runtime Metadata",
    ]
    for key, value in runtime_meta.items():
        lines.append(f"- **{key}**: {value}")

    lines.extend(["", "## System Specs"])
    if system_specs.get("included"):
        for key, value in system_specs.items():
            if key in {"included"}:
                continue
            lines.append(f"- **{key}**: {value}")
    else:
        lines.append("- Not included (`consent_level=none`).")

    lines.extend(["", "## Feedback & Friction"])
    for key, value in answers.items():
        lines.append(f"### {key}")
        lines.append(str(value).strip() if value is not None else "")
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
    lines.append(f"- **smartscripts_count**: {ops_signals['smartscripts_count']}")
    lines.append(f"- **shift_handoffs_count**: {ops_signals['shift_handoffs_count']}")
    if ops_signals["scar_summaries"]:
        lines.append("- **scar_summaries**:")
        for summary in ops_signals["scar_summaries"]:
            lines.append(f"  - {summary}")

    raw_markdown = "\n".join(lines).strip() + "\n"
    redacted = redact_text(
        raw_markdown,
        tier=redaction_tier,
        custom_terms=custom_terms,
        repo_identifiers=repo_identifiers,
    )
    verification = verify_redacted(
        redacted.redacted_text,
        custom_terms=custom_terms,
        repo_identifiers=repo_identifiers,
    )

    raw_metadata: dict[str, Any] = {
        "runtime_metadata": runtime_meta,
        "system_specs": system_specs,
        "ops_signals": ops_signals,
        "redaction_tier": redaction_tier,
    }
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


__all__ = [
    "SystemSpecsLevel",
    "build_feedback_draft",
    "collect_ops_signals",
    "collect_runtime_metadata",
    "collect_system_specs",
    "list_feedback_drafts",
    "load_feedback_draft",
    "save_feedback_draft",
]
