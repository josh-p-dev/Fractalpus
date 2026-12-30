from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from fractalpus.portal_composer_cells.constants import (
    _BROWSER_TOKENS,
    _DESKTOP_TOKENS,
    _MAX_SHIFT_CARDS_SCAN,
)
from fractalpus.portal_composer_cells.io_utils import (
    _compute_age_hours,
    _max_dt,
    _read_json_safe,
    _read_jsonl_tail,
    _resolve_timestamp_from_row,
    _sanitize_path_text,
)


def _scan_recent_json_files(directory: Path, *, limit: int = _MAX_SHIFT_CARDS_SCAN) -> list[Path]:
    try:
        if not directory.is_dir():
            return []
        items: list[tuple[int, Path]] = []
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name.lower().endswith(".json") and entry.is_file(follow_symlinks=False):
                    try:
                        mtime = entry.stat(follow_symlinks=False).st_mtime_ns
                    except OSError:
                        mtime = 0
                    items.append((mtime, Path(entry.path)))
        items.sort(key=lambda pair: pair[0], reverse=True)
        return [p for _, p in items[:limit]]
    except OSError:
        return []


def _record_has_overlay_injection(obj: Any) -> bool:
    """Return True if a shift card or receipt record proves overlay injection."""
    if not isinstance(obj, Mapping):
        return False
    sha = obj.get("overlay_receipt_sha256")
    if isinstance(sha, str) and sha.strip():
        return True
    for key in ("chosen_overlay_ids", "overlay_ids"):
        val = obj.get(key)
        if isinstance(val, (list, tuple)) and any(str(x).strip() for x in val):
            return True
    # Check nested conversation entries in registry JSON files.
    convs = obj.get("conversations")
    if isinstance(convs, list):
        for item in convs:
            if _record_has_overlay_injection(item):
                return True
    return False


def _discover_gh_binaries(repo_root: Path, ops_dir: Path) -> dict[str, Any]:
    """Discover gh_cli / gh_daemon presence without spawning subprocesses."""
    suffix = ".exe" if os.name == "nt" else ""
    found_gh_cli: str | None = None
    found_gh_daemon: str | None = None

    candidates_cli: list[Path] = []
    candidates_gh_daemon: list[Path] = []

    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        bin_dir = Path(local_appdata) / "fractalpus" / "bin"
        candidates_cli.append(bin_dir / f"gh_cli{suffix}")
        candidates_gh_daemon.append(bin_dir / f"gh_daemon{suffix}")
        if suffix:
            candidates_cli.append(bin_dir / "gh_cli")
            candidates_gh_daemon.append(bin_dir / "gh_daemon")

    release_dir = repo_root / "rust" / "ghost_hands" / "target" / "release"
    candidates_cli.append(release_dir / f"gh_cli{suffix}")
    candidates_gh_daemon.append(release_dir / f"gh_daemon{suffix}")

    for cand in candidates_cli:
        try:
            if cand.is_file():
                found_gh_cli = _sanitize_path_text(str(cand), repo_root=repo_root, ops_dir=ops_dir)
                break
        except OSError:
            continue

    for cand in candidates_gh_daemon:
        try:
            if cand.is_file():
                found_gh_daemon = _sanitize_path_text(str(cand), repo_root=repo_root, ops_dir=ops_dir)
                break
        except OSError:
            continue

    if found_gh_cli is None:
        w = shutil.which("gh_cli")
        if w:
            found_gh_cli = _sanitize_path_text(w, repo_root=repo_root, ops_dir=ops_dir)
    if found_gh_daemon is None:
        w = shutil.which("gh_daemon")
        if w:
            found_gh_daemon = _sanitize_path_text(w, repo_root=repo_root, ops_dir=ops_dir)

    return {
        "gh_cli_available": found_gh_cli is not None,
        "gh_daemon_available": found_gh_daemon is not None,
        "gh_cli_label": found_gh_cli,
        "gh_daemon_label": found_gh_daemon,
    }


