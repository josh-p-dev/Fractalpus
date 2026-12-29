"""Plugin detection, staging cleanup, and init support helpers for CLI cells."""

from __future__ import annotations

import datetime as _dt
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._install_helpers import (
    _detect_install_mode,
    _is_junction,
)
from fractalpus.commands.cli_cells._shared import (
    _atomic_write_json,
    _cli_attr,
    _read_json,
    _read_plugin_meta,
    get_plugin_version,
)
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs
from fractalpus.plugin_recovery import is_shadow_plugin_entry


def _cleanup_stale_staging_dirs(
    parent_dir: Path,
    target_name: str = "fractalpus",
    stale_after_s: float = 300.0,
) -> None:
    """Best-effort removal of stale installer staging directories in *parent_dir*."""
    if not parent_dir.is_dir():
        return
    if not target_name.strip():
        return
    prefix = f".{target_name.lower()}.staging-"
    try:
        entries = list(parent_dir.iterdir())
    except OSError:
        return
    now = time.time()
    for entry in entries:
        if not entry.name.lower().startswith(prefix):
            continue
        if not entry.is_dir() or entry.is_symlink() or _is_junction(entry):
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        if stale_after_s > 0 and (now - st.st_mtime) < stale_after_s:
            continue
        try:
            shutil.rmtree(entry)
        except OSError:
            pass


_TEMP_PLUGIN_DIR_RE = re.compile(r"^\..*\.(?:staging|backup)-", re.IGNORECASE)


def _is_temp_plugin_dir(name: str) -> bool:
    """Return True for installer staging, backup and watchdog quarantine directories."""
    if not name:
        return False
    lower = name.lower()
    return (
        lower == ".fractalpus.prev_known_good"
        or lower.startswith(".fractalpus.quarantined.")
        or lower.startswith(".fractalpus.staging-")
        or lower.startswith(".fractalpus.backup-")
        or bool(_TEMP_PLUGIN_DIR_RE.match(name))
    )


