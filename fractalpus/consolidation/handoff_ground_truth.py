"""Deterministic live ground-truth collector for lossless shift handoffs.

Collects non-retired active shift cards, ``bus_directory.json``, git working-tree
and worktree state, and unclipped ``.ops/MISSION.json`` + ``.ops/CURRENT.md``
without mutating repository state.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
from datetime import datetime, timezone
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "HandoffGroundTruthV1"

_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {
        "retired",
        "completed",
        "archived",
        "cancelled",
        "canceled",
        "terminated",
        "done",
        "closed",
        "failed",
    }
)

_IGNORED_CARD_NAMES: frozenset[str] = frozenset(
    {
        "shift_handoff.json",
        "shift_handoff_index.json",
        "done.json",
        "manifest.json",
        "bus_directory.json",
    }
)


def _is_entry_active(entry: dict[str, Any]) -> bool:
    if entry.get("retired") is True or entry.get("archived") is True:
        return False
    if str(entry.get("retired_utc") or "").strip():
        return False
    status = str(entry.get("status") or entry.get("state") or "active").strip().lower()
    return status not in _INACTIVE_STATUSES


def _read_json_safe(path: pathlib.Path) -> tuple[Any, str | None]:
    if not path.is_file():
        return None, "missing"
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")), None
    except (OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _read_text_safe(path: pathlib.Path) -> tuple[str, str | None]:
    if not path.is_file():
        return "", "missing"
    try:
        return path.read_text(encoding="utf-8-sig"), None
    except (OSError, UnicodeDecodeError) as exc:
        return "", f"{type(exc).__name__}: {exc}"


def _run_git(repo_root: pathlib.Path, args: list[str], *, timeout: float = 10.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _collect_active_shift_cards(shifts_dir: pathlib.Path) -> list[dict[str, Any]]:
    if not shifts_dir.is_dir():
        return []
    candidates: list[pathlib.Path] = []
    try:
        candidates.extend(sorted(shifts_dir.glob("*.json")))
        candidates.extend(sorted(shifts_dir.glob("*/pcp_card.json")))
    except OSError:
        return []

    by_cid: dict[str, dict[str, Any]] = {}
    unnamed: list[dict[str, Any]] = []
    for path in candidates:
        if path.name.lower() in _IGNORED_CARD_NAMES:
            continue
        data, err = _read_json_safe(path)
        if err is not None or not isinstance(data, dict):
            continue
        if not _is_entry_active(data):
            continue
        cid = str(data.get("conversation_id") or data.get("cid") or "").strip()
        slot = str(data.get("slot") or "").strip()
        if not cid and not slot:
            continue
        record = dict(data)
        record["_source"] = str(path)
        if cid:
            merged = dict(by_cid.get(cid, {}))
            merged.update(record)
            merged["conversation_id"] = cid
            by_cid[cid] = merged
        else:
            unnamed.append(record)
    return list(by_cid.values()) + unnamed


def _parse_worktree_list(raw: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            if current:
                entries.append(current)
                current = {}
            continue
        if " " in stripped:
            key, val = stripped.split(" ", 1)
            current[key.strip()] = val.strip()
        else:
            current[stripped] = "true"
    if current:
        entries.append(current)
    return entries


def collect_handoff_ground_truth(
    repo_root: pathlib.Path | str = ".",
    *,
    shifts_dir: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Collect deterministic live ground truth for a shift handoff."""
    resolved_repo = pathlib.Path(repo_root).resolve()
    resolved_ops = (
        pathlib.Path(ops_dir).resolve()
        if ops_dir is not None and str(ops_dir).strip()
        else (resolved_repo / ".ops")
    )
    resolved_shifts = (
        pathlib.Path(shifts_dir).resolve()
        if shifts_dir is not None and str(shifts_dir).strip()
        else (resolved_ops / "shifts")
    )

    active_shift_cards = _collect_active_shift_cards(resolved_shifts)

    bus_dir_path = resolved_ops / "bus_directory.json"
    if not bus_dir_path.is_file():
        alt = resolved_shifts / "bus_directory.json"
        if alt.is_file():
            bus_dir_path = alt
    bus_directory, bus_dir_err = _read_json_safe(bus_dir_path)

    status_rc, status_out, status_err = _run_git(resolved_repo, ["status", "--porcelain"])
    dirty_paths = [line.rstrip() for line in status_out.splitlines() if line.strip()] if status_rc == 0 else []

    head_rc, head_out, head_err = _run_git(resolved_repo, ["rev-parse", "HEAD"])
    head_sha = head_out.strip() if head_rc == 0 else ""

    wt_rc, wt_out, wt_err = _run_git(resolved_repo, ["worktree", "list", "--porcelain"])
    worktrees = _parse_worktree_list(wt_out) if wt_rc == 0 else []

    mission_path = resolved_ops / "MISSION.json"
    mission_data, mission_err = _read_json_safe(mission_path)

    current_path = resolved_ops / "CURRENT.md"
    current_md, current_err = _read_text_safe(current_path)

    return {
        "schema_version": SCHEMA_VERSION,
        "collected_utc": datetime.now(timezone.utc).isoformat(),
        "repo_root": str(resolved_repo),
        "ops_dir": str(resolved_ops),
        "shifts_dir": str(resolved_shifts),
        "active_shift_cards": active_shift_cards,
        "active_shift_cids": sorted(
            {
                str(card.get("conversation_id") or card.get("cid") or "").strip()
                for card in active_shift_cards
                if str(card.get("conversation_id") or card.get("cid") or "").strip()
            }
        ),
        "bus_directory": {
            "path": str(bus_dir_path),
            "error": bus_dir_err,
            "data": bus_directory if isinstance(bus_directory, (dict, list)) else None,
        },
        "git": {
            "head_sha": head_sha,
            "head_error": head_err.strip() if head_rc != 0 else None,
            "status_rc": status_rc,
            "status_error": status_err.strip() if status_rc != 0 else None,
            "dirty_paths": dirty_paths,
            "clean": status_rc == 0 and len(dirty_paths) == 0,
            "worktrees": worktrees,
            "worktrees_error": wt_err.strip() if wt_rc != 0 else None,
        },
        "mission": {
            "path": str(mission_path),
            "error": mission_err,
            "data": mission_data if isinstance(mission_data, dict) else None,
        },
        "current_md": {
            "path": str(current_path),
            "error": current_err,
            "content": current_md,
            "length_chars": len(current_md),
        },
    }