def _discover_browser_binary(repo_root: Path, ops_dir: Path) -> dict[str, Any]:
    for name in ("chrome", "chromium", "google-chrome", "msedge", "firefox"):
        found = shutil.which(name)
        if found:
            return {
                "browser_available": True,
                "binary_label": _sanitize_path_text(found, repo_root=repo_root, ops_dir=ops_dir),
            }
    if os.name == "nt":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key, "").strip()
            if not base:
                continue
            for rel in (
                "Google/Chrome/Application/chrome.exe",
                "Microsoft/Edge/Application/msedge.exe",
                "Chromium/Application/chrome.exe",
            ):
                cand = Path(base) / rel
                try:
                    if cand.is_file():
                        return {
                            "browser_available": True,
                            "binary_label": _sanitize_path_text(
                                str(cand), repo_root=repo_root, ops_dir=ops_dir
                            ),
                        }
                except OSError:
                    continue
    return {"browser_available": False, "binary_label": None}


def _classify_gh_outcome_row(row: Mapping[str, Any]) -> str | None:
    """Classify a single ghost_hands_outcomes.jsonl row into 'browser', 'desktop', or None."""
    blob_parts = [
        str(row.get(k, "")).lower()
        for k in ("backend", "command", "surface", "channel", "modality", "engine")
    ]
    blob = " ".join(blob_parts)
    is_browser = any(tok in blob for tok in _BROWSER_TOKENS)
    is_desktop = any(tok in blob for tok in _DESKTOP_TOKENS)
    if is_browser and not is_desktop:
        return "browser"
    if is_desktop and not is_browser:
        return "desktop"
    if is_browser:
        return "browser"
    if is_desktop:
        return "desktop"
    return None


def _check_jev_configured(ops_dir: Path) -> tuple[bool, str]:
    """Check hosted jev-1.16.0 configuration by presence ONLY (never reads secrets)."""
    if os.environ.get("JEV_API_KEY", "").strip():
        return True, "env:JEV_API_KEY"
    env_key_file = os.environ.get("JEV_API_KEY_FILE", "").strip()
    if env_key_file:
        try:
            if Path(env_key_file).is_file():
                return True, "env:JEV_API_KEY_FILE"
        except OSError:
            pass
    local_cfg = _read_json_safe(ops_dir / "fractalpus.local.json")
    if local_cfg is not None:
        pointer = local_cfg.get("jev_key_file")
        if isinstance(pointer, str) and pointer.strip():
            cand = Path(pointer.strip())
            if not cand.is_absolute():
                cand = ops_dir / cand
            try:
                if cand.is_file():
                    return True, "config:fractalpus.local.json:jev_key_file"
            except OSError:
                pass
    return False, "none"


def _resolve_shift_dirs(
    ops_dir: Path,
    shifts_dir: str | Path | None,
    fractalpus_cfg: Mapping[str, Any] | None,
) -> list[Path]:
    """Resolve shift card directories without leaking unrelated global paths."""
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            key = os.path.normcase(str(p.resolve()))
        except OSError:
            key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            dirs.append(p)

    _add(ops_dir / "shifts")
    if shifts_dir is not None:
        sp = Path(shifts_dir)
        _add(sp if sp.is_absolute() else (ops_dir / sp))
    elif isinstance(fractalpus_cfg, Mapping):
        paths_cfg = fractalpus_cfg.get("paths")
        if isinstance(paths_cfg, Mapping):
            cfg_shifts = paths_cfg.get("shifts_dir")
            if isinstance(cfg_shifts, str) and cfg_shifts.strip():
                cp = Path(cfg_shifts.strip())
                _add(cp if cp.is_absolute() else (ops_dir / cp))
    return dirs