def _filter_legacy_plugins(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return valid conflict entries; never drop dot-prefixed/staging shadow conflicts."""
    return [item for item in items if isinstance(item, dict)]


_PLUGIN_MANIFEST_RELPATHS: tuple[tuple[str, ...], ...] = (
    ("plugin.json",),
    (".claude-plugin", "plugin.json"),
    (".codex-plugin", "plugin.json"),
)


def _detect_corrupt_plugins(plugins_dir: Path) -> list[dict[str, Any]]:
    """Detect sibling plugins with unreadable, malformed, or non-dict plugin.json manifests."""
    found: list[dict[str, Any]] = []
    if not plugins_dir.is_dir():
        return found
    for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.lower() == "fractalpus" or _is_temp_plugin_dir(entry.name):
            continue
        if not (entry.is_dir() or entry.is_symlink() or _is_junction(entry)):
            continue
        for rel_parts in _PLUGIN_MANIFEST_RELPATHS:
            manifest_path = entry.joinpath(*rel_parts)
            if not (manifest_path.is_file() or manifest_path.is_symlink()):
                continue
            try:
                raw = manifest_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "manifest_path": str(manifest_path),
                    "plugin_name": None,
                    "version": None,
                    "install_mode": _detect_install_mode(entry),
                    "reason": f"unreadable plugin.json ({manifest_path}): {exc}",
                    "corrupt": True,
                })
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "manifest_path": str(manifest_path),
                    "plugin_name": None,
                    "version": None,
                    "install_mode": _detect_install_mode(entry),
                    "reason": f"malformed JSON in {manifest_path}: {exc}",
                    "corrupt": True,
                })
                continue
            if not isinstance(data, dict):
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "manifest_path": str(manifest_path),
                    "plugin_name": None,
                    "version": None,
                    "install_mode": _detect_install_mode(entry),
                    "reason": f"invalid plugin.json root (expected object, got {type(data).__name__}) in {manifest_path}",
                    "corrupt": True,
                })
    return found


def _detect_legacy_plugins(plugins_dir: Path) -> list[dict[str, Any]]:
    """Detect conflicting, legacy, shadow, or corrupt sibling plugins."""
    found: list[dict[str, Any]] = []
    if not plugins_dir.is_dir():
        return found
    for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.lower() == "fractalpus":
            continue
        is_shadow, shadow_reason = is_shadow_plugin_entry(entry)
        is_dir_like = entry.is_dir() or entry.is_symlink() or _is_junction(entry)
        if not is_dir_like and not is_shadow:
            continue
        meta = _cli_attr("_read_plugin_meta", _read_plugin_meta)(entry) if is_dir_like else None
        plugin_name = str(meta.get("name") or "").strip() if meta else ""
        display_name = str(meta.get("displayName") or "").strip() if meta else ""
        plugin_version = str(meta.get("version") or "").strip() if meta and meta.get("version") is not None else None
        reasons: list[str] = []
        if is_shadow and shadow_reason:
            reasons.append(shadow_reason)
        if "megaultraswarm" in entry.name.lower():
            reasons.append("legacy directory name matches 'megaultraswarm'")
        if "megaultraswarm" in plugin_name.lower():
            reasons.append("plugin.json name mentions 'megaultraswarm'")
        if "megaultraswarm" in display_name.lower():
            reasons.append("plugin.json displayName mentions 'megaultraswarm'")
        if plugin_name.lower() == "fractalpus" and not is_shadow:
            reasons.append("duplicates plugin.json name 'fractalpus'")
        if reasons:
            entry_dict: dict[str, Any] = {
                "name": entry.name,
                "path": str(entry),
                "plugin_name": plugin_name or None,
                "version": plugin_version,
                "install_mode": _detect_install_mode(entry),
                "reason": "; ".join(reasons),
            }
            if is_shadow or plugin_name.lower() == "fractalpus":
                entry_dict["shadow_conflict"] = True
            found.append(entry_dict)
    found.extend(_detect_corrupt_plugins(plugins_dir))
    return found


def _cleanup_stale_plugin_temp_dirs(plugins_dir: Path) -> list[str]:
    """Remove leftover `~-*` staging/temp directories in `plugins_dir`."""
    removed: list[str] = []
    if not plugins_dir.is_dir():
        return removed
    for entry in plugins_dir.iterdir():
        if entry.name.startswith("~-") and entry.is_dir():
            try:
                _win_retry_os_op(shutil.rmtree, entry)
                removed.append(str(entry))
            except OSError:
                pass
    return removed


def _win_retry_os_op(fn: Any, *args: Any, retries: int = 5, delay: float = 0.05, **kwargs: Any) -> Any:
    """Retry transient Windows file-lock/PermissionError operations."""
    last_exc: BaseException | None = None
    for attempt in range(max(1, retries)):
        try:
            return fn(*args, **kwargs)
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 >= retries:
                raise
            time.sleep(delay * (attempt + 1))
    if last_exc is not None:
        raise last_exc


def _read_repo_schema_version(repo_dir: Path) -> str:
    """Read schema_version from .ops/fractalpus.json (default '1.0')."""
    cfg_path = repo_dir / ".ops" / "fractalpus.json"
    if cfg_path.is_file():
        try:
            data = _read_json(cfg_path)
            sv = str(data.get("schema_version") or "").strip()
            if sv:
                return sv
        except Exception:
            pass
    return "1.0"


def _sync_repo_lockfile(
    repo_dir: Path,
    plugin_root: Path,
    *,
    extra_fields: dict[str, Any] | None = None,
) -> tuple[Path, bool]:
    """Atomically write/update .ops/fractalpus.lock.json when semantic fields change."""
    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
    existing: dict[str, Any] = {}
    existing_valid = False
    if lock_path.is_file():
        try:
            loaded = _read_json(lock_path)
            if isinstance(loaded, dict):
                existing = loaded
                existing_valid = True
        except Exception:
            existing = {}
            existing_valid = False
    payload = dict(existing)
    if extra_fields:
        for key, value in extra_fields.items():
            if key != "updated_utc":
                payload[key] = value
    payload["schema_version"] = _cli_attr("_read_repo_schema_version", _read_repo_schema_version)(repo_dir)
    payload["installed_version"] = _cli_attr("get_plugin_version", get_plugin_version)(plugin_root)
    if existing_valid:
        semantic_existing = {k: v for k, v in existing.items() if k != "updated_utc"}
        semantic_next = {k: v for k, v in payload.items() if k != "updated_utc"}
        if semantic_existing == semantic_next:
            return lock_path, False
    if extra_fields and "updated_utc" in extra_fields:
        payload["updated_utc"] = extra_fields["updated_utc"]
    else:
        payload["updated_utc"] = (
            _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
    _atomic_write_json(lock_path, payload)
    return lock_path, True


def _check_unborn_head(repo_dir: Path) -> tuple[bool, str]:
    """Return (is_unborn, detail) for a git repository."""
    try:
        wt = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **headless_subprocess_kwargs(),
        )
        if wt.returncode != 0 or wt.stdout.strip().lower() != "true":
            return False, "not a git work tree"
        head = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **headless_subprocess_kwargs(),
        )
        if head.returncode != 0:
            return True, "unborn HEAD (0 commits)"
        return False, "HEAD commit present"
    except Exception as exc:
        return False, f"git check failed: {exc}"


def _run_init_contention_scan(
    repo_dir: Path,
    *,
    timeout_s: float = 4.5,
    top_n: int = 5,
) -> str | None:
    """Run a fail-open, bounded-time read-only Amdahl contention scan and format its summary.

    Uses a daemon thread so a slow scan can never block interpreter exit (e.g. pytest-xdist).
    """
    import threading

    try:
        from fractalpus.polyglot_onboard import (
            _format_contention_radar,
            _run_contention_radar,
        )
    except Exception:
        return None

    result_box: list[str | None] = [None]

    def _worker() -> None:
        try:
            radar = _run_contention_radar(repo_dir, top_n=top_n)
            formatted = _format_contention_radar(radar)
            if isinstance(formatted, str) and formatted.strip():
                result_box[0] = formatted.strip()
        except Exception:
            result_box[0] = None

    worker = threading.Thread(
        target=_worker,
        name="fractalpus-init-amdahl-scan",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=timeout_s)
    if worker.is_alive():
        return None
    return result_box[0]


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "_cleanup_stale_staging_dirs",
    "_is_temp_plugin_dir",
    "_filter_legacy_plugins",
    "_detect_corrupt_plugins",
    "_detect_legacy_plugins",
    "_cleanup_stale_plugin_temp_dirs",
    "_win_retry_os_op",
    "_read_repo_schema_version",
    "_sync_repo_lockfile",
    "_check_unborn_head",
    "_run_init_contention_scan",
    "evict_shadow_plugin_dirs",
)
