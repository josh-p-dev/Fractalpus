"""Shared imports, constants, facade lookup, and low-level I/O helpers for heartbeat cells."""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import psutil  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - optional dependency
    psutil = None

from fractalpus.bus.reap_orphans import (
    _worktree_has_recent_unpushed_work,
    card_issue,
    card_worktree,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

from . import get_facade_module


def _f(name: str, default: Any) -> Any:
    """Resolve ``name`` from the active facade module so monkeypatches take effect."""
    mod = get_facade_module()
    if mod is not None and name in vars(mod):
        return vars(mod)[name]
    return default


ACTIVE_SUBPROCESS_NAMES: frozenset[str] = frozenset(
    {
        "pytest",
        "cargo",
        "gh",
        "git",
        "python",
        "python3",
        "node",
        "npm",
        "ruff",
        "blood",
        "codex",
        "rustc",
        "cl",
        "link",
        "pwsh",
        "powershell",
        "cmd",
    }
)
INACTIVE_CARD_STATUSES: frozenset[str] = frozenset(
    {"done", "retired", "archived", "completed", "closed"}
)
RED_ROTATION_ALERT_COOLDOWN_SEC: float = 900.0
_SAFE_CID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_CONFIRMED_NON_RUNNING_STATES: frozenset[str] = frozenset({"IDLE", "ERROR", "ARCHIVED"})
_DONE_TS_FIELDS: tuple[str, ...] = (
    "completed_epoch",
    "done_epoch",
    "retired_epoch",
    "completed_at",
    "done_at",
    "retired_at",
    "completed_utc",
    "done_utc",
    "retired_utc",
)
IDLE_STATE_VALUES: frozenset[str] = frozenset({"IDLE", "RUN_STATE_IDLE"})
CANCELLATION_MARKERS: tuple[tuple[str, str], ...] = (
    ("PLANNER_RESPONSE: CANCELED", "planner_response_canceled"),
    ("Step was canceled", "step_was_canceled"),
)


def _safe_inbox_cid(cid: str) -> str:
    safe_re = _f("_SAFE_CID_RE", _SAFE_CID_RE)
    cleaned = safe_re.sub("_", str(cid or ""))
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = cleaned.strip("._-")
    return cleaned[:128] or "unknown"


def _reset_stall(lane_state: dict[str, Any]) -> None:
    """A replacement authorizes retirement only for one continuous stall."""
    for key in ("nudged_at", "rescue_dispatched_at", "rescued_at", "retired_at"):
        lane_state.pop(key, None)


def _now_ts() -> float:
    return _f("time", time).time()


def _utc_iso(ts: float | None = None) -> str:
    t = _f("time", time)
    now_fn = _f("_now_ts", _now_ts)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ", t.gmtime(ts if ts is not None else now_fn()))


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


DEFAULT_JSONL_MAX_BYTES: int = 5 * 1024 * 1024
DEFAULT_JSONL_BACKUP_COUNT: int = 3


def _rotate_jsonl_if_needed(
    path: Path,
    *,
    max_bytes: int | None = None,
    backup_count: int = DEFAULT_JSONL_BACKUP_COUNT,
) -> bool:
    """Rotate ``path`` when its size reaches ``max_bytes`` (default 5 MiB)."""
    if max_bytes is None:
        raw_env = str(os.environ.get("FRACTALPUS_HEARTBEAT_EVENTS_MAX_BYTES", "") or "").strip()
        try:
            max_bytes = int(raw_env) if raw_env else DEFAULT_JSONL_MAX_BYTES
        except ValueError:
            max_bytes = DEFAULT_JSONL_MAX_BYTES
    if max_bytes <= 0 or not path.is_file():
        return False
    try:
        if path.stat().st_size < max_bytes:
            return False
    except OSError:
        return False

    keep = max(1, int(backup_count))
    for idx in range(keep, 0, -1):
        src = path if idx == 1 else path.with_name(f"{path.name}.{idx - 1}")
        dst = path.with_name(f"{path.name}.{idx}")
        if src.is_file():
            try:
                os.replace(src, dst)
            except OSError:
                return False
    return True


def _append_jsonl(
    path: Path,
    event: dict[str, Any],
    *,
    max_bytes: int | None = None,
    backup_count: int = DEFAULT_JSONL_BACKUP_COUNT,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_jsonl_if_needed(path, max_bytes=max_bytes, backup_count=backup_count)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")