def _status_from_receipts(
    *,
    available: bool,
    receipt_count: int,
    latest_dt: datetime | None,
    now_utc: datetime,
    stale_hours: float,
) -> tuple[str, float | None]:
    age_h = _compute_age_hours(latest_dt, now_utc)
    if receipt_count > 0:
        if age_h is not None and age_h > stale_hours:
            return "dormant", age_h
        return "actuated", age_h
    if available:
        return "available_unexercised", age_h
    return "unavailable", age_h


def _is_proposed_record(row: Mapping[str, Any]) -> bool:
    state = str(row.get("state") or "").strip().lower()
    if state:
        return state == "proposed"
    status = str(row.get("status") or "").strip().lower()
    return status == "proposed"


def _is_active_overlay(row: Mapping[str, Any]) -> bool:
    state = str(row.get("state") or "").strip().lower()
    if state:
        return state == "active"
    if row.get("auto_activated") is False:
        return False
    status = str(row.get("status", "active")).strip().lower()
    if status in {"retired", "inactive", "archived", "deleted", "rejected", "disabled", "proposed"}:
        return False
    return not (row.get("active") is False or row.get("retired") is True)


def _is_active_squad(row: Mapping[str, Any]) -> bool:
    state = str(row.get("state") or "").strip().lower()
    if state:
        return state == "active"
    if row.get("auto_activated") is False:
        return False
    status = str(row.get("status", "active")).strip().lower()
    if status in {"retired", "inactive", "archived", "deleted", "rejected", "disabled", "proposed"}:
        return False
    return not (row.get("active") is False or row.get("retired") is True)


def _read_specialization_snapshot(
    ops_dir: Path,
    shift_dirs: Sequence[Path],
) -> dict[str, Any]:
    spec_dir = ops_dir / "specialization"
    role_outcomes, _ = _read_jsonl_tail(spec_dir / "role_outcomes.jsonl")
    overlays, _ = _read_jsonl_tail(spec_dir / "overlays.jsonl")
    squads, _ = _read_jsonl_tail(spec_dir / "squads.jsonl")
    sel_receipts, _ = _read_jsonl_tail(spec_dir / "selection_receipts.jsonl")

    active_overlays = [r for r in overlays if _is_active_overlay(r)]
    active_squads = [r for r in squads if _is_active_squad(r)]
    proposed_overlays_count = sum(1 for r in overlays if _is_proposed_record(r))
    proposed_squads_count = sum(1 for r in squads if _is_proposed_record(r))

    injected_count = 0
    latest_dt: datetime | None = None
    for row in role_outcomes:
        latest_dt = _max_dt(latest_dt, _resolve_timestamp_from_row(row))
    for row in sel_receipts:
        latest_dt = _max_dt(latest_dt, _resolve_timestamp_from_row(row))
        if _record_has_overlay_injection(row):
            injected_count += 1
    for row in overlays:
        latest_dt = _max_dt(latest_dt, _resolve_timestamp_from_row(row))
    for row in squads:
        latest_dt = _max_dt(latest_dt, _resolve_timestamp_from_row(row))

    shift_cards_scanned = 0
    for sdir in shift_dirs:
        for card_path in _scan_recent_json_files(sdir, limit=_MAX_SHIFT_CARDS_SCAN):
            shift_cards_scanned += 1
            card = _read_json_safe(card_path)
            if card is None:
                continue
            if _record_has_overlay_injection(card):
                injected_count += 1

    return {
        "role_outcomes_count": len(role_outcomes),
        "overlays_total_count": len(overlays),
        "active_overlays_count": len(active_overlays),
        "proposed_overlays_count": proposed_overlays_count,
        "active_overlays": active_overlays,
        "squads_total_count": len(squads),
        "active_squads_count": len(active_squads),
        "proposed_squads_count": proposed_squads_count,
        "active_squads": active_squads,
        "selection_receipts_count": len(sel_receipts),
        "injected_overlay_receipts_count": injected_count,
        "shift_cards_scanned": shift_cards_scanned,
        "latest_dt": latest_dt,
    }
