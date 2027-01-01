"""Live ``degraded_organs.jsonl`` auto-resolver and upgrade-window sentinel.

Pure Python 3.10+ stdlib (plus ``fractalpus.fs_atomic``).
Cures Discussion #9117 stale degraded-organ buildup by:
1. Suppressing transient mid-upgrade ``ModuleNotFoundError`` writes when an
   upgrade-window sentinel is active (``fractalpus._paths``, ``calibration``,
   ``bus_parallel``).
2. Verifying recorded import-failure entries via live ``importlib.import_module``
   re-imports and atomically moving healed entries into
   ``degraded_organs.resolved.jsonl`` while leaving genuinely broken entries
   active in ``degraded_organs.jsonl``.
"""

from __future__ import annotations

import importlib
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_text

UPGRADE_SENTINEL_FILENAME = ".upgrade_in_progress"
_ALT_UPGRADE_SENTINEL_FILENAMES: tuple[str, ...] = (
    UPGRADE_SENTINEL_FILENAME,
    "upgrade.in_progress",
)
UPGRADE_WINDOW_ENV_VAR = "FRACTALPUS_UPGRADE_IN_PROGRESS"

TRANSIENT_UPGRADE_MODULES: frozenset[str] = frozenset(
    {
        "fractalpus._paths",
        "_paths",
        "calibration",
        "fractalpus.calibration",
        "bus_parallel",
        "fractalpus.bus_parallel",
    }
)

_NO_MODULE_NAMED_RE = re.compile(r"No module named ['\"]([^'\"]+)['\"]")
_IMPORT_ERROR_TYPES: frozenset[str] = frozenset({"ModuleNotFoundError", "ImportError"})


@dataclass(frozen=True)
class AutoResolveResult:
    """Summary receipt of a live ``degraded_organs.jsonl`` auto-resolve pass."""

    resolved_count: int
    active_count: int
    suppressed_count: int
    resolved_organs: tuple[str, ...]
    active_organs: tuple[str, ...]
    resolved_path: str
    active_path: str


def _utc_now_iso(now_utc: datetime | None = None) -> str:
    dt = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def is_upgrade_window_active(
    ops_dir: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if an upgrade-window sentinel file or env flag is active."""
    effective_env = os.environ if env is None else env
    raw_flag = str(effective_env.get(UPGRADE_WINDOW_ENV_VAR, "") or "").strip().lower()
    if raw_flag in {"1", "true", "yes", "on"}:
        return True
    if ops_dir is not None:
        base = Path(ops_dir)
        for name in _ALT_UPGRADE_SENTINEL_FILENAMES:
            try:
                if (base / name).is_file():
                    return True
            except OSError:
                continue
    return False


@contextmanager
def upgrade_window_sentinel(
    ops_dir: Path | str,
    *,
    reason: str = "upgrade_in_progress",
) -> Iterator[Path]:
    """Create an atomic upgrade-window sentinel file for the duration of an upgrade."""
    base = Path(ops_dir)
    base.mkdir(parents=True, exist_ok=True)
    sentinel = base / UPGRADE_SENTINEL_FILENAME
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "reason": str(reason or "upgrade_in_progress"),
            "started_utc": _utc_now_iso(),
        },
        sort_keys=True,
    )
    atomic_write_text(sentinel, payload + "\n")
    try:
        yield sentinel
    finally:
        try:
            sentinel.unlink(missing_ok=True)
        except OSError:
            pass


def _extract_module_from_error(error_message: str) -> str | None:
    match = _NO_MODULE_NAMED_RE.search(error_message or "")
    if match:
        mod = match.group(1).strip()
        if mod:
            return mod
    return None


def _is_transient_upgrade_module(candidate: str) -> bool:
    norm = str(candidate or "").strip()
    if not norm:
        return False
    if norm in TRANSIENT_UPGRADE_MODULES:
        return True
    for known in TRANSIENT_UPGRADE_MODULES:
        if norm.startswith(f"{known}.") or norm.endswith(f".{known}"):
            return True
    return False


def should_suppress_transient_degraded_write(
    organ_name: str,
    error_type: str = "",
    error_message: str = "",
    *,
    ops_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when a mid-upgrade transient ModuleNotFoundError should be suppressed."""
    if not is_upgrade_window_active(ops_dir, env=env):
        return False
    err_type = str(error_type or "").strip()
    err_msg = str(error_message or "").strip()
    is_import_err = (
        err_type in _IMPORT_ERROR_TYPES
        or "ModuleNotFoundError" in err_msg
        or "No module named" in err_msg
    )
    if not is_import_err:
        return False
    extracted = _extract_module_from_error(err_msg)
    return _is_transient_upgrade_module(organ_name) or (
        extracted is not None and _is_transient_upgrade_module(extracted)
    )


def resolve_module_name_for_entry(row: Mapping[str, Any]) -> str | None:
    """Infer the Python module path to re-import for a degraded-organ JSONL row."""
    explicit = str(row.get("module") or "").strip()
    if explicit:
        return explicit
    err_msg = str(row.get("error") or row.get("reason") or row.get("detail") or "").strip()
    extracted = _extract_module_from_error(err_msg)
    if extracted:
        return extracted
    organ = str(row.get("organ") or row.get("organ_name") or "").strip()
    if organ and "." in organ and all(part.isidentifier() for part in organ.split(".")):
        return organ
    return None


def _is_import_failure_row(row: Mapping[str, Any]) -> bool:
    err_type = str(row.get("error_type") or "").strip()
    err_msg = str(row.get("error") or row.get("reason") or row.get("detail") or "").strip()
    return (
        err_type in _IMPORT_ERROR_TYPES
        or "ModuleNotFoundError" in err_msg
        or "ImportError" in err_msg
        or "No module named" in err_msg
    )


def verify_organ_importable(
    module_name: str,
    *,
    importer: Callable[[str], Any] | None = None,
) -> tuple[bool, str | None]:
    """Attempt a live ``importlib.import_module`` check for ``module_name``."""
    target = str(module_name or "").strip()
    if not target:
        return False, "empty module name"
    import_fn = importlib.import_module if importer is None else importer
    try:
        import_fn(target)
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def _read_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return rows
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, dict):
            rows.append(parsed)
    return rows


