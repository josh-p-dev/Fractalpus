"""Lightweight pure-stdlib fast boot stall watchdog (<1s).

Scans launched agent cards (a directory of top-level ``*.json`` files, a single
JSON file, or an iterable of card dicts / paths) and emits ``nudge`` or
``restart`` directives for non-terminal conversations that show zero worktree
or file activity past the configured stall threshold.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_TERMINAL_STATUSES = frozenset(
    {
        "completed",
        "done",
        "failed",
        "archived",
        "retired",
        "cancelled",
        "canceled",
    }
)

_LAUNCH_KEYS = (
    "launched_at",
    "created_at",
    "started_at",
    "launched_utc",
    "started_utc",
    "created_utc",
)

_ACTIVITY_COUNT_KEYS = (
    "file_activity_count",
    "worktree_activity_count",
    "edits_count",
    "files_touched",
)

_LAST_ACTIVITY_KEYS = (
    "last_activity_at",
    "last_activity_utc",
)


@dataclass(frozen=True)
class BootStallDirective:
    """Action directive emitted for a stalled boot conversation."""

    conversation_id: str
    action: str
    idle_sec: float
    reason: str
    card_path: str | None = None
    worktree: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "action": self.action,
            "idle_sec": self.idle_sec,
            "reason": self.reason,
            "card_path": self.card_path,
            "worktree": self.worktree,
        }


@dataclass(frozen=True)
class BootWatchdogReport:
    """Summary report produced by :func:`scan_boot_stalls`."""

    directives: tuple[BootStallDirective, ...]
    stalled_count: int
    active_count: int
    scanned_count: int
    elapsed_ms: float
    stall_threshold_sec: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "directives": [d.to_dict() for d in self.directives],
            "stalled_count": self.stalled_count,
            "active_count": self.active_count,
            "scanned_count": self.scanned_count,
            "elapsed_ms": self.elapsed_ms,
            "stall_threshold_sec": self.stall_threshold_sec,
        }


def _require_non_negative_finite(value: Any, name: str) -> float:
    """Validate that *value* is a finite non-negative int/float (never bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite non-negative number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return fval


def _parse_timestamp(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts if math.isfinite(ts) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            ts = float(text)
            return ts if math.isfinite(ts) else None
        except ValueError:
            pass
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
        return ts if math.isfinite(ts) else None
    return None


def _extract_launch_ts(card: Mapping[str, Any]) -> float | None:
    for key in _LAUNCH_KEYS:
        if key in card:
            ts = _parse_timestamp(card.get(key))
            if ts is not None:
                return ts
    return None


def _has_explicit_activity(
    card: Mapping[str, Any],
    now_ts: float,
    stall_threshold_sec: float,
) -> bool:
    for key in _ACTIVITY_COUNT_KEYS:
        val = card.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)) and math.isfinite(val) and val > 0:
            return True
        if isinstance(val, (list, tuple, set, dict)) and len(val) > 0:
            return True

    for key in _LAST_ACTIVITY_KEYS:
        ts = _parse_timestamp(card.get(key))
        if ts is not None and (now_ts - ts) < stall_threshold_sec:
            return True

    return False


def _has_shallow_worktree_activity(
    worktree: str,
    launch_ts: float,
    now_ts: float,
    stall_threshold_sec: float,
) -> bool:
    if not (
        math.isfinite(launch_ts)
        and math.isfinite(now_ts)
        and math.isfinite(stall_threshold_sec)
    ):
        return False
    try:
        if not os.path.isdir(worktree):
            return False
        with os.scandir(worktree) as entries:
            for entry in entries:
                try:
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if mtime > launch_ts and (now_ts - mtime) < stall_threshold_sec:
                    return True
    except OSError:
        return False
    return False


def _extract_conversation_id(card: Mapping[str, Any], card_path: str | None) -> str:
    for key in ("conversation_id", "cid", "id"):
        val = card.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return str(val)
    if card_path:
        return Path(card_path).stem
    return "unknown"


