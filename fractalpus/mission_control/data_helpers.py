"""Shared constants, safe readers, and path/URL helpers for Mission Control data."""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCHEMA_VERSION = "cockpit.snapshot.v1"
PLAIN_SUMMARY_SCHEMA_VERSION = "mission_control.summary.v2"
LIVE_FEED_SCHEMA_VERSION = "mission_control.live_feed.v1"
_MAX_READ_BYTES = 1024 * 1024  # 1 MiB safety bound per state file
_MAX_TAIL_READ_BYTES = 256 * 1024  # 256 KiB fast tail bound for large JSONL ledgers
_DEFAULT_SUBPROCESS_TIMEOUT_S = 12.0


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    """Return a non-negative integer, or ``default`` for bool/non-finite/malformed values."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return default
        return int(value)
    return default


def _safe_finite_float(value: Any) -> float | None:
    """Return a finite float, or ``None`` for bool/NaN/Inf/malformed values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) else None


def _resolve_gh_timeout_s(timeout_s: float | None = None) -> float:
    """Resolve ``gh`` subprocess timeout from parameter, env var, or default."""
    if timeout_s is not None:
        parsed_param = _safe_finite_float(timeout_s)
        if parsed_param is not None and parsed_param > 0:
            return parsed_param
    raw = os.environ.get("FRACTALPUS_MC_GH_TIMEOUT_S", "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = 0.0
        if math.isfinite(parsed) and parsed > 0:
            return parsed
    return _DEFAULT_SUBPROCESS_TIMEOUT_S


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_repo_root(repo_root: Path | str | None = None) -> Path:
    return Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()


def _resolve_ops_dir(repo_root: Path, *, filename: str | None = None) -> Path:
    """Resolve worktree-inherited ``.ops/`` directory when config_loader is available."""
    try:
        from fractalpus.config_loader import resolve_ops_root

        resolved = resolve_ops_root(repo_root, filename=filename)
        if resolved is not None:
            return Path(resolved)
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return repo_root / ".ops"
    return repo_root / ".ops"


def _read_json_safe(path: Path) -> Any | None:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_READ_BYTES:
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _read_jsonl_safe(path: Path, *, max_lines: int = 500) -> list[dict[str, Any]]:
    """Read JSONL rows safely (read-only, bounded size, skips malformed lines)."""
    rows: list[dict[str, Any]] = []
    try:
        if not path.is_file() or path.stat().st_size > _MAX_READ_BYTES * 2:
            return rows
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return rows
    for raw_line in lines[-max_lines:]:
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _prefer_local_ops_dir(repo_root: Path) -> Path:
    """Prefer ``repo_root / '.ops'`` when present; only inherit via config_loader for git repos."""
    local_ops = repo_root / ".ops"
    if local_ops.is_dir():
        return local_ops
    if (repo_root / ".git").exists():
        return _resolve_ops_dir(repo_root)
    return local_ops


def _validate_loopback_watch_url(raw_url: Any) -> tuple[str, bool]:
    """Validate a Ghost Hands watch URL as strictly loopback HTTP.

    Returns ``(url, True)`` only when scheme is ``http`` and hostname is in
    ``{"127.0.0.1", "localhost", "::1"}``. Any non-loopback or malformed URL
    is stripped to ``("", False)``.
    """
    text = str(raw_url or "").strip()
    if not text:
        return "", False
    try:
        parsed = urlparse(text)
    except ValueError:
        return "", False
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme != "http" or host not in {"127.0.0.1", "localhost", "::1"}:
        return "", False
    return text, True


def _normalize_level(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    if text in {"L0", "L1", "L2", "L3"}:
        return text
    if text.startswith("L") and len(text) >= 2 and text[1] in "0123":
        return text[:2]
    return "L3"


def _resolve_runtime_paths(repo_root: Path, ops_dir: Path) -> tuple[list[Path], list[Path]]:
    """Return deduplicated ``(shifts_dirs, bus_directory_paths)`` for a repo.

    Avoids leaking global user config paths into isolated ``tmp_path`` repos that
    have no local ``.ops/`` config and no explicit runtime env vars set.
    """
    raw_shifts_candidates: list[Path] = []
    raw_bus_dir_files: list[Path] = []

    env_shifts = os.environ.get("FRACTALPUS_SHIFTS_DIR", "").strip()
    env_runtime = os.environ.get("FRACTALPUS_OPS_RUNTIME_DIR", "").strip()
    if env_shifts:
        raw_shifts_candidates.append(Path(env_shifts))
    if env_runtime:
        rt = Path(env_runtime)
        raw_shifts_candidates.append(rt / "shifts")
        raw_bus_dir_files.append(rt / "bus_directory.json")

    local_cfg_exists = (
        (repo_root / ".ops" / "fractalpus.json").is_file()
        or (repo_root / ".ops" / "fractalpus.local.json").is_file()
        or (repo_root / ".ops" / "ORG_CONFIG.json").is_file()
        or (ops_dir / "fractalpus.json").is_file()
        or (ops_dir / "fractalpus.local.json").is_file()
        or (ops_dir / "ORG_CONFIG.json").is_file()
    )
    if local_cfg_exists:
        try:
            from fractalpus.config_loader import resolve_paths

            paths_cfg = resolve_paths(repo_root)
            cfg_shifts = str(paths_cfg.get("shifts_dir") or "").strip()
            cfg_runtime = str(paths_cfg.get("ops_runtime_dir") or "").strip()
            if cfg_shifts:
                raw_shifts_candidates.append(Path(cfg_shifts))
            if cfg_runtime:
                rt = Path(cfg_runtime)
                raw_shifts_candidates.append(rt / "shifts")
                raw_bus_dir_files.append(rt / "bus_directory.json")
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            pass

    raw_shifts_candidates.append(ops_dir / "shifts")
    raw_shifts_candidates.append(repo_root / ".ops" / "shifts")
    raw_bus_dir_files.append(ops_dir / "bus_directory.json")
    raw_bus_dir_files.append(repo_root / ".ops" / "bus_directory.json")

    shifts_dirs: list[Path] = []
    seen_shifts: set[str] = set()
    for cand in raw_shifts_candidates:
        try:
            key = str(cand.resolve()).lower()
        except OSError:
            key = str(cand).lower()
        if key in seen_shifts:
            continue
        seen_shifts.add(key)
        if cand.is_dir():
            shifts_dirs.append(cand)
            raw_bus_dir_files.append(cand.parent / "bus_directory.json")

    bus_dir_files: list[Path] = []
    seen_bus: set[str] = set()
    for cand in raw_bus_dir_files:
        try:
            key = str(cand.resolve()).lower()
        except OSError:
            key = str(cand).lower()
        if key in seen_bus:
            continue
        seen_bus.add(key)
        if cand.is_file():
            bus_dir_files.append(cand)

    return shifts_dirs, bus_dir_files


def _read_jsonl_tail_safe(path: Path, *, max_bytes: int = _MAX_TAIL_READ_BYTES) -> tuple[list[dict[str, Any]], bool]:
    """Read tail JSONL rows in O(max_bytes) without scanning multi-MB logs.

    Returns ``(rows, truncated)`` where ``truncated`` is True if the file was
    larger than ``max_bytes`` and only the recent tail window was scanned.
    """
    rows: list[dict[str, Any]] = []
    truncated = False
    try:
        if not path.is_file():
            return rows, False
        size = path.stat().st_size
        if size == 0:
            return rows, False
        with path.open("rb") as fh:
            if size > max_bytes:
                truncated = True
                fh.seek(size - max_bytes)
                raw = fh.read()
                # Discard partial first line after seeking mid-file
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return rows, False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows, truncated


def _read_installed_version() -> str:
    """Return the installed package version string without exposing paths."""
    try:
        from fractalpus import __version__

        return str(__version__ or "").strip()
    except (ImportError, AttributeError):
        return ""