def _serialize_jsonl(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    return "\n".join(json.dumps(row, sort_keys=True) for row in rows) + "\n"


def auto_resolve_degraded_organs(
    ops_dir: Path | str,
    *,
    now_utc: datetime | None = None,
    importer: Callable[[str], Any] | None = None,
    env: Mapping[str, str] | None = None,
    dry_run: bool = False,
) -> AutoResolveResult:
    """Re-verify import-failure rows in ``degraded_organs.jsonl`` and archive healed ones.

    Healed entries are atomically moved into ``degraded_organs.resolved.jsonl`` via
    ``fractalpus.fs_atomic.atomic_write_text``; genuinely broken entries remain active.
    """
    base = Path(ops_dir)
    active_path = base / "degraded_organs.jsonl"
    resolved_path = base / "degraded_organs.resolved.jsonl"

    rows = _read_jsonl_rows(active_path)
    if not rows:
        return AutoResolveResult(
            resolved_count=0,
            active_count=0,
            suppressed_count=0,
            resolved_organs=(),
            active_organs=(),
            resolved_path=str(resolved_path),
            active_path=str(active_path),
        )

    now_iso = _utc_now_iso(now_utc)
    remaining: list[dict[str, Any]] = []
    newly_resolved: list[dict[str, Any]] = []
    suppressed_count = 0
    resolved_organs: list[str] = []
    active_organs: list[str] = []

    for row in rows:
        organ_name = str(
            row.get("organ") or row.get("organ_name") or row.get("module") or ""
        ).strip()
        err_type = str(row.get("error_type") or "").strip()
        err_msg = str(row.get("error") or row.get("reason") or row.get("detail") or "").strip()

        if should_suppress_transient_degraded_write(
            organ_name,
            err_type,
            err_msg,
            ops_dir=base,
            env=env,
        ):
            suppressed_count += 1
            continue

        if _is_import_failure_row(row):
            mod_name = resolve_module_name_for_entry(row)
            if mod_name:
                ok, _err = verify_organ_importable(mod_name, importer=importer)
                if ok:
                    healed = dict(row)
                    healed["resolved"] = True
                    healed["resolved_utc"] = now_iso
                    healed["resolution_reason"] = "live_reimport_verified"
                    healed["verified_module"] = mod_name
                    newly_resolved.append(healed)
                    resolved_organs.append(organ_name or mod_name)
                    continue

        remaining.append(row)
        if organ_name:
            active_organs.append(organ_name)

    changed = bool(newly_resolved or suppressed_count)
    if changed and not dry_run:
        if newly_resolved:
            existing_resolved = _read_jsonl_rows(resolved_path)
            existing_resolved.extend(newly_resolved)
            atomic_write_text(resolved_path, _serialize_jsonl(existing_resolved))
        atomic_write_text(active_path, _serialize_jsonl(remaining))

    return AutoResolveResult(
        resolved_count=len(newly_resolved),
        active_count=len(remaining),
        suppressed_count=suppressed_count,
        resolved_organs=tuple(resolved_organs),
        active_organs=tuple(active_organs),
        resolved_path=str(resolved_path),
        active_path=str(active_path),
    )


__all__ = [
    "TRANSIENT_UPGRADE_MODULES",
    "UPGRADE_SENTINEL_FILENAME",
    "UPGRADE_WINDOW_ENV_VAR",
    "AutoResolveResult",
    "auto_resolve_degraded_organs",
    "is_upgrade_window_active",
    "resolve_module_name_for_entry",
    "should_suppress_transient_degraded_write",
    "upgrade_window_sentinel",
    "verify_organ_importable",
]