def _iter_cards(
    source: Path | str | Iterable[Mapping[str, Any] | Path | str],
) -> Iterable[tuple[Mapping[str, Any], str | None]]:
    if isinstance(source, (str, Path)):
        path = Path(source)
        if path.is_dir():
            try:
                with os.scandir(path) as entries:
                    json_paths = sorted(
                        e.path
                        for e in entries
                        if e.is_file(follow_symlinks=False) and e.name.endswith(".json")
                    )
            except OSError:
                return
            for item_path in json_paths:
                card = _load_json_card(item_path)
                if card is not None:
                    yield card, item_path
        elif path.is_file():
            card = _load_json_card(str(path))
            if card is not None:
                yield card, str(path)
        return

    for item in source:
        if isinstance(item, Mapping):
            yield item, None
        elif isinstance(item, (str, Path)):
            item_str = str(item)
            card = _load_json_card(item_str)
            if card is not None:
                yield card, item_str


def _load_json_card(path: str) -> Mapping[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if isinstance(data, Mapping):
        return data
    return None


def scan_boot_stalls(
    source: Path | str | Iterable[Mapping[str, Any] | Path | str],
    *,
    stall_threshold_sec: float = 180.0,
    restart_threshold_sec: float | None = None,
    now: float | None = None,
) -> BootWatchdogReport:
    """Scan boot cards for stalled conversations with zero activity.

    Args:
        source: Directory of top-level ``*.json`` card files, a single JSON file,
            or an iterable of card dicts / JSON file paths.
        stall_threshold_sec: Idle seconds before emitting a ``nudge`` directive.
        restart_threshold_sec: Idle seconds before escalating to ``restart``.
            Defaults to ``stall_threshold_sec * 2.0``.
        now: Optional epoch timestamp override for deterministic evaluation.

    Returns:
        A :class:`BootWatchdogReport` containing directives and scan metrics.
    """
    t0 = time.perf_counter()
    stall_threshold = _require_non_negative_finite(
        stall_threshold_sec, "stall_threshold_sec"
    )
    restart_threshold = (
        _require_non_negative_finite(restart_threshold_sec, "restart_threshold_sec")
        if restart_threshold_sec is not None
        else stall_threshold * 2.0
    )
    now_ts = (
        _require_non_negative_finite(now, "now")
        if now is not None
        else time.time()
    )

    directives: list[BootStallDirective] = []
    scanned_count = 0
    active_count = 0

    for card, card_path in _iter_cards(source):
        scanned_count += 1

        status = card.get("status")
        if isinstance(status, str) and status.strip().lower() in _TERMINAL_STATUSES:
            continue

        launch_ts = _extract_launch_ts(card)
        if launch_ts is None:
            active_count += 1
            continue

        worktree_raw = card.get("worktree") or card.get("worktree_path")
        worktree = str(worktree_raw) if isinstance(worktree_raw, (str, Path)) and str(worktree_raw).strip() else None

        is_active = _has_explicit_activity(card, now_ts, stall_threshold)
        if not is_active and worktree is not None:
            is_active = _has_shallow_worktree_activity(
                worktree,
                launch_ts,
                now_ts,
                stall_threshold,
            )

        if is_active:
            active_count += 1
            continue

        idle_sec = max(0.0, round(now_ts - launch_ts, 3))
        if idle_sec >= stall_threshold:
            action = "restart" if idle_sec >= restart_threshold else "nudge"
            conversation_id = _extract_conversation_id(card, card_path)
            directives.append(
                BootStallDirective(
                    conversation_id=conversation_id,
                    action=action,
                    idle_sec=idle_sec,
                    reason=f"zero_worktree_or_file_activity_for_{idle_sec:.1f}s",
                    card_path=card_path,
                    worktree=worktree,
                )
            )
        else:
            active_count += 1

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return BootWatchdogReport(
        directives=tuple(directives),
        stalled_count=len(directives),
        active_count=active_count,
        scanned_count=scanned_count,
        elapsed_ms=elapsed_ms,
        stall_threshold_sec=stall_threshold,
    )
